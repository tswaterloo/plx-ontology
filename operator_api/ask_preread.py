"""Reads that run alongside the model's first turn (Ask spec 19 S2, A1): for every
identifier or name the question names (from the one shared definition
``operating.session_prefetch.sql_reads``), the host runs the cheap deterministic
``plx.sql`` reads (``{"record": ...}`` for codes and ``{"names": ...}`` for names) as
the reader, placing their ``sql://`` results into the host's result store.

Fast reads that finish within ``PROMPT_WAIT_SECONDS`` enter the turn-1 prompt directly so
a status question can answer in one turn. Slower reads keep running in the background
alongside the model's first turn (no serial 20+5 s stall), and the prompt explicitly tells
the model which reads are still running, skipped or failed."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import threading
from typing import Any, Callable, Mapping, Optional, Sequence

from .ask_refs import _parsed

LOG = logging.getLogger("operator_api.ask")

HEADING = (
    "Already read for this question as this reader (each result is in the result store "
    "under its sql:// id: cite its figures with {{...}} or page it directly with "
    "plx.sql {\"page\": \"sql://...\", \"offset\": N} without repeating these reads; "
    "nothing here was decided for you):"
)

# Overlap window when entity pre-reads are actively running (0s when ``reads`` is empty;
# wakes immediately as soon as all reads finish or cancel). 2.0s gives EarlyStart + PG door
# + entity bundle (~0.7–1.8s) room to land directly in Turn 1 instead of wasting a full LLM round.
PROMPT_WAIT_SECONDS = 2.0
PROMPT_RESULT_CHARS = 40_000


def reads_for(question: str, *, context_record: Optional[str] = None
              ) -> list[tuple[str, dict[str, Any]]]:
    """The deterministic ``plx.sql`` pre-reads for ``question`` (delegates to the one
    shared definition ``operating.session_prefetch.sql_reads``)."""
    from operating import session_prefetch
    return session_prefetch.sql_reads(question, context_record=context_record)


def bundle_for(question: str, *, context_record: Optional[str] = None,
               allow_records: bool = True, allow_search: bool = True,
               allow_po_lifecycle: bool = False) -> list[tuple[str, dict[str, Any]]]:
    """Turn-0 parallel pre-fetch bundle for ``question`` (delegates to the one shared
    definition ``operating.session_prefetch.entity_bundle``): ``plx.sql`` record/name
    reads plus parallel ``plx.po_lifecycle`` (for PO codes) and ``plx.search``."""
    from operating import session_prefetch
    return session_prefetch.entity_bundle(
        question, context_record=context_record, allow_records=allow_records,
        allow_search=allow_search, allow_po_lifecycle=allow_po_lifecycle)


def _is_valid_result(tool: str, parsed: Mapping[str, Any]) -> bool:
    if tool == "plx.search":
        return isinstance(parsed.get("documents"), list)
    if tool == "plx.po_lifecycle":
        return parsed.get("ok") is True and isinstance(parsed.get("pos"), list)
    rid = parsed.get("result")
    return isinstance(rid, str) and rid.startswith("sql://")


def valid_events(events: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Pre-read ``tool_call`` events that returned a non-error usable result (``sql://...``
    for ``plx.sql``, ``documents`` for ``plx.search``, ``ok=True`` + ``pos`` for
    ``plx.po_lifecycle``)."""
    kept: list[dict[str, Any]] = []
    for event in events:
        if event.get("type") != "tool_call" or event.get("is_error"):
            continue
        parsed = _parsed(event.get("result"))
        if not isinstance(parsed, Mapping) or parsed.get("error"):
            continue
        if _is_valid_result(str(event.get("name") or ""), parsed):
            kept.append(dict(event))
    return kept


def error_reason(event: Mapping[str, Any]) -> Optional[str]:
    """Why a completed pre-read event did not produce a usable result (None when valid)."""
    parsed = _parsed(event.get("result"))
    if event.get("is_error"):
        if isinstance(parsed, Mapping):
            err = parsed.get("error")
            if isinstance(err, Mapping):
                return f"{err.get('code') or 'error'}: {err.get('message') or 'failed'}"
            return str(err or parsed.get("message") or "tool error")
        return "tool error"
    if isinstance(parsed, Mapping) and parsed.get("error"):
        err = parsed["error"]
        if isinstance(err, Mapping):
            return f"{err.get('code') or 'error'}: {err.get('message') or 'failed'}"
        return str(err)
    if not isinstance(parsed, Mapping) or not _is_valid_result(str(event.get("name") or ""), parsed):
        return "no usable result returned"
    return None


