"""Records waiting on an object they name that no store holds yet (``ontology.delta``).

A record naming another by that object's key (a Sage invoice line its invoice by
``invuniq``) is linked to it only when both are projected together. When the record is
read first and the object holds no identifier the record carries, the arriving object
cannot find it back: 11-25, 22 Sage invoice lines were read 14 minutes before their
invoices and served with no invoice (174,261.09 of November revenue missing). The delta
state's ``awaited`` table keeps, per followed record, every form of each key-named object
neither the base nor an earlier layer held when it was projected; the cycle that projects
one of them projects the records waiting on it in the same layer (``waiting_on``), and
each cycle opens again any record whose object has appeared since (``awaited_arrivals``).

The table is bounded (12-01 review): a wait older than ``AWAIT_DAYS`` expires (its object
never came: a dangling reference), dropped and counted in the cycle's ``awaited`` report
(``expired``, by target type); each cycle checks at most ``CHECK_CAP`` waited-on objects
for arrival, in rotation from where the last cycle stopped (``meta.awaited_cursor``), so
a backlog costs a cycle the same however large it grows (``checked`` of ``targets``).
``operating.ops_alarms_delta.awaited_checks`` alarms on ``records`` and ``oldest``.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import TYPE_CHECKING, Any, Iterable, Mapping

from ontology.delta_io import _chunks

if TYPE_CHECKING:
    from ontology.delta import Base, State

# A wait this old expires: the waited-on object has not arrived in a week (the race it
# covers resolves in minutes; a capture outage longer than this is its own alarm, and the
# record keeps its other links). Dropped waits are counted, never silent.
AWAIT_DAYS = 7
# Waited-on objects checked for arrival per cycle (one indexed range of the table and one
# lookup of the served store per 500); the rest are checked by the following cycles.
CHECK_CAP = 20_000
CURSOR = "awaited_cursor"   # meta: the last target the previous cycle checked


class AwaitedMixin:
    """``State``'s ``awaited`` table (delta state schema steps 2 and 3)."""

    conn: Any

    def await_targets(self, waits: Mapping[str, Mapping[Any, Iterable[str]]]) -> None:
        """Record, for each followed record (``waits``: source -> key -> object ids), the
        objects its values name by their key that no store holds yet (each form the
        value may take); a record's earlier waits it no longer has go. A record listed
        with none waits on nothing. Each record is one indexed delete (``awaited_by_record``):
        no scan of the table, however large."""
        from ontology.delta import _now
        now = _now()
        with self.transaction():
            for source, keys in waits.items():
                for key, targets in keys.items():
                    jkey, wanted = json.dumps(key), sorted(set(targets))
                    self.conn.execute(
                        "DELETE FROM awaited WHERE source = ? AND key = ? AND target NOT IN "
                        "(SELECT value FROM json_each(?))", (source, jkey, json.dumps(wanted)))
                    if wanted:
                        self.conn.executemany(
                            "INSERT OR IGNORE INTO awaited VALUES (?, ?, ?, ?)",
                            [(target, source, jkey, now) for target in wanted])

    def waiting_on(self, object_ids: Iterable[str]) -> dict[str, set[Any]]:
        """source -> the records waiting on one of these objects."""
        from ontology.delta import _tuple
        out: dict[str, set[Any]] = {}
        ids = sorted(set(object_ids))
        if not ids or self.conn.execute("SELECT 1 FROM awaited LIMIT 1").fetchone() is None:
            return out
        for part in _chunks(ids):
            for source, key in self.conn.execute(
                    "SELECT source, key FROM awaited WHERE target IN (SELECT value FROM "
                    "json_each(?))", (json.dumps(list(part)),)):
                out.setdefault(source, set()).add(_tuple(json.loads(key)))
        return out

    def expire_awaited(self, now: dt.datetime | None = None) -> dict[str, Any]:
        """Drop every wait older than ``AWAIT_DAYS``: the records (source, key) whose
        waits went and, per waited-on type, how many waits."""
        now = now or dt.datetime.now(dt.timezone.utc)
        cutoff = (now - dt.timedelta(days=AWAIT_DAYS)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        with self.transaction():
            rows = self.conn.execute("SELECT target, source, key FROM awaited "
                                     "WHERE since < ?", (cutoff,)).fetchall()
            self.conn.execute("DELETE FROM awaited WHERE since < ?", (cutoff,))
        by_type: dict[str, int] = {}
        for target, _source, _key in rows:
            kind = target.split(":", 1)[0]
            by_type[kind] = by_type.get(kind, 0) + 1
        return {"records": len({(r[1], r[2]) for r in rows}), "waits": len(rows),
                "by_type": dict(sorted(by_type.items()))}

    def awaited_round(self, cap: int = CHECK_CAP) -> tuple[list[str], int]:
        """The next ``cap`` waited-on objects after the last cycle's, in object order (a
        round of the table takes ceil(targets / cap) cycles, each object once), and how
        many distinct objects are waited on."""
        total = self.conn.execute("SELECT count(DISTINCT target) FROM awaited").fetchone()[0]
        after = self.get(CURSOR) or ""
        query = "SELECT DISTINCT target FROM awaited WHERE target > ? ORDER BY target LIMIT ?"
        got = [r[0] for r in self.conn.execute(query, (after, cap))]
        if not got and after:   # the round's end: the next one starts now
            got = [r[0] for r in self.conn.execute(query, ("", cap))]
        with self.transaction():   # a short share ends the round
            self.put(CURSOR, got[-1] if len(got) == cap else "")
        return got, int(total)

    def arrived(self, base: "Base", *, now: dt.datetime | None = None,
                cap: int = CHECK_CAP) -> tuple[dict[str, list[Any]], dict[str, Any]]:
        """The records waiting on an object the base (or an earlier layer, ``owned``) now
        holds, of this cycle's share of the waited-on objects (``awaited_round``), after
        the expired waits went (``expire_awaited``): source -> keys, and the counts of what
        waits (records, targets, checked, arrived, the oldest wait's start, expired)."""
        from ontology.delta import _order
        expired = self.expire_awaited(now)
        targets, total = self.awaited_round(cap)
        present = (base.exists(targets) | set(self.owned_records(targets))) if targets else set()
        out = self.waiting_on(present)
        records = self.conn.execute(
            "SELECT count(*) FROM (SELECT DISTINCT source, key FROM awaited)").fetchone()[0]
        oldest = self.conn.execute("SELECT min(since) FROM awaited").fetchone()[0]
        counts = {"records": int(records), "targets": total, "checked": len(targets),
                  "arrived": sum(len(v) for v in out.values()), "oldest": oldest,
                  "expired": expired}
        return {s: sorted(v, key=_order) for s, v in out.items()}, counts

    def settle_awaited(self, owned: Mapping[str, tuple[str, Any]]) -> None:
        """A layer projected these objects (object id -> its record): a wait of one of its
        records on one of its objects is met in it (both were projected together)."""
        if not owned or self.conn.execute("SELECT 1 FROM awaited LIMIT 1").fetchone() is None:
            return
        records = {(src, json.dumps(key)) for src, key in owned.values()}
        met: list[tuple[str, str, str]] = []
        for part in _chunks(sorted(owned)):
            met += [row for row in self.conn.execute(
                "SELECT target, source, key FROM awaited WHERE target IN (SELECT value FROM "
                "json_each(?))", (json.dumps(list(part)),)) if (row[1], row[2]) in records]
        self.conn.executemany("DELETE FROM awaited WHERE target = ? AND source = ? AND key = ?",
                              met)


def projects_as(binding: tuple[str, Mapping[str, Any]], row: Mapping[str, Any]) -> set[str]:
    """The object id (each form of its key value) a captured row projects as under one
    binding (type id, binding) keyed on one path; none for another key shape."""
    from ontology.project import _cell, object_id_of
    tid, b = binding
    own = b.get("key") or ()
    if len(own) != 1:
        return set()
    present, value = _cell(row, own[0])
    if not present or value in (None, "") or isinstance(value, (dict, list)):
        return set()
    return {object_id_of(tid, b["id"], {own[0]: f}) for f in {value, str(value)}}


def waits_of(keyed: Mapping[str, Mapping[Any, list[set[str]]]], held: set[str]
             ) -> dict[str, dict[Any, set[str]]]:
    """source -> key -> what each followed record waits on: every form of each object it
    names by key (``keyed``: the forms per named object) that no store holds (``held``);
    one form held means its link is projected now."""
    return {source: {key: {oid for ids in hops if not ids & held for oid in ids}
                     for key, hops in keys.items()}
            for source, keys in keyed.items() if keys}


def awaited_arrivals(state: "State", base: "Base", report: dict[str, Any]) -> int:
    """Open again the records waiting on an object that has arrived since they were
    projected: this cycle projects each with it, so the link between them is written. The
    counts go in the report (``awaited``); a record stays waiting until a cycle that
    projects it publishes."""
    arrived, counts = state.arrived(base)
    for source, keys in arrived.items():   # asked again each cycle: keeps its place
        state.add(source, keys, keep_place=True)
    report["awaited"] = counts
    return counts["arrived"]
