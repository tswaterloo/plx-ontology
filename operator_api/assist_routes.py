"""Assist's routes (ASSIST specs 2.3): the person's list read from matters
(``operating.assist_matters``), and the item actions on a matter. ``app.py`` is over its size
cap, so the routes live here and ``install`` registers them before the queue's own item
routes: a matter id (24 hex characters, the ``matter`` path convertor) is answered here, any
other item id (a queue item, ``ap_...``) falls through to the queue's routes unchanged.

* ``GET /api/autopilot/drafts``: the reader's open and unverified matters (``as_items``: 14
  days by basis, ``older`` counts the rest, ``all_ages=true`` lists them all), each through
  the reader's door (audiences, markings, every cited handle, decided once for the list);
  ``status`` off when they are not shown (no opt-in), stale when the matters cycle stopped.
  The owner reads every person's, marked "not shown to staff".
* ``POST /api/autopilot/items/{id}/draft``: draft on request (a ``requested`` log row; the
  drafting worker serves requests first) -> ``{"status": "working"}``.
* ``decision`` / ``reply-from-line`` / ``hand`` / ``take`` on a matter: a matter made from a
  queue item acts on that item through the queue's own handler (its ``legacy_item_id``); any
  other matter takes the person's row in the log (``closed`` with the decision, or
  ``person_line``), which the next cycle applies. Hand passes a matter to a validated colleague
  in ``handed.jsonl``; take of a matter that came from no queue item is refused, said.

Nothing here sends or writes anywhere but ``assist.matter_log`` (append only: the API's role
may do nothing else to the Assist tables)."""
from __future__ import annotations

import datetime as dt
from operating.crypto.comms import relation as _comms_rel

from concurrent.futures import ThreadPoolExecutor
import contextlib
from datetime import datetime, timedelta, timezone
import json
import logging
import re
import threading
import time
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from fastapi import Depends
from pydantic import BaseModel, Field
from starlette.convertors import Convertor, register_url_convertor

from . import models as m
from .auth import Reader
from .errors import UserFacing
from .service_login import refuse_walk

LOG = logging.getLogger(__name__)


class MatterId(Convertor):
    regex = "[0-9a-f]{24}"

    def convert(self, value: str) -> str:
        return value

    def to_string(self, value: str) -> str:
        return value


register_url_convertor("matter", MatterId())

_ERR = {401: {"model": m.ErrorResponse}, 404: {"model": m.ErrorResponse},
        409: {"model": m.ErrorResponse}, 422: {"model": m.ErrorResponse}}


def _pool(backend: Any) -> Any:
    pool = getattr(getattr(backend, "memory", None), "pool", None)
    if pool is not None:
        return pool
    if getattr(backend, "pg_dsn", None) and callable(getattr(backend, "pg", None)):
        try:
            return backend.pg()
        except Exception:  # noqa: BLE001
            return None
    return None


def _bump_assist_drafts(backend: Any) -> None:
    """Advance the in-process Assist drafts cache version so the next ``GET /api/autopilot/drafts``
    sees matter/queue writes immediately."""
    lock = getattr(backend, "_lock", None)
    if lock is not None:
        with lock:
            backend._assist_drafts_ver = int(getattr(backend, "_assist_drafts_ver", 0)) + 1
    else:
        backend._assist_drafts_ver = int(getattr(backend, "_assist_drafts_ver", 0)) + 1


def _door(backend: Any, reader: Reader) -> Callable[[Sequence[Mapping[str, Any]]], set]:
    """The reader's door over a whole list at once: the grant read once, items pre-filtered
    by audience and marking before deciding cited handles in one call
    (``autopilot_reading.may_show`` per item; fail closed)."""
    from operating.autopilot_reading import audiences_readable, may_show

    def decide_all(may_read: Any, held: Any, decide: Any, items: Sequence[Mapping]) -> set:
        held_set = set(held)
        eligible: list[Mapping[str, Any]] = []
        for i in items:
            try:
                if audiences_readable(
                    i["audiences"], may_read, mail_handle_groups=i.get("mail_handle_groups")
                ) and set(i["markings"]) <= held_set:
                    eligible.append(i)
            except Exception:  # noqa: BLE001 - undecidable item is not shown (fail closed)
                continue
        if not eligible:
            return set()
        cited = sorted({h for i in eligible for h in i["citations"]})
        try:
            refused = decide(cited) if cited else {}
        except Exception:  # noqa: BLE001 - undecidable: nothing is shown, said in the log
            LOG.warning("assist list: the door could not decide %d handles", len(cited))
            return set()
        allowed_ids: set[str] = set()
        for i in eligible:
            if may_show(i, may_read=may_read, held=held_set, refused=refused, cited=i["citations"]):
                allowed_ids.add(i["item_id"])
                # Never expose another employee's mailbox handle on an allowed shared email:
                # keep only handles the door decided readable for this reader.
                if isinstance(i, dict) and i.get("mail_handle_groups") and isinstance(refused, Mapping):
                    i["citations"] = [h for h in i["citations"] if h in refused and refused[h] is None]
        return allowed_ids

    def door(items: Sequence[Mapping[str, Any]]) -> set:
        grant = getattr(backend, "autopilot_grant", None)
        if grant is not None:
            may_read, held, decide = grant
            return decide_all(may_read, held, decide, items)

        def job(view: Any) -> set:
            access = getattr(view, "access", None)
            if access is None or not hasattr(access, "grant"):
                return set()           # no grant to check: nothing is shown
            with view._request():
                may_read, held = access.grant()
                return decide_all(may_read, held, access.decide, items)
        worker = getattr(backend, "access_worker", None)
        if worker is not None and hasattr(worker, "stopped") and not worker.stopped.is_set():
            try:
                return worker.run(reader, job, timeout=30.0, priority=-1)
            except TimeoutError:
                if getattr(backend, "reads", None) is None:
                    raise
                LOG.warning("assist door: access_worker timed out; falling back to reads pool")
            except Exception:  # noqa: BLE001 - fall back to reads pool if worker unavailable
                if not worker.stopped.is_set():
                    raise
        return backend.reads.run(reader, job, timeout=60)
    return door


def _ids(backend: Any, reader: Reader) -> set[str]:
    return set(backend._apa_me(reader)) - {"unknown"}


def _names_of(backend: Any) -> Optional[Callable[[Any], Mapping[str, str]]]:
    viewing = getattr(backend, "view_as", None)
    return viewing.names_of if viewing is not None and getattr(viewing, "available", False) else None


_MC_APPROVAL_AUTOPILOTS = frozenset({"job_approval", "approval_request", "mc_approval_pending"})
_SUBJECT_PREFIX_RE = re.compile(r"^(?:(?:re|fw|fwd)\s*:\s*)+", re.IGNORECASE)


def _norm_subject_key(text: Any) -> str:
    cleaned = _SUBJECT_PREFIX_RE.sub("", str(text or "").strip())
    return " ".join(cleaned.lower().split())