@dataclass
class PrereadBatch:
    """Snapshot of pre-reads at the moment the model's first turn starts."""
    events: list[dict[str, Any]] = field(default_factory=list)
    failed: list[tuple[str, dict[str, Any], str]] = field(default_factory=list)
    skipped: list[tuple[str, dict[str, Any], str]] = field(default_factory=list)
    job: Any = None


def _compact_search(parsed: Mapping[str, Any], max_chars: int) -> str:
    """Compact ``plx.search`` pre-read for Turn 1 prompt: shorten long snippets and strip
    redundant own-origin envelopes (same rules as ``operating.model_view``) without
    mutating the stored event, and trim trailing documents only if still over ``max_chars``."""
    from operating import model_view as mv
    docs_in = parsed.get("documents")
    compact_docs: list[Any] = []
    if isinstance(docs_in, list):
        for item in docs_in:
            if not isinstance(item, Mapping):
                compact_docs.append(item)
                continue
            own = mv._own_handles(item, "plx.search")
            clean = mv._without_own_origin(dict(item), own)
            for field_name in ("snippet", "title"):
                if field_name in clean:
                    clean[field_name], _ = mv._cut_text(clean[field_name])
            compact_docs.append(clean)
    body = {**parsed, "documents": compact_docs}
    text = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    if len(text) <= max_chars:
        return text
    meta = {k: parsed[k] for k in ("searched", "coverage", "completeness", "gaps",
                                   "egress_withheld", "unchecked") if k in parsed}
    kept_docs: list[Any] = []
    for doc in compact_docs:
        trial = {**meta, "documents": [*kept_docs, doc], "prompt_truncated": True}
        if len(json.dumps(trial, ensure_ascii=False, separators=(",", ":"))) > max_chars:
            break
        kept_docs.append(doc)
    return json.dumps({**meta, "documents": kept_docs, "prompt_truncated": True},
                      ensure_ascii=False, separators=(",", ":"))


def _compact_po_lifecycle(parsed: Mapping[str, Any], max_chars: int) -> str:
    text = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
    if len(text) <= max_chars:
        return text
    trimmed = {k: v for k, v in parsed.items() if k not in ("rows", "columns")}
    text = json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"))
    if len(text) <= max_chars:
        return text
    pos = parsed.get("pos") if isinstance(parsed.get("pos"), list) else []
    meta = {k: parsed[k] for k in ("ok", "as_of", "po", "found", "note", "row_count")
            if k in parsed}
    kept: list[Any] = []
    for entry in pos:
        trial = {**meta, "pos": [*kept, entry], "prompt_truncated": True}
        if len(json.dumps(trial, ensure_ascii=False, separators=(",", ":"))) > max_chars:
            break
        kept.append(entry)
    return json.dumps({**meta, "pos": kept, "prompt_truncated": True},
                      ensure_ascii=False, separators=(",", ":"))


def _compact_result(parsed: Mapping[str, Any], max_chars: int, tool: str = "plx.sql") -> str:
    """Compact JSON for one pre-read result; if the full rows exceed ``max_chars``, keep
    its result id, scope, profile, columns, chain and card summary and point to paging so
    the result id is always usable."""
    if tool == "plx.search":
        return _compact_search(parsed, max_chars)
    if tool == "plx.po_lifecycle":
        return _compact_po_lifecycle(parsed, max_chars)
    text = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
    if len(text) <= max_chars:
        return text
    summary = {k: parsed[k] for k in ("result", "scope", "columns", "row_count", "profile",
                                      "views", "as_of", "chain", "card", "note", "truncated")
               if k in parsed}
    summary["rows_in_store"] = True
    summary["page"] = {"page": parsed.get("result"), "offset": 0}
    return json.dumps(summary, ensure_ascii=False, separators=(",", ":"))


