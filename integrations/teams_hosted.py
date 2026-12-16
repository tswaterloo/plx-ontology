"""Pictures pasted into Teams messages (Graph "hosted contents"), kept beside the message
they are in so Ask can look at them (owner 12-15: an image-only message in a chat reached
Ask as an empty message).

**What is kept.** A message's body names each picture it carries by its own URL
(``<img src=".../messages/{id}/hostedContents/{content-id}/$value">``, ``refs``: read from
the body Graph sent, never guessed). The Teams capture (``capture_teams.TeamsCapture``)
fetches the pictures of the messages it holds through the same GET-only client and people
guard as the messages (``graph.chat_message_hosted`` / ``graph.channel_message_hosted`` /
``graph.channel_reply_hosted``, ``SourceApi.get_document``) and keeps each in the store
``<state>/teams-capture/hosted.sqlite``: the bytes, their type, size and sha256, keyed by the
message (its handle without version, ``base``) and the picture's place in it (``ordinal``,
1-based, the order the body names them); the message's membership as captured
(``meta.source_acl``) is kept beside them as provenance.

**Who may see one.** Exactly who may see the message: a picture is only ever read through
``read`` with a check that the reader's host opens the message's handle now (the message's
own door: the conversation's current membership, the member's visible history, the people
exclusion), so a picture can never be seen where its message cannot.

**Retention**: a picture is kept as long as its message is held in the Teams capture store
(``prune``, once per capture run): the pictures of a message the store no longer holds (a
purge, a retired version) go with it.

**Bounds** (each said, never silent): a picture over ``MAX_BYTES`` is not kept (status
``over_cap``, with its size when Graph sent it); at most ``MAX_PER_MESSAGE`` pictures of one
message (the rest ``over_count``); at most ``per_run`` fetched per capture run (the rest wait
for the next run, oldest last); only messages created in the last ``days`` (the scope's
``hosted_days``, default 90). A failed fetch keeps its typed status and is tried again on
the next run, up to ``MAX_ATTEMPTS``; a picture Graph no longer has is ``gone``.

    python3 -m integrations.teams_hosted plan --state-dir DIR [--days 90]   # dry run: counts
    python3 -m integrations.teams_hosted stats --state-dir DIR              # what is kept

Evidence: isolated-fixture / injected-transport (``integrations/tests/test_teams_hosted.py``).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

FILE = "hosted.sqlite"
MAX_BYTES = 8_000_000          # the guard's own bound on one response (MAX_RESPONSE_BYTES)
MAX_PER_MESSAGE = 20
PER_RUN = 300
DAYS = 90
MAX_ATTEMPTS = 5
# the reference a message body makes to one of its pictures (Graph's own URL form)
_REF = re.compile(r"/messages/([^/\"']+)(?:/replies/([^/\"']+))?/hostedContents/"
                  r"([A-Za-z0-9_=-]{1,512})/\$value")
_IMG_SRC = re.compile(r"<img\b[^>]*\bsrc=\"([^\"]+)\"", re.I)
_MAGIC = ((b"\x89PNG\r\n\x1a\n", "image/png", "png"), (b"\xff\xd8\xff", "image/jpeg", "jpg"),
          (b"GIF87a", "image/gif", "gif"), (b"GIF89a", "image/gif", "gif"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS hosted (
    base TEXT NOT NULL, ordinal INTEGER NOT NULL, content_id TEXT NOT NULL,
    kind TEXT NOT NULL, unit TEXT NOT NULL, created_at TEXT,
    status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    content_type TEXT, bytes INTEGER, sha256 TEXT, data BLOB,
    acl TEXT, fetched_at TEXT,
    PRIMARY KEY (base, ordinal));
CREATE INDEX IF NOT EXISTS hosted_due ON hosted (status, created_at);
"""


def refs(body_content: Any) -> list[str]:
    """The ids of the pictures a message body carries, in the order it shows them (each
    once): the ``hostedContents`` URLs of its ``<img>`` tags."""
    out: list[str] = []
    for src in _IMG_SRC.findall(str(body_content or "")):
        found = _REF.search(src)
        if found and found.group(3) not in out:
            out.append(found.group(3))
    return out


