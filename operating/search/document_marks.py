"""The markings a document carries in search, applied on every read path that can
return a document's identity or text.

A document's chunks carry the markings its content and labels earn
(``operating.chunking.sensitive``: a statement, a pay stub, an offer or termination letter,
a payroll or HR confidentiality label), written at chunking and re-marked in place by
``python3 -m operating.chunking.remark``. The re-mark updates the search store only; the
served store and its text index were built before a rule existed. So every read decides
here too, and a document whose chunks carry a marking the reader does not hold is
withheld exactly as any other object the reader may not read:

* object visibility (``plx.find``, ``plx.object``, ``plx.around``, ``plx.timeline``, record
  pages and their document lists, aggregates): the store's visible-object predicates add
  ``sql(column)`` with ``params(held)`` (one read of the marked documents per process and
  refresh, never per row);
* ``plx.read`` and the attachments listed inside a message: ``handle_withheld``;
* ``plx.documents`` and opening a record page: ``withheld`` (a batch by object id).

Only with hybrid search on (``PLX_SEARCH=hybrid``, ``PLX_PG_DSN``): without it there is no
search store and the served store's own markings decide. Fail closed where pay stubs and
HR letters live: when the store cannot be read, every file (a SharePoint file, an
attachment, a container member) is withheld from a reader who does not hold every
marking; a message, which the word index answers when search is down, and a business
record, which has no document chunks, are not. A reader holding every marking (the
owner's full-read grant) is never withheld anything and costs no read.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any, Iterable

# Object types whose chunks are a document's (a record's own text, ``record_text`` or
# ``bc_text``, carries its record's markings and is gated by the record's own fields).
DOCUMENT_TYPES = frozenset({"Email", "SharePointFile", "Attachment", "ContainerMember",
                            "TeamsChatMessage", "TeamsChannelMessage", "Meeting", "MCTask",
                            "MCApproval"})
FILE_TYPES = frozenset({"SharePointFile", "Attachment", "ContainerMember"})
RECORD_KINDS = ("record_text", "bc_text", "record_words")
# The marked documents are re-read in the background once this old (a re-mark shows within
# about this long); an unreadable store is retried after ``RETRY_S``.
REFRESH_S = 300.0
RETRY_S = 30.0
LIMIT_WAIT_S = 2.0   # a per-call login at the role's limit waits this long, then fails closed
_PAGE = re.compile(r"[#&]page=[0-9]+$")
# The marked documents, read from the partial index on marked chunks (migration 0015,
# ``chunks_marked``): its predicate is this read's, so it never scans every chunk.
# DISTINCT collapses multi-chunk documents in Postgres instead of streaming 220k+ rows.
MARKED_SQL = ("SELECT DISTINCT object_id, source_handle, markings FROM search.chunks "
              "WHERE kind <> ALL(%s) AND markings <> '{}'")


def _cache_file(dsn: str) -> Path | None:
    """Process-shared atomic snapshot file for ``_Marked`` so newly spawned MCP hosts
    load the marked set in ~15 ms instead of re-querying Postgres for 8-9 s each.
    Disabled when ``PLX_DOC_MARKS_CACHE=0``."""
    if os.environ.get("PLX_DOC_MARKS_CACHE", "1").strip() == "0":
        return None
    root = Path(os.environ.get("PLX_DOC_MARKS_CACHE_DIR") or tempfile.gettempdir())
    digest = hashlib.sha256(dsn.encode("utf-8")).hexdigest()[:16]
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return root / f"plx-doc-marks-{uid}-{digest}.json"


def _read_disk_cache(dsn: str) -> tuple[dict[str, frozenset[str]], dict[str, frozenset[str]]] | None:
    path = _cache_file(dsn)
    if path is None:
        return None
    try:
        st = path.stat()
        if time.time() - st.st_mtime >= REFRESH_S:
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("v") != 1:
            return None
        ids = {str(k): frozenset(v) for k, v in (raw.get("ids") or {}).items()}
        handles = {str(k): frozenset(v) for k, v in (raw.get("handles") or {}).items()}
        return ids, handles
    except Exception:  # noqa: BLE001 - miss or corrupt: fall through to Postgres
        return None


def _write_disk_cache(
    dsn: str,
    got: tuple[dict[str, frozenset[str]], dict[str, frozenset[str]]],
) -> None:
    path = _cache_file(dsn)
    if path is None:
        return
    try:
        ids, handles = got
        payload = json.dumps(
            {
                "v": 1,
                "ids": {k: sorted(v) for k, v in ids.items()},
                "handles": {k: sorted(v) for k, v in handles.items()},
            },
            separators=(",", ":"),
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".plx-dm-", suffix=".tmp", dir=str(path.parent))
        try:
            os.chmod(tmp, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except Exception:  # noqa: BLE001 - cache write failure never breaks reads
        pass


def _drop_disk_cache(dsn: str | None = None) -> None:
    if dsn is not None:
        path = _cache_file(dsn)
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        return
    root = Path(os.environ.get("PLX_DOC_MARKS_CACHE_DIR") or tempfile.gettempdir())
    uid = os.getuid() if hasattr(os, "getuid") else 0
    for p in root.glob(f"plx-doc-marks-{uid}-*.json"):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass


def _every_marking() -> frozenset[str]:
    from ontology.store_ddl import MARKINGS
    return frozenset(MARKINGS)


def holds_every(held: Iterable[str]) -> bool:
    """Whether ``held`` covers every marking a document can carry (nothing is withheld)."""
    return _every_marking() <= frozenset(held)


def _document(object_id: str) -> bool:
    return isinstance(object_id, str) and object_id.split(":", 1)[0] in DOCUMENT_TYPES


def enabled() -> bool:
    from operating.search import plug
    return plug.enabled()


def withheld(object_ids: Iterable[str], held: Iterable[str], *, conn: Any = None
             ) -> set[str]:
    """The document objects among ``object_ids`` whose search chunks carry a marking
    outside ``held`` (every file among them when the search store cannot be read), and
    for every reader the PLX-issued documents held as supplier documents
    (``operating.pg.own_issued``)."""
    held = frozenset(held)
    object_ids = [o for o in object_ids if isinstance(o, str)]
    own = _own_issued()
    hidden = {o for o in object_ids if o in own}
    ids = sorted({o for o in object_ids if _document(o)})
    if not ids or (conn is None and not enabled()) or holds_every(held):
        return hidden
    own = conn is None
    try:
        if own:
            import psycopg
            from operating.embed import config
            from operating.pg.pool import when_free
            dsn = os.environ.get("PLX_PG_DSN") or config.DEFAULT_DSN
            conn = when_free(lambda: psycopg.connect(dsn, connect_timeout=5),
                             LIMIT_WAIT_S)
        rows = conn.execute(
            "SELECT DISTINCT object_id FROM search.chunks WHERE object_id = ANY(%s) "
            "AND kind <> ALL(%s) AND NOT (markings <@ %s::text[])",
            (ids, list(RECORD_KINDS), sorted(set(held)))).fetchall()
        return {row[0] for row in rows} | hidden
    except Exception:  # noqa: BLE001 - undecidable: files withheld (fail closed)
        return {o for o in ids if o.split(":", 1)[0] in FILE_TYPES} | hidden
    finally:
        if own and conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


# --------------------------------------------------------------------------- marked set

class _Marked:
    """Every document whose (non-record) search chunks carry a marking: object id ->
    markings and chunk handle (less a page suffix) -> markings, read in one statement,
    kept per DSN and refreshed in the background. ``None`` while unreadable."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.loading = threading.Lock()
        self.kept: dict[str, tuple[float, Any]] = {}
        self.refreshing: set[str] = set()
        self.split_of: Any = None
        self.splits: dict[frozenset[str], tuple[frozenset[str], frozenset[str]]] = {}

    @staticmethod
    def _read(dsn: str) -> tuple[dict[str, frozenset[str]], dict[str, frozenset[str]]]:
        import psycopg
        from operating.pg.pool import when_free
        # a login refused at the role's limit waits for a slot (``when_free``): refused at
        # once, the set read as unreadable and every kept page's check said no for
        # ``RETRY_S`` (live 11-21: "marks unreadable" on Home, briefing and team while
        # the API sat at the limit), so each was read whole again
        with when_free(lambda: psycopg.connect(dsn, connect_timeout=5)) as conn:
            rows = conn.execute(MARKED_SQL, (list(RECORD_KINDS),)).fetchall()
        ids: dict[str, set[str]] = {}
        handles: dict[str, set[str]] = {}
        for object_id, handle, marks in rows:
            if object_id:
                ids.setdefault(object_id, set()).update(marks)
            if handle:
                handles.setdefault(_PAGE.sub("", handle), set()).update(marks)
        return ({k: frozenset(v) for k, v in ids.items()},
                {k: frozenset(v) for k, v in handles.items()})

    def _load(self, dsn: str, *, allow_disk_cache: bool = True) -> Any:
        # Respect unit tests that monkeypatch ``_Marked._read`` by bypassing the disk cache
        # whenever ``self._read`` is not the class's original function.
        using_default_reader = self._read is _Marked._read
        if allow_disk_cache and using_default_reader:
            cached = _read_disk_cache(dsn)
            if cached is not None:
                with self.lock:
                    self.kept[dsn] = (time.monotonic(), cached)
                    self.refreshing.discard(dsn)
                return cached
        try:
            got = self._read(dsn)
            if got is not None and using_default_reader:
                _write_disk_cache(dsn, got)
        except Exception:  # noqa: BLE001 - unreadable: undecidable (fail closed)
            got = None
        with self.lock:
            self.kept[dsn] = (time.monotonic(), got)
            self.refreshing.discard(dsn)
        return got

    def get(self) -> Any:
        from operating.embed import config
        dsn = os.environ.get("PLX_PG_DSN") or config.DEFAULT_DSN
        now = time.monotonic()
        with self.lock:
            hit = self.kept.get(dsn)
            if hit is not None:
                age = now - hit[0]
                if hit[1] is None and age < RETRY_S:
                    return None
                if hit[1] is not None and age >= REFRESH_S and dsn not in self.refreshing:
                    self.refreshing.add(dsn)
                    threading.Thread(target=self._load, args=(dsn,),
                                     kwargs={"allow_disk_cache": False}, daemon=True,
                                     name="plx-document-marks").start()
                if hit[1] is not None:
                    return hit[1]
        with self.loading:   # one first read per process: the pages asking at once share it
            with self.lock:
                hit = self.kept.get(dsn)
            if hit is not None and (hit[1] is not None
                                    or time.monotonic() - hit[0] < RETRY_S):
                return hit[1]
            return self._load(dsn)

    def withheld(self, got: Any, held: frozenset[str]
                 ) -> tuple[frozenset[str], frozenset[str]]:
        """``got``'s (object ids, handles) marked beyond ``held``, kept per reader marking
        set for as long as ``got`` is the loaded set (a refresh loads a new one): an inbox
        read asks once per cited handle, and each pass walks every marked document."""
        with self.lock:
            if self.split_of is not got:
                self.split_of, self.splits = got, {}
            hit = self.splits.get(held)
        if hit is not None:
            return hit
        ids, handles = got
        out = (frozenset(o for o, m in ids.items() if not m <= held),
               frozenset(h for h, m in handles.items() if not m <= held))
        with self.lock:
            if self.split_of is got:
                self.splits[held] = out
        return out

    def forget(self) -> None:
        with self.lock:
            self.kept.clear()
            self.split_of, self.splits = None, {}
        _drop_disk_cache()


