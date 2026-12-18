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
sees all. The people exclusion applies as it does to feedback: a note citing an excluded
person's mail or chat is never written (their own data); a note whose text merely names one
is kept like any other, and secret-looking strings are cleaned
again on every read.
A viewing-as or canary session reads and writes nothing in anyone's name: it only reads.

**Sealed at rest** (security plan v4, record door; ``PLX_RECORD_SEAL``, off by default): with it
on, a note's text and its kept versions are written sealed under the company-notes label
(``record_door.policy.company_label``: the door opens them for a signed-in staff role); every
read opens a list's texts in one door call (``_notes``). The markings and citation rules above
are applied after opening, as before. A text not opened reads as ``""`` with ``not_opened``.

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
# Markings no read policy grants (``ontology.store_ddl.MARKINGS`` holds none of them): a note
# carrying one is read only by the owner's full-read session (``Reading.may_read``: a marking
# the reader does not hold hides the note). ``access_admin``: who may use which system (the
# owner's access summary); ``credentials``: sign-in and key state (MFA, keys, passwords).
OWNER_ONLY = ("access_admin", "credentials")
# what a re-run of a note's stored check found (``operator_api.notebook_recheck``)
CHECK_STATES = ("holds", "contradicted", "unrunnable")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _days(since: str, now: str) -> float:
    def parse(v: str) -> datetime:
        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    return (parse(now) - parse(since)).total_seconds() / 86400.0



SEAL_TABLE = "notebook.note"


def _is_sealed(value: Any) -> bool:
    from operating.record_door import sealed
    return sealed.is_sealed(value)


def _sealed_text(row_key: str, column: str, text: Any) -> Any:
    """A note's text as stored (sealed when ``PLX_RECORD_SEAL`` is on)."""
    from operating.record_door.context import seal_value
    from operating.record_door.policy import company_label
    return seal_value(SEAL_TABLE, column, row_key, company_label("notebook"), text)