def _is_mc_approval_spam(item: Any) -> bool:
    """True when a raw matter dict or ``AutopilotPrepared`` card is a Mission Control approval
    (by its kind, its autopilot or its MCApproval source: keys, never words in its text), kept
    out of the default list unless requested (owner 11-24: MC approvals stay in MC)."""
    if isinstance(item, Mapping):
        if str(item.get("kind_of_matter") or "").strip().lower() == "approval":
            return True
        detail = item.get("sources_detail") if isinstance(item.get("sources_detail"), Mapping) else {}
        if str(detail.get("autopilot") or "").strip().lower() in _MC_APPROVAL_AUTOPILOTS:
            return True
        if str(item.get("autopilot") or "").strip().lower() in _MC_APPROVAL_AUTOPILOTS:
            return True
        if str(detail.get("approval") or "").startswith("MCApproval:"):
            return True
        return False
    return str(getattr(item, "autopilot", "") or "").strip().lower() in _MC_APPROVAL_AUTOPILOTS


_TEAMS_THREAD_IN_HANDLE_RE = re.compile(r"(?:teams-(?:chat|channel)://)([^/@]+)", re.IGNORECASE)


def _thread_keys_from_handles(handles: Iterable[Any], subject_key: Any = None) -> set[str]:
    """Extract canonical thread/message keys (versionless source handle, URL-decoded Teams
    chat/channel thread id, and mail conversation/subject_key) so a legacy autopilot queue
    card (``ap_...``) and an Assist matter from the same Teams chat or email thread always
    deduplicate reliably even when their capture version suffix or phrasing differs."""
    from urllib.parse import unquote
    keys: set[str] = set()
    sk = str(subject_key or "").strip()
    if sk and (sk.startswith("19:") or sk.startswith("AAQk")):
        keys.add(f"thread:{sk.lower()}")
    for raw in handles or ():
        h = str(raw or "").strip()
        if not h:
            continue
        base = h.split("@", 1)[0]
        if base:
            keys.add(f"handle:{base.lower()}")
            m_th = _TEAMS_THREAD_IN_HANDLE_RE.match(base)
            if m_th:
                decoded = unquote(m_th.group(1)).strip().lower()
                if decoded:
                    keys.add(f"thread:{decoded}")
    return keys


def _queue_item_thread_keys(state: Any, item_ids: Sequence[str]) -> dict[str, set[str]]:
    """Best-effort <1ms PK lookup of ``citations`` from ``autopilot/autopilot.sqlite`` for
    open legacy ``ap_...`` queue cards so they can be deduplicated against matters sharing
    the exact same Teams thread or email handle."""
    if state is None or not item_ids:
        return {}
    import sqlite3
    from pathlib import Path
    db = Path(state) / "autopilot" / "autopilot.sqlite"
    if not db.is_file():
        return {}
    ap_ids = [str(x) for x in item_ids if str(x).startswith("ap_")]
    if not ap_ids:
        return {}
    out: dict[str, set[str]] = {}
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.5)
        try:
            qmarks = ",".join("?" for _ in ap_ids)
            rows = conn.execute(
                f"SELECT item_id, citations FROM items WHERE item_id IN ({qmarks})",
                ap_ids,
            ).fetchall()
            for iid, raw_cites in rows or ():
                cites: list[Any] = []
                if isinstance(raw_cites, str) and raw_cites.strip():
                    try:
                        parsed = json.loads(raw_cites)
                        if isinstance(parsed, list):
                            cites = parsed
                    except ValueError:
                        cites = []
                keys = _thread_keys_from_handles(cites)
                if keys:
                    out[str(iid)] = keys
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - best-effort enrichment; never breaks drafts list
        return {}
    return out


def _dedupe_prepared_items(
    items: Sequence[m.AutopilotPrepared],
    *,
    item_thread_keys: Optional[Mapping[str, set[str]]] = None,
) -> list[m.AutopilotPrepared]:
    """The same work reached twice, by keys only: a legacy queue card (``ap_...``) on a thread
    a listed matter holds, and reply drafts on one thread (the newest kept). Matters are
    never merged here (a wait or promise and the conversation of one thread are one item by
    its subject key, ``home_needs.are_same_event_raw_matters``), and nothing is merged by a
    title, a task number in the text, a sender, a time window or shared words (audit 12-08
    F5: two customers whose readings both said "Asks when the order will ship" became one
    row and the second customer was gone). A job started from a card shows on that card
    (``from_item``)."""
    keys_map = item_thread_keys or {}

    def keys(item: m.AutopilotPrepared) -> set[str]:
        return set(keys_map.get(str(item.item_id or ""), ()))

    matter_keys: set[str] = set()
    for x in items:
        if not str(x.item_id or "").startswith("ap_"):
            matter_keys |= keys(x)
    out: list[m.AutopilotPrepared] = []
    reply_at: list[tuple[int, set[str], Optional[datetime]]] = []
    for item in items:
        is_ap = str(item.item_id or "").startswith("ap_")
        if is_ap and not getattr(item, "jobs", None) and keys(item) & matter_keys:
            continue
        if is_ap and str(item.kind or "").strip().lower() == "reply" and not getattr(item, "jobs", None):
            k, at = keys(item), _as_utc(item.created_at)
            pos = next((j for j, (_o, kk, _d) in enumerate(reply_at) if k and (k & kk)), None)
            if pos is not None:
                oi, kk, kd = reply_at[pos]
                if at is not None and (kd is None or at > kd):
                    out[oi] = item
                    reply_at[pos] = (oi, kk | k, at)
                else:
                    reply_at[pos] = (oi, kk | k, kd)
                continue
            reply_at.append((len(out), k, at))
        out.append(item)
    return out


