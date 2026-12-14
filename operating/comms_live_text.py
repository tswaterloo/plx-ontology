"""Where Ask's mail and Teams text comes from: the stored copy, or Microsoft 365 read live
(``integrations.comms_live``; switch ``PLX_COMMS_TEXT``, security plan v4 part A).

The three places text reaches the model (measured 12-10 on 35 recorded questions: 430
``plx.sql`` calls, 175 ``plx.search``, 72 ``plx.open``):

- ``plx.open`` of a mail or Teams item: its whole text (``opened_rows``).
- ``plx.search`` hits: each hit's snippet (``snippets``).
- ``plx.sql`` cells of ``emails.said`` and ``teams_messages.said`` (``said_cells``), read from
  the same row's ``handle`` cell.

Who may read what is decided exactly as today, by the reader's guarded views, before any live
read: ``live`` reads the text of an item, snippet or cell only where the reader's own
statement served it (a row the view returned with its text field unmarked, a snippet the
search returned, a non-NULL ``said`` cell). A NULL stays NULL, a withheld item is never read.
The live read uses the app credential until delegated reads exist, and every result says so
(``text_source``).

A live read that fails is said per item (``text_source.live_status``); the stored copy is
then shown, labelled as the stored fallback, while one still exists; once the stored text is
gone the item says it has no text and why. Nothing read live is written anywhere.

Before the stored ``said`` columns may be deleted, the visibility each cell carries today
(NULL for a marked field) needs a kept marker: until then ``said`` cells without a stored
value are not read live."""
from __future__ import annotations

import json
import logging
import zlib
from typing import Any, Callable, Mapping, Sequence

from integrations import comms_live

LOG = logging.getLogger("operating.comms_live_text")

# the comms views whose ``said`` is the message's own text, and how each is made from a
# live read: emails from Graph's ``bodyPreview`` through the build's own SQL expression
# (``operating.pg.mail_said.said_sql``), Teams from the whole text (``teams_text``)
SAID_VIEWS = ("emails", "teams_messages")
SOURCE_LIVE = "microsoft365_live"
SOURCE_STORED = "stored"
SOURCE_STORED_FALLBACK = "stored_fallback"


def live(environ: Mapping[str, str] | None = None) -> bool:
    """Whether text is read live. A switch value this code does not know raises
    ``comms_live.SwitchInvalid``: the caller serves no text and says so."""
    return comms_live.mode(environ) == "live"


def source(status: str, *, same: bool | None = None, fallback: bool = False
           ) -> dict[str, Any]:
    """The ``text_source`` a result carries in live mode."""
    if status == comms_live.OK:
        out: dict[str, Any] = {"source": SOURCE_LIVE, "note": comms_live.note()}
        if same is not None:
            out["same_as_stored"] = same
        return out
    out = {"source": SOURCE_STORED_FALLBACK if fallback else None, "live_status": status,
           "note": (f"the live read from Microsoft 365 failed ({status}); "
                    + ("the stored copy is shown" if fallback
                       else "no text of this item is shown"))}
    return out


# ---- plx.open ----------------------------------------------------------------------------

def opened_rows(rows: Sequence[Sequence[Any]], fields: Sequence[Sequence[Any]],
                reply_to: str | None = None, *, reader: comms_live.LiveText | None = None
                ) -> tuple[list[tuple[Any, ...]], dict[str, Any]]:
    """``comms_search.open_sql`` rows of one item with its body read live: ``fields`` are
    the item's text fields the reader's views serve (``comms_search.live_fields_sql``:
    field_id, field_path, text_digest, sender_class; unmarked only). Its ``row.body_text``
    field becomes the live text (one piece), every other field stays as stored. Returns
    the rows for ``comms_search.opened`` and the ``text_source`` to put on its result.
    No served body field: the rows as they are, nothing read."""
    body = [f for f in fields if f[1] == "row.body_text"]
    if not rows or not body:
        return list(map(tuple, rows)), {"source": SOURCE_STORED,
                                        "note": "this item has no message text field"}
    head = tuple(rows[0][:7])
    handle = head[1]
    got = (reader or comms_live.reader()).read([handle], reply_to=(
        {handle: reply_to} if reply_to else None))[handle]
    field_id, field_path, digest, sender_class = body[0][:4]
    others = [tuple(r) for r in rows if r[7] is not None and r[7] != field_id]
    if got.status != comms_live.OK:
        stored = [tuple(r) for r in rows if r[7] == field_id and r[9] is not None]
        return ([*stored, *others] if stored else ([*others] or [head + (None,) * 6]),
                source(got.status, fallback=bool(stored)))
    text = got.text or ""
    piece = head + (field_id, 0, zlib.compress(text.encode("utf-8")), sender_class,
                    field_path, got.sha256)
    return sorted([piece, *others], key=lambda r: (r[7], r[8])), source(
        got.status, same=got.matches(digest))


# ---- plx.search --------------------------------------------------------------------------

