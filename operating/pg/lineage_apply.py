"""One view's door lineage made equal to a staged set by difference, not rewritten whole.

``biz.lineage`` (``view, handle, object_ids, read_ids, col_objects, cites, systems,
copies``; key ``(view, handle)``) was replaced per view by ``DELETE ... WHERE view = v`` and
an ``INSERT`` of every new row: a records build rewrote ``records`` (10.3M rows) and
``record_links`` (25.6M) whole, nearly all of the table's 37M rows, though most were
unchanged. Each rewrite left its whole old copy as dead rows (12-01: 7.4M dead, ~10 GB of the
table's 34 GB slack) and wrote both copies to WAL, which the standby and the WAL archive
carry. Here only the rows that differ move: a row of the view whose handle the staged set
does not hold with every column equal is deleted, then each staged row whose handle is no
longer there is inserted. The result is exactly the staged set (the same rows the rewrite
left), and an unchanged row is never touched.

Stdlib only; runs in the caller's transaction."""
from __future__ import annotations

from typing import Any

COLS = ("view", "handle", "object_ids", "read_ids", "col_objects", "cites", "systems",
        "copies")
_VALUES = COLS[2:]   # every column but the key: all NOT NULL, so = compares them


def _name(text: str) -> str:
    """A schema-qualified table name or one identifier: written into statements."""
    if not all(p and p.replace("_", "").isalnum() for p in text.split(".")) \
            or text.count(".") > 1:
        raise ValueError(f"lineage_apply_bad_name: {text!r}")
    return text


def apply(pg: Any, schema: str, view: str, staged: str, only: str | None = None
          ) -> dict[str, int]:
    """Make ``<schema>.lineage``'s rows of ``view`` equal to ``staged``'s rows of ``view``
    (a table with the lineage columns). ``only``: a query of handles: the view's rows
    outside it are left as they are (a refresh decides only the handles it touched).
    Returns {"deleted", "inserted"}."""
    s, st = _name(schema), _name(staged)
    same = " AND ".join(f"n.{c} = l.{c}" for c in _VALUES)
    scope = f" AND l.handle IN ({only})" if only else ""
    cols = ", ".join(COLS)
    gone = pg.execute(
        f"DELETE FROM {s}.lineage l WHERE l.view = %s{scope} AND NOT EXISTS "
        f"(SELECT 1 FROM {st} n WHERE n.view = l.view AND n.handle = l.handle AND {same})",
        (view,)).rowcount
    added = pg.execute(
        f"INSERT INTO {s}.lineage ({cols}) SELECT {', '.join('n.' + c for c in COLS)} "
        f"FROM {st} n WHERE n.view = %s AND NOT EXISTS (SELECT 1 FROM {s}.lineage l "
        "WHERE l.view = n.view AND l.handle = n.handle)", (view,)).rowcount
    return {"deleted": int(gone), "inserted": int(added)}
