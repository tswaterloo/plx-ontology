"""Which business views a screen's read read, so a view whose rows changed marks stale only
the kept pages that read it.

Every screen's inputs stamp (``WorkspaceBackend.inputs_stamp``) holds, per business view,
when its rows last changed (``view_marks``: ``business_views_access.CHANGED_AT_NOTE``, else
the view's build time when its writer says nothing of a change). A kept page read under
other marks used to be stale whatever moved (one view rebuilt every 1-4 minutes, 12-16
live), so the biggest customer's page, read for 1-2 minutes under load, was never current.

What a read read is measured, never declared: every statement this process runs while the
read goes on is seen (``business_views_reads``, the views' own build measure: process-wide,
so a statement of the read on any thread is seen, and so are other reads' statements: more
views, never fewer). A page is then current while the marks of the views it read are the
ones it was read under, and everything else in its inputs is the same. It depends on every
view (the stamp compared whole, as before) when its read named a table of the business
schema that is not a view with a mark (``lineage``, ``state``: written by the views' builds
or naming them all), when part of it was read by another process (``elsewhere``: the
section pool), or when it was not measured."""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator, Optional


class ViewMarks(tuple):
    """((view, when its rows last changed), ...), sorted by view: equal while no view's
    rows changed."""

    def marks(self) -> dict:
        return dict(self)


def view_marks(conn: Any, schema: str) -> ViewMarks:
    """``schema``.state's marks, read without being seen by any measure (this is what the
    measured reads are judged by, not what they read)."""
    from operating.pg import business_views_access as access
    from operating.pg import business_views_reads
    with business_views_reads.unseen():
        rows = conn.execute(
            f"SELECT view, coalesce(notes ->> '{access.CHANGED_AT_NOTE}', built_at) "
            f"FROM {schema}.state ORDER BY view").fetchall()
    return ViewMarks((str(v), str(at)) for v, at in rows)


class Measured:
    """A read's measure (``measured``): ``reads`` once it ended."""

    reads: Any = None


@contextmanager
def measured() -> Iterator[Measured]:
    """Measure what the statements run inside read (``business_views_reads.measure``)."""
    from operating.pg import business_views_reads
    business_views_reads.hook()
    out = Measured()
    with business_views_reads.measure() as reads:
        yield out
    out.reads = reads


def views_read(got: Optional[Measured], marks: Any) -> Optional[frozenset]:
    """The views a measured read read, of those ``marks`` names (``ViewMarks``); None (it
    depends on every view) when not measured, read in part by another process, or when it
    named a business table that is no view with a mark."""
    reads = getattr(got, "reads", None)
    if reads is None or getattr(reads, "elsewhere", True) or not isinstance(marks, ViewMarks):
        return None
    known = {v for v, _at in marks}
    tables = frozenset(getattr(reads, "tables", ()) or ())
    if tables - known:
        return None
    return tables


def _marks_of(stamp: Any) -> Optional[tuple]:
    """(the stamp without its view marks, the marks) of an inputs stamp
    (``(served state, (load rows, newest load, ViewMarks))``); None of any other shape."""
    if not (isinstance(stamp, tuple) and len(stamp) == 2):
        return None
    pg = stamp[1]
    if not (isinstance(pg, tuple) and len(pg) == 3 and isinstance(pg[2], ViewMarks)):
        return None
    return (stamp[0], pg[0], pg[1]), pg[2].marks()


def stamp_current(then: Any, now: Any, views: Optional[frozenset]) -> bool:
    """Whether a page read under the inputs stamp ``then`` is current under ``now``: the
    same, or (``views``: the views its read read) the same but for the marks of views it
    did not read."""
    if then == now:
        return True
    if views is None:
        return False
    a, b = _marks_of(then), _marks_of(now)
    if a is None or b is None or a[0] != b[0]:
        return False
    return all(v in a[1] and v in b[1] and a[1][v] == b[1][v] for v in views)


def inputs_current(then: Any, now: Any, views: Optional[frozenset]) -> bool:
    """``stamp_current`` of a screen's whole inputs ((stamp, the reader's writes, its own
    inputs): ``_inputs_of``): the rest equal."""
    if then == now:
        return True
    if not (isinstance(then, tuple) and isinstance(now, tuple) and len(then) == len(now) == 3):
        return False
    return then[1:] == now[1:] and stamp_current(then[0], now[0], views)
