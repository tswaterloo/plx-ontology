"""Delete the stored mail and Teams message text (security plan v4 part A, last step): a
separate step, reversible until the owner confirms it. NOT RUN when it was built.

What it removes: the stored body text of every mail and Teams message
(``ontology.text_chunks`` of the ``row.body_text`` fields whose ``document_kind`` is ``email``
or ``teams_message``). What stays: each message's id, content fingerprint
(``ontology.text_fields.text_digest``, the sha256 of the text Graph returns), participants,
dates and business links, and the search index (subjects, ``chunk_words``, vectors; plan part
B encrypts it). Ask then reads the text live (``PLX_COMMS_TEXT=live``,
``integrations.comms_live``).

Steps (each writes a journal line to ``--journal``; nothing is printed of any text):

    check    preconditions only, exit 1 when one fails (below)
    plan     counts what would move; writes the plan and its digest (the owner approves it)
    stage    moves the text into ``held_text.comms_chunks`` (no app role may read it), in
             field-id batches, each one transaction, paused by the WAL/standby budget and the
             75 GB disk floor (``operating.pg.wal_budget``). Reversible: ``undo``
    undo     moves every staged row back
    confirm  drops ``held_text.comms_chunks`` for good: only with the human confirmation
             (``--owner-confirmed <plan digest>``) and a green restore test of a backup taken
             after staging began (so the backup holds the staged text). Not reversible
             except by restoring that backup.

Preconditions (``check``; ``stage`` and ``confirm`` run it first):
- ``comparison``: a ``scripts/comms_live_compare.py`` result per named set, every item read
  live with the same text (0 changed, 0 failed) - the measured proof the owner saw;
- ``owner_approved``: ``--owner-approved`` holds the plan's digest;
- ``backup``: the off-box restore test (``deploy/backup/offbox_restic.py restore-test``)
  green within 24 h, its snapshot id recorded;
- ``consumers``: no module of this tree besides those that read live (``LIVE_READERS``)
  reads ``ontology.text_chunks`` for mail or Teams text. Counted from the source at run time
  (41 modules name the table on 12-14, among them Assist readings, autopilot, chasers, the
  search chunker and ``teams_text`` which rebuilds ``teams_messages.said`` from it): each must
  read live, or from the pickup's encrypted outputs, before this step may stage.
Evidence label: isolated-fixture (``tools/tests/test_comms_text_delete.py``)."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

KINDS = ("email", "teams_message")
FIELD = "row.body_text"
HELD_SCHEMA = "held_text"
HELD = f"{HELD_SCHEMA}.comms_chunks"
BATCH_FIELDS = 200_000          # field ids per transaction (a batch, not a limit: every id)
MIN_FREE_GB = 75
BACKUP_MAX_AGE_H = 24
# modules that read mail/Teams text from the stored chunks only on the stored path and read
# it live when the switch is on (``operating.comms_live_text``)
LIVE_READERS = frozenset({"operating/pg/comms_search.py"})
# modules that name the table without reading comms text (its definition, loading, moving)
NOT_READERS = frozenset({"ontology/store_ddl.py", "operating/pg/ontology_load.py",
                         "operating/pg/ontology_migrate.py", "operating/pg/ontology_swap.py",
                         "integrations/comms_live.py"})
_SOURCE_DIRS = ("operating", "ontology", "operator_api", "integrations")


def consumers(root: Path = ROOT) -> list[str]:
    """Product modules that read ``ontology.text_chunks`` and are not known live readers."""
    out = []
    for top in _SOURCE_DIRS:
        for path in sorted((root / top).rglob("*.py")):
            rel = path.relative_to(root).as_posix()
            if "/tests/" in rel or rel in LIVE_READERS or rel in NOT_READERS:
                continue
            if "text_chunks" in path.read_text(encoding="utf-8", errors="replace"):
                out.append(rel)
    return out


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def backup_state(state: Path, now: dt.datetime) -> dict[str, Any]:
    """The newest off-box restore test: green, finished within ``BACKUP_MAX_AGE_H``."""
    try:
        got = json.loads((state / "restore-status.json").read_text())
        finished = dt.datetime.fromisoformat(got["finished_at"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"ok": False, "why": f"restore status unreadable ({type(exc).__name__})"}
    age_h = (now - finished).total_seconds() / 3600
    ok = got.get("status") == "green" and bool(got.get("snapshot_id")) \
        and 0 <= age_h <= BACKUP_MAX_AGE_H
    return {"ok": ok, "status": got.get("status"), "finished_at": got["finished_at"],
            "age_h": round(age_h, 1), "snapshot_id": got.get("snapshot_id")}


def comparison_state(files: Sequence[str]) -> dict[str, Any]:
    if not files:
        return {"ok": False, "why": "no comparison result given (--compare)"}
    sets = []
    for f in files:
        try:
            s = json.loads(Path(f).read_text())["summary"]
        except (OSError, ValueError, KeyError) as exc:
            return {"ok": False, "why": f"{f}: unreadable ({type(exc).__name__})"}
        failed = sum(v for k, v in s["status"].items() if k != "ok")
        sets.append({"file": f, "read": s["read"], "same_text": s["same_text"],
                     "changed_text": s["changed_text"], "failed": failed,
                     "said": f"{s['said_same']}/{s['said_compared']}",
                     "ok": s["read"] > 0 and s["changed_text"] == 0 and failed == 0
                     and s["said_same"] == s["said_compared"]})
    return {"ok": all(x["ok"] for x in sets), "sets": sets}


def check(args: argparse.Namespace, plan_digest: str | None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "comparison": comparison_state(args.compare or []),
        "backup": backup_state(Path(args.backup_state), _now()),
    }
    left = consumers()
    out["consumers"] = {"ok": not left, "still_reading_stored_text": left}
    approved = Path(args.owner_approved).read_text().strip() if args.owner_approved and \
        Path(args.owner_approved).exists() else None
    out["owner_approved"] = {"ok": bool(plan_digest) and approved == plan_digest,
                             "plan_digest": plan_digest}
    out["ok"] = all(v["ok"] for v in out.values() if isinstance(v, dict))
    return out


def _range_sql(pg: Any) -> tuple[int, int]:
    lo, hi = pg.execute("SELECT coalesce(min(field_id), 0), coalesce(max(field_id), -1) "
                        "FROM ontology.text_fields WHERE field_path = %s AND "
                        "document_kind = ANY(%s)", (FIELD, list(KINDS))).fetchone()
    return int(lo), int(hi)


def plan(pg: Any) -> dict[str, Any]:
    fields, digests = pg.execute(
        "SELECT count(*), count(*) FILTER (WHERE text_digest ~ '^[0-9a-f]{64}$') FROM "
        "ontology.text_fields WHERE field_path = %s AND document_kind = ANY(%s)",
        (FIELD, list(KINDS))).fetchone()
    lo, hi = _range_sql(pg)
    out = {"kinds": list(KINDS), "field": FIELD, "fields": int(fields),
           "fields_with_fingerprint": int(digests), "field_id_range": [lo, hi],
           "batch_fields": BATCH_FIELDS, "made_at": _now().isoformat()}
    out["digest"] = hashlib.sha256(json.dumps(
        {k: out[k] for k in ("kinds", "field", "fields", "field_id_range")},
        sort_keys=True).encode()).hexdigest()
    return out


_MOVE = ("WITH moved AS (DELETE FROM ontology.text_chunks c USING ontology.text_fields f "
         "WHERE c.field_id = f.field_id AND f.field_id >= %(lo)s AND f.field_id < %(hi)s "
         "AND f.field_path = %(field)s AND f.document_kind = ANY(%(kinds)s) RETURNING c.*) "
         f"INSERT INTO {HELD} SELECT * FROM moved")
_BACK = (f"WITH back AS (DELETE FROM {HELD} WHERE field_id >= %(lo)s AND field_id < %(hi)s "
         "RETURNING *) INSERT INTO ontology.text_chunks SELECT * FROM back")


def held_readers(pg: Any) -> list[str]:
    """Login roles other than superusers that could read the held table: must be none."""
    return [r for (r,) in pg.execute(
        "SELECT rolname FROM pg_roles WHERE rolcanlogin AND NOT rolsuper AND "
        f"(has_table_privilege(oid, '{HELD}', 'SELECT') OR "
        f"has_schema_privilege(oid, '{HELD_SCHEMA}', 'USAGE'))").fetchall()]


def _batches(pg: Any, sql: str, wait: Callable[[], None], journal: Callable[[dict], None],
             step: str) -> int:
    lo, hi = _range_sql(pg)
    total = 0
    for start in range(lo, hi + 1, BATCH_FIELDS):
        wait()
        with pg.transaction():
            cur = pg.execute(sql, {"lo": start, "hi": start + BATCH_FIELDS, "field": FIELD,
                                   "kinds": list(KINDS)})
            n = cur.rowcount
        total += n
        journal({"step": step, "field_ids": [start, start + BATCH_FIELDS], "rows": n})
    return total


def stage(pg: Any, wait: Callable[[], None], journal: Callable[[dict], None]) -> int:
    with pg.transaction():
        pg.execute(f"CREATE SCHEMA IF NOT EXISTS {HELD_SCHEMA}")
        pg.execute(f"REVOKE ALL ON SCHEMA {HELD_SCHEMA} FROM PUBLIC")
        pg.execute(f"CREATE TABLE IF NOT EXISTS {HELD} (LIKE ontology.text_chunks "
                   "INCLUDING DEFAULTS)")
        pg.execute(f"REVOKE ALL ON {HELD} FROM PUBLIC")
        readers = held_readers(pg)
        if readers:
            raise SystemExit(f"refused: roles could read {HELD}: {', '.join(readers)}")
    journal({"step": "stage_start"})
    return _batches(pg, _MOVE, wait, journal, "stage")


def undo(pg: Any, wait: Callable[[], None], journal: Callable[[dict], None]) -> int:
    if pg.execute("SELECT to_regclass(%s)", (HELD,)).fetchone()[0] is None:
        return 0
    lo, hi = pg.execute(f"SELECT coalesce(min(field_id), 0), coalesce(max(field_id), -1) "
                        f"FROM {HELD}").fetchone()
    total = 0
    for start in range(int(lo), int(hi) + 1, BATCH_FIELDS):
        wait()
        with pg.transaction():
            total += pg.execute(_BACK, {"lo": start, "hi": start + BATCH_FIELDS}).rowcount
    left = pg.execute(f"SELECT count(*) FROM {HELD}").fetchone()[0]
    journal({"step": "undo", "rows": total, "left": int(left)})
    return total


def confirm(pg: Any, journal: Callable[[dict], None], staged_at: dt.datetime,
            backup: Mapping[str, Any]) -> None:
    finished = dt.datetime.fromisoformat(str(backup.get("finished_at")))
    if not backup.get("ok") or finished <= staged_at:
        raise SystemExit("refused: needs a green restore test finished after staging began")
    with pg.transaction():
        n = pg.execute(f"SELECT count(*) FROM {HELD}").fetchone()[0]
        pg.execute(f"DROP TABLE {HELD}")
    journal({"step": "confirm", "dropped_rows": int(n),
             "backup_snapshot": backup.get("snapshot_id")})


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("step", choices=("check", "plan", "stage", "undo", "confirm"))
    ap.add_argument("--dsn", default=os.environ.get("PLX_PG_DSN", "postgresql:///plx"))
    ap.add_argument("--journal", required=True)
    ap.add_argument("--plan-file")
    ap.add_argument("--compare", action="append")
    ap.add_argument("--owner-approved")
    ap.add_argument("--owner-confirmed")
    ap.add_argument("--backup-state", default=os.path.expanduser(
        "~/.local/state/plx-offbox"))
    args = ap.parse_args(argv)
    journal_path = Path(args.journal)

    def journal(rec: dict) -> None:
        with journal_path.open("a") as f:
            f.write(json.dumps({"at": _now().isoformat(), **rec}) + "\n")
    plan_doc = json.loads(Path(args.plan_file).read_text()) if args.plan_file and \
        Path(args.plan_file).exists() else None
    if args.step == "check":
        got = check(args, plan_doc and plan_doc.get("digest"))
        print(json.dumps(got, indent=1))
        return 0 if got["ok"] else 1
    import psycopg
    with psycopg.connect(args.dsn, autocommit=True) as pg:
        if args.step == "plan":
            if not args.plan_file:
                ap.error("plan needs --plan-file")
            doc = plan(pg)
            Path(args.plan_file).write_text(json.dumps(doc, indent=1))
            journal({"step": "plan", "digest": doc["digest"], "fields": doc["fields"]})
            print(json.dumps(doc))
            return 0
        from operating.pg import wal_budget
        budget = wal_budget.Budget.for_dsn(args.dsn, free_path="/data",
                                           min_free=MIN_FREE_GB * 1024 ** 3,
                                           job="comms_text_delete")

        def wait() -> None:
            budget.wait()
        if args.step == "undo":
            print(json.dumps({"moved_back": undo(pg, wait, journal)}))
            return 0
        got = check(args, plan_doc and plan_doc.get("digest"))
        if not got["ok"]:
            print(json.dumps(got, indent=1))
            return 1
        if args.step == "stage":
            print(json.dumps({"staged": stage(pg, wait, journal)}))
            return 0
        if args.owner_confirmed != (plan_doc or {}).get("digest"):
            print("refused: --owner-confirmed must be the plan digest the owner approved",
                  file=sys.stderr)
            return 1
        started = [json.loads(line) for line in journal_path.read_text().splitlines()
                   if '"stage_start"' in line]
        if not started:
            print("refused: no stage recorded in the journal", file=sys.stderr)
            return 1
        confirm(pg, journal, dt.datetime.fromisoformat(started[-1]["at"]), got["backup"])
        print(json.dumps({"confirmed": True}))
        return 0


if __name__ == "__main__":
    sys.exit(main())
