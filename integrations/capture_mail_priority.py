"""What a mail run reads first: the scheduling bands of a run's units (:class:`MailPriority`) and
the automated-sender hint (split from ``integrations.capture_mail``, which re-exports every name)."""
from __future__ import annotations

from contextlib import contextmanager
import copy
from datetime import timedelta
import argparse
import fcntl
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import stat
import time
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from . import live_source_grammar as grammar
from .capture_mail_scope import CaptureError, _stamp
from .capture_mail_standing import terminal_reason


# What changed in a held folder whose delta was last read
# over :data:`FRESH_SECONDS` ago; then the first-tier mailboxes' recent mail
# (``recent_days``), the scope's ``priority`` mailboxes first; their older history; every
# other mailbox, recent mail first; the deltas read within the hour; then the
# notification-heavy folders; then the folders with a terminal reason. Every band is still
# read in full. (A delta read again every turn would spend each budget on the same
# complete folders: test_capture_mail SchedulerTests.)
(FRESH_DUE, FIRST_RECENT, FIRST_HISTORY, OTHER_RECENT, OTHER_HISTORY, FRESH, BULK,
 LAST) = range(8)
BAND_NAMES = ("fresh_due", "first_recent", "first_history", "other_recent", "other_history",
              "fresh", "bulk", "terminal")
FRESH_SECONDS = 3600
# A folder is notification-heavy once this many of its current messages are held and one
# sender sends this share of them, or automated senders (``automated_sender``) this share.
BULK_SAMPLE = 200
BULK_TOP_SENDER = 0.8
BULK_AUTOMATED = 0.4
_AUTOMATED = re.compile(r"(?:no-?reply|do-?not-?reply|notification|notify|alert|"
                        r"mailer-daemon|postmaster|automated|bounce)", re.I)


def automated_sender(address: Any) -> bool:
    """Whether an address's local part names an automated sender (no-reply, alerts,
    notifications, bounces): a scheduling hint only, never a filter."""
    return isinstance(address, str) and "@" in address \
        and _AUTOMATED.search(address.rsplit("@", 1)[0]) is not None