def _as_utc(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


_MATTERS_TTL_S = 15.0
_MATTERS_STALE_S = 300.0
_MATTERS_LOCK = threading.Lock()
_MATTERS_CACHE: dict[tuple[Any, ...], tuple[float, int, dict[str, Any]]] = {}
_MATTERS_INFLIGHT: dict[tuple[Any, ...], threading.Event] = {}


def _is_transient_pg_error(exc: BaseException) -> bool:
    name = type(exc).__name__
    if name in ("QueryCanceled", "OperationalError", "TimeoutError"):
        return True
    mod = type(exc).__module__ or ""
    return mod.startswith("psycopg") and isinstance(exc, TimeoutError)


def _door_mark_for(backend: Any, reader: Reader) -> Optional[str]:
    doors = getattr(backend, "doors", None)
    fn = getattr(doors, "access_mark", None)
    if not callable(fn):
        return None
    try:
        mark = fn(reader)
        return mark if isinstance(mark, str) and mark else None
    except Exception:  # noqa: BLE001
        return None


def _has_open_matters(pg: Any, owners: set[str]) -> bool:
    """True when Postgres ``assist.matter_items`` holds at least one open or unverified
    matter for ``owners``; False when it holds none or the store has no such view yet.
    A failed read is raised, never False: 12-02, a timed-out check here was answered as
    "not opted in", so Jesse, Ricardo, Stefan and Vince saw no asks of their own on Home
    while holding 210, 94, 118 and 574 open matters. The callers say a failed read as
    unreadable (or serve the last good list as stale)."""
    if not owners:
        return False
    exists = pg.execute("SELECT to_regclass('assist.matter_items') IS NOT NULL").fetchone()
    if not exists or exists[0] is not True:
        return False
    owner_terms = sorted({v for o in owners if o for v in (str(o), str(o).lower())})
    row = pg.execute(
        "SELECT EXISTS (SELECT 1 FROM assist.matter_items "
        "WHERE owner_person = ANY(%s) AND state IN ('open', 'unverified'))",
        (owner_terms,),
    ).fetchone()
    return bool(row and row[0] is True)


# The person's whole matter list is one statement whose rows each look up their basis message
# (sender, subject) in the comms views; on a cold cache under load that took 11 s for Jesse's
# 209 rows (0.03 s warm), past the pool's 5 s limit, so the list failed every time it was not
# cached. It is given the time it needs; the lock limit stays. Home reads it in the background
# (the last good list is served meanwhile); the Assist list reads it on the
# request, so one slow read may hold that request (and one pool connection) up to this long,
# while every other request for the same list waits at most FOLLOWER_WAIT_S and is then
# answered from the last good list or told it is still being read.
LIST_STATEMENT_TIMEOUT = "120s"
FOLLOWER_WAIT_S = 20.0


def list_read_failed(exc: BaseException) -> bool:
    """Whether a list read's error is the database's (any psycopg error, a timeout): said as
    unreadable or stale, never a 500. Anything else is a defect and raised."""
    try:
        import psycopg
        if isinstance(exc, psycopg.Error):
            return True
    except ImportError:  # pragma: no cover - psycopg is the store's driver
        pass
    return _is_transient_pg_error(exc)


def _list_read_limits(pg: Any) -> None:
    """Lift the pool's statement limit for this borrow (the pool resets it on hand-back)."""
    if hasattr(pg, "info"):     # a real psycopg connection (test doubles have none)
        pg.execute(f"SET statement_timeout = '{LIST_STATEMENT_TIMEOUT}'")


def matters_list(backend: Any, reader: Reader, *, all_ages: bool = False,
                 fresh: bool = False, include_queue: bool = True,
                 matter_id: Optional[str] = None,
                 include_approvals: bool = False,
                 kind: Optional[str] = None,
                 scope: Optional[str] = None) -> m.AutopilotDrafts:
    """The reader's matters as ``AutopilotDrafts`` (module text); ``fresh``: the queue's
    cards read now, not from the kept list (an answer to a write). Mission Control
    approvals (by kind) stay out of the default human queue unless
    ``include_approvals=True`` or ``kind='approvals'``. Defaults to the reader's own
    matters (``everyone=False``); owners may pass ``scope='all'`` for the team-wide view."""
    from operating import assist_matters as am
    from operating import autopilot_engine as ae
    approvals_only = str(kind or "").strip().lower() == "approvals"
    show_approvals = bool(include_approvals or approvals_only)
    pool = _pool(backend)
    read_queue = backend._prepared_read if fresh else backend.autopilot_prepared_list
    if pool is None:      # no matters here: the queue's own cards only, and it is said
        queue = read_queue(reader) if include_queue else m.AutopilotDrafts(items=[], never_senders=[])
        qitems = [
            qi for qi in queue.items
            if (show_approvals if _is_mc_approval_spam(qi) else not approvals_only)
        ]
        qitems = _dedupe_prepared_items(sorted(qitems, key=lambda i: i.created_at, reverse=True))
        return m.AutopilotDrafts(items=qitems, never_senders=queue.never_senders,
                                 status="not_run", reason="the Assist store is not connected here")
    view_as = bool(getattr(getattr(reader, "session", None), "view_as", False))
    owner = False if view_as else bool(backend._apa_is_owner(reader))
    want_all = bool(owner and str(scope or "").strip().lower() == "all")
    ids = _ids(backend, reader)
    pools = set(backend._apa_pools(reader))
    state = backend._apa_state()
    from operating.card_actions import JournalBroken
    try:
        rows = backend._apa_rows(state)
    except (OSError, ValueError, JournalBroken):
        LOG.warning("assist list: the opt-in journal could not be read", exc_info=True)
        rows = None             # unreadable: nobody is shown (F26), said as opt_in_unreadable
    shown = am.shown_to(ids, rows=rows, draft=ae.load_draft())
    extra = {"matter_id": matter_id} if matter_id is not None else {}
    hands_fn = getattr(backend, "_apa_handed", None)
    to_me_fn = getattr(backend, "_apa_to_me", None)
    hands = hands_fn(state) if callable(hands_fn) else {}
    to_me_ids = tuple(sorted(to_me_fn(hands, ids))) if (hands and callable(to_me_fn)) else ()

    def read_matters() -> dict[str, Any]:
        dmark = _door_mark_for(backend, reader) if matter_id is None else None
        ver = int(getattr(backend, "_assist_drafts_ver", 0))
        cache_key: Optional[tuple[Any, ...]] = (
            (id(backend), id(pool), getattr(reader, "key", None), dmark,
             tuple(sorted(ids | pools)), to_me_ids, owner, want_all, all_ages, shown)
            if (matter_id is None and not fresh and isinstance(dmark, str) and dmark)
            else None
        )
        flight: Optional[threading.Event] = None
        if cache_key is not None:
            while True:
                now = time.monotonic()
                with _MATTERS_LOCK:
                    hit = _MATTERS_CACHE.get(cache_key)
                    if hit is not None and hit[1] == ver and now - hit[0] < _MATTERS_TTL_S:
                        return dict(hit[2])
                    flight = _MATTERS_INFLIGHT.get(cache_key)
                    if flight is None:
                        flight = threading.Event()
                        _MATTERS_INFLIGHT[cache_key] = flight
                        leader = True
                    else:
                        leader = False
                if not leader:
                    if not flight.wait(FOLLOWER_WAIT_S):
                        with _MATTERS_LOCK:
                            stale = _MATTERS_CACHE.get(cache_key)
                        if stale is not None and time.monotonic() - stale[0] < _MATTERS_STALE_S:
                            return {**stale[2], "status": "stale",
                                    "reason": "The Assist store is still being read; showing recent items."}
                        return {"items": [], "total": 0, "next": None, "older": 0,
                                "status": "stale", "as_of": None,
                                "reason": "The Assist store is still being read; please try again shortly."}
                    continue
                break

        result: Optional[dict[str, Any]] = None
        try:
            try:
                with contextlib.ExitStack() as pg_stack:
                    pg = pg_stack.enter_context(pool.connection())
                    _list_read_limits(pg)
                    effective_shown = shown
                    # Operators with open assist.matters in Postgres see their own door-checked
                    # matters even if they have not opted into autopilot writes (keep rows=None
                    # strictly fail-closed as opt_in_unreadable).
                    if not owner and effective_shown is False and _has_open_matters(pg, ids | pools):
                        effective_shown = True
                    result = am.as_items(pg, ids | pools, shown=effective_shown, owner_view=owner,
                                         everyone=want_all, all_ages=all_ages,
                                         extra_ids=to_me_ids,
                                         door=_door(backend, reader),
                                         names_of=_names_of(backend),
                                         pg_release=pg_stack.close, **extra)
                return result
            except Exception as exc:  # noqa: BLE001
                if matter_id is not None or not list_read_failed(exc):
                    raise
                LOG.warning("assist list: matters read timed out or failed (%s)", type(exc).__name__,
                            exc_info=not _is_transient_pg_error(exc))
                if cache_key is not None:
                    with _MATTERS_LOCK:
                        stale = _MATTERS_CACHE.get(cache_key)
                    if stale is not None and time.monotonic() - stale[0] < _MATTERS_STALE_S:
                        return {**stale[2], "status": "stale",
                                "reason": "The Assist store is temporarily busy; showing recent items."}
                return {"items": [], "total": 0, "next": None, "older": 0,
                        "status": "stale", "as_of": None,
                        "reason": "The Assist store timed out; please try again shortly."}
        finally:
            if cache_key is not None and flight is not None:
                with _MATTERS_LOCK:
                    _MATTERS_INFLIGHT.pop(cache_key, None)
                    if result is not None and isinstance(result, dict):
                        _MATTERS_CACHE[cache_key] = (time.monotonic(), ver, dict(result))
                        if len(_MATTERS_CACHE) > 256:
                            _MATTERS_CACHE.pop(next(iter(_MATTERS_CACHE)))
                    flight.set()

    if include_queue and matter_id is None:
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="assist-drafts") as ex:
            f_matters = ex.submit(read_matters)
            f_queue = ex.submit(read_queue, reader)
            got = f_matters.result()
            queue_items = list(f_queue.result().items)
    else:
        got = read_matters()
        queue_items = list(read_queue(reader).items) if include_queue else []
    never = backend._apa_never(state, ids)
    # a matter made from one of the remaining queue triggers' items is listed as that item's
    # own card (its prepared changes, holds and links), read as the queue lists it. Nothing is
    # dropped by a sender list or a keyword over its text, nor merged by a title (audit 12-08
    # F4, F5): what a message is, is the reading model's call; a wait and the conversation of
    # one thread are one item (keys); an MC approval is listed only on request (by its kind).
    from .home_needs import _is_legacy_zombie_matter, are_same_event_raw_matters, raw_matter_richness
    kept_raw: list[Mapping[str, Any]] = []
    for i in got["items"]:
        if i["queue_card"]:
            continue
        is_mc_spam = i["kind_of_matter"] == am.MC_APPROVAL_KIND or _is_mc_approval_spam(i)
        if is_mc_spam and not show_approvals:
            continue
        if approvals_only and not is_mc_spam:
            continue
        if not is_mc_spam and not all_ages and _is_legacy_zombie_matter(i):
            continue
        if matter_id is None:
            dup_idx = next(
                (idx for idx, existing in enumerate(kept_raw) if are_same_event_raw_matters(existing, i)),
                None,
            )
            if dup_idx is not None:
                if raw_matter_richness(i) > raw_matter_richness(kept_raw[dup_idx]):
                    kept_raw[dup_idx] = i
                continue
        kept_raw.append(i)

    items = _put_off(backend, state, [_with_hand(_prepared(i), hands, ids) for i in kept_raw])
    _recheck_matters(backend, reader, pool, kept_raw, items)
    item_thread_keys: dict[str, set[str]] = {}
    for raw_m in kept_raw:
        mid = str(raw_m.get("item_id") or "")
        if not mid:
            continue
        m_handles = list(raw_m.get("citations") or ()) + list(raw_m.get("handles") or ())
        m_keys = _thread_keys_from_handles(m_handles, raw_m.get("subject_key"))
        if m_keys:
            item_thread_keys[mid] = m_keys
    if include_queue:
        from operating.assist_readings import is_own_alarm
        filtered_queue = [
            qi for qi in queue_items
            if (show_approvals if _is_mc_approval_spam(qi) else not approvals_only)
            and not is_own_alarm(qi.subject)     # our alarm mailer's stamp: provenance
        ]
        if filtered_queue:
            item_thread_keys.update(_queue_item_thread_keys(state, [qi.item_id for qi in filtered_queue]))
        items = sorted(items + filtered_queue, key=lambda i: i.created_at, reverse=True)
    if matter_id is None:
        items = _dedupe_prepared_items(items, item_thread_keys=item_thread_keys)
    _mark_conversations(items, item_thread_keys)
    closed = [m.AutopilotClosed(
        item_id=str(c["item_id"]), summary=str(c.get("summary") or c.get("subject") or ""),
        sender=c.get("sender"), channel=c.get("channel"),
        closed_at=c["closed_at"].isoformat() if hasattr(c.get("closed_at"), "isoformat")
        else (str(c["closed_at"]) if c.get("closed_at") else None),
        reason=str(c.get("closed_reason") or ""), why=str(c.get("closed_why") or ""))
        for c in got.get("closed") or ()] if matter_id is None else []
    return m.AutopilotDrafts(items=items, never_senders=never, older=got["older"],
                             closed=closed, status=got["status"], reason=got["reason"],
                             stale_since=got["as_of"].isoformat()
                             if got["status"] == "stale" and got.get("as_of") else None)


