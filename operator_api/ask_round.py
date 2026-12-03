"""The rounds after a session's answer, one definition for the warm session and the deep one.

Two readers look at the answer the session wrote: the host's own (``simple_ask.repair_for``:
a reference that does not resolve, a figure no result holds, a part not read, a chart not
drawn) and the covering-read check (``simple_ask.Checking.hook``, a model call of its own).
When the host sends sentences back (``Patching``), the check runs BESIDE that turn on the
first answer instead of after it, and what it lists is placed on the patched answer
(``placed_again``) for its own turn. Before 12-03 the check waited for the host's turn: on the
12-02 bench (5 hard asks) the host's turn (1-10 s) and the check (5-9 s) ran one after the
other in 4 of 5, and the check waited on figures the host's patch was already sending back.
A whole rewrite (a part not read, a page not followed, a sentence the host cannot place)
still goes first and alone, and the check then reads the rewritten answer.

Nothing is cut: every sentence either reader lists is sent; the host's turn has no time
limit, as it never had, and the check's turn keeps its existing bound
(``cover_repair_seconds``)."""
from __future__ import annotations

import inspect
import json
import logging
import os
import threading
import time
from typing import Any, Callable, Mapping, Optional, Sequence

from . import answer_cost as cost
from . import ask_refs
from .charts import chart_blocks

LOG = logging.getLogger("operator_api.ask")


class Patching(tuple):
    """A sentence patch as ``(message, join)``, with what a merge needs: the patches, the
    text they were found in (``written``), who listed them (``origin``: ``figure`` for the
    host, ``cover`` for the check) and any line the message carries beside the sentences
    (``extra``: the parts not read) and the figures and references it sends back
    (``figures``, as ``Checking.hook`` names them: the check need not wait on them)."""

    def __new__(cls, message: str, join: Callable[[Any, Any], Any], patches: Sequence[Any],
                written: str, origin: str, extra: str = "",
                figures: Sequence[str] = ()) -> "Patching":
        self = super().__new__(cls, (message, join))
        self.patches, self.written, self.origin, self.extra = list(patches), written, origin, extra
        self.figures = tuple(figures)
        self.again_on: Optional[Callable[[Any], Any]] = None   # the check's: placed again
        return self


def redone(first: Any, again: Any) -> Any:
    """``first`` with the chart blocks of the session's reply to ``chart_redo``
    (``again``): its text and nothing else is added; the calls of both are its calls."""
    from dataclasses import replace
    blocks = chart_blocks(str(again.final_text or ""))
    usage = {**first.usage, **cost.joined(first.usage, again.usage), "chart_redo": len(blocks)}
    return replace(first, events=[*first.events, *again.events], usage=usage,
                   final_text="\n\n".join([str(first.final_text or "").rstrip(), *blocks]))


def replaced(first: Any, again: Any) -> Any:
    """``first`` answered again whole by the session's reply to ``repair_for``'s message
    (``again``; an empty reply keeps the first); the calls of both are its calls."""
    from dataclasses import replace
    text = str(again.final_text or "").strip() or str(first.final_text or "")
    return replace(first, events=[*first.events, *again.events], final_text=text,
                   usage={**first.usage, **cost.joined(first.usage, again.usage), "figure_repair": 1})


def patched_answer(first: Any, again: Any, patched: Sequence[Any], written: str) -> Any:
    """``first`` with only the sentences ``patched`` names swapped for the session's reply
    to each number (``ask_patch.apply``); a number it left unanswered keeps its sentence and
    the turn's usage says how many (``sentence_patch``). The text the patches were found in
    is ``written`` (the session's reply as it was); where the first reply no longer holds
    it, the first text stays and nothing is swapped."""
    from dataclasses import replace
    from . import ask_patch
    done = ask_patch.apply(written, patched, str(again.final_text or ""))
    first_text = str(first.final_text or "")
    text = first_text.replace(written, done.text, 1) if written and written in first_text \
        else first_text
    return replace(first, events=[*first.events, *again.events], final_text=text,
                   usage={**first.usage, **cost.joined(first.usage, again.usage), "sentence_patch": {
                       "sent": len(patched), "replaced": done.replaced, "dropped": done.dropped,
                       "stood": done.stood, "unanswered": len(done.kept),
                       "changes": done.changes}})