class MailPriority:
    """The band of each unit of a run (see :data:`BAND_NAMES`), read from the store at
    the run's start: per folder its held senders and its oldest held message, per mailbox
    when it last received mail. A first-tier mailbox is one the scope's ``priority``
    names, else one whose account is enabled and that is active (mail received in the
    last ``active_days``, or none held yet: never read). ``rank`` orders the mailboxes of
    one band: the scope's ``priority`` mailboxes in its order, then all others together."""

    def __init__(self, store: Any, scope: Any, opened: Mapping[str, Sequence[str]],
                 *, disabled: Iterable[str] = ()) -> None:
        self.store = store
        now = store._clock()
        self.horizon = _stamp(now - timedelta(days=scope.recent_days))
        active_since = _stamp(now - timedelta(days=scope.active_days))
        self._update(store)
        newest: dict[str, str] = {}
        # Per folder the oldest received time held and the last version it covers
        # (``_recent`` then reads only the versions stored after it).
        self.oldest: dict[tuple[str, str], tuple[str | None, int]] = {}
        through = self._through(store)
        for row in store.db.execute("SELECT * FROM priority_folders"):
            key = (row["mailbox_id"], row["folder_id"])
            self.oldest[key] = (row["oldest"], through)
            if row["newest"] and row["newest"] > newest.get(row["mailbox_id"], ""):
                newest[row["mailbox_id"]] = row["newest"]
        senders: dict[tuple[str, str], list[tuple[int, bool]]] = {}
        for row in store.db.execute("SELECT mailbox_id, folder_id, automated, n "
                                    "FROM priority_senders"):
            senders.setdefault((row["mailbox_id"], row["folder_id"]), []).append(
                (row["n"], bool(row["automated"])))
        self.bulk = {key for key, held in senders.items() if self._bulk(held)}
        identities = {m: set() for m in opened}
        for row in store.db.execute("SELECT mailbox_id, upn, identities FROM mailboxes"):
            if row["mailbox_id"] in identities:
                identities[row["mailbox_id"]] |= {row["upn"].lower(), row["mailbox_id"],
                                                  *(str(i).lower() for i in
                                                    json.loads(row["identities"]))}
        named = {}
        for mailbox_id, known in identities.items():
            for position, address in enumerate(scope.priority_mailboxes):
                if address in known:
                    named[mailbox_id] = min(position, named.get(mailbox_id, position))
        off = {str(m).lower() for m in disabled}
        self.first = {m for m in opened if m in named or (
            m not in off and newest.get(m, active_since) >= active_since)}
        # The scope's priority mailboxes in its order; every other mailbox shares one rank,
        # so their folders take turns (every mailbox's newest pages before a second turn).
        self.rank = {m: named.get(m, len(scope.priority_mailboxes)) for m in opened}

    @staticmethod
    def _through(store: Any) -> int:
        row = store.db.execute("SELECT value FROM meta WHERE key='priority_through'"
                               ).fetchone()
        return int(row[0]) if row is not None else 0

    @classmethod
    def _update(cls, store: Any) -> None:
        """Add the versions stored since the last run to the aggregates (one pass over
        those only, by version id), so a run's start costs what was stored since.

        Disjoint mailbox captures may write the store beside each other. The aggregate
        itself is global, so its scan-and-watermark step is one critical section across
        every process of the store; the high watermark is read first, so versions written
        while the scan runs wait for the next pass rather than racing it."""
        lock_path = store.root / "priority-aggregate.lock"
        with open(lock_path, "a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            through = cls._through(store)
            high = store.db.execute("SELECT MAX(version_id) FROM messages").fetchone()[0] or 0
            folders: dict[tuple[str, str], list[str]] = {}
            senders: dict[tuple[str, str, str], list[int]] = {}
            for row in store.db.execute(
                    "SELECT version_id, mailbox_id, folder_id, json_extract(record, "
                    "'$.received_at') AS r, lower(json_extract(record, '$.from')) AS f "
                    "FROM messages WHERE version_id > ? AND version_id <= ? "
                    "ORDER BY version_id", (through, high)):
                key, received = (row["mailbox_id"], row["folder_id"]), row["r"] or ""
                if received:
                    span = folders.setdefault(key, [received, received])
                    span[0], span[1] = min(span[0], received), max(span[1], received)
                sender = row["f"] or ""
                held = senders.setdefault((*key, sha256(sender.encode("utf-8")).hexdigest()),
                                          [0, int(automated_sender(sender))])
                held[0] += 1
            if high == through:
                return
            with store.db:
                store.db.executemany(
                    "INSERT INTO priority_folders VALUES (?,?,?,?) ON CONFLICT (mailbox_id, "
                    "folder_id) DO UPDATE SET oldest=min(coalesce(oldest, excluded.oldest), "
                    "excluded.oldest), newest=max(coalesce(newest, excluded.newest), "
                    "excluded.newest)", [(*k, v[0], v[1]) for k, v in folders.items()])
                store.db.executemany(
                    "INSERT INTO priority_senders VALUES (?,?,?,?,?) ON CONFLICT (mailbox_id, "
                    "folder_id, sender) DO UPDATE SET n=n+excluded.n",
                    [(*k, v[1], v[0]) for k, v in senders.items()])
                store.db.execute("INSERT OR REPLACE INTO meta VALUES ('priority_through', ?)",
                                 (str(high),))

    @staticmethod
    def _bulk(held: Sequence[tuple[int, bool]]) -> bool:
        total = sum(n for n, _automated in held)
        if total < BULK_SAMPLE:
            return False
        automated = sum(n for n, is_automated in held if is_automated)
        return max(n for n, _automated in held) >= BULK_TOP_SENDER * total \
            or automated >= BULK_AUTOMATED * total

    def _recent(self, state: Mapping[str, Any] | None, folder_id: str | None) -> bool:
        """Whether the folder still has mail within ``recent_days`` to read: its windowed
        round is not done, or its history (read newest first) has not passed the horizon."""
        if state is None or not state["delta_url"] or state["next_url"]:
            return True
        if folder_id is None:
            return True
        key = (state["mailbox_id"], folder_id)
        oldest, through = self.oldest.get(key, (None, 0))
        # Only the versions stored since it last looked (the folder index, by version id).
        row = self.store.db.execute(
            "SELECT MIN(json_extract(record, '$.received_at')), MAX(version_id) FROM "
            "messages WHERE mailbox_id=? AND folder_id=? AND version_id > ?",
            (*key, through)).fetchone()
        if row[1] is not None:
            found = row[0]
            oldest = found if oldest is None or (found is not None and found < oldest) \
                else oldest
            self.oldest[key] = (oldest, row[1])
        return oldest is None or oldest > self.horizon

    def _delta_due(self, state: Mapping[str, Any] | None) -> bool:
        """Whether a held folder's delta is due: its round is current (a deltaLink, no
        frontier) and it was last read over :data:`FRESH_SECONDS` ago. Whatever its
        senders or status: a notification-heavy folder's new mail is read with every
        other folder's, and so is a folder still incomplete only for what lies behind its
        deltaLink (``history`` all backfilling its older mail, attachments deferred),
        else the history bands (millions of messages while ``history`` all backfills)
        starve its new mail for days (2026-11-02: 156 backfilling folders unread since
        30 Oct). A visit reads the delta before anything else; reaching its deltaLink
        stamps ``last_complete_at`` even when the backfill then runs on, so the later of
        the two stamps is when its new mail was last read."""
        if state is None or not state["delta_url"] or state["next_url"]:
            return False
        if state["status"] != "complete" and terminal_reason(state["reason"]):
            return False
        due = _stamp(self.store._clock() - timedelta(seconds=FRESH_SECONDS))
        return max(state["last_run_at"] or "", state["last_complete_at"] or "") < due

    def key(self, unit: tuple[str, str]) -> tuple[int, int]:
        """(band, mailbox rank) of a unit as its folder stands now."""
        mailbox_id, _folder = unit
        state = self.store.folder_state(*unit)
        rank = self.rank.get(mailbox_id, len(self.rank))
        if state is not None and terminal_reason(state["reason"]) \
                and state["status"] != "complete":
            return LAST, rank
        folder_id = state["folder_id"] if state is not None else None
        complete = state is not None and state["status"] == "complete"
        if self._delta_due(state):
            return FRESH_DUE, rank
        if (mailbox_id, folder_id) in self.bulk:
            return BULK, rank
        if complete:
            return FRESH, rank
        first = mailbox_id in self.first
        if self._recent(state, folder_id):
            return (FIRST_RECENT if first else OTHER_RECENT), rank
        return (FIRST_HISTORY if first else OTHER_HISTORY), rank


DEFAULT_HOT_FOLDER_DAYS = 7
HOT_WELL_KNOWN_FOLDERS = frozenset({"inbox", "sentitems"})


def validate_cold_folder_args(cold_interval: Any, cold_per_mailbox: Any,
                              hot_days: Any) -> tuple[float | None, int | None, int]:
    """Validate optional cold-folder cadence settings for fast priority mail passes."""
    if cold_interval is not None and (
            isinstance(cold_interval, bool) or not isinstance(cold_interval, (int, float))
            or not cold_interval > 0 or cold_interval == float("inf")):
        raise CaptureError("cold_folder_interval_invalid")
    if cold_per_mailbox is not None and (
            isinstance(cold_per_mailbox, bool) or not isinstance(cold_per_mailbox, int)
            or cold_per_mailbox < 1):
        raise CaptureError("cold_folders_per_mailbox_invalid")
    if isinstance(hot_days, bool) or not isinstance(hot_days, int) or hot_days < 1:
        raise CaptureError("hot_folder_days_invalid")
    return (None if cold_interval is None else float(cold_interval),
            cold_per_mailbox, hot_days)


def partition_cold_folders(
        store: Any, units: Sequence[tuple[str, str]], *,
        cold_interval_seconds: float, hot_days: int = DEFAULT_HOT_FOLDER_DAYS,
        cold_per_mailbox: int | None = None
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Split a fast priority pass's folder units into ``(active, deferred)``.

    Every well-known active folder (``inbox``, ``sentitems``), every incomplete or
    uninitialized folder, and every folder with mail received in the last ``hot_days``
    days stays ``active`` on every pass. Quiet historical/archive folders whose last
    complete delta check is younger than ``cold_interval_seconds`` are deferred without
    updating their ``last_run_at``. Due cold folders are sorted oldest-checked-first per
    mailbox and capped at ``cold_per_mailbox`` per pass when set, so mailboxes with
    hundreds of archive folders still rotate through every folder periodically without
    stalling minute-scale priority passes."""
    MailPriority._update(store)
    now = store._clock()
    hot_since = _stamp(now - timedelta(days=hot_days))
    cold_cutoff = _stamp(now - timedelta(seconds=cold_interval_seconds))
    newest_by_folder: dict[tuple[str, str], str] = {}
    for row in store.db.execute("SELECT mailbox_id, folder_id, newest FROM priority_folders"):
        if row["newest"]:
            newest_by_folder[(row["mailbox_id"], row["folder_id"])] = row["newest"]
    active: list[tuple[str, str]] = []
    deferred: list[tuple[str, str]] = []
    due_cold: dict[str, list[tuple[str, tuple[str, str]]]] = {}
    for unit in units:
        mailbox_id, folder_key = unit
        state = store.folder_state(mailbox_id, folder_key)
        if (folder_key.lower() in HOT_WELL_KNOWN_FOLDERS or state is None
                or state["status"] != "complete" or not state["delta_url"]
                or state["next_url"]):
            active.append(unit)
            continue
        newest = newest_by_folder.get((mailbox_id, state["folder_id"]))
        if newest is not None and newest >= hot_since:
            active.append(unit)
            continue
        last_checked = max(state["last_run_at"] or "", state["last_complete_at"] or "")
        if last_checked >= cold_cutoff:
            deferred.append(unit)
        else:
            due_cold.setdefault(mailbox_id, []).append((last_checked, unit))
    for entries in due_cold.values():
        entries.sort(key=lambda item: item[0])
        take = len(entries) if cold_per_mailbox is None else cold_per_mailbox
        active.extend(unit for _, unit in entries[:take])
        deferred.extend(unit for _, unit in entries[take:])
    return active, deferred


def cold_deferred_result(folder_key: str,
                         counts_factory: Callable[[], dict[str, int]]) -> dict[str, Any]:
    """Synthetic complete outcome for a quiet cold folder deferred within its cadence."""
    label = folder_key if folder_key in grammar.WELL_KNOWN_MAIL_FOLDERS else "configured_id"
    return {"folder": label, "status": "complete", "complete": True,
            "reason": None, "round": "delta", "resumed_from": "delta_url",
            "cursor": "delta", "cold_deferred": True, "counts": counts_factory()}


def add_priority_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Priority fast-pass CLI options (cold-folder cadence and read-back skip)."""
    parser.add_argument("--cold-folder-interval-seconds", type=float, default=None,
                        help="defer quiet archive folders checked within this many seconds")
    parser.add_argument("--cold-folders-per-mailbox", type=int, default=None,
                        help="at most this many due cold folders per mailbox per fast pass")
    parser.add_argument("--hot-folder-days", type=int, default=DEFAULT_HOT_FOLDER_DAYS,
                        help="folders with mail newer than this many days poll every pass")
    parser.add_argument("--skip-read-back", action="store_true",
                        help="skip the post-run store read-back (for minute-scale host passes)")


# ------------------------------------------------------------------ people prep Graph cache
# ``prepare_people()`` reads ``/users``, ``/groups``, and ``/groups/{id}/members`` for every
# mail-enabled group (~97 Graph requests / ~92 s) on every ``--runs 1`` subprocess.
# Caching those raw complete Graph ``get_pages`` responses for 15 minutes (well inside
# ``people_exclusion.GROUPS_TTL`` = 1 h) lets ``people_exclusion.py`` run 100% of its own
# fail-closed bind/group evaluation locally in <1 s while refreshing every 15 minutes or on
# any exclusion-config change. Any corrupt, expired, incomplete, or mismatched cache entry
# falls straight through to live Graph (strictly fail-closed).
PEOPLE_PREP_CACHE_FILE = "people_prep_cache.json"
PEOPLE_PREP_CACHE_SCHEMA = "plx-people-prep-cache/v1"
PEOPLE_PREP_CACHE_TTL_SECONDS = 900.0
_PEOPLE_PREP_MAX_SKEW_SECONDS = 60.0
_PEOPLE_PREP_ENV_KEYS = (
    "PLX_EXCLUDED_PEOPLE_OIDS",
    "PLX_EXCLUDED_PEOPLE_FILE",
    "PLX_EXCLUDED_PEOPLE_CLEAR",
    "PLX_EXCLUSION_ENV_FILE",
    "MICROSOFT_GRAPH_TENANT_ID",
    "GRAPH_TENANT_ID",
)


def people_prep_config_digest(people: Any, environ: Mapping[str, str] | None = None) -> str | None:
    """Opaque SHA-256 digest of the active people-exclusion config and OID set.
    Returns ``None`` when the guard has no usable excluded OID set (fail-closed: never cache)."""
    raw_ids = getattr(people, "_ids", None)
    if not isinstance(raw_ids, (set, frozenset)) or not raw_ids:
        return None
    ids = sorted(str(x).strip().lower() for x in raw_ids if isinstance(x, str) and x.strip())
    if not ids:
        return None
    env = os.environ if environ is None else environ
    env_part = {k: str(env.get(k, "")) for k in _PEOPLE_PREP_ENV_KEYS}
    file_meta: dict[str, Any] | None = None
    excl_file = env_part.get("PLX_EXCLUDED_PEOPLE_FILE")
    if excl_file:
        try:
            st = os.stat(Path(excl_file).expanduser())
            file_meta = {"mtime_ns": st.st_mtime_ns, "size": st.st_size}
        except OSError:
            return None
    payload = {"schema": PEOPLE_PREP_CACHE_SCHEMA, "ids": ids, "env": env_part, "file": file_meta}
    return sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _load_people_prep_cache(path: Path, digest: str, ttl_seconds: float,
                            now: float) -> dict[str, dict[str, Any]] | None:
    """Read and validate the cached Graph pages; return ``None`` on any error or expiry."""
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode):
            return None
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(doc, Mapping):
        return None
    if doc.get("schema") != PEOPLE_PREP_CACHE_SCHEMA or doc.get("config_digest") != digest:
        return None
    fetched_at = doc.get("fetched_at")
    if isinstance(fetched_at, bool) or not isinstance(fetched_at, (int, float)) \
            or not math.isfinite(fetched_at):
        return None
    age = now - float(fetched_at)
    if age < -_PEOPLE_PREP_MAX_SKEW_SECONDS or age >= ttl_seconds:
        return None
    pages = doc.get("pages")
    if not isinstance(pages, Mapping) or not pages:
        return None
    validated: dict[str, dict[str, Any]] = {}
    for key, entry in pages.items():
        if not isinstance(key, str) or not isinstance(entry, Mapping):
            return None
        items = entry.get("items")
        comp = entry.get("completeness")
        if not isinstance(items, list) or not isinstance(comp, Mapping) \
                or comp.get("complete") is not True:
            return None
        validated[key] = {"items": items, "completeness": dict(comp)}
    return validated


def _save_people_prep_cache(path: Path, digest: str, now: float,
                            pages: Mapping[str, Mapping[str, Any]]) -> None:
    """Atomically write the validated Graph page cache (mode 0600); best-effort only."""
    body = json.dumps(
        {"schema": PEOPLE_PREP_CACHE_SCHEMA, "config_digest": digest,
         "fetched_at": float(now), "pages": dict(pages)},
        separators=(",", ":"),
    ).encode("utf-8")
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, body)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


