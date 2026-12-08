"""Which metric cards a person's Home starts with, learned from what they work on (owner 12-02:
"learn people's jobs from what they do"; no role, page or person is named here).

The signal is the records each person acted on over the work graph's window (13 weeks), as the
matters cycle counts them by record type (``operating.person_work``: mail they sent that names a
record, Teams, system entries such as a QC release check or a Sage receipt, Planner tasks,
approvals). The API may not read the actions themselves (migrations 0062/0063); it reads only
those counts (``assist.person_work``, 0102: person, record type, count).

A catalogue measure (``operating/measures.json``) is over one record type: the type whose tables
hold the measure's view (``biz.record_types.tables``), or the type its ``source`` names. Home has
``SLOTS`` metric places (three cards and three in the pulse). The types a person worked on are
ranked by how much of their work each is, weighed against the company's: records x (their share of
the type / everyone's share), so a type every desk touches (purchase orders in everyone's mail)
ranks below one that is theirs in particular. The places are shared out over the ranked types in
proportion to that weight (largest remainder); a type's measures go in catalogue order, the ones
that read as things stand now before the ones by month. The cards then take one measure from each
type in rank order, round and round.

The owner, a full reader and a company-wide leader keep the company view (``basis`` company); a
person with no measured work gets ``basis`` none (the app's org-chart start, said as such); a read
that fails is logged and said (``unread``), never an empty Home passed off as theirs. Their own
Customize choices are kept in the app and always win over this start.
"""

from __future__ import annotations

from collections import defaultdict
import logging
import threading
import time
from typing import Any, Mapping, Optional, Sequence

from . import models as m

log = logging.getLogger(__name__)

WINDOW_DAYS = 91            # the work graph's window: 13 weeks
SLOTS = 6                   # Home's metric places: three cards, three in the pulse
REFRESH_SECONDS = 300       # the stored counts are read again after five minutes

WORK_SQL = ("SELECT person, record_type, records, window_days, counted_at "
            "FROM assist.person_work")
TYPES_SQL = "SELECT type, coalesce(name, type), tables FROM biz.record_types"


class _Held:
    def __init__(self) -> None:
        self.at = 0.0
        self.people: dict[str, dict[str, int]] = {}
        self.everyone: dict[str, int] = {}
        self.tables: dict[str, list[str]] = {}      # table -> record types held in it
        self.names: dict[str, str] = {}
        self.error: Optional[str] = None
        self.counted_at: Optional[str] = None
        self.window_days = WINDOW_DAYS


_LOCK = threading.Lock()
_HELD: dict[int, _Held] = {}


def read_work(conn: Any) -> _Held:
    """Per person, the distinct records they acted on by record type, as the matters cycle last
    counted them (``assist.person_work``), and the record types' tables and names. No count kept
    yet is said (``error``), never read as nobody having worked."""
    held = _Held()
    latest = None
    for person, rtype, n, days, at in conn.execute(WORK_SQL).fetchall():
        held.people.setdefault(str(person).lower(), {})[str(rtype)] = int(n)
        held.everyone[str(rtype)] = held.everyone.get(str(rtype), 0) + int(n)
        held.window_days = int(days)
        latest = at if latest is None or (at is not None and at > latest) else latest
    if not held.people:
        held.error = "not_counted"
    held.counted_at = latest.isoformat() if latest is not None else None
    for rtype, name, tables in conn.execute(TYPES_SQL).fetchall():
        held.names[str(rtype)] = str(name)
        for t in tables or ():
            held.tables.setdefault(str(t), []).append(str(rtype))
    held.at = time.time()
    return held


def _held(backend: Any) -> _Held:
    key = id(backend)
    with _LOCK:
        got = _HELD.get(key)
        if got is not None and time.time() - got.at < REFRESH_SECONDS:
            return got
        try:
            with backend.pg().connection() as conn:
                got = read_work(conn)
        except Exception as exc:  # noqa: BLE001 - said on Home as "unread", logged here
            log.warning("home fit: the stored work counts could not be read: %r", exc)
            got = _Held()
            got.error = "unread"
            got.at = time.time() - REFRESH_SECONDS + 60    # tried again within a minute
        _HELD[key] = got
        return got


def measure_type(entry: Mapping[str, Any], tables: Mapping[str, Sequence[str]]) -> list[str]:
    """The record types a catalogue measure is over: its ``source`` type, or the types whose
    tables hold its view."""
    src = entry.get("source")
    if isinstance(src, Mapping) and src.get("type"):
        return [str(src["type"])]
    return [t for t in tables.get(str(entry.get("view") or ""), ()) if t]


