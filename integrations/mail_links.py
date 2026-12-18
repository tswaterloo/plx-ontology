"""Outlook links that open: the REST id of every captured message, beside the capture.

Why: mail is captured with ``Prefer: IdType="ImmutableId"`` (the id survives folder moves,
and it is our key), and Graph's ``webLink`` then carries that immutable id in
``owa/?ItemID=``. Outlook on the web does not open an immutable id there ("This mail might
have been moved or deleted"); it opens the REST id, which Graph returns in its ``webLink``
when no immutable id was asked for. ``translateExchangeIds`` (``restImmutableEntryId`` ->
``restId``, up to 1000 ids per call, changes nothing) gives the REST id of a captured id.

The result lives in a sidecar SQLite store ``<state_dir>/mail-links/links.sqlite``, keyed by
our own key (mailbox object id + message id), so the capture rows, their digests and the
fingerprints are untouched. ``operator_api.source_links`` builds the link from it.

A REST id names the folder the message is in: a message moved to another folder keeps its
immutable id (our key) but gets a new REST id, and the old link then says "moved or
deleted" (12-16 measure: 2 of 60 recent messages, both moved after their translation). So
each link keeps the folder it was translated in (``folder_id``, the capture's folder of that
version): a captured version in another folder is translated again, and the link builder
gives a link only while the message's current folder is the one its REST id was made in.
Links kept before the folder was recorded are checked once against the capture (the folder
of the version current when they were translated) and re-translated when it moved since.

``python3 -m integrations.mail_links sync [--max-batches N]`` translates every captured
message not yet seen or moved since (a version_id checkpoint), per mailbox, 1000 ids per
call; counts only. Live-unverified until live check ``mail_links`` passes.
"""
from __future__ import annotations

import argparse
import base64
import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Mapping
from urllib.parse import quote
import logging

from integrations.http import SourceUnavailable

LOG = logging.getLogger("integrations.mail_links")

