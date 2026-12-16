"""Watermark-keyed, DB-isolated, fail-closed metadata caches for ``plx_api`` Postgres reads.

Hot metadata and permission tables (``ontology.store_meta``,
``ontology.own_issued_documents``, ``ontology.objects`` audience keys,
``search.audience_units``, ``biz.access_classes`` / ``biz.col_classes``) are read
repeatedly across Ask turns and page requests. Every cache here obeys strict
fail-closed invariants:

1. **Live Postgres watermark**: every cached entry is keyed by a live database
   watermark/digest read from Postgres before serving (never a blind time-only TTL
   for permission tables). Any mutation or revocation moves the watermark and
   invalidates immediately.
2. **Clean-transaction guard**: when a connection holds an uncommitted write
   (``pg_current_xact_id_if_assigned() IS NOT NULL``), the shared cache is bypassed
   so local uncommitted writes are never masked and never pollute other sessions.
3. **Database isolation**: keys include the libpq database identity
   ``(host, port, dbname, user)`` (or explicit PG DSN); unrecognized mock/test
   connections with no database identity bypass the shared cache completely.
4. **Bounded safety TTL**: every in-memory entry carries a short bounded TTL
   (at most :data:`MAX_SAFETY_TTL_S` = 30s) and LRU cap, plus :func:`clear_all`
   for tests and ``os.register_at_fork`` reset for forked workers.
5. **Single-flight coalescing**: concurrent misses on the same watermark coalesce
   to one SQL execution instead of N simultaneous table scans.
6. **Fail-closed fallback**: if a watermark probe fails or is unreadable, callers
   fall through to the live uncached SQL query.
"""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any, Callable, Mapping

MAX_SAFETY_TTL_S = 30.0
DEFAULT_TTL_S = 30.0
LARGE_STORE_META_KEYS = frozenset({"source_condition_unmet"})
_SAFE_IDENT = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


