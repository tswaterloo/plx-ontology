"""The reader's permission door, in its parts, for reopening a kept Ask answer
(``ask_reopen``): what the door mark digests, so a moved mark can be told apart from
access that really changed.

The door mark (``ask_answer_cache.resolve_door_mark``) digests the reader's identity, the
page door's ``access_mark`` (the access classes held, document-resolved classes, hidden
handles, column allow-lists, refused views, the grant and hidden-documents digests, the
revocation epoch), the revocation epoch and exclusion stamp again, and the communications
scope (Teams windows, transcripts, hidden documents). Measured 12-02/03: the owner's mark
moved 20 times in 16 h (query store), once 35 s apart. The digest keeps no parts, so which
part moved each time is not known for those; the parts that move without any access change
by construction are the held classes (append-only ids, 40,572 now: every refresh that makes
a new audience pattern appends one, and a full reader holds it) and the Teams windows (one
more chat per new chat). Both only WIDEN access. ``moved`` names the parts that differ, and
each reopen logs them, so the churn is counted from now on.

So with each answer the door's parts are kept beside its mark (``remember``, in the query
store's ``door_parts``), and on reopening ``widened`` compares them with the parts now:
the mark is as good as unchanged only when nothing that can narrow access moved:

* equal: who the reader is (tenant, principals, clearance, the full-read grant, view-as:
  the door key without the session's service and sign-in mode, which name how the same
  person signed in, never what they may read: 12-05, the owner's walk, page-measure and
  link sessions are one reader whose doors differ only in what the parts below compare),
  the people-exclusion rule stamp, ``door_state`` (revocation epoch, exclusion tag: any
  narrowing of a class bumps the epoch, ``door.access_mark``), the document-hidden
  handles, the communications people tag and hidden documents;
* only grown: the held and document-resolved classes (int4 multiranges), each masked
  column's allow-list (no column newly masked), the communications audience and marks,
  each Teams chat's window (no chat lost, none starting later), the transcript rule.

The refused views are not compared: a view is refused to EVERY reader while its rows carry
a mark its masks do not cover yet (``door.reader_scope``: a rebuild state, decided from no
reader's access), so it says nothing about this reader's access. A kept result whose
statement names a view refused now is said to be updating (``ask_reopen.UPDATING``), never
opened and never called closed to the reader (12-05: ``measure_values`` refused during the
6:50 PM views rebuild).

Anything unreadable, missing or of another shape is not widened (re-checked instead).

``full_reader`` (the owner's 11-17 rule: the owner sees every business record, no checks):
the reader is the owner-open reader (``feedback.owner_open``: full read over every source
and every mailbox) whose page door now keeps nothing out of ANY business table (every
class with rows held, owner-only classes included, so the partner exclusion and the finance
markings, which keep classes from every other reader, make it False for anyone else), hides
no document-resolved row, masks no cell, and whose transcript rule is full. Such a reader
opens every kept result without a re-read, except one whose statement names a view refused
to everyone now (marks outrunning masks during a rebuild: ``measure_values`` on 12-03 and
12-05), which is said to be updating (``ask_reopen.UPDATING``) until the rebuild is done.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import zlib
from datetime import datetime
from typing import Any, Mapping, Optional

LOG = logging.getLogger("operator_api.ask_reopen")
PARTS_V = 1


def door_of(backend: Any, reader: Any) -> Optional[tuple[Mapping[str, Any], str, Any]]:
    """(the decided page door, the store's dsn, the communications settings) of the
    reader now, or None (no doors, not decided)."""
    doors = getattr(backend, "doors", None)
    if doors is None:
        return None
    try:
        got = doors.get(reader) or doors.decide_now(reader)
    except Exception as error:  # noqa: BLE001 - not decidable: said by None
        LOG.warning("ask reopen: the reader's door was not decided (%s)", type(error).__name__)
        return None
    if not got:
        return None
    door = got[0]
    decided = door if isinstance(door, Mapping) else getattr(door, "decided", None)
    if not isinstance(decided, Mapping) or not got[1]:
        return None
    return decided, got[1], (got[2] if len(got) > 2 else None)


def kept_out(pg: Any, decided: Mapping[str, Any], views: Optional[list[str]], *,
             refused_counts: bool = True) -> bool:
    """Whether the door keeps any row or cell of ``views`` (None: of every business table
    the door counts) out: a refused view, a masked cell, a class with rows it does not
    hold, a document-hidden row. An unset setting holds nothing (True)."""
    from operating.pg import business_views as bv, door as pgdoor
    settings = decided.get("settings") or {}
    held, dheld, hidden = (settings.get(pgdoor.HELD), settings.get(pgdoor.DHELD),
                           settings.get("plx.d_hidden"))
    if not all(isinstance(x, str) for x in (held, dheld, hidden)):
        return True
    refused = list(decided.get("refused") or ()) if refused_counts else []
    if (views is None and refused) or any(v in refused for v in views or ()):
        return True
    masked = decided.get("withheld") or {}
    if any(int(x or 0) for v, cols in masked.items() if views is None or v in views
           for x in (cols or {}).values()):
        return True
    where = "" if views is None else "c.view = ANY(%(views)s) AND "
    # Materialize the int4multirange casts once (int4multirange_in is STABLE, so casting
    # inline re-parsed a ~1,200-range literal on all 40k+ class_counts rows: 8.6 s -> 9 ms).
    if pg.execute(
            "WITH h AS MATERIALIZED ("
            "SELECT NULLIF(%(held)s, '')::int4multirange AS held, "
            "NULLIF(%(dheld)s, '')::int4multirange AS dheld) "
            f"SELECT 1 FROM {bv.SCHEMA}.{pgdoor.COUNTS} c, h WHERE {where}c.rows > 0 AND NOT "
            "((c.access_class <@ h.held OR c.access_class <@ h.dheld) IS TRUE) LIMIT 1",
            {"views": views, "held": held, "dheld": dheld}).fetchone():
        return True
    lwhere = "" if views is None else "l.view = ANY(%(views)s) AND "
    if hidden not in ("", "{}") and pg.execute(
            "WITH h AS MATERIALIZED (SELECT %(hidden)s::text[] AS hidden) "
            f"SELECT 1 FROM {bv.SCHEMA}.{pgdoor.LINEAGE} l, h WHERE {lwhere}l.handle = "
            "ANY(h.hidden) LIMIT 1", {"views": views, "hidden": hidden}).fetchone():
        return True
    return False


def full_reader(backend: Any, reader: Any) -> Optional[frozenset[str]]:
    """The views refused to everyone now (a view whose rows carry a mark it does not mask:
    a rebuild state, ``door.reader_scope``) when ``reader`` reads every other business
    record now with nothing kept out (module docstring); None when not (any doubt). A
    statement naming a refused view is said to be updating (``ask_reopen.check``)."""
    from .feedback import owner_open
    session = getattr(reader, "session", None)
    if not owner_open(session):      # full read over every source and every mailbox
        return None
    got = door_of(backend, reader)
    if got is None:
        return None
    decided, dsn, comms = got
    try:
        self_rule = json.loads((comms or {}).get("plx.reader_self") or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(self_rule, Mapping) or self_rule.get("full") is not True:
        return None
    from operating.page_reads import pool_for
    try:
        with pool_for(dsn).connection() as pg:
            with pg.transaction():
                pg.execute("SET TRANSACTION READ ONLY")
                if kept_out(pg, decided, None, refused_counts=False):
                    return None
    except Exception as error:  # noqa: BLE001 - not decidable: not full, logged
        LOG.warning("ask reopen: the full-reader door was not read (%s: %s)",
                    type(error).__name__, error)
        return None
    return frozenset(str(v) for v in decided.get("refused") or ())


# ---------------------------------------------------------------- the mark, in its parts

def parts_now(backend: Any, reader: Any) -> Optional[dict[str, Any]]:
    """The door's parts now (module docstring), or None when any is unreadable."""
    from operating.pg import door as pgdoor
    from . import ask_answer_cache
    from .door_value import _rule_stamp
    from .doors import reader_key
    got = door_of(backend, reader)
    key = reader_key(reader)
    rule = _rule_stamp()
    state = ask_answer_cache._db_door_state(backend)
    if got is None or key is None or rule is None or state is None:
        return None
    decided, _dsn, comms = got
    settings = decided.get("settings") or {}
    if not all(isinstance(settings.get(k), str) for k in (pgdoor.HELD, pgdoor.DHELD,
                                                         "plx.d_hidden")):
        return None
    return {"v": PARTS_V, "who": [str(x) for x in key], "rule": str(rule),
            "state": [state[0], str(state[1])], "revoked": decided.get("revoked"),
            "held": settings[pgdoor.HELD], "dheld": settings[pgdoor.DHELD],
            "hidden": settings["plx.d_hidden"],
            "cols": {k: v for k, v in settings.items() if k.startswith("plx.r_")},
            "refused": sorted(str(v) for v in decided.get("refused") or ()),
            "comms": dict(comms) if isinstance(comms, Mapping) else None}


def _ranges(text: Any) -> Optional[list[tuple[int, int]]]:
    """An int4multirange literal ('{[1,4),[7,8)}', '{}') as sorted, merged half-open
    (lo, hi) pairs."""
    if not isinstance(text, str) or not text.startswith("{") or not text.endswith("}"):
        return None
    body = text[1:-1].strip()
    if not body:
        return []
    raw: list[tuple[int, int]] = []
    for part in body.split("),"):
        part = part.strip().rstrip(")")
        if not part.startswith("["):
            return None
        try:
            lo, hi = (int(x) for x in part[1:].split(","))
        except ValueError:
            return None
        if lo > hi:
            return None
        if lo < hi:
            raw.append((lo, hi))
    if not raw:
        return []
    raw.sort()
    merged: list[tuple[int, int]] = [raw[0]]
    for lo, hi in raw[1:]:
        plo, phi = merged[-1]
        if lo <= phi:
            if hi > phi:
                merged[-1] = (plo, hi)
        else:
            merged.append((lo, hi))
    return merged


def _covers(now: Any, then: Any) -> bool:
    """Every id in the multirange ``then`` is in ``now`` (O(|now| + |then|) sweep)."""
    a, b = _ranges(now), _ranges(then)
    if a is None or b is None:
        return False
    i, n = 0, len(a)
    for lo, hi in b:
        while i < n and a[i][1] <= lo:
            i += 1
        if i >= n or a[i][0] > lo or a[i][1] < hi:
            return False
    return True


def _set(text: Any) -> Optional[set]:
    try:
        got = json.loads(text) if isinstance(text, str) else None
    except ValueError:
        return None
    return {str(x) for x in got} if isinstance(got, list) else None


def _start(value: Any) -> Optional[float]:
    if value == "-infinity":
        return float("-inf")
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _comms_widened(then: Any, now: Any) -> bool:
    if then is None or now is None:
        return then is None and now is None
    for key in ("plx.reader_people", "plx.reader_hidden"):
        if then.get(key) != now.get(key):
            return False
    for key in ("plx.reader_audience", "plx.reader_marks"):
        a, b = _set(then.get(key)), _set(now.get(key))
        if a is None or b is None or not a <= b:
            return False
    try:
        t_teams, n_teams = (json.loads(x.get("plx.reader_teams") or "null")
                            for x in (then, now))
        t_self, n_self = (json.loads(x.get("plx.reader_self") or "null") for x in (then, now))
    except (TypeError, ValueError):
        return False
    if not isinstance(t_teams, Mapping) or not isinstance(n_teams, Mapping):
        return False
    for chat, start in t_teams.items():
        was, now_at = _start(start), _start(n_teams.get(chat))
        if chat not in n_teams or was is None or now_at is None or now_at > was:
            return False
    if not isinstance(t_self, Mapping) or not isinstance(n_self, Mapping):
        return False
    if n_self.get("full") is True:
        return True
    if t_self.get("dept_ids") and any(t_self.get(k) != n_self.get(k)
                                      for k in ("dept_ids", "person", "min")):
        return False   # the department rule then read differently now: not known to be wider
    return t_self.get("full") is not True and {str(i) for i in t_self.get("ids") or ()} <= {
        str(i) for i in n_self.get("ids") or ()}


def widened(then: Any, now: Any) -> bool:
    """Whether access went from ``then`` to ``now`` without anything narrowing (module
    docstring)."""
    if not isinstance(then, Mapping) or not isinstance(now, Mapping):
        return False
    if then.get("v") != PARTS_V or now.get("v") != PARTS_V:
        return False
    for key in ("rule", "state", "revoked", "hidden"):
        if then.get(key) != now.get(key) or then.get(key) is None:
            return False
    if _identity(then.get("who")) is None or _identity(then.get("who")) != _identity(
            now.get("who")):
        return False
    if not (_covers(now.get("held"), then.get("held"))
            and _covers(now.get("dheld"), then.get("dheld"))):
        return False
    t_cols, n_cols = then.get("cols") or {}, now.get("cols") or {}
    if set(n_cols) - set(t_cols) or any(not _covers(n_cols.get(c), r)
                                        for c, r in t_cols.items()):
        return False
    return _comms_widened(then.get("comms"), now.get("comms"))


# ``doors.reader_key``'s fields: (tenant, principals, clearance, access, service, mode,
# view_as); the service (4) and sign-in mode (5) are how the reader signed in, not who
WHO_FIELDS = 7
SIGN_IN_FIELDS = (4, 5)


def _identity(who: Any) -> Optional[tuple[str, ...]]:
    """Who the reader of a door key is (``widened``): the key without its service and
    sign-in mode; None for anything not a whole key (never equal)."""
    if not isinstance(who, (list, tuple)) or len(who) != WHO_FIELDS:
        return None
    return tuple(str(x) for i, x in enumerate(who) if i not in SIGN_IN_FIELDS)


def moved(then: Any, now: Any) -> list[str]:
    """The names of the parts that differ between ``then`` and ``now`` (for the log)."""
    if not isinstance(then, Mapping) or not isinstance(now, Mapping):
        return ["all"]
    out = [k for k in sorted(set(then) | set(now)) if k != "comms" and then.get(k) != now.get(k)]
    t_c, n_c = then.get("comms") or {}, now.get("comms") or {}
    out += [f"comms.{k}" for k in sorted(set(t_c) | set(n_c)) if t_c.get(k) != n_c.get(k)]
    return out


def _pack(parts: Mapping[str, Any]) -> bytes:
    return zlib.compress(json.dumps(parts, sort_keys=True).encode())


def kept_parts(backend: Any, mark: str, reader_key: str) -> Optional[dict[str, Any]]:
    """The parts kept for this reader's ``mark``, or None."""
    from . import ask_queries as aq
    try:
        store = aq.store_for(backend)
        row = store.door_parts(mark) if store is not None else None
    except (OSError, sqlite3.Error) as error:
        LOG.error("ask reopen: the door parts could not be read (%s)", type(error).__name__)
        return None
    if row is None or row["reader"] != reader_key:
        return None
    try:
        return json.loads(zlib.decompress(row["body"]))
    except (zlib.error, ValueError):
        return None


def remember(backend: Any, reader: Any, mark: Optional[str]) -> None:
    """Keep the door's parts under ``mark`` when they are the parts of that mark: read
    between two reads of the mark that both give it (a mark moved meanwhile: not kept,
    the answer is re-checked when reopened). Never fails the answer (logged)."""
    if not mark:
        return
    from . import ask_queries as aq
    try:
        if kept_parts(backend, mark, str(getattr(reader, "key", ""))) is not None:
            return
        parts = parts_now(backend, reader)
        door_fn = getattr(backend, "_ask_door_mark", None)
        after = door_fn(reader) if callable(door_fn) else None
        store = aq.store_for(backend)
        if parts is None or after != mark or store is None:
            return
        store.put_door_parts(mark, str(reader.key), _pack(parts))
    except Exception as error:  # noqa: BLE001 - only a later reopen re-reads more
        LOG.warning("ask reopen: the door parts were not kept (%s: %s)",
                    type(error).__name__, error)


__all__ = ["door_of", "full_reader", "kept_out", "kept_parts", "moved", "parts_now",
           "remember", "widened"]