_MARKED = _Marked()


def forget() -> None:
    """Drop the kept marked set (the next read re-reads it): after a re-mark, in tests."""
    _MARKED.forget()


def withheld_set(held: Iterable[str]) -> tuple[frozenset[str], frozenset[str]] | None:
    """(the object ids, the chunk handles) of documents marked beyond ``held``; None when
    the search store cannot be read (the caller withholds every file)."""
    held = frozenset(held)
    if not enabled() or holds_every(held):
        return frozenset(), frozenset()
    got = _MARKED.get()
    if got is None:
        return None
    return _MARKED.withheld(got, held)


def params(held: Iterable[str], people: str = "") -> dict[str, str]:
    """The SQL parameters ``sql`` reads for a reader holding ``held``: the withheld
    document ids (``:dm_ids``), the object types withheld whole (``:dm_types``, every
    file type when the search store cannot be read), for every reader alike, the
    PLX-issued sales documents the served store holds as supplier documents
    (``:dm_own``, ``operating.pg.own_issued``: one list shared by every reader, so a
    Postgres session compiles it once per refresh, never once per marking set), and
    ``:dm_people``: a full reader's exclusion tag (``people_excluded.full_reader``), ""
    for anyone else (no people filter: staff keep their gates)."""
    own = _own_json(_own_issued())
    people = people if isinstance(people, str) else ""
    got = withheld_set(held)
    if got is None:
        return {"dm_ids": "[]", "dm_types": json.dumps(sorted(FILE_TYPES)), "dm_own": own,
                "dm_people": people}
    return {"dm_ids": json.dumps(sorted(got[0])), "dm_types": "[]", "dm_own": own,
            "dm_people": people}


