"""Removal of the Postgres rows citing mail the capture deleted, and the retired people
purge.

``purge_journalled`` runs every delta cycle (``ontology.delta``, ``operating.pg.
ontology_delta.follow``): the Postgres rows citing a handle the capture journalled
(``purged_handles``: a capture run deleted the mailbox it belongs to, today only one the HR /
payroll deny list names) are removed at once (``purge_pg``: the objects citing them and
what they carry, their rows, the events cited on those records and their search rows).

The people purge this module was named for is retired (owner 2026-12-13, "don't keep any
mail out"): until 2026-12-14 ``scan``, ``carried`` and ``purge`` re-read the in-tenant mail
through Graph and deleted, from Postgres, the SQLite stores and the capture store, every
message and attachment naming an excluded person, every copy the capture remembered as
withheld and every container carrying such mail. The mail capture now keeps all of it
(``integrations.people_capture.capture_guard``), and the CLI refuses every command, whatever is
still scheduled (the ``plx-mail-exclusion-purge`` unit is gone from ``deploy/``). The
re-capture of what it deleted is ``scripts/partners_recapture.py``.
"""

from __future__ import annotations

import json
import datetime as dt
from pathlib import Path
import sys
from typing import Any, Mapping, Optional, Sequence

# A folder is listed when it takes fewer pages than it has candidates (else read by id).
_CARRIED = ("Attachment.attached_to", "ContainerMember.in_attachment",
            "ContainerMember.in_file")

# ``ontology.load_state``: the digests of the journalled handles whose Postgres rows a
# delta cycle removed (``purge_journalled``), so each cycle purges only what is new
JOURNAL_MARK = "mail-exclusion:journal-purged"


def _load_handles(cur: Any, handles: Sequence[str]) -> None:
    cur.execute("CREATE TEMP TABLE purge_handles (h text PRIMARY KEY) ON COMMIT DROP")
    with cur.copy("COPY purge_handles (h) FROM STDIN") as copy:
        for h in handles:
            copy.write_row((h,))
    cur.execute("CREATE TEMP TABLE owned (object_id text PRIMARY KEY) ON COMMIT DROP")
    cur.execute("INSERT INTO owned SELECT DISTINCT object_id FROM ontology.object_versions "
                "WHERE l1_handle IN (SELECT h FROM purge_handles)")
    while True:   # what a removed message carries goes with it
        cur.execute("INSERT INTO owned SELECT DISTINCT from_object FROM ontology.link_rows "
                    "WHERE to_object IN (SELECT object_id FROM owned) AND link_type = "
                    "ANY(%s) ON CONFLICT DO NOTHING", (list(_CARRIED),))
        if not cur.rowcount:
            break
    cur.execute("ANALYZE owned")
    cur.execute("ANALYZE purge_handles")


