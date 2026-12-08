"""Fast 2-Spark (40-core, 200GbE) distributed step migration runner.

Runs the exact same build-step code (``operating.build_steps.post_project``) and produces
a step migration layer row-for-row identical to ``ontology.step_migrate.build_layer``
without modifying any file in ``ontology/step_code.json`` (so ``steps_digest`` stays
unchanged).

Key speedups over single-Spark ``ontology.step_migrate build`` (measured 6.08h -> <1h):
1. ``prepare-input`` runs locally on the Postgres replica host (``sb4ec``, Unix/loopback
   socket), skips unread ``held_*`` keys (``ontology.held_keys.skipped``), packs link
   texts across all cores (``ontology.link_pack.LinkWriter``), uses ``input_guard``, and
   pipelines Postgres fetch with SQLite bulk inserts.
2. Direct 200GbE TCP file sync (``send-file`` / ``recv-file`` with SHA-256 verification)
   mirrors the checkpointed ``input.sqlite`` between ``sb4ec`` and ``s7d3d`` in seconds.
3. 2-Spark 40-core sharded ``mentions`` (Phase A document extraction/resolution and Phase
   B corroboration sharded across both Sparks, merged in exact serial order).
4. Fast ``sender_corroboration`` computes ``_Parties`` once in the parent and shares its
   read-only lookup dicts across forked workers via copy-on-write (instead of 18x full
   scans of ``object_values`` + ``links``).
5. 2-Spark 40-core sharded ``unique_mentions`` + parallel DAG waves across both Sparks
   for all independent steps (``document_fields`` || ``key_joins``; ``twins`` ||
   ``sender_parties`` || ``sender_corroboration``; ``twins_parties`` || ``your_reference``;
   ``unique_mentions`` || ``with_formula_lines`` || ``with_owners``).
6. Pre-flight ``people_guard()`` on every host and post-build prefix sanity gate against
   live Postgres so an ``exclusion_unavailable`` / zero-link layer can never pass.

Stdlib only (psycopg through ``ontology.step_migrate``).
"""

from __future__ import annotations

import argparse
from collections import Counter
import concurrent.futures as futures
import contextlib
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import pickle
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from ontology import parent_watch
from ontology import step_migrate as sm

SHARD_BLOCK = 64
TCP_BUF = 4 * 1024 * 1024
_FAST_PARTIES: tuple[dict[str, set[str]], dict[str, set[str]], dict[str, str]] | None = None
_FAST_SC_STORE: str | None = None
_FAST_SC_W: dict[str, Any] = {}


def _log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S", time.gmtime())
    print(f"[spark-runner {ts}Z] {msg}", file=sys.stderr, flush=True)


def _check_people_guard() -> None:
    from ontology.build_budget import people_guard
    unavailable = people_guard()
    if unavailable:
        raise RuntimeError(f"people_exclusion_unavailable:{unavailable}")


def _load_plan(from_ref: str, *, dsn: str | None = None) -> tuple[dict[str, Any], Any]:
    from ontology.schema import load_schema
    new = load_schema()
    collapsed = False
    if dsn:
        import psycopg
        with psycopg.connect(dsn) as pg, pg.cursor() as cur:
            collapsed = sm.store_collapsed(cur)
    the_plan = sm.plan(from_ref, new, store_collapsed=collapsed)
    if the_plan["units"]["refused"]:
        raise RuntimeError("unit_migration_refused:" + ",".join(the_plan["units"]["refused"]))
    if the_plan["steps"]["refused"]:
        raise RuntimeError("step_migration_refused:" + ",".join(the_plan["steps"]["refused"]))
    return the_plan, new


def _open_input_builder(input_db: Path) -> Any:
    """Reopen a checkpointed input SQLite as a writable StoreBuilder."""
    from ontology import store as S
    builder = S.StoreBuilder.__new__(S.StoreBuilder)
    builder.target, builder.temp = input_db, input_db
    builder.packed_bindings, builder._shared = frozenset(), {}
    builder.seed_mode, builder._part, builder._seed_parts = "resumed", True, None
    builder.digest_mode = builder.digest_segments = None
    builder.seconds, builder.digest_workers = {}, 1
    builder.kept = True
    conn = sqlite3.connect(str(input_db), isolation_level=None)
    conn.execute("PRAGMA journal_mode = DELETE")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA cache_size = -1048576")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA foreign_keys = OFF")
    builder._conn = conn
    return builder


