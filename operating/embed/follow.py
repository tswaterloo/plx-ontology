"""``python3 -m operating.embed follow --state D --mode layers|generation``: the search
index follows the served data.

Two runs that never wait on each other, each with its own lock and cursor, doing only
what changed since its last run:

* ``--mode generation`` (one long run, no time limit; cursor
  ``<state>/search/generation.json``): **a new generation** (``projection/CURRENT``
  names a content digest the cursor has not indexed) gets one pass (``operating.embed run``
  with ``--keep-index``): every document chunked in ``--chunk-workers`` processes, mail of
  the last ``--window-days`` only, unchanged rows left as they are, rows whose source is
  gone and that nobody wrote during the pass deleted, people entities written, duplicates
  re-clustered. Then **the mail history** (``--history-days``): older mail, newest first,
  one window at a time down to ``--history-floor``, each window recorded as it ends (rows
  are written, nothing deleted; their vectors follow in the backfill's order).
* ``--mode layers`` (short runs; cursor ``<state>/search/follow.json``): **each new
  row-delta layer** over the served generation (``projection/delta/CURRENT.json``, oldest
  first, at most ``--layer-seconds`` of new layers a run): the layer's own objects
  (``delta_owned``) chunked and written, skipping any whose current version the index
  already holds; the rows an object had for its earlier version deleted
  (``store.delete_replaced``); new people added (a stored person is left as it is).
  Recorded per layer. Then **embedding**: pending rows, newest first, for at most
  ``--embed-seconds`` and inside the rolling ``--embed-write-mb-per-hour`` WAL budget
  (left to ``operating.embed.backfill`` while one runs).

``--mode all`` does both in one run. The people exclusion is loaded first; without it
nothing is written (exit 2). Prints one JSON report (counts and timings only). Exit: 0
done or nothing to do, 2 refused, 1 failed, 3 the embedded share gate failed
(``--embedded-gate-strict``), 75 the Spark pass's standby reads were cancelled by its WAL
replay (``STANDBY_CONFLICT_EXIT``: no verdict, the run passes again).

The report's ``embedded_gate`` (layers and all modes) is the share of each kind's chunks
with a vector; below 95% for any kind it says ``fail`` (dense search cannot see the rest).
It is recorded in ``<state>/search/embedded_gate.json`` (``write_gate_state``: the state
the alarms watch); the Spark-compute path measures it on the standby
(``pending_scan``), never with a scan of every chunk on the box.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

from operating.chunking import KINDS, Chunk
from operating.chunking.entities import entities, participants
from operating.chunking.permissions import unit_row
from operating.chunking.projection import Counts, open_ro, withheld_messages

from . import config
from . import store as st
from .shards import PERSON_KINDS, WRITE_BATCH, _exclusion, _Tally, produce
from operating.chunking.pg_source import PG_PROJECTION
from ontology import parent_watch

CURSOR_NAME = Path("search") / "follow.json"


def served(state: Path) -> dict[str, Any] | None:
    """The served generation: its name, content digest and store; None when unpublished."""
    try:
        value = json.loads((state / "projection" / "CURRENT").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    generation, digest = value.get("generation"), value.get("content_digest")
    if not isinstance(generation, str) or not isinstance(digest, str):
        return None
    store = state / "projection" / "generations" / generation / "store.sqlite"
    if not store.is_file():
        store = state / "projection" / "ontology.sqlite"
    return {"generation": generation, "digest": digest, "store": store}


def delta_layers(state: Path, digest: str) -> list[str]:
    """The published row-delta layers built over the generation of ``digest``, oldest
    first; none when the pointer is missing, unreadable or over another generation."""
    from operating import delta_overlay
    pointer = delta_overlay.read_pointer(
        delta_overlay.pointer_path(state / "projection" / "ontology.sqlite"))
    if not pointer or pointer.get("base_digest") != digest:
        return []
    return list(reversed(pointer["layers"]))


_LAYER_STAMP = re.compile(r"delta-(\d{8})T(\d{6})")


def layer_lag(layers: Sequence[str], indexed: set[str], *,
              now: dt.datetime | None = None) -> dict[str, Any]:
    """The search index's capture lag from the oldest published layer not yet indexed.

    ``layers`` are oldest first and carry the delta cycle's UTC time in their filenames.
    A missing/unparseable oldest name is reported as unknown rather than read as caught up.
    """
    left = [layer for layer in layers if layer not in indexed]
    if not left:
        return {"seconds": 0, "within_60_minutes": True, "unindexed_layers": 0}
    oldest = left[0]
    match = _LAYER_STAMP.search(Path(oldest).name)
    if not match:
        return {"seconds": None, "within_60_minutes": None, "unindexed_layers": len(left),
                "oldest_layer": Path(oldest).name}
    stamp = dt.datetime.strptime("".join(match.groups()), "%Y%m%d%H%M%S").replace(
        tzinfo=dt.timezone.utc)
    now = now or dt.datetime.now(dt.timezone.utc)
    seconds = max(0, int((now - stamp).total_seconds()))
    return {"seconds": seconds, "within_60_minutes": seconds <= 3600,
            "unindexed_layers": len(left), "oldest_layer": Path(oldest).name}


def delta_running(state: Path, locks: Path = Path("/proc/locks")) -> bool:
    """Whether a delta cycle or fold holds its run lock now (``ontology.delta``'s
    ``projection/delta/.run.lock``), read from the kernel's lock table: never by taking
    the lock, which would make a delta starting at that moment skip its cycle. Unknown
    (no lock file, no lock table): False."""
    try:
        info = os.stat(state / "projection" / "delta" / ".run.lock")
        table = locks.read_text(encoding="ascii", errors="replace")
    except OSError:
        return False
    wanted = (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino)
    for line in table.splitlines():
        fields = line.split()
        if "->" in fields or len(fields) < 6 or fields[1] != "FLOCK":
            continue
        try:
            major, minor, inode = fields[5].split(":")
            if (int(major, 16), int(minor, 16), int(inode)) == wanted:
                return True
        except ValueError:
            continue
    return False


def load_cursor(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def save_cursor(path: Path, cursor: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(dict(cursor, updated_at=_now()), indent=1, sort_keys=True),
                    encoding="utf-8")
    os.replace(temp, path)


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


@contextlib.contextmanager
def held(lock_path: Path) -> Iterator[bool]:
    """True while this process holds the follow lock; False when another run holds it."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def generation_pass(args: argparse.Namespace, store: Path) -> dict[str, Any]:
    """One windowed pass over the served generation, without embedding (step 1)."""
    from .__main__ import run
    return run(argparse.Namespace(
        state=str(args.state), projection=str(store), kind=None, limit=None, dry=False,
        model=None, chunk_workers=args.chunk_workers, window_days=args.window_days or None,
        no_embed=True, no_entities=False, skip_dedup=False, allow_shrink=False,
        keep_index=True, order="recent", workers=args.workers))