def _recheck_matters(backend: Any, reader: Reader, pool: Any, raw: Sequence[Mapping[str, Any]],
                     items: Sequence[m.AutopilotPrepared]) -> None:
    """Each listed item re-checked against the records it cites (``operating.premise``, as Assist jobs are):
    one a cited record moved under after it was prepared is ``outdated`` with what moved; a check that could
    not run is said on the item (``premise.status`` unchecked) and changes nothing else."""
    from operating import premise
    from . import assist_jobs
    asked = {str(i.get("item_id")): (premise.cited_records([i.get("citations") or [], i.get("todos") or [],
                                                            i.get("prepared_writes") or []]),
                                     i.get("plan_at") or i.get("basis_at"))
             for i in raw if i.get("item_id")}
    asked = {k: v for k, v in asked.items() if v[0]}
    if not asked or pool is None:
        return
    with pool.connection() as pg:
        got = premise.check(pg, asked, held=lambda: assist_jobs._held(backend, reader))
    for item in items:
        said = got.get(item.item_id)
        if said is not None:
            item.premise = assist_jobs._shown_premise(said)
            if said["status"] == "changed":
                item.state = "outdated"


def _mark_conversations(items: Sequence[m.AutopilotPrepared],
                        thread_keys: Mapping[str, set[str]]) -> None:
    """Set ``thread`` on each listed item: items that share any conversation key are one
    conversation (joined transitively). Keys are an item's cited thread/message handles and
    mail conversation id (``_thread_keys_from_handles``), plus its sender and subject with
    reply/forward prefixes taken off: Outlook gives a thread a new conversation id when a
    reply edits the prefixes ("Re: Re:" -> "RE: Re:Re:"), and the walk of 12-02 found one
    supplier thread listed as five rows that way. An item with no key is its own
    conversation. The key is the smallest item id in the conversation (stable, never shown)."""
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    owner_of_key: dict[str, str] = {}
    ids = [str(i.item_id) for i in items]
    for item in items:
        iid = str(item.item_id)
        find(iid)
        keys = set(thread_keys.get(iid, ()))
        subj = _norm_subject_key(item.subject)
        sender = " ".join(str(item.sender or "").lower().split())
        if subj and sender:
            keys.add(f"topic:{sender}|{subj}")
        for k in keys:
            first = owner_of_key.setdefault(k, iid)
            if first != iid:
                a, b = find(first), find(iid)
                if a != b:
                    parent[max(a, b)] = min(a, b)
    for item, iid in zip(items, ids):
        item.thread = find(iid)


