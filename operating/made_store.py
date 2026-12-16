"""The one store of everything people and Ask make (OWNER-ASKS 28/29): every page, doc, sheet, PDF, deck and upload is one
ITEM with VERSIONS, in Postgres (schema ``made``, migration 0141: backed up nightly,
restore-tested, replicated to the standby).

* An item (``made.items``): its kind (``doc``, ``sheet``, ``page``, ``file``), title, owner
  (the session key and every id of the owner: the access rule's), where it came from
  (``origin``: ``ask``, ``upload``, ``assist``, ``living_doc``, ``share``, ``migration``), the
  Ask answer and chat it was made in.
* A version (``made.versions``): the content (``body``), its name, media type, size and
  sha256, who made it and how (``source``: an Ask answer, an Ask follow-up, an inline doc
  edit, a grid edit, a restore, an upload, ...). A new version never replaces an old one; a
  restore is a new version holding an older one's content. A file version keeps the content
  digest it is served by (``file_id``, ``/api/instruct/files/<file_id>``).
* Sharing is access rows (``made.access``: view < comment < edit); the access epoch moves on
  every grant, revocation, link change and deletion, so open sockets are decided again at once.
  A shared item re-checks the viewer's own data access (``operator_api.shared_items.Decisions``).
* The co-editing log of a shared doc or sheet (``made.updates``, ``segments``, ``heads``,
  named ``marks``, ``figures``), comments with @-mentions and their notices: as
  ``operator_api.shared_items`` kept them in SQLite until 12-15, the same rules.

Content at rest (``body``, Yjs updates, segments and heads) is sealed for the record door
(``operating.record_door.context``: Rishi plan part B, the interim local key now, rewrapped
under KMS later with no value re-encrypted) when ``PLX_RECORD_SEAL`` is ``on``; off (the
default), it is stored as made. Sealed content is bound to its row (table, column, item and
version) and to the made-things label (``MADE_LABEL``: every signed-in staff role opens it);
which person may see which item is this store's own access rule, decided before anything is
opened, as the notebook's markings are. Content the door does not open is ``Unopened`` (why),
never empty bytes.

Without Postgres (the mock API, tests) the same SQL runs on an in-memory SQLite database:
nothing is kept on disk.

CLI (``python3 -m operating.made_store``): ``migrate`` copies the four old directories in,
item by item, verified by count and digest (``--dry-run`` counts only); ``verify`` re-counts a
run; ``undo --run <id>`` removes exactly what a run added. The old directories are never
changed or removed here.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional, Sequence

LOG = logging.getLogger("operating.made_store")

KINDS = ("doc", "sheet", "page", "file")
ROLES = ("view", "comment", "edit")
RANK = {"view": 1, "comment": 2, "edit": 3, "owner": 4}
LINK_ACCESS = ("off", *ROLES)
# how a version came to be (what the history shows beside it)
SOURCES = ("ask", "ask_follow_up", "inline_edit", "grid_edit", "restore", "upload", "assist",
           "living_doc", "share", "migration")
FILE_ID = re.compile(r"f_[0-9a-f]{24}")
READ_PAGE = 500
# what runs as each file version is kept (name, kind, content): the API registers the library's
# thumbnail drawing (``operator_api.thumbs``), which only queues it; it must never block
ON_FILE_KEPT: list[Callable[[str, str, bytes], None]] = []
EDITORS = "editors"              # item meta: the keys of everyone who wrote to it (``append``)
REMOVED = "library_removed_at"  # item meta: when its owner removed it from their library
# a gap between two co-editing updates longer than this starts a new automatic version
SESSION_GAP_SECONDS = 300
# the sealing label of made things (``record_door.policy.company_label``): the door opens it for
# every signed-in staff role; the store's access rows decide the person (module doc)
MADE_LABEL_KIND = "made"
SEALED_COLUMNS = (("made.versions", "body"), ("made.updates", "data"),
                  ("made.segments", "data"), ("made.heads", "data"), ("made.items", "state"))


class NoStore(RuntimeError):
    """A process that serves from Postgres has no database for made things (``for_dsn``)."""


def postgres_served(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Whether this process serves from Postgres (``PLX_ONTOLOGY_PG`` set and not off): the
    deployed API and its jobs, where nothing made may be kept only in memory."""
    value = (environ if environ is not None else os.environ).get("PLX_ONTOLOGY_PG", "")
    return value.strip().lower() not in ("", "0", "off", "false", "no")


class Overtaken(Exception):
    """A version made on one that is no longer the item's newest (another save came first):
    nothing was written."""


class Unopened(Exception):
    """Sealed content the record door did not open for this read: ``why`` (``withheld``,
    ``no_reader``, ``refused:<code>``, ``unreadable:<reason>``; ``record_door.context``)."""

    def __init__(self, why: str) -> None:
        super().__init__(f"not opened: {why}")
        self.why = why


def now() -> float:
    return time.time()


def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(12)}"


def file_id_of(data: bytes) -> str:
    """The content digest a file version is served by (as ``instruct_files`` named files)."""
    return "f_" + hashlib.sha256(data).hexdigest()[:24]


# ---------------------------------------------------------------- sealing

def _seal(table: str, column: str, row: str, data: bytes) -> tuple[bytes, int]:
    """``data`` as stored: sealed (``1``) when ``PLX_RECORD_SEAL`` is on, else as given."""
    from operating.record_door import context, sealed
    if sealed.mode() != "on":
        return data, 0
    from operating.record_door.policy import company_label
    text = context.seal_value(table, column, row, company_label(MADE_LABEL_KIND),
                              base64.b64encode(data).decode("ascii"))
    return text.encode("utf-8"), 1


def _open(table: str, column: str, rows: Sequence[tuple[str, bytes, int]]) -> list[bytes]:
    """[(row key, stored bytes, sealed)] -> the content of each, sealed ones opened in one
    door call. A value the door did not open raises ``Unopened``."""
    out = [bytes(data) for _row, data, _s in rows]
    todo = [i for i, (_r, _d, s) in enumerate(rows) if s]
    if not todo:
        return out
    from operating.record_door import context
    from operating.record_door.policy import company_label
    label = company_label(MADE_LABEL_KIND)
    got = context.open_values(table, column, [(rows[i][0], label, bytes(rows[i][1]).decode(
        "utf-8")) for i in todo], purpose="made")
    for i, value in zip(todo, got):
        if isinstance(value, context.NotOpened):
            raise Unopened(value.why)
        out[i] = base64.b64decode(value)
    return out


# ---------------------------------------------------------------- engines

