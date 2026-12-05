"""plx.sql over the communications views as the guarded schema serves them NOW (split from
``ontology_tools_sql`` for size): the Ask's one-row-per-message ``emails`` / one-row-per-
meeting ``meetings`` and their per-copy ``email_copies`` / ``meeting_copies``
(``operating.pg.comms_identity``) are made by ``sql_views``, never by the release whose
code reads them, so a release can serve over a schema still holding one per-copy view under
each table's own name until ``sql_views follow`` runs (at the release's restart and every
``business_views`` refresh). Reads of a copy view use whichever name it has there; a
statement on an identity view not served yet is refused as not ready, never answered with
copies counted as messages."""
from __future__ import annotations

from typing import Any, Sequence

from operating import read_ceiling
from operating.ontology_tools_identity import ToolError
from operating.pg import comms_identity
from operating.pg.comms_identity import COPIES, copies_rel


def as_served(tool: Any, conn: Any, sql: str, moment: Any, guarded: str, lent: Any) -> str:
    """A checked ``sql`` as ``guarded`` serves it now (``comms_identity.per_copy_layout``)
    and, under a replay's ceiling (``moment``), bounded to that moment (``read_ceiling``).
    ``lent``: plx.sql's pooled-connection lender. Once every identity view is served the
    schema is not asked again by ``tool``."""
    if not tool._served_all:
        with lent(conn) as pg:
            have = comms_identity.served(pg, guarded)
        tool._served_all = have == frozenset(COPIES)
        try:
            sql = comms_identity.per_copy_layout(sql, guarded, have, bounded=moment is not None)
        except comms_identity.NotServed as gone:
            raise ToolError("not_ready", f"{gone.table} is not served one row per message or "
                            "meeting here yet (its views are being made)",
                            "read again in a few minutes") from None
    return sql if moment is None else read_ceiling.bounded_sql(sql, moment, guarded)


def bulk_email_handles(pg: Any, guarded: str, rows: Sequence[Any]) -> set[str]:
    """The email handles in ``rows`` whose guarded mail copy has ``is_bulk IS TRUE`` (the
    handles are copies'). Fails open to an empty set on minimal/stub views without
    ``is_bulk``."""
    if pg is None:
        return set()
    handles = sorted({r[1] for r in rows
                      if r and r[0] == "emails" and isinstance(r[1], str) and r[1]})
    if not handles:
        return set()
    try:
        sql = (f"SELECT handle FROM {copies_rel(pg, guarded, 'emails')} "
               "WHERE handle = ANY(%s::text[]) AND is_bulk IS TRUE")
        if hasattr(pg, "transaction"):
            with pg.transaction():
                got = pg.execute(sql, (handles,)).fetchall()
        else:
            got = pg.execute(sql, (handles,)).fetchall()
        return {str(r[0]) for r in got if r and r[0]}
    except Exception as exc:  # noqa: BLE001 - minimal test schemas may omit is_bulk
        import logging
        logging.getLogger(__name__).warning(
            "bulk mail flags not read (%s): every cited mail counts as not bulk",
            type(exc).__name__)
        return set()


__all__ = ["as_served", "bulk_email_handles"]