def snippets(result: Any, words: Sequence[str], *, reader: comms_live.LiveText | None = None,
             snippet: Callable[[str, Sequence[str]], tuple[str, bool] | None]
             ) -> Any:
    """``plx.search`` comms hits with each mail or Teams hit's snippet made from the live
    text (``snippet``: ``comms_search.snippet_text``, the stored path's own window). Only a
    hit whose snippet the search served is read (an attachment's snippet stays: attachments
    are not part of this switch). A failed read keeps the stored snippet, labelled."""
    docs = result.get("documents") if isinstance(result, dict) else None
    if not isinstance(docs, list):
        return result
    want = [d for d in docs if isinstance(d, dict) and isinstance(d.get("snippet"), dict)
            and "match" not in d and comms_live.target(d.get("citation")) is not None]
    if not want:
        return result
    got = (reader or comms_live.reader()).read([d["citation"] for d in want])
    failed: dict[str, int] = {}
    for doc in want:
        one = got[doc["citation"]]
        if one.status != comms_live.OK:
            doc["text_source"] = source(one.status, fallback=True)
            failed[one.status] = failed.get(one.status, 0) + 1
            continue
        made = snippet(one.text or "", words)
        if made is None or not made[0]:
            doc["snippet"] = None
        else:
            doc["snippet"] = {"untrusted_text": made[0],
                              "origin": {"citation": doc["citation"]},
                              **({"truncated": True} if made[1] else {})}
        doc["text_source"] = {"source": SOURCE_LIVE}
    result["text_source"] = {"source": SOURCE_LIVE, "note": comms_live.note(),
                             "read": len(want), **({"failed": failed} if failed else {})}
    return result


# ---- plx.sql -----------------------------------------------------------------------------

def said_columns(found: Sequence[tuple[str | None, str | None]]
                 ) -> list[tuple[int, int, str]]:
    """``(said index, handle index, view)`` for each result column that reads a comms
    view's ``said`` unchanged, paired with the result column reading the same view's
    ``handle`` (the server's own column provenance, ``result_profile.origins``). A ``said``
    column without its handle in the result cannot be read live (``said_unpaired``)."""
    out = []
    for i, (rel, col) in enumerate(found):
        if col != "said" or rel not in SAID_VIEWS:
            continue
        pair = [j for j, (r, c) in enumerate(found) if r == rel and c == "handle"]
        out.append((i, pair[0] if len(pair) == 1 else -1, rel))
    return out


def said_cells(pg: Any, batch: list[list[Any]] | list[tuple[Any, ...]],
               columns: Sequence[tuple[int, int, str]], tally: dict[str, int], *,
               reader: comms_live.LiveText | None = None) -> list[list[Any]]:
    """``batch`` with each non-NULL ``said`` cell read live from its row's handle; a NULL
    cell stays NULL (the view withheld it or the message has no text of its own). Emails'
    ``said`` is made from the live ``bodyPreview`` by the build's own SQL expression
    (``mail_said.said_sql``, one statement per batch); Teams' is the live text. A failed read
    keeps the stored cell and counts it in ``tally`` (said beside the result)."""
    if not columns or not batch:
        return list(batch)
    rows = [list(r) for r in batch]
    handles = []
    for i, j, _view in columns:
        if j < 0:
            tally["said_unpaired"] = tally.get("said_unpaired", 0) + sum(
                1 for r in rows if r[i] is not None)
            continue
        handles += [r[j] for r in rows if r[i] is not None and isinstance(r[j], str)]
    if not handles:
        return rows
    got = (reader or comms_live.reader()).read(handles)
    previews = sorted({g.preview for g in got.values()
                       if g.status == comms_live.OK and g.preview is not None})
    said_of: dict[str, Any] = {}
    if previews:
        from operating.pg import mail_said
        said_of = dict(pg.execute(
            f"SELECT x, {mail_said.said_sql('x')} FROM unnest(%s::text[]) AS x",
            (previews,)).fetchall())
    for i, j, view in columns:
        if j < 0:
            continue
        for r in rows:
            if r[i] is None or not isinstance(r[j], str):
                continue
            one = got.get(r[j])
            if one is None or one.status != comms_live.OK:
                key = f"said_{one.status if one else comms_live.NOT_COMMS}"
                tally[key] = tally.get(key, 0) + 1
                continue
            r[i] = said_of.get(one.preview) if view == "emails" else one.text
            tally["said_live"] = tally.get("said_live", 0) + 1
    return rows


def said_note(tally: Mapping[str, int]) -> dict[str, Any] | None:
    """The ``text_source`` a ``plx.sql`` result carries when it read ``said`` cells."""
    if not tally:
        return None
    out: dict[str, Any] = {"source": SOURCE_LIVE, "note": comms_live.note(), **tally}
    if any(k != "said_live" for k in tally):
        out["fallback"] = ("cells counted under said_<status> could not be read live and "
                           "show the stored copy; said_unpaired cells show the stored copy "
                           "because the result has no handle column of the same view (add "
                           "handle to the SELECT)")
        LOG.warning(json.dumps({"comms_live_said": dict(tally)}))
    return out


__all__ = ["SAID_VIEWS", "live", "opened_rows", "said_cells", "said_columns", "said_note",
           "snippets", "source"]
