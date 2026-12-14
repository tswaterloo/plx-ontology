"""Where one tool call's time went, by phase (milliseconds; names and counts only).

A tool that runs several legs (``plx.search``: its mail/Teams statement, the documents
search, the records search, the full-text checks) records each with ``phase(name)``; the
MCP server opens one record per client call (``record()``) and sends it in the result's
``_meta`` (never in what the model reads), the tool gate keeps it on the call's timing
line and ``agent_session.attach_call_timing`` puts it on the call's event, so a run's log
says which leg took the time. Outside a record nothing is kept."""

from __future__ import annotations

import contextvars
import time
from contextlib import contextmanager, nullcontext
from typing import Any, Iterator, Mapping, Optional, Sequence

META_KEY = "phases"
# one call's whole time inside its host (``mcp_server``): what a gate's elapsed time adds
# to it is the wait for a free host
HOST_CALL = "host.call"
_CURRENT: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
    "plx_call_phases", default=None)


@contextmanager
def record() -> Iterator[dict]:
    """One call's phases: {name: [count, ms]} (filled by ``phase`` inside it)."""
    held: dict = {}
    token = _CURRENT.set(held)
    try:
        yield held
    finally:
        _CURRENT.reset(token)


@contextmanager
def phase(name: str) -> Iterator[None]:
    held = _CURRENT.get()
    started = time.perf_counter()
    try:
        yield
    finally:
        if held is not None:
            entry = held.setdefault(str(name)[:40], [0, 0])
            entry[0] += 1
            entry[1] += round((time.perf_counter() - started) * 1000)


# Only the Ask search callback opts in. Sibling search legs share the
# parent record but run in separate contexts.
_DOCUMENTS: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "plx_ask_documents", default=False)


@contextmanager
def documents_leg(ask: bool) -> Iterator[None]:
    token = _DOCUMENTS.set(ask and _CURRENT.get() is not None)
    try:
        yield
    finally:
        _DOCUMENTS.reset(token)


def document_phase(name: str) -> Any:
    """Fixed phase labels only. No arguments, source names or result data."""
    return phase("documents." + name) if _DOCUMENTS.get() else nullcontext()


def waited(event: Mapping[str, Any]) -> Optional[int]:
    """How long one call event (``type`` tool_call) waited for a free tool host: its elapsed
    time at the gate less its time in the host (``HOST_CALL``); None when the host did not
    say it."""
    phases = event.get("phases") if isinstance(event.get("phases"), Mapping) else {}
    took = phases.get(HOST_CALL)
    if not (isinstance(took, (list, tuple)) and len(took) == 2
            and isinstance(took[1], (int, float)) and isinstance(event.get("elapsed_ms"), int)):
        return None
    return max(0, int(event["elapsed_ms"] - took[1]))


def waited_total(events: Sequence[Mapping[str, Any]]) -> Optional[int]:
    """A session's calls' waits for a free tool host, summed (``waited``); None when no call
    said its host time."""
    got = [w for e in events if e.get("type") == "tool_call" for w in (waited(e),)
           if w is not None]
    return sum(got) if got else None