class _Tx:
    """One transaction: ``q`` (rows as dicts), ``one``, ``x`` (rowcount). ``?`` is the
    placeholder in every statement (psycopg's ``%s`` on Postgres), so a statement never holds
    a literal ``?`` or ``%`` (a jsonb ``?`` is written ``jsonb_exists``, a test runs each
    Postgres-only statement)."""

    def __init__(self, cur: Any, pg: bool) -> None:
        self.cur, self.pg = cur, pg

    def _sql(self, sql: str) -> str:
        if self.pg:
            return sql.replace("?", "%s").replace("{lock}", " FOR UPDATE")
        return sql.replace("{lock}", "")

    def q(self, sql: str, args: Sequence[Any] = ()) -> list[dict[str, Any]]:
        self.cur.execute(self._sql(sql), tuple(args))
        if self.cur.description is None:
            return []
        names = [d[0] for d in self.cur.description]
        return [dict(zip(names, r)) for r in self.cur.fetchall()]

    def one(self, sql: str, args: Sequence[Any] = ()) -> Optional[dict[str, Any]]:
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def x(self, sql: str, args: Sequence[Any] = ()) -> int:
        self.cur.execute(self._sql(sql), tuple(args))
        return int(self.cur.rowcount or 0)


class PgEngine:
    """The store in Postgres, over a pool (anything whose ``connection()`` lends a psycopg
    connection: the API backend's ``pg()``) or a DSN (the CLI)."""
    pg = True

    def __init__(self, pool: Any = None, dsn: Optional[str] = None) -> None:
        self.dsn = dsn
        if pool is None:
            from operating.pg.pool import Pool
            # its own pool: no search session defaults (this store reads no vectors)
            pool = Pool(dsn, max_size=4, configure=lambda conn: None)
        self.pool = pool

    @contextmanager
    def tx(self) -> Iterator[_Tx]:
        with self.pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    yield _Tx(cur, True)


class MemoryEngine:
    """The same schema in an in-memory SQLite database (no Postgres configured: the mock API
    and tests). Nothing is written to disk."""
    pg = False

    def __init__(self) -> None:
        self._conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._lock = threading.RLock()
        sql = _migration_sql()
        sql = re.sub(r"DO \$grants\$.*?\$grants\$;", "", sql, flags=re.S)
        sql = sql.replace("CREATE SCHEMA IF NOT EXISTS made;", "")
        sql = re.sub(r"\bmade\.(\w+)", r"made_\1", sql)
        sql = re.sub(r"WHERE file_id IS NOT NULL", "", sql)
        sql = sql.replace("double precision", "REAL").replace("bytea", "BLOB").replace(
            "bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY", "INTEGER PRIMARY KEY")
        with self._lock:
            self._conn.executescript(sql)

    @contextmanager
    def tx(self) -> Iterator[_Tx]:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN")
            try:
                yield _MemTx(cur)
                cur.execute("COMMIT")
            except BaseException:
                cur.execute("ROLLBACK")
                raise


class _MemTx(_Tx):
    def __init__(self, cur: Any) -> None:
        super().__init__(cur, False)

    def _sql(self, sql: str) -> str:
        return re.sub(r"\bmade\.(\w+)", r"made_\1", sql.replace("{lock}", ""))


def _migration_sql() -> str:
    from pathlib import Path
    path = Path(__file__).resolve().parent / "pg" / "migrations" / "0141_made_store.sql"
    return "\n".join(line for line in path.read_text("utf-8").splitlines()
                     if not line.lstrip().startswith("--"))


# ---------------------------------------------------------------- the store

def _item(row: Optional[Mapping[str, Any]]) -> Optional[dict[str, Any]]:
    if row is None:
        return None
    out = {k: v for k, v in row.items() if k not in ("state", "state_sealed")}
    out["owner_ids"] = json.loads(out.get("owner_ids") or "[]")
    out["meta"] = json.loads(out.get("meta") or "{}")
    out["id"] = out["item_id"]
    return out


_BY_DSN: dict[str, "MadeStore"] = {}
_BY_DSN_LOCK = threading.Lock()
_VERSION_COLS = ("item_id, n, file_id, name, kind, media, size, sha256, made_by, made_by_name, "
                 "source, label, at")