def purge_pg(dsn: str, handles: Sequence[str], *, apply: bool,
             statement_timeout_ms: Optional[int] = None,
             journal_mark: Optional[Sequence[str]] = None) -> dict[str, Any]:
    """Postgres: the objects citing ``handles`` (and what they carry), their rows, the
    events cited on those records and their search rows. Dry run: counts only.
    ``statement_timeout_ms``: a bound on each statement (the hourly leak scan's dry run;
    not a read-only session: the dry run builds its temp tables, which a read-only
    transaction refuses, and rolls back). ``journal_mark`` (with ``apply``): the digests
    of the journalled handles whose rows are gone, recorded in the same transaction
    (``purge_journalled``)."""
    import psycopg

    from operating.pg.ontology_delta import _DELETE

    report: dict[str, Any] = {}
    bound = ({"options": f"-c statement_timeout={int(statement_timeout_ms)}"}
             if statement_timeout_ms else {})
    with psycopg.connect(dsn, application_name="plx-mail-exclusion-purge", **bound) as pg, \
            pg.cursor() as cur:
        # the purge's record names (load_state, change feed): one per purge, even two in
        # one second (a cycle's journal purge beside the daily one)
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        if apply:   # not beside a delta layer being applied
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('ontology_delta'))")
        _load_handles(cur, handles)
        cur.execute("SELECT count(*) FROM owned")
        report["objects"] = cur.fetchone()[0]
        if apply:
            # the change feed (migration 0026): the types whose records go (and of the
            # records linked to them), never an id of a record the exclusion covers
            from operating.pg import change_feed
            if change_feed.present(cur):
                cur.execute(
                    "SELECT DISTINCT split_part(object_id, ':', 1) || ':' FROM owned UNION "
                    "SELECT split_part(l.to_object, ':', 1) || ':' FROM ontology.link_rows l "
                    "WHERE l.from_object IN (SELECT object_id FROM owned) UNION "
                    "SELECT split_part(l.from_object, ':', 1) || ':' FROM ontology.link_rows l "
                    "WHERE l.to_object IN (SELECT object_id FROM owned)")
                types = [r[0] for r in cur.fetchall()]
                if types:
                    change_feed.record_scope(cur, f"purge:mail-exclusion:{stamp}",
                                             change_feed.generation(cur), types, "purge")
        chunk_where = ("object_id IN (SELECT object_id FROM owned) OR split_part("
                       "source_handle, '#', 1) IN (SELECT h FROM purge_handles) OR "
                       "source_handle IN (SELECT h FROM purge_handles)")
        events = ("event_id IN (SELECT event_id FROM ontology.events WHERE l1_handle IN "
                  "(SELECT h FROM purge_handles))")
        # CC-C-04's undo images (operating.pg.mention_collapse): every key with a row
        # touching a removed record goes whole, so no undo can put those rows back
        undo_where = (
            "(mark, coalesce(keeper, link_id)) IN (SELECT mark, coalesce(keeper, link_id) "
            "FROM ontology.mention_collapse_undo WHERE coalesce(from_object, image ->> "
            "'from_object') IN (SELECT object_id FROM owned) OR coalesce(to_object, image ->> "
            "'to_object') IN (SELECT object_id FROM owned))")
        steps = [("ontology", "event_objects", events), ("ontology", "events", events),
                 *(("ontology", t, w) for t, w in _DELETE),
                 # CC-C-04's marker of mention repeats (migration 0029): no id of a
                 # record the exclusion covers stays in it
                 ("ontology", "mention_repeats", "from_object IN (SELECT object_id FROM "
                  "owned) OR to_object IN (SELECT object_id FROM owned)"),
                 ("ontology", "mention_collapse_undo", undo_where),
                 ("search", "chunks", chunk_where),
                 ("search", "entities", "object_id IN (SELECT object_id FROM owned)")]
        for schema, table, where in steps:
            key = f"{schema}.{table}"
            cur.execute("SELECT to_regclass(%s)", (key,))
            if cur.fetchone()[0] is None:   # a database without the search schema
                continue
            if apply:
                cur.execute(f"DELETE FROM {key} WHERE {where}")
            else:
                cur.execute(f"SELECT count(*) FROM {key} WHERE {where}")
            n = cur.rowcount if apply else cur.fetchone()[0]
            report[key] = report.get(key, 0) + n
        if apply and journal_mark is not None:
            cur.execute("INSERT INTO ontology.load_state (name, value) VALUES (%s, %s) "
                        "ON CONFLICT (name) DO UPDATE SET value = excluded.value, "
                        "updated_at = now()",
                        (JOURNAL_MARK, json.dumps({"purged": sorted(set(journal_mark))})))
        if apply:
            cur.execute("INSERT INTO ontology.load_state (name, value) VALUES (%s, %s)",
                        (f"purge:mail-exclusion:{stamp}",
                         json.dumps({"objects": report["objects"],
                                     "handles": len(handles)})))
        else:
            pg.rollback()
    return report


def _handle_digest(handle: str) -> str:
    import hashlib
    return hashlib.sha256(handle.encode("utf-8")).hexdigest()[:32]


def purge_journalled(state: Path, dsn: str) -> dict[str, Any]:
    """Every delta cycle (``ontology.delta`` and ``operating.pg.ontology_delta.follow``,
    after their applies): the Postgres rows citing a handle the capture journalled
    (``purged_handles``: a capture run decided its message is withheld and deleted it),
    removed at once, not at the daily purge (until then they were served: 11-16, 8
    objects for nine hours). Only the handles not removed by an earlier cycle, or that a
    version in Postgres cites again (a layer projected before the capture purge), are
    purged; the journal stays for the daily purge, which also clears the SQLite stores
    and forgets it. Raises when the journal or Postgres cannot be read (the caller fails
    the cycle loudly; the hourly leak scan alarms meanwhile)."""
    if not (state / "mail-capture" / "capture.db").is_file():
        return {"journal": 0, "capture": "absent"}
    from integrations.capture_mail import MailCaptureStore
    import psycopg

    store = MailCaptureStore.open_read_only(state, timeout=60)
    try:
        handles = sorted({h for h in store.purged_handles() if isinstance(h, str) and h})
    finally:
        store.close()
    if not handles:
        return {"journal": 0}
    with psycopg.connect(dsn, application_name="plx-mail-exclusion-journal") as pg, \
            pg.cursor() as cur:
        cur.execute("SELECT value FROM ontology.load_state WHERE name = %s", (JOURNAL_MARK,))
        row = cur.fetchone()
        done = set((row[0] or {}).get("purged") or ()) if row else set()
        cur.execute("SELECT DISTINCT l1_handle FROM ontology.object_versions WHERE "
                    "l1_handle = ANY(%s)", (handles,))
        cited = {r[0] for r in cur.fetchall()}
    pending = [h for h in handles if h in cited or _handle_digest(h) not in done]
    report: dict[str, Any] = {"journal": len(handles), "pending": len(pending)}
    if pending:
        report["postgres"] = purge_pg(dsn, pending, apply=True,
                                      journal_mark=[_handle_digest(h) for h in handles])
    return report



def main(argv: Sequence[str] | None = None, *, environ: Mapping[str, str] | None = None,
         sender: Any = None) -> int:
    """Refuses every command (module docstring): no mail is purged for the people
    exclusion (owner 2026-12-13), whatever is still scheduled. Exit 2."""
    del argv, environ, sender
    print(json.dumps({"ok": False, "error": "refused: no mail is purged for the people "
                      "exclusion (owner 2026-12-13); nothing is purged"}))
    return 2


if __name__ == "__main__":
    sys.exit(main())
