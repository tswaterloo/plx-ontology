"""Compare Portal rewrites with the version already projected by the delta."""

from __future__ import annotations

from itertools import groupby
import json
import sqlite3
from typing import Any, Iterable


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

    def same(self, conn: sqlite3.Connection, key: tuple[str, str],
             mark: int | None, capture: int) -> bool:
        relation, name = key
        if relation not in self.paths:
            paths = sorted(_paths(self.plan, relation))
            saved = self.state.get("restamps/v1/" + relation)
            self.paths[relation] = paths
            self.previous[relation] = (saved[2] if saved and saved[:2] == [paths, self.has_reason]
                                       else {})
            self.checked[relation] = {}
        return _restamped(conn, self.plan, key, mark, self.has_reason,
                          paths=self.paths[relation], prior=self.previous[relation].get(name),
                          checked=self.checked[relation], capture=capture)

    def save(self) -> None:
        # Replace each touched relation's previous batch. A miss costs a full comparison.
        for relation, checked in self.checked.items():
            self.state.put("restamps/v1/" + relation,
                           [self.paths[relation], self.has_reason, checked])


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
