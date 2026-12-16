"""``python3 -m operating.embed run [--kind K ...] [--limit N] [--dry] ...``

Chunks the served projection, the configured record text fields and the case originals
(``operating.chunking``), writes ``search.chunks`` and ``search.entities``, clusters
duplicates and embeds what changed (``PLX_EMBED_MODEL``). ``--dry`` reads and chunks only:
counts per kind, chunk size distribution, unknown-key and withheld counts, duplicate share
and a cost/time estimate; nothing is written. Prints one JSON report (counts and timings
only: never text, never an id of an excluded person, never a key).

Other commands: ``embed`` (only embed pending rows), ``dedup`` (only re-cluster, in
memory, before migration 0037), ``regroup`` (the streaming re-cluster into
``search.chunk_groups``: ``operating.embed.regroup``),
``follow`` (follow the served generation and its row deltas: ``operating.embed.follow``),
``backfill`` (embed the whole pending backlog beside it: ``operating.embed.backfill``),
``remote`` (the same backlog embedded on remote GPU hosts: ``operating.embed.remote``),
``entities --type T ...`` (write the entity rows of those entity types alone, from the
served projection: a type newly indexed reaches the records already served without a
chunking pass; rows are upserted, none deleted; ``--dry`` counts only).
Exit codes: 0 done, 2 refused (people exclusion unavailable, remote embedding not
allowed, schema missing), 1 failed.
"""

from __future__ import annotations

import argparse
import datetime as dt
import itertools
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Sequence

from operating.chunking import KINDS
from operating.chunking import dedup as dd
from operating.chunking.entities import ENTITY_TYPES, entities, participants
from operating.chunking.pg_source import PG_PROJECTION, open_projection
from operating.chunking.permissions import unit_row
from operating.chunking.projection import (Counts, open_ro,
                                           withheld_messages)

from . import config
from . import models as md
from . import store as st
from .shards import (PERSON_KINDS, WRITE_BATCH, _exclusion, _Tally, chunk_shard,
                     produce)
from ontology import parent_watch

BULK_MIN = 20_000      # pending texts above which the HNSW index is rebuilt once after
EMBED_BATCH = 256
ENTITY_TYPES_ALL = sorted({etype for etype, _ in ENTITY_TYPES.values()})


def _projection_path(state: Path, given: str | None) -> Path:
    return Path(given) if given else state / "projection" / "ontology.sqlite"


def _quantiles(values: Sequence[int]) -> dict[str, int]:
    if not values:
        return {}
    ordered = sorted(values)
    pick = lambda p: ordered[min(len(ordered) - 1, int(p * len(ordered)))]  # noqa: E731
    return {"min": ordered[0], "p50": pick(0.5), "p90": pick(0.9), "p99": pick(0.99),
            "max": ordered[-1], "mean": int(sum(ordered) / len(ordered))}


def _settings(args: argparse.Namespace) -> dict[str, str]:
    values = config.settings()
    if args.model:
        values["PLX_EMBED_MODEL"] = args.model
    return values