class _CachedPrepApi:
    """Read-through cache wrapper around Graph ``api.get_pages`` during ``prepare_people()``."""

    def __init__(self, real: Any, cached: Mapping[str, Mapping[str, Any]] | None) -> None:
        self._real = real
        self._cached = dict(cached) if cached else {}
        self.recorded: dict[str, dict[str, Any]] = {}
        self.live_calls = 0
        self.cache_hits = 0
        self.had_incomplete = False

    def get_pages(self, url: str, *args: Any, **kwargs: Any) -> tuple[list[Any], dict[str, Any]]:
        key = json.dumps([str(url), list(args), sorted((k, v) for k, v in kwargs.items())],
                         separators=(",", ":"), default=str)
        hit = self._cached.get(key)
        if hit is not None:
            self.cache_hits += 1
            return copy.deepcopy(hit["items"]), copy.deepcopy(hit["completeness"])
        self.live_calls += 1
        items, completeness = self._real.get_pages(url, *args, **kwargs)
        if isinstance(items, list) and isinstance(completeness, Mapping) \
                and completeness.get("complete") is True:
            self.recorded[key] = {"items": items, "completeness": dict(completeness)}
        else:
            self.had_incomplete = True
        return items, completeness

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


@contextmanager
def people_prep_cache_context(
    reader: Any,
    store_root: Path | None,
    *,
    ttl_seconds: float = 0.0,
    environ: Mapping[str, str] | None = None,
    wall_clock: Callable[[], float] = time.time,
) -> Iterator[None]:
    """Wrap ``reader._api`` with a read-through TTL cache during ``prepare_people()``.
    Strictly fail-closed: any cache read/parse error, expiry, config change, or incomplete
    Graph response falls through to live Graph and never writes partial state."""
    if not ttl_seconds or ttl_seconds <= 0 or store_root is None:
        yield
        return
    target = reader
    while hasattr(target, "_reader"):
        target = getattr(target, "_reader")
    api = getattr(target, "_api", None)
    people = getattr(target, "people", None)
    if api is None or not callable(getattr(api, "get_pages", None)) or people is None:
        yield
        return
    digest = people_prep_config_digest(people, environ)
    if digest is None:
        yield
        return
    cache_path = Path(store_root) / PEOPLE_PREP_CACHE_FILE
    now = wall_clock()
    cached = _load_people_prep_cache(cache_path, digest, ttl_seconds, now)
    wrapper = _CachedPrepApi(api, cached)
    target._api = wrapper
    try:
        yield
    finally:
        target._api = api
        if (wrapper.live_calls > 0 and wrapper.recorded and not wrapper.had_incomplete
                and getattr(people, "bound", False) and getattr(people, "groups_listed", False)):
            merged = dict(cached or {})
            merged.update(wrapper.recorded)
            _save_people_prep_cache(cache_path, digest, wall_clock(), merged)


