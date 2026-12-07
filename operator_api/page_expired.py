"""What a stock list says beside each item's on hand: how much of it sits in expired lots.

The figure itself is the stock definition's and is not changed (it counts those lots); the
words come from the one read of expired lots (``operating.pg.stock_reads``), asked once for
all the items of the page, through the reader's door. A read that fails, or an item with no
expired lot, says nothing (never "0 in expired lots")."""
from __future__ import annotations

import logging
from typing import Any, Callable, Mapping, Sequence

from operating.pg import stock_reads

LOG = logging.getLogger(__name__)
READ = "stock_expired_lots"


def for_rows(read: Callable[..., Any], backend: Any, reader: Any,
             rows: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Item handle -> "N kg in expired lots" for the list rows that state an ``on_hand`` and
    hold expired lots. ``read`` is the page door's read (``page_sql.read``)."""
    handles = stock_reads.handles_text(r.get("handle") for r in rows
                                       if r.get("on_hand") is not None)
    if not handles:
        return {}
    try:
        got, _ids = read(backend, reader, [{"name": READ, "params": {"handles": handles}}])
    except Exception as exc:  # noqa: BLE001 - the list stands without its expired lines
        LOG.warning("stock list: expired lots not read (%s)", type(exc).__name__)
        return {}
    return stock_reads.expired_words_by_handle(got.get(READ) or ())


def say(spec: Any, row: Mapping[str, Any], cells: list[Any], expired: Mapping[str, str]) -> None:
    """The row's expired-lots words on its ``on_hand`` cell, beside the figure."""
    words = expired.get(str(row.get("handle") or ""))
    at = next((i for i, c in enumerate(spec.columns) if c.name == "on_hand"), None)
    if words and at is not None and not cells[at].hidden and cells[at].number is not None:
        cells[at].why = " ".join(w for w in (cells[at].why, words) if w)