def _own_issued() -> frozenset[str]:
    """The supplier-typed objects that are PLX's own documents (empty when the guard's
    table cannot be read: the store as it is)."""
    try:
        from operating.pg import own_issued
        return own_issued.hidden_ids()
    except Exception:  # noqa: BLE001 - no guard table: nothing more is withheld
        return frozenset()


_OWN_KEPT: list[tuple[frozenset[str], str]] = []
_OWN_LOCK = threading.Lock()


def _own_json(own: frozenset[str]) -> str:
    """``:dm_own``: the sorted ids as one JSON list, the same text object for the same
    set (a Postgres session keeps a long list once under its text,
    ``sqlite_compat._bound_lists``, and finds it again by the text's cached hash)."""
    if not own:
        return "[]"
    with _OWN_LOCK:
        if _OWN_KEPT and _OWN_KEPT[0][0] is own:
            return _OWN_KEPT[0][1]
        text = json.dumps(sorted(own))
        _OWN_KEPT[:] = [(own, text)]
        return text


def sql(column: str) -> str:
    """SQL: the object id ``column`` is not a document marked beyond the reader nor a
    PLX-issued one held as a supplier's and, for a full reader (``:dm_people`` its
    exclusion tag), not one of the people exclusion's set (with ``params``).

    The set is read inside the statement:
    an index probe of ``people_excluded_objects`` by object id, only while the state
    row is of that very list (an undo or another list's set: no filter, the gates decide).
    ``:dm_people`` is bound as a constant, so for anyone else (``''``) the probe is a
    one-time false filter when the statement is planned. Written as a plain ``NOT
    EXISTS`` (an anti-join the planner sizes; under an ``OR`` it hashed the whole set
    per statement, measured 2026-11-17) over the set's hash index on ``object_id``
    (migration 0040: 40 MB at 1.37M ids against 472 MB as a btree). Named only when
    Postgres serves and holds the tables (``people_excluded.filter_ready``)."""
    base = (f"{column} NOT IN (SELECT value FROM json_each(:dm_ids)) AND "
            f"{column} NOT IN (SELECT value FROM json_each(:dm_own)) AND "
            f"substr({column}, 1, instr({column}, ':') - 1) NOT IN "
            "(SELECT value FROM json_each(:dm_types))")
    if _people_ready():
        base += (" AND NOT EXISTS (SELECT 1 FROM people_excluded_objects peo WHERE "
                 f"peo.object_id = {column} AND :dm_people <> '' AND EXISTS (SELECT 1 FROM "
                 "people_excluded_state pes WHERE pes.exclusion = :dm_people))")
    return f"({base})"