def image_type(data: bytes) -> tuple[str, str]:
    """(media type, file extension) of a picture by its bytes (what it is, not what it is
    called); an unknown kind is kept as bytes, ``application/octet-stream``."""
    for magic, mime, ext in _MAGIC:
        if data.startswith(magic):
            return mime, ext
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    return "application/octet-stream", "bin"


def path_of(state_dir: str | Path) -> Path:
    from .capture_teams import STORE_DIR
    return Path(state_dir) / STORE_DIR / FILE


class HostedStore:
    """The pictures store (module doc). ``read_only``: a reader's connection."""

    def __init__(self, path: str | Path, *, read_only: bool = False) -> None:
        self.path = Path(path)
        if read_only:
            self.db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=10,
                                      check_same_thread=False)
        else:
            # the modes of the Teams capture store beside it, by its own rule
            # (``capture_store.keep_store_modes``): owner read-write, and in the shared
            # state's setgid directory the state group's read-write too (the API's user
            # reads the pictures through that group, its -wal/-shm included), never others
            from .capture_store import keep_store_modes
            self.path.parent.mkdir(parents=True, exist_ok=True)
            keep_store_modes(self.path)   # before SQLite makes -wal/-shm from the file's mode
            self.db = sqlite3.connect(str(self.path), timeout=30, check_same_thread=False)
            self.db.execute("PRAGMA journal_mode = WAL")
            keep_store_modes(self.path)   # a new file and its WAL, just made under the umask
            self.db.executescript(SCHEMA)
        self.db.row_factory = sqlite3.Row

    def close(self) -> None:
        self.db.close()

    def held(self, base: str) -> dict[int, sqlite3.Row]:
        return {int(r["ordinal"]): r for r in self.db.execute(
            "SELECT ordinal, content_id, status, attempts FROM hosted WHERE base = ?", (base,))}

    def note(self, base: str, ordinal: int, content_id: str, *, kind: str, unit: str,
             created_at: Optional[str], status: str, acl: Any, data: Optional[bytes] = None,
             size: Optional[int] = None, now: str) -> None:
        mime = sha = None
        if data is not None:
            mime, _ext = image_type(data)
            sha, size = hashlib.sha256(data).hexdigest(), len(data)
        with self.db:
            self.db.execute(
                "INSERT INTO hosted (base, ordinal, content_id, kind, unit, created_at, status, "
                "attempts, content_type, bytes, sha256, data, acl, fetched_at) VALUES (?, ?, ?, "
                "?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?) ON CONFLICT (base, ordinal) DO UPDATE SET "
                "content_id = excluded.content_id, status = excluded.status, attempts = "
                "hosted.attempts + 1, content_type = excluded.content_type, bytes = "
                "excluded.bytes, sha256 = excluded.sha256, data = excluded.data, acl = "
                "excluded.acl, fetched_at = excluded.fetched_at",
                (base, ordinal, content_id, kind, unit, created_at, status, mime, size, sha,
                 data, json.dumps(acl, sort_keys=True, default=str), now))

    def picture(self, base: str, ordinal: int) -> Optional[sqlite3.Row]:
        return self.db.execute("SELECT * FROM hosted WHERE base = ? AND ordinal = ?",
                               (base, int(ordinal))).fetchone()

    def stats(self) -> dict[str, Any]:
        rows = self.db.execute("SELECT status, count(*), COALESCE(sum(bytes), 0) FROM hosted "
                               "GROUP BY status").fetchall()
        return {"pictures": {r[0]: {"n": r[1], "bytes": r[2]} for r in rows},
                "file_bytes": self.path.stat().st_size if self.path.exists() else None}


def message_base(kind: Any, path: Sequence[str]) -> str:
    """A message's handle without its version: the key its pictures are kept under."""
    from .capture_store import _path_text
    return f"{kind.scheme}://{_path_text(path)}"


def _url(row: Mapping[str, Any], content_id: str) -> Optional[str]:
    """The GET of one picture of a captured message row (chat, channel root or reply)."""
    from . import live_source_grammar as grammar
    if row.get("chat_id"):
        return grammar.url("graph.chat_message_hosted", None, chat=row["chat_id"],
                           message=row["id"], content=content_id)
    if row.get("team_id") and row.get("channel_id"):
        if row.get("reply_to_id"):
            return grammar.url("graph.channel_reply_hosted", None, team=row["team_id"],
                               channel=row["channel_id"], parent=row["reply_to_id"],
                               message=row["id"], content=content_id)
        return grammar.url("graph.channel_message_hosted", None, team=row["team_id"],
                           channel=row["channel_id"], message=row["id"], content=content_id)
    return None