class _Flight:
    __slots__ = ("event", "value", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.value: Any = None
        self.error: BaseException | None = None


class WatermarkCache:
    """Thread-safe, bounded-LRU, single-flight cache with a hard <=30s safety TTL."""

    def __init__(self, *, max_entries: int = 64, ttl_s: float = DEFAULT_TTL_S) -> None:
        self._lock = threading.Lock()
        self._entries: OrderedDict[Any, tuple[float, Any]] = OrderedDict()
        self._inflight: dict[Any, _Flight] = {}
        self._max_entries = max(1, int(max_entries))
        self._ttl_s = min(max(0.0, float(ttl_s)), MAX_SAFETY_TTL_S)
        _ALL_CACHES.append(self)

    def _reset_after_fork(self) -> None:
        self._lock = threading.Lock()
        self._entries.clear()
        self._inflight.clear()

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def get(self, key: Any, *, ttl_s: float | None = None) -> tuple[bool, Any]:
        eff = self._ttl_s if ttl_s is None else min(max(0.0, float(ttl_s)), MAX_SAFETY_TTL_S)
        if eff <= 0.0:
            return False, None
        now = time.monotonic()
        with self._lock:
            hit = self._entries.get(key)
            if hit is None:
                return False, None
            stored_at, val = hit
            if now - stored_at >= eff:
                self._entries.pop(key, None)
                return False, None
            self._entries.move_to_end(key)
            return True, val

    def _store(self, key: Any, value: Any) -> None:
        """Keep ``value`` (the lock held). Entries past the safety TTL go first: no read is
        ever served from one (``get`` drops it), but one under a key nobody asks again (a
        superseded watermark) stayed until ``max_entries`` newer ones pushed it out. The
        door's class tables are ~65 MB a copy and their watermark moves with the door's
        stamp: the live API's main process held ~1.1M of their column-needs dicts (12-15),
        25 copies' worth, ~1.6 GB."""
        now = time.monotonic()
        for old in [k for k, (at, _) in self._entries.items() if now - at >= MAX_SAFETY_TTL_S]:
            del self._entries[old]
        self._entries[key] = (now, value)
        self._entries.move_to_end(key)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def put(self, key: Any, value: Any) -> None:
        with self._lock:
            self._store(key, value)

    def get_or_compute(
        self,
        key: Any,
        compute: Callable[[], Any],
        *,
        ttl_s: float | None = None,
        copy_value: Callable[[Any], Any] | None = None,
        should_cache: Callable[[Any], bool] | None = None,
    ) -> Any:
        eff = self._ttl_s if ttl_s is None else min(max(0.0, float(ttl_s)), MAX_SAFETY_TTL_S)
        while True:
            now = time.monotonic()
            with self._lock:
                if eff > 0.0:
                    hit = self._entries.get(key)
                    if hit is not None:
                        stored_at, val = hit
                        if now - stored_at < eff:
                            self._entries.move_to_end(key)
                            return copy_value(val) if copy_value is not None else val
                        self._entries.pop(key, None)
                flight = self._inflight.get(key)
                if flight is None:
                    flight = _Flight()
                    self._inflight[key] = flight
                    leader = True
                else:
                    leader = False
            if not leader:
                flight.event.wait()
                if flight.error is not None:
                    raise flight.error
                return copy_value(flight.value) if copy_value is not None else flight.value
            try:
                val = compute()
                keep = eff > 0.0 and (should_cache is None or bool(should_cache(val)))
            except BaseException as exc:
                with self._lock:
                    self._inflight.pop(key, None)
                    flight.error = exc
                    flight.event.set()
                raise
            with self._lock:
                self._inflight.pop(key, None)
                if keep:
                    self._store(key, val)
                flight.value = val
                flight.event.set()
            return copy_value(val) if copy_value is not None else val


_ALL_CACHES: list[WatermarkCache] = []
STORE_META_CACHE = WatermarkCache(max_entries=32, ttl_s=DEFAULT_TTL_S)
STORE_META_LARGE_CACHE = WatermarkCache(max_entries=8, ttl_s=DEFAULT_TTL_S)
OBJECTS_AUDIENCE_CACHE = WatermarkCache(max_entries=32, ttl_s=DEFAULT_TTL_S)
OBJECTS_TYPE_AUDIENCE_CACHE = WatermarkCache(max_entries=16, ttl_s=DEFAULT_TTL_S)
AUDIENCE_UNITS_CACHE = WatermarkCache(max_entries=32, ttl_s=DEFAULT_TTL_S)
AUDIENCE_UNITS_FULL_CACHE = WatermarkCache(max_entries=32, ttl_s=DEFAULT_TTL_S)
ACCESS_CLASSES_CACHE = WatermarkCache(max_entries=32, ttl_s=DEFAULT_TTL_S)
COL_CLASSES_CACHE = WatermarkCache(max_entries=32, ttl_s=DEFAULT_TTL_S)

_AUX_LOCK = threading.Lock()
_AU_TRIGGERS: dict[Any, bool] = {}
_AU_LAST: dict[Any, tuple[tuple[Any, ...], Any]] = {}
_AU_FULL_LAST: dict[Any, tuple[tuple[Any, ...], Any]] = {}


def clear_all() -> None:
    """Clear every metadata cache and auxiliary stamp table (for tests)."""
    for cache in _ALL_CACHES:
        cache.clear()
    with _AUX_LOCK:
        _AU_TRIGGERS.clear()
        _AU_LAST.clear()
        _AU_FULL_LAST.clear()


def _after_fork() -> None:
    global _AUX_LOCK
    for cache in _ALL_CACHES:
        cache._reset_after_fork()
    _AUX_LOCK = threading.Lock()
    _AU_TRIGGERS.clear()
    _AU_LAST.clear()
    _AU_FULL_LAST.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


# ------------------------------------------------------------------ DB identity & safe probes

def db_identity(conn: Any) -> tuple[Any, ...] | None:
    """Stable database identity for a real Postgres connection or ``PgCompatConnection``.

    Returns None for SQLite connections and unrecognized test mocks so shared caches
    never leak across scratch databases or mock objects.
    """
    if conn is None:
        return None
    pg = getattr(conn, "_pg", None)
    target = pg if pg is not None else conn
    info = getattr(target, "info", None)
    if info is not None:
        dbname = getattr(info, "dbname", None)
        if isinstance(dbname, str) and dbname:
            return (
                "pg",
                getattr(info, "host", None),
                getattr(info, "port", None),
                dbname,
                getattr(info, "user", None),
            )
        info_dsn = getattr(info, "dsn", None)
        if isinstance(info_dsn, str) and info_dsn:
            return ("pg_dsn", info_dsn)
    if getattr(conn, "postgres", False):
        dsn = getattr(conn, "dsn", None)
        if isinstance(dsn, str) and dsn:
            return ("dsn", dsn)
    return None


def _in_transaction(pg: Any) -> bool:
    info = getattr(pg, "info", None)
    # psycopg pq.TransactionStatus.INTRANS == 2
    return getattr(info, "transaction_status", 0) == 2


def _safe_probe(pg: Any, fn: Callable[[], Any]) -> Any:
    """Run a read-only watermark probe on ``pg`` without aborting an active transaction."""
    in_tx = _in_transaction(pg)
    if in_tx:
        try:
            pg.execute("SAVEPOINT _plx_mc_wm")
        except Exception:  # noqa: BLE001 - fail closed
            return None
        try:
            out = fn()
        except Exception:  # noqa: BLE001 - fail closed, restore outer tx
            try:
                pg.execute("ROLLBACK TO SAVEPOINT _plx_mc_wm")
                pg.execute("RELEASE SAVEPOINT _plx_mc_wm")
            except Exception:  # noqa: BLE001
                pass
            return None
        try:
            pg.execute("RELEASE SAVEPOINT _plx_mc_wm")
        except Exception:  # noqa: BLE001
            pass
        return out
    try:
        return fn()
    except Exception:  # noqa: BLE001 - fail closed
        return None


def _disk_cache_path(prefix: str, key_obj: Any, *, env_disable: str = "PLX_META_DISK_CACHE") -> Path | None:
    if os.environ.get(env_disable, "1").strip() == "0":
        return None
    root = Path(os.environ.get("PLX_META_CACHE_DIR") or tempfile.gettempdir())
    digest = hashlib.sha256(repr(key_obj).encode("utf-8")).hexdigest()[:16]
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return root / f"plx-{prefix}-{uid}-{digest}.json"


def _write_disk_json(path: Path, payload: Mapping[str, Any]) -> None:
    try:
        raw = json.dumps(payload, separators=(",", ":"))
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".plx-mc-", suffix=".tmp", dir=str(path.parent))
        try:
            os.chmod(tmp, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(raw)
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except Exception:  # noqa: BLE001 - disk cache write failure never breaks reads
        pass


# ------------------------------------------------------------------ 1. ontology.store_meta

class LazyStoreMeta(dict):
    """``dict`` of ``store_meta`` keys that lazily loads oversized keys (37 MB
    ``source_condition_unmet``) only when explicitly accessed."""

    __slots__ = ("_loader", "_loaded_large")

    def __init__(
        self,
        base: Mapping[str, str],
        loader: Callable[[str], str | None] | None = None,
    ) -> None:
        super().__init__(base)
        self._loader = loader
        self._loaded_large: set[str] = set()

    def _ensure_large(self, key: Any) -> None:
        if (
            isinstance(key, str)
            and key in LARGE_STORE_META_KEYS
            and self._loader is not None
            and key not in self._loaded_large
            and not super().__contains__(key)
        ):
            self._loaded_large.add(key)
            val = self._loader(key)
            if val is not None:
                super().__setitem__(key, val)

    def __contains__(self, key: object) -> bool:
        self._ensure_large(key)
        return super().__contains__(key)

    def __getitem__(self, key: str) -> str:
        self._ensure_large(key)
        return super().__getitem__(key)

    def get(self, key: str, default: Any = None) -> Any:
        self._ensure_large(key)
        return super().get(key, default)


def load_store_meta(
    conn: Any,
    stamp: tuple[Any, ...],
    *,
    fetch_light: Callable[[], dict[str, str]],
    fetch_key: Callable[[str], str | None],
    fetch_all: Callable[[], dict[str, str]],
) -> dict[str, str]:
    """Load ``store_meta`` on Postgres without transferring 37 MB ``source_condition_unmet``
    unless a caller actually reads that key; coalesced single-flight per ``(db_id, stamp)``."""
    db_id = db_identity(conn)
    if db_id is None:
        return fetch_all()
    key = (db_id, stamp)
    light = STORE_META_CACHE.get_or_compute(key, fetch_light)

    def _load_large(meta_key: str) -> str | None:
        return STORE_META_LARGE_CACHE.get_or_compute(
            (db_id, stamp, meta_key),
            lambda: fetch_key(meta_key),
        )

    return LazyStoreMeta(light, loader=_load_large)


# ------------------------------------------------------------------ 2. ontology.own_issued_documents

def own_issued_watermark(pg: Any, table: str = "ontology.own_issued_documents") -> tuple[int, int | None] | None:
    """Live Postgres watermark ``(count, bit_xor(hashtextextended(object_id, 0)))``.

    Returns None if unreadable or inside a dirty write transaction (fail closed).
    """
    def _probe() -> tuple[int, int | None] | None:
        exists = pg.execute("SELECT to_regclass(%s) IS NOT NULL", (table,)).fetchone()
        if not exists or not exists[0]:
            return (0, None)
        row = pg.execute(
            f"SELECT count(*), bit_xor(hashtextextended(object_id, 0)), "
            f"pg_current_xact_id_if_assigned() IS NULL FROM {table}"
        ).fetchone()
        if not row or not row[2]:
            return None
        cnt = int(row[0])
        xh = None if row[1] is None else int(row[1])
        return (cnt, xh)

    return _safe_probe(pg, _probe)


def read_own_issued_disk(db_id: Any, watermark: tuple[int, int | None]) -> frozenset[str] | None:
    """Read cross-process snapshot ONLY if its stored watermark matches live Postgres."""
    path = _disk_cache_path("own-issued", db_id, env_disable="PLX_OWN_ISSUED_CACHE")
    if path is None:
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("v") != 1:
            return None
        wm = raw.get("wm")
        if not (isinstance(wm, list) and len(wm) == 2 and wm[0] == watermark[0] and wm[1] == watermark[1]):
            return None
        ids = raw.get("ids")
        if not isinstance(ids, list) or len(ids) != watermark[0]:
            return None
        if not all(isinstance(x, str) for x in ids):
            return None
        return frozenset(ids)
    except Exception:  # noqa: BLE001 - corrupt/missing: fall through to Postgres
        return None


def write_own_issued_disk(db_id: Any, watermark: tuple[int, int | None], ids: frozenset[str]) -> None:
    path = _disk_cache_path("own-issued", db_id, env_disable="PLX_OWN_ISSUED_CACHE")
    if path is None:
        return
    _write_disk_json(path, {"v": 1, "wm": [watermark[0], watermark[1]], "ids": sorted(ids)})


def drop_own_issued_disk(db_id: Any = None) -> None:
    if db_id is not None:
        path = _disk_cache_path("own-issued", db_id, env_disable="PLX_OWN_ISSUED_CACHE")
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        return
    root = Path(os.environ.get("PLX_META_CACHE_DIR") or tempfile.gettempdir())
    uid = os.getuid() if hasattr(os, "getuid") else 0
    for p in root.glob(f"plx-own-issued-{uid}-*.json"):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass


# ------------------------------------------------------------------ 3. objects.audience_key

def objects_audience_watermark(
    conn: Any,
    version: Any,
    total_changes: int,
) -> tuple[Any, ...] | None:
    """Live ``<1ms`` indexed watermark over ``ontology.objects`` for ``audience_keys``.

    Checks ``(version, total_changes, max(row_no), min(audience_key), max(audience_key))``
    and ``pg_current_xact_id_if_assigned() IS NULL``. Returns None on any error or dirty tx.
    """
    pg = getattr(conn, "_pg", None)
    if pg is None:
        return None
    lock = getattr(conn, "_lock", None)

    def _run() -> tuple[Any, ...] | None:
        def _probe() -> tuple[Any, ...] | None:
            row = pg.execute(
                "SELECT (SELECT max(row_no) FROM ontology.objects), "
                "(SELECT min(audience_key) FROM ontology.objects), "
                "(SELECT max(audience_key) FROM ontology.objects), "
                "pg_current_xact_id_if_assigned() IS NULL"
            ).fetchone()
            if not row or not row[3]:
                return None
            return (version, total_changes, row[0], row[1], row[2])

        return _safe_probe(pg, _probe)

    if lock is not None:
        with lock:
            return _run()
    return _run()


def load_objects_audience_keys(
    conn: Any,
    version: Any,
    total_changes: int,
    compute: Callable[[], tuple[str, ...]],
) -> tuple[str, ...]:
    """Watermark-keyed, single-flight cache for ``AUDIENCE_KEYS_SQL`` on Postgres."""
    db_id = db_identity(conn)
    if db_id is None:
        return compute()
    wm = objects_audience_watermark(conn, version, total_changes)
    if wm is None:
        return compute()
    key = (db_id, wm)
    hit, val = OBJECTS_AUDIENCE_CACHE.get(key)
    if hit:
        return val

    same = [True]

    def _compute_or_disk() -> tuple[str, ...]:
        disk_path = _disk_cache_path("obj-aud", db_id)
        if disk_path is not None and wm[0] and wm[2] is not None:
            try:
                st = disk_path.stat()
                if time.time() - st.st_mtime < MAX_SAFETY_TTL_S:
                    raw = json.loads(disk_path.read_text(encoding="utf-8"))
                    if (
                        isinstance(raw, dict)
                        and raw.get("v") == 1
                        and raw.get("wm") == list(wm)
                        and isinstance(raw.get("keys"), list)
                        and all(isinstance(x, str) for x in raw["keys"])
                    ):
                        return tuple(raw["keys"])
            except Exception:  # noqa: BLE001 - fall through to Postgres
                pass
        fresh = compute()
        wm_after = objects_audience_watermark(conn, version, total_changes)
        same[0] = (wm_after == wm)
        if same[0] and disk_path is not None and wm[0] and wm[2] is not None:
            _write_disk_json(disk_path, {"v": 1, "wm": list(wm), "keys": list(fresh)})
        return fresh

    return OBJECTS_AUDIENCE_CACHE.get_or_compute(
        key, _compute_or_disk, should_cache=lambda _val: same[0]
    )


def load_objects_type_audience_keys(
    conn: Any,
    version: Any,
    total_changes: int,
    compute: Callable[[], tuple[tuple[str, str], ...]],
) -> tuple[tuple[str, str], ...]:
    """Watermark-keyed, single-flight cache for ``TYPE_AUDIENCE_SQL`` on Postgres."""
    db_id = db_identity(conn)
    if db_id is None:
        return compute()
    wm = objects_audience_watermark(conn, version, total_changes)
    if wm is None:
        return compute()
    return OBJECTS_TYPE_AUDIENCE_CACHE.get_or_compute((db_id, wm), compute)


# ------------------------------------------------------------------ 4. search.audience_units

def _audience_units_has_triggers(pg: Any, db_id: Any) -> bool:
    with _AUX_LOCK:
        known = _AU_TRIGGERS.get(db_id)
    if known is not None:
        return known

    def _probe() -> bool:
        row = pg.execute(
            "SELECT to_regclass('search.write_generation') IS NOT NULL "
            "AND to_regclass('search.audience_units') IS NOT NULL "
            "AND EXISTS ("
            "  SELECT 1 FROM pg_trigger t "
            "  WHERE t.tgrelid = 'search.audience_units'::regclass "
            "    AND NOT t.tgisinternal AND t.tgenabled <> 'D' "
            "    AND t.tgfoid = 'search.bump_write_generation'::regproc"
            ")"
        ).fetchone()
        return bool(row and row[0])

    ok = _safe_probe(pg, _probe)
    if ok is None:
        return False
    if ok:
        with _AUX_LOCK:
            _AU_TRIGGERS[db_id] = True
    return bool(ok)


def _audience_units_generation(pg: Any, generation: int | None) -> int | None:
    """Return live ``search.write_generation`` and verify clean transaction; None fails closed."""
    if generation is not None:
        if not _in_transaction(pg):
            return int(generation)
        clean = _safe_probe(
            pg,
            lambda: bool(pg.execute("SELECT pg_current_xact_id_if_assigned() IS NULL").fetchone()[0]),
        )
        return int(generation) if clean else None

    def _probe() -> int | None:
        row = pg.execute(
            "SELECT last_value, is_called, pg_current_xact_id_if_assigned() IS NULL "
            "FROM search.write_generation"
        ).fetchone()
        if not row or not row[2]:
            return None
        return int(row[0]) if row[1] else 0

    return _safe_probe(pg, _probe)


def _audience_units_digest(
    pg: Any, *, include_label: bool = False
) -> tuple[tuple[Any, ...], int] | None:
    """1-row content digest over ``search.audience_units`` + current ``write_generation``."""
    expr = (
        "audience_key || E'\\x1f' || sharing || E'\\x1f' || coalesce(label, '') "
        "|| E'\\x1f' || array_to_string(people, E'\\x1e')"
        if include_label
        else "audience_key || E'\\x1f' || sharing || E'\\x1f' || array_to_string(people, E'\\x1e')"
    )

    def _probe() -> tuple[tuple[Any, ...], int] | None:
        row = pg.execute(
            f"SELECT count(*), max(updated_at), bit_xor(hashtextextended({expr}, 0)), "
            "(SELECT CASE WHEN is_called THEN last_value ELSE 0 END FROM search.write_generation), "
            "pg_current_xact_id_if_assigned() IS NULL FROM search.audience_units"
        ).fetchone()
        if not row or not row[4]:
            return None
        digest = (int(row[0]), row[1], None if row[2] is None else int(row[2]))
        return digest, int(row[3])

    return _safe_probe(pg, _probe)


def _build_staff_units(rows: list[tuple[Any, ...]]) -> dict[str, Any]:
    from operating.staff_scope import Unit

    return {
        str(key): Unit(
            str(sharing or ""),
            frozenset(
                str(p).strip().lower()
                for p in (people or ())
                if isinstance(p, str) and p.strip()
            ),
        )
        for key, sharing, people in rows
        if isinstance(key, str)
    }


def load_audience_units(
    pg: Any,
    *,
    generation: int | None = None,
) -> dict[str, Any] | None:
    """Watermark-keyed, DB-isolated cache for ``SELECT audience_key, sharing, people FROM search.audience_units``.

    Returns canonical ``dict[str, staff_scope.Unit]``, or None when ``pg`` cannot be safely
    watermark-cached (caller runs live SQL). Preserves the exact returned object identity
    across ``write_generation`` bumps that did not alter ``search.audience_units``.
    """
    db_id = db_identity(pg)
    if db_id is None or not _audience_units_has_triggers(pg, db_id):
        return None
    gen = _audience_units_generation(pg, generation)
    if gen is None:
        return None
    key = (db_id, gen)
    hit, cached = AUDIENCE_UNITS_CACHE.get(key)
    if hit:
        return cached

    def _compute() -> dict[str, Any]:
        with _AUX_LOCK:
            prev = _AU_LAST.get(db_id)
        if prev is not None:
            got_digest = _audience_units_digest(pg, include_label=False)
            if got_digest is not None and prev[0] == got_digest[0] and got_digest[1] == gen:
                return prev[1]
        rows = pg.execute(
            "SELECT audience_key, sharing, people FROM search.audience_units"
        ).fetchall()
        units = _build_staff_units(rows)
        after = _audience_units_digest(pg, include_label=False)
        with _AUX_LOCK:
            cur_prev = _AU_LAST.get(db_id)
            if cur_prev is not None and cur_prev[1] == units:
                units = cur_prev[1]
            if after is not None and after[1] == gen:
                _AU_LAST[db_id] = (after[0], units)
        return units

    return AUDIENCE_UNITS_CACHE.get_or_compute(key, _compute)


def load_audience_units_full(
    pg: Any,
    *,
    build: Callable[[list[tuple[Any, ...]]], dict[str, Any]],
) -> dict[str, Any] | None:
    """Watermark-keyed cache for ``SELECT audience_key, sharing, label, people FROM search.audience_units``.

    Returns a shallow copy dict on hit, or None when uncacheable (fail closed).
    """
    db_id = db_identity(pg)
    if db_id is None or not _audience_units_has_triggers(pg, db_id):
        return None
    gen = _audience_units_generation(pg, None)
    if gen is None:
        return None
    key = (db_id, gen)
    hit, cached = AUDIENCE_UNITS_FULL_CACHE.get(key)
    if hit:
        return dict(cached)

    def _compute() -> dict[str, Any]:
        with _AUX_LOCK:
            prev = _AU_FULL_LAST.get(db_id)
        if prev is not None:
            got_digest = _audience_units_digest(pg, include_label=True)
            if got_digest is not None and prev[0] == got_digest[0] and got_digest[1] == gen:
                return prev[1]
        rows = pg.execute(
            "SELECT audience_key, sharing, label, people FROM search.audience_units"
        ).fetchall()
        units = build(rows)
        after = _audience_units_digest(pg, include_label=True)
        with _AUX_LOCK:
            if after is not None and after[1] == gen:
                _AU_FULL_LAST[db_id] = (after[0], units)
        return units

    return AUDIENCE_UNITS_FULL_CACHE.get_or_compute(key, _compute, copy_value=dict)


# ------------------------------------------------------------------ 5. biz.access_classes & col_classes

def door_classes_watermark(pg: Any, schema: str) -> tuple[Any, ...] | None:
    """Live ``<1ms`` indexed watermark over ``<schema>.access_classes``, ``col_classes``,
    and ``door_state``. Returns None on any error, empty ``door_state``, or dirty tx."""
    if not _SAFE_IDENT.match(schema):
        return None

    def _probe() -> tuple[Any, ...] | None:
        row = pg.execute(
            f"SELECT (SELECT max(id) FROM {schema}.access_classes), "
            f"(SELECT max(id) FROM {schema}.col_classes), "
            f"d.stamp, to_jsonb(d)->>'revoked', to_jsonb(d)->>'excluded_at', "
            f"pg_current_xact_id_if_assigned() IS NULL "
            f"FROM {schema}.door_state d LIMIT 1"
        ).fetchone()
        if not row or not row[5]:
            return None
        return (row[0], row[1], int(row[2]), row[3], row[4])

    return _safe_probe(pg, _probe)


def _fetch_access_classes(pg: Any, schema: str) -> tuple[tuple[int, tuple[str, ...], tuple[str, ...], tuple[str, ...]], ...]:
    rows = pg.execute(
        f"SELECT id, audience_keys, rec_marks, doc_marks FROM {schema}.access_classes "
        "WHERE NOT blocked ORDER BY 1"
    ).fetchall()
    return tuple(
        (int(cid), tuple(aks or ()), tuple(rms or ()), tuple(dms or ()))
        for cid, aks, rms, dms in rows
    )


def _fetch_col_classes(pg: Any, schema: str) -> tuple[tuple[int, dict[str, Any], dict[str, Any]], ...]:
    rows = pg.execute(
        f"SELECT id, marks, needs FROM {schema}.col_classes"
    ).fetchall()
    out: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    for cid, marks, needs in rows:
        m = marks if isinstance(marks, dict) else json.loads(marks)
        n = needs if isinstance(needs, dict) else json.loads(needs or "{}")
        out.append((int(cid), m, n))
    return tuple(out)


def load_door_classes(
    pg: Any,
    schema: str,
) -> tuple[
    tuple[tuple[int, tuple[str, ...], tuple[str, ...], tuple[str, ...]], ...],
    tuple[tuple[int, dict[str, Any], dict[str, Any]], ...],
] | None:
    """Watermark-keyed, DB-isolated, single-flight loader for ``<schema>.access_classes``
    (``WHERE NOT blocked ORDER BY 1``) and ``<schema>.col_classes``.

    Returns None when ``pg`` has no database identity, is in a dirty write transaction,
    or ``<schema>.door_state`` is missing/unreadable (strictly fail-closed).
    """
    db_id = db_identity(pg)
    if db_id is None or not _SAFE_IDENT.match(schema):
        return None
    wm = door_classes_watermark(pg, schema)
    if wm is None:
        return None
    ac_key = (db_id, schema, wm)
    cc_key = (db_id, schema, wm)
    in_tx = _in_transaction(pg)
    verify = None if in_tx else (lambda _val: door_classes_watermark(pg, schema) == wm)
    access_rows = ACCESS_CLASSES_CACHE.get_or_compute(
        ac_key, lambda: _fetch_access_classes(pg, schema), should_cache=verify
    )
    col_rows = COL_CLASSES_CACHE.get_or_compute(
        cc_key, lambda: _fetch_col_classes(pg, schema), should_cache=verify
    )
    return access_rows, col_rows