def _people_ready() -> bool:
    try:
        from operating.pg import people_excluded
        return people_excluded.filter_ready()
    except Exception:  # noqa: BLE001 - no set: the gates decide, as before
        return False


def handle_withheld(handle: str, held: Iterable[str], object_ids: Iterable[str] = ()
                    ) -> bool:
    """Whether a cited document (``handle``, a page suffix ignored, or any of the objects
    the store holds at it, ``object_ids``) is marked beyond ``held``. When the search
    store cannot be read, a file's handle (one the served store holds as a file, or one
    naming an attachment) is withheld."""
    got = withheld_set(held)
    ids = [o for o in object_ids if isinstance(o, str)]
    if got is None:
        return (any(o.split(":", 1)[0] in FILE_TYPES for o in ids)
                or "#attachment=" in (handle or "") or (handle or "").startswith(
                    ("sharepoint:", "original:")))
    key = _PAGE.sub("", handle or "")
    return key in got[1] or any(o in got[0] for o in ids)


# --------------------------------------------------------------------------- text rows

SENSITIVE = frozenset({"finance", "pii"})   # ``operating.chunking.sensitive.MARKS``


LABEL_PATHS = ("row.sensitivity_label", "row.retention_label", "row.compliance_tag")
TITLE_PATHS = ("row.name", "row.subject")
CUE_PATHS = TITLE_PATHS + ("row.path",) + LABEL_PATHS