def due(row: Mapping[str, Any], held: Mapping[int, Any], now: datetime, days: int
        ) -> list[tuple[int, str]]:
    """(ordinal, content id) of the pictures of ``row`` still to fetch: within ``days`` of
    its creation, not kept, not past their attempts, and within ``MAX_PER_MESSAGE``."""
    created = _instant(row.get("created_at"))
    if created is None or created < now - timedelta(days=days):
        return []
    out = []
    for n, content_id in enumerate(refs(row.get("body_content")), start=1):
        got = held.get(n)
        if got is not None and got["content_id"] == content_id and (
                got["status"] in ("stored", "over_cap", "over_count", "gone")
                or int(got["attempts"]) >= MAX_ATTEMPTS):
            continue
        out.append((n, content_id))
    return out


def fetch(store: HostedStore, api: Any, kind: Any, path: Sequence[str],
          payload: Mapping[str, Any], todo: Sequence[tuple[int, str]], now: datetime,
          counts: dict[str, int]) -> None:
    """Fetch and keep ``todo`` pictures of one captured message (``payload``: its stored
    row and meta) through ``api`` (the capture's GET-only client)."""
    from .live_source_guard import SourceUnavailable, unavailable_detail
    row = payload.get("row") or {}
    meta = payload.get("meta") or {}
    base, unit, stamp = message_base(kind, path), kind.unit(tuple(path)), now.isoformat()
    for n, content_id in todo:
        common = dict(kind=kind.name, unit=unit, created_at=row.get("created_at"),
                      acl=meta.get("source_acl"), now=stamp)
        if n > MAX_PER_MESSAGE:
            store.note(base, n, content_id, status="over_count", **common)
            counts["hosted_over_count"] += 1
            continue
        url = _url(row, content_id)
        if url is None:
            store.note(base, n, content_id, status="failed:unaddressable", **common)
            counts["hosted_failed"] += 1
            continue
        try:
            data = api.get_document(url, max_bytes=MAX_BYTES)
        except SourceUnavailable as exc:
            detail = unavailable_detail(exc) or "unclassified"
            status = ("gone" if getattr(exc, "http_status", None) == 404 else
                      "over_cap" if detail == "response_too_large" else f"failed:{detail}")
            store.note(base, n, content_id, status=status[:64], **common)
            counts["hosted_" + ("gone" if status == "gone" else
                                "over_cap" if status == "over_cap" else "failed")] += 1
            continue
        store.note(base, n, content_id, status="stored", data=bytes(data), **common)
        counts["hosted_stored"] += 1
        counts["hosted_bytes"] += len(data)


def prune(store: HostedStore, capture: sqlite3.Connection) -> int:
    """Retention: a picture is kept exactly as long as its message is (any version of it in
    the Teams capture store, a message missing from the source included, which the store
    still holds); the pictures of a message the store no longer holds (a purge, a retired
    version) are deleted. The number deleted."""
    kinds = {"teams-chat": "teams_chat", "teams-channel": "teams_channel"}
    gone = []
    for (base,) in store.db.execute("SELECT DISTINCT base FROM hosted").fetchall():
        scheme, _, path_text = base.partition("://")
        if capture.execute("SELECT 1 FROM versions WHERE kind = ? AND path = ? LIMIT 1",
                           (kinds.get(scheme), path_text)).fetchone() is None:
            gone.append(base)
    with store.db:
        store.db.executemany("DELETE FROM hosted WHERE base = ?", [(b,) for b in gone])
    return len(gone)


COUNTS = ("hosted_stored", "hosted_bytes", "hosted_failed", "hosted_gone", "hosted_over_cap",
          "hosted_over_count", "hosted_waiting")