def _prepared(i: Mapping[str, Any]) -> m.AutopilotPrepared:
    from operating.assist_matters import clean_note_spacing, clean_user_text
    from operating.assist_plan_hygiene import clean_draft_subject
    def iso(v: Any) -> Optional[str]:
        return v.isoformat() if hasattr(v, "isoformat") else (str(v) if v else None)
    todos = [
        m.AutopilotTodo(
            system=str(t.get("system") or ""),
            record=clean_user_text(t.get("record") or ""),
            what=clean_user_text(t.get("what") or ""),
        )
        for t in (i.get("todos") or ())
        if isinstance(t, Mapping) and str(t.get("what") or "").strip()
    ]
    options = [
        m.AutopilotOption(
            label=clean_user_text(o.get("label") or ""),
            reply=clean_user_text(o.get("reply") or ""),
            why=clean_user_text(o.get("why") or "") or None,
            risk=clean_user_text(o.get("risk") or "") or None,
            recommended=bool(o.get("recommended")),
        )
        for o in (i.get("options") or ())
        if isinstance(o, Mapping) and (str(o.get("reply") or "").strip() or str(o.get("label") or "").strip())
    ]
    facts = [clean_user_text(f) for f in (i.get("facts") or ()) if str(f or "").strip()]
    body_text = clean_user_text(i["body"]).strip()
    ask_text = clean_user_text(i.get("ask", ""))
    kind_val = i["kind"]
    if kind_val == "reply" and not body_text and i.get("plan_status") != "stale":
        kind_val = "your_call" if (ask_text or options) else "todo"
    return m.AutopilotPrepared(
        item_id=i["item_id"], sender=clean_user_text(i["sender"]), channel=i["channel"],
        subject=clean_draft_subject(clean_user_text(i["subject"])), message=clean_user_text(i["message"]),
        message_from=clean_user_text(i.get("message_from") or "") or None, message_mine=i.get("message_mine"),
        kind=kind_val, summary=clean_user_text(i["summary"]),
        note=clean_note_spacing(clean_user_text(i["note"])),
        body=body_text, to=list(i["to"]), ask=ask_text,
        facts=facts, todos=todos, options=options, redo=bool(i.get("redo", False)),
        links=[m.AutopilotLink(label=str(lk["label"]), href=str(lk["href"]))
               for lk in (i.get("links") or ()) if isinstance(lk, Mapping)
               and str(lk.get("href") or "").startswith("/") and str(lk.get("label") or "")],
        why=clean_user_text(i.get("why") or "") or None,
        decisions=[m.AutopilotDecisionPoint(question=d["question"], options=[
            m.AutopilotOption(label=o["label"], reply="", why=o.get("why") or None,
                              risk=o.get("risk") or None, recommended=bool(o.get("recommended")))
            for o in d.get("options") or ()]) for d in (i.get("decisions") or ())],
        created_at=iso(i["basis_at"]) or "",
        state=i["state"], verified_at=iso(i["verified_at"]), plan_status=i["plan_status"],
        plan_reason=i["plan_reason"], plan_at=iso(i.get("plan_at")),
        requested_at=iso(i.get("requested_at")),
        next_act=(str(i.get("next_act") or "").strip() or None),
        prepared_writes=[dict(w) for w in (i.get("prepared_writes") or ()) if isinstance(w, Mapping)],
        prepared_documents=[dict(d) for d in (i.get("prepared_documents") or ()) if isinstance(d, Mapping)],
        due_at=iso(_real_due(i)), matter_kind=(str(i.get("kind_of_matter") or "") or None))


def _real_due(i: Mapping[str, Any]) -> Any:
    """A matter's due date only when it is a real deadline: reject the matters upsert's
    ``basis_at + 1 day`` placeholder (so undated asks never read "Overdue") AND reject
    impossible historical dates mentioned inside a thread (strictly more than 1 day earlier
    than ``basis_at``) so a recent message never shows e.g. "Overdue 75 d"."""
    due, basis = i.get("due_at"), i.get("basis_at")
    due_dt = _as_utc(due)
    basis_dt = _as_utc(basis)
    if due_dt is not None and basis_dt is not None:
        if due_dt - basis_dt == dt.timedelta(days=1):
            return None
        if due_dt < basis_dt - dt.timedelta(days=1):
            return None
    return due


def _matter(backend: Any, reader: Reader, item_id: str) -> dict[str, Any]:
    """The reader's own listed matter (as the list shows it, through the door), else 404."""
    got = matters_list(backend, reader, all_ages=True, include_queue=False, matter_id=item_id)
    if not any(i.item_id == item_id for i in got.items):
        raise UserFacing("not_found", "That item is not on your list.", 404)
    pool = _pool(backend)
    with pool.connection() as pg:
        row = pg.execute("SELECT legacy_item_id, owner_person FROM assist.matter_items WHERE "
                         "matter_id = %s", (item_id,)).fetchone()
    if row is None:
        raise UserFacing("not_found", "That item is not on your list.", 404)
    return {"legacy": row[0], "owner": row[1]}


def _log(backend: Any, item_id: str, what: str, detail: Mapping[str, Any]) -> None:
    with _pool(backend).connection() as pg:
        pg.execute("INSERT INTO assist.matter_log (matter_id, what, detail) VALUES (%s, %s, %s)",
                   (item_id, what, json.dumps(dict(detail))))
        pg.commit()           # the pool's hand-back rolls an open transaction back


def decide_matter(backend: Any, reader: Reader, item_id: str,
                  body: m.AutopilotDecisionRequest, *, notes: Any = None) -> m.AutopilotItem:
    """Done, not needed (reject) or snooze on an Assist matter of the reader's own.
    Nothing is sent."""
    found = _matter(backend, reader, item_id)
    if found["legacy"]:
        if body.decision == "accept":
            # the legacy item's accept runs its actions (``autopilot_decide``): never the
            # walk's, refused here too so no twin route reaches it
            refuse_walk(reader)
        item = backend.autopilot_decide(reader, found["legacy"], body)
        if notes is not None:
            notes.autopilot_decided(reader, item)
        _bump_assist_drafts(backend)
        return item
    if body.decision not in ("accept", "reject", "snooze"):
        raise UserFacing("action_refused", "This item can be marked done, not needed or "
                         "put off until later.", 409)
    _journal_decision(backend, reader, item_id, body)
    if body.decision != "snooze":
        _log(backend, item_id, "closed", {"by": sorted(_ids(backend, reader))[:1],
                                          "decision": body.decision, "note": body.note or ""})
    _bump_assist_drafts(backend)
    return _decided(item_id, found["owner"], body.decision)