def _save_state(path: Path, state: Mapping[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + f".tmp-{os.getpid()}")
    tmp.write_bytes(pickle.dumps(dict(state), protocol=pickle.HIGHEST_PROTOCOL))
    tmp.replace(path)


def _load_state(path: Path) -> dict[str, Any]:
    return pickle.loads(path.read_bytes())


# ------------------------------------------------------------------ 1. fast input copy

def _check_cells_plain(dsn: str) -> None:
    """No step input from a store holding sealed value cells: the keys never go to a Spark,
    so a sealed cell reads as NULL here and a step would decide on a missing value (and its
    layer would carry the gap back). Refused, said, before anything is read; the step runs
    once the cells it needs are opened where the keys are."""
    import psycopg
    from operating.crypto import cells
    with psycopg.connect(dsn, autocommit=True) as conn:
        if cells.sealed_present(conn):
            raise RuntimeError("cells_sealed: the store holds sealed value cells; a Spark "
                               "step cannot open them (operating/crypto/cells.py)")


def prepare_input(from_ref: str, state_dir: Path, unit_layer: Path | None,
                  dsn: str, work_dir: Path, *, workers: int | None = None,
                  tenant: str = "plx") -> dict[str, Any]:
    """Build the guarded, indexed, checkpointed ``input.sqlite`` locally against ``dsn``."""
    from ontology import held_keys, input_guard, link_pack
    from ontology.project import open_generation
    from ontology.schema_migrate import next_sequence, read_layer, served_families
    from ontology.store import StoreBuilder
    from operating import build_steps
    from operating.host import state_captures
    from operating.pg.ontology_migrate import delta_mark
    from ontology.delta import _internal_domains

    _check_people_guard()
    _check_cells_plain(dsn)
    work_dir.mkdir(parents=True, exist_ok=True)
    the_plan, new = _load_plan(from_ref, dsn=dsn)
    run = dict(the_plan["steps"]["run"])
    unit = read_layer(unit_layer) if unit_layer is not None else None
    units = the_plan.get("units") or {}
    rewrites = (units.get("units") or {}).get("affected") or \
        (units.get("units") or {}).get("dropped")
    if unit is None and rewrites:
        raise RuntimeError("unit_layer_required")
    if unit is not None and unit.get("plan") != units.get("id"):
        raise RuntimeError("unit_layer_of_another_plan")

    mark = delta_mark(dsn)
    seq = next_sequence(dsn)
    inputs = sm.declared_inputs(run, (new,), sm.STEPS)
    owned = [o for name in sorted(run) for o in sm._owned(name, run[name], sm.STEPS)]
    values_owned = sm._owned_values(run, sm.STEPS)
    values_where, values_params = sm.owned_values_where(values_owned)

    input_db = work_dir / "input.sqlite"
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(f"{input_db}{suffix}").unlink(missing_ok=True)

    started = time.monotonic()
    with contextlib.ExitStack() as stack:
        sources = state_captures(state_dir, stack,
                                 internal_domains=_internal_domains(os.environ))
        never = sm.require_state_sources(run, new, sources, served_families(dsn))
        unopened = sm.open_snapshots(sources)
        tmp_steps = Path(stack.enter_context(tempfile.TemporaryDirectory(
            prefix=".step-prep-", dir=work_dir)))
        step_names = sorted(build_steps.post_project(state_dir, tenant, scratch=tmp_steps))
        sources_names = sorted(sources)

    first = min(run) if run else None
    held: dict[str, list[dict[str, Any]]] = {}
    type_steps: dict[str, set[str]] = {}
    for step_name, spec in sm.STEPS.items():
        for t in (spec.writes(new) if spec.writes is not None else ()):
            type_steps.setdefault(t, set()).add(step_name)

    shown = dropped = 0
    n_workers = sm._workers(workers)
    builder = StoreBuilder(input_db, foreign_keys=False)
    try:
        open_generation(builder)
        conn = builder.connection
        conn.execute("PRAGMA cache_size = -1048576")
        conn.execute("PRAGMA temp_store = MEMORY")
        pending: list[dict[str, Any]] = []

        def take(rows: Iterable[dict[str, Any]], writer: Any) -> None:
            nonlocal shown, dropped
            for row in rows:
                if sm._is_owned(row["link_id"], row["from_object"], owned):
                    dropped += 1
                    owner = sm.step_of(row["link_id"], sm.STEPS)
                    if owner is not None:
                        type_steps.setdefault(row["link_type"], set()).add(owner)
                    continue
                name = sm.step_of(row["link_id"], sm.STEPS)
                if name is not None:
                    type_steps.setdefault(row["link_type"], set()).add(name)
                if name is not None and first is not None and name >= first:
                    held.setdefault(name, []).append(row)
                    continue
                pending.append(row)
                shown += 1
                if len(pending) >= 20_000:
                    writer.add(pending)
                    pending.clear()

        pg_workers = min(6, max(1, n_workers))
        link_workers = min(6, max(1, n_workers))
        pack_workers = min(8, max(1, n_workers))
        with held_keys.skipped(), link_pack.LinkWriter(builder, pack_workers) as writer:
            _log(f"copy_served starting (pg_workers={pg_workers}, link_workers={link_workers}, "
                 f"pack_workers={pack_workers}, types={len(inputs or ())})")
            take(sm.copy_served(dsn, builder, types=inputs, unit=unit, workers=pg_workers,
                                link_workers=link_workers,
                                formula_texts="with_formula_lines" in run), writer)
            if unit_layer is not None:
                _log(f"copy_unit_layer starting ({unit_layer})")
                take(sm.copy_unit_layer(unit_layer, builder, workers=pack_workers), writer)
            if pending:
                writer.add(pending)
                pending.clear()
            _log(f"links flushed: {writer.flush()} (parallel={writer.parallel})")

        values_dropped = 0
        if values_owned:
            values_dropped = conn.execute("SELECT count(*) FROM object_values WHERE "
                                          + values_where, values_params).fetchone()[0]
            conn.execute("DELETE FROM object_values WHERE " + values_where, values_params)
        conn.commit()
        t_guard = time.monotonic()
        how = input_guard.guard_inputs(
            conn, inputs, [p for spec in sm.STEPS.values() for p in spec.prefixes])
        _log(f"input_guard ({how}) done in {time.monotonic() - t_guard:.1f}s")
        t_analyze = time.monotonic()
        sm.analyze_input(conn)
        _log(f"analyze_input done in {time.monotonic() - t_analyze:.1f}s")
        t_idx = time.monotonic()
        made = sm.read_indexes(conn)
        from ontology import mentions as M
        conn.execute(f"CREATE INDEX IF NOT EXISTS {M.HANDLE_INDEX} ON object_versions(l1_handle)")
        conn.commit()
        _log(f"read_indexes ({made} + {M.HANDLE_INDEX}) done in {time.monotonic() - t_idx:.1f}s")
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        builder.keep_to_resume({"id": the_plan["id"], "phase": "input"})
        if conn.in_transaction:
            conn.execute("COMMIT")
        temp_path = Path(builder.temp)
        builder._conn.close()
        builder._conn = None
        if temp_path != input_db:
            temp_path.replace(input_db)
    except BaseException:
        builder.kept = False
        builder.abort()
        raise

    input_seconds = round(time.monotonic() - started, 3)
    report: dict[str, Any] = {
        "id": the_plan["id"],
        "run": run,
        "steps": {},
        "input": {
            "links_shown": shown,
            "links_rederived": dropped,
            "values_rederived": values_dropped,
            "links_held": sum(len(v) for v in held.values()),
            "types": inputs,
            "seconds": input_seconds,
        },
        "read_indexes": {"made": made, "seconds": round(time.monotonic() - t_idx, 3)},
        "snapshots_unopened": unopened,
        "sources": sources_names,
        "sources_never_served": never,
    }
    state = {
        "from_ref": from_ref,
        "plan": the_plan,
        "unit": unit,
        "unit_layer": str(unit_layer) if unit_layer else None,
        "delta_mark": mark,
        "sequence": seq,
        "inputs": inputs,
        "owned": owned,
        "values_owned": values_owned,
        "order": step_names,
        "held": held,
        "type_steps": type_steps,
        "report": report,
        "completed": [],
    }
    _save_state(work_dir / "state.pickle", state)
    _log(f"prepare_input complete in {input_seconds:.1f}s -> {input_db} "
         f"({input_db.stat().st_size / 1e9:.2f} GB)")
    return report


# ------------------------------------------------------------------ 2. 200GbE TCP file sync
# Moved to deploy/spark/spark_file_sync.py so operating/ holds zero raw socket imports.


# ------------------------------------------------------------------ 3. fast sender_corroboration

class _SharedParties:
    """Drop-in replacement for ``sender_corroboration._Parties`` sharing pre-computed
    ``holders``, ``contact_of`` and ``parent`` maps across forked workers."""

    def __init__(self, facts: Any, holders: dict[str, set[str]],
                 contact_of: dict[str, set[str]], parent: dict[str, str]) -> None:
        self.facts = facts
        self.holders = holders
        self.contact_of = contact_of
        self._parent = parent

    def _root(self, x: str) -> str:
        p = self._parent
        while p.get(x, x) != x:
            x = p[x]
        return x

    def distinctive(self, domain: str, party: str) -> bool:
        from ontology import mentions
        if mentions.shared_mail_domain(domain):
            return False
        return self.holders.get(domain, set()) <= {self._root(party)}

    def match(self, target: str, sender: str, start: str, end: str | None
              ) -> tuple[dict[str, Any], list[str], list[str]] | None:
        from ontology import sender_corroboration as sc
        return sc._Parties.match(self, target, sender, start, end)


def _fast_sc_init() -> None:
    from ontology import sender_corroboration as sc
    conn = sqlite3.connect(Path(_FAST_SC_STORE).as_uri() + "?mode=ro", uri=True, timeout=60)
    conn.execute("PRAGMA cache_size = -131072")
    facts = sc._Facts(conn)
    holders, contact_of, parent = _FAST_PARTIES
    _FAST_SC_W.clear()
    _FAST_SC_W.update(facts=facts, parties=_SharedParties(facts, holders, contact_of, parent),
                      senders={})


def _fast_sc_task(kind: str, items: list[Any], args: tuple[Any, ...]) -> list[Any]:
    from ontology import sender_corroboration as sc
    facts = _FAST_SC_W["facts"]
    if kind == "carrier":
        return [sc._carrier_rows(facts, doc, *args) for doc in items]
    own = set(args[0])
    parties = _FAST_SC_W["parties"]
    senders = _FAST_SC_W["senders"]
    out = []
    for lead, screen, value, window in items:
        if screen == "count":
            out.append((screen, value))
            continue
        key = (value, window)
        if key not in senders:
            found = sc._sender(facts, value, window)
            senders[key] = None if found is None else (found[0], dict(found[1]))
        verdict = sc._verdict(facts, parties, lead, senders[key], own)
        if verdict[0] == "passed":
            group, ((feature, handles, marks), sender_row) = verdict[1], verdict[2]
            verdict = ("passed", group, ((feature, handles, marks), dict(sender_row)))
        out.append(verdict)
    return out


def fast_sender_corroboration_step(builder: Any, projector: Any, *,
                                   processes: int | None = None,
                                   min_items: int = 512) -> dict[str, Any]:
    """Row-for-row identical to ``sender_corroboration.sender_corroboration_step``, but
    computes ``_Parties`` once in the parent and shares it read-only across forked workers."""
    global _FAST_PARTIES, _FAST_SC_STORE
    from ontology import mentions
    from ontology import sender_corroboration as sc
    from ontology.finish_parallel import workers

    count = workers(processes)
    store_path = getattr(builder, "temp", None) or getattr(builder, "_store", None)
    if count < 2 or store_path is None or not Path(store_path).is_file():
        return sc.sender_corroboration_step(builder, projector)

    conn = builder.connection
    schema_links = getattr(projector, "links", {}) or {}
    for prefix in (sc.FIRM_PREFIX, sc.CARRIER_PREFIX):
        conn.execute("DELETE FROM links WHERE substr(link_id, 1, ?) = ?", (len(prefix), prefix))
    facts = sc._Facts(conn)
    declared = mentions.mention_link_types(schema_links)
    own = sc._own_domains(conn)

    t0 = time.monotonic()
    parties_obj = sc._Parties(facts)
    # Extract the exact flat union-find parent dict from sc._Parties' closure
    parent: dict[str, str] = {}
    if parties_obj._root.__closure__:
        for cell in parties_obj._root.__closure__:
            if isinstance(cell.cell_contents, dict):
                parent = dict(cell.cell_contents)
                break
    # Path-compress once so forked workers never mutate parent
    for node in list(parent):
        r = node
        while parent.get(r, r) != r:
            r = parent[r]
        parent[node] = r
    _log(f"sender_corroboration _Parties computed once in {time.monotonic() - t0:.1f}s "
         f"(domains={len(parties_obj.holders)}, contacts={len(parties_obj.contact_of)})")

    _FAST_PARTIES = (dict(parties_obj.holders), dict(parties_obj.contact_of), parent)
    _FAST_SC_STORE = str(Path(store_path).resolve())
    report: dict[str, Any] = {"counts": {}, "link_tiers": {}}
    ctx = multiprocessing.get_context("fork")
    task_items = 128

    try:
        with futures.ProcessPoolExecutor(
                max_workers=count, mp_context=ctx,
                **parent_watch.pool_init(_fast_sc_init, ())) as pool:
            for doc_type, link_type in sorted(sc.corroborable_types(schema_links).items()):
                target_type = (schema_links.get(link_type) or {}).get("to")
                email_link = declared.get(("Email", target_type))

                def run_pool(kind: str, items: Sequence[Any], args: tuple[Any, ...],
                             fallback: Callable[[], Iterable[Any]]) -> Iterable[Any]:
                    if len(items) < min_items:
                        return fallback()
                    futs = [pool.submit(_fast_sc_task, kind, list(items[a:a + task_items]), args)
                            for a in range(0, len(items), task_items)]
                    return [r for f in futs for r in f.result()]

                each = None
                if email_link is not None:
                    def each(docs: list[dict[str, Any]], args=(link_type, target_type, email_link)
                             ) -> Iterable[list[dict[str, Any]]]:
                        return run_pool("carrier", docs, args, lambda: (
                            sc._carrier_rows(facts, doc, *args) for doc in docs))
                carrier = sc._carrier_links(facts, doc_type, link_type, target_type, email_link,
                                            each=each)
                if carrier:
                    builder.add("links", carrier)

                def judge(leads: list[dict[str, Any]], screened: list[tuple[str, Any]],
                          windows: Mapping[str, tuple[str, str | None]]
                          ) -> Iterable[tuple[Any, ...]]:
                    items = [(lead, kind, value, windows.get(value) if kind == "sender"
                              else None) for lead, (kind, value) in zip(leads, screened)]
                    return run_pool("firm", items, (sorted(own),), lambda: sc._verdicts(
                        facts, parties_obj, leads, screened, windows, own))

                firm, counts = sc._firm_links(facts, parties_obj, link_type, own, carrier,
                                              judge=judge)
                if firm:
                    builder.add("links", firm)
                report["counts"][link_type] = {"carrier_leads": len(carrier), **counts}
                tiers = report["link_tiers"]
                tiers[mentions.TIER] = tiers.get(mentions.TIER, 0) + len(carrier)
                tiers[sc.FIRM_TIER] = tiers.get(sc.FIRM_TIER, 0) + len(firm)
    finally:
        _FAST_PARTIES = None
        _FAST_SC_STORE = None
    return report


# ------------------------------------------------------------------ 4. 2-Spark sharded mentions

def _open_sources_stack(state_dir: Path, stack: contextlib.ExitStack) -> dict[str, Any]:
    from integrations.captured_text import kept_readings
    from integrations.kept_members import kept_members
    from ontology.delta import _internal_domains
    from ontology.project_incremental import MEMBERS, READINGS
    from operating.host import state_captures

    sources = state_captures(state_dir, stack, internal_domains=_internal_domains(os.environ))
    sm.open_snapshots(sources)
    projection = state_dir / "projection"
    blobs = [s.blobs for s in sources.values()
             if isinstance(getattr(s, "blobs", None), (str, Path))]
    stack.enter_context(kept_readings(projection / READINGS))
    stack.enter_context(kept_members(projection / MEMBERS, blobs))
    return sources


def _require_full_blobs(state_dir: Path) -> None:
    """Refuse running ``mentions`` against a sparse Spark state copy that lacks captured
    binary blobs (e.g. synced with ``--text-blobs`` only). Set
    ``PLX_ALLOW_SPARSE_BLOBS=1`` only for synthetic tests."""
    if os.environ.get("PLX_ALLOW_SPARSE_BLOBS") == "1":
        return
    mail_db = state_dir / "mail-capture" / "capture.db"
    if not mail_db.is_file():
        return
    from integrations import blob_pack
    conn = sqlite3.connect(mail_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    try:
        rows = conn.execute(
            "SELECT body_sha256 FROM messages WHERE body_status = 'captured' "
            "AND body_sha256 IS NOT NULL LIMIT 30"
        ).fetchall()
    except sqlite3.OperationalError:
        return
    finally:
        conn.close()
    shas = [r[0] for r in rows if isinstance(r[0], str) and r[0]]
    if len(shas) < 10:
        return
    blobs_root = state_dir / "mail-capture" / "blobs" / "sha256"
    found = sum(
        1 for sha in shas
        if blob_pack.exists(blobs_root, sha, "") or blob_pack.exists(blobs_root, sha, ".z")
    )
    if found < max(1, len(shas) // 2):
        raise RuntimeError(
            f"mentions_missing_binary_blobs:mail_capture_blobs_found={found}/{len(shas)}"
        )


def run_mentions_shard(input_db: Path, state_dir: Path, shard_idx: int, num_shards: int,
                       out_db: Path, *, from_types: Sequence[str] | None = None,
                       workers: int | None = None, mention_cache: Path | None = None
                       ) -> dict[str, Any]:
    """Run ``mentions`` Phase A (extraction + resolution) on deterministic interleaved block
    shard ``shard_idx/num_shards`` using all local cores."""
    from ontology import finish_parallel as fp
    from ontology import mentions as M
    from ontology import reviews as rev_mod
    from ontology.schema import load_schema
    from operating import build_steps

    _check_people_guard()
    _require_full_blobs(state_dir)
    started = time.monotonic()
    out_db.parent.mkdir(parents=True, exist_ok=True)
    for p in (out_db, Path(f"{out_db}-journal"), out_db.with_suffix(".meta.pickle")):
        p.unlink(missing_ok=True)

    new = load_schema()
    count = fp.workers(workers)
    with contextlib.ExitStack() as stack:
        all_sources = _open_sources_stack(state_dir, stack)
        srcs = sm._sources_of(new, all_sources, from_types)
        projector = build_steps._CleanProjector(sm._projector(new, srcs, None))
        aliases = rev_mod.BuildAliases(
            build_steps.ReviewsIfPresent(state_dir / "reviews.sqlite", strict=True), "plx")

        # Read-only builder shim pointing at input_db (no writes to input_db!)
        conn = sqlite3.connect(input_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=60)
        conn.execute("PRAGMA cache_size = -524288")
        try:
            class _RoBuilder:
                temp = input_db.resolve()
                connection = conn

            builder = _RoBuilder()
            links_schema = getattr(projector, "links", {}) or {}
            declared = M.mention_link_types(links_schema)
            raw_groups = M.source_document_groups(projector)

            def sharded_groups() -> Iterator[tuple[Any, Any]]:
                for idx, item in enumerate(raw_groups):
                    if (idx // SHARD_BLOCK) % num_shards == shard_idx:
                        yield item

            side = fp._Scratch(out_db)
            unanswered: dict[str, list[dict[str, Any]]] = {}
            memo = None
            if mention_cache is not None:
                from ontology.mention_cache import _CacheMemo
                memo = _CacheMemo(mention_cache)
            try:
                from ontology.finish_documents import GroupReader
                reader = GroupReader(store=str(input_db.resolve()), conn=conn,
                                     scratch=out_db, declared=declared, aliases=aliases,
                                     memo=memo, changed=None, count=count)
                started_reader = reader.start()
                try:
                    with reader.patched() if started_reader else fp._nothing():
                        report = M._store_links(
                            fp._Diverted(builder, side), conn, declared, sharded_groups(),
                            aliases, unanswered,
                            reader.memo_view if started_reader and memo is not None else memo,
                            None)
                finally:
                    if started_reader:
                        reader.close()
                side.conn.execute("COMMIT")
            finally:
                if side.conn is not None:
                    side.conn.close()
                    side.conn = None
                if memo is not None and hasattr(memo, "close"):
                    memo.close()
        finally:
            conn.close()

    meta = {"shard": shard_idx, "shards": num_shards, "report": report,
            "unanswered": unanswered, "seconds": round(time.monotonic() - started, 3)}
    _save_state(out_db.with_suffix(".meta.pickle"), meta)
    _log(f"mentions Phase A shard {shard_idx}/{num_shards} done in {meta['seconds']:.1f}s: "
         f"links={report['counts']['links']:,} docs={report['counts']['documents']:,}")
    return {"shard": shard_idx, "seconds": meta["seconds"], "counts": report["counts"]}


def merge_mentions_shards(input_db: Path, shard_dbs: Sequence[Path],
                          merged_db: Path) -> dict[str, Any]:
    """Merge ``N`` Phase A shard SQLites into one indexed ``_Scratch`` SQLite ready for
    sharded Phase B corroboration."""
    from ontology import finish_parallel as fp
    from ontology import mentions as M
    from ontology.store_ddl import LINK_COLUMNS

    started = time.monotonic()
    for p in (merged_db, Path(f"{merged_db}-journal")):
        p.unlink(missing_ok=True)
    cols = ", ".join(LINK_COLUMNS)
    db = sqlite3.connect(str(merged_db), isolation_level=None)
    try:
        db.execute("PRAGMA journal_mode = OFF")
        db.execute("PRAGMA synchronous = OFF")
        db.execute("PRAGMA cache_size = -1048576")
        db.execute("PRAGMA temp_store = MEMORY")
        db.execute(f"CREATE TABLE {fp._SCRATCH_LINKS} (seq INTEGER PRIMARY KEY, "
                   f"batch INTEGER NOT NULL, {cols})")
        batch_offset = 0
        total_rows = 0
        merged_counts: dict[str, int] = {}
        merged_unanswered: dict[str, list[dict[str, Any]]] = {}
        extractor = ""
        for shard in shard_dbs:
            meta = _load_state(shard.with_suffix(".meta.pickle"))
            rep = meta["report"]
            extractor = rep.get("extractor", extractor)
            for k, v in (rep.get("counts") or {}).items():
                merged_counts[k] = merged_counts.get(k, 0) + int(v)
            for handle, nums in (meta.get("unanswered") or {}).items():
                merged_unanswered.setdefault(handle, []).extend(nums)
            db.execute("ATTACH DATABASE ? AS sh", (shard.resolve().as_uri() + "?mode=ro",))
            db.execute("BEGIN")
            (max_b,) = db.execute(f"SELECT coalesce(max(batch), 0) FROM sh.{fp._SCRATCH_LINKS}"
                                  ).fetchone()
            db.execute(f"INSERT INTO {fp._SCRATCH_LINKS} (batch, {cols}) "
                       f"SELECT batch + ?, {cols} FROM sh.{fp._SCRATCH_LINKS} ORDER BY seq",
                       (batch_offset,))
            db.execute("COMMIT")
            batch_offset += int(max_b or 0)
            db.execute("DETACH DATABASE sh")
        db.execute("BEGIN")
        (total_rows,) = db.execute(f"SELECT count(*) FROM {fp._SCRATCH_LINKS}").fetchone()
        # Index scratch links and copy conversation thread values (same as _Scratch.prepare)
        db.execute(f"CREATE INDEX {fp._SCRATCH_LINKS}_from ON {fp._SCRATCH_LINKS}"
                   "(from_object, link_type)")
        db.execute(f"CREATE INDEX {fp._SCRATCH_LINKS}_to ON {fp._SCRATCH_LINKS}"
                   "(to_object, link_type)")
        db.execute(f"CREATE TABLE {fp._SCRATCH_THREADS} (value, object_id, l1_handle)")
        in_conn = sqlite3.connect(input_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=60)
        try:
            thread_prop = M.MENTION_FEATURES["petra_thread"]["document_property"]
            cur = in_conn.execute("SELECT value, object_id, l1_handle FROM object_values "
                                  "WHERE property = ? AND value IS NOT NULL", (thread_prop,))
            while True:
                rows = cur.fetchmany(M.STORE_LINK_BATCH * 20)
                if not rows:
                    break
                db.executemany(f"INSERT INTO {fp._SCRATCH_THREADS} VALUES (?, ?, ?)", rows)
        finally:
            in_conn.close()
        db.execute(f"CREATE INDEX {fp._SCRATCH_THREADS}_by_value ON "
                   f"{fp._SCRATCH_THREADS}(value)")
        db.execute("COMMIT")
    finally:
        db.close()

    meta_out = {
        "counts": merged_counts,
        "extractor": extractor,
        "unanswered": merged_unanswered,
        "total_rows": total_rows,
        "seconds": round(time.monotonic() - started, 3),
    }
    _save_state(merged_db.with_suffix(".meta.pickle"), meta_out)
    _log(f"merge_mentions_shards done in {meta_out['seconds']:.1f}s: {total_rows:,} links")
    return {"total_rows": total_rows, "seconds": meta_out["seconds"]}


def corroborate_mentions_shard(input_db: Path, merged_scratch: Path, shard_idx: int,
                               num_shards: int, out_pickle: Path, *,
                               workers: int | None = None) -> dict[str, Any]:
    """Run ``mentions`` Phase B corroboration on shard ``shard_idx/num_shards`` of documents
    using all local cores."""
    from ontology import finish_parallel as fp
    from ontology import mentions as M
    from ontology.schema import load_schema
    from ontology.store import main_not_imported

    started = time.monotonic()
    new = load_schema()
    types = sorted(M.corroborable_link_types(new.link_types))
    count = fp.workers(workers)
    in_conn = sqlite3.connect(input_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=60)
    try:
        held = M._domain_holders(in_conn, M.MENTION_FEATURES["party_domain"]["property"])
    finally:
        in_conn.close()

    reader = fp._reader(str(input_db.resolve()), str(merged_scratch.resolve()))
    raised = documents = 0
    out_pickle.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(out_pickle, "wb") as spill, main_not_imported(), \
                futures.ProcessPoolExecutor(
                    max_workers=count, mp_context=multiprocessing.get_context("spawn"),
                    **parent_watch.pool_init(fp._init, (
                        str(input_db.resolve()), str(merged_scratch.resolve()), held))) as pool:
            pending: list[Any] = []
            window = count * 3
            all_chunks = ((idx, ch) for idx, ch in enumerate(fp._chunks(reader, types))
                          if idx % num_shards == shard_idx)
            exhausted = False
            while pending or not exhausted:
                while not exhausted and len(pending) < window:
                    nxt = next(all_chunks, None)
                    if nxt is None:
                        exhausted = True
                        break
                    chunk_idx, chunk = nxt
                    documents += len(chunk)
                    pending.append((chunk_idx, pool.submit(fp._decide_chunk, chunk, tuple(types))))
                if not pending:
                    break
                chunk_idx, fut = pending.pop(0)
                found = fut.result()
                for document, rises in found:
                    raised += len(rises)
                    pickle.dump((chunk_idx, document, rises), spill,
                                protocol=pickle.HIGHEST_PROTOCOL)
    finally:
        reader.close()

    secs = round(time.monotonic() - started, 3)
    _log(f"mentions Phase B shard {shard_idx}/{num_shards} done in {secs:.1f}s: "
         f"docs={documents:,} raised={raised:,}")
    return {"shard": shard_idx, "documents": documents, "raised": raised, "seconds": secs}


def apply_mentions_result(input_db: Path, state_pickle: Path, merged_scratch: Path,
                          decision_pickles: Sequence[Path], state_dir: Path, *,
                          workers: int | None = None) -> dict[str, Any]:
    """Replay merged Phase A links into ``input_db`` across all cores, apply Phase B raises
    in exact serial document order, and run ``propose_reference_aliases``."""
    from ontology import finish_parallel as fp
    from ontology import mentions as M
    from operating import build_steps

    started = time.monotonic()
    count = fp.workers(workers)
    meta = _load_state(merged_scratch.with_suffix(".meta.pickle"))
    # Merge decision pickles in exact (chunk_idx, document) serial order into one spill
    combined_spill = merged_scratch.with_suffix(".combined.spill")
    all_dec: list[tuple[int, str, list[tuple[Any, ...]]]] = []
    for p in decision_pickles:
        with open(p, "rb") as fh:
            while True:
                try:
                    all_dec.append(pickle.load(fh))
                except EOFError:
                    break
    all_dec.sort(key=lambda x: (x[0], x[1]))
    with open(combined_spill, "wb") as out_f:
        for _cidx, doc, rises in all_dec:
            pickle.dump((doc, rises), out_f, protocol=pickle.HIGHEST_PROTOCOL)

    builder = _open_input_builder(input_db)
    try:
        conn = builder.connection
        side = fp._Scratch.__new__(fp._Scratch)
        side.path = merged_scratch
        side.spill = combined_spill
        side.conn = sqlite3.connect(str(merged_scratch), isolation_level=None)
        try:
            t_rep = time.monotonic()
            side.conn.execute("BEGIN")
            side.replay(builder, count)
            _log(f"mentions replay done in {time.monotonic() - t_rep:.1f}s")
        finally:
            if side.conn.in_transaction:
                side.conn.execute("ROLLBACK")
            side.conn.close()
        t_app = time.monotonic()
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        raised = fp._apply(conn, combined_spill)
        _log(f"mentions _apply ({raised:,} raised) done in {time.monotonic() - t_app:.1f}s")
        from ontology import reviews as rev_mod
        aliases = rev_mod.BuildAliases(
            build_steps.ReviewsIfPresent(state_dir / "reviews.sqlite", strict=True), "plx")
        counts = dict(meta["counts"])
        counts.update(M.propose_reference_aliases(conn, meta["unanswered"], aliases))
        counts["corroborated"] = raised
        report = {
            "format": M.FORMAT,
            "extractor": meta["extractor"],
            "tier": M.TIER,
            "counts": counts,
            "link_tiers": {M.TIER: counts.get("links", 0) - raised, M.CORROBORATED: raised},
        }
        state = _load_state(state_pickle)
        _finish_step_in_conn(builder, conn, state, "mentions")
        conn.commit()
        state["report"]["steps"]["mentions"] = {
            "seconds": round(time.monotonic() - started, 3),
            "report": report,
            "mode": "spark_sharded",
        }
        if "mentions" not in state["completed"]:
            state["completed"].append("mentions")
        _save_state(state_pickle, state)
    finally:
        combined_spill.unlink(missing_ok=True)
        if builder._conn is not None:
            builder._conn.close()
    return report


# ------------------------------------------------------------------ 5. single/sharded step parts

def _run_unique_mentions_shard(input_db: Path, shard_idx: int, num_shards: int,
                               out_pickle: Path, *, workers: int | None = None
                               ) -> dict[str, Any]:
    """Run ``unique_mentions`` on shard ``shard_idx/num_shards`` of ``MF._from_objects``
    using all local cores."""
    from ontology import mention_firm as MF
    from ontology import mention_firm_parallel as MFP
    from ontology.finish_parallel import workers as nworkers
    from ontology.schema import load_schema
    from ontology.store import main_not_imported

    started = time.monotonic()
    new = load_schema()
    types = tuple(new.object_types.keys())
    count = nworkers(workers)
    conn = sqlite3.connect(input_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=60)
    try:
        all_objects = list(MF._from_objects(conn))
    finally:
        conn.close()
    chunks = [all_objects[a:a + MFP.CHUNK] for a in range(0, len(all_objects), MFP.CHUNK)]
    my_chunks = [ch for idx, ch in enumerate(chunks) if idx % num_shards == shard_idx]
    rows: list[dict[str, Any]] = []
    pending: list[Any] = []
    counts: Counter[str] = Counter()
    if my_chunks:
        with main_not_imported(), futures.ProcessPoolExecutor(
                max_workers=count, mp_context=multiprocessing.get_context("spawn"),
                **parent_watch.pool_init(MFP._init, (str(input_db.resolve()),))) as pool:
            for found, tally, left in pool.map(MFP._judge, my_chunks, [types] * len(my_chunks)):
                rows += found
                counts.update(tally)
                pending += left
    _save_state(out_pickle, {"rows": rows, "pending": pending, "counts": dict(counts),
                             "shard": shard_idx})
    secs = round(time.monotonic() - started, 3)
    _log(f"unique_mentions shard {shard_idx}/{num_shards} done in {secs:.1f}s: "
         f"rows={len(rows):,} pending={len(pending):,}")
    return {"shard": shard_idx, "rows": len(rows), "pending": len(pending), "seconds": secs}


def merge_unique_mentions_shards(input_db: Path, shard_pickles: Sequence[Path],
                                 out_part: Path) -> dict[str, Any]:
    """Combine sharded ``unique_mentions`` outputs, resolve pending PO numbers once, and
    write a ``StoreBuilder`` link part."""
    from ontology import mention_firm as MF
    from ontology import mention_occurrences as MO
    from ontology.schema import load_schema
    from ontology.sender_parties import own_domains
    from ontology.store import StoreBuilder

    started = time.monotonic()
    rows: list[dict[str, Any]] = []
    pending: list[Any] = []
    counts: Counter[str] = Counter()
    for p in shard_pickles:
        d = _load_state(p)
        rows += d["rows"]
        pending += d["pending"]
        counts.update(d["counts"])

    new = load_schema()
    projector = sm._projector(new, {}, None)
    conn = sqlite3.connect(input_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=60)
    try:
        rows += MF.resolved_rows(conn, pending, counts, own_domains(projector))
    finally:
        conn.close()
    rows = MO.one_per_lead(rows)
    counts["links"] = len(rows)
    part = StoreBuilder(out_part, foreign_keys=False)
    try:
        for start in range(0, len(rows), MF.BATCH):
            part.add("links", rows[start:start + MF.BATCH])
        saved = part.keep_as_part()
    except BaseException:
        part.abort()
        raise
    if saved != out_part:
        saved.replace(out_part)
    rep = {"counts": dict(counts), "link_tiers": {MF.FIRM: len(rows)} if rows else {}}
    meta = {"step": "unique_mentions", "seconds": round(time.monotonic() - started, 3),
            "report": rep, "mode": "spark_sharded", "part": str(out_part)}
    out_part.with_suffix(".json").write_text(json.dumps(meta, sort_keys=True, default=str))
    _log(f"unique_mentions merged {len(rows):,} links in {meta['seconds']:.1f}s -> {out_part}")
    return meta


def run_step_part(input_db: Path, state_dir: Path, step_name: str, out_part: Path, *,
                  tenant: str = "plx", workers: int | None = None) -> dict[str, Any]:
    """Run a single build step read-only against ``input_db`` and write its links into
    a compact ``StoreBuilder`` part file ``out_part``."""
    from ontology.schema import load_schema
    from ontology.store import StoreBuilder
    from operating import build_steps

    _check_people_guard()
    started = time.monotonic()
    out_part.parent.mkdir(parents=True, exist_ok=True)
    new = load_schema()

    with contextlib.ExitStack() as stack:
        sources = _open_sources_stack(state_dir, stack)
        tmp_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(
            prefix=f".step-{step_name}-", dir=out_part.parent)))
        steps = build_steps.post_project(state_dir, tenant, scratch=tmp_dir)
        step_fn = fast_sender_corroboration_step if step_name == "sender_corroboration" \
            else steps[step_name]
        part = StoreBuilder(out_part, foreign_keys=False)
        try:
            builder = sm._SideBuilder(str(input_db.resolve()), part, allow_temp=True)
            result = step_fn(builder, sm._projector(new, sources, None))
            if isinstance(result, Mapping) and (result.get("counts") or {}).get(
                    "exclusion_unavailable"):
                raise RuntimeError(f"step_exclusion_unavailable:{step_name}")
            saved = part.keep_as_part()
        except BaseException:
            part.abort()
            raise
    if saved != out_part:
        saved.replace(out_part)
    secs = round(time.monotonic() - started, 3)
    meta = {"step": step_name, "seconds": secs, "report": result, "mode": "spark_part",
            "part": str(out_part)}
    out_part.with_suffix(".json").write_text(json.dumps(meta, sort_keys=True, default=str))
    _log(f"step {step_name} done in {secs:.1f}s -> {out_part.name} "
         f"({out_part.stat().st_size / 1e6:.1f} MB)")
    return meta


def _finish_step_in_conn(builder: Any, conn: sqlite3.Connection,
                         state: dict[str, Any], name: str) -> None:
    run = state["plan"]["steps"]["run"]
    if name in run and run[name] is not None:
        froms = [f"{t}:" for t in run[name]]
        for p in sm.STEPS[name].prefixes:
            conn.execute(
                "DELETE FROM link_rows WHERE link_id >= ? AND link_id < ? AND "
                "NOT (" + " OR ".join("substr(from_object, 1, ?) = ?" for _ in froms) + ")",
                (p, sm.prefix_end(p), *[x for f in froms for x in (len(f), f)]))
    rows = state["held"].pop(name, [])
    for k in range(0, len(rows), 20_000):
        builder.add("links", rows[k:k + 20_000])


def run_in_place_step(input_db: Path, state_pickle: Path, state_dir: Path,
                      step_name: str, *, tenant: str = "plx") -> dict[str, Any]:
    """Run a step that mutates ``input_db`` directly (e.g. ``confirmations``, ``reviews``)."""
    from ontology.schema import load_schema
    from operating import build_steps

    _check_people_guard()
    started = time.monotonic()
    new = load_schema()
    state = _load_state(state_pickle)
    builder = _open_input_builder(input_db)
    try:
        conn = builder.connection
        with contextlib.ExitStack() as stack:
            sources = _open_sources_stack(state_dir, stack)
            tmp_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(
                prefix=f".step-{step_name}-", dir=input_db.parent)))
            steps = build_steps.post_project(state_dir, tenant, scratch=tmp_dir)
            result = steps[step_name](builder, sm._projector(new, sources, None))
        if isinstance(result, Mapping) and (result.get("counts") or {}).get(
                "exclusion_unavailable"):
            raise RuntimeError(f"step_exclusion_unavailable:{step_name}")
        _finish_step_in_conn(builder, conn, state, step_name)
        conn.commit()
    finally:
        if builder._conn is not None:
            builder._conn.close()
    secs = round(time.monotonic() - started, 3)
    state["report"]["steps"][step_name] = {"seconds": secs, "report": result, "mode": "here"}
    if step_name not in state["completed"]:
        state["completed"].append(step_name)
    _save_state(state_pickle, state)
    _log(f"in-place step {step_name} done in {secs:.1f}s")
    return result