def _instant(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------- reading

class NotOpen(LookupError):
    """Why a picture citation is not given to this reader (said, never guessed)."""


CITATION = re.compile(r"^(teams-(?:chat|channel)://[^#]+)#image=([1-9][0-9]{0,2})$")


def read(state_dir: str | Path, citation: str, opens: Callable[[str], bool]
         ) -> tuple[str, bytes]:
    """(file name, bytes) of a picture of a Teams message (``<message handle>#image=<n>``)
    when ``opens(<message handle>)``: the reader's host opens that message now. NotOpen
    with why otherwise: not such a citation, the message closed to the reader, the
    picture not kept (and why)."""
    from .capture_store import parse_handle
    found = CITATION.match(str(citation or ""))
    if found is None:
        raise NotOpen("not_a_picture_citation")
    handle, n = found.group(1), int(found.group(2))
    try:
        kind, path, _gen, _cid = parse_handle(handle)
    except ValueError:
        raise NotOpen("not_a_message_handle") from None
    if not opens(handle):
        raise NotOpen("message_not_open")
    file = path_of(state_dir)
    if not file.exists():
        raise NotOpen("not_kept_yet")
    store = HostedStore(file, read_only=True)
    try:
        got = store.picture(message_base(kind, path), n)
    finally:
        store.close()
    if got is None:
        raise NotOpen("not_kept_yet")
    if got["status"] != "stored" or got["data"] is None:
        raise NotOpen(f"not_kept:{got['status']}")
    _mime, ext = image_type(bytes(got["data"]))
    return f"teams-image-{n}.{ext}", bytes(got["data"])


# ---------------------------------------------------------------- dry run

def plan(state_dir: str | Path, *, days: int = DAYS,
         now: Optional[datetime] = None) -> dict[str, Any]:
    """Dry run (no request, no write): the messages of the Teams capture created in the last
    ``days`` that carry pictures, how many pictures are kept and still due, and the bytes
    already kept (the store's measured size). The bytes still due are not known before they
    are fetched: an estimate from the mean of those kept is given only beside its basis."""
    from .capture_teams import STORE_DIR
    now = now or datetime.now(timezone.utc)
    capture = Path(state_dir) / STORE_DIR / "capture.db"
    db = sqlite3.connect(f"file:{capture}?mode=ro", uri=True, timeout=30)
    hosted_file = path_of(state_dir)
    store = HostedStore(hosted_file, read_only=True) if hosted_file.exists() else None
    out = {"days": days, "messages": 0, "pictures": 0, "kept": 0, "due": 0,
           "over_count": 0}
    try:
        for kind_name, path_text, payload in db.execute(
                "SELECT kind, path, payload FROM versions WHERE superseded_at IS NULL AND "
                "missing_from_source_since IS NULL AND kind IN ('teams_chat', 'teams_channel') "
                "AND payload LIKE '%hostedContents%'"):
            row = (json.loads(payload).get("row") or {})
            created = _instant(row.get("created_at"))
            if created is None or created < now - timedelta(days=days):
                continue
            ids = refs(row.get("body_content"))
            if not ids:
                continue
            out["messages"] += 1
            out["pictures"] += len(ids)
            out["over_count"] += max(0, len(ids) - MAX_PER_MESSAGE)
            scheme = "teams-chat" if kind_name == "teams_chat" else "teams-channel"
            held = store.held(f"{scheme}://{path_text}") if store is not None else {}
            kept = sum(1 for n in range(1, len(ids) + 1)
                       if n in held and held[n]["status"] == "stored")
            out["kept"] += kept
            out["due"] += len(ids) - kept
    finally:
        db.close()
    kept = store.stats() if store is not None else {"pictures": {}, "file_bytes": None}
    if store is not None:
        store.close()
    stored = kept["pictures"].get("stored") or {"n": 0, "bytes": 0}
    out["kept_bytes"] = stored["bytes"]
    out["store_file_bytes"] = kept["file_bytes"]
    out["due_gb_estimate"] = (round(out["due"] * stored["bytes"] / stored["n"] / 1e9, 3)
                              if stored["n"] else None)
    out["estimate_basis"] = (f"mean of {stored['n']} pictures kept" if stored["n"]
                             else "none kept yet: not known until fetched")
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m integrations.teams_hosted")
    ap.add_argument("command", choices=("plan", "stats"))
    ap.add_argument("--state-dir", required=True)
    ap.add_argument("--days", type=int, default=DAYS)
    args = ap.parse_args(argv)
    if args.command == "plan":
        print(json.dumps(plan(args.state_dir, days=args.days)))
        return 0
    file = path_of(args.state_dir)
    if not file.exists():
        print(json.dumps({"pictures": {}, "file_bytes": None}))
        return 0
    store = HostedStore(file, read_only=True)
    try:
        print(json.dumps(store.stats()))
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