_clock = time.monotonic  # the deadline's clock (a test steps it)
SLICE = 20_000          # a layer's own objects indexed per slice (resumable unit)
PARALLEL_MIN = 2_000    # a slice this large is chunked in processes side by side


def layer_shard(task: tuple[dict[str, Any], int, int]) -> dict[str, Any]:
    """One process's share (``shard`` i of n) of one slice of a layer: its documents'
    chunks written over its own connection. The people exclusion is loaded here as in the
    parent; a process that cannot load it writes nothing and fails the run."""
    job, index, total = task
    state = Path(job["state"])
    exclusion = _exclusion(state, dict(job["values"]))
    if exclusion.unavailable and PERSON_KINDS & set(KINDS):
        raise RuntimeError(f"people_exclusion_unavailable:{exclusion.unavailable}")
    conn = st.connect(job["dsn"])
    try:
        return _slice_chunks(conn, state, Path(job["layer"]), exclusion,
                             frozenset(job["objects"]), (index, total) if total > 1 else None)
    finally:
        conn.close()


def _slice_chunks(conn: Any, state: Path, layer: Path, exclusion: Any,
                  objects: frozenset[str], shard: tuple[int, int] | None) -> dict[str, Any]:
    """Chunk and write the documents and records of ``objects`` (this shard's share):
    the chunk ids written, the (object, kind) pairs produced, the withheld units."""
    counts = Counts()
    writer = st.ChunkWriter(conn, unit_of=lambda key: unit_row(key, exclusion))
    produced: set[tuple[str, str]] = set()

    def noted(chunks: Iterator[Chunk]) -> Iterator[Chunk]:
        for chunk in chunks:
            if chunk.object_id:
                produced.add((chunk.object_id, chunk.kind))
            yield chunk

    tally = _Tally(None)
    tally.take(noted(produce(state, layer, exclusion, counts, KINDS, None, shard=shard,
                             objects=objects)), writer)
    return {"seen": tally.seen, "produced": sorted(produced),
            "written": [writer.inserted, writer.updated, writer.unchanged],
            "withheld": sorted(counts.withheld),
            "skipped": dict(counts.as_dict().get("skipped") or {})}


def _schema_mismatch(error: sqlite3.Error) -> bool:
    text = str(error)
    return isinstance(error, sqlite3.OperationalError) and (
        text.startswith("no such table") or text.startswith("no such column"))