def reopen_matter(backend: Any, reader: Reader, item_id: str, *,
                  reason: Optional[str] = None) -> bool:
    """Undo a closed/snoozed decision on an Assist matter in the decisions journal so it
    returns to the reader's Assist and Home lists immediately."""
    from datetime import datetime, timezone
    from .autopilot_area import DECISIONS_FILE, _iso
    from operating.card_actions import Journal
    state = backend._apa_state()
    if state is None:
        return False
    me = set(backend._apa_me(reader))
    is_owner = bool(backend._apa_is_owner(reader))
    legacy_id: Optional[str] = None
    pool = _pool(backend)
    if pool is not None:
        try:
            with pool.connection() as pg:
                row = pg.execute(
                    "SELECT legacy_item_id, owner_person FROM assist.matter_items WHERE matter_id = %s",
                    (item_id,),
                ).fetchone()
            if row is not None:
                owner_person = str(row[1] or "").strip().lower()
                ids = _ids(backend, reader) | set(backend._apa_pools(reader))
                if not (is_owner or owner_person in ids):
                    return False
                legacy_id = row[0]
        except Exception:  # noqa: BLE001 - fall back to journal check below
            legacy_id = None
    had_decision = False
    decisions_path = state / DECISIONS_FILE
    if decisions_path.exists():
        for entry in Journal(decisions_path).rows():
            eid = str(entry.get("item_id") or "")
            if eid in (item_id, legacy_id) and (is_owner or entry.get("by") in me):
                had_decision = True
    if not had_decision and legacy_id is None:
        return False
    now = datetime.now(timezone.utc)
    by = sorted(me)[0]
    note = (reason or "").strip() or None
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with Journal(decisions_path).locked() as held:
        held.append({"event": "item_decision", "item_id": item_id, "decision": "open",
                     "at": _iso(now), "by": by, "note": note, "matter": True})
        if legacy_id:
            held.append({"event": "item_decision", "item_id": legacy_id, "decision": "open",
                         "at": _iso(now), "by": by, "note": note})
    _bump_assist_drafts(backend)
    return True


class AssistRefineRequest(BaseModel):
    """In-place refinement request for an Assist draft, piece, or suggestion."""
    instruction: str = Field(..., min_length=1, max_length=2000, description="How to adjust the draft or quote.")
    body: str = Field(default="", description="Current draft body text.")
    subject: str = Field(default="", description="Current draft subject.")
    to: list[str] = Field(default_factory=list, description="Current To recipients.")
    cc: list[str] = Field(default_factory=list, description="Current CC recipients.")
    kind: str = Field(default="draft", description="draft, piece, item, or suggestion.")
    title: str = Field(default="", description="Card title for context.")
    context_summary: str = Field(default="", description="Context summary.")
    facts: list[str] = Field(default_factory=list, description="Verified facts on the card.")
    lines: list[dict[str, Any]] = Field(default_factory=list, description="Structured Quote/PO/SO line items.")
    fx_rate: Optional[float] = Field(default=None, description="Current FX rate (CAD per 1 USD).")
    fx_source: str = Field(default="", description="FX rate source attribution.")
    fx_date: str = Field(default="", description="FX rate date.")


class AssistRefineChange(BaseModel):
    """One concrete change made by an in-place refine pass."""
    field: str
    summary: str


class AssistRefineResponse(BaseModel):
    """Refined draft preview returned to the Assist card for Before/After review. Never sends or writes."""
    item_id: str
    body: str
    subject: str = ""
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    lines: list[dict[str, Any]] = Field(default_factory=list)
    fx_rate: Optional[float] = None
    fx_source: str = ""
    fx_date: str = ""
    changes: list[AssistRefineChange] = Field(default_factory=list)
    engine: str = "model"
    note: str = ""


_MATTER_HEX_RE = re.compile(r"^[0-9a-f]{24}$")
_JOB_PIECE_ID_RE = re.compile(r"^([^:\s]{4,80}):(\d+)$")

# Why a refine was refused, as the person reads it (``operating.draft_refine.Refused``).
REFINE_REFUSED = {  # guard-ok: display text per typed refusal, decides nothing
    "no_model": "No model is set up to rewrite drafts on this server, so the draft is unchanged.",
    "people_screen_unavailable": "The draft stays as it was: the people screen could not be "
                                 "read, and the model is only asked once it can be.",
    "excluded_in_thread": "This draft names someone whose mail the assistant may not read, so it "
                          "was not rewritten. Edit it by hand.",
    "pay_or_hr": "This draft holds pay or HR matter, so it was not sent to the model. Edit it by hand.",
    "draft_model_unsafe": "The drafting model is not set up safely on this server, so the draft is "
                          "unchanged.",
    "draft_failed": "The model did not answer. The draft is unchanged; try again.",
    "address_not_in_material": "The rewrite added the address {detail}, which is not on the draft "
                               "or in your instruction. Write the full address to add it.",
    "line_field_added": "The rewrite added a field to a line item ({detail}), so it was not applied.",
    "nothing_useful": "The rewrite came back empty, so it was not applied.",
    "copy_tics": "The rewrite did not read like plain writing, so it was not applied. Try again or "
                 "edit by hand.",
    "empty_instruction": "Tell the assistant how to adjust this draft first.",
}


def _refine_changes(before: Any, after: Any, refined: Any) -> list[AssistRefineChange]:
    """What changed, said to the person: subject, recipients, FX and every figure taken out
    are read from the two drafts themselves; the model's own lines say the rest."""
    out: list[AssistRefineChange] = []
    if after.subject != before.subject:
        out.append(AssistRefineChange(field="subject", summary=f"Subject: \"{after.subject}\""))
    for name, old, new in (("to", before.to, after.to), ("cc", before.cc, after.cc)):
        low_old, low_new = {a.lower() for a in old}, {a.lower() for a in new}
        added = [a for a in new if a.lower() not in low_old]
        gone = [a for a in old if a.lower() not in low_new]
        if added:
            out.append(AssistRefineChange(field=name, summary=f"Added {name.upper()}: {', '.join(added)}"))
        if gone:
            out.append(AssistRefineChange(field=name, summary=f"Removed {name.upper()}: {', '.join(gone)}"))
    if after.fx_rate != before.fx_rate:
        out.append(AssistRefineChange(field="fx_rate", summary=f"FX rate {before.fx_rate} -> {after.fx_rate}"))
    if after.lines != before.lines:
        out.append(AssistRefineChange(field="lines", summary="Line items changed"))
    if refined.removed:
        out.append(AssistRefineChange(field="figures", summary="Figures taken out: "
                                      + "; ".join(refined.removed)))
    if refined.added:
        out.append(AssistRefineChange(field="figures", summary="Figures put in: "
                                      + "; ".join(refined.added)))
    out.extend(AssistRefineChange(field="body", summary=c) for c in refined.changes)
    return out