class MadeStore:
    """The store (module doc). ``for_backend`` gives the API's one store."""

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self._lock = threading.RLock()
        self._compacting: set[str] = set()

    @classmethod
    def memory(cls) -> "MadeStore":
        return cls(MemoryEngine())

    @classmethod
    def for_dsn(cls, dsn: Optional[str]) -> "MadeStore":
        """The store in the Postgres database ``dsn``, one per database in a process (one
        pool). Without one: refused (``NoStore``) in a process that serves from Postgres
        (``postgres_served``: production, where made things would otherwise vanish with the
        process); in memory elsewhere (the mock API, a test), said in the log."""
        if not dsn:
            if postgres_served():
                raise NoStore("made things need Postgres here: PLX_PG_DSN is not set")
            LOG.warning("made store: no Postgres configured, made things are kept in memory")
            return cls.memory()
        with _BY_DSN_LOCK:
            held = _BY_DSN.get(dsn)
            if held is None:
                held = _BY_DSN[dsn] = cls(PgEngine(dsn=dsn))
            return held

    @classmethod
    def default(cls) -> "MadeStore":
        """The store of a process outside the API (an Assist job): ``PLX_PG_DSN``'s, or in a
        process that serves from Postgres the database every other store of it uses
        (``operating.pg.config.dsn``)."""
        dsn = os.environ.get("PLX_PG_DSN")
        if not dsn and postgres_served():
            from operating.pg import config
            dsn = config.dsn()
        return cls.for_dsn(dsn)

    @classmethod
    def for_backend(cls, backend: Any) -> "MadeStore":
        """The backend's one store: its Postgres database (``pg_dsn``, a pool of its own:
        writes never wait behind page reads) when it has one, else in memory. Kept on the
        backend, so every route of a process uses the same store."""
        held = getattr(backend, "_made_store", None)
        if isinstance(held, MadeStore):
            return held
        dsn = getattr(backend, "pg_dsn", None)
        store = cls.for_dsn(dsn if isinstance(dsn, str) and dsn else None)
        try:
            setattr(backend, "_made_store", store)
        except AttributeError:
            pass
        return store

    # -- items --

    def create(self, *, kind: str, title: str, owner_key: str, owner_name: str,
               owner_ids: Iterable[str], origin: str, answer_id: Optional[str] = None,
               thread: Optional[str] = None, meta: Optional[Mapping[str, Any]] = None,
               body: Optional[bytes] = None, name: Optional[str] = None, media: str = "",
               source: Optional[str] = None, file_id: Optional[str] = None,
               item_id: Optional[str] = None, at: Optional[float] = None,
               file_kind: str = "") -> dict[str, Any]:
        """A new item, with its first version when ``body`` is given."""
        if kind not in KINDS:
            raise ValueError("kind")
        item_id = item_id or new_id("m")
        t = at if at is not None else now()
        with self.engine.tx() as tx:
            tx.x("INSERT INTO made.items (item_id, kind, title, owner_key, owner_name, owner_ids, "
                 "origin, answer_id, thread, meta, created_at, updated_at) "
                 "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                 (item_id, kind, title, owner_key, owner_name,
                  json.dumps(sorted({i for i in owner_ids if i})), origin, answer_id, thread,
                  json.dumps(dict(meta or {}), sort_keys=True, default=str), t, t))
            if body is not None:
                self._add_version(tx, item_id, body=body, name=name or title, media=media,
                                  by_key=owner_key, by_name=owner_name,
                                  source=source or origin, file_id=file_id, at=t,
                                  kind=file_kind)
        return self.get(item_id) or {}

    def get(self, item_id: str, *, deleted: bool = False) -> Optional[dict[str, Any]]:
        with self.engine.tx() as tx:
            row = _item(tx.one("SELECT * FROM made.items WHERE item_id = ?", (item_id,)))
        if row is None or (row["deleted_at"] is not None and not deleted):
            return None
        return row

    def update_item(self, item_id: str, *, title: Optional[str] = None,
                    link_access: Optional[str] = None, kind: Optional[str] = None,
                    meta: Optional[Mapping[str, Any]] = None, answer_id: Optional[str] = None,
                    thread: Optional[str] = None) -> None:
        """Change an item's title, link access, kind, meta, answer or chat; the access epoch
        moves (a link change decides open sockets again)."""
        sets, args = ["updated_at = ?", "access_epoch = access_epoch + 1"], [now()]
        for col, value in (("title", title), ("answer_id", answer_id), ("thread", thread)):
            if value is not None:
                sets.append(f"{col} = ?")
                args.append(value)
        if link_access is not None:
            if link_access not in LINK_ACCESS:
                raise ValueError("link_access")
            sets.append("link_access = ?")
            args.append(link_access)
        if kind is not None:
            if kind not in KINDS:
                raise ValueError("kind")
            sets.append("kind = ?")
            args.append(kind)
        if meta is not None:
            sets.append("meta = ?")
            args.append(json.dumps(dict(meta), sort_keys=True, default=str))
        with self.engine.tx() as tx:
            tx.x(f"UPDATE made.items SET {', '.join(sets)} WHERE item_id = ?", (*args, item_id))

    def merge_meta(self, item_id: str, *, put: Optional[Mapping[str, Any]] = None,
                   drop: Iterable[str] = ()) -> Optional[dict[str, Any]]:
        """Set the keys of ``put`` and remove those of ``drop`` in an item's meta, read and
        written under the item's row lock (the lock ``append`` writes ``editors`` under), so a
        concurrent change to another key is never lost; the meta after, or None (no item).
        Use it, not ``update_item(meta=...)``, to change some keys of a live item's meta."""
        with self.engine.tx() as tx:
            row = tx.one("SELECT meta FROM made.items WHERE item_id = ?{lock}", (item_id,))
            if row is None:
                return None
            meta = json.loads(row.get("meta") or "{}")
            meta.update(dict(put or {}))
            for key in drop:
                meta.pop(key, None)
            tx.x("UPDATE made.items SET meta = ?, updated_at = ? WHERE item_id = ?",
                 (json.dumps(meta, sort_keys=True, default=str), now(), item_id))
        return meta

    def delete(self, item_id: str) -> None:
        with self.engine.tx() as tx:
            tx.x("UPDATE made.items SET deleted_at = ?, access_epoch = access_epoch + 1 "
                 "WHERE item_id = ?", (now(), item_id))

    def touch(self, item_id: str) -> None:
        with self.engine.tx() as tx:
            tx.x("UPDATE made.items SET updated_at = ? WHERE item_id = ?", (now(), item_id))

    def owned(self, owner_key: str, *, origin: Optional[str] = None) -> list[dict[str, Any]]:
        """The live items ``owner_key`` owns, newest first (``origin``: only those)."""
        sql = "SELECT * FROM made.items WHERE owner_key = ? AND deleted_at IS NULL"
        args: list[Any] = [owner_key]
        if origin is not None:
            sql += " AND origin = ?"
            args.append(origin)
        with self.engine.tx() as tx:
            rows = tx.q(sql + " ORDER BY updated_at DESC", args)
        return [_item(r) for r in rows]  # type: ignore[misc]

    def owned_by_any(self, keys: Iterable[str], *, origin: Optional[str] = None
                     ) -> list[dict[str, Any]]:
        """The live items owned by any of ``keys`` (the reader's session key and verified
        identity keys, as the upload desk names its reader), newest first."""
        wanted = sorted({i for i in keys if isinstance(i, str) and i})
        if not wanted:
            return []
        sql = (f"SELECT * FROM made.items WHERE deleted_at IS NULL AND owner_key IN "
               f"({','.join('?' * len(wanted))})")
        args: list[Any] = list(wanted)
        if origin is not None:
            sql += " AND origin = ?"
            args.append(origin)
        with self.engine.tx() as tx:
            return [_item(r) for r in tx.q(sql + " ORDER BY updated_at DESC", args)
                    ]  # type: ignore[misc]

    def shared_with(self, ids: Iterable[str]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """(item, the access row) for each live item shared with any of ``ids`` (keys or
        addresses), its strongest row once, newest first."""
        wanted = sorted({i for i in ids if i})
        if not wanted:
            return []
        marks = ",".join("?" * len(wanted))
        with self.engine.tx() as tx:
            rows = tx.q(
                f"SELECT a.person_key, a.email, a.name, a.oid, a.role, a.granted_by, "
                f"a.granted_at, i.* FROM made.access a JOIN made.items i ON "
                f"i.item_id = a.item_id WHERE a.revoked_at IS NULL AND i.deleted_at IS NULL AND "
                f"(a.person_key IN ({marks}) OR a.email IN ({marks})) "
                f"ORDER BY i.updated_at DESC", (*wanted, *wanted))
        best: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        for got in rows:
            access = {k: got[k] for k in ("person_key", "email", "name", "oid", "role",
                                           "granted_by", "granted_at")}
            item = _item(got)
            seen = best.get(item["item_id"])  # type: ignore[index]
            if seen is None or RANK[access["role"]] > RANK[seen[1]["role"]]:
                best[item["item_id"]] = (item, access)  # type: ignore[index]
        return sorted(best.values(), key=lambda p: p[0]["updated_at"], reverse=True)

    def role_of(self, item: Mapping[str, Any], ids: Iterable[str]) -> Optional[str]:
        """``owner`` when any of ``ids`` is the item's owner (its key or an id kept with it),
        else the strongest live access row's role for them, else None. The link access is the
        caller's (it needs a signed-in colleague, ``shared_routes.role_of``)."""
        wanted = {i for i in ids if isinstance(i, str) and i}
        if not wanted:
            return None
        if item.get("owner_key") in wanted or set(item.get("owner_ids") or ()) & wanted:
            return "owner"
        best = None
        for a in self.access(str(item["item_id"])):
            if a["person_key"] in wanted or (a.get("email") and a["email"] in wanted):
                if best is None or RANK[a["role"]] > RANK[best]:
                    best = a["role"]
        return best

    # -- versions --

    def _add_version(self, tx: _Tx, item_id: str, *, body: bytes, name: str, media: str,
                     by_key: str, by_name: str, source: str, file_id: Optional[str] = None,
                     label: Optional[str] = None, at: Optional[float] = None,
                     expect_file_id: Optional[str] = None, kind: str = "") -> dict[str, Any]:
        if source not in SOURCES:
            raise ValueError("source")
        row = tx.one("SELECT current_version FROM made.items WHERE item_id = ?{lock}",
                     (item_id,))
        if row is None:
            raise KeyError(item_id)
        if expect_file_id is not None:
            cur = tx.one("SELECT file_id FROM made.versions WHERE item_id = ? AND n = ?",
                         (item_id, int(row["current_version"])))
            if cur is None or cur["file_id"] != expect_file_id:
                raise Overtaken(item_id)
        n = int(row["current_version"]) + 1
        t = at if at is not None else now()
        stored, is_sealed = _seal("made.versions", "body", f"{item_id}|{n}", body)
        tx.x("INSERT INTO made.versions (item_id, n, file_id, name, kind, media, size, sha256, "
             "body, sealed, made_by, made_by_name, source, label, at) "
             "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
             (item_id, n, file_id, name, kind, media, len(body),
              hashlib.sha256(body).hexdigest(), stored, is_sealed, by_key, by_name, source,
              label, t))
        tx.x("UPDATE made.items SET current_version = ?, updated_at = ? WHERE item_id = ?",
             (n, t, item_id))
        if file_id:
            for hook in list(ON_FILE_KEPT):
                try:
                    hook(name, kind, body)
                except Exception as err:  # noqa: BLE001 - the version is kept either way; said
                    LOG.warning("made store: a kept-file hook failed: %s", type(err).__name__)
        return {"item_id": item_id, "n": n, "file_id": file_id, "name": name, "kind": kind,
                "media": media,
                "size": len(body), "sha256": hashlib.sha256(body).hexdigest(),
                "made_by": by_key, "made_by_name": by_name, "source": source, "label": label,
                "at": t}

    def add_version(self, item_id: str, *, body: bytes, name: str, media: str = "",
                    by_key: str, by_name: str = "", source: str,
                    file_id: Optional[str] = None, label: Optional[str] = None,
                    expect_file_id: Optional[str] = None, kind: str = "") -> dict[str, Any]:
        """A new version of ``item_id`` (an Ask follow-up, an inline doc edit, a grid edit,
        ...): every earlier version stays as it was. ``expect_file_id``: only while the
        newest version is that file (one writer: ``Overtaken`` otherwise, nothing written)."""
        with self.engine.tx() as tx:
            return self._add_version(tx, item_id, body=body, name=name, media=media,
                                     by_key=by_key, by_name=by_name, source=source,
                                     file_id=file_id, label=label,
                                     expect_file_id=expect_file_id, kind=kind)

    def version_list(self, item_id: str) -> list[dict[str, Any]]:
        """Every version of ``item_id``, newest first (no content)."""
        with self.engine.tx() as tx:
            return tx.q(f"SELECT {_VERSION_COLS} FROM made.versions WHERE item_id = ? "
                        f"ORDER BY n DESC", (item_id,))

    def version(self, item_id: str, n: Optional[int] = None) -> Optional[dict[str, Any]]:
        """One version's facts (no content); the current one when ``n`` is None."""
        with self.engine.tx() as tx:
            if n is None:
                return tx.one(f"SELECT {_VERSION_COLS} FROM made.versions v WHERE item_id = ? "
                              f"AND n = (SELECT current_version FROM made.items WHERE "
                              f"item_id = v.item_id)", (item_id,))
            return tx.one(f"SELECT {_VERSION_COLS} FROM made.versions WHERE item_id = ? AND "
                          f"n = ?", (item_id, n))

    def body(self, item_id: str, n: Optional[int] = None) -> Optional[bytes]:
        """A version's content (the current one when ``n`` is None), opened when sealed;
        None when there is no such version. Raises ``Unopened`` when the door does not open
        it: decide the reader's access BEFORE calling (this store's rule)."""
        with self.engine.tx() as tx:
            if n is None:
                row = tx.one("SELECT v.n, v.body, v.sealed FROM made.versions v JOIN made.items i "
                             "ON i.item_id = v.item_id AND v.n = i.current_version "
                             "WHERE v.item_id = ?", (item_id,))
            else:
                row = tx.one("SELECT n, body, sealed FROM made.versions WHERE item_id = ? AND "
                             "n = ?", (item_id, n))
        if row is None:
            return None
        return _open("made.versions", "body",
                     [(f"{item_id}|{row['n']}", row["body"], int(row["sealed"]))])[0]

    def restore(self, item_id: str, n: int, *, by_key: str, by_name: str = ""
                ) -> Optional[dict[str, Any]]:
        """A new version holding version ``n``'s content (nothing earlier changes); None when
        there is no version ``n``."""
        old = self.version(item_id, n)
        data = self.body(item_id, n)
        if old is None or data is None:
            return None
        return self.add_version(item_id, body=data, name=old["name"], media=old["media"],
                                by_key=by_key, by_name=by_name, source="restore",
                                file_id=old["file_id"], label=f"restored version {n}",
                                kind=old.get("kind") or "")

    def current_versions(self, item_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        """Each item's current version (no content) and whether it is shared with anyone
        (``shared``: a live access row), for a whole listing in two reads per page."""
        ids = sorted({i for i in item_ids if i})
        out: dict[str, dict[str, Any]] = {}
        for at in range(0, len(ids), READ_PAGE):
            part = ids[at:at + READ_PAGE]
            marks = ",".join("?" * len(part))
            with self.engine.tx() as tx:
                for v in tx.q(f"SELECT {', '.join('v.' + c.strip() for c in _VERSION_COLS.split(','))} "
                              f"FROM made.versions v JOIN made.items i ON i.item_id = v.item_id "
                              f"AND v.n = i.current_version WHERE v.item_id IN ({marks})", part):
                    out[v["item_id"]] = {**v, "shared": False}
                for r in tx.q(f"SELECT DISTINCT item_id FROM made.access WHERE revoked_at IS NULL "
                              f"AND item_id IN ({marks})", part):
                    out.setdefault(r["item_id"], {"shared": False})["shared"] = True
        return out

    def file_versions(self, file_ids: Iterable[str]) -> list[dict[str, Any]]:
        """Every version served by any of ``file_ids`` (content digests): its file kind
        (``file_kind``), name and media type, with its live item's owner, ids and kind
        (``owner_key``, ``owner_ids``, ``kind``: doc, sheet, page or file), ``title``."""
        wanted = sorted({f for f in file_ids if isinstance(f, str) and FILE_ID.fullmatch(f)})
        out: list[dict[str, Any]] = []
        for at in range(0, len(wanted), READ_PAGE):
            part = wanted[at:at + READ_PAGE]
            with self.engine.tx() as tx:
                rows = tx.q(
                    f"SELECT v.item_id, v.n, v.file_id, v.name, v.kind AS file_kind, v.media, "
                    f"v.size, v.sha256, "
                    f"v.made_by, v.source, v.at, i.owner_key, i.owner_ids, i.kind, i.title, "
                    f"i.origin, i.current_version, i.meta FROM made.versions v JOIN made.items i ON "
                    f"i.item_id = v.item_id WHERE i.deleted_at IS NULL AND v.file_id IN "
                    f"({','.join('?' * len(part))})", part)
            for r in rows:
                r["owner_ids"] = json.loads(r.get("owner_ids") or "[]")
                r["meta"] = json.loads(r.get("meta") or "{}")
                out.append(r)
        return out

    def file_item(self, owner_ids: Iterable[str], file_id: str) -> Optional[dict[str, Any]]:
        """The live item one of ``owner_ids`` owns whose version is served by ``file_id``
        (the newest such), or None."""
        wanted = {i for i in owner_ids if isinstance(i, str) and i}
        best = None
        for v in self.file_versions((file_id,)):
            if v["owner_key"] in wanted or set(v["owner_ids"]) & wanted:
                if best is None or v["at"] > best["at"]:
                    best = v
        return self.get(best["item_id"]) if best is not None else None

    def file_bytes_by_id(self, file_id: str) -> Optional[bytes]:
        """The content served by ``file_id``, from any version holding it (the digest names
        the content). Decide the reader's access first."""
        found = self.file_versions((file_id,))
        if not found:
            return None
        v = found[0]
        return self.body(v["item_id"], int(v["n"]))

    def replace_newest(self, item_id: str, n: int, *, body: bytes, name: str,
                       label: Optional[str] = None) -> None:
        """Version ``n``'s content replaced: only the item's newest version, by the rule of
        a store that keeps one version per sitting (``operator_api.living_docs``: edits by
        the same person within the sitting are that version). ``ValueError`` for any other."""
        with self.engine.tx() as tx:
            row = tx.one("SELECT current_version FROM made.items WHERE item_id = ?{lock}",
                         (item_id,))
            if row is None or int(row["current_version"]) != n:
                raise ValueError("only the newest version is the sitting's")
            stored, is_sealed = _seal("made.versions", "body", f"{item_id}|{n}", body)
            tx.x("UPDATE made.versions SET body = ?, sealed = ?, size = ?, sha256 = ?, name = ?, "
                 "label = ?, at = ? WHERE item_id = ? AND n = ?",
                 (stored, is_sealed, len(body), hashlib.sha256(body).hexdigest(), name, label,
                  now(), item_id, n))
            tx.x("UPDATE made.items SET updated_at = ? WHERE item_id = ?", (now(), item_id))

    # -- working state --

    def put_state(self, item_id: str, data: bytes) -> None:
        """The item's working state (a living doc with its comments), sealed as content."""
        stored, is_sealed = _seal("made.items", "state", item_id, data)
        with self.engine.tx() as tx:
            tx.x("UPDATE made.items SET state = ?, state_sealed = ?, updated_at = ? "
                 "WHERE item_id = ?", (stored, is_sealed, now(), item_id))

    def state(self, item_id: str) -> Optional[bytes]:
        with self.engine.tx() as tx:
            row = tx.one("SELECT state, state_sealed FROM made.items WHERE item_id = ? AND "
                         "deleted_at IS NULL", (item_id,))
        if row is None or row["state"] is None:
            return None
        return _open("made.items", "state", [(item_id, row["state"],
                                              int(row["state_sealed"]))])[0]

    @contextmanager
    def locked(self, key: str) -> Iterator[None]:
        """One writer of ``key`` at a time, across every API process (in memory, this process's lock)."""
        if not getattr(self.engine, "pg", False):
            with self._lock:
                yield
            return
        # a connection of its own, outside the pool: the block's own reads and writes borrow
        # the pool's, so lock holders never starve them (a pool of 4, 4 writers: a deadlock)
        from operating.pg import pool as pg_pool
        conn = pg_pool.connect(self.engine.dsn, autocommit=True)
        try:
            conn.execute("SELECT pg_advisory_lock(hashtext(%s))", ("made:" + key,))
            yield
        finally:
            conn.close()      # ends the session: the lock goes with it

    # -- access --

    def grant(self, item_id: str, *, person_key: str, email: str, name: str, oid: str,
              role: str, granted_by: str) -> None:
        if role not in ROLES:
            raise ValueError("role")
        t = now()
        with self.engine.tx() as tx:
            tx.x("INSERT INTO made.access (item_id, person_key, email, name, oid, role, "
                 "granted_by, granted_at, revoked_at) VALUES (?,?,?,?,?,?,?,?,NULL) "
                 "ON CONFLICT (item_id, person_key) DO UPDATE SET email = excluded.email, "
                 "name = excluded.name, oid = excluded.oid, role = excluded.role, "
                 "granted_by = excluded.granted_by, granted_at = excluded.granted_at, "
                 "revoked_at = NULL",
                 (item_id, person_key, email, name, oid, role, granted_by, t))
            tx.x("UPDATE made.items SET access_epoch = access_epoch + 1, updated_at = ? "
                 "WHERE item_id = ?", (t, item_id))

    def revoke(self, item_id: str, person_key: str) -> bool:
        with self.engine.tx() as tx:
            n = tx.x("UPDATE made.access SET revoked_at = ? WHERE item_id = ? AND "
                     "person_key = ? AND revoked_at IS NULL", (now(), item_id, person_key))
            tx.x("UPDATE made.items SET access_epoch = access_epoch + 1 WHERE item_id = ?",
                 (item_id,))
        return n > 0

    def access_epoch(self, item_id: str) -> Optional[int]:
        """Moves on every grant, revocation, link change and deletion, in every process."""
        with self.engine.tx() as tx:
            row = tx.one("SELECT access_epoch, deleted_at FROM made.items WHERE item_id = ?",
                         (item_id,))
        return None if row is None else int(row["access_epoch"]) + (
            1 if row["deleted_at"] is not None else 0)

    def access(self, item_id: str) -> list[dict[str, Any]]:
        with self.engine.tx() as tx:
            return tx.q("SELECT person_key, email, name, oid, role, granted_at FROM made.access "
                        "WHERE item_id = ? AND revoked_at IS NULL ORDER BY granted_at",
                        (item_id,))

    # -- co-editing log --

    def append(self, item_id: str, author_key: str, author_name: str, data: bytes, *,
               check: Optional[Callable[[bytes, int], None]] = None) -> int:
        """Store one update; its seq. ``check(data, item_bytes)`` refuses it (raising) before
        anything is written."""
        with self.engine.tx() as tx:
            row = tx.one("SELECT seq, bytes, meta FROM made.items WHERE item_id = ?{lock}",
                         (item_id,))
            if row is None:
                raise KeyError(item_id)
            if check is not None:
                check(data, int(row["bytes"]))
            seq, t = int(row["seq"]) + 1, now()
            stored, is_sealed = _seal("made.updates", "data", f"{item_id}|{seq}", data)
            tx.x("INSERT INTO made.updates (item_id, seq, at, author_key, author_name, data, "
                 "sealed) VALUES (?,?,?,?,?,?,?)",
                 (item_id, seq, t, author_key, author_name, stored, is_sealed))
            tx.x("UPDATE made.items SET seq = ?, bytes = bytes + ?, updated_at = ? "
                 "WHERE item_id = ?", (seq, len(data), t, item_id))
            # who wrote to it, by key, kept on the item (``compact`` merges the updates away
            # and keeps author names only): written once per writer, in this same lock
            meta = json.loads(row.get("meta") or "{}")
            editors = meta.get(EDITORS) if isinstance(meta.get(EDITORS), list) else []
            if author_key and author_key not in editors:
                meta[EDITORS] = [*editors, author_key]
                tx.x("UPDATE made.items SET meta = ? WHERE item_id = ?",
                     (json.dumps(meta, sort_keys=True, default=str), item_id))
        return seq

    def written_by(self, author_key: str, item_ids: Iterable[str]) -> dict[str, float]:
        """Which of ``item_ids`` ``author_key`` wrote to (a co-editing update, kept on the item
        as ``meta.editors`` and, for updates not yet merged, in ``made.updates``; or a version
        they made), each with the item's last change."""
        ids = sorted({i for i in item_ids if i})
        out: dict[str, float] = {}
        if not author_key:
            return out
        for at in range(0, len(ids), READ_PAGE):
            part = ids[at:at + READ_PAGE]
            marks = ",".join("?" * len(part))
            with self.engine.tx() as tx:
                rows = tx.q(f"SELECT item_id, meta, updated_at FROM made.items "
                            f"WHERE item_id IN ({marks})", part)
                wrote = {r["item_id"] for r in tx.q(
                    f"SELECT DISTINCT item_id FROM made.updates WHERE author_key = ? AND "
                    f"item_id IN ({marks})", [author_key, *part])}
                wrote |= {r["item_id"] for r in tx.q(
                    f"SELECT DISTINCT item_id FROM made.versions WHERE made_by = ? AND "
                    f"item_id IN ({marks})", [author_key, *part])}
            for r in rows:
                meta = json.loads(r.get("meta") or "{}")
                if r["item_id"] in wrote or author_key in (meta.get(EDITORS) or ()):
                    out[r["item_id"]] = float(r["updated_at"])
        return out

    def last_seq(self, item_id: str) -> int:
        with self.engine.tx() as tx:
            row = tx.one("SELECT seq FROM made.items WHERE item_id = ?", (item_id,))
        return int(row["seq"]) if row is not None else 0

    def head_seq(self, item_id: str) -> int:
        with self.engine.tx() as tx:
            row = tx.one("SELECT seq FROM made.heads WHERE item_id = ?", (item_id,))
        return int(row["seq"]) if row is not None else 0

    def updates(self, item_id: str, after: int = 0, upto: Optional[int] = None
                ) -> list[tuple[int, bytes]]:
        """The stored (not yet compacted) updates after ``after`` up to ``upto``, in order."""
        return list(self._tail(item_id, after, upto))

    def _tail(self, item_id: str, after: int, upto: Optional[int] = None
              ) -> Iterator[tuple[int, bytes]]:
        last = after
        while True:     # a page at a time, so a long tail is never held whole
            with self.engine.tx() as tx:
                rows = tx.q("SELECT seq, data, sealed FROM made.updates WHERE item_id = ? AND "
                            "seq > ? AND seq <= ? ORDER BY seq LIMIT ?",
                            (item_id, last, upto if upto is not None else 2**62, READ_PAGE))
            opened = _open("made.updates", "data",
                           [(f"{item_id}|{r['seq']}", r["data"], int(r["sealed"])) for r in rows])
            for r, data in zip(rows, opened):
                yield int(r["seq"]), data
            if len(rows) < READ_PAGE:
                return
            last = int(rows[-1]["seq"])

    def _head(self, item_id: str) -> Optional[tuple[int, bytes]]:
        with self.engine.tx() as tx:
            row = tx.one("SELECT seq, data, sealed FROM made.heads WHERE item_id = ?", (item_id,))
        if row is None:
            return None
        data = _open("made.heads", "data", [(f"{item_id}|{row['seq']}", row["data"],
                                             int(row["sealed"]))])[0]
        return int(row["seq"]), data

    def history(self, item_id: str, since: int = 0) -> Iterator[tuple[int, bytes]]:
        """What a client that holds everything up to ``since`` lacks: the compacted head (one
        merged update) when ``since`` is before it, then every stored update after."""
        head = self._head(item_id)
        after = since
        head_seq = head[0] if head is not None else 0
        if head is not None and since < head_seq:
            yield head
            after = head_seq
        yield from self._tail(item_id, after)
        # a compaction meanwhile (any process) may have merged rows not read yet into the
        # head: the new head then goes too (applying an update twice changes nothing)
        again = self._head(item_id)
        if again is not None and again[0] > max(head_seq, since):
            yield again

    def compact_due(self, item_id: str, count: int, size: int) -> bool:
        with self.engine.tx() as tx:
            row = tx.one("SELECT COUNT(*) AS n, COALESCE(SUM(LENGTH(data)), 0) AS b FROM "
                         "made.updates WHERE item_id = ?", (item_id,))
        return int(row["n"]) >= count or int(row["b"]) >= size  # type: ignore[index]

    def compact(self, item_id: str, merge: Callable[[Sequence[bytes]], bytes]) -> int:
        """Merge the stored updates into one segment per version point (each editing session,
        cut also at each named mark) and the head into one update; the merged updates are
        removed. Returns the updates merged (0: another process merged meanwhile)."""
        with self._lock:
            if item_id in self._compacting:
                return 0
            self._compacting.add(item_id)
        try:
            with self.engine.tx() as tx:
                meta = tx.q("SELECT seq, at, author_name FROM made.updates WHERE item_id = ? "
                            "ORDER BY seq", (item_id,))
                named = {int(r["seq"]) for r in tx.q(
                    "SELECT seq FROM made.marks WHERE item_id = ?", (item_id,))}
            head = self._head(item_id)
            if not meta:
                return 0
            pieces: list[list[dict[str, Any]]] = []
            for r in meta:
                if not pieces or r["at"] - pieces[-1][-1]["at"] > SESSION_GAP_SECONDS \
                        or int(pieces[-1][-1]["seq"]) in named:
                    pieces.append([])
                pieces[-1].append(r)
            segments = []
            for piece in pieces:
                lo, hi = int(piece[0]["seq"]), int(piece[-1]["seq"])
                data = merge([d for _s, d in self._tail(item_id, lo - 1, hi)])
                authors = list(dict.fromkeys(r["author_name"] for r in piece))
                segments.append((lo, hi, piece[-1]["at"], authors, len(piece), data))
            new_head = merge([*([head[1]] if head is not None else []),
                              *(seg[5] for seg in segments)])
            upto = segments[-1][1]
            with self.engine.tx() as tx:
                # compare and set: another process merged this item since we read it; writing
                # our head would replace theirs with one lacking what they removed: refused
                tx.one("SELECT item_id FROM made.items WHERE item_id = ?{lock}", (item_id,))
                now_head = tx.one("SELECT seq FROM made.heads WHERE item_id = ?", (item_id,))
                if (int(now_head["seq"]) if now_head else 0) != (head[0] if head else 0):
                    LOG.info("made store: %s was merged meanwhile; this merge dropped", item_id)
                    return 0
                for lo, hi, at, authors, n, data in segments:
                    stored, is_sealed = _seal("made.segments", "data", f"{item_id}|{hi}", data)
                    tx.x("DELETE FROM made.segments WHERE item_id = ? AND seq_to = ?",
                         (item_id, hi))
                    tx.x("INSERT INTO made.segments (item_id, seq_from, seq_to, at_to, authors, "
                         "updates, data, sealed) VALUES (?,?,?,?,?,?,?,?)",
                         (item_id, lo, hi, at, json.dumps(authors), n, stored, is_sealed))
                stored, is_sealed = _seal("made.heads", "data", f"{item_id}|{upto}", new_head)
                tx.x("DELETE FROM made.heads WHERE item_id = ?", (item_id,))
                tx.x("INSERT INTO made.heads (item_id, seq, data, sealed) VALUES (?,?,?,?)",
                     (item_id, upto, stored, is_sealed))
                tx.x("DELETE FROM made.updates WHERE item_id = ? AND seq <= ?", (item_id, upto))
                tx.x("UPDATE made.items SET bytes = (SELECT COALESCE(SUM(LENGTH(data)), 0) FROM "
                     "made.updates WHERE item_id = ?) + (SELECT COALESCE(SUM(LENGTH(data)), 0) "
                     "FROM made.segments WHERE item_id = ?) + (SELECT COALESCE(SUM(LENGTH("
                     "data)), 0) FROM made.heads WHERE item_id = ?) WHERE item_id = ?",
                     (item_id, item_id, item_id, item_id))
            return len(meta)
        finally:
            with self._lock:
                self._compacting.discard(item_id)

    def name_mark(self, item_id: str, label: str, author_key: str, author_name: str) -> int:
        """A named version point of the co-editing log at its last seq."""
        seq = self.last_seq(item_id)
        with self.engine.tx() as tx:
            tx.x("DELETE FROM made.marks WHERE item_id = ? AND seq = ? AND label = ?",
                 (item_id, seq, label))
            tx.x("INSERT INTO made.marks (item_id, seq, label, author_key, author_name, at) "
                 "VALUES (?,?,?,?,?,?)", (item_id, seq, label, author_key, author_name, now()))
        return seq

    def timeline(self, item_id: str, before: Optional[int] = None, limit: int = 100
                 ) -> tuple[list[dict[str, Any]], Optional[int]]:
        """The co-editing log's versions, a page newest first, and the ``before`` of the next
        page or None: each editing session ends in one (compacted ones as their segments),
        with who edited in it; a named mark is its label at its seq. Every version is on some
        page; a seq is never split across pages."""
        top = before if before is not None else 2**62
        with self.engine.tx() as tx:
            segs = tx.q("SELECT seq_to, at_to, authors, updates FROM made.segments WHERE "
                        "item_id = ? AND seq_to < ?", (item_id, top))
            rows = tx.q("SELECT seq, at, author_name FROM made.updates WHERE item_id = ? AND "
                        "seq < ? ORDER BY seq", (item_id, top))
            named = tx.q("SELECT seq, label, author_name, at FROM made.marks WHERE item_id = ? "
                         "AND seq < ?", (item_id, top))
        out = [{"seq": int(g["seq_to"]), "at": iso(g["at_to"]),
                "authors": json.loads(g["authors"]), "label": None, "updates": int(g["updates"])}
               for g in segs]
        sessions: list[dict[str, Any]] = []
        for r in rows:
            cur = sessions[-1] if sessions else None
            if cur is None or r["at"] - cur["_last"] > SESSION_GAP_SECONDS:
                cur = {"seq": int(r["seq"]), "_last": r["at"], "authors": [], "updates": 0}
                sessions.append(cur)
            cur["seq"], cur["_last"] = int(r["seq"]), r["at"]
            cur["updates"] += 1
            if r["author_name"] not in cur["authors"]:
                cur["authors"].append(r["author_name"])
        out += [{"seq": c["seq"], "at": iso(c["_last"]), "authors": c["authors"],
                 "label": None, "updates": c["updates"]} for c in sessions]
        out += [{"seq": int(n["seq"]), "at": iso(n["at"]), "authors": [n["author_name"]],
                 "label": n["label"], "updates": 0} for n in named]
        out.sort(key=lambda v: (v["seq"], v["label"] is not None), reverse=True)
        page = out[:limit]
        while page and len(page) < len(out) and out[len(page)]["seq"] == page[-1]["seq"]:
            page.append(out[len(page)])
        return page, (page[-1]["seq"] if len(page) < len(out) else None)

    def state_at(self, item_id: str, seq: int) -> Optional[Iterator[bytes]]:
        """The co-edited item at version point ``seq`` as updates to apply in order (a page at
        a time); None when ``seq`` is no version point (inside a compacted session)."""
        head = self.head_seq(item_id)
        with self.engine.tx() as tx:
            ok = seq > head or seq == 0 or tx.one(
                "SELECT 1 AS x FROM made.segments WHERE item_id = ? AND seq_to = ? UNION "
                "SELECT 1 AS x FROM made.marks WHERE item_id = ? AND seq = ?",
                (item_id, seq, item_id, seq)) is not None
        if not ok:
            return None

        def gen() -> Iterator[bytes]:
            if seq > head:
                yield from (d for s, d in self.history(item_id, 0) if s <= seq)
                return
            last = 0
            while True:
                with self.engine.tx() as tx:
                    rows = tx.q("SELECT seq_to, data, sealed FROM made.segments WHERE "
                                "item_id = ? AND seq_to > ? AND seq_to <= ? ORDER BY seq_to "
                                "LIMIT ?", (item_id, last, seq, READ_PAGE))
                yield from _open("made.segments", "data", [
                    (f"{item_id}|{r['seq_to']}", r["data"], int(r["sealed"])) for r in rows])
                if len(rows) < READ_PAGE:
                    return
                last = int(rows[-1]["seq_to"])
        return gen()

    # -- figures --

    def add_figure(self, item_id: str, *, answer_id: str, answer_owner: str, part: str,
                   payload: Mapping[str, Any], added_by: str) -> str:
        fid = new_id("fig")
        with self.engine.tx() as tx:
            tx.x("INSERT INTO made.figures (item_id, figure_id, answer_id, answer_owner, part, "
                 "payload, added_by, added_at) VALUES (?,?,?,?,?,?,?,?)",
                 (item_id, fid, answer_id, answer_owner, part,
                  json.dumps(payload, default=str), added_by, now()))
        return fid

    def figure(self, item_id: str, figure_id: str) -> Optional[dict[str, Any]]:
        with self.engine.tx() as tx:
            row = tx.one("SELECT * FROM made.figures WHERE item_id = ? AND figure_id = ?",
                         (item_id, figure_id))
        if row is None:
            return None
        row["payload"] = json.loads(row["payload"])
        return row

    # -- comments and notices --

    def add_comment(self, item_id: str, *, parent_id: Optional[str], anchor: Optional[str],
                    author_key: str, author_name: str, body: str, mentions: Sequence[str]
                    ) -> dict[str, Any]:
        cid = new_id("c")
        t = now()
        with self.engine.tx() as tx:
            tx.x("INSERT INTO made.comments (id, item_id, parent_id, anchor, author_key, "
                 "author_name, body, mentions, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                 (cid, item_id, parent_id, anchor, author_key, author_name, body,
                  json.dumps(list(mentions)), t))
            tx.x("UPDATE made.items SET updated_at = ? WHERE item_id = ?", (t, item_id))
        return self.comment(cid) or {}

    def comment(self, comment_id: str) -> Optional[dict[str, Any]]:
        with self.engine.tx() as tx:
            row = tx.one("SELECT * FROM made.comments WHERE id = ?", (comment_id,))
        return _comment(row) if row is not None else None

    def comments(self, item_id: str) -> list[dict[str, Any]]:
        with self.engine.tx() as tx:
            rows = tx.q("SELECT * FROM made.comments WHERE item_id = ? AND deleted_at IS NULL "
                        "ORDER BY created_at", (item_id,))
        return [_comment(r) for r in rows]

    def edit_comment(self, comment_id: str, *, body: Optional[str] = None,
                     resolved: Optional[bool] = None, deleted: bool = False) -> None:
        sets: list[str] = []
        args: list[Any] = []
        if body is not None:
            sets += ["body = ?", "edited_at = ?"]
            args += [body, now()]
        if resolved is not None:
            sets.append("resolved_at = ?")
            args.append(now() if resolved else None)
        if deleted:
            sets.append("deleted_at = ?")
            args.append(now())
        if sets:
            with self.engine.tx() as tx:
                tx.x(f"UPDATE made.comments SET {', '.join(sets)} WHERE id = ?",
                     (*args, comment_id))

    def notify(self, *, recipient_key: str, recipient_email: str, item_id: str,
               comment_id: Optional[str], kind: str, actor_name: str, snippet: str) -> None:
        with self.engine.tx() as tx:
            tx.x("INSERT INTO made.notices (id, recipient_key, recipient_email, item_id, "
                 "comment_id, kind, actor_name, snippet, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                 (new_id("n"), recipient_key, recipient_email or None, item_id, comment_id,
                  kind, actor_name, snippet, now()))

    def notices(self, ids: Iterable[str]) -> list[dict[str, Any]]:
        wanted = sorted({i for i in ids if i})
        if not wanted:
            return []
        marks = ",".join("?" * len(wanted))
        with self.engine.tx() as tx:
            return tx.q(f"SELECT * FROM made.notices WHERE recipient_key IN ({marks}) OR "
                        f"recipient_email IN ({marks}) ORDER BY created_at DESC",
                        (*wanted, *wanted))

    def mark_read(self, ids: Iterable[str], notice_ids: Optional[Sequence[str]]) -> int:
        wanted = sorted({i for i in ids if i})
        if not wanted:
            return 0
        marks = ",".join("?" * len(wanted))
        where = (f"(recipient_key IN ({marks}) OR recipient_email IN ({marks})) "
                 f"AND read_at IS NULL")
        args: list[Any] = [*wanted, *wanted]
        if notice_ids is not None:
            if not notice_ids:
                return 0
            where += f" AND id IN ({','.join('?' * len(notice_ids))})"
            args += list(notice_ids)
        with self.engine.tx() as tx:
            return tx.x(f"UPDATE made.notices SET read_at = ? WHERE {where}", (now(), *args))


def _comment(row: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(row)
    out["mentions"] = json.loads(out.get("mentions") or "[]")
    return out


__all__ = ["FILE_ID", "KINDS", "LINK_ACCESS", "MadeStore", "MemoryEngine", "NoStore",
           "Overtaken", "postgres_served",
           "PgEngine", "RANK",
           "ROLES", "SOURCES", "Unopened", "file_id_of", "iso", "new_id", "now"]
