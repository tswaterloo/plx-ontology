"""What a business view's build read of the links, measured while it builds (the refresh's
precise staleness: ``business_views_access.moved_since``).

A view is rebuilt when a record of a type it reads moved. A feed ``l`` row (only a link at
that record changed) moves a view's rows only when the changed link is of a type the build
read. Which link types a build read is recorded here, never declared by hand:

* every statement any connection of the build process runs while a view builds is seen
  (psycopg's cursors, hooked once per process: the Reader's connection, a module's own
  connection, a worker's): one that reads the link tables (``links``, ``link_rows``) makes
  the view a reader of every link type (``ALL``), unless it is the Reader's typed read
  (``attributed``: ``Reader.link_rows`` names the types it reads);
* what a cache on the Reader computed for an earlier view (``Reader.memo``, its removal and
  hidden sets) is merged into every view that takes it from the cache (``cached``), and the
  link types a view takes from the Reader's link cache are its reads too (``took_links``).

Fail closed: a view whose reads were not measured, or that read a link table any other way,
reads every link type, which is the refresh's rule before this module.

**Probes** (what a build read of the other business views, not only which): a plain read of
a client-side cursor naming another view is kept as a *probe*, its statement, its parameters
and a digest of the rows it gave the build (an order-free sum of each row's hash). A view
reads another view's rows only through its statements, so while every statement of a build
that named view ``V`` is a probe and each gives the same rows now, ``V``'s change since
(an in-place mail update, a customer rename elsewhere) cannot have moved the view's rows:
``probes_same`` replays them read-only. Anything else naming ``V`` (a write, a server cursor,
a stream or copy, parameters that do not survive JSON, a statement read twice with two
answers, a statement also naming the view itself, work handed elsewhere) leaves ``V``
unprobed and the refresh's time rule stands for it (``inputs_moved``)."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator, Optional

# a statement naming a link table (the served ``links`` view, its ``link_rows`` table)
LINK_SQL = re.compile(r"\b(?:link_rows|links)\b", re.IGNORECASE)
# a statement naming a table of the business views' schema: another view read as an input
# (``business_views.SCHEMA``; set by ``hook``)
# (bare ``biz.view``, ``biz."view"`` or quoted whole as ``psycopg.sql.Identifier("biz", view)``
# renders it: ``"biz"."view"``)
VIEW_SQL = re.compile(r'(?:\bbiz|"biz")\."?([a-z_][a-z0-9_]*)', re.IGNORECASE)
ALL = "*"


@dataclass(eq=False)   # each measure is itself: two empty ones are never the same entry
class Reads:
    """One view's (or one cache entry's) measured link reads."""

    link_types: set[str] = field(default_factory=set)
    every_link: bool = False
    # the business-view tables its statements named (``views``: those that are views)
    tables: set[str] = field(default_factory=set)
    # the first statements read as every link type (said: what to type next)
    untyped: list[str] = field(default_factory=list)
    # part of what it measured was read by another process (``elsewhere``): its tables are
    # not all known
    elsewhere: bool = False
    # the statements naming another view whose rows it took, by ``Probe.key``
    probes: dict[str, "Probe"] = field(default_factory=dict)
    # the views named by a statement that is no probe (module doc): judged by time only
    unprobed: set[str] = field(default_factory=set)

    def merge(self, other: "Reads") -> None:
        self.link_types |= other.link_types
        self.every_link = self.every_link or other.every_link
        self.tables |= other.tables
        self.elsewhere = self.elsewhere or other.elsewhere
        self.untyped.extend(other.untyped[:max(0, 3 - len(self.untyped))])
        self.unprobed |= other.unprobed
        for p in other.probes.values():
            self.add(p)

    def add(self, probe: "Probe") -> None:
        """A probe taken; the same statement read twice with two answers probes nothing."""
        had = self.probes.get(probe.key)
        if had is not None and had.digest != probe.digest:
            self.unprobed |= set(probe.views)
        self.probes.setdefault(probe.key, probe)

    def probed(self, known: Any, own: str) -> list[str]:
        """The other views this build read only through probes (``probes_same`` may judge
        them); none when part of the build ran elsewhere."""
        if self.elsewhere:
            return []
        unprobed = set(self.unprobed)
        for p in self.probes.values():
            if own in p.views:   # also reads the view itself: moves with its own rebuild
                unprobed |= set(p.views)
        covered = {v for p in self.probes.values() for v in p.views}
        return [v for v in self.views(known, own) if v in covered and v not in unprobed]

    def views(self, known: Any, own: str) -> list[str]:
        """The other business views it read (``known``: every view's name)."""
        return sorted(t for t in self.tables if t in known and t != own)

    def note(self) -> Any:
        """As kept in the view's state notes (``read_links``)."""
        return ALL if self.every_link else sorted(self.link_types)


@dataclass(frozen=True)
class Probe:
    """One statement's read of other views (module doc): replayed as recorded."""

    sql: str
    params: Any          # JSON: a list (positional) or an object (named), or None
    client: bool         # bound client side (``psycopg.ClientCursor``)
    views: tuple[str, ...]
    digest: str
    rows: int

    @property
    def key(self) -> str:
        return key(self.sql, self.params, self.client)


def key(sql: str, params: Any, client: bool) -> str:
    raw = json.dumps([sql, params, client], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


_NOT_PLAIN = object()


def _plain(value: Any) -> Any:
    """``value`` as JSON that binds the same again, or ``_NOT_PLAIN``."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else _NOT_PLAIN
    if isinstance(value, (list, tuple)):
        out = [_plain(v) for v in value]
        return _NOT_PLAIN if any(v is _NOT_PLAIN for v in out) else out
    return _NOT_PLAIN


def _params(params: Any) -> Any:
    if params is None:
        return None
    if isinstance(params, dict):
        if not all(isinstance(k, str) for k in params):
            return _NOT_PLAIN
        out = {k: _plain(v) for k, v in params.items()}
        return _NOT_PLAIN if any(v is _NOT_PLAIN for v in out.values()) else out
    if isinstance(params, (list, tuple)):
        return _plain(params)
    return _NOT_PLAIN


def _norm(value: Any) -> Any:
    """A loaded value as every connection reads it (a time in UTC whatever the session's
    zone; containers element by element)."""
    if isinstance(value, dt.datetime) and value.tzinfo is not None:
        return value.astimezone(dt.timezone.utc)
    if isinstance(value, (list, tuple)):
        return tuple(_norm(v) for v in value)
    if isinstance(value, dict):
        return tuple(sorted((str(k), _norm(v)) for k, v in value.items()))
    return value


def digest_rows(rows: Iterable[Any]) -> tuple[str, int]:
    """(digest, count) of ``rows`` whatever their order: the sum of each row's SHA-256."""
    total, n = 0, 0
    for row in rows:
        vals = tuple(row.values()) if isinstance(row, dict) else tuple(row)
        h = hashlib.sha256(repr(_norm(vals)).encode("utf-8")).digest()
        total = (total + int.from_bytes(h, "big")) % (1 << 256)
        n += 1
    return f"{n}:{total:064x}", n


def _known() -> frozenset[str]:
    from operating.pg import business_views as bv
    return frozenset(bv.VIEWS)


# the open measures: process-wide, so a statement any thread runs is seen by every one (two
# measured at once each count the other's reads: more link types, never fewer)
_OPEN: list[Reads] = []
_LOCK = threading.Lock()
# the typed read in progress: per thread (a typed read's statement run on another thread
# is seen as reading every link type: more, never fewer)
_LOCAL = threading.local()


def _open() -> tuple[Reads, ...]:
    with _LOCK:
        return tuple(_OPEN)


def seen(sql: Any) -> set[str]:
    """A statement run by this process: a link table read attributed to the typed read in
    progress, or else to every link type, in every open measure. Returns the business-view
    tables it names while a measure is open (empty otherwise)."""
    stack = _open()
    if not stack or getattr(_LOCAL, "unseen", False):
        return set()
    text = sql if isinstance(sql, str) else str(sql)
    named = {m.lower() for m in VIEW_SQL.findall(text)}
    if named:
        for reads in stack:
            reads.tables |= named
    if not LINK_SQL.search(text):
        return named
    typed = getattr(_LOCAL, "typed", None)
    for reads in stack:
        if typed is not None:
            reads.link_types |= typed
        else:
            reads.every_link = True
            if len(reads.untyped) < 3:
                reads.untyped.append(" ".join(str(sql).split())[:240])
    return named


def _unprobed(views: Iterable[str]) -> None:
    got = set(views)
    with _LOCK:
        for reads in _OPEN:
            reads.unprobed |= got


def _probe(cur: Any, text: str, params: Any, views: set[str]) -> None:
    """After a client-side cursor's ``execute`` named ``views``: its rows digested and the
    cursor put back at its first row (the caller reads them as if untouched), else the views
    are unprobed (module doc)."""
    import psycopg
    plain = _params(params)
    if (plain is _NOT_PLAIN or cur.description is None or len(getattr(cur, "_results", ())) > 1
            or cur.pgresult is None):
        _unprobed(views)
        return
    got, rows = digest_rows(iter(cur.fetchone, None))
    if rows:   # back to the first row (none read: still there; psycopg refuses 0 of 0)
        cur.scroll(0, "absolute")
    probe = Probe(text, plain, isinstance(cur, psycopg.ClientCursor), tuple(sorted(views)),
                  got, rows)
    with _LOCK:
        for reads in _OPEN:
            reads.add(probe)


@contextmanager
def measure() -> Iterator[Reads]:
    """What the statements run inside read (nested measures each see them all)."""
    reads = Reads()
    with _LOCK:
        _OPEN.append(reads)
    try:
        yield reads
    finally:
        with _LOCK:
            _OPEN.remove(reads)


@contextmanager
def unseen() -> Iterator[None]:
    """The statements this thread runs inside are no measure's: a reader's own bookkeeping
    of the views (the inputs stamp the measured reads are judged by), never what is read."""
    before = getattr(_LOCAL, "unseen", False)
    _LOCAL.unseen = True
    try:
        yield
    finally:
        _LOCAL.unseen = before


def elsewhere() -> None:
    """Work handed to another process (its statements are not seen here): every open
    measure is marked as not knowing all it read."""
    for open_reads in _open():
        open_reads.elsewhere = True


@contextmanager
def attributed(link_types: Iterable[str]) -> Iterator[None]:
    """The statements run inside are the typed read of ``link_types`` (``Reader.link_rows``)."""
    before = getattr(_LOCAL, "typed", None)
    _LOCAL.typed = frozenset(link_types) | (before or frozenset())
    try:
        yield
    finally:
        _LOCAL.typed = before


def took_links(link_types: Iterable[str]) -> None:
    """A view took these link types' rows (``Reader.link_rows``: read now or taken from
    its cache, where no statement runs): counted in every open measure."""
    took = set(link_types)
    for open_reads in _open():
        open_reads.link_types |= took


def cached(store: dict, key: Any, make: Any) -> Any:
    """``store[key]``, made once with its reads kept beside it (``store`` holds (value,
    reads)); every take, the first and the later ones, merges those reads into the open
    measures: a cache never hides from a view what its value was read from."""
    got = store.get(key)
    if got is None:
        with measure() as reads:
            value = make()
        store[key] = got = (value, reads)
    for open_reads in _open():
        open_reads.merge(got[1])
    return got[0]


_HOOKED = False


def hook() -> None:
    """Every psycopg statement of this process seen (``seen``) while a measure is open; once
    per process (a no-op outside a measure)."""
    global _HOOKED, VIEW_SQL
    from operating.pg import business_views as bv
    schema = re.escape(bv.SCHEMA)
    VIEW_SQL = re.compile(rf'(?:\b{schema}|"{schema}")\."?([a-z_][a-z0-9_]*)', re.IGNORECASE)
    if _HOOKED:
        return
    import psycopg

    def wrap(cls: Any, name: str) -> None:
        real = getattr(cls, name, None)
        if real is None or getattr(real, "_plx_reads", False):
            return

        probing = cls is psycopg.Cursor and name == "execute"

        def call(self: Any, query: Any, *args: Any, **kwargs: Any) -> Any:
            text = query if isinstance(query, str) else _text(query, self)
            named = seen(text) if _open() else set()
            views = named & _known() if named else set()
            got = real(self, query, *args, **kwargs)
            if views:
                if probing and not isinstance(self, psycopg.ServerCursor):
                    _probe(self, text, args[0] if args else kwargs.get("params"), views)
                else:
                    _unprobed(views)
            return got
        call._plx_reads = True   # type: ignore[attr-defined]
        setattr(cls, name, call)

    for cls in (psycopg.Cursor, psycopg.ServerCursor):
        for name in ("execute", "executemany", "stream", "copy"):
            wrap(cls, name)
    _HOOKED = True


def _text(query: Any, cur: Any) -> str:
    """A composed statement (``psycopg.sql``) as text; its repr when it cannot be."""
    try:
        return query.as_string(cur)
    except Exception:  # noqa: BLE001 - seen as text either way (a link name still matches)
        return repr(query)


# the probes each view's last build took (migration 0159), in the business views' schema
PROBES = "view_probes"


def keys_digest(keys: Iterable[str]) -> str:
    """What the view's notes say of its kept probes (``keep``): every key, in order."""
    return hashlib.sha256("\n".join(sorted(keys)).encode("utf-8")).hexdigest()[:32]


def keep(write: Any, schema: str, view: str, reads: Reads,
         known: Any) -> tuple[list[str], str | None]:
    """Keep ``view``'s probes of its last build (only those that differ are written: an
    unchanged build writes nothing) and return (the views it read only through them
    (``Reads.probed``), ``keys_digest`` of the probes kept); ([], None) when the table is
    missing (before migration 0159). Run inside the caller's transaction with the view's
    notes, which carry both: a probe row lost or added since is a move (``probes_same``)."""
    probed = reads.probed(known, view)
    if write.execute("SELECT to_regclass(%s)", (f"{schema}.{PROBES}",)).fetchone()[0] is None:
        return [], None
    mine = [p for p in reads.probes.values() if set(p.views) & set(probed)]
    held = dict(write.execute(f"SELECT key, digest FROM {schema}.{PROBES} WHERE view = %s",
                              (view,)).fetchall())
    for p in mine:
        if held.get(p.key) != p.digest:
            write.execute(
                f"INSERT INTO {schema}.{PROBES} (view, key, views, client, sql, params, digest, "
                "rows) VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s) ON CONFLICT (view, key) "
                "DO UPDATE SET views = excluded.views, digest = excluded.digest, "
                "rows = excluded.rows",
                (view, p.key, list(p.views), p.client, p.sql, json.dumps(p.params), p.digest,
                 p.rows))
    gone = sorted(set(held) - {p.key for p in mine})
    if gone:
        write.execute(f"DELETE FROM {schema}.{PROBES} WHERE view = %s AND key = ANY(%s)",
                      (view, gone))
    return probed, keys_digest(p.key for p in mine)


class _Moved(Exception):
    pass


def probes_same(conn: Any, schema: str, view: str, inputs: Iterable[str], kept: Any,
                timeout_ms: int) -> tuple[bool, str]:
    """(same, why): whether every probe ``view``'s last build took of ``inputs`` gives the
    same rows now. ``kept``: the ``keys_digest`` its notes carry; the probe rows held must
    be exactly those. Replayed in one read-only snapshot under ``timeout_ms`` a statement; a
    probe missing, failing, timing out or answering otherwise is a move (``why`` says
    which), never a pass. ``conn``: an autocommit psycopg connection."""
    import psycopg
    want = sorted(set(inputs))
    if conn.execute("SELECT to_regclass(%s)", (f"{schema}.{PROBES}",)).fetchone()[0] is None:
        return False, "no probe table"
    every = conn.execute(f"SELECT key, views, client, sql, params, digest FROM {schema}.{PROBES} "
                         "WHERE view = %s ORDER BY key", (view,)).fetchall()
    if not isinstance(kept, str) or keys_digest(r[0] for r in every) != kept:
        return False, "the probes held are not the ones its build kept"
    rows = [r for r in every if set(r[1]) & set(want)]
    missing = [v for v in want if not any(v in r[1] for r in rows)]
    if missing:
        return False, f"no probe of {', '.join(missing)}"
    try:
        with conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            conn.execute(f"SET LOCAL statement_timeout = {int(timeout_ms)}")
            for k, _views, client, sql, params, was in rows:
                cur = psycopg.ClientCursor(conn) if client else conn.cursor()
                try:
                    with unseen():
                        cur.execute(sql, params)
                    now, _n = digest_rows(iter(cur.fetchone, None))
                finally:
                    cur.close()
                if now != was:
                    raise _Moved(f"probe {k[:12]} gives other rows")
    except _Moved as moved:
        return False, str(moved)
    except psycopg.Error as exc:
        return False, f"probe failed: {type(exc).__name__}: {str(exc).splitlines()[0][:200]}"
    return True, f"{len(rows)} probe(s) give the same rows"
