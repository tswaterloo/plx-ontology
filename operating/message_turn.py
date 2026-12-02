"""One person's turn in a chat: the message and the ones its sender wrote just before and after it, with
nobody else writing in between (walk 12-01: Rishi's "Kindly go through these" lost the three links he
posted 30 s before it; a preview of the one message cannot show what "these" are).

A turn is defined once here: messages of one chat by the same sender (the Teams user id), consecutive in
the chat (no message of anyone else between them), each written at most ``TURN_GAP`` after the one before.
The rows are read wherever the caller reads Teams (its relation, under its own door), so a turn never holds
a message the caller could not open alone. Nothing bounds the turn's length: when it reaches the edge of
what was read, the read widens until the turn ends."""
from __future__ import annotations

import datetime as dt
import json
from typing import Any, Mapping, Sequence

TURN_GAP = dt.timedelta(minutes=5)     # owner 12-02: "the same sender within a short window"
_SPAN = dt.timedelta(hours=1)          # the first read around a message; widened while a turn reaches its edge


def _sender_id(raw: Any) -> str:
    try:
        got = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return ""
    return str(got.get("id") or "").strip().lower() if isinstance(got, Mapping) else ""


def _run(rows: Sequence[Mapping[str, Any]], at: int) -> tuple[int, int]:
    """The [first, last] index of the turn around ``rows[at]`` (rows in time order)."""
    who = rows[at]["sid"]
    first = last = at
    while first > 0 and rows[first - 1]["sid"] == who and who and \
            rows[first]["created_at"] - rows[first - 1]["created_at"] <= TURN_GAP:
        first -= 1
    while last + 1 < len(rows) and rows[last + 1]["sid"] == who and who and \
            rows[last + 1]["created_at"] - rows[last]["created_at"] <= TURN_GAP:
        last += 1
    return first, last


def turns(pg: Any, relation: str, handles: Sequence[str], *, text: bool = False) -> dict[str, list[dict[str, Any]]]:
    """handle -> its turn in time order (each ``{"handle", "created_at", "sender", "said"?}``), for each of
    ``handles`` found in ``relation`` (a Teams messages view: ``chat``, ``sender``, ``created_at``,
    ``handle``, ``said``). A handle not found is absent; one with no sender id is a turn of itself."""
    wanted = list(dict.fromkeys(h for h in handles if isinstance(h, str) and h))
    if not wanted:
        return {}
    base = pg.execute(f"SELECT handle, chat, sender, created_at FROM {relation} WHERE handle = ANY(%s)",
                      (wanted,)).fetchall()
    out: dict[str, list[dict[str, Any]]] = {}
    cols = "handle, sender, created_at" + (", said" if text else "")
    for handle, chat, sender, at in base:
        if handle in out or at is None or not chat:
            continue
        span = _SPAN
        while True:
            lo, hi = at - span, at + span
            rows = [{"handle": r[0], "sid": _sender_id(r[1]), "sender": r[1], "created_at": r[2],
                     **({"said": r[3]} if text else {})}
                    for r in pg.execute(f"SELECT {cols} FROM {relation} WHERE chat = %s AND created_at >= %s "
                                        "AND created_at <= %s ORDER BY created_at, handle", (chat, lo, hi)).fetchall()]
            here = next((i for i, r in enumerate(rows) if r["handle"] == handle), None)
            if here is None:
                out[handle] = [{"handle": handle, "sender": sender, "created_at": at}]
                break
            first, last = _run(rows, here)
            if (first > 0 or rows[0]["created_at"] - lo > TURN_GAP) and \
                    (last < len(rows) - 1 or hi - rows[-1]["created_at"] > TURN_GAP):
                out[handle] = [{k: v for k, v in r.items() if k != "sid"} for r in rows[first:last + 1]]
                break
            span *= 4                   # the turn may go on past what was read: read wider
    return out