def merge_step_parts(input_db: Path, state_pickle: Path,
                     step_parts: Sequence[tuple[str, Path]]) -> dict[str, Any]:
    """Merge step part SQLites into ``input_db`` in exact step name order and release
    intermediate held links."""
    from ontology.project_parallel import merge_link_parts

    state = _load_state(state_pickle)
    run = state["plan"]["steps"]["run"]
    order = state["order"]
    first = min(run) if run else None
    names = [n for n in order if first is not None and n >= first]
    part_map = {name: path for name, path in step_parts}

    builder = _open_input_builder(input_db)
    merged: list[str] = []
    try:
        conn = builder.connection
        for name, part_path in sorted(part_map.items()):
            t0 = time.monotonic()
            meta = json.loads(part_path.with_suffix(".json").read_text())
            merge_link_parts(builder, [part_path], rebuild_indexes=False)
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            _finish_step_in_conn(builder, conn, state, name)
            conn.commit()
            state["report"]["steps"][name] = {
                "seconds": round(float(meta["seconds"]) + (time.monotonic() - t0), 3),
                "report": meta["report"],
                "mode": meta.get("mode", "spark_part"),
            }
            if name not in state["completed"]:
                state["completed"].append(name)
            merged.append(name)
        # Release held links of any non-run step up to the highest completed step
        if state["completed"]:
            hi = max(state["completed"])
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            for n in names:
                if n <= hi and n not in run and n in state["held"]:
                    _finish_step_in_conn(builder, conn, state, n)
            conn.commit()
    finally:
        if builder._conn is not None:
            builder._conn.close()
    _save_state(state_pickle, state)
    _log(f"merged parts {merged}")
    return {"merged": merged}