# ---------------------------------------------------------------- fast-pass repair cadence
# ``store.degraded()`` scans every current message of a folder under the global store lock
# (~11 s on a 100k-message inbox). On minute-scale priority passes (``skip_coverage``),
# run it on a 30-minute per-folder cadence instead of every 60 s pass; ``mail_backlog``
# handles OCR and deferred attachments off the hot path.
FAST_REPAIR_INTERVAL_SECONDS = 1800.0
_FAST_REPAIR_KEY_PREFIX = "fast_repair_at:"


def fast_repair_due(store: Any, mailbox_id: str, folder_id: str, *,
                    interval_seconds: float = FAST_REPAIR_INTERVAL_SECONDS) -> bool:
    """True when ``(mailbox_id, folder_id)`` is due for its periodic degraded-message scan."""
    raw = getattr(store, "_store", store)
    key = f"{_FAST_REPAIR_KEY_PREFIX}{mailbox_id}:{folder_id}"
    with raw.lock:
        row = raw.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if row is None or not row[0]:
        return True
    cutoff = _stamp(raw._clock() - timedelta(seconds=interval_seconds))
    return str(row[0]) < cutoff


def mark_fast_repair(store: Any, mailbox_id: str, folder_id: str) -> None:
    """Stamp ``(mailbox_id, folder_id)`` as having completed its periodic degraded scan."""
    raw = getattr(store, "_store", store)
    key = f"{_FAST_REPAIR_KEY_PREFIX}{mailbox_id}:{folder_id}"
    with raw.lock, raw.db:
        raw.db.execute(
            "INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, raw.now()))
