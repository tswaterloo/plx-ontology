"""Parallel answer checking & check-latency elimination (Wave 13A).

Overlaps answer-check preparation and execution with tool rounds and model writing while
preserving 100% of check accuracy and the strict stream-gate invariant (no figure is ever
emitted before verification passes, and every repair fires identically):

1. **Pre-warmed single-use ``WarmCoverProcess``**: spawns one isolated ``claude -p
   --input-format stream-json --output-format stream-json`` process (no tools, static
   ``ask_cover.PROMPT`` in ``--system-prompt``, ``neutral_dir()``) in the background as
   soon as evidence reads arrive, eliminating 2.5–4.5 s of cold CLI startup after writing.
   Single-use per check (never shared across answers) and cleanly process-group killed on
   completion, cancel, timeout, or error.
2. **Background measure inspection**: as soon as any ``plx.sql {"measure": ...}`` tool
   result arrives (during tool rounds or while Opus writes), launches its second-path
   ``ask_inspect.reconcile_measure`` SQL in a worker thread so post-write inspect wait
   drops toward 0 ms.
3. **Incremental evidence-card indexing**: formats and deduplicates ``ask_cover`` read
   cards once as each tool result returns rather than re-parsing large JSON blobs after
   writing.
4. **Speculative cover check**: launches ``ask_cover.check`` in a background thread the
   instant the final answer text completes (``message_delta(stop_reason="end_turn")``,
   ``message_stop`` without ``tool_use``, or text-only ``assistant`` frame), overlapping
   with CLI finalization, ``parse_stream_json``, ``redo(ran)``, ``inspect``, and host
   ``Patching``. Reused only on an exact ``(written, evidence_count, untraced)`` match;
   never calls ``Streamed.release`` or emits text early.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Sequence

from . import ask_check, ask_cover, ask_inspect, ask_legs, ask_refs

LOG = logging.getLogger("operator_api.ask")

PREWARM_ENV = "PLX_ASK_COVER_PREWARM"


def prewarm_enabled(environ: Mapping[str, str] = os.environ) -> bool:
    """Whether ``ask_cover`` may pre-spawn a standby single-use CLI process during tool
    rounds / writing (default True; set ``PLX_ASK_COVER_PREWARM=0`` to disable)."""
    return str(environ.get(PREWARM_ENV, "1")).strip() != "0"


def can_prewarm(asker: Any, environ: Mapping[str, str] = os.environ) -> bool:
    """Only pre-warm real CLI processes: never spawn for fake/test askers that provide
    ``_cover_call`` or ``_agent_for``."""
    if not prewarm_enabled(environ):
        return False
    if getattr(asker, "_cover_call", None) is not None:
        return False
    if getattr(asker, "_agent_for", None) is not None:
        return False
    return True


def _kill_group(proc: subprocess.Popen) -> None:
    """Terminate a child started with ``start_new_session=True`` along with its group."""
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = None
    try:
        if pgid is not None:
            os.killpg(pgid, signal.SIGTERM)
        else:
            proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=1.5)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if pgid is not None:
            os.killpg(pgid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        return
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


class WarmCoverProcess:
    """One single-use pre-warmed ``claude -p --input-format stream-json --output-format
    stream-json`` subprocess dedicated to a single ``ask_cover`` check.

    Spawned while the main Ask session is still running tool calls / writing so CLI
    boot + auth + init happen in parallel with the Ask. Consumed at most once, masked via
    ``operating.card_text.mask_served``, logged to ``operating.model_ledger``, and always
    process-group killed on completion, timeout, cancel, or ``close()``."""

    def __init__(self, binary: str = "claude", *,
                 model: Optional[str] = None,
                 effort: Optional[str] = None,
                 seconds: Optional[float] = None,
                 system_prompt: str = ask_cover.PROMPT,
                 caller: str = "operator_api.ask_cover",
                 feature: str = ask_cover.FEATURE,
                 argv_override: Optional[Sequence[str]] = None,
                 cwd: Optional[str] = None,
                 env: Optional[Mapping[str, str]] = None) -> None:
        self.binary = binary or "claude"
        self.model = model or ask_cover.model()
        self.effort = effort if effort is not None else ask_cover.cover_effort()
        self.seconds = float(seconds) if seconds is not None else ask_cover.cover_seconds()
        self.system_prompt = system_prompt
        self.caller = caller
        self.feature = feature
        self._argv_override = list(argv_override) if argv_override is not None else None
        self._cwd = cwd
        self._env = dict(env) if env is not None else None
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._proc: Optional[subprocess.Popen] = None
        self._started_at = 0.0
        self._claimed = False
        self._closed = False
        self.prewarm_ms = 0.0

    def _build_argv(self) -> list[str]:
        if self._argv_override is not None:
            return list(self._argv_override)
        from operating.card_text import mask_served
        argv = [
            self.binary, "-p",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--verbose",
            "--setting-sources", "",
            "--tools", "",
            "--no-session-persistence",
            "--max-turns", "1",
            "--system-prompt", mask_served(self.system_prompt),
            "--exclude-dynamic-system-prompt-sections",
            "--model", self.model,
        ]
        if self.effort:
            argv += ["--effort", self.effort]
        return argv

    def start(self) -> bool:
        """Spawn the standby CLI process. Safe to invoke on a background daemon thread."""
        try:
            with self._lock:
                if self._closed or self._proc is not None:
                    return self._proc is not None and not self._closed
            from operating import humanize
            from operating.agent_environment import agent_environment
            argv = self._build_argv()
            cwd = self._cwd if self._cwd is not None else humanize.neutral_dir()
            env = (self._env if self._env is not None
                   else agent_environment(os.environ, caller=self.caller))
            proc = subprocess.Popen(
                argv, cwd=cwd, env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, bufsize=1, start_new_session=True,
            )
            now = time.monotonic()
            with self._lock:
                if self._closed:
                    _kill_group(proc)
                    for pipe in (proc.stdin, proc.stdout):
                        try:
                            if pipe is not None:
                                pipe.close()
                        except (OSError, ValueError):
                            pass
                    return False
                self._proc = proc
                self._started_at = now
                return True
        except OSError:
            return False
        finally:
            self._ready.set()

    def call(self, prompt: str, *, cancel: Optional[threading.Event] = None) -> Any:
        """Send one masked user prompt to the standby process and read its ``result``
        line. Returns ``ask_cover.WARM_FALLBACK`` if the standby process could not be
        used (already claimed, closed, or died before input), or ``None`` on timeout,
        cancel, or model error."""
        if cancel is not None and cancel.is_set():
            self.close()
            return None
        self._ready.wait(timeout=2.0)
        dead_fallback = False
        with self._lock:
            if self._claimed or self._closed or self._proc is None:
                return None if (cancel is not None and cancel.is_set()) else ask_cover.WARM_FALLBACK
            if self._proc.poll() is not None:
                dead_fallback = True
            else:
                self._claimed = True
                proc = self._proc
                started_at = self._started_at
        if dead_fallback:
            self.close()
            return None if (cancel is not None and cancel.is_set()) else ask_cover.WARM_FALLBACK
        self.prewarm_ms = max(0.0, (time.monotonic() - started_at) * 1000.0)
        if cancel is not None and cancel.is_set():
            self.close()
            return None

        from operating import model_ledger
        from operating.card_text import mask_served

        masked = mask_served(prompt)
        payload = json.dumps({
            "type": "user",
            "message": {"role": "user", "content": [{"type": "text", "text": masked}]},
        }) + "\n"

        call_started = time.monotonic()
        expired = threading.Event()
        done_ev = threading.Event()

        def _expire() -> None:
            expired.set()
            self.close()

        timer = threading.Timer(self.seconds, _expire) if self.seconds > 0 else None
        if timer is not None:
            timer.daemon = True
            timer.start()

        if cancel is not None:
            def _watch_cancel() -> None:
                while not done_ev.is_set():
                    if cancel.wait(timeout=0.05):
                        self.close()
                        return
            watcher = threading.Thread(target=_watch_cancel, name="ask-cover-cancel", daemon=True)
            watcher.start()

        reply: Optional[dict[str, Any]] = None
        wrote_ok = False
        try:
            assert proc.stdin is not None and proc.stdout is not None
            try:
                proc.stdin.write(payload)
                proc.stdin.flush()
                wrote_ok = True
            except (OSError, ValueError):
                return None if (cancel is not None and cancel.is_set()) else ask_cover.WARM_FALLBACK
            while True:
                line = proc.stdout.readline()
                if not line:
                    break
                if cancel is not None and cancel.is_set():
                    break
                if line.startswith("{") and '"result"' in line:
                    try:
                        got = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(got, dict) and got.get("type") == "result":
                        reply = got
                        break
        except (OSError, ValueError):
            pass
        finally:
            done_ev.set()
            if timer is not None:
                timer.cancel()
            self.close()

        elapsed = time.monotonic() - call_started
        if cancel is not None and cancel.is_set():
            return None
        if not wrote_ok:
            return ask_cover.WARM_FALLBACK
        if expired.is_set():
            model_ledger.record(self.feature, prompt=masked, ok=False,
                                seconds=elapsed, reason="TimeoutExpired")
            return None
        if reply is None:
            # Process exited without producing a result line (e.g. startup crash)
            return ask_cover.WARM_FALLBACK
        good = not reply.get("is_error") and isinstance(reply.get("result"), str)
        turns, tokens = model_ledger.usage_of(reply)
        model_ledger.record(self.feature, prompt=masked, ok=good, turns=turns,
                            tokens=tokens, seconds=elapsed)
        return reply["result"] if good else None

    def close(self) -> None:
        """Idempotent teardown: kills the process group and closes pipes."""
        with self._lock:
            self._closed = True
            proc = self._proc
            self._proc = None
        if proc is None:
            return
        if proc.poll() is None:
            _kill_group(proc)
        for pipe in (proc.stdin, proc.stdout):
            try:
                if pipe is not None:
                    pipe.close()
            except (OSError, ValueError):
                pass


class _OrEvent:
    """Cancel view set when either ``primary`` or ``local`` is set."""

    def __init__(self, primary: Optional[threading.Event], local: threading.Event) -> None:
        self._primary = primary
        self._local = local

    def is_set(self) -> bool:
        return self._local.is_set() or (self._primary is not None and self._primary.is_set())

    def wait(self, timeout: Optional[float] = None) -> bool:
        if self.is_set():
            return True
        if self._primary is None:
            return self._local.wait(timeout=timeout)
        deadline = None if timeout is None else (time.monotonic() + timeout)
        while True:
            if self.is_set():
                return True
            step = 0.02 if deadline is None else min(0.02, max(0.0, deadline - time.monotonic()))
            if step <= 0.0 and deadline is not None:
                return self.is_set()
            if self._local.wait(timeout=step):
                return True


@dataclass
class _SpeculativeCover:
    written: str
    evidence_count: int
    untraced: tuple[str, ...]
    started_at: float
    future: Future
    warm_proc: Optional[WarmCoverProcess] = None
    done_at: list[float] = field(default_factory=list)
    cancel_ev: threading.Event = field(default_factory=threading.Event)


def _normalize_tool_name(raw: str) -> str:
    """Map Claude Code MCP tool name ``mcp__plx__plx_sql`` back to ``plx.sql``."""
    raw = str(raw or "")
    return raw.split("__", 2)[-1].replace("_", ".", 1) if raw.startswith("mcp__") else raw


def _extract_tool_result(content: Any) -> Any:
    """Parse a Claude Code ``tool_result`` content block identically to ``parse_stream_json``."""
    body = content
    if isinstance(body, list):
        body = "".join(str(part.get("text") or "") for part in body
                       if isinstance(part, Mapping))
    try:
        parsed = json.loads(body) if isinstance(body, str) else body
    except ValueError:
        parsed = body
    try:
        from operating import deep_investigation as deep
        parsed, _ = deep.strip_note(parsed)
    except Exception:  # noqa: BLE001 - best-effort strip
        pass
    return parsed


class CheckPreparation:
    """Per-turn parallel check coordinator attached to ``simple_ask.Checking``.

    Observes pre-reads and live stream-json lines to overlap:
    - ``WarmCoverProcess`` CLI boot,
    - incremental ``ask_cover`` card construction,
    - background ``ask_inspect.reconcile_measure`` SQL queries, and
    - speculative ``ask_cover.check`` execution as soon as the final answer text arrives.
    """

    def __init__(self, asker: Any, question: str, *,
                 asked: Sequence[str] = (),
                 files: Sequence[str] = (),
                 fast: bool = False,
                 has_redo: bool = False,
                 cancel: Optional[threading.Event] = None,
                 checkable_fn: Optional[Callable[[str], str]] = None,
                 charts_fn: Optional[Callable[[str, Sequence[Mapping[str, Any]]], tuple[str, list]]] = None
                 ) -> None:
        self.asker = asker
        self.question = question
        self.asked = tuple(asked)
        self.files = tuple(files)
        self.fast = bool(fast)
        self.has_redo = bool(has_redo)
        self.cancel = cancel
        self._checkable = checkable_fn or (lambda t: t)
        self._charts = charts_fn
        self._lock = threading.Lock()
        self._closed = False
        self._host: Any = None
        self._pending_tools: dict[str, dict[str, Any]] = {}
        self._events: list[dict[str, Any]] = []
        self._card_bodies: list[str] = []
        self._card_seen: set[str] = set()
        self._queued_measures: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        self._measure_futures: dict[str, tuple[float, Future]] = {}
        self._measure_done_at: dict[str, float] = {}
        self._measure_pool: Optional[ThreadPoolExecutor] = None
        self._warm: Optional[WarmCoverProcess] = None
        self._warm_started = False
        self._in_message = False
        self._saw_tool_use = False
        self._draft_parts: list[str] = []
        self._spec_launched_for: Optional[str] = None
        self._spec: Optional[_SpeculativeCover] = None
        self._active_spec_warms: list[WarmCoverProcess] = []
        self._active_spec_cancels: list[threading.Event] = []

    def bind_host(self, host: Any) -> None:
        """Bind the reader host so background measure reconciliation can start
        immediately for already-observed and future measure tool calls."""
        if host is None or not callable(getattr(host, "call", None)):
            return
        to_submit: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        with self._lock:
            if self._closed:
                return
            self._host = host
            if self._queued_measures:
                to_submit = list(self._queued_measures)
                self._queued_measures.clear()
        for key, args, got in to_submit:
            self._submit_measure(key, args, got, host)

    def reset_turn(self, host: Any = None) -> None:
        """Reset stream/speculative state when a warm session retries a turn."""
        stale_warm: Optional[WarmCoverProcess] = None
        stale_cancel: Optional[threading.Event] = None
        with self._lock:
            self._pending_tools.clear()
            self._in_message = False
            self._saw_tool_use = False
            self._draft_parts.clear()
            self._spec_launched_for = None
            if self._spec is not None:
                stale_warm = self._spec.warm_proc
                stale_cancel = self._spec.cancel_ev
                self._spec = None
        if stale_cancel is not None:
            stale_cancel.set()
        if stale_warm is not None:
            stale_warm.close()
        if host is not None:
            self.bind_host(host)

    def prepare_after_rewrite(self) -> None:
        """Discard any pre-rewrite speculative cover (cancelling it BEFORE closing its
        standby process so it never falls back to an orphaned cold CLI) and ensure a fresh
        standby ``WarmCoverProcess`` is warming while a whole-answer ``Rewrite`` runs."""
        stale_warm: Optional[WarmCoverProcess] = None
        stale_cancel: Optional[threading.Event] = None
        should_prewarm = False
        with self._lock:
            if self._closed:
                return
            self._spec_launched_for = None
            if self._spec is not None:
                stale_warm = self._spec.warm_proc
                stale_cancel = self._spec.cancel_ev
                self._spec = None
            if (self._warm is None
                    and ask_check.enabled() and ask_check.covering()
                    and ask_cover.cover_mode() != "background"
                    and can_prewarm(self.asker)):
                self._warm_started = True
                should_prewarm = True
        if stale_cancel is not None:
            stale_cancel.set()
        if stale_warm is not None:
            stale_warm.close()
        if should_prewarm:
            self._start_prewarm()

    def observe_events(self, events: Sequence[Mapping[str, Any]]) -> None:
        """Ingest pre-read events before the model writes."""
        for ev in events:
            if isinstance(ev, Mapping) and ev.get("type") == "tool_call":
                self._record_completed_event(dict(ev))

    def observe_line(self, message: Mapping[str, Any]) -> None:
        """Observe one parsed ``stream-json`` message from ``simple_ask.on_line``."""
        if self._closed or (self.cancel is not None and self.cancel.is_set()):
            return
        kind = message.get("type")
        if kind == "stream_event":
            event = message.get("event") or {}
            what = event.get("type")
            if what == "message_start":
                with self._lock:
                    self._in_message = True
                    self._saw_tool_use = False
                    self._draft_parts.clear()
            elif what == "content_block_start":
                if (event.get("content_block") or {}).get("type") == "tool_use":
                    with self._lock:
                        self._saw_tool_use = True
            elif what == "content_block_delta":
                delta = event.get("delta") or {}
                if delta.get("type") == "text_delta":
                    words = str(delta.get("text") or "")
                    if words:
                        with self._lock:
                            self._draft_parts.append(words)
            elif what == "message_delta":
                stop_reason = (event.get("delta") or {}).get("stop_reason")
                if stop_reason == "tool_use":
                    with self._lock:
                        self._saw_tool_use = True
                elif stop_reason == "end_turn":
                    self._finish_draft_candidate()
            elif what == "message_stop":
                self._finish_draft_candidate()
            return

        content = (message.get("message") or {}).get("content")
        blocks = content if isinstance(content, list) else ()
        if kind == "assistant":
            has_tool_use = False
            texts: list[str] = []
            for block in blocks:
                if not isinstance(block, Mapping):
                    continue
                btype = block.get("type")
                if btype == "tool_use":
                    has_tool_use = True
                    uid = str(block.get("id") or "")
                    name = _normalize_tool_name(str(block.get("name") or ""))
                    args = block.get("input") if isinstance(block.get("input"), Mapping) else {}
                    with self._lock:
                        self._pending_tools[uid] = {"name": name, "arguments": dict(args)}
                elif btype == "text":
                    t = str(block.get("text") or "")
                    if t:
                        texts.append(t)
            if not has_tool_use and texts:
                self._maybe_launch_speculative("".join(texts))
        elif kind == "user":
            for block in blocks:
                if not isinstance(block, Mapping) or block.get("type") != "tool_result":
                    continue
                uid = str(block.get("tool_use_id") or "")
                with self._lock:
                    meta = self._pending_tools.pop(uid, None)
                if meta is None:
                    continue
                parsed = _extract_tool_result(block.get("content"))
                ev = {
                    "type": "tool_call",
                    "name": meta["name"],
                    "arguments": meta["arguments"],
                    "result": parsed,
                    "is_error": bool(block.get("is_error")),
                }
                self._record_completed_event(ev)

    def _record_completed_event(self, ev: dict[str, Any]) -> None:
        """Record a completed tool call, incrementally build its cover card, start CLI
        prewarm, and launch background measure reconciliation if applicable."""
        name = ask_check._name(ev)
        args = ask_check._args(ev)
        is_evidence = name in ask_check.TOOLS
        card_body = None
        if is_evidence and not args.get("page"):
            try:
                card_body = ask_cover._card_body(ev)
            except Exception:  # noqa: BLE001 - never break streaming on card build
                card_body = None

        measure_to_run: Optional[tuple[str, dict[str, Any], dict[str, Any], Any]] = None
        should_prewarm = False
        with self._lock:
            if self._closed:
                return
            self._events.append(ev)
            if card_body is not None and card_body not in self._card_seen:
                self._card_seen.add(card_body)
                self._card_bodies.append(f"[read {len(self._card_bodies)}] {card_body}")
            if (is_evidence and not self._warm_started
                    and ask_check.enabled() and ask_check.covering()
                    and ask_cover.cover_mode() != "background"
                    and can_prewarm(self.asker)):
                self._warm_started = True
                should_prewarm = True
            if (name == "plx.sql" and not ev.get("is_error")
                    and isinstance(args.get("measure"), str)):
                got = ask_inspect._parsed(ev.get("result"))
                if isinstance(got, Mapping) and "error" not in got and got.get("columns"):
                    key = ask_inspect.measure_key(args)
                    if key not in self._measure_futures:
                        if self._host is not None:
                            measure_to_run = (key, dict(args), dict(got), self._host)
                        elif not any(k == key for k, _, _ in self._queued_measures):
                            self._queued_measures.append((key, dict(args), dict(got)))

        if should_prewarm:
            self._start_prewarm()
        if measure_to_run is not None:
            self._submit_measure(*measure_to_run)

    def _start_prewarm(self) -> None:
        warm = WarmCoverProcess(
            binary=getattr(self.asker, "claude_bin", "claude") or "claude",
            model=ask_cover.model(),
            effort=ask_cover.cover_effort(),
            seconds=ask_cover.cover_seconds(),
            system_prompt=ask_cover.PROMPT,
        )
        with self._lock:
            if self._closed:
                return
            self._warm = warm
        threading.Thread(target=warm.start, name="ask-cover-prewarm", daemon=True).start()

    def _submit_measure(self, key: str, args: dict[str, Any], got: dict[str, Any],
                        host: Any) -> None:
        call = getattr(host, "call", None)
        if not callable(call):
            return
        with self._lock:
            if self._closed or key in self._measure_futures:
                return
            if self._measure_pool is None:
                self._measure_pool = ThreadPoolExecutor(
                    max_workers=4, thread_name_prefix="ask-inspect-bg")
            pool = self._measure_pool
            started_at = time.monotonic()

            def _run() -> ask_inspect.PreparedMeasure:
                try:
                    return ask_inspect.reconcile_measure(
                        args, got, lambda sql: call(ask_inspect.TOOL, {"sql": sql}))
                finally:
                    with self._lock:
                        self._measure_done_at[key] = time.monotonic()

            fut = pool.submit(_run)
            self._measure_futures[key] = (started_at, fut)

    def _finish_draft_candidate(self) -> None:
        with self._lock:
            if not self._in_message or self._saw_tool_use:
                self._in_message = False
                return
            written = "".join(self._draft_parts)
            self._in_message = False
        if written.strip():
            self._maybe_launch_speculative(written)

    def _maybe_launch_speculative(self, written: str) -> None:
        """Start ``ask_cover.check`` in the background as soon as the model's final answer
        text finishes streaming (before CLI teardown, ``redo``, and ``inspect``)."""
        if self._closed or (self.cancel is not None and self.cancel.is_set()):
            return
        if not (ask_check.enabled() and ask_check.covering()):
            return
        mode = ask_cover.cover_mode()
        if mode == "background":
            return
        if (getattr(self.asker, "_cover_call", None) is None
                and getattr(self.asker, "_agent_for", None) is not None):
            return
        with self._lock:
            if self._closed or self._spec_launched_for == written:
                return
            events_snap = list(self._events)
            cards_snap = list(self._card_bodies)
            if not events_snap:
                return
            self._spec_launched_for = written

        if not ask_refs.returned(events_snap):
            return
        try:
            shown_text = (self._charts(written, events_snap)[0]
                          if self._charts is not None else written)
            printed = self._checkable(ask_refs.print_refs(written, events_snap)[0])
            untraced_got = ask_inspect.filter_untraced(
                ask_refs.render(self._checkable(shown_text), events_snap,
                                self.asked, files=self.files),
                events_snap, self.asked, files=self.files, answer_text=printed,
            )
            raw_untraced = [*untraced_got.untraced,
                            *(b.split(": ", 1)[0] for b in untraced_got.bad)]
            # Skip speculative cover on clean measure-grounded or single-package answers
            # when mode != always (fast-path defers cover to background with 0 s sync delay)
            if (mode != "always" and not raw_untraced
                    and (ask_inspect.measures_grounded(events_snap)
                         or ask_inspect.package_grounded(events_snap))
                    and not ask_cover.headline_vs_table(printed)
                    and not ask_cover.punt_flags(printed, events_snap)
                    and not ask_cover.handoff_stub_flags(printed, events_snap)
                    and not ask_cover.currency_flags(printed)
                    and not ask_cover.meta_framing(printed)):
                return
            if self.has_redo and ask_legs.more_part(events_snap):
                # redo() will trigger a whole-answer Rewrite; keep warm process for post-rewrite check
                return
            if raw_untraced and self.has_redo:
                placed = ask_refs.patches(written, untraced_got, events_snap)
                if not placed or ask_refs.unplaced(written, untraced_got, placed):
                    # redo() will trigger a whole-answer Rewrite; don't check a draft about to be rewritten
                    return
                effective_untraced: tuple[str, ...] = ()
            else:
                effective_untraced = tuple(raw_untraced)
            if mode == "always":
                run_sync = True
            elif (self.fast and not effective_untraced
                  and not ask_cover.meta_framing(printed)):
                _, reason = ask_cover.needs_sync_check(printed, events_snap, effective_untraced)
                run_sync = (reason == "read_error")
            else:
                run_sync, _ = ask_cover.needs_sync_check(printed, events_snap, effective_untraced)
            if not run_sync:
                return
        except Exception:  # noqa: BLE001 - speculative check never breaks the stream
            return

        warm_proc = self._pop_warm()
        ev_count = len(ask_check._evidence(events_snap))
        fut: Future = Future()
        done_at: list[float] = []
        started_at = time.monotonic()
        spec_cancel = threading.Event()
        spec = _SpeculativeCover(
            written=written,
            evidence_count=ev_count,
            untraced=effective_untraced,
            started_at=started_at,
            future=fut,
            warm_proc=warm_proc,
            done_at=done_at,
            cancel_ev=spec_cancel,
        )
        with self._lock:
            if self._closed:
                spec_cancel.set()
                if warm_proc is not None:
                    warm_proc.close()
                return
            self._spec = spec
            self._active_spec_cancels.append(spec_cancel)
            if warm_proc is not None:
                self._active_spec_warms.append(warm_proc)

        combined_cancel = _OrEvent(self.cancel, spec_cancel)

        def _run_spec() -> None:
            try:
                if combined_cancel.is_set():
                    done_at.append(time.monotonic())
                    if not fut.done():
                        fut.set_result(ask_cover.Cover("not_checked", [], 0.0, "cancelled"))
                    return
                warm_fn = (lambda p: warm_proc.call(p, cancel=combined_cancel)) \
                    if warm_proc is not None else None
                cover = ask_cover.check(
                    self.asker, self.question, printed, events_snap,
                    untraced=effective_untraced,
                    prebuilt_cards=cards_snap if cards_snap else None,
                    warm_call=warm_fn,
                )
                done_at.append(time.monotonic())
                if not fut.done():
                    fut.set_result(cover)
            except BaseException as exc:  # noqa: BLE001 - propagated via Future
                done_at.append(time.monotonic())
                if not fut.done():
                    fut.set_exception(exc)

        threading.Thread(target=_run_spec, name="ask-cover-spec", daemon=True).start()

    def _pop_warm(self) -> Optional[WarmCoverProcess]:
        with self._lock:
            warm = self._warm
            self._warm = None
            return warm

    def take_warm_call(self) -> tuple[Optional[Callable[[str], Any]], Optional[WarmCoverProcess]]:
        """Atomically claim the pre-warmed ``WarmCoverProcess`` (if any) for single use."""
        warm = self._pop_warm()
        if warm is None:
            return None, None
        cancel_ev = self.cancel
        return (lambda prompt: warm.call(prompt, cancel=cancel_ev)), warm

    def take_speculative(self, written: str, events: Sequence[Mapping[str, Any]],
                         untraced: Sequence[str] = ()) -> Optional[_SpeculativeCover]:
        """Claim the in-flight/completed speculative cover check if and only if
        ``(written, evidence_count, untraced)`` matches the final turn state exactly."""
        ev_count = len(ask_check._evidence(events))
        key_untraced = tuple(untraced)
        stale_warm: Optional[WarmCoverProcess] = None
        stale_cancel: Optional[threading.Event] = None
        with self._lock:
            spec = self._spec
            if spec is None:
                return None
            self._spec = None
            if (spec.written.strip() == written.strip()
                    and spec.evidence_count == ev_count
                    and frozenset(spec.untraced) == frozenset(key_untraced)):
                return spec
            stale_warm = spec.warm_proc
            stale_cancel = spec.cancel_ev
        if stale_cancel is not None:
            stale_cancel.set()
        if stale_warm is not None:
            stale_warm.close()
        return None

    def prebuilt_cards_for(self, events: Sequence[Mapping[str, Any]]) -> Optional[list[str]]:
        """Return incrementally built cover cards when ``events`` matches the observed
        evidence count; otherwise None so ``ask_cover.build_cards`` rebuilds cleanly."""
        ev_count = len(ask_check._evidence(events))
        with self._lock:
            if not self._card_bodies:
                return None
            if len(ask_check._evidence(self._events)) != ev_count:
                return None
            return list(self._card_bodies)

    def collect_precomputed_measures(self) -> tuple[dict[str, ask_inspect.PreparedMeasure], float, float]:
        """Join any background measure reconciliations and return
        ``(precomputed_map, wait_seconds, overlap_seconds)``."""
        with self._lock:
            items = list(self._measure_futures.items())
        if not items:
            return {}, 0.0, 0.0
        wait_start = time.monotonic()
        precomputed: dict[str, ask_inspect.PreparedMeasure] = {}
        max_overlap = 0.0
        for key, (submitted_at, fut) in items:
            if self.cancel is not None and self.cancel.is_set():
                break
            try:
                pm = fut.result()
            except Exception:  # noqa: BLE001 - fallback runs synchronously in inspect
                continue
            precomputed[key] = pm
            with self._lock:
                finished_at = self._measure_done_at.get(key, time.monotonic())
            # Time this measure already ran BEFORE inspect() started waiting
            overlap = max(0.0, min(finished_at, wait_start) - submitted_at)
            if overlap > max_overlap:
                max_overlap = overlap
        wait_seconds = max(0.0, time.monotonic() - wait_start)
        return precomputed, wait_seconds, max_overlap

    def close(self) -> None:
        """Idempotent cleanup: cancels and terminates any unclaimed or speculative CLI
        subprocesses and shuts down the measure worker pool without blocking."""
        with self._lock:
            self._closed = True
            warm = self._warm
            self._warm = None
            spec = self._spec
            self._spec = None
            active_cancels = list(self._active_spec_cancels)
            self._active_spec_cancels.clear()
            active_warms = list(self._active_spec_warms)
            self._active_spec_warms.clear()
            pool = self._measure_pool
            self._measure_pool = None
        for ev in active_cancels:
            ev.set()
        if spec is not None:
            spec.cancel_ev.set()
        if warm is not None:
            warm.close()
        if spec is not None and spec.warm_proc is not None:
            spec.warm_proc.close()
        for w in active_warms:
            w.close()
        if pool is not None:
            try:
                pool.shutdown(wait=False, cancel_futures=True)
            except TypeError:
                pool.shutdown(wait=False)