def run(args: argparse.Namespace) -> dict[str, Any]:
    values = _settings(args)
    state = Path(args.state or values.get("PLX_WORKBENCH_STATE_DIR") or config.DEFAULT_STATE)
    kinds = sorted(set(args.kind or KINDS))
    unknown = set(kinds) - set(KINDS)
    if unknown:
        raise SystemExit(f"unknown kind: {sorted(unknown)}")
    exclusion = _exclusion(state, values)
    report: dict[str, Any] = {"command": "run", "dry": bool(args.dry), "kinds": kinds,
                              "limit": args.limit}
    if exclusion.unavailable and PERSON_KINDS & set(kinds):
        report["refused"] = f"people_exclusion_unavailable:{exclusion.unavailable}"
        return report
    counts = Counts()
    started = time.monotonic()
    sizes: dict[str, list[int]] = {}
    headers: list[int] = []
    dup_keys: Counter = Counter()
    total_chars = 0
    units: set[str] = set()
    writer = None
    if not args.dry:
        conn = st.connect(values.get("PLX_PG_DSN") or config.DEFAULT_DSN)
        st.require_schema(conn)
        # Every run, incremental or full: an excluded person's units leave the store first.
        if exclusion.unavailable:
            report["purged"] = {"skipped": "people_exclusion_unavailable"}
        else:
            report["purged"] = st.purge_excluded(conn, exclusion)
            withheld = withheld_messages(open_ro(_projection_path(state, args.projection)),
                                         exclusion)
            report["purged"]["sender_withheld_objects"] = len(withheld)
            report["purged"]["sender_rows"] = st.purge_objects(conn, withheld)
        writer = st.ChunkWriter(conn, unit_of=lambda key: unit_row(key, exclusion))
        pass_started = conn.execute("SELECT now()").fetchone()[0]
        conn.commit()
    projection = _projection_path(state, args.projection)
    shards = max(1, int(getattr(args, "chunk_workers", 1) or 1))
    window = getattr(args, "window_days", None)
    since = ((dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=window)).date().isoformat()
             if window else None)
    if shards == 1:
        tally = _Tally(since)
        tally.take(produce(state, projection, exclusion, counts, kinds, args.limit,
                           since=since), writer)
        parts = [tally]
        if writer is not None:
            writer.mark_seen(tally.outside)
    else:
        # Each process chunks every n-th document and writes its own rows; the run then
        # knows every row produced (``seen``), so a full pass still deletes what is gone.
        from concurrent.futures import ProcessPoolExecutor
        import multiprocessing as mp
        job = {"state": str(state), "projection": str(projection), "kinds": kinds,
               "limit": args.limit, "values": values, "dry": bool(args.dry),
               "dsn": values.get("PLX_PG_DSN") or config.DEFAULT_DSN, "window_since": since}
        with ProcessPoolExecutor(shards, mp_context=mp.get_context("spawn"),
                                 **parent_watch.pool_init()) as pool:
            parts = list(pool.map(chunk_shard, [(job, i, shards) for i in range(shards)]))
        for part in parts:
            counts.merge(part.counts)
        if writer is not None:
            writer.mark_seen(sorted({cid for part in parts for cid in part.seen}))
    for part in parts:
        for kind, values_ in part.sizes.items():
            sizes.setdefault(kind, []).extend(values_)
        headers.extend(part.headers)
        dup_keys.update(part.dup_keys)
        units.update(part.units)
        total_chars += part.total_chars
    if writer is not None and shards > 1:
        for part in parts:
            writer.inserted += part.written[0]
            writer.updated += part.written[1]
            writer.unchanged += part.written[2]
            writer.units_recorded += part.written[3]
    produced = sum(len(v) for v in sizes.values())
    if since:
        report["window"] = {"since": since, "not_written": sum(len(p.outside) for p in parts)}
    report["chunking"] = {
        **counts.as_dict(), "seconds": round(time.monotonic() - started, 1),
        "chunks_total": produced,
        "body_chars": {k: _quantiles(v) for k, v in sorted(sizes.items())},
        "header_chars": _quantiles(headers),
        "unique_bodies": len(dup_keys),
        "exact_duplicate_chunks": produced - len(dup_keys),
        "unknown_key": sum(v for k, v in counts.skipped.items()
                           if k in ("audience_key_unknown", "markings_unknown",
                                    "entity_audience_key_unknown")),
        "chars_total": total_chars}
    model = values.get("PLX_EMBED_MODEL") or config.DEFAULT_MODEL
    report["estimate"] = {"model": model, **md.cost_estimate(total_chars, model)}
    if args.dry:
        if not args.no_entities:
            ecounts = Counts()
            n = sum(1 for _ in entities(open_ro(_projection_path(state, args.projection)),
                                        ecounts, limit=args.limit, exclusion=exclusion))
            report["entities"] = {"total": n, **ecounts.as_dict()}
        return report
    assert writer is not None
    report["write"] = {"inserted": writer.inserted, "updated": writer.updated,
                       "unchanged": writer.unchanged, "units_recorded": writer.units_recorded,
                       "withheld_units_deleted": writer.delete_units(counts.withheld)}
    full = args.limit is None
    if full:
        report["overtaken_deleted"] = st.drop_overtaken(writer.conn, pass_started)
        report["stale"] = writer.delete_stale(kinds, allow_shrink=args.allow_shrink,
                                              keep_before=since, written_before=pass_started)
    if not args.no_entities:
        ecounts = Counts()
        ebatch: list[Any] = []
        n = 0
        entities_started = time.monotonic()
        source = open_ro(_projection_path(state, args.projection))
        # the projection's own records, then every mail and Teams participant
        for entity in itertools.chain(
                entities(source, ecounts, limit=args.limit, exclusion=exclusion),
                participants(source, ecounts, exclusion=exclusion, limit=args.limit)):
            ebatch.append(entity)
            n += 1
            if len(ebatch) >= WRITE_BATCH:
                writer.write_entities(ebatch)
                ebatch = []
        writer.write_entities(ebatch)
        report["entities"] = {"total": n, **ecounts.as_dict(),
                              "seconds": round(time.monotonic() - entities_started, 1)}
        report["write"]["units_recorded"] = writer.units_recorded
        if full:
            report["entities"]["stale"] = writer.delete_stale_entities(
                ENTITY_TYPES_ALL, allow_shrink=args.allow_shrink)
    if not args.skip_dedup:
        # with migration 0037 the clusters are the streaming regroup's (search.chunk_groups)
        report["dedup"] = ({"skipped": "regroup_owns_clusters"}
                           if st.groups_table(writer.conn)
                           else dedup(writer.conn, None if full else kinds))
    if not args.no_embed:
        report["embed"] = embed(writer.conn, values, kinds=None if full else kinds,
                                limit=args.limit, order=args.order, workers=args.workers,
                                bulk=False if args.keep_index else None)
    report["seconds"] = round(time.monotonic() - started, 1)
    return report


