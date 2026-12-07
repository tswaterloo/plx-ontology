"""Stand-in for ``receivable_reads.stated`` over a fixture store (the receivable definition lives
in Postgres views): it states what the fixture records hold as an invoice's balance, total, due
date, status and currency, as the definition would for a real (non-pilot) invoice. An invoice
whose record holds no figure has none (never 0). ``patch`` can state otherwise than the records
hold, as the definition does: ``overrides`` maps an object id to None (left out, as a pilot record
is) or to the figures it states instead."""
from __future__ import annotations

from typing import Any, Iterable, Mapping
from unittest import mock

from operating.pg import receivable_reads

_PROPS = {"remaining_amount": "remaining", "total_amount": "total", "due_date": "due_date",
          "status": "status", "currency": "currency"}


def world_receivables(conn: Any, object_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
    wanted = set(object_ids)
    held: dict[str, dict[str, tuple]] = {}
    for oid, prop, value, currency, handle in conn.execute(
            "SELECT object_id, property, value, currency, l1_handle FROM object_values WHERE "
            f"property IN ({', '.join(repr(p) for p in _PROPS)}) AND superseded_at IS NULL"):
        if oid in wanted:
            held.setdefault(oid, {})[prop] = (value, currency, handle)
    out = {}
    for oid, cells in held.items():
        cell = lambda p: cells.get(p, (None, None, None))     # noqa: E731
        money = cell("remaining_amount")[1] or cell("total_amount")[1] or cell("currency")[0]
        out[oid] = {
            "object_id": oid, "remaining": cell("remaining_amount")[0],
            "total": cell("total_amount")[0], "due_date": cell("due_date")[0],
            "days_overdue": None, "status": cell("status")[0], "currency": money,
            "kind": "invoice", "remaining_handle": cell("remaining_amount")[2],
            "total_handle": cell("total_amount")[2], "due_handle": cell("due_date")[2],
            "status_handle": cell("status")[2]}
    return out


def patch(case: Any, overrides: Mapping[str, Mapping[str, Any] | None] | None = None) -> None:
    """Patch ``receivable_reads.stated`` for ``case`` (undone at its cleanup)."""
    def stated(conn: Any, object_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        object_ids = list(object_ids)
        got = world_receivables(conn, object_ids)
        for oid, change in (overrides or {}).items():
            if change is None:
                got.pop(oid, None)
            elif oid in object_ids:
                got[oid] = {**got.get(oid, {"object_id": oid, "kind": "invoice"}), **change}
        return got
    patched = mock.patch.object(receivable_reads, "stated", stated)
    patched.start()
    case.addCleanup(patched.stop)
