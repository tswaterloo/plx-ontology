"""Each person's work by record type, counted by the matters cycle for Home's starting cards.

The records a person acted on over ``WINDOW_DAYS`` (13 weeks, the work graph's window):
``assist.actions`` (mail they sent that names a record, Teams messages, system entries such as a QC
release check or a Sage receipt, Planner tasks, approvals; scheduled and system-generated sends
left out), each action's ``fields.records`` resolved to its record type through ``biz.records``,
each distinct record once per person. ``fields`` is an app-sealed column: it is read opened
(``app_seal.relation``), and only its record ids are used; nothing of it is stored.

The API may not read ``assist.actions`` (migrations 0062/0063), so the cycle, which may, keeps the
counts in ``assist.person_work`` (0102: person, record type, count) and Home reads those
(``operator_api.home_fit``). The table is replaced whole in one transaction, so a reader sees one
count or the next, never half of one.
"""

from __future__ import annotations

import logging
from typing import Any

LOG = logging.getLogger(__name__)

WINDOW_DAYS = 91


def work_sql() -> str:
    """The count, per person and record type, of the distinct records they acted on."""
    from operating.crypto import app_seal
    return (
        "WITH a AS (SELECT DISTINCT lower(a.person) AS person, "
        "jsonb_array_elements_text(a.fields -> 'records') AS rid "
        f"FROM {app_seal.relation('assist.actions')} a "
        "WHERE a.at >= now() - make_interval(days => %(days)s) "
        "AND coalesce(a.not_human, '') = '' AND jsonb_typeof(a.fields -> 'records') = 'array') "
        "SELECT a.person, r.type, count(*) FROM a JOIN biz.records r ON r.record_id = a.rid "
        "GROUP BY 1, 2")


def store(pg: Any, days: int = WINDOW_DAYS) -> dict[str, Any]:
    """Count and keep every person's work by record type (``assist.person_work``); returns the
    people and rows kept. Raises on a failed read or write (the cycle says it in its result)."""
    rows = pg.execute(work_sql(), {"days": days}).fetchall()
    with pg.transaction():
        pg.execute("DELETE FROM assist.person_work")
        if rows:
            with pg.cursor() as cur:
                cur.executemany(
                    "INSERT INTO assist.person_work (person, record_type, records, window_days) "
                    "VALUES (%s, %s, %s, %s)",
                    [(str(p), str(t), int(n), days) for p, t, n in rows if int(n) > 0])
    return {"status": "stored", "people": len({r[0] for r in rows}), "rows": len(rows)}