def entity_rows(args: argparse.Namespace) -> dict[str, Any]:
    """``entities``: the entity rows of ``args.type`` from the served projection, upserted
    (nothing deleted; the people exclusion must load, else nothing is written)."""
    values = _settings(args)
    state = Path(args.state or values.get("PLX_WORKBENCH_STATE_DIR") or config.DEFAULT_STATE)
    types = sorted(set(args.type))
    report: dict[str, Any] = {"command": "entities", "dry": bool(args.dry), "types": types}
    exclusion = _exclusion(state, values)
    if exclusion.unavailable:
        report["refused"] = f"people_exclusion_unavailable:{exclusion.unavailable}"
        return report
    writer = None
    if not args.dry:
        conn = st.connect(values.get("PLX_PG_DSN") or config.DEFAULT_DSN)
        st.require_schema(conn)
        writer = st.ChunkWriter(conn, unit_of=lambda key: unit_row(key, exclusion))
    started = time.monotonic()
    ecounts = Counts()
    batch: list[Any] = []
    n = 0
    # the Postgres ontology (``--projection postgres``) once the SQLite store is retired
    dsn = values.get("PLX_PG_DSN") or config.DEFAULT_DSN
    source = open_projection(args.projection if args.projection == PG_PROJECTION
                             else _projection_path(state, args.projection), dsn)
    for entity in entities(source, ecounts, types=types, exclusion=exclusion):
        n += 1
        if writer is not None:
            batch.append(entity)
            if len(batch) >= WRITE_BATCH:
                writer.write_entities(batch)
                batch = []
    if writer is not None:
        writer.write_entities(batch)
    report["entities"] = {"total": n, **ecounts.as_dict(),
                          "seconds": round(time.monotonic() - started, 1)}
    return report


