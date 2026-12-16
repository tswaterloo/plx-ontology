"""The Portal mirror's key-only absence scans (``integrations.source_mirror``): one
relation's scan (resumable, one owner), its close in key ranges, and the rotation that
confirms every held relation in turn, longest unconfirmed first. A mixin of
:class:`integrations.source_mirror.SourceMirror` (its connection, client, clock and write
lock); split out of that module, unchanged in behaviour."""

from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import json
import sqlite3
from typing import Any, Iterator, Mapping, Sequence

from ontology.types import Actor

from .capture_store import checkpoint
from .source_mirror_rules import MISSING_FROM_SOURCE, UNTIL_OBSERVED, _SEEN_AT, _SEEN_CAPTURE
from .source_mirror_values import (
    LOCK_WAIT_RUN_CAP_SECONDS, MirrorError, _canonical, _iso, _LockCredit)
from .workbench_read_api import catalog_revision


# Keys of ``row_current`` closed per write transaction when a key scan completes, and seen
# keys deleted per transaction afterwards (``_finish_scan``, ``_drop_scan_keys``).
SCAN_FINISH_KEYS = 100_000


def presence_confirmed(db: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """relation -> when the source last confirmed which of its keys exist, read from a
    mirror file (``db``, read-only is enough): the later of its last full traversal and the
    start of its last complete key scan (``at``: a key the source deleted before then is
    marked missing), ``basis`` (``full_traversal`` or ``key_scan``),
    ``scan_in_progress_since`` (a scan under way, else None) and ``last_refresh_at``
    (content is current as of then: an incremental refresh reads changed rows, never
    deletions)."""
    out: dict[str, dict[str, Any]] = {}
    for relation, full, refreshed, scanned, open_since in db.execute(
            "SELECT s.relation, s.last_full_traversal_at, s.last_refresh_at, "
            "(SELECT MAX(started_at) FROM absence_scan a WHERE a.relation = s.relation "
            "AND a.state = 'complete'), (SELECT MIN(started_at) FROM absence_scan a WHERE "
            "a.relation = s.relation AND a.state = 'in_progress') FROM relation_state s "
            "ORDER BY s.relation"):
        by_scan = scanned is not None and scanned > (full or "")
        out[relation] = {"at": scanned if by_scan else full,
                         "basis": "key_scan" if by_scan else "full_traversal",
                         "last_refresh_at": refreshed, "scan_in_progress_since": open_since}
    return out


class AbsenceScans:
    """Absence scans and the rotation, mixed into ``SourceMirror``."""

    # -- absence scans -------------------------------------------------------

    @contextmanager
    def _scan_owner(self, relation: str) -> Iterator[None]:
        """The one owner of ``relation``'s absence scan (CAPTURE-004): an exclusive
        ``flock`` on a per-relation file beside the mirror, taken without waiting and
        released with the process. A second scan of the relation (a manual CLI run beside
        the ingest cycle, which would resume the same ``in_progress`` row and interleave
        its pages and cursor) fails as ``absence_scan_busy``; the owner's scan stands."""
        import fcntl
        locks = self._path.parent / f"{self._path.name}.scan-locks"
        locks.mkdir(parents=True, exist_ok=True)
        name = sha256(relation.encode("utf-8")).hexdigest()[:24]
        with open(locks / f"{name}.lock", "a+b") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise MirrorError("absence_scan_busy",
                                  f"another run is scanning {relation} for absences") from None
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _scan_absence(self, relation: str, tenant: str, *,
                      catalog: Mapping[str, Any] | None = None,
                      deadline: float | None = None) -> dict[str, Any]:
        """Key-only traversal marking mirrored rows the source no longer returns, by the
        scan's one owner (``_scan_owner``)."""
        if self._client is None:
            raise MirrorError("source_unavailable", "no Workbench API client is configured")
        with self._scan_owner(relation):
            return self._scan_absence_owned(relation, tenant, catalog=catalog,
                                            deadline=deadline)

    def _scan_absence_owned(self, relation: str, tenant: str, *,
                            catalog: Mapping[str, Any] | None,
                            deadline: float | None) -> dict[str, Any]:
        state = self._state(relation)
        if state is None:
            raise MirrorError("not_mirrored", f"{relation} has no completed capture to compare")
        if catalog is None:
            catalog, _, error = self._catalog(force=True)
            if error:
                raise MirrorError("source_unavailable", error)
        entry = self._served_entry(relation, catalog)
        key_columns = list(entry["key"])
        if json.loads(state["key_columns_json"]) != key_columns:
            raise MirrorError("full_traversal_required",
                              f"the catalog key of {relation} changed; a full traversal "
                              "replaces the key scan")
        revision = catalog_revision(entry)
        for attempt in range(2):
            scan = self._absence_scan_progress(relation, revision)
            try:
                while not (scan["pages"] and scan["cursor"] is None):
                    page = self._read_page(relation, entry, key_columns, scan, deadline)
                    with self._write():
                        self._pin_binding(tenant)
                        before = self._db.total_changes
                        self._db.executemany(
                            "INSERT OR IGNORE INTO absence_seen VALUES (?, ?)",
                            [(scan["scan_id"], _canonical({c: row.get(c) for c in key_columns}))
                             for row in page["rows"]])
                        added = self._db.total_changes - before
                        self._db.execute(
                            """UPDATE absence_scan SET cursor = ?, page_size = ?,
                               pages = pages + 1, keys_seen = keys_seen + ?
                               WHERE scan_id = ?""",
                            (page["next_cursor"], scan["page_size"], added, scan["scan_id"]))
                    scan.update(cursor=page["next_cursor"], pages=scan["pages"] + 1)
                break
            except MirrorError as exc:
                if exc.code != "cursor_rejected" or attempt:
                    raise
                self._end_scan(scan["scan_id"], "abandoned")
        return self._finish_scan(relation, tenant, state, scan, deadline)

    def _finish_scan(self, relation: str, tenant: str, state: Mapping[str, Any],
                     scan: Mapping[str, Any], deadline: float | None) -> dict[str, Any]:
        """Close a key scan that read every page: mark the mirrored keys it did not see
        missing and lift the marks of those it saw again, ``SCAN_FINISH_KEYS`` keys of
        ``row_current`` (in key order) per write transaction, so a 30M-row relation never
        holds the mirror's write lock, or a reader's snapshot, for minutes. Progress (the
        last key range closed and the counts so far) is kept in ``finish_json``; a run its
        budget stops (``sync_budget_exhausted``, between ranges) or that is killed resumes
        at the next range. Each range is idempotent (a key this scan marked carries a mark
        later than the scan's start, so it is never lifted by it), so a range redone after
        a kill counts its keys once: its counts are committed with it."""
        scan_id, started = scan["scan_id"], scan["started_at"]
        row = self._db.execute("SELECT finish_json, health_before_json FROM absence_scan "
                               "WHERE scan_id = ?", (scan_id,)).fetchone()
        done = json.loads(row["finish_json"]) if row and row["finish_json"] else {}
        totals = {name: int(done.get(name) or 0) for name in (
            "keys_missing", "keys_returned", "keys_unmirrored")}
        after = done.get("after")
        finish_at = done.get("at") or _iso(self._now())   # one mark time for every range
        seen = ("EXISTS (SELECT 1 FROM absence_seen s WHERE s.scan_id = ? "
                "AND s.key_json = row_current.key_json)")
        while not done.get("complete"):
            if self._past(deadline):
                raise MirrorError("sync_budget_exhausted",
                                  f"time budget ended closing the key scan of {relation}")
            bound = self._db.execute(
                "SELECT key_json FROM row_current WHERE relation = ? AND key_json > ? "
                "ORDER BY key_json LIMIT 1 OFFSET ?",
                (relation, "" if after is None else after, SCAN_FINISH_KEYS - 1)).fetchone()
            upper = None if bound is None else bound[0]
            # (after, upper]: the range of row_current keys and of the scan's own keys
            span = "key_json > ?" + ("" if upper is None else " AND key_json <= ?")
            spanned = ("" if after is None else after,) + (() if upper is None else (upper,))
            # One read of the range's rows, outside the write lock (they are wide: every
            # extra pass over a 30M-row relation re-reads tens of gigabytes), then writes
            # by key that check each key's state again under the lock.
            missing, returned = set(), set()
            for key, absent, mark, seen_before, was_seen in self._db.execute(
                    f"SELECT key_json, absent_since_capture IS NOT NULL, "
                    f"COALESCE(missing_from_source_since, ''), {_SEEN_AT} < ?, {seen} "
                    f"FROM row_current WHERE relation = ? AND {span}",
                    (started, scan_id, relation, *spanned)):
                if absent:
                    # only a mark made before this scan started is lifted by it
                    if was_seen and mark < started:
                        returned.add(key)
                # rows a content capture saw after the scan started are present
                elif seen_before and not was_seen:
                    missing.add(key)
            keyed = "relation = ? AND key_json IN (SELECT value FROM json_each(?))"
            with self._write():
                self._pin_binding(tenant)
                moved = 0   # rows this range marks absent, less those it lifts
                if missing:
                    gone = (relation, json.dumps(sorted(missing)), started)
                    marked = (f"{keyed} AND absent_since_capture IS NULL "
                              f"AND {_SEEN_AT} < ?")
                    totals["keys_missing"] += self._db.execute(
                        f"SELECT COUNT(DISTINCT key_json) FROM row_current WHERE {marked}",
                        gone).fetchone()[0]
                    self._start_removals(marked, gone, finish_at)
                    changed = self._db.execute(
                        f"UPDATE row_current SET last_seen_capture = {_SEEN_CAPTURE}, "
                        f"last_seen_at = {_SEEN_AT}, absent_since_capture = ?, "
                        f"missing_from_source_since = ?, missing_basis = ? WHERE {marked}",
                        (state["last_capture_id"], finish_at, f"key_scan:{scan_id}",
                         *gone)).rowcount
                    moved += changed
                if returned:
                    back = (relation, json.dumps(sorted(returned)))
                    # never a mark of this scan's own (a resumed close)
                    lifted = (f"{keyed} AND absent_since_capture IS NOT NULL AND "
                              "COALESCE(missing_from_source_since, '') < ? AND "
                              "COALESCE(missing_basis, '') <> ?")
                    back = (*back, started, f"key_scan:{scan_id}")
                    totals["keys_returned"] += self._db.execute(
                        f"SELECT COUNT(DISTINCT key_json) FROM row_current WHERE {lifted}",
                        back).fetchone()[0]
                    self._db.execute(
                        "UPDATE row_removal SET until = MAX(since, ?), until_basis = ? WHERE "
                        "basis = ? AND until IS NULL AND relation = ? AND key_json IN "
                        f"(SELECT key_json FROM row_current WHERE {lifted})",
                        (finish_at, UNTIL_OBSERVED, MISSING_FROM_SOURCE, relation, *back))
                    # The key scan saw the key, not its content: the full traversal in
                    # force did not see the row, so only a later one counts as its sighting.
                    changed = self._db.execute(
                        "UPDATE row_current SET absent_since_capture = NULL, "
                        "missing_from_source_since = NULL, missing_basis = NULL, "
                        "sighting_floor = (SELECT seen_through_capture FROM relation_state s "
                        f"WHERE s.relation = row_current.relation) WHERE {lifted}",
                        back).rowcount
                    moved -= changed
                # keys the source holds that the mirror does not (the key index alone)
                totals["keys_unmirrored"] += self._db.execute(
                    f"""SELECT COUNT(*) FROM absence_seen s WHERE s.scan_id = ?
                        AND {span.replace('key_json', 's.key_json')} AND NOT EXISTS
                       (SELECT 1 FROM row_current r
                        WHERE r.relation = ? AND r.key_json = s.key_json)""",
                    (scan_id, *spanned, relation)).fetchone()[0]
                if moved:   # as increments: a sync's writes to the counts meanwhile stand
                    # Advance only a verified checkpoint. An unverified legacy
                    # count must still be recounted by the next refresh.
                    current = self._state(relation)
                    if current is not None and self._counts_current(current):
                        self._save_counts(relation, current["last_capture_id"],
                                          current["row_count"] - moved,
                                          current["absent_count"] + moved)
                    else:
                        # The new counts might match an old checkpoint by chance.
                        # Keep them untrusted until the next physical recount.
                        self._db.execute("DELETE FROM count_mark WHERE name = ?",
                                         (f"row-count-v1:{relation}",))
                    self._db.execute(
                        "UPDATE relation_state SET row_count = row_count - ?, "
                        "absent_count = absent_count + ? WHERE relation = ?",
                        (moved, moved, relation))
                after = upper
                done = {**totals, "at": finish_at, "after": after, "complete": upper is None}
                self._db.execute("UPDATE absence_scan SET finish_json = ? WHERE scan_id = ?",
                                 (_canonical(done), scan_id))
        health_after = self._health()
        with self._write():
            self._pin_binding(tenant)
            self._db.execute(
                """UPDATE absence_scan SET state = 'complete', finished_at = ?,
                   keys_missing = ?, keys_returned = ?, keys_unmirrored = ?,
                   health_after_json = ? WHERE scan_id = ?""",
                (finish_at, totals["keys_missing"], totals["keys_returned"],
                 totals["keys_unmirrored"], _canonical(health_after), scan_id))
        self._drop_scan_keys(deadline)
        return self._scan_dict(self._db.execute("SELECT * FROM absence_scan WHERE scan_id = ?",
                                                (scan_id,)).fetchone())

    def _drop_scan_keys(self, deadline: float | None) -> int:
        """Delete the seen keys of every scan that is no longer in progress (complete or
        abandoned), ``SCAN_FINISH_KEYS`` per write transaction, until none are left or the
        budget ends (the rest go on the next call); the rows deleted."""
        dropped = 0
        while not self._past(deadline):
            with self._write():
                gone = self._db.execute(
                    "DELETE FROM absence_seen WHERE (scan_id, key_json) IN (SELECT s.scan_id, "
                    "s.key_json FROM absence_seen s JOIN absence_scan a ON a.scan_id = "
                    "s.scan_id WHERE a.state <> 'in_progress' LIMIT ?)",
                    (SCAN_FINISH_KEYS,)).rowcount
            dropped += max(gone, 0)
            if gone < SCAN_FINISH_KEYS:
                break
        return dropped

    def _absence_scan_progress(self, relation: str, revision: str) -> dict[str, Any]:
        row = self._db.execute(
            """SELECT * FROM absence_scan WHERE relation = ? AND state = 'in_progress'
               ORDER BY scan_id DESC LIMIT 1""", (relation,)).fetchone()
        # A scan whose pages are all read resumes its close whatever the revision now: its
        # key set is whole, and a close left half done would keep some marks and drop the rest.
        if row is not None and (row["catalog_revision"] == revision
                                or (row["pages"] and row["cursor"] is None)):
            self._health()
            self._db.execute("UPDATE absence_scan SET resumed = resumed + 1 WHERE scan_id = ?",
                             (row["scan_id"],))
            return dict(row)
        if row is not None:
            self._end_scan(row["scan_id"], "abandoned")
        health = self._health()
        with self._write():
            scan_id = self._db.execute(
                """INSERT INTO absence_scan (relation, state, started_at, catalog_revision,
                   page_size, pages, keys_seen, resumed, health_before_json)
                   VALUES (?, 'in_progress', ?, ?, ?, 0, 0, 0, ?)""",
                (relation, _iso(self._now()), revision, self._page_size,
                 _canonical(health))).lastrowid
        return dict(self._db.execute("SELECT * FROM absence_scan WHERE scan_id = ?",
                                     (scan_id,)).fetchone())

    def _end_scan(self, scan_id: int, state: str) -> None:
        with self._write():
            self._db.execute("UPDATE absence_scan SET state = ?, finished_at = ? "
                             "WHERE scan_id = ?", (state, _iso(self._now()), scan_id))
        self._drop_scan_keys(None)   # its seen keys, a batch per transaction

    @staticmethod
    def _scan_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        return {"scan_id": row["scan_id"], "state": row["state"],
                "started_at": row["started_at"], "finished_at": row["finished_at"],
                "pages": row["pages"], "keys_seen": row["keys_seen"],
                "keys_missing": row["keys_missing"], "keys_returned": row["keys_returned"],
                "keys_unmirrored": row["keys_unmirrored"], "resumed": row["resumed"],
                "columns": "key_only"}

    def absence_rotation(self, actor: Actor, *, budget_seconds: float) -> dict[str, Any]:
        """The rotation of :meth:`sync` (``absence_rotation_seconds``) alone, no refresh:
        key scans of the served relations ``actor`` may see that the mirror holds, the
        longest unconfirmed first, for ``budget_seconds``."""
        audience = self._audience()
        self._check_binding(audience.tenant)
        deadline = self._deadline(budget_seconds)
        if self._client is None:
            raise MirrorError("source_unavailable", "no Workbench API client is configured")
        catalog, _fetched, error = self._catalog(force=True)
        if error:
            raise self._catalog_failed(error)
        # every held relation the actor may see: one the catalog no longer serves is a
        # failed scan in the report, never left out of it
        names = [name for name in self.presence_confirmed() if audience.allows(actor, name)]
        report = self._absence_rotation(audience.tenant, names, catalog, deadline,
                                        float(budget_seconds))
        checkpoint(self._db)
        return {"schema": "plx-source-mirror-absence-rotation/v1", **report}

    def presence_confirmed(self) -> dict[str, dict[str, Any]]:
        """:func:`presence_confirmed` of this mirror."""
        return presence_confirmed(self._db)

    def _absence_rotation(self, tenant: str, names: Sequence[str],
                          catalog: Mapping[str, Any], deadline: float | None,
                          seconds: float) -> dict[str, Any]:
        """Key-only absence scans of ``names`` (the visible, served relations of this sync)
        that the mirror holds, until ``deadline``: a scan in progress first (it resumes),
        then the relation whose presence was confirmed longest ago (``presence_confirmed``),
        each scan to its end or the deadline. Every relation, small or large, takes its
        turn; one read whole by a refresh was confirmed then and so comes last. A failed
        scan is reported and the next relation follows; only the deadline stops it."""
        # what an earlier close left, under the same lock-wait rules as a scan: 12-15/16 a
        # write lock held past the plain 10 s busy timeout here raised an uncaught
        # "database is locked" after the refreshes, so the whole Portal sync ended
        # uncaught:OperationalError and no absence scan had run since 12-09
        # (output_late:source_checked_relations). A busy store is said in the report; the
        # leftover keys go at the next call and the scans still take their turns.
        leftover: dict[str, Any]
        self._lock_wait = self._lock_credit = 0.0
        self._lock_scope = (_LockCredit(LOCK_WAIT_RUN_CAP_SECONDS), deadline)
        try:
            leftover = {"dropped": self._drop_scan_keys(deadline)}
        except MirrorError as exc:
            if exc.code == "binding_mismatch":
                raise
            leftover = {"dropped": 0, "error_code": exc.code}
        finally:
            self._lock_scope = None
        confirmed = self.presence_confirmed()
        wanted = set(names)

        def place(name: str) -> tuple[Any, ...]:
            item = confirmed[name]
            return (0 if item["scan_in_progress_since"] else 1, item["at"] or "", name)

        order = sorted((name for name in confirmed if name in wanted), key=place)
        report: dict[str, Any] = {
            "seconds_reserved": seconds, "relations": len(order), "scans": [],
            "earlier_keys": leftover,
            "oldest_confirmed_at": confirmed[order[0]]["at"] if order else None}
        for name in order:
            if self._past(deadline):
                break
            started = self._monotonic()
            item: dict[str, Any] = {"relation": name,
                                    "confirmed_before": confirmed[name]["at"]}
            self._lock_wait = self._lock_credit = 0.0
            self._lock_scope = (_LockCredit(LOCK_WAIT_RUN_CAP_SECONDS), deadline)
            try:
                scan = self._scan_absence(name, tenant, catalog=catalog, deadline=deadline)
                item.update(outcome="complete", **{
                    k: scan.get(k) for k in ("scan_id", "keys_seen", "keys_missing",
                                             "keys_returned", "keys_unmirrored")})
            except MirrorError as exc:
                if exc.code == "binding_mismatch":
                    raise
                item.update(outcome=("in_progress" if exc.code == "sync_budget_exhausted"
                                     else "failed"), error_code=exc.code)
            except Exception as exc:  # noqa: BLE001 - reported; the next relation follows
                item.update(outcome="failed", error_code="internal_error",
                            exception_type=type(exc).__name__)
            finally:
                self._lock_scope = None
            item["seconds"] = round(self._monotonic() - started, 3)
            report["scans"].append(item)
        after = self.presence_confirmed()
        report["oldest_confirmed_at"] = min(
            (after[name]["at"] or "" for name in order if name in after), default=None)
        report["keys_missing"] = sum(i.get("keys_missing") or 0 for i in report["scans"])
        report["keys_returned"] = sum(i.get("keys_returned") or 0 for i in report["scans"])
        report["scans_complete"] = sum(i["outcome"] == "complete" for i in report["scans"])
        report["scans_failed"] = sum(i["outcome"] == "failed" for i in report["scans"])
        return report