def layer_pass(conn: Any, state: Path, layer: Path, exclusion: Any, *,
               deadline: float | None = None, progress: dict[str, Any] | None = None,
               workers: int = 1, values: dict[str, str] | None = None,
               dsn: str | None = None,
               save: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """Index one row-delta layer's own objects (step 2), ``SLICE`` objects at a time in
    their sorted order. ``deadline`` (``time.monotonic()``): no slice starts after it and
    the report says ``partial`` with the slices done; ``progress`` (the cursor's record
    for this layer: ``done`` slices, ``started`` the slice a stopped run was in) resumes
    after the last slice done; ``save`` records it as each slice starts and ends. A slice of ``PARALLEL_MIN`` objects or more is chunked in
    ``workers`` processes (``values``/``dsn`` for theirs)."""
    started = time.monotonic()
    try:
        source = open_ro(layer)
        owned_all = sorted(r[0] for r in source.execute("SELECT object_id FROM delta_owned"))
        current = dict(source.execute(
            "SELECT v.object_id, v.l1_handle FROM object_versions v JOIN delta_owned d ON "
            "d.object_id = v.object_id WHERE v.superseded_at IS NULL").fetchall())
    except sqlite3.Error as error:
        # only a file without a layer's tables is no delta layer (skipped for good); any
        # other failure (locked, unreadable, I/O) is retried: the layer stays behind
        if _schema_mismatch(error):
            return {"skipped": "not_a_delta_layer"}
        return {"failed": "layer_unreadable", "error": type(error).__name__}
    progress = progress if progress is not None else {}
    done = int(progress.get("done") or 0)
    interrupted = progress.get("started")
    # An excluded sender's message (and what it carries) leaves the store before anything
    # of the layer is written, so a stopped run never leaves it searchable.
    report: dict[str, Any] = {
        "owned": len(owned_all), "already_indexed": 0, "other_versions_deleted": 0,
        "chunks": 0, "inserted": 0, "updated": 0, "unchanged": 0, "replaced_deleted": 0,
        "withheld_units_deleted": 0,
        "sender_rows_purged": st.purge_objects(conn, withheld_messages(source, exclusion))}
    skipped: dict[str, int] = {}
    slices = [owned_all[i:i + SLICE] for i in range(0, len(owned_all), SLICE)]
    last = 0.0     # the last slice's seconds: no slice starts that would end past the deadline
    for number in range(done, len(slices)):
        begun = _clock()
        if deadline is not None and begun + last >= deadline:
            report["partial"] = {"slices_done": number, "slices": len(slices)}
            break
        part = slices[number]
        progress["started"] = number
        if save:
            save(progress)
        # An object whose current version the index already holds is not chunked again: an
        # hourly fold re-lists every change since the generation. Not in a slice a run was
        # stopped inside: an object it wrote in part would look held.
        held = set() if interrupted == number else set(conn.execute(
            "SELECT DISTINCT object_id, split_part(source_handle, '#', 1) FROM search.chunks "
            "WHERE object_id = ANY(%s)", (part,)).fetchall())
        conn.commit()
        indexed = {oid for oid, handle in held if current.get(oid) == handle}
        objects = frozenset(part) - indexed
        report["already_indexed"] += len(indexed)
        # one version per object: an object held at its current version keeps no other
        report["other_versions_deleted"] += st.delete_other_versions(
            conn, {oid: current[oid] for oid in indexed})
        n = max(1, workers) if len(objects) >= PARALLEL_MIN and values is not None else 1
        if not objects:
            parts: list[dict[str, Any]] = []
        elif n == 1:
            parts = [_slice_chunks(conn, state, layer, exclusion, objects, None)]
        else:
            from concurrent.futures import ProcessPoolExecutor
            import multiprocessing as mp
            job = {"state": str(state), "layer": str(layer), "values": dict(values or {}),
                   "dsn": dsn or (values or {}).get("PLX_PG_DSN") or config.DEFAULT_DSN,
                   "objects": sorted(objects)}
            with ProcessPoolExecutor(n, mp_context=mp.get_context("spawn"),
                             **parent_watch.pool_init()) as pool:
                parts = list(pool.map(layer_shard, [(job, i, n) for i in range(n)]))
        seen = [cid for p in parts for cid in p["seen"]]
        produced = {tuple(pair) for p in parts for pair in p["produced"]}
        report["chunks"] += len(seen)
        for p in parts:
            report["inserted"] += p["written"][0]
            report["updated"] += p["written"][1]
            report["unchanged"] += p["written"][2]
            for key, value in p["skipped"].items():
                skipped[key] = skipped.get(key, 0) + value
        report["replaced_deleted"] += st.delete_replaced(conn, produced, seen)
        writer = st.ChunkWriter(conn, unit_of=lambda key: unit_row(key, exclusion))
        report["withheld_units_deleted"] += writer.delete_units(
            {u for p in parts for u in p["withheld"]})
        progress["done"] = number + 1
        progress.pop("started", None)
        last = _clock() - begun
        interrupted = None
        if save:
            save(progress)
    if "partial" not in report:
        # entities once the layer's every slice is in: its records and new people
        ecounts = Counts()
        owned_set = frozenset(owned_all)
        records = [e for e in entities(source, ecounts, exclusion=exclusion)
                   if e.object_id in owned_set]
        people = list(participants(source, ecounts, exclusion=exclusion)) if owned_all \
            else []
        writer = st.ChunkWriter(conn, unit_of=lambda key: unit_row(key, exclusion))
        for start in range(0, max(len(records), len(people)), WRITE_BATCH):
            writer.write_entities(records[start:start + WRITE_BATCH])
            writer.write_entities(people[start:start + WRITE_BATCH], new_only=True)
        report["entities"] = {"records": len(records), "people_seen": len(people)}
    report["skipped"] = skipped
    report["seconds"] = round(time.monotonic() - started, 1)
    return report


def _free_gb(path: Path) -> float:
    return shutil.disk_usage(path).free / 1e9


_BUDGETS: dict[str, Any] = {}


def _wal_paused(values: dict[str, str]) -> str | None:
    """Why the heavy writes (history windows, the embedding step) wait now: the WAL
    budget (``operating.pg.wal_budget``: the standby too far behind, or its lag unread).
    The new layers' rows are the delta itself and always go in. One budget per database
    for the process, so its pause holds until the lag is back under the resume line."""
    from operating.pg import config, wal_budget
    dsn = values.get("PLX_PG_DSN") or config.DEFAULT_DSN
    if dsn not in _BUDGETS:
        _BUDGETS[dsn] = wal_budget.Budget.for_dsn(dsn, job="embed_follow", check_seconds=0)
    return _BUDGETS[dsn].blocked()


GENERATION_CURSOR = Path("search") / "generation.json"


def history_window(args: argparse.Namespace, store: Path | str, since: str, until: str,
                   values: dict[str, str]) -> dict[str, Any]:
    """Mail (and its attachments) sent in [since, until): chunked in parallel and written,
    nothing deleted (an older window of the history; its vectors follow in the backfill's
    order, newest first). ``store``: the SQLite generation, or ``pg_source.PG_PROJECTION``
    (the Postgres ontology). ``--history-shards`` splits the window into more parts than
    ``--chunk-workers`` processes (each part one read of the mail fields, its documents
    alone in memory); a part not begun under ``--min-free-gb`` leaves the window not done
    (``stopped``), read again whole next time."""
    from concurrent.futures import ProcessPoolExecutor
    import multiprocessing as mp
    from .shards import chunk_shard
    started = time.monotonic()
    n = max(1, args.chunk_workers)
    shards = max(n, getattr(args, "history_shards", 0) or n)
    job = {"state": str(args.state), "projection": str(store), "kinds": ["attachment", "mail"],
           "limit": None, "values": values, "dry": False,
           "dsn": values.get("PLX_PG_DSN") or config.DEFAULT_DSN,
           "window_since": since, "window_until": until,
           "min_free_gb": getattr(args, "min_free_gb", None)}
    with ProcessPoolExecutor(n, mp_context=mp.get_context("spawn"),
                             **parent_watch.pool_init()) as pool:
        parts = list(pool.map(chunk_shard, [(job, i, shards) for i in range(shards)]))
    stopped = sorted({p.stopped for p in parts if getattr(p, "stopped", None)})
    return {"since": since, "until": until, "shards": shards,
            "chunks": sum(len(p.seen) - len(p.outside) for p in parts),
            "inserted": sum(p.written[0] for p in parts),
            "updated": sum(p.written[1] for p in parts),
            "seconds": round(time.monotonic() - started, 1),
            **({"stopped": stopped[0]} if stopped else {})}


def chunk_code() -> str | None:
    """The deployed version of the code that chunks and indexes text (``operating.
    derived_status``): the cursors name the version their pass ran."""
    from operating import derived_status
    return derived_status.version("search-index")


def generation_follow(args: argparse.Namespace, state: Path, now_served: dict[str, Any],
                      values: dict[str, str], report: dict[str, Any]) -> None:
    """Step 1 and the mail history, under their own lock and cursor (a long run that
    never holds up the delta layers)."""
    from .backfill import waited
    path = state / GENERATION_CURSOR
    with waited(path.with_name(path.name + ".lock"), 0) as mine:
        if not mine:
            report["generation_run"] = {"skipped": "another_generation_run"}
            return
        cursor = load_cursor(path)
        if not cursor:
            # a cursor written before the two runs were apart holds the generation done
            old = load_cursor(Path(args.cursor) if args.cursor else state / CURSOR_NAME)
            if old.get("generation_indexed_at"):
                cursor = {k: old[k] for k in ("generation", "digest", "generation_indexed_at")
                          if k in old}
        code = chunk_code()
        if cursor.get("code") != code:
            # chunked by older code (``operating.derived_status``): the generation and its
            # history are chunked again; a chunk of the same text keeps its embedding
            # (``content_sha``), so only the chunks the change affects are embedded again
            cursor = {k: v for k, v in cursor.items() if k not in ("digest", "history_until")}
        source: Path | str = now_served["store"]
        if not Path(now_served["store"]).is_file():
            # the SQLite generation retired (Postgres the only store, ``PLX_ONTOLOGY_PG=
            # only``): no generation is read again here; its chunks stay as indexed, and
            # the delta layers still follow (``layers_follow``). The mail history is read
            # from the Postgres ontology instead (``pg_source``).
            report["generation_pass"] = {"skipped": "generation_retired"}
            from operating.pg.ontology_reader import pg_only
            if not pg_only(os.environ):
                return
            source = PG_PROJECTION
            if cursor.get("code") != code:   # the history read by this code from here on
                cursor = dict(cursor, code=code)
                save_cursor(path, cursor)
        elif cursor.get("digest") != now_served["digest"]:
            if args.min_free_gb and _free_gb(state) < args.min_free_gb:
                report["generation_pass"] = {"skipped": "disk_below_min_free"}
                return
            done = generation_pass(args, now_served["store"])
            report["generation_pass"] = done
            if done.get("refused"):
                report["refused"] = done["refused"]
                return
            cursor = dict(cursor, generation=now_served["generation"],
                          digest=now_served["digest"], generation_indexed_at=_now(),
                          code=code)
            save_cursor(path, cursor)
        if not args.history_days or not args.window_days:
            return
        # the mail history, newest first, one window at a time (each recorded as it ends)
        floor = dt.date.fromisoformat(args.history_floor)
        until = dt.date.fromisoformat(cursor.get("history_until") or (
            dt.date.today() - dt.timedelta(days=args.window_days)).isoformat())
        report["history"] = []
        while until > floor:
            if args.min_free_gb and _free_gb(state) < args.min_free_gb:
                report["history"].append({"stopped": "disk_below_min_free"})
                return
            paused = _wal_paused(values)
            if paused:
                report["history"].append({"stopped": paused})
                return
            since = max(floor, until - dt.timedelta(days=args.history_days))
            report["history"].append(history_window(
                args, source, since.isoformat(), until.isoformat(), values))
            if report["history"][-1].get("stopped"):
                return   # not done: read again whole next time
            until = since
            cursor["history_until"] = until.isoformat()
            save_cursor(path, cursor)
            print(json.dumps({"history": report["history"][-1]}), flush=True)


def layers_follow(args: argparse.Namespace, state: Path, now_served: dict[str, Any],
                  values: dict[str, str], exclusion: Any, report: dict[str, Any]) -> None:
    """Step 2 (oldest layer first, at most ``--layer-seconds`` of new layers a run, each
    recorded as it ends) and step 3, under the follower's lock."""
    from .backfill import running, waited
    cursor_path = Path(args.cursor) if args.cursor else state / CURSOR_NAME
    with waited(cursor_path.with_name(cursor_path.name + ".lock"), args.wait_seconds) as mine:
        if not mine:
            report["skipped"] = "another_follow_running"
            return
        cursor = load_cursor(cursor_path)
        passed = load_cursor(state / GENERATION_CURSOR)
        pass_done = passed.get("generation_indexed_at") \
            if passed.get("digest") == now_served["digest"] else None
        if cursor.get("digest") != now_served["digest"] or (
                pass_done and cursor.get("after_pass") != pass_done):
            # a new generation, or its pass just ended: its delta layers are indexed
            # (again) from the first, so a version newer than the generation that the pass
            # deleted as stale comes back and an older one beside it goes
            cursor = dict(cursor, generation=now_served["generation"],
                          digest=now_served["digest"], layers=[], after_pass=pass_done)
            cursor.pop("partial", None)
            save_cursor(cursor_path, cursor)
        conn = st.connect(values.get("PLX_PG_DSN") or config.DEFAULT_DSN)
        st.require_schema(conn)
        layers = delta_layers(state, now_served["digest"])
        indexed = [p for p in cursor.get("layers") or [] if p in layers]
        report["layers"] = {}
        started = time.monotonic()
        deadline = started + args.layer_seconds if args.layer_seconds else None
        # a layer a run stopped inside resumes after its last slice done
        partial = cursor.get("partial") if isinstance(cursor.get("partial"), dict) else {}

        def save(progress: dict[str, Any], layer: str) -> None:
            cursor["partial"] = dict(progress, layer=layer)
            save_cursor(cursor_path, cursor)

        for layer in layers:
            if layer in indexed or not Path(layer).is_file():
                continue
            if deadline is not None and time.monotonic() >= deadline:
                report["layers_left"] = len([x for x in layers if x not in indexed])
                break
            progress = {k: v for k, v in partial.items() if k != "layer"} \
                if partial.get("layer") == layer else {}
            result = layer_pass(conn, state, Path(layer), exclusion, deadline=deadline,
                                progress=progress, workers=args.chunk_workers, values=values,
                                save=lambda p, layer=layer: save(p, layer))
            report["layers"][Path(layer).name] = result
            if result.get("failed"):
                # never recorded as indexed: the next run reads it again, and no later
                # layer is indexed past it (a newer version would be overwritten by it)
                report["layer_failed"] = Path(layer).name
                report["layers_left"] = len([x for x in layers if x not in indexed])
                break
            if result.get("partial"):
                report["layers_left"] = len([x for x in layers if x not in indexed])
                break
            indexed.append(layer)
            cursor["layers"] = indexed
            cursor.pop("partial", None)
            partial = {}
            save_cursor(cursor_path, cursor)
        report["layers_behind"] = len([x for x in layers if x not in indexed])
        report["search_lag"] = layer_lag(layers, set(indexed))
        wrote = any(layer.get("inserted") or layer.get("updated")
                    for layer in report["layers"].values())
        low = args.min_free_gb and _free_gb(state) < args.min_free_gb
        paused = None if low else _wal_paused(values)
        if low:
            report["embed"] = {"skipped": "disk_below_min_free"}
        elif paused:
            report["embed"] = {"skipped": paused}
        elif delta_running(state):
            # the delta's projection takes every core for hours: the embedding (its CPU
            # is most of this run's) waits for the next run after it (PERF-16)
            report["embed"] = {"skipped": "delta_running"}
        elif running(state):
            report["embed"] = {"skipped": "backfill_running"}   # it embeds, in turn
        elif args.embed_seconds and (wrote or cursor.get("pending_after") != 0):
            from .__main__ import embed
            # one model process (its threads all of --workers' share of the cores), never
            # a bge-m3 copy per child: ~1.9 GB less for the same budgeted batches
            threads = values.get("PLX_EMBED_THREADS") or str(
                max(1, (os.cpu_count() or 8) // 2))
            report["embed"] = _embed_spark_first(
                args, state, conn, dict(values, PLX_EMBED_THREADS=threads), embed)
            if "pending_after" in report["embed"]:
                cursor["pending_after"] = report["embed"]["pending_after"]
                save_cursor(cursor_path, cursor)
        if wrote or "embed" in report:
            # Recursive loose index scan over chunks_kind_occurred_at (~3 ms vs ~157 s full scan)
            report["newest"] = {
                kind: str(at) for kind, at in conn.execute(
                    "WITH RECURSIVE kinds AS ("
                    "  (SELECT kind FROM search.chunks WHERE occurred_at IS NOT NULL ORDER BY kind LIMIT 1) "
                    "  UNION ALL "
                    "  SELECT (SELECT c.kind FROM search.chunks c "
                    "          WHERE c.occurred_at IS NOT NULL AND c.kind > k.kind ORDER BY c.kind LIMIT 1) "
                    "  FROM kinds k WHERE k.kind IS NOT NULL"
                    ") "
                    "SELECT k.kind, ("
                    "  SELECT c.occurred_at FROM search.chunks c "
                    "  WHERE c.kind = k.kind AND c.occurred_at IS NOT NULL "
                    "    AND c.occurred_at <= now() + interval '1 hour' "
                    "  ORDER BY c.occurred_at DESC LIMIT 1"
                    ") AS max_at FROM kinds k WHERE k.kind IS NOT NULL ORDER BY k.kind"
                ).fetchall() if at is not None
            }
        conn.close()


def _embed_spark_first(args: argparse.Namespace, state: Path, conn: Any,
                       values: dict[str, str], embed: Callable[..., dict[str, Any]]
                       ) -> dict[str, Any]:
    """Step 3 on a fit Spark GPU (``spark_embed``) unless ``--embed-here``; no fit host, none
    that starts, or one failing part way: here, on the box's CPU, for the budget left.
    ``--embed-write-mb-per-hour`` is a rolling WAL budget persisted across the one-shot
    runs; once full, no remote host is started and no embedding batch begins."""
    from . import spark_embed
    budget = float(args.embed_seconds)
    started = _clock()
    write_budget = None
    write_mb = float(getattr(args, "embed_write_mb_per_hour", 0.0) or 0.0)
    if write_mb > 0:
        from .write_budget import RollingWriteBudget, WriteBudgetError
        try:
            write_budget = RollingWriteBudget(
                state / "search" / "embed-write-budget.json", write_mb * 1024 * 1024)
            write_budget.save()      # prove the accounting writable before any batch
        except WriteBudgetError as exc:
            return {"skipped": str(exc), "on": "not_started"}
        if write_budget.blocked():
            return {"skipped": "write_budget_exhausted", "on": "not_started",
                    "write_budget": write_budget.status()}
    kw = dict(kinds=None, limit=None, order="recent", workers=1, bulk=False,
              batch_size=getattr(args, "embed_batch", None) or None,
              row_cap=getattr(args, "embed_rows", None) or None, write_budget=write_budget)
    events: list[dict] = []
    hosts = [] if getattr(args, "embed_here", False) else spark_embed.fit_hosts(state)
    model = values.get("PLX_EMBED_MODEL") or config.DEFAULT_MODEL
    dim = st.column_dim(conn)
    on = "box"
    if hosts and dim is not None:
        try:
            with spark_embed.embedder(state, model, dim, hosts, conn=conn,
                                      log=events.append) as remote:
                if remote is not None:
                    on = "spark"
                    got = embed(conn, values, embedder=remote, budget_seconds=budget, **kw)
                    got["on"] = on
                    return got
        except Exception as error:  # noqa: BLE001 - a host failing: the box goes on
            if not spark_embed.failed_on_host(error):
                raise
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001 - a closed connection fails below as before
                pass
            events.append({"spark_embed": "failed_part_way"})
            on = "box_after_spark"
        left = budget - (_clock() - started)
        if left <= 0:
            return {"on": on, "spark": events, "skipped": "budget_spent"}
    got = embed(conn, values, budget_seconds=budget - (_clock() - started), **kw)
    got["on"] = on
    if events or hosts:
        got["spark"] = events or [{"spark_embed": "no_host_started"}]
    return got


# The Spark pass's exit when the standby's WAL replay cancelled its reads (``main``).
STANDBY_CONFLICT_EXIT = 75

EMBEDDED_MIN_SHARE = 0.95   # of any kind's chunks that must have a vector (audit B #2)
# Kinds with fewer chunks than this are not judged (a share of three rows says nothing).
EMBEDDED_MIN_CHUNKS = 50


def embedded_gate(conn: Any, min_share: float = EMBEDDED_MIN_SHARE) -> dict[str, Any]:
    """Whether dense search can see the chunks: the share of each kind's chunks with a
    vector. ``status`` is ``fail`` when any judged kind is below ``min_share`` (listed in
    ``failing``), ``pass`` otherwise. Dense search is blind to a chunk without a vector, so a
    low share is a failing report line, not a note. Expected to FAIL until the DI-06 GPU
    backfill has run (the 11-06 audit measured 38.6% overall; mail 79%, SharePoint 7.7%,
    Teams 6.2%, every pre-2026 mail chunk 0%)."""
    from operating.pg import chunk_vectors
    if chunk_vectors.read_mode(conn) == "narrow":
        # The vector key is unique by kind, content and model. Count every chunk
        # sharing a vector, including unembedded chunks in the denominator.
        rows = conn.execute(
            "SELECT c.kind, count(*), count(v.content_sha) FROM search.chunks c "
            "LEFT JOIN search.chunk_vectors v ON v.kind = c.kind "
            "AND v.content_sha = c.content_sha AND v.embed_model = "
            "(SELECT model FROM search.embedding_config WHERE singleton) "
            "GROUP BY c.kind ORDER BY c.kind").fetchall()
    else:
        rows = conn.execute(
            "SELECT kind, count(*), count(embedding) FROM search.chunks GROUP BY kind "
            "ORDER BY kind").fetchall()
    return gate_from_counts(rows, min_share)


def gate_from_counts(rows: Any, min_share: float = EMBEDDED_MIN_SHARE) -> dict[str, Any]:
    """The gate from each kind's (kind, chunks, chunks with a vector): the one definition,
    whether the counts come from one statement here or the Spark pass's slices
    (``pending_scan``)."""
    words_only = set(getattr(st, "WORDS_ONLY_KINDS", ()))
    by_kind, failing = {}, []
    for kind, total, embedded in rows:
        share = round(embedded / total, 4) if total else 1.0
        entry: dict[str, Any] = {"chunks": total, "embedded": embedded, "share": share}
        if kind in words_only:
            entry["lexical_only"] = True
        by_kind[kind] = entry
        if kind not in words_only and total >= EMBEDDED_MIN_CHUNKS and share < min_share:
            failing.append(kind)
    total = sum(v["chunks"] for k, v in by_kind.items() if k not in words_only)
    done = sum(v["embedded"] for k, v in by_kind.items() if k not in words_only)
    return {"status": "fail" if failing else "pass", "min_share": min_share,
            "failing": failing, "overall_share": round(done / total, 4) if total else 1.0,
            "pending_chunks": total - done, "by_kind": by_kind}


EMBEDDED_GATE_FILE = Path("search") / "embedded_gate.json"
# The gate is measured again at least this often (the Spark pass's sliced scan, or one
# statement here in the fused mode); a reader treats an older file as stale.
EMBEDDED_GATE_TTL_S = 3600.0
GATE_STATE_VERSION = 2


# The ETA's rate is measured over the gate's own records of the last ETA_WINDOW_S (at least
# ETA_MIN_SPAN_S apart): what the backlog actually did, never an assumed throughput.
ETA_WINDOW_S = 24 * 3600.0
ETA_MIN_SPAN_S = 3600.0


def _span_words(hours: float) -> str:
    return (f"{round(hours * 60)} min" if hours < 1 else f"{hours:.1f} h" if hours < 48
            else f"{hours / 24:.1f} days")


def gate_eta(gate: dict[str, Any], history: list[dict[str, Any]], at: float
             ) -> dict[str, Any]:
    """When each failing kind reaches the bar at the rate its shortfall (vectors still needed
    for ``min_share`` of its chunks: new chunks raise it, stored vectors lower it) fell over
    the recorded ``history`` (``[{at, short: {kind: n}}]``, oldest first), and ``line``, the
    sentence the alarm shows. A kind whose shortfall did not fall has no ETA and the line says
    so; with no record ``ETA_MIN_SPAN_S`` old there is no rate yet, said too. Never guessed."""
    min_share = float(gate.get("min_share") or EMBEDDED_MIN_SHARE)
    by_kind = gate.get("by_kind") or {}
    short = {k: max(0, math.ceil(min_share * by_kind[k]["chunks"] - 1e-9)
                    - int(by_kind[k]["embedded"]))
             for k in gate.get("failing") or () if k in by_kind}
    if not short:
        return {"short": {}, "hours": 0.0, "line": "every judged kind is at the bar"}
    base = next((h for h in history if at - float(h["at"]) >= ETA_MIN_SPAN_S), None)
    kinds: dict[str, Any] = {}
    words, hours = [], []
    for kind, need in sorted(short.items(), key=lambda kv: -kv[1]):
        then = (base or {}).get("short", {}).get(kind)
        if base is None or then is None:
            kinds[kind] = {"short": need, "per_h": None, "hours": None}
            words.append(f"{kind} {need:,} short")
            continue
        span_h = (at - float(base["at"])) / 3600
        per_h = (int(then) - need) / span_h
        eta_h = need / per_h if per_h > 0 else None
        kinds[kind] = {"short": need, "per_h": round(per_h, 1),
                       "hours": None if eta_h is None else round(eta_h, 1)}
        words.append(f"{kind} {need:,} short, " + (
            f"falling {per_h:,.0f}/h: about {_span_words(eta_h)}" if eta_h is not None else
            f"not falling ({int(then):,} {_span_words(span_h)} ago)"))
        hours.append(eta_h)
    if base is None:
        tail = "no rate yet: the shortfall has not been measured an hour apart"
        total = None
    elif all(h is not None for h in hours):
        total = max(hours)
        tail = (f"every kind at the {min_share:.0%} bar in about {_span_words(total)} at the "
                f"rate of the last {_span_words((at - float(base['at'])) / 3600)}")
    else:
        total = None
        tail = "no ETA: a kind's shortfall is not falling"
    return {"short": short, "by_kind": kinds, "hours": None if total is None else round(total, 1),
            "line": "vectors short of the bar: " + "; ".join(words) + "; " + tail}


def write_gate_state(state: Path, gate: dict[str, Any], *, basis: str,
                     now: Callable[[], float] = time.time) -> dict[str, Any]:
    """Record the gate in ``<state>/search/embedded_gate.json``, the machine-readable state
    the alarms read: ``status`` (pass, fail or unknown), ``checked_at`` (epoch seconds) and
    ``checked_at_iso``, ``basis`` (where it was measured), ``as_of`` (the standby's last
    replayed commit, when read there), ``failing``, ``overall_share``, ``pending_chunks``,
    ``pending_hashes``, ``by_kind``, ``eta`` (``gate_eta``: when each failing kind reaches the
    bar at its measured rate, and the alarm's line) over ``history``. An unknown gate keeps the last measured one under
    ``last_known`` and says why in ``error``: never left looking like the old pass/fail."""
    path = state / EMBEDDED_GATE_FILE
    at = now()
    record = dict(gate, version=GATE_STATE_VERSION, basis=basis, checked_at=at,
                  checked_at_iso=dt.datetime.fromtimestamp(at, dt.timezone.utc).isoformat(
                      timespec="seconds"))
    record.pop("cached", None)
    held = read_gate_state(state)
    if record.get("status") not in ("pass", "fail"):
        record["status"] = "unknown"
        if held is not None:
            record["last_known"] = held if held.get("status") in ("pass", "fail") \
                else held.get("last_known")
            if isinstance(held.get("history"), list):
                record["history"] = held["history"]
    else:
        # the shortfall's own record (ETA_WINDOW_S of it) and the ETA it gives (gate_eta)
        history = [h for h in (held or {}).get("history") or ()
                   if isinstance(h, dict) and isinstance(h.get("at"), (int, float))
                   and isinstance(h.get("short"), dict) and 0 <= at - h["at"] <= ETA_WINDOW_S]
        record["eta"] = gate_eta(record, history, at)
        record["history"] = history + [{"at": at, "short": record["eta"]["short"]}]
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
    os.chmod(temp, 0o640)
    os.replace(temp, path)
    return record


def read_gate_state(state: Path) -> dict[str, Any] | None:
    """The recorded gate (``write_gate_state``), or None when absent or not this shape."""
    held = load_cursor(state / EMBEDDED_GATE_FILE)
    if held.get("version") != GATE_STATE_VERSION or not isinstance(held.get("checked_at"),
                                                                   (int, float)):
        return None
    return held


def gate_due(state: Path, now: Callable[[], float] = time.time) -> bool:
    """Whether the recorded gate is missing, unknown or older than ``EMBEDDED_GATE_TTL_S``."""
    held = read_gate_state(state)
    return held is None or held.get("status") not in ("pass", "fail") \
        or not 0 <= now() - held["checked_at"] < EMBEDDED_GATE_TTL_S


def _embedded_gate(values: dict[str, str], state: Path | None = None, *, force: bool = False,
                   now: Callable[[], float] = time.time) -> dict[str, Any]:
    """The fused mode's gate (one statement over every chunk on this database), from the
    recorded state when under ``EMBEDDED_GATE_TTL_S`` old, else measured and recorded.
    ``force`` measures again. An unreadable share is recorded as unknown, never a pass."""
    if state is not None and not force and not gate_due(state, now):
        held = read_gate_state(state) or {}
        return dict(held, cached=True)
    try:
        conn = st.connect(values.get("PLX_PG_DSN") or config.DEFAULT_DSN)
        try:
            gate = embedded_gate(conn)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - an unreadable share is not a pass
        gate = {"status": "unknown", "error": type(exc).__name__}
    if state is None:
        return dict(gate, checked_at=now())
    try:
        return write_gate_state(state, gate, basis="primary_statement", now=now)
    except OSError as exc:
        return dict(gate, checked_at=now(), state_unwritable=type(exc).__name__)


def follow(args: argparse.Namespace) -> dict[str, Any]:
    state = Path(args.state)
    report: dict[str, Any] = {"command": "follow", "mode": args.mode, "started_at": _now()}
    now_served = served(state)
    if now_served is None:
        report["skipped"] = "no_served_generation"
        return report
    report["generation"] = now_served["generation"]
    values = config.settings()
    exclusion = _exclusion(state, values)
    if exclusion.unavailable and PERSON_KINDS & set(KINDS):
        report["refused"] = f"people_exclusion_unavailable:{exclusion.unavailable}"
        return report
    if args.mode in ("generation", "all"):
        generation_follow(args, state, now_served, values, report)
        if report.get("refused"):
            return report
    if args.mode in ("layers", "all"):
        layers_follow(args, state, now_served, values, exclusion, report)
        report["embedded_gate"] = _embedded_gate(
            values, state, force=getattr(args, "embedded_gate_now", False))
    return report


def parser() -> argparse.ArgumentParser:
    cores = os.cpu_count() or 8
    p = argparse.ArgumentParser(prog="python3 -m operating.embed follow")
    p.add_argument("--state", required=True)
    p.add_argument("--mode", choices=("all", "layers", "generation"), default="all",
                   help="layers: the delta layers and embedding (short runs); generation: "
                        "a new generation's pass and the mail history (one long run)")
    p.add_argument("--cursor", help="the follow cursor (default <state>/search/follow.json)")
    p.add_argument("--window-days", type=int, default=30,
                   help="mail of the last N days in a generation pass (0: all mail)")
    p.add_argument("--history-days", type=int, default=0,
                   help="after the generation pass, index older mail N days at a time, "
                        "newest first, down to --history-floor (0: no history)")
    p.add_argument("--history-floor", default="2015-01-01")
    p.add_argument("--history-shards", type=int, default=0,
                   help="parts each history window is read in (default --chunk-workers): "
                        "more parts, less of the window in memory at once")
    p.add_argument("--layer-seconds", type=float, default=0.0,
                   help="start no new delta layer after this long (0: all of them)")
    p.add_argument("--chunk-workers", type=int, default=max(1, cores // 2))
    p.add_argument("--workers", type=int, default=max(1, cores // 4),
                   help="processes of a generation pass's embedding (the layers' embedding "
                        "runs one model in the follower's own process)")
    p.add_argument("--embed-seconds", type=float, default=900.0,
                   help="embed for at most this long per run (0: do not embed)")
    p.add_argument("--embed-batch", type=int, default=0,
                   help="hashes in one committed embedding batch (0: the default batch); "
                        "small batches let the write budget stop close to its line")
    p.add_argument("--embed-rows", type=int, default=0,
                   help="wide-table chunk rows one committed embedding batch may update "
                        "(0: no row cap); bounds the worst case when one hash is shared "
                        "by many chunks")
    p.add_argument("--embed-write-mb-per-hour", type=float, default=0.0,
                   help="rolling WAL budget for embedding writes, MiB/hour across runs "
                        "(0: unbounded); measured around each committed batch")
    p.add_argument("--pending-workers", type=int, default=0,
                   help="connections reading the standby's pending scan side by side "
                        "(0: operating.embed.pending_scan.WORKERS)")
    p.add_argument("--embed-first", default="",
                   help="comma-separated kinds whose pending hashes are embedded first, "
                        "newest first, then the rest newest first (a backlog's order, the "
                        "operator's choice; default: round-robin across kinds)")
    p.add_argument("--embed-here", action="store_true",
                   help="embed on this machine's CPU even when a Spark GPU is fit")
    p.add_argument("--wait-seconds", type=float, default=0.0,
                   help="wait this long for a run holding the lock (a backfill slice), and "
                        "(Spark compute) for the standby to replay the last vector apply")
    p.add_argument("--min-free-gb", type=float, default=0.0,
                   help="write nothing heavy while the state disk has less free")
    p.add_argument("--embedded-gate-strict", action="store_true",
                   help="exit 3 when the embedded share of any kind is below 95% (or "
                        "unreadable); default: the report line says fail, the exit stays 0")
    p.add_argument("--embedded-gate-now", action="store_true",
                   help="recompute the embedded share now (default: reuse the result of the "
                        "last hour; the scan reads every chunk row)")
    p.add_argument("--prepare-dir",
                   help="prepare a compact snapshot here on the box for Spark compute")
    p.add_argument("--export-dir",
                   help="run read-only compute and export chunks, entities and vectors here")
    p.add_argument("--context-dir",
                   help="read prepared manifest and delta_owned snapshot from here (--export-dir)")
    p.add_argument("--apply-dir",
                   help="apply exported chunks, entities and vectors from this folder on the box")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    p = parser()
    args = p.parse_args(argv)
    modes = sum(x is not None for x in (args.prepare_dir, args.export_dir, args.apply_dir))
    if modes > 1:
        p.error("--prepare-dir, --export-dir and --apply-dir are mutually exclusive")
    if args.context_dir is not None and args.export_dir is None:
        p.error("--context-dir requires --export-dir")
    if modes == 1 and args.mode != "layers":
        p.error("--prepare-dir, --export-dir and --apply-dir require --mode layers")
    unknown = [k for k in (x.strip() for x in args.embed_first.split(",")) if k
               and k not in KINDS]
    if unknown:   # a misspelt kind would silently order nothing first
        p.error(f"--embed-first: unknown kind(s) {','.join(unknown)} "
                f"(known: {','.join(sorted(KINDS))})")
    try:   # a broken window lock never stops the job
        from ontology import window_lock
        held = window_lock.skip_report("search-follow", state_dir=args.state)
    except Exception as exc:  # noqa: BLE001 - logged, the job runs
        print(f"window check failed, running anyway: {exc}", file=sys.stderr)
        held = None
    if held:
        print(json.dumps(held, indent=1, sort_keys=True))
        return 0
    try:
        if args.prepare_dir is not None:
            from . import follow_transport
            report = follow_transport.prepare(args, Path(args.state))
        elif args.export_dir is not None:
            from . import follow_transport
            report = follow_transport.compute(args, Path(args.state))
        elif args.apply_dir is not None:
            from . import follow_transport
            report = follow_transport.apply(args, Path(args.state))
        else:
            report = follow(args)
    except st.SchemaMissing as missing:
        print(json.dumps({"refused": str(missing)}))
        return 2
    except Exception as exc:  # noqa: BLE001 - only the standby's replay cancel is told apart
        from . import follow_transport
        if args.export_dir is None or not follow_transport._standby_conflict(exc):
            raise
        # the Spark pass read the hot standby and its replay cancelled the reads again after
        # the layer's own retry: no verdict on the code or the data; the run passes again
        # (deploy/spark/search_follow.sh), said, never a failed unit for a replay
        print(json.dumps({"not_run": "standby_conflict", "error": str(exc)[:300]}))
        return STANDBY_CONFLICT_EXIT
    print(json.dumps(report, indent=1, sort_keys=True, default=str))
    if report.get("refused"):
        return 2
    if report.get("layer_failed") or report.get("bad") or report.get("stale") \
            or report.get("embed_failed") or report.get("pending_scan_failed"):
        return 1
    # A failing embedded share is a failed report line (the JSON above says so); it fails
    # the run only on request, so the timer does not flap while DI-06 is pending.
    if getattr(args, "embedded_gate_strict", False) \
            and report.get("embedded_gate", {}).get("status") != "pass":
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