LINK_PREFIX = "https://outlook.office365.com/owa/?ItemID="
LINK_SUFFIX = "&exvsurl=1&viewmodel=ReadMessageItem"
STORE_DIR = "mail-links"
STORE_FILE = "links.sqlite"
BATCH = 1000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS links (
  mailbox_id TEXT NOT NULL, message_id TEXT NOT NULL,
  rest_id TEXT,                -- NULL: Graph has no such message (deleted or never reachable)
  checked_at TEXT NOT NULL,
  folder_id TEXT,              -- the capture's folder the REST id was made in; NULL: not recorded
  PRIMARY KEY (mailbox_id, message_id)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS progress (k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""
# links kept before ``folder_id`` was recorded, checked against the capture per run (a
# display of work per run, not a cut: the checkpoint resumes until every one is checked)
LEGACY_CHUNK = 500000


def store_path(state_dir: str | Path) -> Path:
    return Path(state_dir) / STORE_DIR / STORE_FILE


def rest_web_link(rest_id: str) -> str:
    """The OWA link Graph itself builds for a REST id: the id as standard base64
    (``-`` -> ``/``, ``_`` -> ``+``), percent-encoded whole."""
    standard = rest_id.replace("-", "/").replace("_", "+")
    return LINK_PREFIX + quote(standard, safe="") + LINK_SUFFIX


def open_store(state_dir: str | Path, *, create: bool = False) -> sqlite3.Connection | None:
    """The sidecar, read-write when ``create`` (the sync), else read-only; None when absent."""
    path = store_path(state_dir)
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=30)
        # a rollback journal, not WAL: the API reads as another user, and a WAL reader creates
        # the -shm file under its own owner, which then refuses this writer
        try:
            conn.execute("PRAGMA journal_mode=DELETE")
        except sqlite3.OperationalError:     # a reader holds it now: the next run switches it
            pass
        conn.executescript(_SCHEMA)
        if "folder_id" not in {r[1] for r in conn.execute("PRAGMA table_info(links)")}:
            conn.execute("ALTER TABLE links ADD COLUMN folder_id TEXT")
        return conn
    if not path.is_file() or path.stat().st_size == 0:
        return None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
    conn.execute("PRAGMA query_only = ON")
    return conn


def lookup(conn: sqlite3.Connection, mailbox_id: str, message_id: str,
           folder_id: str | None = None) -> str | None:
    """The REST web link of a captured message, None when not translated or not found, or
    when ``folder_id`` (the message's current folder in the capture) is not the folder its
    REST id was made in (moved since: that link is dead until the next sync re-translates)."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(links)")}
    row = conn.execute(
        "SELECT rest_id, " + ("folder_id" if "folder_id" in cols else "NULL")
        + " FROM links WHERE mailbox_id=? AND message_id=?", (mailbox_id, message_id)).fetchone()
    if not row or not row[0]:
        return None
    if folder_id is not None and row[1] is not None and row[1] != folder_id:
        return None
    return rest_web_link(row[0])


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _legacy_pass(capture: sqlite3.Connection, store: sqlite3.Connection, stats: dict) -> None:
    """Record the folder of links kept before ``folder_id`` was: the folder of the version
    current when each was translated. A message in another folder now is moved since: its
    link is dropped and the message queued (``pending:``), so the run translates it again from
    its current version. One chunk per run, resumed by a checkpoint."""
    row = store.execute("SELECT v FROM progress WHERE k='legacy_after'").fetchone()
    if row and row[0] == "done":
        return
    after = json.loads(row[0]) if row else ["", ""]
    rows = store.execute(
        "SELECT mailbox_id, message_id, checked_at FROM links WHERE folder_id IS NULL "
        "AND (mailbox_id, message_id) > (?, ?) ORDER BY mailbox_id, message_id LIMIT ?",
        (after[0], after[1], LEGACY_CHUNK)).fetchall()
    if not rows:
        with store:
            store.execute("INSERT OR REPLACE INTO progress VALUES ('legacy_after', 'done')")
        return
    sets, moved = [], []
    for mailbox, message, checked in rows:
        then = capture.execute(
            "SELECT folder_id FROM messages WHERE mailbox_id=? AND message_id=? AND recorded_at<=? "
            "ORDER BY version_id DESC LIMIT 1", (mailbox, message, checked)).fetchone()
        now = capture.execute(
            "SELECT folder_id FROM messages WHERE mailbox_id=? AND message_id=? "
            "ORDER BY (superseded_at IS NOT NULL) ASC, version_id DESC LIMIT 1",
            (mailbox, message)).fetchone()
        if then is None or now is None or then[0] is None:
            continue           # not decidable from the capture: kept as it is
        if then[0] == now[0]:
            sets.append((then[0], mailbox, message))
        else:
            moved.append((mailbox, message))
    with store:
        store.executemany("UPDATE links SET folder_id=? WHERE mailbox_id=? AND message_id=?", sets)
        # moved since: the old REST id is dead; translated again from the current version
        store.executemany("DELETE FROM links WHERE mailbox_id=? AND message_id=?", moved)
        store.executemany("INSERT OR IGNORE INTO progress VALUES (?, '1')",
                          [("pending:" + json.dumps(list(p)),) for p in moved])
        store.execute("INSERT OR REPLACE INTO progress VALUES ('legacy_after', ?)",
                      (json.dumps([rows[-1][0], rows[-1][1]]),))
    stats["legacy_checked"] = stats.get("legacy_checked", 0) + len(rows)
    stats["legacy_moved"] = stats.get("legacy_moved", 0) + len(moved)


def sync(api, capture: sqlite3.Connection, store: sqlite3.Connection, *,
         max_batches: int | None = None, scan: int = 20000, pause: float = 0.0) -> dict:
    """Translate captured messages past the checkpoint, and again any whose captured folder
    is not the one its kept REST id was made in (moved since). ``api``: ``SourceApi`` with
    ``translate_immutable_ids``. Returns counts. The checkpoint moves only past rows whose
    translation was stored, so an interrupted or throttled run resumes, never skips."""
    row = store.execute("SELECT v FROM progress WHERE k='version_id'").fetchone()
    last = int(row[0]) if row else 0
    stats = {"batches": 0, "translated": 0, "not_found": 0, "already": 0, "scanned": 0,
             "moved": 0}
    _legacy_pass(capture, store, stats)
    # links dropped as moved by the legacy pass: their current version, translated below
    pending = [json.loads(k[len("pending:"):]) for (k,) in store.execute(
        "SELECT k FROM progress WHERE k LIKE 'pending:%'")]
    if pending:
        todo: dict[str, dict[str, str | None]] = {}
        for mailbox, message in pending:
            cur = capture.execute(
                "SELECT folder_id FROM messages WHERE mailbox_id=? AND message_id=? "
                "ORDER BY (superseded_at IS NOT NULL) ASC, version_id DESC LIMIT 1",
                (mailbox, message)).fetchone()
            todo.setdefault(mailbox, {})[message] = cur[0] if cur else None
        if not _send(api, store, todo, stats, max_batches, pause):
            return stats
        with store:
            store.executemany("DELETE FROM progress WHERE k=?",
                              [("pending:" + json.dumps([mb, ms]),) for mb, ms in pending])
    while True:
        rows = capture.execute(
            "SELECT version_id, mailbox_id, message_id, folder_id FROM messages WHERE version_id > ? "
            "ORDER BY version_id LIMIT ?", (last, scan)).fetchall()
        if not rows:
            break
        stats["scanned"] += len(rows)
        have: dict[tuple[str, str], str | None] = {}
        for i in range(0, len(rows), 300):     # SQLite's variable cap
            part = rows[i:i + 300]
            have.update({(r[0], r[1]): r[2] for r in store.execute(
                "SELECT mailbox_id, message_id, folder_id FROM links WHERE (mailbox_id, message_id) IN "
                "(VALUES " + ",".join("(?,?)" for _ in part) + ")",
                [x for r in part for x in (r[1], r[2])])})
        todo = {}
        for _, mailbox, message, folder in rows:
            key = (mailbox, message)
            if key in have and (have[key] is None or have[key] == folder):
                stats["already"] += 1
                continue
            if key in have:
                stats["moved"] += 1            # a version in another folder: a new REST id
            todo.setdefault(mailbox, {})[message] = folder
        if not _send(api, store, todo, stats, max_batches, pause):
            return stats
        last = rows[-1][0]
        with store:
            store.execute("INSERT OR REPLACE INTO progress VALUES ('version_id', ?)", (str(last),))
    return stats


def _send(api, store, todo: dict[str, dict[str, str | None]], stats: dict,
          max_batches: int | None, pause: float) -> bool:
    """Translate ``todo`` ({mailbox: {message: folder}}) 1000 ids a call and keep each REST id
    with its folder. False when the caller's checkpoint must stay: the batch budget ran out,
    or Graph was busy for a mailbox (it waits for the next run; the others go through)."""
    complete = True
    for mailbox, ids in todo.items():
        ordered = list(ids)
        for i in range(0, len(ordered), BATCH):
            if max_batches is not None and stats["batches"] >= max_batches:
                return False
            part = ordered[i:i + BATCH]
            try:
                got = api.translate_immutable_ids(mailbox, part)
            except SourceUnavailable as error:   # Graph busy (503/429): this mailbox waits for the next run
                stats["deferred"] = stats.get("deferred", 0) + 1
                LOG.warning("mail links: %s deferred to the next run (%s)", mailbox[:8], error)
                complete = False
                break
            stats["batches"] += 1
            now = _now()
            with store:
                store.executemany(
                    "INSERT OR REPLACE INTO links (mailbox_id, message_id, rest_id, checked_at, "
                    "folder_id) VALUES (?,?,?,?,?)",
                    [(mailbox, m, got.get(m), now, ids[m]) for m in part])
            stats["translated"] += sum(1 for m in part if got.get(m))
            stats["not_found"] += sum(1 for m in part if not got.get(m))
            if pause:
                time.sleep(pause)
    return complete


def main(argv=None, *, environ: Mapping[str, str] | None = None) -> int:
    from . import graph_read
    from .live_source_guard import BoundedBackoff
    parser = argparse.ArgumentParser(prog="integrations.mail_links")
    sub = parser.add_subparsers(dest="cmd", required=True)
    cmd = sub.add_parser("sync")
    cmd.add_argument("--state-dir", default="/data/plx-state")
    cmd.add_argument("--max-batches", type=int)
    cmd.add_argument("--pause", type=float, default=0.2)
    args = parser.parse_args(argv)
    api, _ = graph_read.build_graph(environ, retry=BoundedBackoff(), capture=True)
    cap_path = Path(args.state_dir) / "mail-capture" / "capture.db"
    capture = sqlite3.connect(f"file:{cap_path}?mode=ro", uri=True, timeout=30)
    capture.execute("PRAGMA query_only = ON")
    store = open_store(args.state_dir, create=True)
    started = time.time()
    stats = sync(api, capture, store, max_batches=args.max_batches, pause=args.pause)
    stats["seconds"] = round(time.time() - started, 1)
    print(json.dumps(stats))
    return 0


if __name__ == "__main__":
    sys.exit(main())
