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

``python3 -m integrations.mail_links sync [--max-batches N]`` translates every captured
message not yet seen (a version_id checkpoint), per mailbox, 1000 ids per call; counts only.
Live-unverified until live check ``mail_links`` passes.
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
  PRIMARY KEY (mailbox_id, message_id)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS progress (k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""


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
        return conn
    if not path.is_file() or path.stat().st_size == 0:
        return None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
    conn.execute("PRAGMA query_only = ON")
    return conn


def lookup(conn: sqlite3.Connection, mailbox_id: str, message_id: str) -> str | None:
    """The REST web link of a captured message, None when not translated or not found."""
    row = conn.execute("SELECT rest_id FROM links WHERE mailbox_id=? AND message_id=?",
                       (mailbox_id, message_id)).fetchone()
    return rest_web_link(row[0]) if row and row[0] else None


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def sync(api, capture: sqlite3.Connection, store: sqlite3.Connection, *,
         max_batches: int | None = None, scan: int = 20000, pause: float = 0.0) -> dict:
    """Translate captured messages past the checkpoint. ``api``: ``SourceApi`` with
    ``translate_immutable_ids``. Returns counts. The checkpoint moves only past rows whose
    translation was stored, so an interrupted or throttled run resumes, never skips."""
    row = store.execute("SELECT v FROM progress WHERE k='version_id'").fetchone()
    last = int(row[0]) if row else 0
    stats = {"batches": 0, "translated": 0, "not_found": 0, "already": 0, "scanned": 0}
    while True:
        rows = capture.execute(
            "SELECT version_id, mailbox_id, message_id FROM messages WHERE version_id > ? "
            "ORDER BY version_id LIMIT ?", (last, scan)).fetchall()
        if not rows:
            break
        stats["scanned"] += len(rows)
        have: set[tuple[str, str]] = set()
        for i in range(0, len(rows), 300):     # SQLite's variable cap
            part = rows[i:i + 300]
            have |= {(r[0], r[1]) for r in store.execute(
                "SELECT mailbox_id, message_id FROM links WHERE (mailbox_id, message_id) IN "
                "(VALUES " + ",".join("(?,?)" for _ in part) + ")",
                [x for r in part for x in (r[1], r[2])])}
        todo: dict[str, dict[str, None]] = {}
        for _, mailbox, message in rows:
            if (mailbox, message) in have:
                stats["already"] += 1
            else:
                todo.setdefault(mailbox, {})[message] = None
        deferred = False
        for mailbox, ids in todo.items():
            ordered = list(ids)
            for i in range(0, len(ordered), BATCH):
                if max_batches is not None and stats["batches"] >= max_batches:
                    return stats
                part = ordered[i:i + BATCH]
                try:
                    got = api.translate_immutable_ids(mailbox, part)
                except SourceUnavailable as error:   # Graph busy (503/429): this mailbox waits for the next run
                    stats["deferred"] = stats.get("deferred", 0) + 1
                    LOG.warning("mail links: %s deferred to the next run (%s)", mailbox[:8], error)
                    deferred = True
                    break
                stats["batches"] += 1
                now = _now()
                with store:
                    store.executemany(
                        "INSERT OR REPLACE INTO links VALUES (?,?,?,?)",
                        [(mailbox, m, got.get(m), now) for m in part])
                stats["translated"] += sum(1 for m in part if got.get(m))
                stats["not_found"] += sum(1 for m in part if not got.get(m))
                if pause:
                    time.sleep(pause)
        if deferred:     # the checkpoint stays: the deferred mailbox's rows are read again next run
            return stats
        last = rows[-1][0]
        with store:
            store.execute("INSERT OR REPLACE INTO progress VALUES ('version_id', ?)", (str(last),))
    return stats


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
