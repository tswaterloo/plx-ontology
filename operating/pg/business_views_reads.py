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
reads every link type, which is the refresh's rule before this module."""
from __future__ import annotations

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

    def merge(self, other: "Reads") -> None:
        self.link_types |= other.link_types
        self.every_link = self.every_link or other.every_link
        self.tables |= other.tables
        self.elsewhere = self.elsewhere or other.elsewhere
        self.untyped.extend(other.untyped[:max(0, 3 - len(self.untyped))])

    def views(self, known: Any, own: str) -> list[str]:
        """The other business views it read (``known``: every view's name)."""
        return sorted(t for t in self.tables if t in known and t != own)

    def note(self) -> Any:
        """As kept in the view's state notes (``read_links``)."""
        return ALL if self.every_link else sorted(self.link_types)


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


def seen(sql: Any) -> None:
    """A statement run by this process: a link table read attributed to the typed read in
    progress, or else to every link type, in every open measure."""
    stack = _open()
    if not stack or getattr(_LOCAL, "unseen", False):
        return
    text = sql if isinstance(sql, str) else str(sql)
    named = {m.lower() for m in VIEW_SQL.findall(text)}
    if named:
        for reads in stack:
            reads.tables |= named
    if not LINK_SQL.search(text):
        return
    typed = getattr(_LOCAL, "typed", None)
    for reads in stack:
        if typed is not None:
            reads.link_types |= typed
        else:
            reads.every_link = True
            if len(reads.untyped) < 3:
                reads.untyped.append(" ".join(str(sql).split())[:240])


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

        def call(self: Any, query: Any, *args: Any, **kwargs: Any) -> Any:
            seen(query if isinstance(query, str) else _text(query, self))
            return real(self, query, *args, **kwargs)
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