def prompt_section(events: Sequence[Mapping[str, Any]], *,
                   failed: Sequence[tuple[str, Mapping[str, Any], str]] = (),
                   skipped: Sequence[tuple[str, Mapping[str, Any], str]] = (),
                   max_chars: int = PROMPT_RESULT_CHARS) -> str:
    """The prompt block appended to the turn's task listing pre-read results held in the
    result store and any pre-reads that failed, were skipped, or are still running in the
    background; empty string when nothing ran or was noted."""
    sections: list[str] = []
    shown: list[str] = []
    for event in valid_events(events):
        parsed = _parsed(event.get("result"))
        if not isinstance(parsed, Mapping):
            continue
        name = str(event.get("name") or "")
        called = event.get("arguments") or {}
        body = _compact_result(parsed, max_chars, tool=name)
        shown.append(f"{name} {json.dumps(called, ensure_ascii=False)} returned:\n{body}")
    if shown:
        sections.append(HEADING + "\n\n" + "\n\n".join(shown))
    notes: list[str] = []
    for name, args, why in failed:
        notes.append(f"- {name} {json.dumps(dict(args), ensure_ascii=False)}: failed ({why}); "
                     "do not assume it does not exist — query or search directly if needed.")
    for name, args, why in skipped:
        notes.append(f"- {name} {json.dumps(dict(args), ensure_ascii=False)}: {why}.")
    if notes:
        sections.append("Pre-read notes (not yet in the prompt):\n" + "\n".join(notes))
    return "\n\n".join(sections)


def _split_raw(reads: Sequence[tuple[str, Mapping[str, Any]]],
               raw: Sequence[Mapping[str, Any]]) -> PrereadBatch:
    events: list[dict[str, Any]] = []
    failed: list[tuple[str, dict[str, Any], str]] = []
    seen_keys: set[str] = set()
    for event in raw or ():
        name = str(event.get("name") or "")
        args = dict(event.get("arguments") or {})
        seen_keys.add(json.dumps([name, args], sort_keys=True))
        why = error_reason(event)
        if why is None:
            events.append(dict(event))
        else:
            failed.append((name, args, why))
    skipped: list[tuple[str, dict[str, Any], str]] = []
    for name, args in reads:
        key = json.dumps([name, dict(args)], sort_keys=True)
        if key not in seen_keys:
            skipped.append((name, dict(args), "skipped before turn started"))
    return PrereadBatch(events=events, failed=failed, skipped=skipped)


def start_on_session(session: Any, reads: Sequence[tuple[str, Mapping[str, Any]]], *,
                     cancel: Optional[threading.Event] = None,
                     wait_seconds: float = PROMPT_WAIT_SECONDS,
                     emit: Optional[Callable[[str, Mapping[str, Any]], None]] = None
                     ) -> PrereadBatch:
    """Start ``reads`` alongside the turn on ``session``. Uses ``session.start_preread``
    (background execution joined by ``serve_gate`` if still running when the model calls
    it) and waits at most ``wait_seconds`` (waking immediately on ``cancel``) so fast
    cards enter turn 1 while slower reads run concurrently with the model's first turn."""
    if not reads:
        return PrereadBatch()
    if cancel is not None and cancel.is_set():
        return PrereadBatch(skipped=[(n, dict(a), "skipped (cancelled)") for n, a in reads])
    starter = getattr(session, "start_preread", None)
    if callable(starter):
        try:
            job = starter(reads, cancel=cancel)
            if job is None:
                return PrereadBatch()
            job.wait(wait_seconds, cancel=cancel)
            raw_events, raw_failed, raw_skipped = job.snapshot()
            batch = PrereadBatch(events=valid_events(raw_events), failed=list(raw_failed),
                                 skipped=list(raw_skipped), job=job)
        except Exception:  # noqa: BLE001 - pre-read failure never breaks the Ask turn
            LOG.warning("ask_preread: session start_preread failed", exc_info=True)
            return PrereadBatch(failed=[(n, dict(a), "preread_error") for n, a in reads])
    else:
        preread = getattr(session, "preread", None)
        if not callable(preread):
            return PrereadBatch()
        try:
            raw = preread(reads)
        except Exception:  # noqa: BLE001 - pre-read failure never breaks the Ask turn
            LOG.warning("ask_preread: session preread failed", exc_info=True)
            return PrereadBatch(failed=[(n, dict(a), "preread_error") for n, a in reads])
        batch = _split_raw(reads, raw or ())
    if emit is not None:
        for event in batch.events:
            emit("call", {"tool": event.get("name"), "input": event.get("arguments")})
            emit("result", {"tool": event.get("name"), "error": False,
                            "result": event.get("result")})
    return batch


def run_on_session(session: Any, reads: Sequence[tuple[str, Mapping[str, Any]]],
                   emit: Optional[Callable[[str, Mapping[str, Any]], None]] = None
                   ) -> list[dict[str, Any]]:
    """Compatibility wrapper returning valid pre-read events from ``start_on_session``."""
    return start_on_session(session, reads, emit=emit).events
