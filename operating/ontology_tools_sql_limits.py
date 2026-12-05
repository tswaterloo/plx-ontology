"""``plx.sql``'s search legs: their time and scan ceilings, each statement's budget inside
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

# Every bound below is a
# ceiling that only stops a stalled read (a healthy read returns when done), set five times
# its 12-04 value so a search under load finishes instead of returning partial, each inside
# its leg's deadline (``ontology_tools_search``: 90 s mail, 75 s the other sources, 100 s
# outer); whatever is still cut is said (a gap), and found hits are never dropped.
# Waits for the optional first-page attachment pass (already started in parallel with
# comms.words): shorter when exact lexical hits already exist (not few); explicit a1:
# pagination reads to ATTACH_PAGE_SECONDS.
ATTACH_WAIT_FULL_SECONDS = 7.5
ATTACH_WAIT_FEW_SECONDS = 15.0
# the first-page attachment pass's own statement limit and wall-clock walk, and an a1: page's
ATTACH_FIRST_MS = 12500
ATTACH_PAGE_SECONDS = 50.0
# one widening read's budget (``_comms_widened``: mail and Teams any-word and meaning rows;
# the meaning rows read beside the word passes, ``_meaning_rows``), and the files' names-only
# any-word read after their text read ran past its own
WIDEN_MS = 25000
SP_NAMES_MS = 7500
# The meaning ranking (``_meaning_started``, one per search call) is waited for at most
# MEANING_WAIT_SECONDS (12-04: the ranking took median 5.0 s, p90 5.6 s; the 0.5 s / 2.5 s
# waits it replaces dropped it on nearly every search, 0 of 640 hits came from meaning),
# and never past the search leg's own deadline (``plug.leg_remaining``: 90 s mail, 75 s
# files) less what the leg still reads after it: LEG_RESERVE_SECONDS (the meaning rows, the
# merge), ANY_WORD_RESERVE_SECONDS when few rows held every word (the any-word read that
# answers when the ranking does not) and COUNT_SECONDS when a full page is counted. Less
# than MEANING_WAIT_FLOOR left: not waited for. Not had: an informational gap (its rows are
# optional, ``WIDENED_REASONS``), never "incomplete".
MEANING_WAIT_SECONDS = 25.0
MEANING_WAIT_FLOOR = 0.25
LEG_RESERVE_SECONDS = 1.5
ANY_WORD_RESERVE_SECONDS = 15.0
# the records leg's statements (``records_search``): its label read, and each of its
# sub-legs (stems, typed, close, chunks, meetings), each never past the records leg's
# deadline (``_step_ms``; past it a sub-leg ends at once and is said, ``query_timeout``)
RECORDS_MS = 40000
RECORDS_SUBLEG_MS = 20000
# the total count of a full page (``_comms_count``): its statement's own limit
COUNT_SECONDS = 20.0
# SharePoint's file-text pass (the second pass of a files-only search, after the <20 ms
# name and folder pass): 12-04 its statement took 1.8 s warm, 8.6 s cold for a one-word
# query (373,804 files, 1.22M chunks). Inside the 75 s files leg it gets up to
# SP_TEXT_MAX_MS (over three times the cold cost), never past the leg's deadline less
# LEG_RESERVE_SECONDS; the any-word pass over file text that follows when no file holds
# every word gets up to SP_ANY_TEXT_MAX_MS of what is left, as ONE budget for all its
# statements (each gets what is left of it). Past either: a gap, said. A statement with less
# than SP_MIN_MS left is not started (``_step_ms``): its step is skipped, said.
SP_TEXT_MAX_MS = 30000
SP_ANY_TEXT_MAX_MS = 15000
SP_MIN_MS = 300
# the files-only any-word read (``_comms_widened``): the newest this many files holding
# any query word, ranked by how many of the words each holds (name, folder and text); one
# fixed read, so a continuation page ranks the same rows in the same order. Kept (12-04):
# a fallback only when no file holds every word; ranking every file holding any word reads
# their chunks' text (200 files: 22-262 ms; a common word's ~10^5 of 373,357 files would
# not finish inside the leg), so its depth stays until that ranking is done in SQL
SP_ANY_FILES = 200

# Hard interactive statement timeout for ``SqlTool._read`` (Wave 23B): prevents unindexed
# ``attachments`` / ``emails`` ILIKE scans from hanging 12+ minutes while giving normal
# interactive SQL reads plenty of headroom (default 25 s, overridable via
# ``PLX_SQL_READ_TIMEOUT_MS``; explicit ``0`` disables).
SQL_READ_TIMEOUT_ENV = "PLX_SQL_READ_TIMEOUT_MS"
SQL_READ_TIMEOUT_MS_DEFAULT = 25000
# the word pass's own statement limit, inside its leg (90 s mail, 75 s the other sources)
COMMS_MAIL_TIMEOUT_MS_DEFAULT = 80000
COMMS_SOURCE_TIMEOUT_MS_DEFAULT = 65000


def _parse_timeout_ms(raw: Any, default: int, *, min_ms: int = 100, max_ms: int = 300_000) -> int:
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
    """Interactive ``SqlTool._read()`` statement timeout in milliseconds (default 25000 ms)."""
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
    pg.execute(f"SET LOCAL statement_timeout = '{_step_ms(RECORDS_SUBLEG_MS) or SP_MIN_MS}ms'")


def _limit(pg: Any, most_ms: int, until: Optional[float] = None) -> None:
    """``SET LOCAL statement_timeout`` to ``_step_ms``; no time left: ToolError timeout,
    before any statement runs (the caller says the step was not read)."""
    ms = _step_ms(most_ms, until)
    if ms is None:
        raise ToolError("timeout", "no time was left in the search leg for this step")
    pg.execute(f"SET LOCAL statement_timeout = '{ms}ms'")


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
                "results may be incomplete"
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
