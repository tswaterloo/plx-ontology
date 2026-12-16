"""Compare Portal rewrites with the version already projected by the delta."""

from __future__ import annotations

from itertools import groupby
import json
import sqlite3
from typing import Any, Iterable, Sequence


class Restamps:
    """Remember only successful comparisons in the delta state's existing metadata.

    Mirror edits archive the old run and append a new capture, including lineage
    reclassifications. Once all versions between a baseline and a rewrite compare
    equal we need only the baseline and the tail beginning with that rewrite.
    Keep both endpoints in the next check. Never skip removals or any new version.
    A changed baseline, field set, or capture format invalidates the comparison.
    """

    def __init__(self, state: Any, plan: Any, has_reason: bool):
        self.state, self.plan, self.has_reason = state, plan, has_reason
        self.paths: dict[str, list[str]] = {}
        self.previous: dict[str, dict[str, list[int]]] = {}
        self.checked: dict[str, dict[str, list[int]]] = {}
        # the comparisons :meth:`same_many` made and the most worker processes it used
        self.compared = {"jobs": 0, "workers": 1}

    def same(self, conn: sqlite3.Connection, key: tuple[str, str],
             mark: int | None, capture: int) -> bool:
        relation, name = key
        self._ready(relation)
        return _restamped(conn, self.plan, key, mark, self.has_reason,
                          paths=self.paths[relation], prior=self.previous[relation].get(name),
                          checked=self.checked[relation], capture=capture)

    def _ready(self, relation: str) -> None:
        if relation not in self.paths:
            paths = sorted(_paths(self.plan, relation))
            saved = self.state.get("restamps/v1/" + relation)
            self.paths[relation] = paths
            self.previous[relation] = (saved[2] if saved and saved[:2] == [paths, self.has_reason]
                                       else {})
            self.checked[relation] = {}

    def same_many(self, conn: sqlite3.Connection, mirror: Any,
                  jobs: Sequence[tuple[tuple[str, str], int | None, int]], *,
                  workers: int = 1) -> list[bool]:
        """:meth:`same` of each ``(key, mark, capture)`` in ``jobs``, in their order. Each
        comparison reads only its own key's versions and its own earlier comparison, so
        with ``workers`` > 1 and at least ``PARALLEL_JOBS`` of them they are made by worker
        processes, each reading ``mirror`` (the file ``conn`` reads) through its own
        read-only connection, ``PARALLEL_CHUNK`` keys a task; every one's result and kept
        comparison are those :meth:`same` gives, taken in in ``jobs`` order."""
        self.compared["jobs"] += len(jobs)
        if workers < 2 or len(jobs) < PARALLEL_JOBS:
            return [self.same(conn, key, mark, capture) for key, mark, capture in jobs]
        import concurrent.futures as futures
        import multiprocessing
        from ontology import parent_watch
        from ontology.store import main_not_imported
        for key, _mark, _capture in jobs:
            self._ready(key[0])
        tasks = [[(key, mark, capture, self.previous[key[0]].get(key[1]))
                  for key, mark, capture in jobs[at:at + PARALLEL_CHUNK]]
                 for at in range(0, len(jobs), PARALLEL_CHUNK)]
        paths = {relation: self.paths[relation] for relation in {k[0] for k, _m, _c in jobs}}
        out: list[bool] = []
        self.compared["workers"] = max(self.compared["workers"], min(workers, len(tasks)))
        with futures.ProcessPoolExecutor(
                max_workers=min(workers, len(tasks)),
                mp_context=multiprocessing.get_context("spawn"),
                **parent_watch.pool_init(_open_worker, (str(mirror), paths,
                                                        self.has_reason))) as pool:
            with main_not_imported():   # a worker never runs the caller's main again
                mapped = list(pool.map(_same_chunk, tasks))
            for chunk, results in zip(tasks, mapped):
                for (key, _mark, _capture, _prior), (same, kept) in zip(chunk, results):
                    if kept is not None:
                        self.checked[key[0]][key[1]] = kept
                    out.append(same)
        return out

    def save(self) -> None:
        # Replace each touched relation's previous batch. A miss costs a full comparison.
        for relation, checked in self.checked.items():
            self.state.put("restamps/v1/" + relation,
                           [self.paths[relation], self.has_reason, checked])


# Comparisons made by worker processes once a scan has this many (``Restamps.same_many``),
# this many keys a task.
PARALLEL_JOBS = 2000
PARALLEL_CHUNK = 500
_WORKER: dict[str, Any] = {}


def _open_worker(mirror: str, paths: dict[str, list[str]], has_reason: bool) -> None:
    from ontology.delta_io import _ro
    _WORKER.update(conn=_ro(mirror), paths=paths, has_reason=has_reason)


def _same_chunk(chunk: Sequence[tuple[tuple[str, str], int | None, int, Any]]
                ) -> list[tuple[bool, list[int] | None]]:
    """``_restamped`` of each ``(key, mark, capture, prior)`` and the comparison it kept."""
    out = []
    for key, mark, capture, prior in chunk:
        key = (key[0], key[1])
        checked: dict[str, list[int]] = {}
        same = _restamped(_WORKER["conn"], None, key, mark, _WORKER["has_reason"],
                          paths=_WORKER["paths"][key[0]], prior=prior, checked=checked,
                          capture=capture)
        out.append((same, checked.get(key[1])))
    return out


