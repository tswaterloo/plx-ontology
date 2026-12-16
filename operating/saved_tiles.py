"""Saved-question tiles: a tile on Home or Insights is a question in plain words, never a
formula. Each person's answer to it is the Ask model's own, reasoned over what that person
may read, pinned with its working and the data version it read, until the person asks it again.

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
* ``prefs``: how fresh a person keeps their tiles (``FRESHNESS``), chosen once.
* ``shared``: an answer readers alike share (``operator_api.tile_refresh.share_key``), with
  the data version it read.

Sealed (security plan v4, record door; ``PLX_RECORD_SEAL``, off by default): a pinned answer
and the answer it replaced (``answers.answer``, ``answers.before``) are the person's own kept
answers. With the switch on they are written sealed for the row's ``oid``
(``operating.record_door.context.seal_value``) and every read opens a page's sealed values in
one door call; a value the reader may not open, or a read with no reader, comes back as
``{"sealed": true, "not_opened": <why>}`` in its place, never as empty. The ``shared`` answers
(one answer shared by readers alike, no single owner) are not sealed yet.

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
# how fresh a person keeps their tiles: kept as their preference; since 12-09 it asks
# nothing (a tile is asked only when the person asks, ``TileStore.ask``)
FRESHNESS = ("live", "hourly", "morning")
# a shared answer no reader renewed in this long is dropped (its key is no longer read)
SHARED_KEPT_SECONDS = 7 * 86400.0
DEFAULT_PREFIX = "d-"
# a run beats on its row while it runs (``beat``: every ``HEARTBEAT_SECONDS`` while its session
# still moves); a row whose run has not beaten for this long died with its process or stalled,
# and is asked again. A run that beats is never taken from it (12-09: a slow Ask was asked a
# second and third time at 15 minutes, each paid in full)
STALE_CLAIM_SECONDS = 900.0
HEARTBEAT_SECONDS = 60.0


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

    def edit(self, owner: str, tile_id: str, question: str) -> Optional[dict[str, Any]]:
        """The owner changes their own question's words: every answer to the old words
        (theirs and each colleague's it was shared with) goes, so each is asked afresh.
        None: not their question."""
        text = " ".join(str(question or "").split())
        if not text:
            raise TileRefused("Type the question the tile answers.")
        with self._db() as conn:
            if conn.execute("UPDATE tiles SET question = ? WHERE owner = ? AND id = ?",
                            (text, owner, tile_id)).rowcount == 0:
                return None
            conn.execute("DELETE FROM answers WHERE tile_id = ?", (tile_id,))
            row = conn.execute("SELECT * FROM tiles WHERE id = ?", (tile_id,)).fetchone()
        return dict(row)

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

    SEALED_TABLE = "saved_tiles.answers"
    SEALED = ("answer", "before")

    @staticmethod
    def _row_key(tile_id: str, reader: str) -> str:
        return f"{tile_id}|{reader}"

    @staticmethod
    def _answer(row: Any) -> dict[str, Any]:
        out = dict(row)
        for key in ("answer", "marks", "reason", "before"):
            value = out.get(key)
            if isinstance(value, dict):          # a sealed value not opened (``_opened``)
                continue
            out[key] = json.loads(value) if value else None
        return out

    def _opened(self, rows: list[Any], purpose: str) -> list[dict[str, Any]]:
        """``rows`` with their sealed answers opened (one door call per column for the whole
        page) and parsed; a value not opened is ``{"sealed": True, "not_opened": why}``."""
        from operating.record_door import sealed
        out = [dict(r) for r in rows]
        if not any(sealed.is_sealed(r.get(c)) for r in out for c in self.SEALED):
            return [self._answer(r) for r in out]
        from operating.record_door.context import NotOpened, open_values
        for column in self.SEALED:
            got = open_values(self.SEALED_TABLE, column,
                              [(self._row_key(r["tile_id"], r["reader"]), r.get("oid") or "",
                                r.get(column)) for r in out], purpose=purpose)
            for r, value in zip(out, got):
                r[column] = ({"sealed": True, "not_opened": value.why}
                             if isinstance(value, NotOpened) else value)
        return [self._answer(r) for r in out]

    def answers(self, reader: str, tile_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        ids = sorted(set(tile_ids))
        if not ids:
            return {}
        with self._db() as conn:
            rows = conn.execute(
                f"SELECT * FROM answers WHERE reader = ? AND tile_id IN ({','.join('?' * len(ids))})",
                (reader, *ids)).fetchall()
        return {a["tile_id"]: a for a in self._opened(rows, "tile answers")}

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
        return self._opened(rows, "pinned tile answers")

    def answer(self, reader: str, tile_id: str) -> Optional[dict[str, Any]]:
        return self.answers(reader, [tile_id]).get(tile_id)

    def seen(self, reader: str, oid: str, tiles: Iterable[tuple[str, str]],
             now: Optional[float] = None) -> int:
        """The reader saw these ``(tile_id, question)`` tiles now: when, and under which
        object id, is kept on rows that exist. Seeing never asks (owner 12-09: a tile is
        asked only when the person adds it or asks it again, ``ask``). Returns 0: nothing
        became wanted."""
        now = time.time() if now is None else now
        with self._db() as conn:
            for tile_id, _question in tiles:
                conn.execute("UPDATE answers SET seen_at = ?, oid = ? WHERE tile_id = ? "
                             "AND reader = ?", (now, oid, tile_id, reader))
        return 0

    def ask(self, reader: str, oid: str, tile_id: str, question: str, why: str,
            now: Optional[float] = None) -> bool:
        """The PERSON asked for this tile (added it, changed its words, pressed Ask again or
        opened their review or brief): wanted for the background runner, marked
        ``by: person`` (the runner asks nothing else, ``operator_api.tiles.person_asked``).
        A row a run already holds is left to it; False then."""
        now = time.time() if now is None else now
        reason = json.dumps({"why": why, "by": "person"})
        with self._db() as conn:
            held = conn.execute("SELECT status FROM answers WHERE tile_id = ? AND "
                                "reader = ?", (tile_id, reader)).fetchone()
            if held is None:
                conn.execute(
                    "INSERT INTO answers (tile_id, reader, oid, question, status, seen_at, "
                    "wanted_at, reason) VALUES (?, ?, ?, ?, 'wanted', ?, ?, ?)",
                    (tile_id, reader, oid, question, now, now, reason))
                return True
            return conn.execute(
                "UPDATE answers SET status = 'wanted', wanted_at = ?, reason = ?, "
                "oid = coalesce(nullif(?, ''), oid), seen_at = ? "
                "WHERE tile_id = ? AND reader = ? AND status != 'asking'",
                (now, reason, oid, now, tile_id, reader)).rowcount > 0

    def want(self, reader: str, tile_id: str, reason: dict[str, Any],
             now: Optional[float] = None) -> bool:
        """Want this row again with ``reason`` (the runner's own bookkeeping: a busy run back
        in line). Only a reason the person gave is ever asked (``ask``). A row a run already
        holds is left to it."""
        now = time.time() if now is None else now
        with self._db() as conn:
            return conn.execute(
                "UPDATE answers SET status = 'wanted', wanted_at = ?, reason = ? "
                "WHERE tile_id = ? AND reader = ? AND status != 'asking'",
                (now, json.dumps(reason), tile_id, reader)).rowcount > 0

    def unwant(self, reader: str, tile_id: str, note: str) -> bool:
        """A row wanted for a reason the person did not give (left from before 12-09: a data
        move, an access change, a card look, a retry): never asked. It goes back to what it
        holds: its answer (``ready``), else no answer (``failed``, ``note`` says why)."""
        with self._db() as conn:
            return conn.execute(
                "UPDATE answers SET status = CASE WHEN answer IS NULL THEN 'failed' ELSE "
                "'ready' END, note = CASE WHEN answer IS NULL THEN ? ELSE note END, "
                "claimed_at = NULL WHERE tile_id = ? AND reader = ? AND status IN "
                "('wanted', 'asking')", (note, tile_id, reader)).rowcount > 0

    def wanted(self, now: Optional[float] = None) -> list[dict[str, Any]]:
        """Rows to ask, oldest first; a claim whose run has not beaten for
        ``STALE_CLAIM_SECONDS`` (``beat``) counts: its run died or stalled."""
        now = time.time() if now is None else now
        if not self.path.exists():
            return []
        with self._db() as conn:
            rows = conn.execute(
                "SELECT * FROM answers WHERE status = 'wanted' OR (status = 'asking' AND "
                "coalesce(claimed_at, 0) < ?) ORDER BY wanted_at",
                (now - STALE_CLAIM_SECONDS,)).fetchall()
        return self._opened(rows, "tiles to ask")

    def restamp(self, reader: str, tile_id: str, *, door_mark: str, was: str) -> bool:
        """The pinned answer was decided open under the reader's access now (``ask_reopen``):
        it is held under ``door_mark`` from here (only while it still holds ``was``)."""
        with self._db() as conn:
            return conn.execute("UPDATE answers SET door_mark = ? WHERE tile_id = ? AND "
                                "reader = ? AND door_mark = ? AND answer IS NOT NULL",
                                (door_mark, tile_id, reader, was)).rowcount > 0

    def release_claims(self) -> int:
        """Every row a run held, back to wanted (the runner starting: one process runs them,
        so a claim it finds was held by a run that died with its process, a restart or a
        deploy, and is asked again now rather than after ``STALE_CLAIM_SECONDS``)."""
        if not self.path.exists():
            return 0
        with self._db() as conn:
            return conn.execute("UPDATE answers SET status = 'wanted', claimed_at = NULL "
                                "WHERE status = 'asking'").rowcount

    def claim(self, row: dict[str, Any], now: Optional[float] = None) -> bool:
        """Take a wanted row for one run; another process that took it first keeps it."""
        now = time.time() if now is None else now
        with self._db() as conn:
            return conn.execute(
                "UPDATE answers SET status = 'asking', claimed_at = ? WHERE tile_id = ? AND "
                "reader = ? AND status = ? AND coalesce(claimed_at, 0) = ?",
                (now, row["tile_id"], row["reader"], row["status"],
                 row.get("claimed_at") or 0)).rowcount == 1

    def beat(self, reader: str, tile_id: str, now: Optional[float] = None) -> bool:
        """The run holding this row is alive and moving: its claim is renewed (``wanted``
        counts a claim as dead only ``STALE_CLAIM_SECONDS`` after its last beat)."""
        now = time.time() if now is None else now
        with self._db() as conn:
            return conn.execute("UPDATE answers SET claimed_at = ? WHERE tile_id = ? AND "
                                "reader = ? AND status = 'asking'",
                                (now, tile_id, reader)).rowcount > 0

    @staticmethod
    def _asked(question: Optional[str]) -> tuple[str, tuple[Any, ...]]:
        """The row's own words, when the run says which it asked: an answer to words the
        tile no longer holds (its question changed while the run was out) is never written
        to it (review 12-08)."""
        return ("", ()) if question is None else (" AND question = ?", (question,))

    def pin(self, reader: str, tile_id: str, *, answer: dict[str, Any],
            marks: Optional[dict[str, str]], door_mark: Optional[str], as_of: Optional[str],
            note: str = "", now: Optional[float] = None,
            question: Optional[str] = None, reason: Optional[dict[str, Any]] = None) -> bool:
        """Pin a fresh answer; the answer it replaces is kept as ``before`` (what changed).
        ``question``: the words the run asked; False (nothing written) when the tile's row
        holds other words now. ``reason``: why and how it was brought up to date, in place
        of the one it was wanted for (None: that one stays)."""
        now = time.time() if now is None else now
        same, args = self._asked(question)
        with self._db() as conn:
            held = conn.execute("SELECT tile_id, reader, oid, answer, as_of, asked_at FROM "
                                "answers WHERE tile_id = ? AND reader = ?" + same,
                                (tile_id, reader, *args)).fetchone()
            if held is None:
                return False
            before = None
            if held["answer"]:
                old = self._opened([held], "the answer a fresh one replaces")[0]["answer"]
                text = (str(old.get("direct_answer") or "") if not old.get("sealed")
                        else None)
                before = {"text": text, "as_of": held["as_of"], "asked_at": held["asked_at"]}
                if text is None:   # the old answer could not be opened: said, not blanked
                    before["not_opened"] = old.get("not_opened")
            from operating.record_door.context import seal_value
            key, oid = self._row_key(tile_id, reader), held["oid"]
            stored = seal_value(self.SEALED_TABLE, "answer", key, oid, json.dumps(answer))
            stored_before = (seal_value(self.SEALED_TABLE, "before", key, oid, json.dumps(before))
                             if before else None)
            return conn.execute(
                "UPDATE answers SET status = 'ready', answer = ?, marks = ?, door_mark = ?, "
                "as_of = ?, asked_at = ?, checked_at = ?, claimed_at = NULL, note = ?, "
                "before = coalesce(?, before), reason = coalesce(?, reason) "
                "WHERE tile_id = ? AND reader = ?" + same,
                (stored, json.dumps(marks) if marks is not None else None,
                 door_mark, as_of, now, now, note, stored_before,
                 json.dumps(reason) if reason is not None else None,
                 tile_id, reader, *args)).rowcount > 0

    def failed(self, reader: str, tile_id: str, note: str, *,
               marks: Optional[dict[str, str]] = None, now: Optional[float] = None,
               question: Optional[str] = None, reason: Optional[dict[str, Any]] = None) -> bool:
        """The run gave no answer: the earlier answer (if any) stays, said as not refreshed.
        ``question``: as ``pin``. ``reason``: in place of the one it was wanted for (None:
        that one stays); ``operator_api.tiles`` marks it ``failed`` so the next look asks
        it again."""
        now = time.time() if now is None else now
        same, args = self._asked(question)
        with self._db() as conn:
            return conn.execute(
                "UPDATE answers SET status = CASE WHEN answer IS NULL THEN 'failed' ELSE "
                "'ready' END, note = ?, checked_at = ?, claimed_at = NULL, "
                "marks = coalesce(?, marks), reason = coalesce(?, reason) "
                "WHERE tile_id = ? AND reader = ?" + same,
                (note, now, json.dumps(marks) if marks is not None else None,
                 json.dumps(reason) if reason is not None else None, tile_id, reader,
                 *args)).rowcount > 0

    def waiting(self, reader: str, tile_id: str, note: str,
                question: Optional[str] = None) -> bool:
        """A wanted row that cannot run now (its reader is not signed in): back to wanted.
        ``question``: as ``pin``."""
        same, args = self._asked(question)
        with self._db() as conn:
            return conn.execute("UPDATE answers SET status = 'wanted', claimed_at = NULL, "
                                "note = ? WHERE tile_id = ? AND reader = ?" + same,
                                (note, tile_id, reader, *args)).rowcount > 0

    # ---- how fresh a person wants their tiles ------------------------------------------

    def freshness(self, reader: str) -> Optional[str]:
        """The reader's choice (``FRESHNESS``), None until they made one."""
        if not self.path.exists():
            return None
        with self._db() as conn:
            row = conn.execute("SELECT freshness FROM prefs WHERE reader = ?",
                               (reader,)).fetchone()
        return row["freshness"] if row is not None else None

    def freshness_all(self) -> dict[str, str]:
        if not self.path.exists():
            return {}
        with self._db() as conn:
            return {r["reader"]: r["freshness"]
                    for r in conn.execute("SELECT reader, freshness FROM prefs")}

    def set_freshness(self, reader: str, choice: str, now: Optional[float] = None) -> None:
        if choice not in FRESHNESS:
            raise TileRefused(f"Tiles are kept fresh {', '.join(FRESHNESS)}.")
        now = time.time() if now is None else now
        with self._db() as conn:
            conn.execute("INSERT INTO prefs (reader, freshness, at) VALUES (?, ?, ?) ON "
                         "CONFLICT (reader) DO UPDATE SET freshness = excluded.freshness, "
                         "at = excluded.at", (reader, choice, now))

    # ---- the questions suggested for a reader, made by a model and kept ----------------------

    def suggestions(self, reader: str) -> Optional[dict[str, Any]]:
        """``questions`` (each ``question``, ``why``), ``made_at`` (None while none was ever
        made), ``attempted_at`` and ``note`` (why the last attempt gave none); None when
        nothing was tried for this reader."""
        if not self.path.exists():
            return None
        with self._db() as conn:
            row = conn.execute("SELECT * FROM suggestions WHERE reader = ?",
                               (reader,)).fetchone()
        if row is None:
            return None
        return {"questions": json.loads(row["questions"] or "[]"), "made_at": row["made_at"],
                "attempted_at": row["attempted_at"], "note": row["note"]}

    def set_suggestions(self, reader: str, questions: list[dict[str, Any]], *,
                        now: Optional[float] = None, note: Optional[str] = None) -> None:
        """Keep a made set (replacing the one before), or, with no questions and a ``note``,
        record a failed attempt that keeps the set already held."""
        now = time.time() if now is None else now
        with self._db() as conn:
            if questions:
                conn.execute(
                    "INSERT INTO suggestions (reader, questions, made_at, attempted_at, note) "
                    "VALUES (?, ?, ?, ?, NULL) ON CONFLICT (reader) DO UPDATE SET "
                    "questions = excluded.questions, made_at = excluded.made_at, "
                    "attempted_at = excluded.attempted_at, note = NULL",
                    (reader, json.dumps(questions), now, now))
            else:
                conn.execute(
                    "INSERT INTO suggestions (reader, questions, made_at, attempted_at, note) "
                    "VALUES (?, '[]', NULL, ?, ?) ON CONFLICT (reader) DO UPDATE SET "
                    "attempted_at = excluded.attempted_at, note = excluded.note",
                    (reader, now, note or "no questions made"))

    # ---- answers shared by readers alike (``operator_api.tile_refresh.share_key``) -------

    def share_answer(self, key: str, *, question: str, answer: dict[str, Any],
              marks: dict[str, str], as_of: Optional[str], now: Optional[float] = None) -> None:
        """Keep ``answer`` for every reader under ``key``; an entry not renewed for
        ``SHARED_KEPT_SECONDS`` goes (its key names an access or a version no longer read)."""
        now = time.time() if now is None else now
        with self._db() as conn:
            conn.execute("DELETE FROM shared WHERE asked_at < ?", (now - SHARED_KEPT_SECONDS,))
            conn.execute("INSERT INTO shared (share_key, question, answer, marks, as_of, "
                         "asked_at) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (share_key) DO UPDATE "
                         "SET question = excluded.question, answer = excluded.answer, "
                         "marks = excluded.marks, as_of = excluded.as_of, "
                         "asked_at = excluded.asked_at",
                         (key, question, json.dumps(answer), json.dumps(marks), as_of, now))

    def shared_answer(self, key: str) -> Optional[dict[str, Any]]:
        if not self.path.exists():
            return None
        with self._db() as conn:
            row = conn.execute("SELECT * FROM shared WHERE share_key = ?", (key,)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["answer"], out["marks"] = json.loads(out["answer"]), json.loads(out["marks"])
        return out