def _refine_with_model(backend: Any, reader: Reader, item_id: str,
                       body: AssistRefineRequest) -> AssistRefineResponse:
    """The draft revised by the drafting model, its figures and recipients bound
    (``operating.draft_refine``); a refusal is said, the draft never changed another way."""
    from operating import autopilot_drafter as ad
    from operating import draft_refine as dr
    from operating.card_text import mask_served
    env_of = getattr(backend, "_ap_env", None)
    env = env_of() if callable(env_of) else {}
    writer = getattr(backend, "autopilot_writer", None)
    if writer is None:
        writer = ad.from_environ(env)
    exclusion = getattr(backend, "_apa_exclusion", None)
    people = exclusion(env) if callable(exclusion) else None
    before = dr.Draft(body=mask_served(body.body or ""), subject=mask_served(body.subject or ""),
                      to=[x.strip() for x in (body.to or []) if str(x).strip()],
                      cc=[x.strip() for x in (body.cc or []) if str(x).strip()],
                      lines=[dict(ln) for ln in (body.lines or []) if isinstance(ln, Mapping)],
                      fx_rate=body.fx_rate)
    facts = [mask_served(str(f)) for f in [body.title, body.context_summary, *(body.facts or ())]
             if str(f or "").strip()]
    try:
        refined = dr.refine(writer, people, getattr(reader, "display_name", "") or "",
                            before, body.instruction, facts)
    except dr.Refused as refused:
        text = REFINE_REFUSED.get(refused.why, "The draft could not be rewritten ({why}); it is "
                                  "unchanged.").format(detail=refused.detail, why=refused.why)
        status = 409 if refused.why in ("no_model", "people_screen_unavailable",
                                         "draft_model_unsafe", "draft_failed") else 422
        raise UserFacing("refine_refused", text, status)
    after = refined.draft
    return AssistRefineResponse(
        item_id=item_id, body=after.body, subject=after.subject, to=after.to, cc=after.cc,
        lines=after.lines, fx_rate=after.fx_rate, fx_source=(body.fx_source or "").strip(),
        fx_date=(body.fx_date or "").strip(), changes=_refine_changes(before, after, refined),
        engine="model", note=refined.note)


def _verify_refine_access(backend: Any, reader: Reader, item_id: str) -> None:
    """Enforce ACLs & read-only view-as protection on in-place draft refinement (fail closed)."""
    if bool(getattr(getattr(reader, "session", None), "view_as", False)):
        raise UserFacing("action_refused", "Cannot refine drafts while viewing as someone else.", 403)
    pool = _pool(backend)
    if _MATTER_HEX_RE.match(item_id) and pool is not None:
        _matter(backend, reader, item_id)
        return
    m_piece = _JOB_PIECE_ID_RE.match(item_id)
    if m_piece and pool is not None:
        from . import assist_jobs
        assist_jobs._job(backend, reader, m_piece.group(1))
        return
    if item_id.startswith("ap_"):
        find_fn = getattr(backend, "_apa_find_item", None)
        if callable(find_fn):
            found = find_fn(reader, item_id)
            if found is None or not found.get("mine"):
                raise UserFacing("not_found", "That item is not on your list.", 404)
            return
    raise UserFacing("not_found", "That item is not on your list.", 404)


def refine_assist_item(
    backend: Any,
    reader: Reader,
    item_id: str,
    body: AssistRefineRequest,
) -> AssistRefineResponse:
    """Refine an Assist draft or Quote/PO payload in-place without leaving Assist.
    Never sends messages or commits external writes; returns a preview for Before/After review."""
    _verify_refine_access(backend, reader, item_id)
    if not (body.instruction or "").strip():
        raise UserFacing("invalid_request", "Tell the assistant how to adjust this draft first.", 422)
    return _refine_with_model(backend, reader, item_id, body)


def install(app: Any, backend: Any, reader: Callable[..., Reader], notes: Any) -> None:
    """Register the routes (before the queue's item routes: see the module text)."""

    @app.get("/api/autopilot/drafts", response_model=m.AutopilotDrafts,
             response_model_exclude_none=True, tags=["actions"],
             responses={401: {"model": m.ErrorResponse}})
    def assist_list(all_ages: bool = False, include_approvals: bool = False,
                    kind: Optional[str] = None,
                    scope: Optional[str] = None,
                    who: Reader = Depends(reader)) -> m.AutopilotDrafts:
        """Your open work, newest first: each item kept true against its source; the last
        14 days unless ``all_ages`` (``older`` says how many more). Pass
        ``include_approvals=true`` or ``kind=approvals`` to inspect Mission Control
        approvals, or ``scope=all`` (owner only) for team-wide matters."""
        is_view_as = bool(getattr(getattr(who, "session", None), "view_as", False))
        if not include_approvals and not kind and not is_view_as:
            cached = getattr(backend, "assist_drafts", None)
            if callable(cached):
                try:
                    return cached(who, all_ages=all_ages, scope=scope)
                except TypeError:
                    if not scope:
                        return cached(who, all_ages=all_ages)
        return matters_list(backend, who, all_ages=all_ages,
                            include_approvals=include_approvals, kind=kind, scope=scope)

    @app.post("/api/autopilot/items/{item_id:matter}/draft", response_model=m.AssistWorking,
              tags=["actions"], responses=_ERR)
    def assist_draft(item_id: str, who: Reader = Depends(reader)) -> m.AssistWorking:
        """Draft this item now (it goes to the front of the drafting queue)."""
        _matter(backend, who, item_id)
        _log(backend, item_id, "requested", {"by": sorted(_ids(backend, who))[:1]})
        _bump_assist_drafts(backend)
        return m.AssistWorking(status="working")

    @app.post("/api/autopilot/items/{item_id}/draft", response_model=m.AssistWorking,
              tags=["actions"], responses=_ERR, include_in_schema=False)
    def assist_redraft(item_id: str, who: Reader = Depends(reader)) -> m.AssistWorking:
        """A queue card whose draft is stale, written again (``autopilot_redraft``). Registered
        after the matter route, so a matter's id never reaches it."""
        out = backend.autopilot_redraft(who, item_id)
        _bump_assist_drafts(backend)
        return out

    @app.post("/api/autopilot/items/{item_id:matter}/decision", response_model=m.AutopilotItem,
              tags=["actions"], responses=_ERR)
    def assist_decide(item_id: str, body: m.AutopilotDecisionRequest,
                      who: Reader = Depends(reader)) -> m.AutopilotItem:
        """Done, not needed (reject) or snooze on an item of yours. Nothing is sent."""
        return decide_matter(backend, who, item_id, body, notes=notes)

    @app.post("/api/autopilot/items/{item_id:matter}/reply-from-line",
              response_model=m.AutopilotItem, tags=["actions"], responses=_ERR)
    def assist_line(item_id: str, body: m.AutopilotLineRequest,
                    who: Reader = Depends(reader)) -> m.AutopilotItem:
        """Your one line for this item: the draft is written from it."""
        line = (body.line or "").strip()
        if not line:
            raise UserFacing("bad_request", "Say what you want to reply first.", 422)
        found = _matter(backend, who, item_id)
        if found["legacy"]:
            res = backend.autopilot_reply_from_line(who, found["legacy"], body)
            _bump_assist_drafts(backend)
            return res
        _log(backend, item_id, "person_line", {"by": sorted(_ids(backend, who))[:1],
                                               "line": line})
        _log(backend, item_id, "requested", {"by": sorted(_ids(backend, who))[:1]})
        _bump_assist_drafts(backend)
        return _decided(item_id, found["owner"], None)

    @app.post("/api/autopilot/items/{item_id:matter}/hand", response_model=m.AutopilotDrafts,
              tags=["actions"], responses=_ERR)
    def assist_hand(item_id: str, body: m.AutopilotHandRequest,
                    who: Reader = Depends(reader)) -> m.AutopilotDrafts:
        """Pass any Assist matter on your list to a colleague (with an optional note).
        The colleague only sees it under their own access control; nothing is sent or written
        to external systems."""
        found = _matter(backend, who, item_id)
        if found["legacy"]:
            backend.autopilot_hand(who, found["legacy"], body)
            _bump_assist_drafts(backend)
            return matters_list(backend, who, fresh=True)
        _hand_matter(backend, who, item_id, body)
        _bump_assist_drafts(backend)
        return matters_list(backend, who, fresh=True)

    @app.post("/api/autopilot/items/{item_id:matter}/take", response_model=m.AutopilotDrafts,
              tags=["actions"], responses=_ERR)
    def assist_take(item_id: str, who: Reader = Depends(reader)) -> m.AutopilotDrafts:
        found = _matter(backend, who, item_id)
        if not found["legacy"]:
            raise UserFacing("action_refused", "This item cannot be taken yet.", 409)
        backend.autopilot_take(who, found["legacy"])
        _bump_assist_drafts(backend)
        return matters_list(backend, who, fresh=True)

    @app.get("/api/autopilot/items/{item_id}/evidence", response_model=m.CardEvidence,
             tags=["actions"], responses=_ERR)
    def assist_item_evidence(item_id: str, who: Reader = Depends(reader)) -> m.CardEvidence:
        """Why and evidence for one card on your list: each source it stands on, opened as
        you, most depended on first, with the line that bears on it and a link into its
        original system (or why there is none). Nothing is written."""
        from . import card_evidence
        return card_evidence.for_item(backend, who, item_id)

    @app.post("/api/assist/items/{item_id}/refine", response_model=AssistRefineResponse,
              tags=["actions"], responses={**_ERR, 403: {"model": m.ErrorResponse}})
    def assist_item_refine(item_id: str, body: AssistRefineRequest,
                           who: Reader = Depends(reader)) -> AssistRefineResponse:
        """Refine an Assist draft, reply, or Quote/PO payload in-place inside the card: the
        drafting model rewrites it from the instruction, every figure and recipient bound to
        the draft, the instruction and the card's facts (``operating.draft_refine``). Returns
        a preview with the change notes for Before/After comparison; never sends emails or
        writes to external systems."""
        return refine_assist_item(backend, who, item_id, body)


