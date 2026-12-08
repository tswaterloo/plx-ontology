"""``plx.sql``'s search legs: their safety ceilings (``operating.runaway``), each statement's budget inside
its ``plx.search`` leg, and the gaps that say what a limit cut or a failure left unread.

Every bound here is a ceiling that only stops a stalled read; what it cuts is said (a gap:
``unread_gaps``, ``apply_subleg_gaps``), so "not read" is never "nothing found", and found
hits are never dropped. ``operating.ontology_tools_sql`` reads these and re-exports them.
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Mapping, Optional, Sequence

from operating.ontology_tools_identity import ToolError
from operating.runaway import RUNAWAY_MS, RUNAWAY_SECONDS

# Owner 12-08 ("no caps on anything except permissions"): every bound below is the one
# safety ceiling ``operating.runaway`` (30 min a statement or wait), far above any healthy
# read, so a read runs to its end and only a runaway or a hung socket is stopped; what that
# stops is said (a gap), and found hits are never dropped. The reserves are no ceilings:
# they keep room inside a leg for the steps after a wait.
# Waits for the first-page attachment pass (started beside comms.words) and an a1: page
ATTACH_WAIT_FULL_SECONDS = RUNAWAY_SECONDS
ATTACH_WAIT_FEW_SECONDS = RUNAWAY_SECONDS
# the first-page attachment pass's own statement limit and wall-clock walk
ATTACH_FIRST_MS = RUNAWAY_MS
ATTACH_PAGE_SECONDS = RUNAWAY_SECONDS
# one widening read (``_comms_widened``) and the files' names-only any-word read
WIDEN_MS = RUNAWAY_MS
SP_NAMES_MS = RUNAWAY_MS
# The meaning ranking (``_meaning_started``) is waited for until it answers (never past the
# leg's own deadline less what the leg still reads after it: LEG_RESERVE_SECONDS, the
# any-word read ANY_WORD_RESERVE_SECONDS, a count's COUNT_RESERVE_SECONDS). Less than
# MEANING_WAIT_FLOOR left: not waited for, said as an informational gap.
MEANING_WAIT_SECONDS = RUNAWAY_SECONDS
MEANING_WAIT_FLOOR = 0.25
LEG_RESERVE_SECONDS = 1.5
ANY_WORD_RESERVE_SECONDS = 15.0
COUNT_RESERVE_SECONDS = 20.0
# the records leg's statements and each of its sub-legs
RECORDS_MS = RUNAWAY_MS
RECORDS_SUBLEG_MS = RUNAWAY_MS
# the total count of a full page (``_comms_count``)
COUNT_SECONDS = RUNAWAY_SECONDS
# SharePoint's file-text pass and its any-word pass; a statement with less than SP_MIN_MS
# left in its leg is not started (its step is said skipped)
SP_TEXT_MAX_MS = RUNAWAY_MS
SP_ANY_TEXT_MAX_MS = RUNAWAY_MS
SP_MIN_MS = 300
# the files-only any-word read (``_comms_widened``): the newest this many files holding
# any query word, ranked by how many of the words each holds. KEPT, said in the result:
# a fallback only when no file holds every word; ranking every file holding any word reads
# their chunks' text and needs a ranking in SQL first (residual, KNOWN-GAPS A18)
SP_ANY_FILES = 200

# ``SqlTool._read``'s statement ceiling (``PLX_SQL_READ_TIMEOUT_MS`` overrides; 0: none)
SQL_READ_TIMEOUT_ENV = "PLX_SQL_READ_TIMEOUT_MS"
SQL_READ_TIMEOUT_MS_DEFAULT = RUNAWAY_MS
# the word pass's own statement limit, inside its leg
COMMS_MAIL_TIMEOUT_MS_DEFAULT = RUNAWAY_MS
COMMS_SOURCE_TIMEOUT_MS_DEFAULT = RUNAWAY_MS


def _parse_timeout_ms(raw: Any, default: int, *, min_ms: int = 100, max_ms: int = RUNAWAY_MS) -> int:
    if raw is None or str(raw).strip() == "":
        return default
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if val == 0:
        return 0
    if val < 0:
        return default
    return max(min_ms, min(max_ms, val))


def _sql_read_timeout_ms(environ: Mapping[str, str] = os.environ) -> int:
    """``SqlTool._read()``'s statement ceiling in milliseconds (default ``RUNAWAY_MS``)."""
    return _parse_timeout_ms(environ.get(SQL_READ_TIMEOUT_ENV), SQL_READ_TIMEOUT_MS_DEFAULT)


