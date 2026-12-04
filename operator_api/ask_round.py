"""Post-turn pass after an Ask session's answer (one definition for warm and deep sessions).

Only non-prose chart-block appends (``redone``) may run via ``redo``, bounded by
``rewrite_repair_seconds``. ``check`` runs strictly read-only and non-blocking (``send=False``)
for passive telemetry / chart emission. A check or chart redo failure keeps the answer intact."""
from __future__ import annotations

from dataclasses import replace
import inspect
import json
import logging
import os
import threading
import time
from typing import Any, Callable, Mapping, Optional, Sequence

from . import answer_cost as cost
from .charts import chart_blocks

LOG = logging.getLogger("operator_api.ask")

REWRITE_REPAIR_SECONDS_ENV = "PLX_ASK_REWRITE_REPAIR_SECONDS"
REWRITE_REPAIR_SECONDS = 25.0


def rewrite_repair_seconds(environ: Mapping[str, str] = os.environ) -> float:
    """Hard latency bound for a chart-redo turn (default 25 s)."""
    raw = str(environ.get(REWRITE_REPAIR_SECONDS_ENV) or "").strip()
    if not raw:
        return REWRITE_REPAIR_SECONDS
    try:
        val = float(raw)
        return val if val > 0 else REWRITE_REPAIR_SECONDS
    except ValueError:
        return REWRITE_REPAIR_SECONDS


class _CancelOr:
    """Cancel view that triggers when either the caller's ``cancel`` or ``local`` is set."""

    def __init__(self, primary: Optional[threading.Event], local: threading.Event) -> None:
        self._primary, self._local = primary, local

    def is_set(self) -> bool:
        return self._local.is_set() or (self._primary is not None and self._primary.is_set())


def redone(first: Any, again: Any) -> Any:
    """``first`` with the chart blocks of the session's reply to ``chart_redo``
    (``again``): its text and nothing else is added; the calls of both are its calls."""
    blocks = chart_blocks(str(again.final_text or ""))
    usage = {**first.usage, **cost.joined(first.usage, again.usage), "chart_redo": len(blocks)}
    return replace(first, events=[*first.events, *again.events], usage=usage,
                   final_text="\n\n".join([str(first.final_text or "").rstrip(), *blocks]))


class Rewrite(tuple):
    """A post-turn chart-redo action as ``(message, join)``, with ``why`` tags."""

    def __new__(cls, message: str, join: Callable[[Any, Any], Any],
                why: Sequence[str] = ()) -> "Rewrite":
        self = super().__new__(cls, (message, join))
        self.why = list(why)
        return self


def _going(session: Any, ran: Any, cancel: Optional[threading.Event], errored: bool) -> bool:
    return (bool(getattr(session, "alive", False)) and not errored
            and (ran.usage or {}).get("subtype") != "timeout"
            and not (cancel is not None and cancel.is_set()))


def _timed_turn(session: Any, message: str, cancel: Optional[threading.Event],
                limit: float, local: threading.Event) -> Any:
    """Run ``session.turn`` bounded by ``limit`` seconds; sets ``local`` and closes any
    live process handle on timeout."""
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
    """Bounded chart-block redo turn (``redone``)."""
    message, join = again if isinstance(again, tuple) else (again, redone)
    started = time.monotonic()
    limit = rewrite_repair_seconds()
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


def _takes(check: Callable[..., Any], name: str) -> bool:
    try:
        return name in inspect.signature(check).parameters
    except (TypeError, ValueError):
        return False


def _check(check: Callable[..., Any], ran: Any, host: Any, **told: Any) -> Any:
    """Invoke ``check(ran, host, ...)`` passively; failures keep the answer, logged."""
    try:
        kwargs = {
            k: v for k, v in told.items()
            if _takes(check, k) and (v if k != "send" else v is not None)
        }
        return check(ran, host, **kwargs)
    except Exception as err:  # noqa: BLE001 - checker failure keeps the answer
        LOG.warning(json.dumps({"ask_check_failed": type(err).__name__}))
        return None


def after(ran: Any, session: Any, *, redo: Optional[Callable[[Any], Any]] = None,
          check: Optional[Callable[..., Any]] = None, host: Any = None,
          cancel: Optional[threading.Event] = None, errored: bool = False) -> Any:
    """Non-mutating post-turn pass on ``ran``:

    Only non-prose chart-block appends (``join is redone``) may run via ``redo``, and
    ``check`` runs strictly read-only and non-blocking (``send=False``) for passive
    telemetry/shadow logging when enabled. A check failure keeps the answer, logged as
    ``ask_check_failed``."""
    again = redo(ran) if redo is not None and _going(session, ran, cancel, errored) else None
    if again:
        join = again[1] if isinstance(again, tuple) and len(again) >= 2 else redone
        if join is redone:
            ran = _rewrite(ran, session, again, cancel)
    if (check is not None and not errored
            and (ran.usage or {}).get("subtype") != "timeout"
            and not (cancel is not None and cancel.is_set())):
        _check(check, ran, host, send=False)
    return ran
