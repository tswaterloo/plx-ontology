"""Small capture files holding just the records a delta cycle follows (split out of
``ontology.delta``; same names, re-exported there)."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from ontology.delta_io import _chunks, _ro


def _copy_schema(src: sqlite3.Connection, dst: sqlite3.Connection, schema: str = "main") -> None:
    for row in src.execute(f"SELECT type, name, sql FROM {schema}.sqlite_master WHERE sql IS NOT "
                           "NULL AND type IN ('table', 'index') AND name NOT LIKE 'sqlite_%' "
                           "ORDER BY type DESC"):
        dst.execute(row["sql"])


def _attach_copy(dst: sqlite3.Connection, live: Path) -> None:
    dst.execute("ATTACH DATABASE ? AS live", (f"file:{live}?mode=ro",))


def build_all(jobs: Mapping[str, Callable[[], Any]]) -> dict[str, dict[str, Any]]:
    """Run the subset builds ``jobs`` (name -> build) at once, one thread each, and return
    each one's wall ``seconds`` with what the build said of itself (a dict it returned:
    the mirror's ``parts``). Each build reads its own live capture file and writes its own
    subset file (a mail, mirror, SharePoint or capture-store subset never shares one), and
    SQLite runs a statement without the GIL, so their reads overlap instead of queueing
    (12-15: one after another they took 45-1,368 s a cycle, mostly waiting on disk). Every
    build runs to its end; the first failure (in ``jobs`` order) is raised after all have
    stopped, as the serial order raised it (a failed cycle publishes nothing)."""
    import time
    from concurrent.futures import ThreadPoolExecutor

    said: dict[str, dict[str, Any]] = {}

    def timed(name: str) -> None:
        began = time.monotonic()
        result: Any = None
        try:
            result = jobs[name]()
        finally:
            said[name] = {"seconds": round(time.monotonic() - began, 2),
                          **(result if isinstance(result, dict) else {})}

    if not jobs:
        return said
    with ThreadPoolExecutor(max_workers=len(jobs), thread_name_prefix="delta-subset") as pool:
        futures = [pool.submit(timed, name) for name in jobs]
    for future in futures:
        future.result()   # re-raises the build's own error
    return {name: said[name] for name in jobs}


# The mirror's keyed rows (every retained version of each record) are read by
# ``MIRROR_READERS`` connections at once, a contiguous run of the sorted keys each
# (12-15 live: 26,865 Portal records held 1,251,476 versions; read one after another
# through the primary-key index, each a page of a 112 GB file, they took 7.5 of a cycle's
# minutes). A part under ``MIRROR_PART_KEYS`` keys is not worth a connection.
# At most 8: each reader's part file is attached to the subset beside the live mirror
# (SQLite attaches at most 10 files to a connection).
MIRROR_READERS = max(1, min(8, os.cpu_count() or 1))
MIRROR_PART_KEYS = 1000
# Keys per block the readers take turns at (each block is one statement per keyed table).
MIRROR_BLOCK_KEYS = 64
# Attempts at opening every reader on the subset's own snapshot of the live mirror (a
# capture committing between two opens moves it) before the keyed rows are copied in the
# one transaction instead (said: ``serial``).
MIRROR_SNAPSHOT_TRIES = 5
_KEYED = ("row_current", "row_version", "row_removal")
_NOT_COPIED = ("identifier_index", "stage_row", "stage_seen", "absence_seen",
               "change_capture", "relation_change", "sync_progress",
               # ``key_log`` (every key whose row changed, ~2M rows): read only by the
               # Postgres raw-source sync from the live mirror, never by ``MirrorCaptures``;
               # copied whole it was most of the subset's bytes after ``capture``
               "key_log")


def _keyed_copy(conn: sqlite3.Connection, keys: Sequence[tuple[str, str]]) -> None:
    """Every row of the keyed tables of ``keys`` from ``live`` into ``main``, as a subset
    always copied them (in ``keys`` order, each key's rows in the index's order)."""
    conn.execute("CREATE TEMP TABLE want (relation TEXT, key_json TEXT)")
    conn.executemany("INSERT INTO want VALUES (?, ?)", keys)
    for table in _KEYED:
        conn.execute(f"INSERT INTO main.{table} SELECT t.* FROM want w JOIN live.{table} t "
                     "ON t.relation = w.relation AND t.key_json = w.key_json")


def _keyed_blocks(conn: sqlite3.Connection, blocks: Sequence[tuple[int, Sequence[Any]]]
                  ) -> dict[tuple[int, str], tuple[int, int]]:
    """:func:`_keyed_copy` of each block of keys (``(block number, keys)``) in turn, into
    ``conn``'s part file: the rowids each block's rows of each table took there,
    ``(block, table) -> (after, through)``."""
    ranges: dict[tuple[int, str], tuple[int, int]] = {}
    conn.execute("CREATE TEMP TABLE want (relation TEXT, key_json TEXT)")
    for block, keys in blocks:
        conn.execute("DELETE FROM want")
        conn.executemany("INSERT INTO want VALUES (?, ?)", keys)
        for table in _KEYED:
            after = conn.execute(f"SELECT coalesce(max(rowid), 0) FROM main.{table}"
                                 ).fetchone()[0]
            conn.execute(f"INSERT INTO main.{table} SELECT t.* FROM want w JOIN live.{table} "
                         "t ON t.relation = w.relation AND t.key_json = w.key_json")
            ranges[(block, table)] = (after, conn.execute(
                f"SELECT coalesce(max(rowid), 0) FROM main.{table}").fetchone()[0])
    return ranges


def mirror_subset(live: Path, out: Path, keys: Iterable[tuple[str, str]], *,
                  mark: Callable[[sqlite3.Connection, str], Any] | None = None
                  ) -> dict[str, Any]:
    """A mirror file holding only these records (every retained version and removal) and
    every capture, relation and label row: ``MirrorCaptures`` reads it as the mirror. One
    snapshot of the live mirror, as one transaction read it: the keyed rows are read by
    several connections (``MIRROR_READERS``), each opened on the same snapshot (its change
    mark equal to the subset's own) before any of them reads, and copied in in key order, so
    the file holds the rows the one transaction copied, in its order. ``mark(conn,
    schema)``: the live mirror's change mark in ``conn``'s open transaction, None when it
    has none (``ontology.delta._snapshot_mark``, which reads the mirror's rules); without
    one the keyed rows are read in the one transaction. Returns how it was read
    (``parts``; ``serial``: why the rows were read in the one transaction)."""
    from concurrent.futures import ThreadPoolExecutor

    keys = list(keys)
    parts = min(MIRROR_READERS, len(keys) // MIRROR_PART_KEYS)
    done: dict[str, Any] = {"keys": len(keys), "parts": 1, "snapshot_tries": 0}
    for attempt in range(MIRROR_SNAPSHOT_TRIES + 1):
        out.unlink(missing_ok=True)
        paths = [out.parent / f"{out.name}.part-{i}" for i in range(parts)]
        readers: list[sqlite3.Connection] = []
        src = _ro(live)
        dst = sqlite3.connect(out, isolation_level=None)
        dst.row_factory = sqlite3.Row
        try:
            _copy_schema(src, dst)
            src.close()
            _attach_copy(dst, live)
            parallel = parts > 1 and attempt < MIRROR_SNAPSHOT_TRIES and mark is not None
            if parallel:
                # the part files, attached before the subset's transaction (SQLite attaches
                # none inside one), each filled by its own reader
                for i, path in enumerate(paths):
                    path.unlink(missing_ok=True)
                    conn = sqlite3.connect(path, isolation_level=None,
                                           check_same_thread=False)
                    readers.append(conn)
                    for table in _KEYED:
                        conn.execute(dst.execute(
                            "SELECT sql FROM main.sqlite_master WHERE type = 'table' AND "
                            "name = ?", (table,)).fetchone()[0])
                    dst.execute(f"ATTACH DATABASE ? AS part{i}", (str(path),))
                    _attach_copy(conn, live)
            dst.execute("BEGIN")
            held = mark(dst, "live") if parallel and mark is not None else None
            if parallel and held is None:
                done["serial"], parallel = "no_change_counters", False
            if parallel:
                # every reader on the subset's snapshot, checked before any of them reads
                moved = False
                for conn in readers:
                    conn.execute("BEGIN")
                    if mark(conn, "live") != held:
                        moved = True
                        break
                if moved:   # a capture committed between the opens: all again
                    done["snapshot_tries"] = attempt + 1
                    continue
            elif parts > 1 and "serial" not in done:
                done["serial"] = "snapshot_moved" if mark is not None else "no_mark"
            elif parts <= 1:
                done["serial"] = "small"
            began = time.monotonic()
            pool = futures = None
            if parallel:
                # blocks of consecutive keys dealt round the readers: a relation of long
                # histories (12-15: 787,545 versions of 3,303 orders, sorted together) is
                # read by all of them, not by the one holding its run of keys; the whole
                # tables are copied meanwhile (the subset's own connection)
                blocks = [(n, keys[at:at + MIRROR_BLOCK_KEYS])
                          for n, at in enumerate(range(0, len(keys), MIRROR_BLOCK_KEYS))]
                pool = ThreadPoolExecutor(max_workers=parts, thread_name_prefix="delta-mirror")
                futures = [pool.submit(_keyed_blocks, conn, blocks[i::parts])
                           for i, conn in enumerate(readers)]
            try:
                for table in [r[0] for r in dst.execute(
                        "SELECT name FROM live.sqlite_master WHERE type = 'table' AND name "
                        "NOT LIKE 'sqlite_%'")]:
                    if table not in _KEYED and table not in _NOT_COPIED:
                        dst.execute(f"INSERT INTO main.{table} SELECT * FROM live.{table}")
                done["whole_seconds"] = round(time.monotonic() - began, 2)
            finally:
                if pool is not None:
                    pool.shutdown(wait=True)   # no reader is left running on a failure
            if not parallel:
                _keyed_copy(dst, keys)
                done["keyed_seconds"] = round(time.monotonic() - began, 2)
            else:
                ranges = [future.result() for future in futures]
                for conn in readers:
                    conn.execute("COMMIT")
                done["keyed_seconds"] = round(time.monotonic() - began, 2)
                began = time.monotonic()
                for table in _KEYED:   # table by table, block by block: as one read
                    for block, _keys in blocks:
                        i = block % parts
                        after, through = ranges[i][(block, table)]
                        if through > after:
                            dst.execute(f"INSERT INTO main.{table} SELECT * FROM "
                                        f"part{i}.{table} WHERE rowid > ? AND rowid <= ? "
                                        "ORDER BY rowid", (after, through))
                done["parts"] = parts
                done["append_seconds"] = round(time.monotonic() - began, 2)
            dst.execute("COMMIT")
            return done
        finally:
            for conn in readers:
                conn.close()
            dst.close()
            for path in paths:
                path.unlink(missing_ok=True)
    raise AssertionError("unreachable: the last attempt copies in the one transaction")


def mail_subset(live_state: Path, out_state: Path, keys: Iterable[tuple[str, str]]) -> None:
    """A mail capture directory holding only these messages (every version, their
    attachments and attachment texts); the blobs are the live capture's (read-only)."""
    live = live_state / "mail-capture" / "capture.db"
    root = out_state / "mail-capture"
    root.mkdir(parents=True, exist_ok=True)
    blobs = root / "blobs"
    if not blobs.exists():
        blobs.symlink_to((live_state / "mail-capture" / "blobs").resolve())
    db = root / "capture.db"
    db.unlink(missing_ok=True)
    with contextlib.closing(_ro(live)) as src, \
            contextlib.closing(sqlite3.connect(db, isolation_level=None)) as dst:
        _copy_schema(src, dst)
        src.close()
        _attach_copy(dst, live)
        dst.execute("BEGIN")
        for table in ("meta", "folders", "mailboxes", "mailbox_folders"):
            dst.execute(f"INSERT INTO main.{table} SELECT * FROM live.{table}")
        dst.execute("CREATE TEMP TABLE want (mailbox_id TEXT, message_id TEXT)")
        dst.executemany("INSERT INTO want VALUES (?, ?)", list(keys))
        dst.execute("INSERT INTO main.messages SELECT m.* FROM want w JOIN live.messages m "
                    "ON m.mailbox_id = w.mailbox_id AND m.message_id = w.message_id")
        dst.execute("INSERT INTO main.attachments SELECT a.* FROM live.attachments a WHERE "
                    "a.message_handle IN (SELECT l1_handle FROM main.messages)")
        dst.execute("INSERT INTO main.attachment_text_versions SELECT t.* FROM "
                    "live.attachment_text_versions t WHERE t.l1_handle IN "
                    "(SELECT l1_handle FROM main.attachments)")
        dst.execute("INSERT OR IGNORE INTO main.blobs SELECT b.* FROM live.blobs b WHERE "
                    "b.sha256 IN (SELECT body_sha256 FROM main.messages UNION SELECT "
                    "content_sha256 FROM main.attachments UNION SELECT text_sha256 FROM "
                    "main.attachments UNION SELECT text_sha256 FROM main.attachment_text_versions)")
        dst.execute("COMMIT")


def sharepoint_subset(live_state: Path, out_state: Path, keys: Iterable[tuple[str, ...]]
                      ) -> None:
    """The SharePoint drive capture holding only these items (every version, their blob
    rows, every root and permission row; the blobs are the live capture's, read-only) and
    the list-item capture holding only these list items."""
    from ontology.project import SharePointCaptures
    drive_live, lists_live = SharePointCaptures.stores(live_state)
    drive_out, lists_out = SharePointCaptures.stores(out_state)
    keys = list(keys)
    items = [(k[1], k[2]) for k in keys if k[0] == "item"]
    listed = [(k[0], k[1]) for k in keys if k[0] != "item"]
    if drive_live.is_file():
        drive_out.parent.mkdir(parents=True, exist_ok=True)
        blobs = drive_out.parent / "blobs"
        if not blobs.exists():
            blobs.symlink_to((drive_live.parent / "blobs").resolve())
        drive_out.unlink(missing_ok=True)
        with contextlib.closing(_ro(drive_live)) as src, \
                contextlib.closing(sqlite3.connect(drive_out, isolation_level=None)) as dst:
            _copy_schema(src, dst)
            dst.execute("ATTACH DATABASE ? AS live", (f"file:{drive_live}?mode=ro",))
            dst.execute("BEGIN")
            for table in [r[0] for r in dst.execute(
                    "SELECT name FROM live.sqlite_master WHERE type = 'table' AND name NOT "
                    "LIKE 'sqlite_%'")]:
                if table in ("items", "blobs", "item_events", "walked_folders"):
                    continue
                dst.execute(f"INSERT INTO main.{table} SELECT * FROM live.{table}")
            dst.execute("CREATE TEMP TABLE want (drive_id TEXT, item_id TEXT)")
            dst.executemany("INSERT INTO want VALUES (?, ?)", items)
            dst.execute("INSERT INTO main.items SELECT i.* FROM want w JOIN live.items i ON "
                        "i.drive_id = w.drive_id AND i.item_id = w.item_id")
            dst.execute("INSERT OR IGNORE INTO main.blobs SELECT b.* FROM live.blobs b WHERE "
                        "b.sha256 IN (SELECT content_sha256 FROM main.items UNION SELECT "
                        "text_sha256 FROM main.items)")
            dst.execute("COMMIT")
    if lists_live.is_file() and listed:
        lists_out.parent.mkdir(parents=True, exist_ok=True)
        store_subset(lists_live, lists_out, listed)


def store_subset(live: Path, out: Path, keys: Iterable[tuple[str, str]]) -> None:
    """A capture-store file holding only these records' versions and removals, with
    every run, mark, ACL and meta row."""
    out.parent.mkdir(parents=True, exist_ok=True)
    out.unlink(missing_ok=True)
    src = _ro(live)
    dst = sqlite3.connect(out, isolation_level=None)
    try:
        _copy_schema(src, dst)
        src.close()
        _attach_copy(dst, live)
        dst.execute("BEGIN")
        tables = [r[0] for r in dst.execute("SELECT name FROM live.sqlite_master WHERE "
                                            "type = 'table' AND name NOT LIKE 'sqlite_%'")]
        dst.execute("CREATE TEMP TABLE want (kind TEXT, path TEXT, PRIMARY KEY (kind, path))")
        dst.executemany("INSERT OR IGNORE INTO want VALUES (?, ?)", list(keys))
        for table in tables:
            if table in ("versions", "removals"):
                dst.execute(f"INSERT INTO main.{table} SELECT t.* FROM want w JOIN live.{table} t "
                            "ON t.kind = w.kind AND t.path = w.path")
            else:
                dst.execute(f"INSERT INTO main.{table} SELECT * FROM live.{table}")
        dst.execute("COMMIT")
    finally:
        dst.close()