def _comms_pg_timeout_ms(has_mail: bool, environ: Mapping[str, str] = os.environ) -> int:
    """Per-source PG ``statement_timeout`` for ``_comms_search``:
    ``COMMS_MAIL_TIMEOUT_MS_DEFAULT`` for ``graph_mail`` legs (inside ``plx.search``'s mail
    leg deadline) and ``COMMS_SOURCE_TIMEOUT_MS_DEFAULT`` for SharePoint/Teams-only legs
    (inside the non-mail leg deadline)."""
    if has_mail:
        return _parse_timeout_ms(
            environ.get("PLX_SEARCH_MAIL_PG_TIMEOUT_MS"), COMMS_MAIL_TIMEOUT_MS_DEFAULT
        )
    return _parse_timeout_ms(
        environ.get("PLX_SEARCH_PG_TIMEOUT_MS"), COMMS_SOURCE_TIMEOUT_MS_DEFAULT
    )


def _leg_wait(reserve: float) -> float:
    """Seconds a meaning wait inside a ``plx.search`` leg may take: at most
    MEANING_WAIT_SECONDS, never more than the leg's remaining time less ``reserve``
    (``plug.leg_remaining``); outside a leg (a direct call) MEANING_WAIT_SECONDS."""
    from operating.search import plug
    left = plug.leg_remaining()
    if left is None:
        return MEANING_WAIT_SECONDS
    return max(0.0, min(MEANING_WAIT_SECONDS, left - reserve))


def _step_ms(most_ms: int, until: Optional[float] = None) -> Optional[int]:
    """A statement's limit (ms) inside a ``plx.search`` leg: at most ``most_ms``, never past
    ``until`` (a step's own end, monotonic) nor the leg's deadline less LEG_RESERVE_SECONDS;
    None when less than SP_MIN_MS is left (the statement is not started: its step is
    skipped and said). Outside a leg and a step: ``most_ms``."""
    from operating.search import plug
    lefts = [t for t in (None if until is None else until - time.monotonic(),
                         None if plug.leg_remaining() is None
                         else plug.leg_remaining() - LEG_RESERVE_SECONDS) if t is not None]
    if not lefts:
        return most_ms
    ms = min(most_ms, int(min(lefts) * 1000))
    return ms if ms >= SP_MIN_MS else None


def _limit_records(pg: Any) -> None:
    """A records sub-leg statement's limit: ``RECORDS_SUBLEG_MS`` inside the records leg's
    deadline; no time left: SP_MIN_MS, so it ends at once and is said a timeout."""
    from operating.runaway import cap_ms
    pg.execute(f"SET LOCAL statement_timeout = '{cap_ms(_step_ms(RECORDS_SUBLEG_MS) or SP_MIN_MS)}ms'")


def _limit(pg: Any, most_ms: int, until: Optional[float] = None) -> None:
    """``SET LOCAL statement_timeout`` to ``_step_ms``; no time left: ToolError timeout,
    before any statement runs (the caller says the step was not read)."""
    ms = _step_ms(most_ms, until)
    if ms is None:
        raise ToolError("timeout", "no time was left in the search leg for this step")
    from operating.runaway import cap_ms
    pg.execute(f"SET LOCAL statement_timeout = '{cap_ms(ms)}ms'")


