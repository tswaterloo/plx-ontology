"""The removals a Portal key scan found, applied to the served store set-based (owner
decision 12-09), never record by record through the delta's queue.

A key scan (``integrations.source_mirror_absence``) marks every mirrored key the Portal no
longer returns missing and opens its removal in ``row_removal``, all at the scan's close
time. The delta does not follow those (``ontology.delta.portal_changes``): on 12-09 one
scan found 2,626,330 gone keys and one 6,630,006, and at ``MAX_FOLLOWED`` records a cycle
they would have held every other change back for days. Here instead, per scan:

1. ``plan``: the served objects of every binding over the scan's relation (one per
   mirrored key: a binding keyed on anything but the relation's key is refused) whose key
   the scan marked. Of an ETL re-inserted relation (``ontology.project.ETL_REINSERTED``) a
   served object whose natural record a present copy still holds is no removal: the
   projector keeps that copy instead (``Projector._collapse_reinserted``), so both go to
   ``ontology.reproject`` and the delta projects them as one record. Most gone keys of such
   a relation are copies the projector never served (12-09: 7,188 served objects over
   2,632,543 mirrored damage rows): nothing of them is in Postgres. The plan states the
   share of served objects it removes.
2. ``verify`` (GET-only, the one Workbench API client): ``SAMPLE`` keys to remove and
   ``SAMPLE`` present keys, each read where it would be in the Portal's key order (a
   keyset page from just below the key, the service's documented cursor); every key to
   remove must be gone and every present one there, else nothing is applied (a scan
   fault, a truncated read or a probe the service does not honour never wipes live data).
3. ``apply``: in batches of ``BATCH`` objects, each its own transaction under the delta's
   advisory lock: the object's ``missing_from_source_since`` and an open
   ``object_removals`` row (``missing_from_source``, since the scan's close time: what the
   projector writes for the same capture), the change feed's ``r`` rows, and the progress
   in ``load_state`` (``mass_removal:<scan>``: why, counts, the plan and verify digests).
   Nothing is deleted: the object, its versions and links stay, as history. It refuses
   when verify did not pass or is older than ``VERIFY_MAX_AGE_SECONDS``, and when the
   share of served objects it would remove now exceeds ``--max-share`` (the wipe guard:
   the share the operator read in the plan and accepts, never derived from the plan
   itself, so a scan fault that marks everything gone cannot vouch for itself) or the
   plan's own share. ``--fraction`` applies only the first part (the rehearsal) and
   reports seconds per batch. Each batch waits at most ``LOCK_WAIT`` for the delta's lock
   (refused ``delta_lock_busy``; a re-run resumes).

``auto`` (12-16, ``plx-portal-removals.timer``, hourly): the normal path. Every unapplied
scan is planned, verified and applied in turn with ``AUTO_MAX_SHARE`` as the accepted
share: a fixed safety bound (never read from the plan, so a scan fault that marks a table
gone cannot vouch for itself). A scan above it, one whose verify does not pass, one not
complete or applied then undone is held for a person, with why, in
``<state>/mass-removal/auto.json``, which the alarm names. One run at a time (a lock beside
it); each apply is the same batched, lock-bounded, resumable apply as by hand.

``status``: the scans whose removals are not applied (``unapplied``, also an alarm:
``operating.ops_alarms_portal``). The plan and verify files are kept under
``<state>/mass-removal/<scan>/`` (0600: object ids and Portal keys, no business value).

    python3 -m operating.pg.mass_removal plan|verify|apply|run|undo|status|auto --state DIR
        [--scan N] [--dsn DSN] [--max-share S] [--fraction F]
"""
from __future__ import annotations

import argparse
import base64
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import random
import sqlite3
import sys
import time
from typing import Any, Callable, Iterable, Mapping, Sequence

SAMPLE = 50
BATCH = 10_000
PROBE_PAGE = 1000
LOCK = "ontology_delta"
LOCK_WAIT = "15min"   # Postgres lock safety: a batch never waits longer on the delta
VERIFY_MAX_AGE_SECONDS = 3600   # an older check may no longer hold: verify again
PLAN_SCHEMA = "plx-mass-removal-plan/v1"
VERIFY_SCHEMA = "plx-mass-removal-verify/v1"
BASIS = "missing_from_source"
PREFIX = "mass_removal:"
# ``auto``'s accepted share: the most of a binding's served objects one scan removes with no
# person reading its plan. A safety bound (owner 12-15: removals applied on the normal path,
# never a wipe), not a meaning: the open scans of 12-16 plan 0 of 7,208 (damage) and 5 of
# 30,254 (status, 0.017%); a scan fault reads near 1 (the runbook's "stop and ask").
AUTO_MAX_SHARE = 0.02
AUTO_SCHEMA = "plx-mass-removal-auto/v1"
AUTO_FILE = "auto.json"


