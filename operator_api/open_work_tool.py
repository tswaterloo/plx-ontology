"""The person's OWN built-up store of open work, read in one call (``store``): Assist's
open and unverified matters (``assist.matter_items``) of ALL ages as the person's own door
shows them, with the store's honest status. Home's needs-you list reads it
(``home_needs``). A store that is off for the person (no opt-in), stale or unreadable says
so in ``status`` and ``reason``, never an empty list in its place. The owner may name
another ``person`` (their own matters, as the owner's list shows every person's); anyone
else is refused.

(The Ask's ``plx.my_open_work`` tool that paged this store was removed 12-04: the Ask reads
through plx.sql and plx.search only.)
Evidence: isolated-fixture (``operator_api/tests/test_open_work_tool.py``)."""
from __future__ import annotations

import contextlib
import logging
import threading
import time
from typing import Any, Optional

LOG = logging.getLogger(__name__)
_OPEN_WORK_TTL_S = 15.0
_OPEN_WORK_STALE_S = 300.0
_OPEN_WORK_LOCK = threading.Lock()
_OPEN_WORK_CACHE: dict[tuple[Any, ...], tuple[float, int, dict[str, Any]]] = {}
_OPEN_WORK_INFLIGHT: dict[tuple[Any, ...], threading.Event] = {}


def _is_transient_pg_error(exc: BaseException) -> bool:
    name = type(exc).__name__
    if name in ("QueryCanceled", "OperationalError", "TimeoutError"):
        return True
    mod = type(exc).__module__ or ""
    return mod.startswith("psycopg") and isinstance(exc, TimeoutError)


def _door_mark_for(backend: Any, reader: Any) -> Optional[str]:
    doors = getattr(backend, "doors", None)
    fn = getattr(doors, "access_mark", None)
    if not callable(fn):
        return None
    try:
        mark = fn(reader)
        return mark if isinstance(mark, str) and mark else None
    except Exception:  # noqa: BLE001
        return None

def store(backend: Any, reader: Any, *, person: str = "") -> dict[str, Any]:
    """The person's own Assist store in one read, all ages: the raw matter rows and the store's honest status (never an empty list for off or unreadable)."""
    from operating import assist_matters as am
    from operating import autopilot_engine as ae
    from . import assist_routes as routes
    pool = routes._pool(backend)
    if pool is None:
        return {"status": "not_connected", "items": [],
                "reason": "Open work is temporarily unavailable; please try again shortly."}
    view_as = bool(getattr(getattr(reader, "session", None), "view_as", False))
    owner = False if view_as else bool(backend._apa_is_owner(reader))
    person = person.strip().lower()
    if person and not owner:
        return {"status": "refused", "items": [],
                "reason": "only the owner reads another person's matters"}
    ids = {person} if person else routes._ids(backend, reader)
    pools = set() if person else set(backend._apa_pools(reader))
    from operating.card_actions import JournalBroken
    try:
        rows = backend._apa_rows(backend._apa_state())
    except (OSError, ValueError, JournalBroken):
        LOG.warning("open work: the opt-in journal could not be read", exc_info=True)
        rows = None
    shown = am.shown_to(ids, rows=rows, draft=ae.load_draft())
    dmark = None if person else _door_mark_for(backend, reader)
    ver = int(getattr(backend, "_assist_drafts_ver", 0))
    owner_key = tuple(sorted(ids | pools))
    cache_key: Optional[tuple[Any, ...]] = (
        (id(backend), id(pool), getattr(reader, "key", None), dmark, owner_key, owner, shown)
        if not person and isinstance(dmark, str) and dmark
        else None
    )
    if cache_key is not None:
        while True:
            now = time.monotonic()
            with _OPEN_WORK_LOCK:
                hit = _OPEN_WORK_CACHE.get(cache_key)
                if hit is not None and hit[1] == ver and now - hit[0] < _OPEN_WORK_TTL_S:
                    return dict(hit[2])
                flight = _OPEN_WORK_INFLIGHT.get(cache_key)
                if flight is None:
                    flight = threading.Event()
                    _OPEN_WORK_INFLIGHT[cache_key] = flight
                    leader = True
                else:
                    leader = False
            if not leader:
                if not flight.wait(routes.FOLLOWER_WAIT_S):
                    with _OPEN_WORK_LOCK:
                        stale = _OPEN_WORK_CACHE.get(cache_key)
                    if stale is not None and time.monotonic() - stale[0] < _OPEN_WORK_STALE_S:
                        return {**stale[2], "status": "stale",
                                "reason": "the Assist store is still being read; showing recent items"}
                    return {"status": "unreadable", "items": [], "total": 0, "next": None, "older": 0,
                            "reason": "the Assist store is still being read; please try again shortly"}
                continue
            break

    result: Optional[dict[str, Any]] = None
    try:
        try:
            with contextlib.ExitStack() as pg_stack:
                pg = pg_stack.enter_context(pool.connection())
                routes._list_read_limits(pg)
                effective_shown = shown
                # Operators with open assist.matter_items in Postgres see their own door-checked
                # matters on Home Needs-you even if they have not opted into
                # autopilot writes (keep rows=None -> shown=None strictly fail-closed as opt_in_unreadable).
                if not owner and effective_shown is False and routes._has_open_matters(pg, ids | pools):
                    effective_shown = True
                result = am.as_items(pg, ids | pools, shown=effective_shown, owner_view=owner,
                                     everyone=False, all_ages=True, door=routes._door(backend, reader),
                                     names_of=routes._names_of(backend),
                                     pg_release=pg_stack.close)
        except Exception as exc:  # noqa: BLE001
            if not routes.list_read_failed(exc):
                raise
            LOG.warning("open work: matters read timed out or failed (%s)", type(exc).__name__,
                        exc_info=not _is_transient_pg_error(exc))
            if cache_key is not None:
                with _OPEN_WORK_LOCK:
                    stale = _OPEN_WORK_CACHE.get(cache_key)
                if stale is not None and time.monotonic() - stale[0] < _OPEN_WORK_STALE_S:
                    return {**stale[2], "status": "stale",
                            "reason": "the Assist store was temporarily busy; showing recent items"}
            return {"status": "unreadable", "items": [], "total": 0, "next": None, "older": 0,
                    "reason": "the Assist store timed out; please try again shortly"}
    finally:
        if cache_key is not None:
            with _OPEN_WORK_LOCK:
                _OPEN_WORK_INFLIGHT.pop(cache_key, None)
                if result is not None and isinstance(result, dict):
                    _OPEN_WORK_CACHE[cache_key] = (time.monotonic(), ver, dict(result))
                    if len(_OPEN_WORK_CACHE) > 256:
                        _OPEN_WORK_CACHE.pop(next(iter(_OPEN_WORK_CACHE)))
                flight.set()
    return result
