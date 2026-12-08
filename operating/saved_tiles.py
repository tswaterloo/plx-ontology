"""Saved-question tiles: a tile on Home or Insights is a question in plain words, never a
formula. Each person's answer to it is the Ask model's own, reasoned over what that person
may read, pinned with its working and the data version it read, until that data changes.

Kept in one private SQLite file (``saved-tiles.sqlite`` in the API's data directory):

* ``tiles``: a question a person added (``owner``: their ``Reader.key``; ``place``:
  ``home`` or ``insights``). The default questions are not rows: they come from the
  catalogue (``operator_api/tile_questions.json``) under the id ``d-<id>``.
* ``shares``: a question shared with a colleague. Only the question crosses: the colleague's
  answer is asked as them, through their own door, never the owner's answer.
* ``hidden``: a default or shared tile a person took off their board.
* ``answers``: one row per (tile, reader): the pinned answer (the Ask answer as served, JSON),
  ``marks`` (the watermark of every source the answer read: the data version), the reader's
  door mark it was answered under, when it was asked, last seen and last checked, and why
  it was re-asked (``reason``) with the answer it replaced (``before``).

Statuses: ``wanted`` (to be asked), ``asking`` (a run holds it), ``ready`` (pinned),
``failed`` (the run gave no answer; ``note`` says why). Nothing here reads a business
system or runs a question; ``operator_api.tiles`` does, off the request path.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable, Optional

FILE = "saved-tiles.sqlite"
PLACES = ("home", "insights")
STATUSES = ("wanted", "asking", "ready", "failed")
DEFAULT_PREFIX = "d-"
# a run that holds a row longer than this died with its process: the row is asked again
STALE_CLAIM_SECONDS = 900.0


class TileRefused(ValueError):
    """A question, place or tile this store does not keep."""


def default_id(catalogue_id: str) -> str:
    return f"{DEFAULT_PREFIX}{catalogue_id}"


class TileStore:
    def __init__(self, data_dir: Any) -> None:
        self.path = Path(data_dir) / FILE

    def _db(self) -> sqlite3.Connection:
        fresh = not self.path.exists()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        from operating import declared_schema
        from operating.declared_schema import saved_tiles as declared
        declared_schema.apply(conn, declared)
        if fresh:
            from operating.file_modes import keep_private
            keep_private(self.path, 0o600)
        return conn

    # ---- questions ---------------------------------------------------------------------

    def add(self, owner: str, question: str, place: str, now: Optional[float] = None
            ) -> dict[str, Any]:
        text = " ".join(str(question or "").split())
        if not text:
            raise TileRefused("Type the question the tile answers.")
        if place not in PLACES:
            raise TileRefused("A tile goes on Home or on Insights.")
        if not owner:
            raise TileRefused("A tile needs an owner.")
        now = time.time() if now is None else now
        tid = "t" + secrets.token_hex(8)
        with self._db() as conn:
            conn.execute("INSERT INTO tiles VALUES (?, ?, ?, ?, ?)",
                         (tid, owner, text, place, now))
        return {"id": tid, "owner": owner, "question": text, "place": place, "created": now}

    def owned(self, owner: str) -> list[dict[str, Any]]:
        with self._db() as conn:
            rows = conn.execute("SELECT * FROM tiles WHERE owner = ? ORDER BY created",
                                (owner,)).fetchall()
        return [dict(r) for r in rows]

    def get(self, tile_id: str) -> Optional[dict[str, Any]]:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM tiles WHERE id = ?", (tile_id,)).fetchone()
        return dict(row) if row else None

    def remove(self, owner: str, tile_id: str) -> bool:
        """The owner deletes their own question, every share of it and every answer to it."""
        with self._db() as conn:
            gone = conn.execute("DELETE FROM tiles WHERE owner = ? AND id = ?",
                                (owner, tile_id)).rowcount > 0
            if gone:
                conn.execute("DELETE FROM shares WHERE tile_id = ?", (tile_id,))
                conn.execute("DELETE FROM answers WHERE tile_id = ?", (tile_id,))
                conn.execute("DELETE FROM hidden WHERE tile_id = ?", (tile_id,))
        return gone

    def hide(self, reader: str, tile_id: str) -> None:
        with self._db() as conn:
            conn.execute("INSERT OR IGNORE INTO hidden VALUES (?, ?)", (reader, tile_id))
            conn.execute("DELETE FROM answers WHERE reader = ? AND tile_id = ?",
                         (reader, tile_id))

    def unhide(self, reader: str, tile_id: str) -> None:
        with self._db() as conn:
            conn.execute("DELETE FROM hidden WHERE reader = ? AND tile_id = ?",
                         (reader, tile_id))

    def hidden(self, reader: str) -> set[str]:
        with self._db() as conn:
            rows = conn.execute("SELECT tile_id FROM hidden WHERE reader = ?",
                                (reader,)).fetchall()
        return {r[0] for r in rows}

    # ---- sharing (the question only) ---------------------------------------------------

    def share(self, owner: str, tile_id: str, *, recipient_key: str, recipient_email: str,
              recipient_name: str, recipient_oid: str, owner_name: str,
              now: Optional[float] = None) -> bool:
        if not recipient_key:
            raise TileRefused("Name the colleague to share with.")
        now = time.time() if now is None else now
        with self._db() as conn:
            if conn.execute("SELECT 1 FROM tiles WHERE owner = ? AND id = ?",
                            (owner, tile_id)).fetchone() is None:
                return False
            conn.execute("INSERT OR REPLACE INTO shares VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (tile_id, recipient_key, recipient_email, recipient_name,
                          recipient_oid, owner_name, now))
        return True

    def unshare(self, owner: str, tile_id: str, recipient_key: str) -> bool:
        with self._db() as conn:
            if conn.execute("SELECT 1 FROM tiles WHERE owner = ? AND id = ?",
                            (owner, tile_id)).fetchone() is None:
                return False
            return conn.execute("DELETE FROM shares WHERE tile_id = ? AND recipient_key = ?",
                                (tile_id, recipient_key)).rowcount > 0

    def shares_of(self, owner: str, tile_id: str) -> list[dict[str, Any]]:
        with self._db() as conn:
            rows = conn.execute(
                "SELECT s.* FROM shares s JOIN tiles t ON t.id = s.tile_id "
                "WHERE t.owner = ? AND s.tile_id = ? ORDER BY s.at", (owner, tile_id)).fetchall()
        return [dict(r) for r in rows]

    def shared_with(self, keys: Iterable[str], emails: Iterable[str]) -> list[dict[str, Any]]:
        """Questions shared with any of ``keys`` (recipient keys) or ``emails``, with their
        owner and who shared them."""
        keys, emails = sorted({k for k in keys if k}), sorted({e for e in emails if e})
        if not keys and not emails:
            return []
        marks = ",".join("?" * len(keys)) or "NULL"
        emarks = ",".join("?" * len(emails)) or "NULL"
        with self._db() as conn:
            rows = conn.execute(
                "SELECT t.*, s.owner_name AS shared_by, s.recipient_oid AS recipient_oid "
                "FROM shares s JOIN tiles t ON t.id = s.tile_id "
                f"WHERE s.recipient_key IN ({marks}) OR s.recipient_email IN ({emarks}) "
                "ORDER BY s.at", (*keys, *emails)).fetchall()
        seen: set[str] = set()
        out = []
        for r in rows:
            if r["id"] not in seen:
                seen.add(r["id"])
                out.append(dict(r))
        return out

    # ---- answers -----------------------------------------------------------------------

    @staticmethod
    def _answer(row: sqlite3.Row) -> dict[str, Any]:
        out = dict(row)
        for key in ("answer", "marks", "reason", "before"):
            out[key] = json.loads(out[key]) if out.get(key) else None
        return out

    def answers(self, reader: str, tile_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        ids = sorted(set(tile_ids))
        if not ids:
            return {}
        with self._db() as conn:
            rows = conn.execute(
                f"SELECT * FROM answers WHERE reader = ? AND tile_id IN ({','.join('?' * len(ids))})",
                (reader, *ids)).fetchall()
        return {r["tile_id"]: self._answer(r) for r in rows}

    def pinned(self, reader: Optional[str]) -> list[dict[str, Any]]:
        """Every pinned answer (a row holding an answer), newest first: ``reader``'s own, or
        everyone's (None). Nothing is cut."""
        sql = "SELECT * FROM answers WHERE answer IS NOT NULL"
        args: tuple[Any, ...] = ()
        if reader is not None:
            sql += " AND reader = ?"
            args = (reader,)
        with self._db() as conn:
            rows = conn.execute(sql + " ORDER BY coalesce(asked_at, 0) DESC", args).fetchall()
        return [self._answer(r) for r in rows]

    def answer(self, reader: str, tile_id: str) -> Optional[dict[str, Any]]:
        return self.answers(reader, [tile_id]).get(tile_id)

    def seen(self, reader: str, oid: str, tiles: Iterable[tuple[str, str]],
             now: Optional[float] = None) -> int:
        """The reader saw these ``(tile_id, question)`` tiles now. A tile with no answer yet is
        wanted (asked by the background runner); one with an answer is checked against its
        data version by the runner (``to_check``). Returns how many became wanted."""
        now = time.time() if now is None else now
        made = 0
        with self._db() as conn:
            for tile_id, question in tiles:
                held = conn.execute("SELECT question FROM answers WHERE tile_id = ? AND "
                                    "reader = ?", (tile_id, reader)).fetchone()
                if held is None:
                    conn.execute(
                        "INSERT INTO answers (tile_id, reader, oid, question, status, seen_at, "
                        "wanted_at, reason) VALUES (?, ?, ?, ?, 'wanted', ?, ?, ?)",
                        (tile_id, reader, oid, question, now, now,
                         json.dumps({"why": "first"})))
                    made += 1
                else:
                    conn.execute("UPDATE answers SET seen_at = ?, oid = ? WHERE tile_id = ? "
                                 "AND reader = ?", (now, oid, tile_id, reader))
        return made

    def want(self, reader: str, tile_id: str, reason: dict[str, Any],
             now: Optional[float] = None) -> bool:
        """Ask this tile again for this reader (data moved, access changed, or asked by them).
        A row a run already holds is left to it."""
        now = time.time() if now is None else now
        with self._db() as conn:
            return conn.execute(
                "UPDATE answers SET status = 'wanted', wanted_at = ?, reason = ? "
                "WHERE tile_id = ? AND reader = ? AND status != 'asking'",
                (now, json.dumps(reason), tile_id, reader)).rowcount > 0

    def wanted(self, now: Optional[float] = None) -> list[dict[str, Any]]:
        """Rows to ask, oldest first; a claim older than ``STALE_CLAIM_SECONDS`` counts."""
        now = time.time() if now is None else now
        if not self.path.exists():
            return []
        with self._db() as conn:
            rows = conn.execute(
                "SELECT * FROM answers WHERE status = 'wanted' OR (status = 'asking' AND "
                "coalesce(claimed_at, 0) < ?) ORDER BY wanted_at",
                (now - STALE_CLAIM_SECONDS,)).fetchall()
        return [self._answer(r) for r in rows]

    def to_check(self) -> list[dict[str, Any]]:
        """Pinned (or failed) answers seen since they were last checked against their data."""
        if not self.path.exists():
            return []
        with self._db() as conn:
            rows = conn.execute(
                "SELECT * FROM answers WHERE status IN ('ready', 'failed') AND "
                "coalesce(seen_at, 0) > coalesce(checked_at, 0) ORDER BY seen_at").fetchall()
        return [self._answer(r) for r in rows]

    def checked(self, reader: str, tile_id: str, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        with self._db() as conn:
            conn.execute("UPDATE answers SET checked_at = ? WHERE tile_id = ? AND reader = ?",
                         (now, tile_id, reader))

    def claim(self, row: dict[str, Any], now: Optional[float] = None) -> bool:
        """Take a wanted row for one run; another process that took it first keeps it."""
        now = time.time() if now is None else now
        with self._db() as conn:
            return conn.execute(
                "UPDATE answers SET status = 'asking', claimed_at = ? WHERE tile_id = ? AND "
                "reader = ? AND status = ? AND coalesce(claimed_at, 0) = ?",
                (now, row["tile_id"], row["reader"], row["status"],
                 row.get("claimed_at") or 0)).rowcount == 1

    def pin(self, reader: str, tile_id: str, *, answer: dict[str, Any],
            marks: Optional[dict[str, str]], door_mark: Optional[str], as_of: Optional[str],
            note: str = "", now: Optional[float] = None) -> None:
        """Pin a fresh answer; the answer it replaces is kept as ``before`` (what changed)."""
        now = time.time() if now is None else now
        with self._db() as conn:
            held = conn.execute("SELECT answer, as_of, asked_at FROM answers WHERE "
                                "tile_id = ? AND reader = ?", (tile_id, reader)).fetchone()
            before = None
            if held is not None and held["answer"]:
                old = json.loads(held["answer"])
                before = {"text": str(old.get("direct_answer") or ""), "as_of": held["as_of"],
                          "asked_at": held["asked_at"]}
            conn.execute(
                "UPDATE answers SET status = 'ready', answer = ?, marks = ?, door_mark = ?, "
                "as_of = ?, asked_at = ?, checked_at = ?, claimed_at = NULL, note = ?, "
                "before = coalesce(?, before) WHERE tile_id = ? AND reader = ?",
                (json.dumps(answer), json.dumps(marks) if marks is not None else None,
                 door_mark, as_of, now, now, note, json.dumps(before) if before else None,
                 tile_id, reader))

    def failed(self, reader: str, tile_id: str, note: str, *,
               marks: Optional[dict[str, str]] = None, now: Optional[float] = None) -> None:
        """The run gave no answer: the earlier answer (if any) stays, said as not refreshed."""
        now = time.time() if now is None else now
        with self._db() as conn:
            conn.execute(
                "UPDATE answers SET status = CASE WHEN answer IS NULL THEN 'failed' ELSE "
                "'ready' END, note = ?, checked_at = ?, claimed_at = NULL, "
                "marks = coalesce(?, marks) WHERE tile_id = ? AND reader = ?",
                (note, now, json.dumps(marks) if marks is not None else None, tile_id, reader))

    def waiting(self, reader: str, tile_id: str, note: str) -> None:
        """A wanted row that cannot run now (its reader is not signed in): back to wanted."""
        with self._db() as conn:
            conn.execute("UPDATE answers SET status = 'wanted', claimed_at = NULL, note = ? "
                         "WHERE tile_id = ? AND reader = ?", (note, tile_id, reader))