def dedup(conn: Any, kinds: Sequence[str] | None) -> dict[str, Any]:
    started = time.monotonic()
    rows = ((cid, dd.body_sha(body), body) for cid, body in st.bodies(conn, kinds))
    groups = dd.groups(rows, body_of=lambda ids: st.bodies_by_id(conn, ids))
    changed = st.write_groups(conn, groups, kinds)
    return {"chunks_in_groups": len(groups), "groups": len(set(groups.values())),
            "rows_changed": changed, "seconds": round(time.monotonic() - started, 1)}


def _dsn_of(conn: Any) -> str:
    return conn.info.dsn or config.DEFAULT_DSN


def embed(conn: Any, values: dict[str, str], *, kinds: Sequence[str] | None,
          limit: int | None, embedder: md.Embedder | None = None, order: str = "recent",
          workers: int = 1, bulk: bool | None = None,
          budget_seconds: float | None = None, batch_size: int | None = None,
          row_cap: int | None = None, write_budget: Any | None = None,
          reuse: bool = True) -> dict[str, Any]:
    """Embed every pending content hash (``limit``: the first that many in ``order``),
    reusing a vector another row of the same content already has. ``workers`` > 1: that
    many processes, each with ``PLX_EMBED_THREADS`` threads (default: physical cores /
    workers). ``bulk`` (default: more than ``BULK_MIN`` pending): the HNSW index is dropped
    for the load and rebuilt after (``operating.pg.bulk``), also when the load fails.
    ``budget_seconds``: no batch is started after that long (each stored batch stays; the
    next run continues with what is still pending). ``batch_size`` bounds the hashes in one
    committed batch; ``row_cap`` bounds the wide-table rows one committed batch may update.
    ``write_budget`` (``operating.embed.write_budget.RollingWriteBudget``)
    meters each committed batch's WAL and starts no batch once the rolling hour is full;
    because ``reuse_embeddings`` is one unbounded UPDATE, reuse is deferred whenever a write
    budget is active (the hash is encoded again and one bounded batch still writes every row
    of it)."""
    from operating.pg import chunk_vectors
    with chunk_vectors.loading(conn):
        return _embed(conn, values, kinds=kinds, limit=limit, embedder=embedder, order=order,
                      workers=workers, bulk=bulk, budget_seconds=budget_seconds,
                      batch_size=batch_size, row_cap=row_cap, write_budget=write_budget, reuse=reuse)