COVER_REPAIR_SECONDS_ENV = "PLX_ASK_COVER_REPAIR_SECONDS"
COVER_REPAIR_SECONDS = 20.0
REWRITE_REPAIR_SECONDS_ENV = "PLX_ASK_REWRITE_REPAIR_SECONDS"
REWRITE_REPAIR_SECONDS = 25.0
PATCH_REPAIR_SECONDS_ENV = "PLX_ASK_PATCH_REPAIR_SECONDS"
PATCH_REPAIR_SECONDS = 15.0


def _bounded_seconds(env_name: str, default: float,
                     environ: Mapping[str, str] = os.environ) -> float:
    raw = str(environ.get(env_name) or "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val > 0 else default
    except ValueError:
        return default


def cover_repair_seconds(environ: Mapping[str, str] = os.environ) -> float:
    """Hard latency bound for a single ``ask_cover`` repair turn (default 20 s).
    A repair turn that exceeds this keeps the already-complete answer and charts."""
    return _bounded_seconds(COVER_REPAIR_SECONDS_ENV, COVER_REPAIR_SECONDS, environ)


def rewrite_repair_seconds(environ: Mapping[str, str] = os.environ) -> float:
    """Hard latency bound for a whole-answer ``figure_repair`` / ``Rewrite`` turn
    (default 25 s) so a repair can never add a 50+ s stall to an answer."""
    return _bounded_seconds(REWRITE_REPAIR_SECONDS_ENV, REWRITE_REPAIR_SECONDS, environ)


def patch_repair_seconds(environ: Mapping[str, str] = os.environ) -> float:
    """Hard latency bound for a host ``sentence_patch`` turn (default 15 s)."""
    return _bounded_seconds(PATCH_REPAIR_SECONDS_ENV, PATCH_REPAIR_SECONDS, environ)


class _CancelOr:
    """Cancel view that triggers when either the caller's ``cancel`` or ``local`` is set."""

    def __init__(self, primary: Optional[threading.Event], local: threading.Event) -> None:
        self._primary, self._local = primary, local

    def is_set(self) -> bool:
        return self._local.is_set() or (self._primary is not None and self._primary.is_set())


def _cover_introduces_bad_refs(candidate: str, fallback: str,
                               events: Sequence[Mapping[str, Any]]) -> list[str]:
    """Return newly-introduced unresolved ``{{...}}`` refs if a cover-repair rewrite would
    leak ``[?]`` into the final answer (rejecting broken patches while keeping valid
    pre-cover text)."""
    _, bad_after = ask_refs.print_refs(candidate, events)
    if not bad_after:
        return []
    _, bad_before = ask_refs.print_refs(fallback, events)
    before_set = set(bad_before)
    added = [b for b in bad_after if b not in before_set]
    if added or len(bad_after) > len(bad_before):
        return added or bad_after
    return []


def patched_cover(first: Any, again: Any, patched: Sequence[Any], written: str) -> Any:
    """``first`` with only the sentences ``ask_cover`` flagged swapped in place
    (PLAN-A2: never rewrite the whole answer or regenerate chart blocks)."""
    from dataclasses import replace
    from . import ask_cover, ask_patch
    events = [*first.events, *again.events]
    if again.usage.get("subtype") == "timeout":
        return replace(first, events=events,
                       usage={**first.usage, **cost.joined(first.usage, again.usage),
                              "cover_repair": "timeout"})
    said = str(again.final_text or "").strip()
    if not said or ask_patch._says(said, ask_cover.STANDS):
        return replace(first, events=events,
                       usage={**first.usage, **cost.joined(first.usage, again.usage),
                              "cover_repair": "stands",
                              "cover_patch": {"sent": len(patched), "replaced": 0,
                                              "dropped": 0, "stood": len(patched),
                                              "unanswered": 0, "changes": []}})
    parsed = ask_patch.replies(said)
    rejected_lines = 0
    clean_lines: list[str] = []
    for n, val in sorted(parsed.items()):
        if ask_cover.meta_framing(val):
            continue
        # Never allow a cover patch to silently delete a valid grounded numeric sentence
        # (e.g. balance reconciliation or totals on Kind A/C); allow drop for Kind B/D
        # contradictions/wrong-party attributions or sentences holding untraced figures.
        if val.strip().lower().rstrip(".") == ask_patch.DROP and 1 <= n <= len(patched):
            p_item = patched[n - 1]
            p_kinds = set(getattr(p_item, "kinds", ()) or ())
            if (any(ch.isdigit() for ch in p_item.sentence)
                    and not (p_kinds & {"B", "D"})
                    and not ask_refs.render(p_item.sentence, events).untraced):
                continue
        if ask_refs.print_refs(val, events)[1]:
            rejected_lines += 1
            continue
        clean_lines.append(f"{n}. {val}")
    done = ask_patch.apply(written, patched, "\n".join(clean_lines))
    first_text = str(first.final_text or "")
    text = first_text.replace(written, done.text, 1) if written and written in first_text \
        else first_text
    bad_refs = _cover_introduces_bad_refs(text, first_text, events)
    if bad_refs:
        return replace(first, events=events, final_text=first_text,
                       usage={**first.usage, **cost.joined(first.usage, again.usage),
                              "cover_repair": "rejected_bad_refs",
                              "cover_patch": {
                                  "sent": len(patched), "replaced": 0, "dropped": 0,
                                  "stood": len(patched), "unanswered": 0,
                                  "rejected_bad_refs": len(bad_refs), "changes": []}})
    status = ("patched" if (done.replaced or done.dropped)
              else ("rejected_bad_refs" if rejected_lines
                    else ("rejected_structure" if done.rejected else "stands")))
    return replace(first, events=events, final_text=text,
                   usage={**first.usage, **cost.joined(first.usage, again.usage),
                          "cover_repair": status,
                          **({"check_repair": 1} if status == "patched" else {}),
                          "cover_patch": {
                              "sent": len(patched), "replaced": done.replaced,
                              "dropped": done.dropped, "stood": done.stood,
                              "unanswered": len(done.kept),
                              **({"rejected_bad_refs": rejected_lines} if rejected_lines else {}),
                              **({"rejected_structure": done.rejected} if done.rejected else {}),
                              "changes": done.changes}})


def covered(first: Any, again: Any) -> Any:
    """``first`` answered again whole by the session's reply to ``ask_cover.message``: the
    reply is the answer, unless it opens with the word ``stands`` (every flag proved wrong;
    anything after it is dropped, never used) or is empty, and then the first stays. Nothing of the reply is put into the first text."""
    from dataclasses import replace
    from . import ask_cover, ask_patch
    events = [*first.events, *again.events]
    if again.usage.get("subtype") == "timeout":
        return replace(first, events=events,
                       usage={**first.usage, **cost.joined(first.usage, again.usage),
                              "cover_repair": "timeout"})
    said = str(again.final_text or "").strip()
    first_text = str(first.final_text or "")
    keep = not said or ask_patch._says(said, ask_cover.STANDS)
    if not keep and _cover_introduces_bad_refs(said, first_text, events):
        return replace(first, events=events, final_text=first_text,
                       usage={**first.usage, **cost.joined(first.usage, again.usage),
                              "cover_repair": "rejected_bad_refs"})
    return replace(first, events=events,
                   final_text=first_text if keep else said,
                   usage={**first.usage, **cost.joined(first.usage, again.usage),
                          "cover_repair": "stands" if keep else "rewritten",
                          **({} if keep else {"check_repair": 1})})


def covered_retry(previous: Any, retry: Any) -> Any:
    """One retry after ``covered`` when the rewritten answer opened with meta-revision
    framing: replaces ``previous``'s text when ``retry`` returned a non-empty reply that is
    not ``stands``; otherwise keeps ``previous`` intact (never splices)."""
    from dataclasses import replace
    from . import ask_cover, ask_patch
    events = [*previous.events, *retry.events]
    said = str(retry.final_text or "").strip()
    prev_text = str(previous.final_text or "")
    keep = not said or ask_patch._says(said, ask_cover.STANDS)
    if not keep and _cover_introduces_bad_refs(said, prev_text, events):
        return replace(previous, events=events, final_text=prev_text,
                       usage={**previous.usage, **cost.joined(previous.usage, retry.usage),
                              "cover_retry": "rejected_bad_refs"})
    return replace(previous, events=events,
                   final_text=prev_text if keep else said,
                   usage={**previous.usage, **cost.joined(previous.usage, retry.usage),
                          "cover_retry": "kept" if keep else "rewritten"})


def rechecked(first: Any, again: Any) -> Any:
    """``first`` answered again whole by the session's reply to the checker's repair
    message (``ask_check.repair_message``); the calls of both are its calls."""
    from dataclasses import replace
    text = str(again.final_text or "").strip() or str(first.final_text or "")
    return replace(first, events=[*first.events, *again.events], final_text=text,
                   usage={**first.usage, **cost.joined(first.usage, again.usage), "check_repair": 1})




class Rewrite(tuple):
    """A whole-answer turn as ``(message, join)``, with why it goes back (``why``: figures,
    pages, parts, charts; check), said in the usage as ``figure_repair_why``."""

    def __new__(cls, message: str, join: Callable[[Any, Any], Any],
                why: Sequence[str] = ()) -> "Rewrite":
        self = super().__new__(cls, (message, join))
        self.why = list(why)
        self.again_on: Optional[Callable[[Any], Any]] = None   # the check's: placed again
        return self


# ---------------------------------------------------------------------------- one round

def placed_again(later: Any, printed: str, cover: Any) -> tuple[str, str, Any, list]:
    """``(written, printed, cover, events)`` of the check's flags (read on ``printed``,
    the first answer as the person read it) for ``later``, the answer after the host's own
    patch: a flagged sentence the patch rewrote is quoted as the patch wrote it, found by
    the patch's own record of each change (``sentence_patch.changes``: was, now)."""
    from dataclasses import replace
    from . import ask_patch
    from .simple_ask import checkable
    written = str(later.final_text or "")
    events = list(later.events)
    now_printed = checkable(ask_refs.print_refs(written, events)[0])
    swaps = []
    for change in ((later.usage or {}).get("sentence_patch") or {}).get("changes") or ():
        was = " ".join(ask_refs.print_refs(str(change.get("was") or ""), events)[0].split())
        now = " ".join(ask_refs.print_refs(str(change.get("now") or ""), events)[0].split())
        if was and now:
            swaps.append((was, now))
    flags = []
    for flag in cover.flags:
        quoted = " ".join(str(flag.get("sentence") or "").split())
        if quoted and ask_patch.find(now_printed, quoted) is None:
            for was, now in swaps:
                if quoted in was or was in quoted:
                    flag = {**flag, "sentence": now}
                    break
        flags.append(flag)
    return written, now_printed, replace(cover, flags=flags), events


def _going(session: Any, ran: Any, cancel: Optional[threading.Event], errored: bool) -> bool:
    return (bool(getattr(session, "alive", False)) and not errored
            and (ran.usage or {}).get("subtype") != "timeout"
            and not (cancel is not None and cancel.is_set()))


def _timed_turn(session: Any, message: str, cancel: Optional[threading.Event],
                limit: float, local: threading.Event) -> Any:
    """Run ``session.turn`` bounded by ``limit`` seconds; sets ``local`` and closes any
    live process handle on timeout, guarded by ``done`` so a racing timer never kills a
    just-completed turn."""
    either = _CancelOr(cancel, local)
    done = threading.Event()

    def stop() -> None:
        if done.is_set():
            return
        local.set()
        proc = (getattr(session, "state", None) or {}).get("process")
        if proc is not None and hasattr(proc, "close"):
            proc.close()

    timer = threading.Timer(limit, stop) if limit > 0 else None
    if timer is not None:
        timer.daemon = True
        timer.start()
    try:
        return session.turn(message, lambda line: None, either)
    finally:
        done.set()
        if timer is not None:
            timer.cancel()


def _rewrite(ran: Any, session: Any, again: Any, cancel: Optional[threading.Event]) -> Any:
    """The host's whole-answer turn (``replaced``) or chart turn (``redone``), bounded by
    ``rewrite_repair_seconds`` so a repair can never stall an answer for 50+ s; a rewrite
    that opens as a revision is asked once more for a standalone answer."""
    from . import ask_cover
    message, join = again if isinstance(again, tuple) else (again, redone)
    started = time.monotonic()
    limit = rewrite_repair_seconds()
    local = threading.Event()
    timed_out = False
    try:
        repaired = _timed_turn(session, message, cancel, limit, local)
        if not local.is_set() and (repaired.usage or {}).get("subtype") != "timeout":
            ran = join(ran, repaired)
            if join is replaced:
                cleaned, stripped_n = ask_cover.strip_planning_preamble(str(ran.final_text or ""))
                if stripped_n:
                    from dataclasses import replace as _dc_replace
                    ran = _dc_replace(ran, final_text=cleaned,
                                      usage={**ran.usage, "stripped_planning": stripped_n})
            if (join is replaced and session.alive and ran.usage.get("subtype") != "timeout"
                    and not (cancel is not None and cancel.is_set())
                    and ask_cover.meta_framing(str(ran.final_text or ""))):
                retry_local = threading.Event()
                retry_res = _timed_turn(session, ask_cover.STANDALONE_RETRY,
                                        cancel, min(limit, cover_repair_seconds()), retry_local)
                if not retry_local.is_set() and (retry_res.usage or {}).get("subtype") != "timeout":
                    ran = covered_retry(ran, retry_res)
        else:
            timed_out = True
    except Exception as err:  # noqa: BLE001 - never discard an already-written answer
        if (cancel is not None and cancel.is_set()) or not str(ran.final_text or "").strip():
            raise
        if local.is_set():
            timed_out = True
        else:
            LOG.warning(json.dumps({"ask_redo_failed": type(err).__name__}))
            try:
                ran.usage["figure_repair_error"] = type(err).__name__
            except (AttributeError, TypeError):
                pass
    try:
        ran.usage["rewrite_seconds"] = round(time.monotonic() - started, 1)
        ran.usage["figure_repair_why"] = list(getattr(again, "why", None) or ["unsaid"])
        if timed_out:
            ran.usage["figure_repair_timeout"] = True
    except (AttributeError, TypeError):
        pass
    return ran


def _patched(ran: Any, session: Any, patch: Patching, cancel: Optional[threading.Event]) -> Any:
    """The host's sentence turn, bounded by ``patch_repair_seconds``; a timeout or failure
    keeps the answer as written, said in the log."""
    started = time.monotonic()
    message, join = patch
    limit = patch_repair_seconds()
    local = threading.Event()
    timed_out = False
    try:
        repaired = _timed_turn(session, message, cancel, limit, local)
        if not local.is_set() and (repaired.usage or {}).get("subtype") != "timeout":
            ran = join(ran, repaired)
        else:
            timed_out = True
    except Exception as err:  # noqa: BLE001 - never discard an already-written answer
        if (cancel is not None and cancel.is_set()) or not str(ran.final_text or "").strip():
            raise
        if local.is_set():
            timed_out = True
        else:
            LOG.warning(json.dumps({"ask_redo_failed": type(err).__name__,
                                    "round": patch.origin}))
            try:
                ran.usage["figure_repair_error"] = type(err).__name__
            except (AttributeError, TypeError):
                pass
    try:
        ran.usage["patch_seconds"] = round(time.monotonic() - started, 1)
        if timed_out:
            ran.usage["patch_timeout"] = True
    except (AttributeError, TypeError):
        pass
    return ran


def _checked(ran: Any, session: Any, found: tuple, cancel: Optional[threading.Event],
             *, allow_retry: bool = True) -> Any:
    """The check's own turn, bounded by ``cover_repair_seconds`` (a turn past it keeps the
    complete answer, said as ``cover_repair: timeout``); a whole rewrite that opens as a
    revision is stripped deterministically first, and asked at most once more for a standalone
    answer only when ``allow_retry`` is True."""
    from . import ask_cover
    message, join = found
    started = time.monotonic()
    limit = cover_repair_seconds()
    local = threading.Event()
    repaired = None
    try:
        repaired = _timed_turn(session, message, cancel, limit, local)
    except Exception as err:  # noqa: BLE001 - repair failure keeps the answer
        if cancel is not None and cancel.is_set():
            raise
        status = "timeout" if local.is_set() else "error"
        if status == "error":
            LOG.warning(json.dumps({"ask_cover_repair_failed": type(err).__name__}))
        try:
            ran.usage["cover_repair"] = status
            ran.usage["cover_repair_seconds"] = round(time.monotonic() - started, 1)
        except (AttributeError, TypeError):
            pass
    if repaired is None:
        return ran
    from dataclasses import replace
    pre_text = str(ran.final_text or "")
    ran = join(ran, repaired)
    try:
        ran.usage["cover_repair_seconds"] = round(time.monotonic() - started, 1)
    except (AttributeError, TypeError):
        pass
    cand_text = str(ran.final_text or "")
    is_whole_rewrite = (
        (join is covered and ran.usage.get("cover_repair") == "rewritten")
        or (join is rechecked and cand_text != pre_text)
    )
    if is_whole_rewrite and cand_text:
        cleaned, stripped_n = ask_cover.strip_planning_preamble(cand_text)
        if stripped_n:
            ran = replace(ran, final_text=cleaned,
                          usage={**ran.usage, "stripped_planning": stripped_n})
            cand_text = cleaned
    broken_rewrite = is_whole_rewrite and (
        ask_cover.meta_framing(cand_text)
        or ask_cover.is_truncated_fragment(pre_text, cand_text)
    )
    if (broken_rewrite and allow_retry and session.alive
            and ran.usage.get("subtype") != "timeout"
            and not (cancel is not None and cancel.is_set())):
        try:
            retry_local = threading.Event()
            retry_res = _timed_turn(session, ask_cover.STANDALONE_RETRY, cancel, limit, retry_local)
            if not retry_local.is_set() and (retry_res.usage or {}).get("subtype") != "timeout":
                ran = covered_retry(ran, retry_res)
        except Exception as err:  # noqa: BLE001 - keep the already-written answer
            if cancel is not None and cancel.is_set():
                raise
            LOG.warning(json.dumps({"ask_cover_retry_failed": type(err).__name__}))
    if broken_rewrite and pre_text:
        final_text = str(ran.final_text or "")
        still_broken = (
            ask_cover.is_truncated_fragment(pre_text, final_text)
            or (ask_cover.meta_framing(final_text) and not ask_cover.meta_framing(pre_text))
        )
        if still_broken:
            ran = replace(ran, final_text=pre_text,
                          usage={**ran.usage, "cover_repair": "rejected_fragment"})
    return ran


def _takes(check: Callable[..., Any], name: str) -> bool:
    try:
        return name in inspect.signature(check).parameters
    except (TypeError, ValueError):
        return False


def _check(check: Callable[..., Any], ran: Any, host: Any, **told: Any) -> Any:
    """``check(ran, host)``, told what it takes of ``told`` (``Checking.hook``'s ``known``:
    the figures the host's own patch sends back; ``fresh``: check again, the first check's
    decision no longer holds; ``send``: whether a repair turn may be returned); a check that
    fails keeps the answer, logged."""
    try:
        kwargs = {
            k: v for k, v in told.items()
            if _takes(check, k) and (v if k != "send" else v is not None)
        }
        return check(ran, host, **kwargs)
    except Exception as err:  # noqa: BLE001 - checker failure keeps the answer
        LOG.warning(json.dumps({"ask_check_failed": type(err).__name__}))
        return None


def _left(redo: Callable[[Any], Any], ran: Any, known: Sequence[str]) -> list[str]:
    """The figures of ``known`` the host still finds on ``ran`` after its patch (a number
    the session left unanswered, a turn that failed or timed out): the host reads the
    patched answer again, as it read the first one."""
    again = redo(ran)
    if isinstance(again, Patching):
        return [f for f in known if f in set(again.figures)]
    if isinstance(again, Rewrite) and "figures" in again.why:
        return list(known)   # the host cannot place them now: none counts as fixed
    return []


def after(ran: Any, session: Any, *, redo: Optional[Callable[[Any], Any]] = None,
          check: Optional[Callable[..., Any]] = None, host: Any = None,
          cancel: Optional[threading.Event] = None, errored: bool = False) -> Any:
    """``ran`` (the session's answer) after its rounds on ``session``. The host's reading
    (``redo``) first: a whole rewrite goes alone and the check then reads what it wrote; a
    sentence patch runs BESIDE the check (``check(ran, host)``, a call of its own on the
    first answer, told the figures the patch sends back), and what the check lists is then
    placed on the patched answer (``again_on``) and sent as the check's own turn. When the
    patch leaves one of those figures standing, the beside check's decision rested on a
    fix that did not happen: the patched answer is checked again, before it is shown
    (``fresh``). A check that fails keeps the answer, said in the log
    (``ask_check_failed``)."""
    again = redo(ran) if redo is not None and _going(session, ran, cancel, errored) else None
    rewrite_timed_out = False
    did_rewrite = False
    did_patch = False
    if again and not isinstance(again, Patching):
        check_owner = getattr(check, "__self__", None)
        if callable(getattr(check_owner, "prepare_after_rewrite", None)):
            check_owner.prepare_after_rewrite()
        ran = _rewrite(ran, session, again, cancel)
        rewrite_timed_out = bool((ran.usage or {}).get("figure_repair_timeout"))
        did_rewrite = not rewrite_timed_out
        again = None
    checking = check is not None and _going(session, ran, cancel, errored)
    if isinstance(again, Patching):
        got: dict[str, Any] = {}
        beside = None
        if checking:
            # the figures the host's patch sends back are not the check's to wait on
            beside = threading.Thread(
                target=lambda: got.update(found=_check(check, ran, host, known=again.figures)),
                name="ask-check-beside", daemon=True)
            beside.start()
        first = ran
        ran = _patched(ran, session, again, cancel)
        did_patch = True
        if beside is not None:
            # joined on a Stop too: its one call is bounded as it always was (``ask_cover``)
            beside.join()
            # ``_check`` recorded parallel/speculative timing onto ``first.usage`` while
            # ``_patched`` returned a new ``ran`` with a snapshot of ``first.usage`` taken
            # before ``beside`` finished — merge those timing keys forward so they are never lost.
            if isinstance(getattr(first, "usage", None), dict) and isinstance(getattr(ran, "usage", None), dict):
                for _tk in ("check_wait_ms", "check_overlap_ms", "check_prewarm_ms",
                            "check_speculative", "inspect_wait_ms"):
                    if _tk in first.usage and _tk not in ran.usage:
                        ran.usage[_tk] = first.usage[_tk]
        if cancel is not None and cancel.is_set():
            return ran
        found = got.get("found")
        # a check that cannot be asked again (no ``fresh``) keeps its first word;
        # when ``left`` is non-empty, ``beside`` ran with ``known=again.figures`` hiding
        # those untraced figures, so re-run ``fresh=True`` so standing untraced figures
        # are never silently treated as clean. When ``left`` is empty (patch cleared
        # everything), reuse ``beside`` with zero extra LLM call.
        left = _left(redo, ran, again.figures) \
            if checking and again.figures and _takes(check, "fresh") else []
        if left:
            LOG.info(json.dumps({"ask_round": "checked_again", "figures_left": len(left)}))
            if session.alive and not errored:
                found = _check(check, ran, host, fresh=True)
            elif not errored:
                # Patch timed out or session closed leaving figures standing: run read-only
                # fresh check (send=False) so the invalidated beside verdict is never left stale.
                _check(check, ran, host, fresh=True, send=False)
                found = None
            else:
                found = None
        else:
            moved = getattr(found, "again_on", None)
            if found and callable(moved) \
                    and str(ran.final_text or "") != str(first.final_text or ""):
                found = moved(ran)
    elif checking:
        found = _check(check, ran, host)
    elif (rewrite_timed_out and check is not None and not errored
          and (ran.usage or {}).get("subtype") != "timeout"
          and not (cancel is not None and cancel.is_set())):
        # Rewrite timed out and closed the session: still run read-only inspect + cover check.
        _check(check, ran, host, send=False)
        found = None
    else:
        found = None
    # Never stack a cover repair turn onto a session whose host patch already timed out or errored.
    patch_degraded = bool((ran.usage or {}).get("patch_timeout")
                          or (ran.usage or {}).get("figure_repair_error"))
    if (found and not patch_degraded
            and bool(getattr(session, "alive", False)) and not errored
            and not (cancel is not None and cancel.is_set())):
        ran = _checked(ran, session, found, cancel, allow_retry=(not did_rewrite and not did_patch))
    return ran