def rank(mine: Mapping[str, int], everyone: Mapping[str, int]) -> list[tuple[str, float]]:
    """``mine``'s types by weight: records x (their share of the type / everyone's share of
    it), heaviest first (ties by name)."""
    total_mine = sum(mine.values())
    total_all = sum(everyone.values())
    out = []
    for t, n in mine.items():
        base = everyone.get(t, 0) / total_all if total_all else 0.0
        if n <= 0 or base <= 0 or total_mine <= 0:
            continue
        out.append((t, n * (n / total_mine) / base))
    return sorted(out, key=lambda x: (-x[1], x[0]))


def apportion(weights: Sequence[tuple[str, float]], slots: int) -> dict[str, int]:
    """``slots`` shared over the weighted types in proportion (largest remainder; ties to the
    heavier type)."""
    total = sum(w for _t, w in weights)
    if total <= 0 or slots <= 0:
        return {}
    exact = [(t, slots * w / total) for t, w in weights]
    got = {t: int(x) for t, x in exact}
    left = slots - sum(got.values())
    order = sorted(range(len(exact)), key=lambda i: (-(exact[i][1] - int(exact[i][1])), i))
    for i in order[:left]:
        got[exact[i][0]] += 1
    return {t: k for t, k in got.items() if k > 0}


def pick(mine: Mapping[str, int], everyone: Mapping[str, int],
         measures: Sequence[tuple[str, Mapping[str, Any]]],
         tables: Mapping[str, Sequence[str]], slots: int = SLOTS
         ) -> tuple[list[str], list[tuple[str, float]]]:
    """(the measure tile ids for the person's cards, in card order; their ranked work types).
    ``measures``: (tile id, catalogue entry) the person may be shown, in catalogue order."""
    by_type: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for order, (tile_id, entry) in enumerate(measures):
        if entry.get("tile_by"):           # a breakdown, not one figure for a card
            continue
        for t in measure_type(entry, tables):
            by_type[t].append((0 if not entry.get("date") else 1, order, tile_id))
    weights = [(t, w) for t, w in rank(mine, everyone) if by_type.get(t)]
    places = apportion(weights, slots)
    queues = [[tid for *_k, tid in sorted(by_type[t])][:places[t]] for t, _w in weights
              if t in places]
    cards: list[str] = []
    while any(queues):
        for q in queues:
            if q:
                tid = q.pop(0)
                if tid not in cards:
                    cards.append(tid)
    return cards, weights


def person_ids(backend: Any, reader: Any) -> list[str]:
    """The reader's object ids: their staff rows' ids and the session's own (no address)."""
    from .home_needs import _matched_staff_rows, _reader_identities
    ids = {str(r.get("person_id") or "").strip().lower() for r in _matched_staff_rows(backend, reader)}
    ids |= {i for i in _reader_identities(reader) if "@" not in i and ":" not in i}
    return sorted(i for i in ids if i)


def fit(backend: Any, reader: Any, specs: Sequence[Any]) -> m.HomeFit:
    """The start of ``reader``'s Home from their own work (module doc), over the built-in
    tiles ``specs`` they may be shown."""
    from operating import measures as ms
    from . import feedback as fb
    from .insights import MEASURE_TILE
    session = getattr(reader, "session", None)
    # who may read the whole company (a permission, never a title): the company basis
    if fb.owner_open(session) or fb.has_full_read_access(session):
        return m.HomeFit(basis="company", window_days=WINDOW_DAYS)
    held = _held(backend)
    if held.error:
        if held.error == "not_counted":
            log.warning("home fit: no work counts stored yet (assist.person_work is empty)")
        return m.HomeFit(basis="unread", window_days=held.window_days)
    mine: dict[str, int] = defaultdict(int)
    for pid in person_ids(backend, reader):
        for t, n in (held.people.get(pid) or {}).items():
            mine[t] += n
    catalogue = ms.measures()
    shown = [(s.id, catalogue[s.id[len(MEASURE_TILE):]]) for s in specs
             if s.id.startswith(MEASURE_TILE) and s.id[len(MEASURE_TILE):] in catalogue]
    cards, weights = pick(mine, held.everyone, shown, held.tables)
    if not cards:
        return m.HomeFit(basis="none", window_days=held.window_days, counted_at=held.counted_at)
    total = sum(mine.values())
    return m.HomeFit(
        basis="work", window_days=held.window_days, counted_at=held.counted_at, measures=cards,
        work=[m.HomeWork(type=t, name=held.names.get(t, t), records=mine[t],
                         share=round(mine[t] / total, 3) if total else 0.0)
              for t, _w in weights])
