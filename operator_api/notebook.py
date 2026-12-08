"""The data notebook: what people and the Ask have learned about the company's data and its
systems, kept as short, dated facts with their evidence (``plx.notes``). It is read like any
other source, never put in front of the model as rules: the prompt says it exists
(``simple_ask.TOOLS_LINE``) and the session reads it when it wants to, adds to it and checks
it, and the answer shows the notes it used (``shown``, ``AnswerExtras.notes``).

**A note** is a statement in plain words ("Sage keeps only the outstanding amount on a PO
header; a complete PO reads 0"), its evidence (the statement and views of a ``plx.sql``
result the session read, the record handles it cites, or the correction a person made), who
wrote it and when, and its status:

* ``candidate``: written by one Ask session from its own reads, or from a person's
  correction of an answer (``from_correction``: the feedback path's "the right answer is");
* ``confirmed``: a person other than its writer agreed (``POST /api/notebook/{id}/check``), or
  a second, independent Ask session re-read the data and found it holds (``check`` with that
  session's own evidence; a session never confirms its own note);
* ``disputed``: a person or a session found it does not hold (with what they found);
* ``unconfirmed``: seeded from earlier findings no one has re-checked (``seed``; a seeded
  note is ``confirmed`` when its seeding re-read the data an earlier finding measured, and
  ``candidate`` when the seeding's read is the only one).

**Per company, not per person**: one store under the API's state (``<state>/notebook/
notebook.sqlite``; ``PLX_NOTEBOOK_DIR`` overrides; the mock keeps it in memory), its schema
declared (``operating.declared_schema.notebook``). Files are 0600 in a 0700 folder.

**Who reads a note.** A note carries the sensitive markings (finance, PII, purchasing prices:
``feedback.SENSITIVE``) its evidence was read under: an Ask session's note those its reader
held when it was written (``feedback.served_markings``), a correction's those of the answer
it corrects; unknown is every marking. A reader sees a note only when they hold every one of
its markings and may open every record it cites (the read policy's decision,
``feedback._grant``: undecidable hides every marked or citing note); the owner (full read)
sees all. The people exclusion applies as it does to feedback: a note whose text or evidence
names an excluded person is never written, and the text is cleaned again on every read.
A viewing-as or canary session reads and writes nothing in anyone's name: it only reads.

    python3 -m operator_api.notebook seed --state-dir DIR --file SEED.json
    python3 -m operator_api.notebook list --state-dir DIR

Evidence: isolated-fixture (``operator_api/tests/test_notebook.py``).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from operating import declared_schema as _schemas
from operating.declared_schema import notebook as _NOTEBOOK
from operating.file_modes import keep_private, make_absent

from . import feedback as fb
from .errors import RecordNotFound

TOOL = "plx.notes"
STATUSES = ("candidate", "confirmed", "unconfirmed", "disputed")
SOURCES = ("ask", "correction", "seed", "person", "activity")
# A note is a short fact; a longer text is refused with this said, never cut.
MAX_TEXT = 4000
SQL_PREFIX = "sql://"
# a plx.sql result cited as the answer cites one (``ask_refs._REF_TOKEN``)
_SQL_CITE = re.compile(r"^(?:\{\{\s*)?(?P<rid>sql://[0-9A-Za-z]+)"
                       r"(?:#row=[0-9]{1,5}|\[[^\]]*\])?(?:\.\S+)?\s*(?:\}\})?$")
NOTE_PREFIX = "nb-"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class NoteRefused(ValueError):
    """A note or check that is not kept, with the reason the caller is told."""


# ---- the store ----------------------------------------------------------------------------

class NotebookStore:
    """One SQLite file (or memory, for the mock) behind one lock."""

    def __init__(self, directory: Optional[Path]) -> None:
        self.directory = Path(directory) if directory is not None else None
        self._lock = threading.Lock()
        if self.directory is None:
            self._conn = sqlite3.connect(":memory:", check_same_thread=False,
                                         isolation_level=None)
        else:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            keep_private(self.directory, 0o700)
            path = self.directory / "notebook.sqlite"
            make_absent(path, 0o600)
            keep_private(path, 0o600)
            self._conn = sqlite3.connect(str(path), timeout=30, check_same_thread=False,
                                         isolation_level=None)
            self._conn.execute("PRAGMA journal_mode = WAL")
            for side in ("-wal", "-shm"):
                extra = path.with_name(path.name + side)
                if extra.exists():
                    keep_private(extra, 0o600)
        self._conn.row_factory = sqlite3.Row
        _schemas.apply(self._conn, _NOTEBOOK)

    @classmethod
    def for_backend(cls, backend: Any) -> "NotebookStore":
        """``PLX_NOTEBOOK_DIR``, else ``<state>/notebook``, else the app's data directory's
        ``notebook``, else memory."""
        override = os.environ.get("PLX_NOTEBOOK_DIR")
        state = getattr(backend, "state_dir", None)
        data = getattr(backend, "data_dir", None)
        directory = (Path(override) if override else Path(state) / "notebook" if state
                     else Path(data) / "notebook" if data else None)
        return cls(directory)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- writes --

    def add(self, *, text: str, source: str, author: str, author_name: Optional[str] = None,
            run: Optional[str] = None, evidence: Sequence[Mapping[str, Any]] = (),
            handles: Sequence[str] = (), markings: Optional[Sequence[str]] = (),
            status: str = "candidate", seed_key: Optional[str] = None,
            feedback_id: Optional[str] = None, confirmed_by: Optional[str] = None,
            confirmed_at: Optional[str] = None, at: Optional[str] = None,
            about: Optional[str] = None, supported_at: Optional[str] = None,
            nid: Optional[str] = None) -> dict[str, Any]:
        if status not in STATUSES or source not in SOURCES:
            raise ValueError("notebook_status_or_source_unknown")
        if source == "activity" and not about:
            raise ValueError("notebook_activity_note_needs_its_person")
        if nid is not None and not str(nid).startswith(NOTE_PREFIX):
            raise ValueError("notebook_note_id_invalid")
        nid = nid or NOTE_PREFIX + secrets.token_hex(6)
        now = _now()
        row = {"id": nid, "at": at or now, "text": text, "status": status, "source": source,
               "author": author, "author_name": author_name, "run": run,
               "evidence": json.dumps(list(evidence), ensure_ascii=False, default=str),
               "handles": json.dumps(sorted(set(handles))),
               "markings": None if markings is None else json.dumps(sorted(set(markings))),
               "seed_key": seed_key, "feedback_id": feedback_id,
               "confirmed_by": confirmed_by, "confirmed_at": confirmed_at, "updated_at": now,
               "about": about.lower() if about else None, "supported_at": supported_at}
        with self._lock:
            self._conn.execute(f"INSERT INTO note ({', '.join(row)}) VALUES "
                               f"({', '.join('?' for _ in row)})", list(row.values()))
        return self.get(nid)

    def check(self, nid: str, *, kind: str, holds: bool, by: str, by_name: Optional[str] = None,
              run: Optional[str] = None, evidence: Sequence[Mapping[str, Any]] = (),
              said: Optional[str] = None, by_oid: Optional[str] = None) -> dict[str, Any]:
        """Record a person's (``kind`` person) or an Ask session's (``kind`` run) check of a
        note, and move its status: found not to hold, ``disputed``; found to hold by a person
        other than its writer, or by a session other than the one that wrote it (with that
        session's own evidence), ``confirmed``. A writer's own check is kept and changes
        nothing (the result's ``counted`` says so).

        A note about a person (``about``) is theirs to judge: only that person or their manager
        (``person.manager``; ``by_oid`` is the checker's object id) moves it, and a session's
        check is kept without moving it. The person saying it does not hold outranks it
        (``outranked_by``: their check), whatever its status was."""
        if kind not in ("person", "run"):
            raise ValueError("notebook_check_kind_unknown")
        note = self.get(nid)
        own = by == note["author"] if kind == "person" else (run is not None and run == note["run"])
        now = _now()
        status, confirmed_by = note["status"], note["confirmed_by"]
        outranked = note.get("outranked_by")
        about = note.get("about")
        oid = (by_oid or "").strip().lower() or None
        if about:
            subject = kind == "person" and oid is not None and oid == about
            manager = kind == "person" and oid is not None and oid == self.manager_of(about)
            counted = subject or manager
        else:
            subject = manager = False
            counted = not own
        if counted and not holds:
            status = "disputed"
            if subject:
                outranked = f"check:{now}"
        elif counted:
            status = "confirmed"
            confirmed_by = ((f"{by_name or 'the person'}, about themselves" if subject
                             else f"{by_name or 'their manager'}, their manager" if manager
                             else by_name or "a colleague") if kind == "person"
                            else "a second Ask session re-read the data")
            if subject:
                outranked = None
        with self._lock:
            self._conn.execute(
                "INSERT INTO note_check (note_id, at, kind, holds, by, by_name, run, evidence, "
                "said) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (nid, now, kind, 1 if holds else 0, by, by_name, run,
                 json.dumps(list(evidence), ensure_ascii=False, default=str), said))
            self._conn.execute(
                "UPDATE note SET status = ?, confirmed_by = ?, confirmed_at = ?, updated_at = ?, "
                "outranked_by = ? WHERE id = ?",
                (status, confirmed_by,
                 now if status == "confirmed" and counted else note["confirmed_at"],
                 now, outranked, nid))
        out = self.get(nid)
        out["counted"] = counted
        return out

    # -- the people map --

    def manager_of(self, about: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute("SELECT manager FROM person WHERE about = ?",
                                     (about.lower(),)).fetchone()
        return (row["manager"] or None) if row else None

    def person(self, about: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM person WHERE about = ?",
                                     (about.lower(),)).fetchone()
        return dict(row) if row else None

    def keep_person(self, about: str, *, name: Optional[str], manager: Optional[str],
                    read_through: Optional[str] = None) -> None:
        """The studied person's row: their name, manager (who may confirm their notes) and
        how far the job has read their activity (kept when not given)."""
        now = _now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO person (about, name, manager, read_through, updated_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT (about) DO UPDATE SET name = excluded.name, "
                "manager = excluded.manager, read_through = coalesce(excluded.read_through, "
                "person.read_through), updated_at = excluded.updated_at",
                (about.lower(), name, (manager or "").lower() or None, read_through, now))

    def about(self, about: str) -> list[dict[str, Any]]:
        """Every note about one person (faded and outranked ones too), newest first."""
        with self._lock:
            return [self._note(r) for r in self._conn.execute(
                "SELECT * FROM note WHERE about = ? ORDER BY at DESC, id",
                (about.lower(),)).fetchall()]

    def revise(self, nid: str, *, text: str, evidence: Sequence[Mapping[str, Any]],
               handles: Sequence[str], markings: Optional[Sequence[str]],
               supported_at: Optional[str]) -> dict[str, Any]:
        """The people map's update of its own note from newer activity: its text, evidence,
        markings and support date; a changed text is a candidate again (what was confirmed
        was the old words); unfaded. A note the person outranked is never revised."""
        note = self.get(nid)
        if note.get("outranked_by"):
            raise NoteRefused("the person corrected this note; it is not rewritten")
        status = note["status"] if text == note["text"] else "candidate"
        with self._lock:
            self._conn.execute(
                "UPDATE note SET text = ?, evidence = ?, handles = ?, markings = ?, status = ?, "
                "confirmed_by = ?, confirmed_at = ?, supported_at = ?, faded_at = NULL, "
                "updated_at = ? WHERE id = ?",
                (text, json.dumps(list(evidence), ensure_ascii=False, default=str),
                 json.dumps(sorted(set(handles))),
                 None if markings is None else json.dumps(sorted(set(markings))), status,
                 note["confirmed_by"] if status == note["status"] else None,
                 note["confirmed_at"] if status == note["status"] else None,
                 supported_at, _now(), nid))
        return self.get(nid)

    def support(self, nid: str, supported_at: Optional[str]) -> None:
        """Newer activity still shows what the note says: its support date moves, unfaded."""
        with self._lock:
            self._conn.execute("UPDATE note SET supported_at = max(coalesce(supported_at, ''), ?),"
                               " faded_at = NULL, updated_at = ? WHERE id = ?",
                               (supported_at or "", _now(), nid))

    def fade(self, nid: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE note SET faded_at = coalesce(faded_at, ?), updated_at = ? "
                               "WHERE id = ?", (_now(), _now(), nid))

    def fade_stale(self, about: str, before: str) -> list[str]:
        """Fade every activity note about ``about`` whose newest supporting activity is older
        than ``before`` (an ISO date): kept, marked faded, never deleted. Returns their ids."""
        with self._lock:
            ids = [r["id"] for r in self._conn.execute(
                "SELECT id FROM note WHERE about = ? AND source = 'activity' AND faded_at IS NULL "
                "AND coalesce(supported_at, '') < ?", (about.lower(), before)).fetchall()]
            now = _now()
            for nid in ids:
                self._conn.execute("UPDATE note SET faded_at = ?, updated_at = ? WHERE id = ?",
                                   (now, now, nid))
        return ids

    def correct(self, about: str, *, text: str, by: str, by_name: Optional[str],
                replaces: Sequence[str] = ()) -> dict[str, Any]:
        """A person's own correction about themselves: kept as their word (source ``person``,
        confirmed by them); every note it replaces is disputed and outranked by it."""
        note = self.add(text=text, source="person", author=by, author_name=by_name,
                        markings=[], status="confirmed", about=about,
                        confirmed_by=f"{by_name or 'the person'}, about themselves",
                        confirmed_at=_now(), supported_at=_now()[:10],
                        evidence=[{"kind": "correction_by_the_person", "at": _now()}])
        for nid in replaces:
            target = self.get(nid)
            if (target.get("about") or "") != about.lower():
                raise NoteRefused("a correction replaces only notes about the same person")
            with self._lock:
                self._conn.execute("UPDATE note SET status = 'disputed', outranked_by = ?, "
                                   "updated_at = ? WHERE id = ?", (note["id"], _now(), nid))
        return note

    def set_questions(self, about: str, questions: Sequence[Mapping[str, Any]]) -> None:
        """The questions a person's notes suggest, replacing the ones before (an id is the
        question's own digest, so an unchanged question keeps its tile and its answer)."""
        import hashlib
        now = _now()
        with self._lock:
            self._conn.execute("DELETE FROM person_question WHERE about = ?", (about.lower(),))
            for q in questions:
                text = str(q["question"]).strip()
                qid = "p_" + hashlib.sha256(f"{about.lower()}|{text}".encode()).hexdigest()[:12]
                self._conn.execute(
                    "INSERT OR REPLACE INTO person_question (id, about, question, why, notes, "
                    "handles, markings, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (qid, about.lower(), text, q.get("why"),
                     json.dumps(list(q.get("notes") or [])),
                     json.dumps(sorted(set(q.get("handles") or []))),
                     None if q.get("markings") is None
                     else json.dumps(sorted(set(q["markings"]))), now))

    def questions(self, about: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM person_question WHERE about = ? ORDER BY "
                                      "rowid", (about.lower(),)).fetchall()
        out = []
        for r in rows:
            q = dict(r)
            q["notes"] = json.loads(q["notes"] or "[]")
            q["handles"] = json.loads(q["handles"] or "[]")
            q["markings"] = None if q["markings"] is None else json.loads(q["markings"])
            out.append(q)
        return out

    def set_alerts(self, about: str, picks: Sequence[Mapping[str, Any]]) -> None:
        """The alert types a person's notes say are theirs (``event_type``, ``why``, the
        notes, handles and markings they rest on), replacing the ones before."""
        now = _now()
        with self._lock:
            self._conn.execute("DELETE FROM person_alert WHERE about = ?", (about.lower(),))
            for a in picks:
                self._conn.execute(
                    "INSERT OR REPLACE INTO person_alert (about, event_type, why, notes, "
                    "handles, markings, at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (about.lower(), str(a["event_type"]), a.get("why"),
                     json.dumps(list(a.get("notes") or [])),
                     json.dumps(sorted(set(a.get("handles") or []))),
                     None if a.get("markings") is None
                     else json.dumps(sorted(set(a["markings"]))), now))

    def alerts(self, about: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM person_alert WHERE about = ? ORDER BY "
                                      "rowid", (about.lower(),)).fetchall()
        out = []
        for r in rows:
            a = dict(r)
            a["notes"] = json.loads(a["notes"] or "[]")
            a["handles"] = json.loads(a["handles"] or "[]")
            a["markings"] = None if a["markings"] is None else json.loads(a["markings"])
            out.append(a)
        return out

    def seed(self, entries: Sequence[Mapping[str, Any]], author: str) -> dict[str, int]:
        """Seeded notes (``main`` seed), one per ``key``: a key already held is updated in
        place (its text, evidence, markings and status as the seed states them now)."""
        made = updated = 0
        for e in entries:
            key = str(e.get("key") or "").strip()
            text = str(e.get("text") or "").strip()
            status = str(e.get("status") or "")
            if not key or not text or status not in ("confirmed", "candidate", "unconfirmed"):
                raise ValueError(f"seed entry {key or '?'}: key, text and status "
                                 "confirmed|candidate|unconfirmed are needed")
            if "markings" not in e:
                raise ValueError(f"seed entry {key}: markings must be stated ([] for none)")
            fields = {"text": text, "status": status,
                      "evidence": json.dumps(list(e.get("evidence") or []), ensure_ascii=False),
                      "handles": json.dumps(sorted(set(e.get("handles") or []))),
                      "markings": None if e["markings"] is None
                      else json.dumps(sorted(set(e["markings"]))),
                      "confirmed_by": e.get("confirmed_by"),
                      "confirmed_at": e.get("confirmed_at"), "updated_at": _now()}
            with self._lock:
                held = self._conn.execute("SELECT id FROM note WHERE seed_key = ?",
                                          (key,)).fetchone()
                if held is not None:
                    self._conn.execute(
                        f"UPDATE note SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                        [*fields.values(), held["id"]])
                    updated += 1
                    continue
            self.add(text=text, source="seed", author=author, author_name=author,
                     evidence=e.get("evidence") or [], handles=e.get("handles") or [],
                     markings=e["markings"], status=status, seed_key=key,
                     confirmed_by=e.get("confirmed_by"), confirmed_at=e.get("confirmed_at"),
                     at=e.get("at"))
            made += 1
        return {"made": made, "updated": updated}

    # -- reads --

    def _note(self, row: sqlite3.Row) -> dict[str, Any]:
        out = dict(row)
        for name in ("evidence", "handles"):
            out[name] = json.loads(out.get(name) or "[]")
        out["markings"] = None if out["markings"] is None else json.loads(out["markings"])
        out["checks"] = [
            {**dict(c), "holds": bool(c["holds"]), "evidence": json.loads(c["evidence"] or "[]")}
            for c in self._conn.execute(
                "SELECT at, kind, holds, by, by_name, run, evidence, said FROM note_check "
                "WHERE note_id = ? ORDER BY at", (out["id"],))]
        return out

    def get(self, nid: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM note WHERE id = ?", (nid,)).fetchone()
            if row is None:
                raise RecordNotFound("note_not_found")
            return self._note(row)

    def all(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._note(r) for r in
                    self._conn.execute("SELECT * FROM note ORDER BY at DESC, id").fetchall()]


_STORES: dict[int, NotebookStore] = {}
_STORES_LOCK = threading.Lock()


def store_for(backend: Any) -> NotebookStore:
    """The company's one notebook for this backend (its ``notebook_store`` when it holds
    one: a test's; else made once from its state, ``NotebookStore.for_backend``)."""
    own = getattr(backend, "notebook_store", None)
    if isinstance(own, NotebookStore):
        return own
    with _STORES_LOCK:
        if id(backend) not in _STORES:
            _STORES[id(backend)] = NotebookStore.for_backend(backend)
        return _STORES[id(backend)]


# ---- who reads what -------------------------------------------------------------------------

class Reading:
    """The notes one reader may read: every note for the owner; else those whose markings the
    reader holds and every cited record of which the read policy lets them open (decided once
    for all the notes' handles)."""

    def __init__(self, backend: Any, reader: Any, notes: Sequence[Mapping[str, Any]]) -> None:
        self.reader = reader
        self.guard = fb.exclusion()
        self.whole = fb.owner_open(getattr(reader, "session", None))
        self.held: Optional[frozenset[str]] = None
        self.decided: dict[str, Any] = {}
        if not self.whole:
            handles = sorted({h for n in notes for h in n.get("handles") or ()})
            self.held, self.decided = fb._grant(backend, reader, handles)

    def may_read(self, note: Mapping[str, Any]) -> bool:
        if self.whole:
            return True
        marks = note.get("markings")
        if marks is None:   # unknown: as every marking
            marks = list(fb.SENSITIVE)
        if marks and (self.held is None or not set(marks) <= set(self.held)):
            return False
        return all(self.decided.get(h, {"reason": "undecided"}) is None
                   for h in note.get("handles") or ())

    def shown(self, note: Mapping[str, Any], read_only: bool = False,
              store: Optional["NotebookStore"] = None) -> dict[str, Any]:
        """The note as this reader reads it: its text and evidence cleaned through the people
        exclusion as it is now, who wrote it, and whether they may confirm it. A note about a
        person says who, whether it faded or was outranked by their correction, and may be
        checked only by that person or their manager (``store`` reads who that is)."""
        key = getattr(self.reader, "key", None)
        evidence = _cleaned(note.get("evidence") or [], self.guard)
        about = note.get("about")
        if about:
            oid = reader_oid(self.reader)
            judge = oid is not None and (oid == about or (
                store is not None and oid == store.manager_of(about)))
            can_check = not read_only and judge
        else:
            can_check = (not read_only and note.get("author") != key
                         and note["status"] != "confirmed")
        out = {"id": note["id"], "text": fb.clean(note["text"], self.guard, 10 ** 9) or "",
               "status": note["status"], "source": note["source"], "at": note["at"],
               "by": note.get("author_name") or fb.COLLEAGUE,
               "confirmed_by": note.get("confirmed_by"),
               "confirmed_at": note.get("confirmed_at"), "evidence": evidence,
               "checks": [{"at": c["at"], "kind": c["kind"], "holds": c["holds"],
                           "by": c.get("by_name") or (fb.COLLEAGUE if c["kind"] == "person"
                                                      else "an Ask session"),
                           "said": fb.clean(c.get("said"), self.guard, 10 ** 9)}
                          for c in note.get("checks") or ()],
               "yours": note.get("author") == key,
               "can_check": can_check}
        if about:
            out.update(about=about, about_name=(store.person(about) or {}).get("name")
                       if store is not None else None,
                       supported_at=note.get("supported_at"), faded=bool(note.get("faded_at")),
                       outranked=bool(note.get("outranked_by")))
        return out


def reader_oid(reader: Any) -> Optional[str]:
    """The signed-in person's object id (None for a session that names nobody)."""
    oid = str(getattr(getattr(reader, "session", None), "subject_oid", None) or "").strip()
    return oid.lower() or None


def _rank(note: Mapping[str, Any]) -> int:
    """How much a note weighs as it is read: the person's own word, then confirmed, then
    candidates; disputed, outranked and faded ones last (kept and shown, never dropped)."""
    if note.get("outranked_by") or note["status"] == "disputed":
        return 4
    if note.get("faded_at"):
        return 3
    if note["source"] == "person":
        return 0
    return 1 if note["status"] == "confirmed" else 2


def _cleaned(value: Any, guard: Any) -> Any:
    """Every text in ``value`` (evidence: lists and objects of texts) through the exclusion."""
    if isinstance(value, str):
        return fb.clean(value, guard, len(value) or 1) or ""
    if isinstance(value, list):
        return [_cleaned(v, guard) for v in value]
    if isinstance(value, Mapping):
        return {k: _cleaned(v, guard) for k, v in value.items()}
    return value


def read_only(reader: Any) -> bool:
    """A session that is not the person's own (viewing as someone, the Ask canary): it reads
    notes and writes none."""
    session = getattr(reader, "session", None)
    return bool(getattr(session, "view_as", False) or getattr(session, "canary", False))


def matching(notes: Sequence[Mapping[str, Any]], query: Optional[str],
             store: Optional["NotebookStore"] = None) -> list[Mapping[str, Any]]:
    """Every note any word of ``query`` appears in (its text, its evidence or the name of the
    person it is about), most words first, then newest; no query: every note. Nothing is left
    out for its rank."""
    words = [w for w in (query or "").casefold().split() if w]
    if not words:
        return list(notes)
    scored = []
    names: dict[str, str] = {}
    for i, n in enumerate(notes):
        about = n.get("about")
        if about and store is not None and about not in names:
            names[about] = (store.person(about) or {}).get("name") or ""
        hay = (n["text"] + " " + json.dumps(n.get("evidence") or [], ensure_ascii=False)
               + " " + names.get(about or "", "")).casefold()
        hits = sum(1 for w in words if w in hay)
        if hits:
            scored.append((-hits, i, n))
    return [n for _, _, n in sorted(scored, key=lambda t: (t[0], t[1]))]


def readable(backend: Any, reader: Any, query: Optional[str] = None) -> list[dict[str, Any]]:
    """The notes ``reader`` may read that match ``query``, as they read them."""
    store = store_for(backend)
    notes = store.all()
    reading = Reading(backend, reader, notes)
    return [reading.shown(n, read_only(reader), store) for n in matching(
        [n for n in notes if reading.may_read(n)], query, store)]


def readable_note(backend: Any, reader: Any, nid: str) -> dict[str, Any]:
    """One note as ``reader`` reads it; a note they may not read is not found."""
    store = store_for(backend)
    note = store.get(nid)
    reading = Reading(backend, reader, [note])
    if not reading.may_read(note):
        raise RecordNotFound("note_not_found")
    return reading.shown(note, read_only(reader), store)


def about_person(backend: Any, reader: Any, about: str) -> dict[str, Any]:
    """The notes about one person as ``reader`` may read them (the notebook's rules: the
    owner reads all; anyone else the notes whose markings they hold and whose cited records
    they may open, the person themselves included), heaviest first, with how many they may
    not read (counted, never silently dropped), and the questions those notes suggest that
    the reader may read (a question is as readable as every note it comes from)."""
    store = store_for(backend)
    about = about.strip().lower()
    notes = store.about(about)
    questions = store.questions(about)
    picks = store.alerts(about)
    reading = Reading(backend, reader, notes + [
        {"handles": q["handles"]} for q in [*questions, *picks]])
    seen = [n for n in notes if reading.may_read(n)]
    seen.sort(key=lambda n: (n.get("supported_at") or "", n["at"]), reverse=True)
    seen.sort(key=_rank)
    seen_ids = {n["id"] for n in seen}
    asks = [{"id": q["id"], "question": q["question"], "why": q.get("why")}
            for q in questions
            if all(i in seen_ids for i in q["notes"])
            and reading.may_read({"markings": q["markings"], "handles": q["handles"]})]
    # the alert types picked from these notes, read as the questions are: a reason is as
    # readable as every note it rests on, and a faded or disputed note supports none
    live = {n["id"] for n in seen if not n.get("faded_at") and not n.get("outranked_by")
            and n["status"] != "disputed"}
    alerts = [{"event_type": a["event_type"], "why": a.get("why")} for a in picks
              if a["notes"] and all(i in live for i in a["notes"])
              and reading.may_read({"markings": a["markings"], "handles": a["handles"]})]
    person = store.person(about) or {}
    return {"about": about, "name": person.get("name"),
            "read_through": person.get("read_through"),
            "notes": [reading.shown(n, read_only(reader), store) for n in seen],
            "hidden": len(notes) - len(seen), "questions": asks, "alerts": alerts}


# ---- writing -------------------------------------------------------------------------------

def _clean_text(text: Any, guard: Any) -> str:
    """The note's text as kept, or refused: empty, longer than ``MAX_TEXT``, or holding
    anything the cleaning withholds (an excluded person, a secret-looking string)."""
    if not isinstance(text, str) or not text.strip():
        raise NoteRefused("a note needs its text")
    text = text.strip()
    if len(text) > MAX_TEXT:
        raise NoteRefused(f"a note is a short fact: {len(text)} characters, at most {MAX_TEXT}")
    if fb.clean(text, guard, MAX_TEXT) != text:
        raise NoteRefused("the text names an excluded person or holds a secret-looking string; "
                          "nothing was kept")
    return text


def _evidence(items: Any, seen: Sequence[Mapping[str, Any]], guard: Any
              ) -> tuple[list[dict[str, Any]], list[str]]:
    """Each piece of evidence the session names, resolved from its own reads: ``sql://<id>``
    (a ``plx.sql`` result it got: its statement, the views it read, its row count) or a
    record handle a read of the session returned. Anything else refuses the call with each
    one named, never dropped."""
    from . import ask_refs
    if not isinstance(items, list) or not items:
        raise NoteRefused("evidence is needed: the sql://<id> results or record handles of "
                          "this session's reads that show it")
    results = ask_refs.results(seen)
    # a handle counts when a read returned it as a value (a JSON string of its own)
    said = "\n".join(json.dumps(ask_refs._parsed(e.get("result")), ensure_ascii=False,
                                default=str)
                     for e in seen if e.get("type") == "tool_call" and not e.get("is_error"))
    out: list[dict[str, Any]] = []
    handles: list[str] = []
    bad: list[str] = []
    for item in items:
        ref = str(item).strip() if isinstance(item, (str, int)) else ""
        cited = _SQL_CITE.match(ref)
        if ref.startswith(SQL_PREFIX) or cited:
            # the result as the answer cites it: its id or a prefix the session's results
            # share with no other, bare or in {{...}}, with a row (#row=N, [key=value]) or a
            # column after it
            rid = cited.group("rid") if cited else ""
            hits = [r for k, r in results.items() if k.startswith(rid)] if rid else []
            if len(hits) != 1 or not hits[0].sql:
                bad.append(f"{ref}: no single plx.sql result of this session with its statement")
                continue
            r = hits[0]
            out.append({"kind": "sql", "result": r.rid, "query": r.sql,
                        "views": sorted(r.view_columns or ()), "rows": r.total,
                        "partial": r.partial, "at": _now()})
        elif ref and json.dumps(ref, ensure_ascii=False) in said:
            handle = fb.clean_handle(ref, guard)
            if handle is None:
                bad.append(f"{ref}: cites an excluded person's mail or chat")
                continue
            out.append({"kind": "record", "handle": handle, "at": _now()})
            handles.append(handle)
        else:
            bad.append(f"{ref or item!r}: not a result or record this session read")
    if bad:
        raise NoteRefused("evidence that does not resolve: " + "; ".join(bad))
    return out, handles


def tool(backend: Any, reader: Any) -> Any:
    """``plx.notes`` bound to one reader and one Ask session (``run``: made per session, so
    another session's check is an independent one)."""
    from operating.agent_session import LocalTool
    run = "run-" + secrets.token_hex(8)

    def call(args: Mapping[str, Any], seen: Sequence[Mapping[str, Any]] = ()) -> Any:
        action = str((args or {}).get("action") or "read")
        try:
            if action == "read":
                notes = readable(backend, reader, args.get("query"))
                return {"notes": notes, "count": len(notes)}
            if read_only(reader):
                return {"ok": False, "error": "read_only_session",
                        "message": "this session reads the notebook and writes nothing in "
                                   "the person's name"}
            guard = fb.exclusion()
            evidence, handles = _evidence(args.get("evidence"), seen, guard)
            store = store_for(backend)
            if action == "add":
                text = _clean_text(args.get("text"), guard)
                who = fb._who(reader, guard)
                note = store.add(text=text, source="ask", author=reader.key,
                                 author_name=who["reader_name"], run=run, evidence=evidence,
                                 handles=handles,
                                 markings=fb.served_markings(backend, reader))
                return {"ok": True, "note": Reading(backend, reader, [note]).shown(note),
                        "message": "kept as a candidate until a person agrees or another "
                                   "session re-verifies it"}
            if action == "check":
                nid = str(args.get("id") or "")
                readable_note(backend, reader, nid)   # a note they may not read: not found
                holds = args.get("holds")
                if not isinstance(holds, bool):
                    raise NoteRefused("holds: true or false, as your reads found")
                who = fb._who(reader, guard)
                note = store.check(nid, kind="run", holds=holds, by=reader.key,
                                   by_name=who["reader_name"], run=run, evidence=evidence,
                                   said=fb.clean(args.get("said"), guard, MAX_TEXT))
                shown = Reading(backend, reader, [note]).shown(note)
                return {"ok": True, "note": shown, "counted": note["counted"],
                        "message": ("recorded" if note["counted"] else
                                    "recorded; this session wrote the note, so only a person "
                                    "or another session can confirm it")}
            return {"ok": False, "error": "unknown_action",
                    "message": "action: read, add or check"}
        except NoteRefused as refused:
            return {"ok": False, "error": "refused", "message": str(refused)}
        except RecordNotFound:
            return {"ok": False, "error": "not_found", "message": "no such note for this reader"}

    return LocalTool(spec=SPEC, call=call, sees_results=True)


SPEC = {
    "name": TOOL,
    "description": (
        "The company's data notebook: short, dated facts people and earlier sessions learned "
        "about the data and its systems, each with its evidence and status (candidate, "
        "confirmed, unconfirmed, disputed). action read {query}: every note whose words match "
        "(no query: all). action add {text, evidence}: keep something you established this "
        "session that a later reader of the data would want to know; evidence lists the "
        "sql://<id> results or record handles of this session's reads that show it; it is a "
        "candidate until a person agrees or another session re-verifies it. action check "
        "{id, holds, evidence, said}: you re-read the data behind a note; holds true or false "
        "as your own reads found."),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["action"],
        "properties": {
            "action": {"type": "string", "enum": ["read", "add", "check"]},
            "query": {"type": "string"}, "text": {"type": "string"},
            "id": {"type": "string"}, "holds": {"type": "boolean"},
            "said": {"type": "string"},
            "evidence": {"type": "array", "items": {"type": "string"}}}},
    "annotations": {"readOnlyHint": False, "destructiveHint": False},
}


def from_correction(backend: Any, reader: Any, entry: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """A candidate note from a person's correction of an answer (an answer rated down with
    what was wrong or the right answer, ``feedback.record_answer``'s entry, already cleaned):
    their words, the question, the claims they flagged with their citations, and the
    markings the answer was served under. None when the entry corrects nothing (no right
    answer and no note) or is not the person's own (viewing as someone)."""
    if entry.get("kind") != "answer" or entry.get("rating") != -1 or read_only(reader):
        return None
    right, note = entry.get("expected"), entry.get("note")
    if not right and not note:
        return None
    context = entry.get("context") or {}
    flagged = set(context.get("flagged") or ())
    claims = [c for c in context.get("claims") or () if c.get("i") in flagged]
    handles = sorted({c2["handle"] for c in claims for c2 in c.get("citations") or ()
                      if c2.get("handle")})
    question = entry.get("question") or ""
    text = (f"Corrected answer to “{question}”: "
            + "; ".join(p for p in (right and f"the right answer is {right}", note) if p))
    evidence = [{"kind": "correction", "feedback_id": entry.get("id"), "question": question,
                 "right_answer": right, "note": note,
                 "flagged_claims": [c.get("text") for c in claims], "at": entry.get("at")}]
    return store_for(backend).add(
        text=text, source="correction", author=reader.key,
        author_name=entry.get("reader_name"), evidence=evidence, handles=handles,
        markings=context.get("markings"), feedback_id=entry.get("id"))


# ---- what the answer shows -----------------------------------------------------------------

def _is_notes(event: Mapping[str, Any]) -> bool:
    name = str(event.get("name") or "").split("__")[-1].replace(".", "_")
    return event.get("type") == "tool_call" and not event.get("is_error") and name == "plx_notes"


def shown(events: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The notes an Ask session read, added or checked (as its reader read them), once each in
    the order first used, with how it used them: what the answer's working shows."""
    from .ask_refs import _parsed
    out: dict[str, dict[str, Any]] = {}
    for event in events:
        if not _is_notes(event):
            continue
        got = _parsed(event.get("result"))
        if not isinstance(got, Mapping):
            continue
        args = event.get("arguments") or {}
        action = str(args.get("action") or "read") if isinstance(args, Mapping) else "read"
        used = {"read": "read", "add": "added", "check": "checked"}.get(action, "read")
        notes = got.get("notes") if isinstance(got.get("notes"), list) else \
            [got["note"]] if isinstance(got.get("note"), Mapping) else []
        for n in notes:
            if not isinstance(n, Mapping) or not isinstance(n.get("id"), str):
                continue
            if n.get("status") not in STATUSES:
                continue
            item = out.setdefault(n["id"], {"id": n["id"], "used": used})
            item.update(text=str(n.get("text") or ""), status=str(n.get("status") or ""),
                        can_check=bool(n.get("can_check")))
            if used != "read":
                item["used"] = used
    return list(out.values())


def closed(backend: Any, reader: Any, answer: Mapping[str, Any]) -> bool:
    """Whether a kept answer used a notebook note (``extras.notes``) that ``reader`` may not
    read now (or that no longer exists): its turn is then withheld from them when reopened or
    shared, as for any closed source. No note used: False."""
    extras = answer.get("extras") if isinstance(answer, Mapping) else None
    used = [n.get("id") for n in (extras or {}).get("notes") or () if isinstance(n, Mapping)] \
        if isinstance(extras, Mapping) else []
    if not used:
        return False
    store = store_for(backend)
    notes = []
    for nid in used:
        try:
            notes.append(store.get(str(nid)))
        except RecordNotFound:
            return True
    reading = Reading(backend, reader, notes)
    return not all(reading.may_read(n) for n in notes)


# ---- command line -------------------------------------------------------------------------

def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m operator_api.notebook")
    sub = parser.add_subparsers(dest="cmd", required=True)
    seed = sub.add_parser("seed", help="load seeded notes (idempotent by key)")
    seed.add_argument("--state-dir", required=True)
    seed.add_argument("--file", required=True)
    seed.add_argument("--author", default="seeded from earlier findings")
    listing = sub.add_parser("list", help="every note, as JSON lines")
    listing.add_argument("--state-dir", required=True)
    args = parser.parse_args(argv)
    store = NotebookStore(Path(args.state_dir) / "notebook")
    try:
        if args.cmd == "seed":
            entries = json.loads(Path(args.file).read_text(encoding="utf-8"))
            print(json.dumps(store.seed(entries, args.author)))
        else:
            for note in store.all():
                print(json.dumps(note, ensure_ascii=False))
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