def classify_subleg_error(exc: BaseException, leg: str,
                          timeouts: list[str] | None,
                          failures: list[str] | None = None) -> None:
    """Record a records_search sub-leg timeout or DB error instead of silently returning []."""
    sqlstate = getattr(exc, "sqlstate", None)
    # Missing optional table/extension/column on minimal test fixtures is not a timeout/failure.
    if sqlstate in ("42P01", "42883", "42703"):
        return
    msg = (str(exc).splitlines() or [""])[0]
    low = msg.lower()
    name = type(exc).__name__.lower()
    is_timeout = (
        sqlstate == "57014"
        or "querycanceled" in name
        or "timeout" in name
        or "statement timeout" in low
        or "canceling statement" in low
        or "timed out" in low
        or (isinstance(exc, ToolError) and exc.code in ("timeout", "query_timeout"))
    )
    logging.getLogger("operating.ontology_tools_sql").warning(
        "records_search sub-leg %s %s: %s",
        leg, "timed out" if is_timeout else "failed", msg,   # its whole first line
    )
    if is_timeout:
        if timeouts is not None and leg not in timeouts:
            timeouts.append(leg)
    else:
        if failures is not None and leg not in failures:
            failures.append(leg)


def _where_cut() -> str:
    """Why a cut happened on the live primary (``runaway``): said beside the gap."""
    from operating import runaway
    primary, why = runaway.on_primary()
    if not primary:
        return ""
    return ("; the standby copy was not available" + (f" ({why})" if why else "")
            + ", so this ran on the live database, where one statement may run "
            f"{int(runaway.PRIMARY_SECONDS // 60)} minutes")


def apply_subleg_gaps(out: dict[str, Any], subject: str,
                      timeouts: Sequence[str], failures: Sequence[str]) -> dict[str, Any]:
    gaps = list(out.get("gaps") or [])
    if timeouts:
        legs = list(dict.fromkeys(timeouts))
        gaps.append({
            "state": "unknown",
            "reason": "query_timeout",
            "subject": subject,
            "detail": (
                f"{subject} search sub-leg(s) timed out ({', '.join(legs)}); "
                "results may be incomplete" + _where_cut()
            ),
        })
        out["timed_out_sources"] = list(dict.fromkeys([*(out.get("timed_out_sources") or ()), subject]))
        comp = dict(out.get("completeness") or {})
        comp["complete"] = False
        comp.setdefault("reason", "query_timeout")
        out["completeness"] = comp
    if failures:
        legs = list(dict.fromkeys(failures))
        gaps.append({
            "state": "unknown",
            "reason": "query_failed",
            "subject": subject,
            "detail": (
                f"{subject} search sub-leg(s) failed ({', '.join(legs)}); "
                "results may be incomplete"
            ),
        })
        comp = dict(out.get("completeness") or {})
        comp["complete"] = False
        comp.setdefault("reason", "query_failed")
        out["completeness"] = comp
    out["gaps"] = gaps
    return out


# the parts of a search whose rows only widen a complete word match (``unread_gaps``)
OPTIONAL_PARTS = frozenset({"meaning ranking"})


def unread_gaps(out: dict[str, Any], unread: Sequence[tuple[str, str, bool]]) -> dict[str, Any]:
    """``out`` with a gap per source for each part of it this search did not read
    (``unread``: source, part, timed out), as the records leg says its sub-legs'
    (``apply_subleg_gaps``: the gap, ``timed_out_sources``, completeness), so the
    answer can say "not read" where it would otherwise read "nothing found". An optional
    part (``OPTIONAL_PARTS``: its rows only widen a complete word match) is an
    informational gap (``search_partial``, as ``plug.fallback_gap`` says a missing list):
    the read stays complete and no source is said timed out."""
    gaps = list(out.get("gaps") or [])
    for source, part, late in unread:
        if part in OPTIONAL_PARTS:
            gaps.append({"state": "unknown", "reason": "search_partial", "subject": source,
                         "detail": f"{source}: {part} not read ("
                         + ("past its time limit" if late else "failed")
                         + "); items close in meaning may be missing, the word matches "
                         "are complete"})
    out = {**out, "gaps": gaps}
    for source in dict.fromkeys(src for src, part, _ in unread
                                if part not in OPTIONAL_PARTS):
        parts = [(part, late) for src, part, late in unread
                 if src == source and part not in OPTIONAL_PARTS]
        out = apply_subleg_gaps(
            out, source, [part for part, late in parts if late],
            [part for part, late in parts if not late])
    return out