def served_captures(base: Any, conn: sqlite3.Connection, keys: Iterable[tuple[str, str]]
                    ) -> dict[tuple[str, str], int]:
    """Mirror record -> the newest capture any served version of it cites, for these
    Portal records: the version a layer (or the generation) projected it from (a
    stamp-only run cites its last capture). A record a cycle opened without a discovery
    mark (the reproject queue, a back-link, an awaited arrival) is judged against it;
    with no baseline every restamp of it was a change and it was followed again with
    its whole closure (12-14: all 5,681 purchase orders, a 3 h cycle, after a
    migration's reproject; 38,574 Portal records held no mark). Only handles minted by
    this mirror file's generation count (capture ids of another file do not compare); a
    record with none is left out, so it is followed as before."""
    from ontology.delta import _chunks, handle_prefix, portal_capture
    row = conn.execute("SELECT value FROM mirror_meta WHERE name = 'generation'").fetchone()
    generation = row[0] if row is not None else None
    prefixes = {handle_prefix("portal_api", key): key for key in set(keys)}
    out: dict[tuple[str, str], int] = {}
    if generation is None:
        return out
    for rows in base._parts(
            "SELECT p.value, v.l1_handle FROM json_each(?) p JOIN object_versions v "
            "ON v.l1_handle >= p.value AND v.l1_handle < p.value || ?",
            ((json.dumps(list(part)), "\U0010ffff") for part in _chunks(sorted(prefixes)))):
        for prefix, handle in rows:
            parsed = portal_capture(handle)
            if parsed is not None and parsed[1] == generation:
                key = prefixes[prefix]
                out[key] = max(out.get(key, parsed[0]), parsed[0])
    return out


def _paths(plan: Any, relation: str) -> set[str]:
    paths = set()
    for bid in plan.by_relation.get(("portal_api", relation), ()):
        paths |= plan.read_paths(bid)
    return paths


def _restamped(conn: sqlite3.Connection, plan: Any, key: tuple[str, str],
               mark: int | None, has_reason: bool, *,
               paths: list[str] | None = None, prior: list[int] | None = None,
               checked: dict[str, list[int]] | None = None, capture: int | None = None) -> bool:
    """Every version since the one held at capture ``mark`` (the served generation's,
    or the one a layer was made from: the current one and any in between, so an
    A -> B -> A revert is a change) equals it on every field the ontology reads, write
    stamps aside."""
    if mark is None:
        return False
    if paths is None:
        paths = sorted(_paths(plan, key[0]))
    if not paths:
        return False
    held = conn.execute("SELECT MAX(capture_id) FROM row_version WHERE relation = ? AND "
                        "key_json = ? AND capture_id <= ?", (*key, mark)).fetchone()[0]
    if held is None:
        return False   # new to the generation
    if conn.execute("SELECT 1 FROM row_removal WHERE relation = ? AND key_json = ? LIMIT 1",
                    key).fetchone() is not None:
        return False

    # The mirror indexes put each capture's run in order. Include lineage even when
    # row_json is unchanged. Older mirrors have no capture reason.
    reason = ("(SELECT reason FROM capture WHERE capture.capture_id = r.capture_id)"
              if has_reason else "NULL")
    # Two disjoint index ranges avoid fetching the checked middle of a long history.
    select = (f"SELECT r.capture_id, r.row_json, {reason}, r.run_index FROM row_version r "
              "WHERE relation = ? AND key_json = ? AND capture_id ")
    order = " ORDER BY capture_id, run_index"
    # The pruner can remove even part of a multi-row run. Check the covered
    # interval's size from the covering index before reusing its comparison.
    covered = 0
    if (prior and prior[0] == held and capture is not None and held < prior[1] < capture
            and conn.execute("SELECT count(*) FROM row_version WHERE relation = ? "
                             "AND key_json = ? AND capture_id > ? AND capture_id < ?",
                             (*key, held, prior[1])).fetchone()[0] == prior[2]):
        covered = prior[2]
        history = conn.execute(select + "= ? UNION ALL " + select + ">= ?" + order,
                               (*key, held, *key, prior[1]))
    else:
        history = conn.execute(select + ">= ?" + order, (*key, held))
    versions = groupby(history, key=lambda r: r[0])
    first = next(versions, None)
    if first is None or first[0] != held:
        return False
    then = [json.loads(r[1]) for r in first[1]]

    from ontology.project import _cell

    def same(rows: Iterable[sqlite3.Row]) -> bool:
        count = 0
        for count, (version, raw, why, _) in enumerate(rows, 1):
            if count > len(then) or (version > held and why == "lineage_reclassification"):
                return False
            row, original = json.loads(raw), then[count - 1]
            if any(_cell(row, path) != _cell(original, path) for path in paths):
                return False
        return count == len(then)

    now = conn.execute(
        f"SELECT r.capture_id, r.row_json, {reason}, r.run_index FROM row_current r "
        "WHERE relation = ? AND key_json = ? ORDER BY run_index", key)
    if not same(now):
        return False
    for version, rows in versions:
        if not same(rows):
            return False
        if capture is not None and version < capture:
            covered += len(then)
    if checked is not None and capture is not None:
        checked[key[1]] = [held, capture, covered]
    return True