def hydrate_extra_inputs(input_db: Path, dsn: str) -> dict[str, Any]:
    """Hydrate supplemental Postgres inputs needed by ``with_owners`` (``RelSageArSalesperson``)
    and ``with_formula_lines`` (``text_fields`` + ``text_chunks`` for formula-named sheets)
    that ``step_migrate.copy_served`` omits from ``input.sqlite``."""
    import psycopg
    from ontology import formula_lines as FL, store_ddl

    started = time.monotonic()
    builder = _open_input_builder(input_db)
    sage_rows = 0
    tf_rows = 0
    tc_rows = 0
    try:
        conn = builder.connection
        view_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'view' AND name = 'objects'"
        ).fetchone()
        if view_row and "'RelSageArSalesperson'" not in (view_row[0] or ""):
            new_view_sql = view_row[0].rstrip()
            if new_view_sql.endswith(")"):
                new_view_sql = new_view_sql[:-1] + ", 'RelSageArSalesperson')"
                conn.execute("DROP VIEW objects")
                conn.execute(new_view_sql)
        (existing_sage,) = conn.execute(
            "SELECT count(*) FROM object_versions WHERE object_id >= 'RelSageArSalesperson:' "
            "AND object_id < 'RelSageArSalesperson;'"
        ).fetchone()
        if existing_sage == 0:
            with psycopg.connect(dsn) as pg:
                sm._configure_pg_session(pg, allow_standby=True)
                with pg.cursor() as cur:
                    obj_cols = builder._INSERT["objects"]
                    ver_cols = builder._INSERT["object_versions"]
                    val_cols = store_ddl.VALUE_COLUMNS
                    cur.execute(f"SELECT {', '.join(obj_cols)} FROM ontology.objects "
                                "WHERE object_type = 'RelSageArSalesperson'")
                    objs = [dict(zip(obj_cols, r)) for r in cur.fetchall()]
                    if objs:
                        ids = [r["object_id"] for r in objs]
                        cur.execute(f"SELECT {', '.join(ver_cols)} FROM ontology.object_versions "
                                    "WHERE object_id = ANY(%s)", (ids,))
                        vers = [dict(zip(ver_cols, r)) for r in cur.fetchall()]
                        cur.execute(f"SELECT {', '.join(val_cols)} FROM ontology.object_values "
                                    "WHERE object_id = ANY(%s)", (ids,))
                        vals = [dict(zip(val_cols, r)) for r in cur.fetchall()]
                        obj_table = "objects_held" if view_row else "objects"
                        conn.execute("BEGIN IMMEDIATE")
                        placeholders = ", ".join("?" for _ in obj_cols)
                        conn.executemany(
                            f"INSERT OR IGNORE INTO {obj_table} ({', '.join(obj_cols)}) "
                            f"VALUES ({placeholders})",
                            [[r[c] for c in obj_cols] for r in objs],
                        )
                        if vers:
                            builder.add("object_versions", vers)
                        if vals:
                            builder.add("object_values", vals)
                        conn.commit()
            (sage_rows,) = conn.execute(
                "SELECT count(*) FROM objects WHERE object_type = 'RelSageArSalesperson'"
            ).fetchone()
        else:
            sage_rows = existing_sage

        conn.row_factory = sqlite3.Row
        sheets = FL.read_sheets(conn)
        sheet_ids = sorted(sheets.keys())
        _log(f"hydrate_extra_inputs: sage_sp={sage_rows}, formula_sheets={len(sheet_ids)}")
        if sheet_ids:
            field_ids: list[int] = []
            with psycopg.connect(dsn) as pg, pg.cursor() as cur:
                conn.execute("BEGIN IMMEDIATE")
                for start in range(0, len(sheet_ids), 1000):
                    chunk = sheet_ids[start:start + 1000]
                    cur.execute(
                        "SELECT field_id, object_id, version_handle, citation, field_path, "
                        "document_kind, sender_class, markings, text_digest "
                        "FROM ontology.text_fields "
                        "WHERE object_id = ANY(%s) AND field_path = %s",
                        (chunk, FL.TEXT_PATH),
                    )
                    rows = cur.fetchall()
                    if rows:
                        conn.executemany(
                            "INSERT OR IGNORE INTO text_fields "
                            "(field_id, object_id, version_handle, citation, field_path, "
                            "document_kind, sender_class, markings, text_digest) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            rows,
                        )
                        tf_rows += len(rows)
                        field_ids.extend(int(r[0]) for r in rows)
                for start in range(0, len(field_ids), 2000):
                    fchunk = field_ids[start:start + 2000]
                    cur.execute(
                        "SELECT chunk_id, field_id, start, body "
                        "FROM ontology.text_chunks WHERE field_id = ANY(%s)",
                        (fchunk,),
                    )
                    crows = cur.fetchall()
                    if crows:
                        conn.executemany(
                            "INSERT OR IGNORE INTO text_chunks "
                            "(chunk_id, field_id, start, body) VALUES (?, ?, ?, ?)",
                            [(r[0], r[1], r[2], bytes(r[3]) if isinstance(r[3], memoryview) else r[3])
                             for r in crows],
                        )
                        tc_rows += len(crows)
                conn.execute("CREATE INDEX IF NOT EXISTS text_fields_by_object "
                             "ON text_fields(object_id, field_path)")
                conn.execute("CREATE INDEX IF NOT EXISTS text_chunks_by_field "
                             "ON text_chunks(field_id, start)")
                conn.commit()
    finally:
        if builder._conn is not None:
            builder._conn.close()
    secs = round(time.monotonic() - started, 3)
    out = {"sage_salespersons": sage_rows, "text_fields": tf_rows,
           "text_chunks": tc_rows, "seconds": secs}
    _log(f"hydrate_extra_inputs done in {secs:.1f}s: {out}")
    return out


