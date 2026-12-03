"""Weekly-review archive grant stability, fail-closed stale-while-revalidate, and
anchored in-flight ETA tracking.

Extracted from ``operator_api.briefs`` so the weekly review never traps readers on a
10-minute blank skeleton when a stored review for the same reader and ACL already exists
in ``weekly-reviews.sqlite``, and so ``ready_about`` stays anchored to the actual
in-flight build start time instead of sliding forward on every poll.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import logging
import sqlite3
import threading
from typing import Any, Callable, Mapping, Optional, Tuple

from operating import briefs as br

LOG = logging.getLogger("operator_api.briefs")

# Stale orphaned ETA entries (when a reading response was polled without an active build
# still running) expire after this floor or 3x usual build duration.
_ORPHAN_ETA_MIN_SECONDS = 3600.0


def _stable_policy_digest(policy: Any, gated: Any) -> str:
    """Reader-scoped policy digest that does not rotate on unrelated delta churn
    (matching ``WorkspaceBackend._access_job`` and ``backend_pages._reader_match``):
    full readers drop ``FULL_READER_MOVING_PARTS``; staff readers drop ``OTHERS_PARTS``
    when ``audiences_reach`` and ``audiences_held`` are present. Falls back to
    ``_fingerprint(policy, gated)`` for minimal policy stubs in tests."""
    from operating.pg.permissions import _fingerprint, policy_parts
    from .backend import FULL_READER_MOVING_PARTS
    from .backend_pages import OTHERS_PARTS, REACH_PART

    full = getattr(policy, "unrestricted", False) is True
    try:
        parts = policy_parts(policy, gated)
    except (AttributeError, TypeError):
        return str(_fingerprint(policy, gated))
    if full:
        parts = tuple(p for p in parts if p[0] not in FULL_READER_MOVING_PARTS)
    else:
        names = {p[0] for p in parts}
        if REACH_PART in names and "audiences_held" in names:
            parts = tuple(p for p in parts if p[0] not in OTHERS_PARTS)
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def acl_grant_key(view: Any, held: frozenset[str]) -> Optional[str]:
    """The reader's ACL grant digest (policy, owner-open flag, people-exclusion rule
    stamp, and held markings) without delta ``covered_ver`` churn. Fails closed to None
    whenever policy or exclusion state is unreadable."""
    try:
        from operating.pg.permissions import exclusion_rule_stamp, exclusion_set_stamp
        if exclusion_set_stamp() == ["unreadable"]:
            LOG.info("weekly review not kept: people exclusion set unreadable")
            return None
        gated, policy = view.access.reader_policy()
        parts = [
            _stable_policy_digest(policy, gated),
            str(bool(getattr(policy, "unrestricted", False))),
            str(exclusion_rule_stamp()),
            ",".join(sorted(held)),
        ]
    except Exception as error:  # noqa: BLE001 - an undecidable grant keeps nothing
        LOG.info("weekly review not kept: grant undecided (%s)", type(error).__name__)
        return None
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


def grant_key(view: Any, held: frozenset[str], version: str) -> Optional[str]:
    """Versioned archive grant key ``<version>:<acl_digest>`` (None fails closed)."""
    acl = acl_grant_key(view, held)
    return None if acl is None else f"{version}:{acl}"


def _acl_suffix(grant: Optional[str]) -> Optional[str]:
    """Extract the ``acl_digest`` from a ``<version>:<acl_digest>`` key; None for legacy
    unversioned keys (which never match stale-while-revalidate: fail closed)."""
    if not isinstance(grant, str) or ":" not in grant:
        return None
    _ver, acl = grant.split(":", 1)
    return acl if len(acl) == 64 else None


def has_archive_row(archive: Any, reader: str, week: date) -> bool:
    """Cheap read-only check for whether ``archive`` holds any row for ``(reader, week)``.
    Returns False without creating files or touching workers when no row exists."""
    path = getattr(archive, "path", None)
    if path is None or not path.is_file():
        return False
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
        try:
            row = conn.execute(
                "SELECT 1 FROM weeks WHERE reader = ? AND week = ? LIMIT 1",
                (reader, week.isoformat()),
            ).fetchone()
            return row is not None
        finally:
            conn.close()
    except sqlite3.Error as error:
        LOG.debug("weekly archive probe failed (%s)", type(error).__name__)
        return False


def read_archive_swr(
    archive: Any,
    reader: str,
    week: date,
    grant: Optional[str],
    decide: Any,
) -> Optional[Tuple[str, dict[str, Any]]]:
    """Read ``(reader, week)`` from ``archive`` strictly fail-closed on ACL and item
    access:

    * ``("fresh", raw)`` when ``grant_key == grant`` and every cited handle opens via
      ``decide(handles)``.
    * ``("stale", raw)`` when only the archive format version prefix differs while the
      reader's ACL digest (``:<acl_digest>``) is identical AND every cited handle still
      opens via ``decide(handles)``.
    * ``None`` on any miss, ACL mismatch, legacy unversioned grant, unreadable store,
      missing ``decide``, or refused handle.
    """
    if not grant or archive is None:
        return None
    exact = archive.get(reader, week, grant, decide)
    if exact is not None:
        return ("fresh", exact)
    want_acl = _acl_suffix(grant)
    if want_acl is None:
        return None
    path = getattr(archive, "path", None)
    if path is None or not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
        try:
            row = conn.execute(
                "SELECT grant_key, stored_at, body FROM weeks WHERE reader = ? AND week = ?",
                (reader, week.isoformat()),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as error:
        LOG.debug("weekly archive stale read failed (%s)", type(error).__name__)
        return None
    if row is None:
        return None
    stored_grant, stored_at, body = row
    if _acl_suffix(stored_grant) != want_acl:
        return None
    try:
        raw = json.loads(body)
    except (TypeError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    handles = br.WeeklyArchive.handles(raw)
    if handles:
        if decide is None:
            return None
        try:
            decided = decide(handles)
        except Exception as error:  # noqa: BLE001 - fail closed when access cannot be decided
            LOG.info("weekly archive stale decide failed (%s)", type(error).__name__)
            return None
        if not isinstance(decided, Mapping) or any(h not in decided or decided[h] is not None for h in handles):
            return None
    return ("stale", dict(raw, stored_at=stored_at))


def week_slot(reader_key: str, week: Optional[date], today: Optional[date] = None) -> tuple[str, str]:
    """Canonical ``(reader_key, monday_iso)`` slot for weekly review build tracking."""
    ref = today or date.today()
    monday = br.week_of(week) if week else br.week_of(ref) - timedelta(days=7)
    return (reader_key, monday.isoformat())


def _eta_state(host: Any) -> tuple[threading.Lock, dict[tuple[str, str], datetime], set[tuple[str, str]]]:
    lock = host.__dict__.get("_weekly_eta_lock")
    if lock is None:
        lock = threading.Lock()
        host.__dict__["_weekly_eta_lock"] = lock
    began = host.__dict__.setdefault("_weekly_began_utc", {})
    active = host.__dict__.setdefault("_weekly_active", set())
    return lock, began, active


def mark_began(host: Any, reader_key: str, week: Optional[date], *,
               now: Optional[datetime] = None, active: bool = True) -> datetime:
    """Anchor the start timestamp for ``(reader_key, week)`` if not already anchored, and
    optionally mark an active build in progress."""
    slot = week_slot(reader_key, week)
    stamp = now or datetime.now(timezone.utc)
    lock, began, inflight = _eta_state(host)
    with lock:
        if active:
            inflight.add(slot)
        return began.setdefault(slot, stamp)


def clear_began(host: Any, reader_key: str, week: Optional[date], *,
                clear_active: bool = True) -> None:
    """Clear the anchored start timestamp once a build finishes or a non-reading brief is
    served."""
    slot = week_slot(reader_key, week)
    lock, began, inflight = _eta_state(host)
    with lock:
        if clear_active:
            inflight.discard(slot)
        began.pop(slot, None)


def anchored_ready_about(
    host: Any,
    reader_key: str,
    week: Optional[date],
    usual_seconds: Optional[float],
    *,
    now: Optional[datetime] = None,
) -> Optional[str]:
    """Return a stable UTC ISO ``ready_about`` anchored to the build's start time.

    * Anchors the start time on the first call for ``(reader_key, week)`` if the
      background worker has not entered ``weekly_review`` yet, so repeated polls return
      the exact same ``ready_about`` instead of sliding forward by ``+usual_seconds``.
    * Returns ``None`` before any build time has been measured, or once ``now >= eta``
      (never slides forward to ``now`` or shows an expired past ETA).
    """
    if usual_seconds is None:
        return None
    cur = now or datetime.now(timezone.utc)
    slot = week_slot(reader_key, week)
    lock, began, inflight = _eta_state(host)
    with lock:
        started = began.get(slot)
        if started is not None and slot not in inflight:
            max_orphan = max(usual_seconds * 3.0, _ORPHAN_ETA_MIN_SECONDS)
            if (cur - started).total_seconds() > max_orphan:
                started = None
                began.pop(slot, None)
        if started is None:
            started = cur
            began[slot] = started
    eta = started + timedelta(seconds=usual_seconds)
    if cur >= eta:
        return None
    return eta.isoformat(timespec="seconds")


def fast_archive_worker(host: Any) -> Any:
    """Pick the fastest available read worker (never ``weekly_jobs``) for a quick
    archive lookup + ``decide(handles)`` check; None on minimal test doubles."""
    for name in ("check_worker", "access_worker", "reads"):
        worker = getattr(host, name, None)
        if worker is None or not callable(getattr(worker, "run", None)):
            continue
        stopped = getattr(worker, "stopped", None)
        if stopped is not None and callable(getattr(stopped, "is_set", None)) and stopped.is_set():
            continue
        return worker
    return None


def read_archive_on_view(
    view: Any,
    week: date,
    archive: Any,
    reader_key: str,
    *,
    held_fn: Callable[[Any], Optional[frozenset[str]]],
    grant_fn: Callable[[Any, frozenset[str]], Optional[str]],
    decide_fn: Callable[[Any], Any],
) -> Optional[Tuple[str, dict[str, Any]]]:
    """Run ``read_archive_swr`` inside ``view._request()``; returns ``("fresh"|"stale", raw)``
    or None."""
    held = held_fn(view)
    if held is None:
        return None
    decide = decide_fn(view)
    with view._request():
        grant = grant_fn(view, held)
        if not grant:
            return None
        return read_archive_swr(archive, reader_key, week, grant, decide)


def fast_archive_hit(
    host: Any,
    reader: Any,
    start: date,
    archive: Any,
    *,
    held_fn: Callable[[Any], Optional[frozenset[str]]],
    grant_fn: Callable[[Any, frozenset[str]], Optional[str]],
    decide_fn: Callable[[Any], Any],
) -> Optional[Tuple[str, dict[str, Any]]]:
    """Attempt an immediate fast-worker archive read for a finished week, bypassing
    ``weekly_jobs`` so stored reviews never wait behind queued 10-minute builds."""
    if archive is None or not has_archive_row(archive, reader.key, start):
        return None
    worker = fast_archive_worker(host)
    if worker is None:
        return None
    try:
        return worker.run(
            reader,
            lambda view: read_archive_on_view(
                view, start, archive, reader.key,
                held_fn=held_fn, grant_fn=grant_fn, decide_fn=decide_fn,
            ),
            timeout=5.0,
            priority=-1,
        )
    except Exception as error:  # noqa: BLE001 - fall through to full weekly run
        LOG.debug("weekly archive fast read fell back (%s)", type(error).__name__)
        return None


def refresh_archive_bg(
    host: Any,
    reader: Any,
    week: Optional[date],
    start: date,
    archive: Any,
    *,
    build_fn: Callable[[Any], Any],
) -> bool:
    """Queue one deduplicated background rebuild on ``weekly_jobs`` when a same-ACL
    older-version archive row is served stale-while-revalidate."""
    if archive is None:
        return False
    lock = host.__dict__.get("_weekly_bg_lock")
    if lock is None:
        lock = threading.Lock()
        host.__dict__["_weekly_bg_lock"] = lock
    inflight = host.__dict__.setdefault("_weekly_bg_inflight", set())
    slot = (reader.key, start.isoformat())
    with lock:
        if slot in inflight:
            return False
        inflight.add(slot)

    def job(view: Any) -> None:
        try:
            build_fn(view)
        except Exception as error:  # noqa: BLE001 - retried on next open
            logging.getLogger("operator_api.warm").info(
                "weekly review background refresh failed: %s", type(error).__name__,
            )
        finally:
            with lock:
                inflight.discard(slot)

    submit = getattr(host, "weekly_submit", None)
    warmer = getattr(host, "reads", None)
    if callable(submit) and warmer is not None:
        try:
            submit(reader, job, warmer)
            return True
        except Exception as error:  # noqa: BLE001 - fall back cleanly
            logging.getLogger("operator_api.warm").info(
                "weekly review background submit failed: %s", type(error).__name__,
            )
    with lock:
        inflight.discard(slot)
    return False