def _embed(conn, values, *, kinds, limit, embedder, order, workers, bulk, budget_seconds,
           batch_size, row_cap, write_budget, reuse):
    from concurrent.futures import ProcessPoolExecutor
    import multiprocessing as mp
    if row_cap is not None and int(row_cap) < 1:
        return {"refused": "embed_rows_not_positive"}
    row_cap = None if row_cap is None else int(row_cap)
    dim = st.column_dim(conn)
    if dim is None:
        return {"refused": "embedding_column_absent"}
    name = embedder.name if embedder is not None else (
        values.get("PLX_EMBED_MODEL") or config.DEFAULT_MODEL)
    if embedder is None and workers <= 1:
        try:
            embedder = md.load(values, column_dim=dim)
        except md.RemoteRefused as refused:
            return {"refused": str(refused)}
        name = embedder.name
    elif embedder is None and name.startswith("openai:"):
        return {"refused": "workers_are_for_local_models"}
    model_dim = embedder.dim if embedder is not None else md.LOCAL_MODELS.get(name)
    if model_dim is None:
        return {"refused": f"embed_model_unknown:{name}"}
    if model_dim > dim:
        return {"refused": f"model_dim_{model_dim}_wider_than_column_{dim}"}
    reuse = reuse and write_budget is None
    reused = st.reuse_embeddings(conn, name) if reuse else 0
    todo = st.pending(conn, name, kinds, limit, order)
    bulk = len(todo) > BULK_MIN if bulk is None else bulk
    from operating.pg import bulk as pgbulk, chunk_vectors
    if bulk and todo and chunk_vectors.narrow(conn):
        bulk = False
    conn.commit()     # pending() left a transaction open: never hold it across the load
    meter = None
    if write_budget is not None:
        from .write_budget import WalMeter
        meter = WalMeter(conn)
        if meter.position() is None:
            return {"refused": "wal_position_unreadable", "model": name,
                    "write_budget": write_budget.status()}
    dropped = pgbulk.drop_vector_index(conn) if bulk and todo else False
    started = time.monotonic()
    texts_done = rows = chars = 0
    wal_written = 0
    pool = None
    rebuild_seconds = None
    try:
        if embedder is None:
            cores = max(1, (os.cpu_count() or 8) // 2)
            per = dict(values, PLX_EMBED_THREADS=values.get("PLX_EMBED_THREADS")
                       or str(max(1, cores // workers)))
            pool = ProcessPoolExecutor(workers, mp_context=mp.get_context("spawn"),
                                       **parent_watch.pool_init(md.worker_init, (per,)))
        else:
            # one model in this process: it encodes a batch on a thread (torch leaves the
            # GIL) while the next batch's texts are read and the last one's vectors stored
            from concurrent.futures import ThreadPoolExecutor
            pool = ThreadPoolExecutor(1)
            local = embedder
        batch_size = max(1, int(batch_size or EMBED_BATCH))
        batches = [todo[i:i + batch_size] for i in range(0, len(todo), batch_size)]
        inflight: list[tuple[list[tuple[str, str]], Any]] = []

        def drain(n: int) -> None:
            nonlocal rows, texts_done, chars, wal_written
            while len(inflight) > n:
                found, future = inflight.pop(0)
                vectors = future.result()
                before = meter.position() if meter is not None else None
                if meter is not None and before is None:
                    raise RuntimeError("wal_position_lost_before_embed_batch")
                own: list[int] | None = [] if meter is not None else None
                rows += st.store_embeddings(conn, name, dim, [s for s, _ in found], vectors,
                                            row_cap=row_cap, wal=own)
                if meter is not None and own is not None:
                    # charged this write's own WAL, never a concurrent writer's
                    if meter.since(before) is None:
                        raise RuntimeError("wal_position_lost_during_embed")
                    wal_written += sum(own)
                    write_budget.record(sum(own))
                texts_done += len(found)
                chars += sum(len(t) for _, t in found)

        for shas in batches:
            if budget_seconds is not None and time.monotonic() - started > budget_seconds:
                break
            if write_budget is not None:
                drain(0)     # account for every committed batch before starting another
                if write_budget.blocked():
                    break
            found = st.texts_for(conn, shas)
            conn.commit()     # never hold a read transaction while the batch encodes
            texts = [t for _, t in found]
            inflight.append((found, pool.submit(md.worker_encode, texts) if embedder is None
                             else pool.submit(local.encode, texts)))
            drain(0 if write_budget is not None else (2 * workers if embedder is None else 1))
        drain(0)
    finally:
        if pool is not None:
            pool.shutdown(cancel_futures=True)
        seconds = time.monotonic() - started
        if dropped or (bulk and todo):
            failing = sys.exc_info()[1]
            t0 = time.monotonic()
            try:
                pgbulk.rebuild_on_fresh(_dsn_of(conn))
            except Exception as rebuild_error:  # noqa: BLE001
                if failing is None:
                    raise
                failing.add_note(f"hnsw_rebuild_failed:{type(rebuild_error).__name__}: "
                                 "run python3 -m operating.embed reindex")
            rebuild_seconds = round(time.monotonic() - t0, 1)
    remaining = len(st.pending(conn, name, None, None))
    rate = texts_done / seconds if seconds > 0 else 0.0
    report = {"model": name, "dim": model_dim, "column_dim": dim, "order": order,
              "workers": workers, "bulk_index_rebuild_seconds": rebuild_seconds,
              "reused_rows": reused, "texts_embedded": texts_done, "rows_updated": rows,
              "seconds": round(seconds, 1), "texts_per_second": round(rate, 2),
              "chars_per_text": int(chars / texts_done) if texts_done else 0,
              "pending_after": remaining,
              "projected_hours_for_pending": round(remaining / rate / 3600, 1) if rate else None}
    if batch_size is not None:
        report["batch_size"] = max(1, int(batch_size))
    if row_cap is not None:
        report["row_cap"] = int(row_cap)
    if write_budget is not None:
        report["write_budget"] = write_budget.status()
        report["wal_bytes"] = wal_written
        report["wal_bytes_per_row"] = int(wal_written / rows) if rows else None
        if not reuse:
            report["reuse_deferred"] = "write_budget"
    return report


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["follow"]:
        from .follow import main as follow_main
        return follow_main(argv[1:])
    if argv[:1] == ["records"]:
        from .record_pass import main as records_main
        return records_main(argv[1:])
    if argv[:1] == ["remote"]:
        from .remote import main as remote_main
        return remote_main(argv[1:])
    if argv[:1] == ["regroup"]:
        from .regroup import main as regroup_main
        return regroup_main(argv[1:])
    if argv[:1] == ["backfill"]:
        from .backfill import main as backfill_main
        return backfill_main(argv[1:])
    parser = argparse.ArgumentParser(prog="python3 -m operating.embed")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("reindex", help="rebuild the chunks' HNSW index (after a bulk load)")
    p = sub.add_parser("entities", help="write the entity rows of some entity types")
    p.add_argument("--type", action="append", required=True, choices=ENTITY_TYPES_ALL)
    p.add_argument("--state")
    p.add_argument("--projection")
    p.add_argument("--model")
    p.add_argument("--dry", action="store_true")
    for name in ("run", "embed", "dedup"):
        p = sub.add_parser(name)
        p.add_argument("--order", choices=("recent", "priority"), default="recent")
        p.add_argument("--workers", type=int, default=1)
        p.add_argument("--kind", action="append", choices=KINDS)
        p.add_argument("--limit", type=int)
        p.add_argument("--state")
        p.add_argument("--model")
        # A store that serves searches meanwhile keeps its vector index: rows are added
        # to it as they are embedded instead of the index being dropped and rebuilt.
        p.add_argument("--keep-index", action="store_true")
        if name == "run":
            p.add_argument("--chunk-workers", type=int, default=1,
                           help="processes chunking the projection side by side")
            p.add_argument("--window-days", type=int,
                           help="read and write mail of the last N days only (older mail "
                                "already stored is kept); Teams and documents in full")
            p.add_argument("--projection")
            p.add_argument("--dry", action="store_true")
            p.add_argument("--no-embed", action="store_true")
            p.add_argument("--no-entities", action="store_true")
            p.add_argument("--skip-dedup", action="store_true")
            p.add_argument("--allow-shrink", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "reindex":
            from operating.pg import bulk as pgbulk
            conn = st.connect(config.settings().get("PLX_PG_DSN") or config.DEFAULT_DSN)
            report = pgbulk.rebuild_vector_index(conn)
        elif args.command == "run":
            report = run(args)
        elif args.command == "entities":
            report = entity_rows(args)
        else:
            values = _settings(args)
            conn = st.connect(values.get("PLX_PG_DSN") or config.DEFAULT_DSN)
            st.require_schema(conn)
            report = (embed(conn, values, kinds=args.kind, limit=args.limit, order=args.order,
                            workers=args.workers, bulk=False if args.keep_index else None)
                      if args.command == "embed"
                      # the in-memory re-cluster does not scale and its column is no longer
                      # read once search.chunk_groups exists: the regroup owns the clusters
                      else {"refused": "use `python3 -m operating.embed regroup`"}
                      if st.groups_table(conn) else dedup(conn, args.kind))
    except st.SchemaMissing as missing:
        print(json.dumps({"refused": str(missing)}))
        return 2
    print(json.dumps(report, indent=1, sort_keys=True, default=str))
    refused = report.get("refused") or (report.get("embed") or {}).get("refused")
    return 2 if refused else 0


if __name__ == "__main__":
    sys.exit(main())