# ------------------------------------------------------------------ 6. finalize & sanity gate

def sanity_check_layer(layer_path: Path, report: Mapping[str, Any], dsn: str) -> dict[str, Any]:
    """Verify no step hit ``exclusion_unavailable`` and no non-empty live Postgres prefix
    collapsed to 0 links in ``layer_path``."""
    import psycopg
    from ontology.pg_byte_order import key_collate

    errors: list[str] = []
    for step_name, info in (report.get("steps") or {}).items():
        rep = info.get("report") if isinstance(info, Mapping) else None
        if isinstance(rep, Mapping) and (rep.get("counts") or {}).get("exclusion_unavailable"):
            errors.append(f"exclusion_unavailable:{step_name}")
    if errors:
        raise RuntimeError("sanity_check_failed:" + ",".join(errors))

    conn = sqlite3.connect(layer_path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rec = {k: json.loads(v) for k, v in conn.execute(f"SELECT key, value FROM {sm.TABLE}")}
        layer_counts: dict[str, int] = {}
        layer_by_type: dict[str, dict[str, int]] = {}
        for o in rec["owned"]:
            p, end, froms = o["prefix"], o["end"], o.get("from")
            if froms:
                from_sql = " AND (" + " OR ".join(
                    "substr(from_object, 1, ?) = ?" for _ in froms) + ")"
                from_params = [x for f in froms for x in (len(f), f)]
            else:
                from_sql = ""
                from_params = []
            (cnt,) = conn.execute(
                f"SELECT count(*) FROM link_rows WHERE link_id >= ? AND link_id < ?{from_sql}",
                [p, end, *from_params]).fetchone()
            layer_counts[p] = int(cnt)
            layer_by_type[p] = {
                lt: int(n) for lt, n in conn.execute(
                    f"SELECT link_type, count(*) FROM link_rows WHERE link_id >= ? AND "
                    f"link_id < ?{from_sql} GROUP BY link_type", [p, end, *from_params])
            }
    finally:
        conn.close()

    pg_counts: dict[str, int] = {}
    with psycopg.connect(dsn) as pg, pg.cursor() as cur:
        c = key_collate(cur)
        for o in rec["owned"]:
            p, end, froms = o["prefix"], o["end"], o.get("from")
            cur.execute(
                f"SELECT count(*) FROM ontology.link_rows WHERE link_id{c} >= %s AND "
                f"link_id{c} < %s AND (%s::text[] IS NULL OR EXISTS (SELECT 1 "
                "FROM unnest(%s::text[]) f WHERE starts_with(from_object, f)))",
                (p, end, froms, froms))
            pg_counts[p] = int(cur.fetchone()[0])
            if pg_counts[p] >= 100 and layer_counts[p] == 0:
                errors.append(f"prefix_wiped_to_zero:{p}:pg={pg_counts[p]}")
                continue
            if pg_counts[p] >= 1000 and layer_counts[p] < pg_counts[p] * 0.50:
                errors.append(f"prefix_partial_drop:{p}:layer={layer_counts[p]}:pg={pg_counts[p]}")
            if pg_counts[p] >= 100:
                cur.execute(
                    f"SELECT link_type, count(*) FROM ontology.link_rows WHERE link_id{c} >= %s "
                    f"AND link_id{c} < %s AND (%s::text[] IS NULL OR EXISTS (SELECT 1 "
                    "FROM unnest(%s::text[]) f WHERE starts_with(from_object, f))) "
                    "GROUP BY link_type", (p, end, froms, froms))
                for lt, pg_lt in cur.fetchall():
                    pg_n = int(pg_lt)
                    layer_n = layer_by_type[p].get(lt, 0)
                    if pg_n >= 100 and layer_n == 0:
                        errors.append(f"link_type_wiped_to_zero:{p}{lt}:pg={pg_n}")
                    elif pg_n >= 1000 and layer_n < pg_n * 0.50:
                        errors.append(
                            f"link_type_partial_drop:{p}{lt}:layer={layer_n}:pg={pg_n}")

    out = {"ok": not errors, "errors": errors, "layer_counts": layer_counts,
           "pg_counts": pg_counts}
    if errors:
        raise RuntimeError("sanity_check_failed:" + ",".join(errors))
    return out


def finalize_layer(input_db: Path, state_pickle: Path, out_path: Path, dsn: str, *,
                   workers: int | None = None, sanity_check: bool = True) -> dict[str, Any]:
    """Write the final step migration layer from ``input_db`` across all cores and run
    the prefix sanity gate."""
    from ontology import store_ddl
    from ontology.project import open_generation
    from ontology.schema import load_schema
    from ontology.schema_migrate import content_digest
    from ontology.store import StoreBuilder

    started = time.monotonic()
    state = _load_state(state_pickle)
    the_plan = state["plan"]
    run = dict(the_plan["steps"]["run"])
    owned = state["owned"]
    values_owned = state["values_owned"]
    values_where, values_params = sm.owned_values_where(values_owned)
    unit = state["unit"]
    new = load_schema()
    n_workers = sm._workers(workers)

    # Flush any remaining held links from trailing non-run steps
    builder = _open_input_builder(input_db)
    try:
        conn = builder.connection
        if state["held"]:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            for rem_name in sorted(list(state["held"])):
                _finish_step_in_conn(builder, conn, state, rem_name)
            conn.commit()
        value_rows: list[dict[str, Any]] = []
        value_objects: list[dict[str, Any]] = []
        value_versions: list[dict[str, Any]] = []
        if values_owned:
            value_rows = [dict(zip(store_ddl.VALUE_COLUMNS, r)) for r in conn.execute(
                f"SELECT {', '.join(store_ddl.VALUE_COLUMNS)} FROM object_values WHERE "
                + values_where + " ORDER BY object_id, l1_handle, binding_id, property",
                values_params)]
            ids = json.dumps(sorted({r["object_id"] for r in value_rows}))
            for table, sink in (("objects", value_objects),
                                ("object_versions", value_versions)):
                cols = builder._INSERT[table]
                sink += [dict(zip(cols, r)) for r in conn.execute(
                    f"SELECT {', '.join(cols)} FROM {table} WHERE object_id IN "
                    "(SELECT value FROM json_each(?)) ORDER BY rowid", (ids,))]
        conn.commit()

        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.unlink(missing_ok=True)
        layer = StoreBuilder(out_path, foreign_keys=False)
        try:
            open_generation(layer)
            with tempfile.TemporaryDirectory(prefix=".layer-parts-", dir=out_path.parent) as td:
                links, ends = sm.write_layer_links(layer, conn, input_db, owned, n_workers,
                                                   Path(td))
            for table, rows in (("objects", value_objects),
                                ("object_versions", value_versions),
                                ("object_values", value_rows)):
                for k in range(0, len(rows), 20_000):
                    layer.add(table, rows[k:k + 20_000])
            layer.set_meta("format", sm.FORMAT)
            layer.set_meta("steps_digest", the_plan["steps_to"])
            c = layer.connection
            scope = sorted(ends | {p for o in owned if o["from"] for p in o["from"]}
                           | {o["prefix"] for o in values_owned})
            content = content_digest(c, ("link_rows", "objects", "object_versions",
                                         "value_sources", "value_cells"))
            sequence = int(state["sequence"])
            unit_id = unit["id"] if unit is not None else None
            record = {
                "id": f"{sm._sha([the_plan['id'], unit_id, content, sequence])[:16]}-{sequence}",
                "plan": the_plan["id"],
                "unit": unit_id,
                "content": content,
                "sequence": sequence,
                "from": the_plan["steps_from"],
                "to": the_plan["steps_to"],
                "owned": owned,
                "values": values_owned,
                "scope": scope,
                "steps": sorted(run),
                "inputs": state["inputs"],
                "delta_mark": int(state["delta_mark"]),
                "sources": sorted(sm.document_families(run, new, sm.STEPS)
                                  & set(state["report"].get("sources") or ())),
                "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            c.execute(f"CREATE TABLE {sm.TABLE} (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            c.executemany(f"INSERT INTO {sm.TABLE} VALUES (?, ?)",
                          [(k, json.dumps(v, sort_keys=True)) for k, v in record.items()])
            saved = layer.keep_as_part()
        except BaseException:
            layer.abort()
            raise
    finally:
        if builder._conn is not None:
            builder._conn.close()

    saved.replace(out_path)
    report = dict(state["report"])
    report["id"] = record["id"]
    report["layer_seconds"] = round(time.monotonic() - started, 3)
    report.update(links=links, values=len(value_rows), scope=scope, store=str(out_path))
    if sanity_check:
        report["sanity"] = sanity_check_layer(out_path, report, dsn)
    _log(f"finalize_layer complete in {report['layer_seconds']:.1f}s -> {out_path} "
         f"({links:,} links, id={record['id']})")
    return report


# ------------------------------------------------------------------ 7. 2-Spark orchestrator

def _ssh_cmd(ssh_config: str, host: str, cmd: str) -> list[str]:
    return ["ssh", "-F", ssh_config, "-o", "BatchMode=yes", host, cmd]


def _run_remote(ssh_config: str, host: str, cmd: str, label: str) -> str:
    _log(f"[{host}] start: {label}")
    t0 = time.monotonic()
    proc = subprocess.Popen(
        _ssh_cmd(ssh_config, host, cmd),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    out_chunks: list[str] = []
    err_tail: list[str] = []

    def _drain_stdout() -> None:
        assert proc.stdout is not None
        out_chunks.append(proc.stdout.read())

    with futures.ThreadPoolExecutor(max_workers=1) as reader:
        out_fut = reader.submit(_drain_stdout)
        assert proc.stderr is not None
        for line in proc.stderr:
            stripped = line.rstrip("\n")
            if stripped:
                print(f"  [{host}] {stripped}", file=sys.stderr, flush=True)
                err_tail.append(stripped)
                if len(err_tail) > 80:
                    del err_tail[:40]
        out_fut.result()
    rc = proc.wait()
    stdout = "".join(out_chunks)
    if rc != 0:
        raise RuntimeError(f"remote_failed:{host}:{label}:rc={rc}\n"
                           f"STDOUT:\n{stdout[-2000:]}\nSTDERR:\n" + "\n".join(err_tail[-40:]))
    _log(f"[{host}] done ({time.monotonic() - t0:.1f}s): {label}")
    return stdout


def _sync_between_sparks(ssh_config: str, src_host: str, src_ip: str, src_path: str,
                         dst_host: str, dst_path: str, py_env: str, port: int) -> None:
    """Stream ``src_path`` from ``src_host`` to ``dst_host`` over the 200GbE direct link."""
    _log(f"200GbE sync {src_host}:{src_path} -> {dst_host}:{dst_path} (port {port})")
    sender = subprocess.Popen(
        _ssh_cmd(ssh_config, src_host,
                 f"{py_env} -m deploy.spark.spark_file_sync send-file "
                 f"--file {src_path} --bind {src_ip} --port {port}"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        line = sender.stdout.readline()
        if not line:
            err = sender.stderr.read()
            raise RuntimeError(f"sender_failed_to_listen:{err}")
        info = json.loads(line)
        actual_port = int(info["port"])
        recv_out = _run_remote(
            ssh_config, dst_host,
            f"{py_env} -m deploy.spark.spark_file_sync recv-file "
            f"--host {src_ip} --port {actual_port} --out {dst_path}",
            f"recv {Path(dst_path).name}")
        sender_out, sender_err = sender.communicate(timeout=60)
        if sender.returncode != 0:
            raise RuntimeError(f"sender_failed:{sender_err}\n{sender_out}")
        _log(f"200GbE sync ok: {recv_out.strip().splitlines()[-1]}")
    finally:
        if sender.poll() is None:
            sender.kill()


def orchestrate(args: argparse.Namespace) -> dict[str, Any]:
    """Drive the full 2-Spark step migration build across ``primary`` (``sb4ec``, PG host)
    and ``secondary`` (``s7d3d``) using all 40 cores + 200GbE interconnect."""
    t_all = time.monotonic()
    ssh_cfg = args.ssh_config
    pri, pri_ip = args.primary_host, args.primary_ip
    sec, sec_ip = args.secondary_host, args.secondary_ip
    work = args.remote_work
    code_dir = args.remote_code
    py_bin = args.remote_python
    dsn = args.dsn
    env_file = f"{work}/.env"
    py_env = (f"set -a && source {env_file} && set +a && "
              f"export GIT_DIR={work}/git.git TMPDIR={work}/tmp "
              f"PGOPTIONS='-c temp_file_limit=-1 -c idle_in_transaction_session_timeout=0 "
              f"-c statement_timeout=0 -c work_mem=64MB -c max_parallel_workers_per_gather=2' && "
              f"cd {code_dir} && {py_bin}")

    # Phase 1: prepare-input locally on primary (sb4ec) + sync input.sqlite to secondary (s7d3d)
    if not args.skip_prepare and not args.skip_wave1:
        unit_arg = f"--unit-layer {args.remote_unit_layer}" if args.remote_unit_layer else ""
        _run_remote(
            ssh_cfg, pri,
            f"mkdir -p {work}/tmp {work}/parts && {py_env} -m operating.step_spark_runner "
            f"prepare-input --from-ref {args.from_ref} --state-dir {args.primary_state} "
            f"{unit_arg} --dsn '{dsn}' --work-dir {work}",
            "prepare-input on primary")
    if not args.skip_wave1:
        _sync_between_sparks(ssh_cfg, pri, pri_ip, f"{work}/input.sqlite",
                             sec, f"{work}/input.sqlite", py_env, args.sync_port)

    # Read plan from primary state to schedule waves accurately
    run_json = _run_remote(
        ssh_cfg, pri,
        f"{py_env} -c \"import pickle,json; s=pickle.load(open('{work}/state.pickle','rb')); "
        f"print(json.dumps(s['plan']['steps']['run']))\"",
        "read plan steps")
    run_steps: dict[str, Any] = json.loads(run_json.strip().splitlines()[-1])

    def run_wave_parallel(assignments: list[tuple[str, str]]) -> None:
        """Run (host, step_name) pairs concurrently across both Sparks, sync parts from
        secondary to primary, merge into primary input.sqlite, then sync input.sqlite."""
        active = [(h, s) for h, s in assignments if s in run_steps]
        if not active:
            return
        with futures.ThreadPoolExecutor(max_workers=len(active)) as pool:
            futs = {}
            for host, step in active:
                st_dir = args.primary_state if host == pri else args.secondary_state
                cmd = (f"mkdir -p {work}/parts {work}/tmp && {py_env} -m "
                       f"operating.step_spark_runner run-step --input-db {work}/input.sqlite "
                       f"--state-dir {st_dir} --step {step} --out {work}/parts/{step}.sqlite")
                futs[pool.submit(_run_remote, ssh_cfg, host, cmd, f"step:{step}")] = (host, step)
            for fut in futures.as_completed(futs):
                fut.result()
        for host, step in active:
            if host == sec:
                _sync_between_sparks(ssh_cfg, sec, sec_ip, f"{work}/parts/{step}.sqlite",
                                     pri, f"{work}/parts/{step}.sqlite", py_env, args.sync_port)
                _sync_between_sparks(ssh_cfg, sec, sec_ip, f"{work}/parts/{step}.json",
                                     pri, f"{work}/parts/{step}.json", py_env, args.sync_port)
        part_args = " ".join(f"--part {s}={work}/parts/{s}.sqlite" for _, s in active)
        _run_remote(
            ssh_cfg, pri,
            f"{py_env} -m operating.step_spark_runner merge-parts "
            f"--input-db {work}/input.sqlite --state-pickle {work}/state.pickle {part_args}",
            f"merge {[s for _, s in active]}")
        _sync_between_sparks(ssh_cfg, pri, pri_ip, f"{work}/input.sqlite",
                             sec, f"{work}/input.sqlite", py_env, args.sync_port)

    # Wave 0: confirmations (in-place, <1s)
    if not args.skip_wave1 and "confirmations" in run_steps:
        _run_remote(
            ssh_cfg, pri,
            f"{py_env} -m operating.step_spark_runner run-in-place "
            f"--input-db {work}/input.sqlite --state-pickle {work}/state.pickle "
            f"--state-dir {args.primary_state} --step confirmations",
            "step:confirmations")

    # Wave 1: document_fields (sec) || key_joins (pri)
    if not args.skip_wave1:
        run_wave_parallel([(sec, "document_fields"), (pri, "key_joins")])

    # Wave 2: 2-Spark 40-core sharded mentions!
    if "mentions" in run_steps:
        if not args.skip_mentions_phase_a:
            from_arg = ""
            if run_steps["mentions"]:
                from_arg = "--from-types " + ",".join(run_steps["mentions"])
            with futures.ThreadPoolExecutor(max_workers=2) as pool:
                f0 = pool.submit(
                    _run_remote, ssh_cfg, pri,
                    f"mkdir -p {work}/mentions {work}/tmp && {py_env} -m "
                    f"operating.step_spark_runner mentions-shard --input-db {work}/input.sqlite "
                    f"--state-dir {args.primary_state} --shard 0 --shards 2 "
                    f"--out {work}/mentions/shard0.sqlite {from_arg}",
                    "mentions Phase A shard 0 (primary)")
                f1 = pool.submit(
                    _run_remote, ssh_cfg, sec,
                    f"mkdir -p {work}/mentions {work}/tmp && {py_env} -m "
                    f"operating.step_spark_runner mentions-shard --input-db {work}/input.sqlite "
                    f"--state-dir {args.secondary_state} --shard 1 --shards 2 "
                    f"--out {work}/mentions/shard1.sqlite {from_arg}",
                    "mentions Phase A shard 1 (secondary)")
                f0.result()
                f1.result()
            _sync_between_sparks(ssh_cfg, sec, sec_ip, f"{work}/mentions/shard1.sqlite",
                                 pri, f"{work}/mentions/shard1.sqlite", py_env, args.sync_port)
            _sync_between_sparks(ssh_cfg, sec, sec_ip, f"{work}/mentions/shard1.meta.pickle",
                                 pri, f"{work}/mentions/shard1.meta.pickle", py_env, args.sync_port)
        if not args.skip_mentions_phase_b:
            _run_remote(
                ssh_cfg, pri,
                f"{py_env} -m operating.step_spark_runner mentions-merge "
                f"--input-db {work}/input.sqlite --out {work}/mentions/merged.sqlite "
                f"--shard-db {work}/mentions/shard0.sqlite --shard-db {work}/mentions/shard1.sqlite",
                "mentions merge Phase A shards")
            _sync_between_sparks(ssh_cfg, pri, pri_ip, f"{work}/mentions/merged.sqlite",
                                 sec, f"{work}/mentions/merged.sqlite", py_env, args.sync_port)
            with futures.ThreadPoolExecutor(max_workers=2) as pool:
                c0 = pool.submit(
                    _run_remote, ssh_cfg, pri,
                    f"{py_env} -m operating.step_spark_runner mentions-corroborate "
                    f"--input-db {work}/input.sqlite --scratch-db {work}/mentions/merged.sqlite "
                    f"--shard 0 --shards 2 --out {work}/mentions/dec0.pickle",
                    "mentions Phase B shard 0 (primary)")
                c1 = pool.submit(
                    _run_remote, ssh_cfg, sec,
                    f"{py_env} -m operating.step_spark_runner mentions-corroborate "
                    f"--input-db {work}/input.sqlite --scratch-db {work}/mentions/merged.sqlite "
                    f"--shard 1 --shards 2 --out {work}/mentions/dec1.pickle",
                    "mentions Phase B shard 1 (secondary)")
                c0.result()
                c1.result()
            _sync_between_sparks(ssh_cfg, sec, sec_ip, f"{work}/mentions/dec1.pickle",
                                 pri, f"{work}/mentions/dec1.pickle", py_env, args.sync_port)
        _run_remote(
            ssh_cfg, pri,
            f"{py_env} -m operating.step_spark_runner mentions-apply "
            f"--input-db {work}/input.sqlite --state-pickle {work}/state.pickle "
            f"--scratch-db {work}/mentions/merged.sqlite --state-dir {args.primary_state} "
            f"--decisions {work}/mentions/dec0.pickle --decisions {work}/mentions/dec1.pickle",
            "mentions replay + apply")

    # Wave 3: reviews (in-place, <1s) -> sync input.sqlite to secondary
    if "reviews" in run_steps:
        _run_remote(
            ssh_cfg, pri,
            f"{py_env} -m operating.step_spark_runner run-in-place "
            f"--input-db {work}/input.sqlite --state-pickle {work}/state.pickle "
            f"--state-dir {args.primary_state} --step reviews",
            "step:reviews")
    _sync_between_sparks(ssh_cfg, pri, pri_ip, f"{work}/input.sqlite",
                         sec, f"{work}/input.sqlite", py_env, args.sync_port)

    # Wave 4: independent post-mentions/reviews steps across both Sparks
    run_wave_parallel([
        (pri, "roles"),
        (pri, "sender_corroboration"),
        (pri, "sender_parties"),
        (sec, "task_ids"),
        (sec, "task_names"),
        (sec, "trace_postings"),
        (sec, "twins"),
        (sec, "twins_contacts"),
        (pri, "supply_pegging"),
        (pri, "with_people"),
    ])

    # Wave 5: steps waiting on twins
    run_wave_parallel([(sec, "twins_parties"), (pri, "your_reference")])

    # Wave 6: unique_mentions (40-core sharded across both Sparks!) + with_formula_lines + with_owners
    if "unique_mentions" in run_steps:
        with futures.ThreadPoolExecutor(max_workers=4) as pool:
            u0 = pool.submit(
                _run_remote, ssh_cfg, pri,
                f"mkdir -p {work}/um && {py_env} -m operating.step_spark_runner "
                f"unique-mentions-shard --input-db {work}/input.sqlite --shard 0 --shards 2 "
                f"--out {work}/um/shard0.pickle",
                "unique_mentions shard 0 (primary)")
            u1 = pool.submit(
                _run_remote, ssh_cfg, sec,
                f"mkdir -p {work}/um && {py_env} -m operating.step_spark_runner "
                f"unique-mentions-shard --input-db {work}/input.sqlite --shard 1 --shards 2 "
                f"--out {work}/um/shard1.pickle",
                "unique_mentions shard 1 (secondary)")
            extras = []
            for host, st in ((pri, "with_owners"), (sec, "with_formula_lines")):
                if st in run_steps:
                    st_dir = args.primary_state if host == pri else args.secondary_state
                    extras.append((host, st, pool.submit(
                        _run_remote, ssh_cfg, host,
                        f"{py_env} -m operating.step_spark_runner run-step "
                        f"--input-db {work}/input.sqlite --state-dir {st_dir} "
                        f"--step {st} --out {work}/parts/{st}.sqlite",
                        f"step:{st}")))
            u0.result()
            u1.result()
            for _, _, fut in extras:
                fut.result()
        _sync_between_sparks(ssh_cfg, sec, sec_ip, f"{work}/um/shard1.pickle",
                             pri, f"{work}/um/shard1.pickle", py_env, args.sync_port)
        _run_remote(
            ssh_cfg, pri,
            f"{py_env} -m operating.step_spark_runner unique-mentions-merge "
            f"--input-db {work}/input.sqlite --out {work}/parts/unique_mentions.sqlite "
            f"--shard-pickle {work}/um/shard0.pickle --shard-pickle {work}/um/shard1.pickle",
            "unique_mentions merge")
        merge_list = ["unique_mentions"]
        for host, st, _ in extras:
            if host == sec:
                _sync_between_sparks(ssh_cfg, sec, sec_ip, f"{work}/parts/{st}.sqlite",
                                     pri, f"{work}/parts/{st}.sqlite", py_env, args.sync_port)
                _sync_between_sparks(ssh_cfg, sec, sec_ip, f"{work}/parts/{st}.json",
                                     pri, f"{work}/parts/{st}.json", py_env, args.sync_port)
            merge_list.append(st)
        part_args = " ".join(f"--part {s}={work}/parts/{s}.sqlite" for s in merge_list)
        _run_remote(
            ssh_cfg, pri,
            f"{py_env} -m operating.step_spark_runner merge-parts "
            f"--input-db {work}/input.sqlite --state-pickle {work}/state.pickle {part_args}",
            f"merge {merge_list}")
    else:
        run_wave_parallel([(pri, "with_owners"), (sec, "with_formula_lines")])

    # Phase 7: finalize layer + sanity gate on primary
    fin_out = _run_remote(
        ssh_cfg, pri,
        f"{py_env} -m operating.step_spark_runner finalize-layer "
        f"--input-db {work}/input.sqlite --state-pickle {work}/state.pickle "
        f"--out {args.remote_out} --dsn '{dsn}'",
        "finalize-layer + sanity gate")
    report = json.loads(fin_out.strip().splitlines()[-1])
    report["total_wall_seconds"] = round(time.monotonic() - t_all, 1)
    _log(f"ALL DONE in {report['total_wall_seconds']:.1f}s ({report['total_wall_seconds']/60:.1f}m)!")
    return report


# ------------------------------------------------------------------ CLI

def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m operating.step_spark_runner")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("prepare-input")
    p.add_argument("--from-ref", required=True)
    p.add_argument("--state-dir", required=True)
    p.add_argument("--unit-layer", default=None)
    p.add_argument("--dsn", required=True)
    p.add_argument("--work-dir", required=True)
    p.add_argument("--workers", type=int, default=None)

    sf = sub.add_parser("send-file")
    sf.add_argument("--file", required=True)
    sf.add_argument("--bind", required=True)
    sf.add_argument("--port", type=int, default=0)

    rf = sub.add_parser("recv-file")
    rf.add_argument("--host", required=True)
    rf.add_argument("--port", type=int, required=True)
    rf.add_argument("--out", required=True)

    ms = sub.add_parser("mentions-shard")
    ms.add_argument("--input-db", required=True)
    ms.add_argument("--state-dir", required=True)
    ms.add_argument("--shard", type=int, required=True)
    ms.add_argument("--shards", type=int, required=True)
    ms.add_argument("--out", required=True)
    ms.add_argument("--from-types", default=None)
    ms.add_argument("--mention-cache", default=None)
    ms.add_argument("--workers", type=int, default=None)

    mm = sub.add_parser("mentions-merge")
    mm.add_argument("--input-db", required=True)
    mm.add_argument("--out", required=True)
    mm.add_argument("--shard-db", action="append", required=True)

    mc = sub.add_parser("mentions-corroborate")
    mc.add_argument("--input-db", required=True)
    mc.add_argument("--scratch-db", required=True)
    mc.add_argument("--shard", type=int, required=True)
    mc.add_argument("--shards", type=int, required=True)
    mc.add_argument("--out", required=True)
    mc.add_argument("--workers", type=int, default=None)

    ma = sub.add_parser("mentions-apply")
    ma.add_argument("--input-db", required=True)
    ma.add_argument("--state-pickle", required=True)
    ma.add_argument("--scratch-db", required=True)
    ma.add_argument("--state-dir", required=True)
    ma.add_argument("--decisions", action="append", required=True)
    ma.add_argument("--workers", type=int, default=None)

    ums = sub.add_parser("unique-mentions-shard")
    ums.add_argument("--input-db", required=True)
    ums.add_argument("--shard", type=int, required=True)
    ums.add_argument("--shards", type=int, required=True)
    ums.add_argument("--out", required=True)
    ums.add_argument("--workers", type=int, default=None)

    umm = sub.add_parser("unique-mentions-merge")
    umm.add_argument("--input-db", required=True)
    umm.add_argument("--out", required=True)
    umm.add_argument("--shard-pickle", action="append", required=True)

    rs = sub.add_parser("run-step")
    rs.add_argument("--input-db", required=True)
    rs.add_argument("--state-dir", required=True)
    rs.add_argument("--step", required=True)
    rs.add_argument("--out", required=True)
    rs.add_argument("--workers", type=int, default=None)

    rip = sub.add_parser("run-in-place")
    rip.add_argument("--input-db", required=True)
    rip.add_argument("--state-pickle", required=True)
    rip.add_argument("--state-dir", required=True)
    rip.add_argument("--step", required=True)

    mp = sub.add_parser("merge-parts")
    mp.add_argument("--input-db", required=True)
    mp.add_argument("--state-pickle", required=True)
    mp.add_argument("--part", action="append", required=True, help="step=path")

    he = sub.add_parser("hydrate-extra-inputs")
    he.add_argument("--input-db", required=True)
    he.add_argument("--dsn", required=True)

    fl = sub.add_parser("finalize-layer")
    fl.add_argument("--input-db", required=True)
    fl.add_argument("--state-pickle", required=True)
    fl.add_argument("--out", required=True)
    fl.add_argument("--dsn", required=True)
    fl.add_argument("--no-sanity-check", action="store_true")
    fl.add_argument("--workers", type=int, default=None)

    orch = sub.add_parser("orchestrate")
    orch.add_argument("--from-ref", required=True)
    orch.add_argument("--dsn", required=True)
    orch.add_argument("--ssh-config", default="/data/plx-state/ts-petra/ssh_config")
    orch.add_argument("--primary-host", default="sb4ec")
    orch.add_argument("--primary-ip", default="192.168.100.11")
    orch.add_argument("--secondary-host", default="s7d3d")
    orch.add_argument("--secondary-ip", default="192.168.100.10")
    orch.add_argument("--primary-state", required=True)
    orch.add_argument("--secondary-state", required=True)
    orch.add_argument("--remote-work", required=True)
    orch.add_argument("--remote-code", required=True)
    orch.add_argument("--remote-python", default="$HOME/plx-tests/venv/bin/python3")
    orch.add_argument("--remote-unit-layer", default=None)
    orch.add_argument("--remote-out", required=True)
    orch.add_argument("--sync-port", type=int, default=0)
    orch.add_argument("--skip-prepare", action="store_true")
    orch.add_argument("--skip-wave1", action="store_true")
    orch.add_argument("--skip-mentions-phase-a", action="store_true")
    orch.add_argument("--skip-mentions-phase-b", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "prepare-input":
        out = prepare_input(args.from_ref, Path(args.state_dir),
                            Path(args.unit_layer) if args.unit_layer else None,
                            args.dsn, Path(args.work_dir), workers=args.workers)
    elif args.cmd == "send-file":
        return subprocess.call([
            sys.executable, "-m", "deploy.spark.spark_file_sync",
            "send-file", "--file", args.file, "--bind", args.bind, "--port", str(args.port),
        ])
    elif args.cmd == "recv-file":
        return subprocess.call([
            sys.executable, "-m", "deploy.spark.spark_file_sync",
            "recv-file", "--host", args.host, "--port", str(args.port), "--out", args.out,
        ])
    elif args.cmd == "mentions-shard":
        fts = args.from_types.split(",") if args.from_types else None
        out = run_mentions_shard(Path(args.input_db), Path(args.state_dir),
                                 args.shard, args.shards, Path(args.out),
                                 from_types=fts, workers=args.workers,
                                 mention_cache=Path(args.mention_cache)
                                 if args.mention_cache else None)
    elif args.cmd == "mentions-merge":
        out = merge_mentions_shards(Path(args.input_db), [Path(p) for p in args.shard_db],
                                    Path(args.out))
    elif args.cmd == "mentions-corroborate":
        out = corroborate_mentions_shard(Path(args.input_db), Path(args.scratch_db),
                                         args.shard, args.shards, Path(args.out),
                                         workers=args.workers)
    elif args.cmd == "mentions-apply":
        out = apply_mentions_result(Path(args.input_db), Path(args.state_pickle),
                                    Path(args.scratch_db), [Path(p) for p in args.decisions],
                                    Path(args.state_dir), workers=args.workers)
    elif args.cmd == "unique-mentions-shard":
        out = _run_unique_mentions_shard(Path(args.input_db), args.shard, args.shards,
                                         Path(args.out), workers=args.workers)
    elif args.cmd == "unique-mentions-merge":
        out = merge_unique_mentions_shards(Path(args.input_db),
                                           [Path(p) for p in args.shard_pickle],
                                           Path(args.out))
    elif args.cmd == "run-step":
        out = run_step_part(Path(args.input_db), Path(args.state_dir), args.step,
                            Path(args.out), workers=args.workers)
    elif args.cmd == "run-in-place":
        out = run_in_place_step(Path(args.input_db), Path(args.state_pickle),
                                Path(args.state_dir), args.step)
    elif args.cmd == "merge-parts":
        pairs = [(s.split("=", 1)[0], Path(s.split("=", 1)[1])) for s in args.part]
        out = merge_step_parts(Path(args.input_db), Path(args.state_pickle), pairs)
    elif args.cmd == "hydrate-extra-inputs":
        out = hydrate_extra_inputs(Path(args.input_db), args.dsn)
    elif args.cmd == "finalize-layer":
        out = finalize_layer(Path(args.input_db), Path(args.state_pickle),
                             Path(args.out), args.dsn, workers=args.workers,
                             sanity_check=not args.no_sanity_check)
    elif args.cmd == "orchestrate":
        out = orchestrate(args)
    else:
        raise AssertionError(args.cmd)
    print(json.dumps(out, sort_keys=True, default=str), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