class Refused(Exception):
    """A typed refusal (``code``): nothing was applied."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def mirror_path(state: Path) -> Path:
    from operating.case_runtime import CASE_RUNTIME_DIR, MIRROR_FILE
    return Path(state) / CASE_RUNTIME_DIR / MIRROR_FILE


def work_dir(state: Path, scan_id: int) -> Path:
    return Path(state) / "mass-removal" / str(int(scan_id))


def _ro(path: Path) -> sqlite3.Connection:
    if not Path(path).is_file():
        raise Refused("mirror_missing", str(path))
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=60)
    conn.row_factory = sqlite3.Row
    return conn


def _write_json(path: Path, value: Mapping[str, Any]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(value, sort_keys=True, indent=1)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(text)
    tmp.replace(path)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read_json(path: Path, missing: str) -> tuple[dict[str, Any], str]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise Refused(missing, str(path)) from None
    return json.loads(text), "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- the scan

def scan_of(mirror: sqlite3.Connection, scan_id: int) -> dict[str, Any]:
    """The key scan ``scan_id``: complete, its close time and counts; refused when it is
    unknown, not complete, or its marks were undone."""
    row = mirror.execute("SELECT scan_id, relation, state, finish_json FROM absence_scan "
                         "WHERE scan_id = ?", (int(scan_id),)).fetchone()
    if row is None:
        raise Refused("scan_unknown", str(scan_id))
    done = json.loads(row["finish_json"] or "{}")
    if row["state"] != "complete" or not done.get("complete") or not done.get("at"):
        raise Refused("scan_not_complete", f"{scan_id} {row['relation']} {row['state']}")
    if done.get("reverted"):
        raise Refused("scan_reverted", f"{scan_id} {row['relation']}: {done['reverted']}")
    state = mirror.execute("SELECT key_columns_json, row_count, absent_count FROM "
                           "relation_state WHERE relation = ?", (row["relation"],)).fetchone()
    if state is None:
        raise Refused("relation_not_mirrored", row["relation"])
    return {"scan_id": int(scan_id), "relation": row["relation"], "at": done["at"],
            "basis": f"key_scan:{int(scan_id)}", "keys_missing": int(done.get("keys_missing")
                                                                     or 0),
            "key_columns": json.loads(state["key_columns_json"]),
            "keys_held": int(state["row_count"] or 0) + int(state["absent_count"] or 0)}


def bindings_over(relation: str, key_columns: Sequence[str],
                  schema: Any = None) -> list[tuple[str, str]]:
    """(type id, binding id) of every binding of the compiled schema over ``relation``,
    each keyed on the relation's own key (one object per mirrored key); any other key is
    refused (``binding_key_differs``): its objects cannot be found by key here."""
    if schema is None:
        from ontology.schema import load_schema
        schema = load_schema()
    out = []
    for type_id, spec in schema.object_types.items():
        for binding in spec.get("bindings") or ():
            if binding.get("source") != "portal_api" or binding.get("relation") != relation:
                continue
            if list(binding.get("key") or ()) != list(key_columns):
                raise Refused("binding_key_differs", f"{binding['id']}: {binding.get('key')}")
            out.append((type_id, binding["id"]))
    return sorted(out)


# the objects of a binding the store serves (no missing mark, no removal in force)
_SERVED = ("FROM ontology.objects o WHERE o.binding_id = %s AND "
           "o.missing_from_source_since IS NULL AND NOT EXISTS (SELECT 1 FROM "
           "ontology.object_removals rm WHERE rm.object_id = o.object_id AND rm.until IS NULL)")


def _served(cur: Any, binding: str) -> Iterable[str]:
    cur.execute(f"SELECT o.object_id {_SERVED} ORDER BY o.object_id", (binding,))
    for row in cur:
        yield row[0]


def _served_count(cur: Any, bindings: Sequence[str]) -> int:
    total = 0
    for binding in bindings:
        cur.execute(f"SELECT count(*) {_SERVED}", (binding,))
        total += int(cur.fetchone()[0])
    return total


def _key_of(object_id: str, binding: str, relation: str) -> str | None:
    """The mirror ``key_json`` an object id names (``delta_reproject._capture_key``)."""
    from ontology.delta_reproject import _capture_key
    hit = _capture_key(object_id, {binding: relation})
    return None if hit is None else hit[1][1]


def _marked(mirror: sqlite3.Connection, relation: str, basis: str,
            keys: Sequence[str]) -> set[str]:
    """Of ``keys``, those the scan (``basis``) marked missing and still are."""
    out: set[str] = set()
    for at in range(0, len(keys), 500):
        part = json.dumps(list(keys[at:at + 500]))
        out.update(r[0] for r in mirror.execute(
            "SELECT DISTINCT key_json FROM row_current WHERE relation = ? AND key_json IN "
            "(SELECT value FROM json_each(?)) AND absent_since_capture IS NOT NULL AND "
            "missing_basis = ?", (relation, part, basis)))
    return out


def _twins(mirror: sqlite3.Connection, relation: str, keys: set[str]
           ) -> dict[str, str]:
    """Of an ETL re-inserted relation: gone key -> a present key holding the same natural
    record (``ontology.project._natural_key``, the projector's one definition), for the
    gone keys ``keys``. One read of the relation's rows."""
    from ontology.project import ETL_REINSERTED, _natural_key
    minted = ETL_REINSERTED.get("portal_api", {}).get(relation)
    if not minted or not keys:
        return {}
    present: dict[str, str] = {}
    gone: dict[str, str] = {}
    for key_json, row_json, absent in mirror.execute(
            "SELECT key_json, row_json, absent_since_capture IS NOT NULL FROM row_current "
            "WHERE relation = ? ORDER BY key_json, run_index", (relation,)):
        if not absent or key_json in keys:
            natural = _natural_key(json.loads(row_json), minted, key_json)[0]
            if absent:
                gone[key_json] = natural
            else:
                present.setdefault(natural, key_json)
    return {key: present[natural] for key, natural in gone.items() if natural in present}


def plan(state: Path, dsn: str, scan_id: int, *, schema: Any = None) -> dict[str, Any]:
    """The removals of scan ``scan_id`` (see the module doc), written to
    ``<state>/mass-removal/<scan>/plan.json``; the plan without its lists."""
    import psycopg
    from ontology.project import object_id_of
    with closing(_ro(mirror_path(state))) as mirror:
        scan = scan_of(mirror, scan_id)
        relation, basis = scan["relation"], scan["basis"]
        bindings = bindings_over(relation, scan["key_columns"], schema)
        served: dict[str, tuple[str, str]] = {}   # object id -> (binding, key)
        with psycopg.connect(dsn) as pg, pg.cursor(name="mr_served") as cur:
            for _, binding in bindings:
                for oid in _served(cur, binding):
                    key = _key_of(oid, binding, relation)
                    if key is None:
                        raise Refused("object_key_unreadable", oid)
                    served[oid] = (binding, key)
        keys = sorted({key for _, key in served.values()})
        gone = _marked(mirror, relation, basis, keys)
        twins = _twins(mirror, relation, gone)
        present_keys = sorted(set(keys) - gone)
    remove, reproject = [], set()
    types = dict((b, t) for t, b in bindings)
    for oid, (binding, key) in sorted(served.items()):
        if key not in gone:
            continue
        if key in twins:   # the projector serves the present copy: both re-projected
            reproject.add(oid)
            reproject.add(object_id_of(types[binding], binding, json.loads(twins[key])))
        else:
            remove.append(oid)
    count = len(served)
    out = {"schema": PLAN_SCHEMA, "scan": scan, "bindings": [b for _, b in bindings],
           "objects_served": count, "objects_to_remove": len(remove),
           "objects_reprojected": len(reproject),
           "share": (len(remove) / count) if count else 0.0,
           "mirror_share": (scan["keys_missing"] / scan["keys_held"]) if scan["keys_held"]
           else 0.0,
           "remove": remove, "reproject": sorted(reproject),
           "keys_to_remove": sorted({served[o][1] for o in remove}),
           "keys_present": present_keys}
    digest = _write_json(work_dir(state, scan_id) / "plan.json", out)
    return {**_summary(out), "plan_digest": digest}


def _summary(plan_: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in plan_.items()
            if k not in ("remove", "reproject", "keys_to_remove", "keys_present")}


# --------------------------------------------------------------------------- verify

def probe_cursor(relation: str, key_columns: Sequence[str], values: Sequence[Any]
                 ) -> str | None:
    """A keyset cursor just below the key ``values`` in the service's documented shape
    (base64url JSON ``{"r", "k", "v"}``, ``workbench_read_api._cursor_key``): its last
    value one step lower (a text key less its last character, a whole number less one).
    None when the key has no such value: that key cannot be probed."""
    last = values[-1]
    if isinstance(last, str) and last:
        below: Any = last[:-1]
    elif isinstance(last, int) and not isinstance(last, bool):
        below = last - 1
    else:
        return None
    payload = {"r": relation, "k": list(key_columns), "v": [*values[:-1], below]}
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def probe(client: Any, relation: str, entry: Mapping[str, Any], key_json: str) -> str:
    """``present``, ``gone`` or ``inconclusive``: the key read where the Portal would hold
    it (one keyset page from just below it). Gone only when the page does not hold it and
    either ends or reaches past it."""
    key = json.loads(key_json)
    columns = list(entry["key"])
    values = [key.get(c) for c in columns]
    cursor = probe_cursor(relation, columns, values)
    if cursor is None:
        return "inconclusive"
    page = client.read_page(relation, entry, columns=columns, cursor=cursor,
                            page_size=PROBE_PAGE)
    seen = [[row.get(c) for c in columns] for row in page["rows"]]
    if values in seen:
        return "present"
    if page["next_cursor"] is None:
        return "gone"
    # Past the key in the Portal's own order: only when the page, in the order the Portal
    # gave it, is in this order too (else its collation differs here: undecided).
    try:
        past = bool(seen) and seen == sorted(seen) and seen[-1] > values
    except TypeError:
        past = False
    return "gone" if past else "inconclusive"


def verify(state: Path, scan_id: int, client: Any, *,
           rng: random.Random | None = None) -> dict[str, Any]:
    """``SAMPLE`` keys to remove and ``SAMPLE`` present keys of the plan, each probed
    (:func:`probe`); passed only when every key to remove is gone and every present key is
    there. Written to ``verify.json`` with the plan's digest."""
    plan_, digest = _read_json(work_dir(state, scan_id) / "plan.json", "plan_missing")
    relation = plan_["scan"]["relation"]
    pick = rng or random.SystemRandom()
    gone_sample = pick.sample(plan_["keys_to_remove"], min(SAMPLE, len(plan_["keys_to_remove"])))
    held_sample = pick.sample(plan_["keys_present"], min(SAMPLE, len(plan_["keys_present"])))
    from integrations.workbench_read_api import served_entry
    entry = served_entry(client.relations(), relation)
    results = {"to_remove": {k: probe(client, relation, entry, k) for k in gone_sample},
               "present": {k: probe(client, relation, entry, k) for k in held_sample}}
    bad = ([k for k, v in results["to_remove"].items() if v != "gone"]
           + [k for k, v in results["present"].items() if v != "present"])
    # a plan removing anything is verified only against keys the Portal still holds: a
    # probe the service ignores would read every key as gone
    passed = not bad and (not gone_sample or bool(held_sample))
    out = {"schema": VERIFY_SCHEMA, "scan_id": int(scan_id), "relation": relation,
           "plan_digest": digest, "passed": passed, "failed_keys": bad,
           "sampled": {"to_remove": len(gone_sample), "present": len(held_sample)},
           "results": results,
           "verified_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    _write_json(work_dir(state, scan_id) / "verify.json", out)
    return {k: v for k, v in out.items() if k != "results"}


# --------------------------------------------------------------------------- apply

def _progress(cur: Any, scan_id: int) -> dict[str, Any]:
    cur.execute("SELECT value FROM ontology.load_state WHERE name = %s",
                (f"{PREFIX}{int(scan_id)}",))
    row = cur.fetchone()
    return dict(row[0]) if row else {}


def _record(cur: Any, scan_id: int, value: Mapping[str, Any]) -> None:
    # an unchanged record is not written again: every load_state write moves the data
    # version (ontology.sq_data_version), which every reader of it takes for new data
    cur.execute("INSERT INTO ontology.load_state (name, value) VALUES (%s, %s) ON CONFLICT "
                "(name) DO UPDATE SET value = excluded.value, updated_at = now() "
                "WHERE ontology.load_state.value IS DISTINCT FROM excluded.value",
                (f"{PREFIX}{int(scan_id)}", json.dumps(dict(value), sort_keys=True)))


def _lock(cur: Any, log: Callable[[str], None] | None = None) -> None:
    """The delta's advisory lock for this transaction, waited for at most ``LOCK_WAIT``."""
    import psycopg
    if log:
        log("waiting for the delta's lock")
    cur.execute(f"SET LOCAL lock_timeout = '{LOCK_WAIT}'")
    try:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (LOCK,))
    except psycopg.errors.LockNotAvailable:
        raise Refused("delta_lock_busy", f"the delta held its lock over {LOCK_WAIT}; "
                      "run again (applied batches stay)") from None


def apply(state: Path, dsn: str, scan_id: int, *, max_share: float, fraction: float = 1.0,
          log: Callable[[str], None] | None = None) -> dict[str, Any]:
    """The plan's removals, a batch per transaction (see the module doc). Refused without a
    recent passed verify of this plan, or when the share it would remove now exceeds
    ``max_share`` or the plan's."""
    import psycopg
    from ontology.store import instant
    from operating.pg import change_feed
    if not 0 < fraction <= 1:
        raise Refused("fraction_invalid", str(fraction))
    if isinstance(max_share, bool) or not isinstance(max_share, (int, float)) \
            or not 0 <= max_share <= 1:
        raise Refused("max_share_invalid", str(max_share))
    folder = work_dir(state, scan_id)
    plan_, digest = _read_json(folder / "plan.json", "plan_missing")
    checked, _ = _read_json(folder / "verify.json", "verify_missing")
    if checked.get("plan_digest") != digest:
        raise Refused("verify_of_another_plan", "run verify again on this plan")
    if not checked.get("passed"):
        raise Refused("verify_failed", ",".join(checked.get("failed_keys") or ())[:400])
    try:
        verified = datetime.fromisoformat(str(checked.get("verified_at")).replace("Z", "+00:00"))
    except ValueError:
        verified = None
    if verified is None or (datetime.now(timezone.utc) - verified).total_seconds() \
            > VERIFY_MAX_AGE_SECONDS:
        raise Refused("verify_stale", f"verified {checked.get('verified_at')}: verify again")
    scan = plan_["scan"]
    with closing(_ro(mirror_path(state))) as mirror:
        now = scan_of(mirror, scan_id)   # still complete and not undone
        if now["at"] != scan["at"]:
            raise Refused("scan_changed", f"{scan['at']} -> {now['at']}")
        keys = {oid: _key_of(oid, oid.split(":", 2)[1], scan["relation"])
                for oid in plan_["remove"]}
        unread = [oid for oid, key in keys.items() if key is None]
        if unread:
            raise Refused("object_key_unreadable", unread[0])
        still = _marked(mirror, scan["relation"], scan["basis"], sorted(set(keys.values())))
    remove = [oid for oid in plan_["remove"] if keys[oid] in still]
    since = instant(scan["at"])
    why = {"scan_id": int(scan_id), "relation": scan["relation"], "since": since,
           "why": f"the Portal no longer returns these keys (key scan {int(scan_id)}, "
                  f"closed {scan['at']})", "plan_digest": digest,
           "verified_at": checked.get("verified_at")}
    batches = [remove[i:i + BATCH] for i in range(0, len(remove), BATCH)]
    todo = batches[:math.ceil(len(batches) * fraction)] if batches else []
    seconds: list[float] = []
    with psycopg.connect(dsn) as pg, pg.cursor() as cur:
        done = _progress(cur, scan_id)
        removed = int(done.get("objects_removed") or 0)
        # the wipe guard: what this scan removes (already, and still to) of what the
        # bindings served before it, never more than the plan measured
        served = _served_count(cur, plan_["bindings"]) + removed
        cur.execute("SELECT count(*) FROM ontology.objects WHERE object_id = ANY(%s) AND "
                    "missing_from_source_since IS NULL", (remove,))
        share = ((int(cur.fetchone()[0]) + removed) / served) if served else 0.0
        if share > max_share:
            raise Refused("wipe_guard", f"would remove {share:.6f} of the served objects; "
                          f"at most {max_share:.6f} was accepted")
        if share > plan_["share"]:
            raise Refused("wipe_guard", f"would remove {share:.6f} of the served objects; "
                          f"the plan measured {plan_['share']:.6f}")
        pg.commit()
        gen = change_feed.generation(cur)
        if plan_["reproject"]:
            _lock(cur, log)
            cur.execute("INSERT INTO ontology.reproject (object_id, migration) SELECT "
                        "unnest(%s::text[]), %s ON CONFLICT (object_id) DO NOTHING",
                        (plan_["reproject"], f"{PREFIX}{int(scan_id)}"))
            _record(cur, scan_id, {**why, **done, "reprojected": len(plan_["reproject"])})
            pg.commit()
            done = _progress(cur, scan_id)
        for number, batch in enumerate(todo):
            started = time.monotonic()
            _lock(cur, log)
            cur.execute("CREATE TEMP TABLE mr_batch (object_id text PRIMARY KEY) "
                        "ON COMMIT DROP")
            with cur.copy("COPY mr_batch (object_id) FROM STDIN") as copy:
                for oid in batch:
                    copy.write_row((oid,))
            # applied already (a resumed run) or no longer served: left as it is
            cur.execute("DELETE FROM mr_batch b WHERE NOT EXISTS (SELECT 1 FROM "
                        "ontology.objects o WHERE o.object_id = b.object_id AND "
                        "o.missing_from_source_since IS NULL)")
            cur.execute("UPDATE ontology.objects o SET missing_from_source_since = %s "
                        "FROM mr_batch b WHERE o.object_id = b.object_id", (since,))
            count = cur.rowcount
            cur.execute("INSERT INTO ontology.object_removals (object_id, basis, since) "
                        "SELECT object_id, %s, %s FROM mr_batch ON CONFLICT DO NOTHING",
                        (BASIS, since))
            change_feed.record_select(cur, f"{PREFIX}{int(scan_id)}:{number}", "delta", gen,
                                      "SELECT object_id FROM mr_batch", kind="r")
            removed += count
            done = {**why, **done, "objects_removed": removed,
                    "batches_done": max(int(done.get("batches_done") or 0), number + 1),
                    "batches": len(batches), "objects_planned": len(plan_["remove"]),
                    "objects_still_marked": len(remove)}
            done["complete"] = done["batches_done"] >= len(batches)
            _record(cur, scan_id, done)
            pg.commit()
            seconds.append(round(time.monotonic() - started, 3))
            if log:
                log(f"batch {number + 1}/{len(batches)}: {count} removed, {seconds[-1]} s")
        if not batches:
            _record(cur, scan_id, {**why, **done, "objects_removed": removed, "batches": 0,
                                   "objects_planned": 0, "complete": True})
            pg.commit()
        result = _progress(cur, scan_id)
    per = (sum(seconds) / len(seconds)) if seconds else 0.0
    return {**result, "share": share, "batches_run": len(todo), "batch_seconds": seconds,
            "projected_seconds_all": round(per * len(batches), 1)}


def undo(state: Path, dsn: str, scan_id: int) -> dict[str, Any]:
    """Take back what ``apply`` wrote for scan ``scan_id`` (a fault found after it): each
    planned object still carrying this scan's mark loses it and its removal row, a batch
    per transaction, with change feed ``c`` rows; ``load_state`` says it was undone. The
    queued re-projections stay (the delta settles them from the mirror)."""
    import psycopg
    from ontology.store import instant
    from operating.pg import change_feed
    plan_, _ = _read_json(work_dir(state, scan_id) / "plan.json", "plan_missing")
    since = instant(plan_["scan"]["at"])
    restored = 0
    with psycopg.connect(dsn) as pg, pg.cursor() as cur:
        gen = change_feed.generation(cur)
        for number, at in enumerate(range(0, len(plan_["remove"]), BATCH)):
            batch = plan_["remove"][at:at + BATCH]
            _lock(cur)
            cur.execute("CREATE TEMP TABLE mr_batch ON COMMIT DROP AS SELECT object_id FROM "
                        "ontology.objects WHERE object_id = ANY(%s) AND "
                        "missing_from_source_since = %s", (batch, since))
            cur.execute("DELETE FROM ontology.object_removals WHERE object_id IN (SELECT "
                        "object_id FROM mr_batch) AND since = %s AND basis = %s AND until IS "
                        "NULL", (since, BASIS))
            cur.execute("UPDATE ontology.objects SET missing_from_source_since = NULL WHERE "
                        "object_id IN (SELECT object_id FROM mr_batch)")
            restored += cur.rowcount
            change_feed.record_select(cur, f"{PREFIX}{int(scan_id)}:undo:{number}", "delta",
                                      gen, "SELECT object_id FROM mr_batch", kind="c")
            pg.commit()
        done = _progress(cur, scan_id)
        _record(cur, scan_id, {**done, "complete": False, "undone": True,
                               "objects_restored": restored, "objects_removed": 0,
                               "batches_done": 0})
        pg.commit()
    return {"scan_id": int(scan_id), "objects_restored": restored}


# --------------------------------------------------------------------------- status

def unapplied(mirror: sqlite3.Connection, applied: Mapping[int, Mapping[str, Any]],
              now: datetime | None = None) -> list[dict[str, Any]]:
    """Key scans whose marks stand (not undone, some key missing) and whose removals are not
    wholly applied (``applied``: scan id -> its ``load_state`` progress): the delta never
    follows them, so until applied the served store still holds those records. A close
    still under way counts once it began longer than ``REFRESH_BOUND_SECONDS`` before
    ``now`` (a stalled close: its marks are in, the rest wait for a run to resume it)."""
    from integrations.source_mirror_values import REFRESH_BOUND_SECONDS
    now = now or datetime.now(timezone.utc)
    out = []
    for scan_id, relation, state_, finish in mirror.execute(
            "SELECT scan_id, relation, state, finish_json FROM absence_scan WHERE "
            "finish_json IS NOT NULL ORDER BY scan_id"):
        done = json.loads(finish or "{}")
        if done.get("reverted") or not int(done.get("keys_missing") or 0):
            continue
        held = applied.get(int(scan_id)) or {}
        if held.get("complete"):
            continue
        if state_ == "in_progress":
            try:
                began = datetime.fromisoformat(str(done.get("at")).replace("Z", "+00:00"))
            except ValueError:
                began = None
            if began is not None and (now - began).total_seconds() <= REFRESH_BOUND_SECONDS:
                continue
        out.append({"scan_id": int(scan_id), "relation": relation, "state": state_,
                    "keys_missing": int(done["keys_missing"]), "closed_at": done.get("at"),
                    # applied and taken back: the mirror's marks still stand (revert them)
                    "undone": bool(held.get("undone"))})
    return out


def applied_scans(cur: Any) -> dict[int, dict[str, Any]]:
    cur.execute("SELECT name, value FROM ontology.load_state WHERE name LIKE %s",
                (PREFIX + "%",))
    out = {}
    for name, value in cur.fetchall():
        try:
            out[int(name[len(PREFIX):])] = dict(value or {})
        except ValueError:
            continue
    return out


def status(state: Path, dsn: str) -> dict[str, Any]:
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as pg, pg.cursor() as cur:
        applied = applied_scans(cur)
    with closing(_ro(mirror_path(state))) as mirror:
        return {"unapplied": unapplied(mirror, applied)}


def auto_path(state: Path) -> Path:
    return Path(state) / "mass-removal" / AUTO_FILE


def read_auto(state: Path) -> dict[str, Any] | None:
    """The last ``auto`` run's record, or None when it never ran (or cannot be read)."""
    try:
        got = json.loads(auto_path(state).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) and got.get("schema") == AUTO_SCHEMA else None


def auto(state: Path, dsn: str, client: Any, *, max_share: float = AUTO_MAX_SHARE,
         log: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Plan, verify and apply every unapplied scan whose plan removes at most ``max_share``
    of its served objects (module doc); each other scan held with its reason. Writes and
    returns the run's record (``auto.json``). ``client``: the GET-only Workbench API client
    (None: every scan with something to verify is held, ``source_unavailable``)."""
    import fcntl
    lock_path = auto_path(state).with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("auto_running", "another automatic apply holds the lock") from None
        scans = []
        # a scan held for its share stays held (its plan reads the relation's served objects
        # again, up to 10-30 min for the largest): a person reads the plan; said each run
        before = {int(e["scan_id"]): e for e in (read_auto(state) or {}).get("scans") or ()
                  if isinstance(e, dict) and e.get("held") == "share_above_automatic_bound"}
        for scan in status(state, dsn)["unapplied"]:
            sid = int(scan["scan_id"])
            entry: dict[str, Any] = {"scan_id": sid, "relation": scan["relation"],
                                     "keys_missing": scan["keys_missing"],
                                     "closed_at": scan.get("closed_at")}
            scans.append(entry)
            if scan.get("undone"):
                entry["held"] = "applied_then_undone"
                continue
            held = before.get(sid)
            if held is not None and held.get("closed_at") == scan.get("closed_at") \
                    and isinstance(held.get("plan"), dict):
                entry.update(held=held["held"], plan=held["plan"],
                             held_since=held.get("held_since") or held.get("ran_at"))
                continue
            try:
                planned = plan(state, dsn, sid)
                entry["plan"] = {k: planned[k] for k in ("objects_served", "objects_to_remove",
                                                         "objects_reprojected", "share")}
                if planned["share"] > max_share:
                    entry["held"] = "share_above_automatic_bound"
                    entry["held_since"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    continue
                if client is None:
                    raise Refused("source_unavailable", "no Workbench API URL or key")
                checked = verify(state, sid, client)
                if not checked["passed"]:
                    entry["held"] = "verify_failed"
                    entry["failed_keys"] = list(checked.get("failed_keys") or ())[:5]
                    continue
                done = apply(state, dsn, sid, max_share=max_share, log=log)
                entry["applied"] = {k: done.get(k) for k in ("objects_removed", "reprojected",
                                                             "complete", "batches_run")}
            except Refused as exc:
                entry["held"] = exc.code
                entry["detail"] = str(exc)[:300]
        out = {"schema": AUTO_SCHEMA, "max_share": max_share, "scans": scans,
               "ran_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        _write_json(auto_path(state), out)
    return out


def main(argv: Sequence[str] | None = None) -> int:
    from operating.pg import config
    parser = argparse.ArgumentParser(prog="python3 -m operating.pg.mass_removal")
    parser.add_argument("command", choices=("plan", "verify", "apply", "run", "undo",
                                            "status", "auto"))
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--scan", type=int)
    parser.add_argument("--dsn")
    parser.add_argument("--fraction", type=float, default=1.0)
    parser.add_argument("--max-share", type=float,
                        help="apply/run: the most of the served objects it may remove, "
                             "as read in the plan (0..1)")
    parser.add_argument("--base-url", default=os.environ.get("PLX_WORKBENCH_API_URL"))
    parser.add_argument("--key-env", default="PLX_WORKBENCH_API_KEY")
    args = parser.parse_args(argv)
    dsn = args.dsn or config.dsn()
    if args.command not in ("status", "auto") and args.scan is None:
        parser.error("--scan is required")
    if args.command in ("apply", "run") and args.max_share is None:
        parser.error("--max-share is required: the share of served objects the plan "
                     "showed and you accept")
    try:
        if args.command == "status":
            out: Any = status(args.state, dsn)
        elif args.command == "auto":
            from integrations.source_mirror import _build_client
            out = auto(args.state, dsn, _build_client(args.base_url, args.key_env),
                       log=lambda line: print(line, file=sys.stderr, flush=True))
        elif args.command == "undo":
            out = undo(args.state, dsn, args.scan)
        else:
            out = {}
            if args.command in ("plan", "run"):
                out["plan"] = plan(args.state, dsn, args.scan)
            if args.command in ("verify", "run"):
                from integrations.source_mirror import _build_client
                client = _build_client(args.base_url, args.key_env)
                if client is None:
                    raise Refused("source_unavailable", "no Workbench API URL or key")
                out["verify"] = verify(args.state, args.scan, client)
            if args.command in ("apply", "run"):
                out["apply"] = apply(args.state, dsn, args.scan, max_share=args.max_share,
                                     fraction=args.fraction,
                                     log=lambda line: print(line, file=sys.stderr, flush=True))
    except Refused as exc:
        print(json.dumps({"refused": exc.code, "detail": str(exc)}), flush=True)
        return 2
    print(json.dumps(out, sort_keys=True, indent=1), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