def _opened(rows: list[dict[str, Any]], where: Any) -> list[dict[str, Any]]:
    """``rows`` with their sealed ``text`` opened (one door call for all); ``where(row)`` is
    (row key, column). A text not opened: ``""`` and ``not_opened`` (why)."""
    if not any(_is_sealed(r.get("text")) for r in rows):
        return rows
    from operating.record_door.context import NotOpened, open_values
    from operating.record_door.policy import company_label
    out = [dict(r) for r in rows]
    by_column: dict[str, list[int]] = {}
    for i, r in enumerate(out):
        by_column.setdefault(where(r)[1], []).append(i)
    for column, idx in by_column.items():
        got = open_values(SEAL_TABLE, column, [(where(out[i])[0], company_label("notebook"),
                                                out[i].get("text")) for i in idx],
                          purpose="notebook")
        for i, value in zip(idx, got):
            if isinstance(value, NotOpened):
                out[i]["text"], out[i]["not_opened"] = "", value.why
            else:
                out[i]["text"] = value
    return out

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
        if about and markings is not None and set(markings) & set(OWNER_ONLY):
            # the readers of notes about a person (the alert judge, the Autopilot pass, the
            # people map) read them for that person without the read policy's markings
            raise ValueError("notebook_owner_only_note_is_about_the_org")
        if nid is not None and not str(nid).startswith(NOTE_PREFIX):
            raise ValueError("notebook_note_id_invalid")
        nid = nid or NOTE_PREFIX + secrets.token_hex(6)
        now = _now()
        row = {"id": nid, "at": at or now, "text": _sealed_text(nid, "text", text),
               "status": status, "source": source,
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
        # an Ask note's writer is the session that read the data, not the person it ran for:
        # that person checking it against the data is a second, independent read and counts
        # (owner 12-17: the owner verifies and approves the Ask candidates himself)
        own = (by == note["author"] and note["source"] != "ask") if kind == "person" else (
            run is not None and run == note["run"])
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
            return self._notes(self._conn.execute(
                "SELECT * FROM note WHERE about = ? ORDER BY at DESC, id",
                (about.lower(),)).fetchall())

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
                (_sealed_text(nid, "text", text), json.dumps(list(evidence), ensure_ascii=False, default=str),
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

    # -- facts that keep themselves honest (``operator_api.notebook_recheck``) --

    def record_recheck(self, nid: str, *, state: str, found: Optional[str],
                       error: Optional[str], by: str, grace_days: float,
                       at: Optional[str] = None) -> dict[str, Any]:
        """One re-run of a note's stored check: kept in ``note_recheck`` and set on the note.
        ``holds`` clears a contradiction; ``contradicted`` dates it (``contradicted_since``,
        its first re-run that did not hold) and retires the note once it has not held for
        ``grace_days`` (kept, marked retired with why, never deleted); ``unrunnable`` (the
        check could not run or did not answer in its shape) changes neither: the note says
        it could not be re-checked and why. A retired note is not re-checked."""
        if state not in CHECK_STATES:
            raise ValueError("notebook_check_state_unknown")
        note = self.get(nid)
        if note.get("retired_at"):
            raise NoteRefused("a retired note is kept as history and not re-checked")
        now = at or _now()
        since = note.get("contradicted_since")
        found_now = note.get("check_found") if found is None else found
        retired = None
        if state == "holds":
            since = None
        elif state == "contradicted":
            since = since or now
            if _days(since, now) >= grace_days:
                retired = (f"its evidence has not held since {since.split('T')[0]} "
                           f"(grace {grace_days:g} days); last found: {found_now}")
        with self._lock:
            self._conn.execute("INSERT INTO note_recheck (note_id, at, state, found, error, by) "
                               "VALUES (?, ?, ?, ?, ?, ?)", (nid, now, state, found, error, by))
            self._state(nid, check_state=state, checked_at=now, check_found=found_now,
                        contradicted_since=since)
            if retired:
                self._state(nid, retired_at=now, retired_by="the nightly re-check",
                            retired_why=retired)
            self._conn.execute("UPDATE note SET updated_at = ? WHERE id = ?", (now, nid))
        return self.get(nid)

    _STATE = ("check_state", "checked_at", "check_found", "contradicted_since", "retired_at",
              "retired_by", "retired_why")

    def _state(self, nid: str, **values: Any) -> None:
        """Set some of a note's re-check and retirement state (``note_state``); the caller
        holds the lock."""
        cols = list(values)
        self._conn.execute(
            f"INSERT INTO note_state (note_id, {', '.join(cols)}) VALUES "
            f"(?, {', '.join('?' for _ in cols)}) ON CONFLICT (note_id) DO UPDATE SET "
            + ", ".join(f"{c} = excluded.{c}" for c in cols), [nid, *values.values()])

    def widen_markings(self, nid: str, needed: Any) -> bool:
        """Add the markings ``needed`` to a note's (never narrowed; a note whose markings
        are unknown already reads as every marking). True when it changed."""
        with self._lock:
            row = self._conn.execute("SELECT markings FROM note WHERE id = ?", (nid,)).fetchone()
            if row is None or row["markings"] is None:
                return False
            have = set(json.loads(row["markings"]))
            if set(needed) <= have:
                return False
            self._conn.execute("UPDATE note SET markings = ?, updated_at = ? WHERE id = ?",
                               (json.dumps(sorted(have | set(needed))), _now(), nid))
            return True

    def retire(self, nid: str, *, by: str, by_name: Optional[str], why: str,
               evidence: Sequence[Mapping[str, Any]] = (),
               release_key: bool = False) -> dict[str, Any]:
        """Retire a note from what a session or person found (``why`` and its evidence kept
        as a version row): it stays in the notebook, shown as retired, never deleted.
        ``release_key``: a seeded note's key is freed (suffixed with when it retired), so a
        later version of its source that says the same again is a new, current note."""
        note = self.get(nid)
        if note.get("retired_at"):
            raise NoteRefused("this note is already retired")
        now = _now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO note_version (note_id, at, text, evidence, by, by_name, why) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (nid, now, _sealed_text(f"{nid}|{now}", "version", note["text"]),
                 json.dumps(list(evidence), ensure_ascii=False,
                                                    default=str), by, by_name,
                 "retired: " + why))
            self._state(nid, retired_at=now, retired_by=by_name or by, retired_why=why)
            self._conn.execute("UPDATE note SET updated_at = ? WHERE id = ?", (now, nid))
            if release_key:
                self._conn.execute("UPDATE note SET seed_key = seed_key || ? WHERE id = ? "
                                   "AND seed_key IS NOT NULL", (f"~retired@{now}", nid))
        return self.get(nid)

    def revise_fact(self, nid: str, *, text: str, evidence: Sequence[Mapping[str, Any]],
                    by: str, by_name: Optional[str], why: str,
                    handles: Sequence[str] = (), markings: Optional[Sequence[str]] = ()
                    ) -> dict[str, Any]:
        """A new text and evidence for a fact from what a session found; the earlier text and
        evidence are kept (``note_version``). The revised fact is a candidate again, its
        re-check state starts over and a retired fact is current again. A note about a person
        is theirs (the people map and their own correction revise it), never this path."""
        note = self.get(nid)
        if note.get("about"):
            raise NoteRefused("a note about a person is revised by the people map or the "
                              "person, not by a session")
        now = _now()
        marks = note.get("markings")
        merged = None if marks is None or markings is None else sorted(set(marks) | set(markings))
        with self._lock:
            self._conn.execute(
                "INSERT INTO note_version (note_id, at, text, evidence, by, by_name, why) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (nid, now, _sealed_text(f"{nid}|{now}", "version", note["text"]),
                 json.dumps(note.get("evidence") or [],
                                                    ensure_ascii=False, default=str),
                 by, by_name, why))
            self._conn.execute(
                "UPDATE note SET text = ?, evidence = ?, handles = ?, markings = ?, "
                "status = 'candidate', confirmed_by = NULL, confirmed_at = NULL, "
                "updated_at = ? WHERE id = ?",
                (_sealed_text(nid, "text", text), json.dumps(list(evidence), ensure_ascii=False, default=str),
                 json.dumps(sorted(set(note.get("handles") or ()) | set(handles))),
                 None if merged is None else json.dumps(merged), now, nid))
            self._conn.execute("DELETE FROM note_state WHERE note_id = ?", (nid,))
        return self.get(nid)

    def strengthen(self, nid: str, *, evidence: Sequence[Mapping[str, Any]],
                   handles: Sequence[str], markings: Optional[Sequence[str]], by: str,
                   by_name: Optional[str], run: Optional[str]) -> dict[str, Any]:
        """A session found what a fact says again: its evidence is added to the fact's (a
        check it brings is kept when the fact has none; never a second one), the fact
        carries the markings and handles of both, and the session's agreement is recorded
        as a check (a session other than the writer's confirms it, ``check``)."""
        from . import notebook_recheck as rc
        note = self.get(nid)
        had_check = rc.check_of(note) is not None
        added = [e for e in evidence
                 if not (had_check and isinstance(e, Mapping) and e.get("kind") == rc.CHECK_KIND)]
        marks = note.get("markings")
        merged = None if marks is None or markings is None else sorted(set(marks) | set(markings))
        with self._lock:
            self._conn.execute(
                "UPDATE note SET evidence = ?, handles = ?, markings = ?, updated_at = ? "
                "WHERE id = ?",
                (json.dumps([*(note.get("evidence") or []), *added], ensure_ascii=False,
                            default=str),
                 json.dumps(sorted(set(note.get("handles") or ()) | set(handles))),
                 None if merged is None else json.dumps(merged), _now(), nid))
        return self.check(nid, kind="run", holds=True, by=by, by_name=by_name, run=run,
                          evidence=list(evidence), said="found again by another read")

    def contradict(self, nid: str, *, by_note: str, found: Optional[str], by: str
                   ) -> dict[str, Any]:
        """``nid`` no longer holds on the data: a newer fact (``by_note``) whose check holds
        now says otherwise. Marked contradicted from now (history kept, retired after the
        grace period like any contradicted fact)."""
        from . import notebook_recheck as rc
        return self.record_recheck(nid, state="contradicted",
                                   found=f"contradicted by {by_note}: {found or ''}".strip(),
                                   error=None, by=by, grace_days=rc.grace_days())

    def recheck_count(self, nid: str) -> int:
        with self._lock:
            return self._conn.execute("SELECT count(*) FROM note_recheck WHERE note_id = ?",
                                      (nid,)).fetchone()[0]

    def versions(self, nid: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = [{**dict(r), "evidence": json.loads(r["evidence"] or "[]")}
                    for r in self._conn.execute(
                        "SELECT at, text, evidence, by, by_name, why FROM note_version "
                        "WHERE note_id = ? ORDER BY at, rowid", (nid,)).fetchall()]
        return _opened(rows, lambda r: (f"{nid}|{r['at']}", "version"))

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
            fields = {"text": text, "status": status,   # sealed below, once its id is known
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
                    fields["text"] = _sealed_text(held["id"], "text", text)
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

    def seeded(self, prefix: str) -> list[dict[str, Any]]:
        """Every seeded note whose key starts with ``prefix`` (retired ones too), oldest
        first: what one loader wrote (``operator_api.org_document``)."""
        with self._lock:
            return self._notes(self._conn.execute(
                "SELECT * FROM note WHERE substr(seed_key, 1, ?) = ? ORDER BY at, id",
                (len(prefix), prefix)).fetchall())

    def restate(self, nid: str, *, evidence: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        """A newer version of a seeded note's source says the same words: its evidence is
        the newer version's; its status, checks and corrections are left as they are."""
        with self._lock:
            self._conn.execute("UPDATE note SET evidence = ?, updated_at = ? WHERE id = ?",
                               (json.dumps(list(evidence), ensure_ascii=False, default=str),
                                _now(), nid))
        return self.get(nid)

    # -- reads --

    def _notes(self, rows: Sequence[Any]) -> list[dict[str, Any]]:
        """Several notes, their sealed texts opened in one door call."""
        opened = _opened([dict(r) for r in rows], lambda r: (r["id"], "text"))
        return [self._note(r) for r in opened]

    def _note(self, row: Any) -> dict[str, Any]:
        out = dict(row)
        if _is_sealed(out.get("text")):
            out = _opened([out], lambda r: (r["id"], "text"))[0]
        for name in ("evidence", "handles"):
            out[name] = json.loads(out.get(name) or "[]")
        out["markings"] = None if out["markings"] is None else json.loads(out["markings"])
        out["checks"] = [
            {**dict(c), "holds": bool(c["holds"]), "evidence": json.loads(c["evidence"] or "[]")}
            for c in self._conn.execute(
                "SELECT at, kind, holds, by, by_name, run, evidence, said FROM note_check "
                "WHERE note_id = ? ORDER BY at", (out["id"],))]
        state = self._conn.execute("SELECT * FROM note_state WHERE note_id = ?",
                                   (out["id"],)).fetchone()
        for col in self._STATE:
            out[col] = state[col] if state is not None else None
        last = self._conn.execute(
            "SELECT at, state, found, error, by FROM note_recheck WHERE note_id = ? "
            "ORDER BY at DESC, rowid DESC LIMIT 1", (out["id"],)).fetchone()
        out["last_recheck"] = dict(last) if last is not None else None
        return out

    def get(self, nid: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM note WHERE id = ?", (nid,)).fetchone()
            if row is None:
                raise RecordNotFound("note_not_found")
            return self._note(row)

    def all(self) -> list[dict[str, Any]]:
        with self._lock:
            return self._notes(
                self._conn.execute("SELECT * FROM note ORDER BY at DESC, id").fetchall())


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

def _reference_counts(evidence: Any) -> Optional[dict[str, int]]:
    """References cited by this check, not the scope or completeness of the search.
    An absent or unknown list is different from an explicitly empty one. Never
    copy a stored key, statement, record handle, row count or value into the result.
    """
    from operating import taint
    from . import notebook_recheck as rc
    if not isinstance(evidence, list):
        return None
    counts = {"sql": 0, "record": 0, rc.CHECK_KIND: 0}
    for item in evidence:
        if not isinstance(item, Mapping):
            return None
        if set(item) == {taint.CARRIED}:
            continue
        kind = item.get("kind")
        if not isinstance(kind, str) or kind not in counts:
            return None
        counts[kind] += 1
    return counts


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
              store: Optional["NotebookStore"] = None, *, ask_read: bool = False
              ) -> dict[str, Any]:
        """The note as this reader reads it: its text and evidence cleaned of secret-looking
        strings (``feedback.clean``), who wrote it, and whether they may confirm it. A note about a
        person says who, whether it faded or was outranked by their correction, and may be
        checked only by that person or their manager (``store`` reads who that is)."""
        key = getattr(self.reader, "key", None)
        from operating import taint
        kept = note.get("evidence") or []
        # the mark of a tainted session that wrote it (``taint.CARRIED``): shown beside the
        # evidence, and a session reading it is tainted by it
        untrusted = taint.carried(kept)
        evidence = _cleaned([e for e in kept if not (isinstance(e, Mapping)
                                                     and taint.CARRIED in e)], self.guard)
        about = note.get("about")
        if about:
            oid = reader_oid(self.reader)
            judge = oid is not None and (oid == about or (
                store is not None and oid == store.manager_of(about)))
            can_check = not read_only and judge
        else:
            can_check = (not read_only
                         and (note.get("author") != key or note["source"] == "ask")
                         and note["status"] != "confirmed")
        out = {"id": note["id"], "text": fb.clean(note["text"], self.guard, 10 ** 9) or "",
               # a sealed text the door did not open says why, never reads as an empty note
               **({"not_opened": note["not_opened"]} if note.get("not_opened") else {}),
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
               "can_check": can_check,
               **({taint.CARRIED: sorted(set(untrusted))} if untrusted else {})}
        if ask_read:   # the Ask's read: what the fact's evidence read (``WHAT_THESE_ARE``)
            out["read_from"] = read_from(note.get("evidence") or ())
        # A check can cite sources beyond those of the note. Only the checker
        # with their own current full grant can see even the counts. Public
        # notebook payloads keep their existing schema.
        if ask_read and self.whole and key and not read_only:
            for check, shown in zip(note.get("checks") or (), out["checks"]):
                if check.get("by") == key:
                    shown["cited_references"] = _reference_counts(check.get("evidence"))
        fact = fact_check(note, self.guard)
        if fact is not None:
            out["evidence_check"] = fact
        if self.whole and store is not None:
            # the audit, for the owner: who wrote it, when, in which session, every revision
            # or retirement (who, when, why) and how many times its check was re-run
            out["audit"] = _cleaned({
                "written_by": note.get("author_name") or note.get("author"),
                "writer_key": note.get("author"), "written_at": note["at"],
                "session": note.get("run"), "updated_at": note.get("updated_at"),
                "versions": [{k: v[k] for k in ("at", "by_name", "by", "why")}
                             for v in store.versions(note["id"])],
                "rechecks": store.recheck_count(note["id"])}, self.guard)
        if note.get("retired_at"):
            out["retired"] = {"at": note["retired_at"], "by": note.get("retired_by"),
                              "why": fb.clean(note.get("retired_why"), self.guard, 10 ** 9)}
        if about:
            out.update(about=about, about_name=(store.person(about) or {}).get("name")
                       if store is not None else None,
                       supported_at=note.get("supported_at"), faded=bool(note.get("faded_at")),
                       outranked=bool(note.get("outranked_by")))
        return out


def _carried() -> list[dict[str, Any]]:
    """The writing session's taint mark as one evidence entry ([] when it read no outside
    text): the note keeps it whoever reads it later (``operating.taint.mark``)."""
    from operating import taint
    got = taint.mark()
    return [got] if got else []


def fact_check(note: Mapping[str, Any], guard: Any = None) -> Optional[dict[str, Any]]:
    """How a note's stored check stands, as a reader is shown it: none for a note with no
    check; else its state (``holds``, ``contradicted``, ``unrunnable`` or ``not re-run yet``),
    when it last ran, what it found then and what the evidence found when the note was
    written (what changed), since when it has not held and when it retires."""
    from . import notebook_recheck as rc
    query = rc.check_of(note)
    if query is None:
        return None
    written = next((e.get("found") for e in note.get("evidence") or ()
                    if isinstance(e, Mapping) and e.get("kind") == rc.CHECK_KIND), None)
    last = note.get("last_recheck") or {}
    out = {"state": note.get("check_state") or "not re-run yet",
           "checked_at": note.get("checked_at"), "query": query,
           "found_when_written": written, "found_now": note.get("check_found")}
    if note.get("check_state") == "unrunnable":
        out["why_not_run"] = last.get("error")
    if note.get("contradicted_since"):
        out["contradicted_since"] = note["contradicted_since"]
        out["retires_after_days"] = rc.grace_days()
    return _cleaned(out, guard) if guard is not None else out


def reader_oid(reader: Any) -> Optional[str]:
    """The signed-in person's object id (None for a session that names nobody)."""
    oid = str(getattr(getattr(reader, "session", None), "subject_oid", None) or "").strip()
    return oid.lower() or None


def _rank(note: Mapping[str, Any]) -> int:
    """How much a note weighs as it is read: the person's own word, then confirmed, then
    candidates; disputed, outranked and faded ones last (kept and shown, never dropped)."""
    if note.get("retired_at"):
        return 6
    if note.get("check_state") == "contradicted":
        return 5
    if note.get("outranked_by") or note["status"] == "disputed":
        return 4
    if note.get("faded_at"):
        return 3
    if note["source"] == "person":
        return 0
    return 1 if note["status"] == "confirmed" else 2


def _cleaned(value: Any, guard: Any) -> Any:
    """Every text in ``value`` (evidence: lists and objects of texts) through ``feedback.clean``."""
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


def org_note(note: Mapping[str, Any]) -> bool:
    """A note the company's org documents put here (the org chart, the access workbook:
    ``org_document``), read by the Ask through ``plx.who`` (``who_tool``)."""
    return str(note.get("seed_key") or "").startswith(ORG_DOCUMENT_PREFIX)


ORG_DOCUMENT_PREFIX = "orgdoc:"   # the org documents' seed keys (``org_document.PREFIX`` is this)


def readable(backend: Any, reader: Any, query: Optional[str] = None,
             recheck: Optional[dict[str, Any]] = None, *, ask_read: bool = False,
             org: Optional[bool] = None) -> list[dict[str, Any]]:
    """The notes ``reader`` may read that match ``query``, as they read them, heaviest first
    (contradicted and retired ones last, never dropped). ``recheck`` (a dict): the matched
    notes whose stored check last ran longer ago than the read window are re-run first
    (``notebook_recheck.on_read``: only for a full reader's own session) and what happened is
    set in it. ``org``: True only the org documents' notes (``org_note``), False all but
    them, None every note."""
    store = store_for(backend)
    notes = store.all()
    if org is not None:
        notes = [n for n in notes if org_note(n) == org]
    reading = Reading(backend, reader, notes)
    matched = matching([n for n in notes if reading.may_read(n)], query, store)
    if recheck is not None:
        from . import notebook_recheck as rc
        recheck.update(rc.on_read(backend, store, matched,
                                  whole=reading.whole and not read_only(reader)))
        fresh = set(recheck.get("rechecked") or ())
        matched = [store.get(n["id"]) if n["id"] in fresh else n for n in matched]
    order = {id(n): i for i, n in enumerate(matched)}
    matched = sorted(matched, key=lambda n: (_rank(n) >= 5, order[id(n)]))
    return [reading.shown(n, read_only(reader), store, ask_read=ask_read) for n in matched]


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
    """The note's text as kept, or refused: empty, longer than ``MAX_TEXT``, or holding a
    secret-looking string (``feedback.clean``; a person it names is kept)."""
    if not isinstance(text, str) or not text.strip():
        raise NoteRefused("a note needs its text")
    text = text.strip()
    if len(text) > MAX_TEXT:
        raise NoteRefused(f"a note is a short fact: {len(text)} characters, at most {MAX_TEXT}")
    if fb.clean(text, guard, MAX_TEXT) != text:
        raise NoteRefused("the text holds a secret-looking string; nothing was kept")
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
                        "views": sorted(r.reported_views) if r.reported_views is not None else None,
                        "rows": r.total,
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


RELATIONS = ("agrees", "contradicts", "different")


def _related(backend: Any, reader: Any, given: Any, seen: Sequence[Mapping[str, Any]]
             ) -> dict[str, str]:
    """How the new fact relates to the facts on its subject, as the session judged them:
    ``{note id: agrees | contradicts | different}``. The session must have read the notebook
    this session first (a plx.notes read), so it judged against what is there; each id is a
    current fact it may read (not about a person, not retired)."""
    if not any(_is_notes(e) and str(((e.get("arguments") or {}) if isinstance(
            e.get("arguments"), Mapping) else {}).get("action") or "read") == "read"
               for e in seen):
        raise NoteRefused("read the notebook on this subject first (action read with its "
                          "words), then say in related how your fact stands to each fact on "
                          "the same subject (agrees, contradicts or different; {} when none)")
    if given is None:
        given = {}
    if not isinstance(given, Mapping) or any(v not in RELATIONS for v in given.values()):
        raise NoteRefused("related: {note id: agrees | contradicts | different}")
    store = store_for(backend)
    out = {}
    for nid, how in given.items():
        readable_note(backend, reader, str(nid))   # one they may not read: not found
        note = store.get(str(nid))
        if note.get("about"):
            raise NoteRefused(f"{nid} is about a person; it is not related this way")
        if note.get("retired_at"):
            raise NoteRefused(f"{nid} is retired (history); relate to current facts")
        out[str(nid)] = how
    return out


def _against(backend: Any, store: "NotebookStore", against: Sequence[str],
             check: Mapping[str, Any]) -> None:
    """Before a fact contradicting ``against`` is kept: each one's own check is re-run now;
    one that still holds means the data supports both, so neither is changed and the new
    fact is refused (narrow it, or revise the old one)."""
    from . import notebook_recheck as rc
    executor = rc._executor_for(backend)
    for nid in against:
        note = store.get(nid)
        query = rc.check_of(note)
        if query is None or executor is None:
            continue
        execute, close = executor()
        try:
            state, found, error = rc.run_check(execute, query)
        finally:
            close()
        store.record_recheck(nid, state=state, found=found, error=error,
                             by="a contradicting write's re-check",
                             grace_days=rc.grace_days())
        if state == "holds":
            raise NoteRefused(f"{nid}'s own check still holds now ({found}); both hold on the "
                              "data, so they do not contradict: narrow your fact or revise "
                              f"{nid}")


COMMUNICATIONS = "communications"


def _markings(backend: Any, reader: Any, evidence: Sequence[Mapping[str, Any]],
              seen: Sequence[Mapping[str, Any]]) -> Optional[list[str]]:
    """The markings a session's fact carries: only those of what its evidence reads
    (``notebook_recheck.evidence_marks`` of each statement: the record markings of the views
    it reads and the markings of the columns it names), plus ``communications`` when it reads
    someone's mail, chats or meetings (shown only to full readers, since those rows'
    audiences are not kept with the fact). Never the writer's own markings. When the class
    tables cannot be read, fail closed: every marking the writer held, plus
    ``communications``. A cited record handle is decided per handle as it is read."""
    from . import notebook_recheck as rc
    statements = [str(e.get("query") or "") for e in evidence
                  if isinstance(e, Mapping) and e.get("kind") in ("sql", "check")]
    if not statements:
        return []
    executor = rc._executor_for(backend)
    marks: set[str] = set()
    try:
        if executor is None:
            raise LookupError("no database address")
        execute, close = executor()
        try:
            for statement in statements:
                got = rc.evidence_marks(execute, statement)
                marks.update(got["marks"])
                if got["private"]:
                    marks.add(COMMUNICATIONS)
        finally:
            close()
    except Exception as exc:  # noqa: BLE001 - not decidable: the widest marking, never none
        import logging
        logging.getLogger("operator_api.notebook").warning(
            "notebook: a fact's evidence marks could not be read (%s); it carries every "
            "marking its writer held and is shown to full readers only", type(exc).__name__)
        held = fb.served_markings(backend, reader)
        return None if held is None else sorted(set(held) | {COMMUNICATIONS})
    return sorted(marks)


def _check_item(backend: Any, reader: Any, ref: Any, seen: Sequence[Mapping[str, Any]]
                ) -> list[dict[str, Any]]:
    """The stored check a session gives a fact (``check``: the sql://<id> of one of its own
    plx.sql results whose statement returns one row with ``holds`` and ``found``), run now:
    kept only when it holds. Only a full reader's own session keeps one (a restricted
    reader's door would re-run it on rows they may not read). None given: none."""
    if ref is None or ref == "":
        return []
    from . import ask_refs
    from . import notebook_recheck as rc
    if read_only(reader) or not fb.owner_open(getattr(reader, "session", None)):
        raise NoteRefused("only a full reader's own session keeps a self-checking fact; "
                          "add it without check")
    cited = _SQL_CITE.match(str(ref).strip())
    rid = cited.group("rid") if cited else ""
    hits = [r for k, r in ask_refs.results(seen).items() if k.startswith(rid)] if rid else []
    if len(hits) != 1 or not hits[0].sql:
        raise NoteRefused(f"check {ref}: no single plx.sql result of this session with its "
                          "statement")
    executor = rc._executor_for(backend)
    if executor is None:
        raise NoteRefused("check: no database address here to run it; nothing was kept")
    execute, close = executor()
    try:
        state, found, error = rc.run_check(execute, hits[0].sql)
    finally:
        close()
    if state != "holds":
        raise NoteRefused(f"check {ref} does not hold now ({state}: {error or found}); a fact "
                          "is kept with a check that holds when written")
    return [{"kind": rc.CHECK_KIND, "query": hits[0].sql, "found": found, "at": _now(),
             "result": hits[0].rid}]


def tool(backend: Any, reader: Any) -> Any:
    """``plx.notes`` bound to one reader and one Ask session (``run``: made per session, so
    another session's check is an independent one)."""
    from operating.agent_session import LocalTool
    run = "run-" + secrets.token_hex(8)

    def call(args: Mapping[str, Any], seen: Sequence[Mapping[str, Any]] = ()) -> Any:
        action = str((args or {}).get("action") or "read")
        try:
            if action == "read":
                rechecked: dict[str, Any] = {}
                notes = readable(backend, reader, args.get("query"), recheck=rechecked,
                                 ask_read=True, org=False)
                out = {"what_these_are": WHAT_THESE_ARE, **_page(notes, args.get("offset"))}
                # the org chart and access workbook are read with plx.who (owner 12-15: a
                # revenue question was handed 5 role cards, a capacity chart 45): counted here
                org_n = len(readable(backend, reader, args.get("query"), org=True))
                if org_n:
                    out["org_documents"] = (f"{org_n} notes from the company's org chart and "
                                            "access workbook match too; plx.who reads them "
                                            "with the RACI matrix")
                if rechecked:
                    out["recheck"] = rechecked
                return out
            if read_only(reader):
                return {"ok": False, "error": "read_only_session",
                        "message": "this session reads the notebook and writes nothing in "
                                   "the person's name"}
            guard = fb.exclusion()
            evidence, handles = _evidence(args.get("evidence"), seen, guard)
            store = store_for(backend)
            if action in ("revise", "retire"):
                nid = str(args.get("id") or "")
                readable_note(backend, reader, nid)   # a note they may not read: not found
                said = fb.clean(args.get("said"), guard, MAX_TEXT)
                if not said:
                    raise NoteRefused("said: what your reads found that changes this note")
                who = fb._who(reader, guard)
                if action == "retire":
                    note = store.retire(nid, by=reader.key, by_name=who["reader_name"],
                                        why=said, evidence=evidence)
                    return {"ok": True, "note": Reading(backend, reader, [note]).shown(note),
                            "message": "retired: kept in the notebook as history, shown as "
                                       "retired with why"}
                text = _clean_text(args.get("text"), guard)
                evidence = evidence + _check_item(backend, reader, args.get("check"), seen)
                markings = _markings(backend, reader, evidence, seen)
                note = store.revise_fact(nid, text=text, evidence=evidence + _carried(),
                                         by=reader.key, by_name=who["reader_name"], why=said,
                                         handles=handles, markings=markings)
                return {"ok": True, "note": Reading(backend, reader, [note]).shown(note),
                        "message": "revised: the earlier text and evidence are kept; a "
                                   "candidate until a person agrees or another session "
                                   "re-verifies it"}
            if action == "add":
                text = _clean_text(args.get("text"), guard)
                related = _related(backend, reader, args.get("related"), seen)
                check = _check_item(backend, reader, args.get("check"), seen)
                evidence = evidence + check
                who = fb._who(reader, guard)
                markings = _markings(backend, reader, evidence, seen)
                evidence = evidence + _carried()
                agrees = [nid for nid, how in related.items() if how == "agrees"]
                against = [nid for nid, how in related.items() if how == "contradicts"]
                if agrees and against:
                    raise NoteRefused("a fact both agreeing with and contradicting the notebook: "
                                      "revise the one that changed instead")
                if agrees:
                    kept = [store.strengthen(nid, evidence=evidence, handles=handles,
                                             markings=markings, by=reader.key,
                                             by_name=who["reader_name"], run=run)
                            for nid in agrees]
                    reading = Reading(backend, reader, kept)
                    return {"ok": True, "strengthened": [reading.shown(n) for n in kept],
                            "message": "no new note: your evidence was added to the fact it "
                                       "agrees with"}
                if against:
                    if not check:
                        raise NoteRefused("a fact that contradicts another is kept only with a "
                                          "check that holds now (check: your sql://<id> "
                                          "returning holds and found), so the data decides")
                    _against(backend, store, against, check[0])
                note = store.add(text=text, source="ask", author=reader.key,
                                 author_name=who["reader_name"], run=run, evidence=evidence,
                                 handles=handles, markings=markings)
                for nid in against:
                    store.contradict(nid, by_note=note["id"], found=check[0].get("found"),
                                     by=who["reader_name"] or reader.key)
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
                    "message": "action: read, add, check, revise or retire"}
        except NoteRefused as refused:
            return {"ok": False, "error": "refused", "message": str(refused)}
        except RecordNotFound:
            return {"ok": False, "error": "not_found", "message": "no such note for this reader"}

    return LocalTool(spec=SPEC, call=call, sees_results=True)


# what a fact is, said with every read of them (live 12-14: a confirmed fact read from the
# order tables, "very few open POs carry a real requested date", was taken as settled and the
# dates printed on the orders' PDFs were never read): a dated finding of the reads in its
# evidence (``read_from``), confirmed meaning only that a second read agreed then
WHAT_THESE_ARE = ("Each fact is what the reads in its evidence found on its date (at), from "
                  "the tables and files in its read_from; it says nothing of what those reads "
                  "did not cover. confirmed means a person or a second read agreed then, not "
                  "that it holds now or covers every source.")

SPEC = {
    "name": TOOL,
    "description": (
        "The company's data notebook: short, dated facts people and earlier sessions learned "
        "about how this company's data and systems behave (which system holds what, pilots "
        "and test records, source quirks), each with its evidence, who wrote it and its "
        "status (candidate, confirmed, unconfirmed, disputed). It is shared by everyone's "
        "Ask, so what belongs in it is lasting company knowledge that a later question on "
        "another subject would want; a detail that only answers this one question stays in "
        "the answer. A fact is something the data shows and a later reading could show "
        "otherwise (dated, with what would change it), not an instruction. "
        "action read {query}: every fact whose words match (no query: all); a fact with a "
        "check is re-run first when its last run is old: evidence_check says whether it "
        "still holds, what it found now and when written, and since when it has not held; "
        "a contradicted fact retires after a grace period and stays as history. "
        "action add {text, evidence, related, check}: read the facts on the same subject "
        "first; related says how yours stands to each of them: agrees (no new fact: your "
        "evidence strengthens it), contradicts (kept only with a check that holds now while "
        "theirs does not; theirs is then marked contradicted), or different; evidence lists "
        "the sql://<id> results or record handles of this session's reads that show it; it "
        "carries the access of what it rests on (finance, purchasing, mail) and is shown "
        "only to people who could read that. check: the sql://<id> of your own plx.sql "
        "result returning one row with holds (true/false) and found (text), so the notebook "
        "can re-run it; kept when it holds now. "
        "action check {id, holds, evidence, said}: you re-read the data behind a fact. "
        "action revise {id, text, evidence, said, check}: new words for a fact your reads "
        "found changed (the old ones are kept). action retire {id, evidence, said}: your "
        "reads show it no longer holds."),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["action"],
        "properties": {
            "action": {"type": "string",
                       "enum": ["read", "add", "check", "revise", "retire"]},
            "check": {"type": "string"},
            "related": {"type": "object",
                        "additionalProperties": {"type": "string", "enum": list(RELATIONS)}},
            "query": {"type": "string"}, "text": {"type": "string"},
            "offset": {"type": "integer", "minimum": 0},
            "id": {"type": "string"}, "holds": {"type": "boolean"},
            "said": {"type": "string"},
            "evidence": {"type": "array", "items": {"type": "string"}}}},
    "annotations": {"readOnlyHint": False, "destructiveHint": False},
}


_SOURCE_TABLE = re.compile(r'\b(portal|filemaker|sage|bc|mission_control)\.(?:"([^"]+)"|(\w+))')
_CAPTURE_READ = re.compile(r"\b(?:from|join)\s+([a-z_]+)\b", re.IGNORECASE)


def _page(notes: list[dict[str, Any]], offset: Any) -> dict[str, Any]:
    """The matched notes from ``offset`` as one page of the session (the same page size as a
    plx.sql result's, ``ontology_tools_sql_rows.MAX_BYTES``: context by reference, owner
    12-14), with ``count`` (all of them) and where the next page starts; every note is
    reachable, none dropped (a note larger than a page is shown alone)."""
    from operating.ontology_tools_sql_rows import MAX_BYTES
    if offset is None:
        start = 0
    elif isinstance(offset, int) and not isinstance(offset, bool) and 0 <= offset <= len(notes):
        start = offset
    else:   # never read as the first page: said, with the offsets this read has
        return {"notes": [], "count": len(notes), "error": "bad_offset",
                "said": f"offset {offset!r} is not a page of this read: it is a whole number "
                        f"from 0 to {len(notes)} (the next page's offset a read gave)"}
    shown, size = [], 0
    for note in notes[start:]:
        n = len(json.dumps(note, default=str))
        if shown and size + n > MAX_BYTES:
            break
        shown.append(note)
        size += n
    out: dict[str, Any] = {"notes": shown, "count": len(notes), "offset": start}
    if start + len(shown) < len(notes):
        out["next"] = {"action": "read", "offset": start + len(shown),
                       "said": f"notes {start + len(shown) + 1} to {len(notes)} of this read "
                               "are not shown here: read them with this offset (the query "
                               "the same)"}
    return out


def read_from(evidence: Sequence[Any]) -> list[str]:
    """The source tables and captures a fact's evidence read: each ``plx.sql`` query's
    ``<system>.<table>`` names and the bare capture views it reads, and each cited record's
    kind of handle. What a fact covers, said beside it (``WHAT_THESE_ARE``)."""
    from operating.ontology_tools_sql import CAPTURE_VIEWS
    out: dict[str, None] = {}
    for item in evidence:
        if not isinstance(item, Mapping):
            continue
        query = str(item.get("query") or "")
        for m in _SOURCE_TABLE.finditer(query):
            out[f"{m.group(1)}.{m.group(2) or m.group(3)}"] = None
        for m in _CAPTURE_READ.finditer(query):
            if m.group(1) in CAPTURE_VIEWS:
                out[m.group(1)] = None
        for view in item.get("views") or ():
            out[str(view)] = None
    return list(out)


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


def from_person(backend: Any, reader: Any, text: Any, *, readable_by_all: bool = False
                ) -> dict[str, Any]:
    """A note a person writes in their own words (Admin's Notes): source ``person``, its writer
    the reader, a candidate until someone other than its writer confirms it (``check``: a
    writer's own check does not count). Its markings: none when the writer says it carries no
    finance, personal or pricing detail (``readable_by_all``); else every sensitive marking the
    writer holds as they write it (unknown: every marking), as a correction carries those its
    answer was served under. Refused for a read-only session and for a text ``_clean_text``
    refuses (empty, too long, a secret-looking string)."""
    if read_only(reader):
        raise NoteRefused("this session reads the notebook and writes nothing in the "
                          "person's name")
    guard = fb.exclusion()
    text = _clean_text(text, guard)
    markings = [] if readable_by_all else fb.served_markings(backend, reader)
    return store_for(backend).add(
        text=text, source="person", author=reader.key,
        author_name=fb._who(reader, guard)["reader_name"], markings=markings,
        evidence=[{"kind": "written_by_the_person", "at": _now()}])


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
        used = {"read": "read", "add": "added", "check": "checked", "revise": "revised",
                "retire": "retired"}.get(action, "read")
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
            fact = n.get("evidence_check")
            if isinstance(fact, Mapping) and fact.get("state"):
                item["check_state"] = str(fact["state"])
            if n.get("retired"):
                item["retired"] = True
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