def _with_hand(item: m.AutopilotPrepared, hands: Mapping[str, Mapping[str, Any]],
               me: set[str]) -> m.AutopilotPrepared:
    """Attach who passed a matter and to whom (from ``handed.jsonl``), preserving an
    optional 1-line handoff note on the recipient's card."""
    row = hands.get(item.item_id)
    if not row:
        return item
    note = str(row.get("note") or "").strip()
    if str(row.get("to") or "").lower() in me or row.get("to") in me:
        by_name = str(row.get("by_name") or "A colleague").strip()
        label = f"{by_name}: {note}" if note else by_name
        return item.model_copy(update={"handed_from": label})
    to_name = str(row.get("to_name") or "a colleague").strip()
    label = f"{to_name} ({note})" if note else to_name
    return item.model_copy(update={"handed_to": label})


def _hand_matter(backend: Any, reader: Reader, item_id: str,
                 body: m.AutopilotHandRequest) -> None:
    """Record passing an Assist matter to a colleague in ``handed.jsonl`` under fail-closed
    colleague validation; nothing is sent or written to external systems."""
    from datetime import datetime, timezone
    from .autopilot_area import HAND_FILE, _iso
    from operating.card_actions import Journal
    state = backend._apa_state()
    if state is None:
        raise UserFacing("action_refused", "The autopilot's state directory is not configured "
                         "on this server.", 409)
    me = backend._apa_me(reader)
    viewing = getattr(backend, "view_as", None)
    to = viewing.named(body.to, me) if viewing is not None and viewing.available else None
    if to is None:
        raise UserFacing("not_found", "That person cannot be given items.", 404)
    (state / HAND_FILE).parent.mkdir(parents=True, exist_ok=True)
    with Journal(state / HAND_FILE).locked() as held:
        held.append({
            "event": "item_hand",
            "item_id": item_id,
            "to": to[0],
            "to_name": to[1],
            "by": sorted(me)[0],
            "by_name": viewing.name_among(me),
            "at": _iso(datetime.now(timezone.utc)),
            "note": (body.note or "").strip() or None,
            "matter": True,
        })


def _journal_decision(backend: Any, reader: Reader, item_id: str,
                      body: m.AutopilotDecisionRequest) -> None:
    """The person's word on a matter, in the decisions journal the queue's cards use, so the
    list stops showing it at once (a done or not-needed matter is closed by the next matters
    cycle; a Later one comes back when its time is up)."""
    from datetime import datetime, timedelta, timezone
    from .autopilot_area import DECISIONS_FILE, SNOOZE_DAYS, _instant, _iso
    from operating.card_actions import Journal
    state = backend._apa_state()
    if state is None:
        raise UserFacing("action_refused", "The autopilot's state directory is not configured "
                         "on this server.", 409)
    now = datetime.now(timezone.utc)
    row: dict[str, Any] = {"event": "item_decision", "item_id": item_id,
                           "decision": body.decision, "at": _iso(now),
                           "by": sorted(backend._apa_me(reader))[0],
                           "note": (body.note or "").strip() or None, "matter": True}
    if body.decision == "snooze":
        until = _instant(body.until)
        if until is None or until <= now or until > now + timedelta(days=SNOOZE_DAYS):
            raise UserFacing("bad_request", f"Later needs a time in the next {SNOOZE_DAYS} "
                             "days.", 422)
        row["until"] = _iso(until)
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with Journal(state / DECISIONS_FILE).locked() as held:
        held.append(row)


def _put_off(backend: Any, state: Any, items: Sequence[Mapping[str, Any]]) -> list:
    """The matters the person already closed or put off since their basis message (their word
    in the decisions journal), left out of the list until the cycle catches up."""
    from datetime import datetime, timezone
    from operating.card_actions import Journal
    from .autopilot_area import DECISIONS_FILE, _instant
    if state is None or not (state / DECISIONS_FILE).exists():
        return list(items)
    said: dict[str, dict[str, Any]] = {}
    for row in Journal(state / DECISIONS_FILE).rows():
        if row.get("matter"):
            iid = str(row.get("item_id"))
            if row.get("decision") == "open":
                said.pop(iid, None)
            else:
                said[iid] = row
    if not said:
        return list(items)
    now = datetime.now(timezone.utc)
    out = []
    for i in items:
        d = said.get(i.item_id)
        at = _instant(d.get("at")) if d else None
        basis = _instant(i.created_at)
        if at is not None and (basis is None or at > basis):
            if d["decision"] in ("accept", "reject"):
                continue
            until = _instant(d.get("until"))
            if d["decision"] == "snooze" and until is not None and until > now:
                continue
        out.append(i)
    return out


def _decided(item_id: str, owner: str, decision: Optional[str]) -> m.AutopilotItem:
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return m.AutopilotItem(
        item_id=item_id, autopilot="assist", label="Assist", title="", workflow="assist",
        system="other", owner=owner, mine=True, due_at=now, created_at=now, today=True,
        state="accepted" if decision == "accept" else "rejected" if decision == "reject"
        else "waiting",
        decision=m.AutopilotDecision(decision=decision, at=now, by_you=True)
        if decision else None)
