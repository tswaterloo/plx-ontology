"""ship_swap.py: move a Spark-built comms table onto the box and swap it in (master plan
specs M4 steps 7 and 9). Run on the box from the deployed release (PYTHONPATH = the release).

  python3 deploy/spark/train/ship_swap.py ship TRAIN VIEW EXPECTED_PRINT
      stream the train copy's biz.VIEW (s7d3d, ~/train-TRAIN, port 55721) into biz.VIEW_ship,
      its indexes, ANALYZE; the copy's state row kept beside it in
      <PLX_STATE_DIR>/trains/TRAIN/ship-state-VIEW.json. Refused unless the copy was built by
      EXPECTED_PRINT and the disk budget (operating.disk_budget) grants the table's size x 1.2;
      paused while the standby lags over LAG_PAUSE_GB (resumes under LAG_RESUME_GB). Any
      failure drops VIEW_ship; the served table is never touched.
  python3 deploy/spark/train/ship_swap.py swap TRAIN VIEW
      refused unless the deployed code's print of VIEW equals the shipped copy's; then, under
      the refresh's advisory lock (waits for a running refresh), the state row, the table and
      its guarded view are swapped in one transaction and the old table dropped
      (``PLX_TRAIN_KEEP_OLD=1``: kept as VIEW_pre_TRAIN for ``unswap``).
  python3 deploy/spark/train/ship_swap.py unswap TRAIN VIEW
      the kept table and its state row back (the release that built it deployed first).

Secrets are unset by the caller's environment (this reads nothing but the two databases)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

HOST = os.environ.get("PLX_TRAIN_HOST", "s7d3d")
SSH = ["ssh", "-F", "/data/plx-state/ts-petra/ssh_config", "-o", "BatchMode=yes", HOST]
PORT = 55721
SHIP_FACTOR = 1.2       # the shipped table plus its indexes, against the copy's table size
LAG_PAUSE_GB, LAG_RESUME_GB = 8.0, 2.0   # the WAL budget's standby lag lines


def _on_copy(cmd: str) -> list[str]:
    """``cmd`` run where the copy is: over ssh, or on this host for a rehearsal on the Spark
    itself (``PLX_TRAIN_LOCAL=1``; the "box" side is then the database libpq's environment
    names, e.g. the copy: never set it on the box)."""
    return ["bash", "-c", cmd] if os.environ.get("PLX_TRAIN_LOCAL") == "1" else SSH + [cmd]


def _psql_remote(train: str) -> str:
    return ("LD_LIBRARY_PATH=$HOME/plx-ai/pg17/usr/lib/aarch64-linux-gnu $HOME/plx-ai/pg17/usr/"
            f"lib/postgresql/17/bin/psql -X -h $HOME/train-{train}/run -p {PORT} -d plx -At "
            "-v ON_ERROR_STOP=1")


def copy_sql(train: str, sql: str) -> str:
    return subprocess.run(_on_copy(_psql_remote(train) + " -c " + json.dumps(sql)),
                          capture_output=True, text=True, check=True).stdout


def state_file(train: str, view: str) -> Path:
    d = Path(os.environ.get("PLX_STATE_DIR") or "/data/plx-state") / "trains" / train
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d / f"ship-state-{view}.json"


def lag_gb(box) -> float:
    got = box.execute("SELECT coalesce(max(pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn)), 0) "
                      "FROM pg_stat_replication").fetchone()[0]
    return float(got) / 1024 ** 3


def ship(train: str, name: str, expected: str) -> int:
    import psycopg
    from operating import disk_budget
    from operating.pg import business_views as bv, business_comms as bc
    v, S, out = bv.VIEWS[name], bv.SCHEMA, f"{name}_ship"
    state = json.loads(copy_sql(train, f"select row_to_json(s) from {S}.state s where view='{name}'"))
    if state["notes"].get("code") != expected:
        print(f"refused: {name} was built by {state['notes'].get('code')}, not {expected}")
        return 2
    size = int(copy_sql(train, f"select pg_total_relation_size('{S}.{name}')").strip())
    disk_budget.reserve(f"ship:{name}", size * SHIP_FACTOR / 1024 ** 3, ttl_s=6 * 3600)
    t0 = time.time()
    try:
        from operating.pg import write_stamp
        cols = bc.columns(v)
        # the write stamp is the box's own: the copy's transaction ids mean nothing here, so
        # the COPY leaves the column out and the table's trigger stamps every row it writes
        names = ", ".join(f'"{n}"' for n, _ in cols if n != write_stamp.WRITE_STAMP)
        stamp = any(n == write_stamp.WRITE_STAMP for n, _ in cols)
        with psycopg.connect("dbname=plx", autocommit=True) as box:
            while lag_gb(box) > LAG_PAUSE_GB:
                print(json.dumps({"paused": f"standby lag {lag_gb(box):.1f} GB"}), flush=True)
                while lag_gb(box) > LAG_RESUME_GB:
                    time.sleep(30)
            box.execute(f"DROP TABLE IF EXISTS {S}.{out}")
            box.execute(f"CREATE TABLE {S}.{out} (" + ", ".join(f'"{n}" {t}' for n, t in cols)
                        + ")")
            if stamp:
                for sql in write_stamp.write_stamp_sql(f"{S}.{out}"):
                    box.execute(sql)
        src = subprocess.Popen(_on_copy(_psql_remote(train) + " -c " + json.dumps(
            f"COPY (SELECT {names} FROM {S}.{name}) TO STDOUT (FORMAT binary)")),
            stdout=subprocess.PIPE)
        dst = subprocess.run(["psql", "-X", "-d", "plx", "-v", "ON_ERROR_STOP=1", "-c",
                              f"COPY {S}.{out} ({names}) FROM STDIN (FORMAT binary)"],
                             stdin=src.stdout, capture_output=True, text=True)
        src.wait()
        if src.returncode or dst.returncode:
            raise RuntimeError(f"ship of {name} failed: {dst.stderr}")
        t1 = time.time()
        idx = [line for line in copy_sql(train, "select indexdef from pg_indexes where "
                                         f"schemaname='{S}' and tablename='{name}'").splitlines()
               if line]
        with psycopg.connect("dbname=plx", autocommit=True) as box:
            n_copy = int(copy_sql(train, f"select count(*) from {S}.{name}").strip())
            n_ship = box.execute(f"SELECT count(*) FROM {S}.{out}").fetchone()[0]
            if n_copy != n_ship:
                raise RuntimeError(f"{name}: {n_ship} rows shipped of {n_copy}")
            remapped = units_here(box, S, out)
            box.execute("SET maintenance_work_mem = '2GB'")
            for d in idx:
                on = d.split(" ON ", 1)[1].replace(f"{S}.{name} ", f"{S}.{out} ", 1)
                box.execute(("CREATE UNIQUE INDEX ON " if d.startswith("CREATE UNIQUE")
                             else "CREATE INDEX ON ") + on)
            # vacuumed here (visibility map, the remap's dead rows): an autovacuum of the new
            # table would hold the swap, whose lock timeout is under deadlock_timeout
            box.execute(f"VACUUM (ANALYZE) {S}.{out}")
        state_file(train, name).write_text(json.dumps(state))
        print(json.dumps({"view": name, "shipped": n_ship, "bytes": size,
                          "ship_s": round(t1 - t0), "index_s": round(time.time() - t1),
                          "indexes": len(idx), "units_remapped": remapped,
                          "stamped": stamp}), flush=True)
        return 0
    except BaseException:
        with psycopg.connect("dbname=plx", autocommit=True) as box:
            box.execute(f"DROP TABLE IF EXISTS {S}.{out}")
        raise
    finally:
        disk_budget.release(f"ship:{name}")


def units_here(box: Any, schema: str, table: str) -> int:
    """Give the shipped rows THIS database's comms unit ids. A unit id is the copy's
    ``comms_units`` serial: a combination new on the copy, or one the box numbered after the
    copy was taken, has a different id here, and a row keeping the copy's id would be read by
    the readers of another mailbox's unit. Each row's unit is decided again from its own
    audience key and record marks (``business_comms.UNIT_JOIN``, the build's definition), new
    combinations numbered here first; only rows whose id differs are rewritten (the table is
    not served yet). Returns how many rows changed."""
    from operating.pg import business_comms as bc
    t = f"{schema}.{table}"
    bc._ensure_units(box)
    box.execute(f"INSERT INTO {schema}.comms_units (audience_key, marks) SELECT DISTINCT "
                f"audience_keys[1], rec_marks FROM {t} WHERE cardinality(audience_keys) = 1 "
                "AND audience_keys[1] <> '' ON CONFLICT DO NOTHING")
    moved = box.execute(
        f"UPDATE {t} SET unit = u.unit FROM {schema}.comms_units u WHERE "
        f"{bc.UNIT_JOIN.format(s=t)} AND {t}.unit IS DISTINCT FROM u.unit").rowcount
    # a row no unit fits (no single audience key) must read as no unit: fail closed
    cleared = box.execute(
        f"UPDATE {t} SET unit = NULL WHERE unit IS NOT NULL AND NOT EXISTS (SELECT 1 FROM "
        f"{schema}.comms_units u WHERE {bc.UNIT_JOIN.format(s=t)})").rowcount
    return int(moved) + int(cleared)


def swap(train: str, name: str) -> int:
    """The shipped table in. ``PLX_TRAIN_KEEP_OLD=1``: the served table is kept as
    ``<view>_pre_<train>`` with its state row in the train's state directory, so ``unswap``
    can put it back (it costs its size on the disk until dropped)."""
    import psycopg
    from operating.pg import business_views as bv
    from operating.pg import business_views_code as code
    v, S, out = bv.VIEWS[name], bv.SCHEMA, f"{name}_ship"
    state = json.loads(state_file(train, name).read_text())
    if state["notes"].get("code") != code.fingerprint(v):
        print(f"refused: the deployed print {code.fingerprint(v)} is not the copy's "
              f"{state['notes'].get('code')}")
        return 2
    keep = f"{name}_pre_{train}".replace("-", "_") if os.environ.get(
        "PLX_TRAIN_KEEP_OLD") == "1" else None
    with psycopg.connect("dbname=plx", autocommit=True) as box:
        if box.execute("SELECT to_regclass(%s)", (f"{S}.{out}",)).fetchone()[0] is None:
            print(f"refused: no {S}.{out}")
            return 2
        if keep is not None:
            if box.execute("SELECT to_regclass(%s)", (f"{S}.{keep}",)).fetchone()[0]:
                print(f"refused: {S}.{keep} is kept from a swap before")
                return 2
            old = box.execute(f"SELECT row_to_json(s) FROM {S}.state s WHERE view = %s",
                              (name,)).fetchone()
            old_state_file(train, name).write_text(json.dumps(old[0] if old else None))
        t = _exchange(box, name, out, state, keep)
    print(json.dumps({"view": name, "swapped": True, "swap_s": round(time.time() - t, 3),
                      "code": state["notes"].get("code"), "kept": keep}), flush=True)
    return 0


def unswap(train: str, name: str) -> int:
    """The rollback of a kept swap: ``<view>_pre_<train>`` and its state row back, the
    train's table dropped. Refused unless the deployed print is the kept table's (deploy the
    release it was built by first)."""
    import psycopg
    from operating.pg import business_views as bv
    from operating.pg import business_views_code as code
    v, S = bv.VIEWS[name], bv.SCHEMA
    keep = f"{name}_pre_{train}".replace("-", "_")
    state = json.loads(old_state_file(train, name).read_text())
    if not state or state["notes"].get("code") != code.fingerprint(v):
        print(f"refused: the deployed print {code.fingerprint(v)} is not the kept table's "
              f"{(state or {}).get('notes', {}).get('code')}")
        return 2
    with psycopg.connect("dbname=plx", autocommit=True) as box:
        if box.execute("SELECT to_regclass(%s)", (f"{S}.{keep}",)).fetchone()[0] is None:
            print(f"refused: no {S}.{keep}")
            return 2
        t = _exchange(box, name, keep, state, None)
    print(json.dumps({"view": name, "unswapped": True, "swap_s": round(time.time() - t, 3),
                      "code": state["notes"].get("code")}), flush=True)
    return 0


def old_state_file(train: str, view: str) -> Path:
    return state_file(train, view).with_name(f"old-state-{view}.json")


def _exchange(box: Any, name: str, incoming: str, state: dict, keep: str | None) -> float:
    """``incoming`` renamed to the served name and its state row written, in one
    transaction under the refresh's lock (a running refresh is waited for) and ``swap_lock``
    (readers wait at most its lock timeout per try); the served table dropped, or renamed to
    ``keep``. Views over it (guarded ones and any other, ``swap_dependents``) made again."""
    from operating.pg import business_views as bv, swap_dependents, swap_lock
    v, S = bv.VIEWS[name], bv.SCHEMA
    box.execute("SET lock_timeout = '5s'")
    while not box.execute("SELECT pg_try_advisory_lock(%s)", (bv.REFRESH_LOCK,)).fetchone()[0]:
        time.sleep(10)   # a refresh is running: wait for it to end
    try:
        guarded = bv._guarded_views()
        with box.transaction():
            box.execute(
                f"INSERT INTO {S}.state (view, built_at, digest, rows, seconds, notes) "
                "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (view) DO UPDATE SET "
                "built_at = excluded.built_at, digest = excluded.digest, rows = "
                "excluded.rows, seconds = excluded.seconds, notes = excluded.notes",
                (name, state["built_at"], state["digest"], state["rows"], state["seconds"],
                 json.dumps(state["notes"])))

            def do() -> None:
                if guarded is not None:
                    guarded.drop(box, name, S)
                leaning = swap_dependents.save(box, f"{S}.{name}")
                swap_dependents.drop(box, leaning)
                box.execute(f"DROP TABLE IF EXISTS {S}.{name}_old")
                box.execute(f"ALTER TABLE IF EXISTS {S}.{name} RENAME TO "
                            f"{keep or name + '_old'}")
                box.execute(f"ALTER TABLE {S}.{incoming} RENAME TO {name}")
                box.execute(f"DROP TABLE IF EXISTS {S}.{name}_old")
                if guarded is not None:
                    guarded.create(box, v, S)
                swap_dependents.restore(box, leaning)
                box.execute("DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = "
                            f"'plx_api') THEN EXECUTE 'GRANT SELECT ON {S}.{name} TO plx_api'; "
                            "END IF; END $$")
            t = time.time()
            swap_lock.swap_in(box, do)
    finally:
        box.execute("SELECT pg_advisory_unlock(%s)", (bv.REFRESH_LOCK,))
    return t


def main(argv: list[str]) -> int:
    if len(argv) == 4 and argv[0] == "ship":
        return ship(argv[1], argv[2], argv[3])
    if len(argv) == 3 and argv[0] == "swap":
        return swap(argv[1], argv[2])
    if len(argv) == 3 and argv[0] == "unswap":
        return unswap(argv[1], argv[2])
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
