"""The number a business record went out or came in as, for its documents.

Sage 300 has no web page to link to, so a Sage invoice, PO or supplier invoice opens with the
document that was actually sent: the PDF attached to the mail (``Inv 180109.pdf`` to the
customer, ``Invoice 0000113666.pdf`` from the supplier). The same holds for any business
document a view defines (``ontology/source_links.json`` ``documents``): the record's own number
is read from the view that defines it (its number column), through the reader's door, so a
record the reader may not read finds nothing. The files that carry it are found and gated by
``file_finder.for_document``.
"""

from __future__ import annotations

import logging
from typing import Any, Mapping, Optional

LOG = logging.getLogger(__name__)


def document_views(config: Optional[Mapping[str, Any]] = None) -> dict[str, dict[str, Any]]:
    """``{view: {"number": column, "also": [columns]}}`` from the source links file."""
    if config is None:
        from operating import alert_playbooks as ap
        config = ap.load_links()
    out: dict[str, dict[str, Any]] = {}
    for view, spec in ((config or {}).get("documents") or {}).items():
        if isinstance(spec, Mapping) and isinstance(spec.get("number"), str) and str(view).isidentifier():
            also = [c for c in (spec.get("also") or ()) if isinstance(c, str) and c.isidentifier()]
            if spec["number"].isidentifier():
                out[str(view)] = {"number": spec["number"], "also": also}
    return out


def record_number(conn: Any, page_schema: str, handle: str,
                  views: Mapping[str, Mapping[str, Any]]) -> Optional[dict[str, Any]]:
    """The record's number and ``also`` values from the view that defines it, read on
    ``conn`` (a door-scoped read: a row the reader may not read is not there), with when
    that view was last built (``view_state.built_at``: the copy's date). None when no
    document view holds the handle."""
    base = handle.split("@", 1)[0]
    params = {"h": handle, "lo": base + "@", "hi": base + "A"}
    for view, spec in views.items():
        cols = [spec["number"], *spec["also"]]
        row = conn.execute(
            f"SELECT {', '.join(cols)} FROM {page_schema}.{view} "
            "WHERE handle = %(h)s OR (handle >= %(lo)s AND handle < %(hi)s) "
            "ORDER BY (handle = %(h)s) DESC LIMIT 1", params).fetchone()
        if row is None:
            continue
        number = str(row[0] or "").strip()
        if not number:
            return None
        also = [str(v).strip() for v in row[1:] if v is not None and str(v).strip()
                and str(v).strip() != number]
        built = conn.execute(f"SELECT built_at FROM {page_schema}.view_state WHERE view = %s",
                             (view,)).fetchone()
        return {"view": view, "number": number, "also": also,
                "as_of": str(built[0]) if built and built[0] else None}
    return None