def sensitive_fields(fields: Iterable[tuple[str, str]]) -> bool:
    """Whether a document version whose fields are ``fields`` ((field path, text), its
    text fields' text and its name, subject, path and label values) is personal financial
    or HR-confidential, judged as ``ontology.text_index._sensitive`` judges a document: its
    whole text, its name or subject as support, the folders of its path and its recorded
    labels as labels."""
    from operating.chunking.sensitive import folders, personal_financial
    texts, title, labels = [], None, []
    for path, text in fields:
        if not isinstance(text, str):
            continue
        if path in TITLE_PATHS and title is None:
            title = text
        if path == "row.path":
            labels.extend(folders(text))
        elif path in LABEL_PATHS:
            labels.append(text)
        texts.append(text)
    return personal_financial("\n".join(texts), title=title, labels=labels) is not None


def readable_text(rows: Iterable[Any], held: Iterable[str],
                  sensitive: Any) -> list[Any]:
    """The captured-text rows (``text_fields`` / ``text_chunks``: each with ``object_id``
    and ``version_handle``) a reader holding ``held`` may read the text of: every row for
    a reader holding ``finance`` and ``pii``; else none of a document version
    ``sensitive`` (``[(object id, version handle)] -> the handles judged personal
    financial or HR-confidential``: ``StoreReader.sensitive_versions``, the whole version
    judged once by :func:`sensitive_fields`) names. Undecidable (``sensitive`` raised):
    no row is shown.

    The text index marks such a document's fields ``finance`` and ``pii`` since 7aba9f1245
    (``ontology.text_index._sensitive``), but a store whose fields were indexed before
    (a generation, Postgres before the text index's step migration re-marked it) holds
    them without, and a document with no search chunks is not known to ``withheld``. The
    judge's measured false positives (trial balances, bank reconciliations, customer
    statements) are withheld only from a reader without ``pii``: accepted."""
    rows = list(rows)
    if not rows or SENSITIVE <= frozenset(held):
        return rows
    pairs = sorted({(row["object_id"], row["version_handle"]) for row in rows})
    try:
        marked = set(sensitive(pairs))
    except Exception:  # noqa: BLE001 - undecidable: withheld (fail closed)
        return []
    return [row for row in rows if row["version_handle"] not in marked]


__all__ = ["DOCUMENT_TYPES", "FILE_TYPES", "SENSITIVE", "enabled", "forget",
           "handle_withheld", "holds_every", "params", "readable_text", "sensitive_fields",
           "sql", "withheld", "withheld_set"]
