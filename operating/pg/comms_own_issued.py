"""Whether the installed guarded comms views check PLX's own sales documents themselves
(``business_comms``' view rule: ``ontology.own_issued_documents``), read by the code that
decides whether a statement must still carry their ids (``ontology_tools_sql``)."""
from __future__ import annotations

import json
from typing import Any

# Whether the installed guarded comms views check PLX's own sales documents in the table
# (``ontology.own_issued_documents``) themselves. A release's view definitions are applied by
# ``sql_views.install``, not by the deploy: until then the live views read only
# ``plx.reader_hidden``, so the code keeps sending the own-issued ids in that setting until
# every comms view it serves carries the table check (11-22 review: no window in which PLX's own
# documents show). Unreadable or missing: not carried (the ids are sent).
_OWN_VIEWS: list[Any] = [0.0, False]
OWN_VIEWS_RECHECK_S = 120.0


def views_check_own_issued(pg: Any, schema: str | None = None) -> bool:
    """Whether every comms view in the guarded and the page schema names the table."""
    from operating.pg import comms_identity, sql_views
    from operating.pg.business_comms import SPECS
    for where in (sql_views.guarded_schema(schema), sql_views.page_schema(schema)):
        # a schema this role cannot use holds nothing it could show (the eval role has no
        # grant on the page schema: the check then failed with a permission error, was read
        # as "not carried", and every comms statement on a Spark carried the 10 MB list of
        # PLX's own document ids, 3-4 s a statement, 11-24)
        usable = pg.execute("SELECT has_schema_privilege(n.oid, 'USAGE') FROM pg_namespace n "
                            "WHERE n.nspname = %s", (where,)).fetchone()
        if usable is None or not usable[0]:
            continue
        for table in SPECS:
            # the door view of the table (the Ask's per-copy view under its own name; its
            # identity view reads only that one)
            name = comms_identity.door_view(where, table)
            found = pg.execute("SELECT to_regclass(%s)", (f"{where}.{name}",)).fetchone()[0]
            if found is None:
                continue   # not built here: nothing it could show
            text = pg.execute("SELECT pg_get_viewdef(%s::regclass)", (f"{where}.{name}",)
                              ).fetchone()[0]
            if "own_issued_documents" not in (text or ""):
                return False
    return True


def own_issued_in_views(*, now: float | None = None) -> bool:
    """:func:`views_check_own_issued` on the live store, kept ``OWN_VIEWS_RECHECK_S``; any
    failure is False."""
    import time
    at = time.monotonic() if now is None else now
    if _OWN_VIEWS[0] and at - _OWN_VIEWS[0] < OWN_VIEWS_RECHECK_S:
        return bool(_OWN_VIEWS[1])
    try:
        import psycopg
        from operating.pg import config
        from operating.pg.pool import when_free
        with when_free(lambda: psycopg.connect(config.dsn(), connect_timeout=5)) as pg:
            found = views_check_own_issued(pg)
    except Exception as exc:  # noqa: BLE001 - not read: not carried, said (the ids are sent)
        import logging
        logging.getLogger("operating.pg.business_comms").warning(json.dumps({
            "own_issued_check_failed": type(exc).__name__,
            "effect": "own-issued ids are sent in plx.reader_hidden with every statement"}))
        found = False
    _OWN_VIEWS[0], _OWN_VIEWS[1] = at, found
    return found
