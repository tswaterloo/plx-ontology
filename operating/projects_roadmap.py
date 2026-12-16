"""Projects: what people work on, read from where it lives, with the Workbench's own layer on top.

Rows come from three places, and none is invented here:

1. Mission Control projects and Planner plans (``operating.project_sources``), read through the
   reader's own page door: progress, blockers and this week's movement are counted from their
   tasks, and every row opens in its system.
2. A person's own Workbench items (created on the page): a title, people and notes they typed.
   They carry no progress measure (nothing counts their work), and say so.
3. The overlay this module stores (``<state_dir>/projects/roadmap.sqlite``) on any of those:
   who has the ball (a person from the staff directory, never a team label), the handoff log,
   comments, emails linked to the project, and the Assist job the project was handed to.
   An overlay never changes a system's numbers, and it is shown only while the reader's own
   door still returns the project it sits on.

The Assist job behind a lease is read back from ``assist.job_log`` on every list (its status:
queued, running, finished, failed, stopped), and only its own person gets a link into it.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.parse import quote

from operating import project_sources as ps
from operating.file_modes import keep_shared, make_absent

log = logging.getLogger("operating.projects_roadmap")

SCOPES: tuple[str, ...] = ("company", "cross_team", "team_pool", "personal")
STAGES: tuple[str, ...] = ("scoping", "active", "waiting", "blocked", "ready_to_ship", "done")
PRIORITIES: tuple[str, ...] = ("high", "normal", "low")
CURRENCIES: tuple[str, ...] = ("USD", "CAD")
POOL_STATUSES: tuple[str, ...] = ("unclaimed", "claimed")
SOURCES: tuple[str, ...] = ("mc", "planner", "user")
# An Assist job's states (``operating.assist_job.fold``), and "missing" when the job is not found.
LEASE_STATUSES: tuple[str, ...] = ("none", "queued", "running", "stopping", "stopped", "finished",
                                   "failed", "missing")
# Fields a Mission Control or Planner project keeps in its own system; the Workbench never edits them.
# A reader's MC/Planner read is reused this long (a list then its drawer read once); the door's own
# refresh (``operating.ontology_tools_sql.DOOR_MAX_AGE_SECONDS``) bounds what a revoked grant still sees.
SOURCE_CACHE_SECONDS = 30.0
SOURCE_OWNED = frozenset({"title", "scope", "stage", "due_date", "value_usd", "value_cad", "progress_pct"})

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    scope TEXT NOT NULL,
    stage TEXT NOT NULL,
    priority TEXT NOT NULL DEFAULT 'normal',
    owner TEXT NOT NULL DEFAULT '',
    owner_key TEXT NOT NULL DEFAULT '',
    collaborators_json TEXT NOT NULL DEFAULT '[]',
    ball_in_court TEXT NOT NULL DEFAULT '',
    waiting_on TEXT NOT NULL DEFAULT '',
    waiting_days INTEGER NOT NULL DEFAULT 0,
    progress_pct INTEGER NOT NULL DEFAULT 0,
    value_usd REAL,
    value_cad REAL,
    due_date TEXT,
    linked_records_json TEXT NOT NULL DEFAULT '[]',
    notes TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'user',
    agent_lease_json TEXT NOT NULL DEFAULT '{}',
    handoff_log_json TEXT NOT NULL DEFAULT '[]',
    negotiation_json TEXT NOT NULL DEFAULT '{}',
    workspace TEXT NOT NULL DEFAULT 'general',
    pool_status TEXT NOT NULL DEFAULT 'claimed',
    comments_json TEXT NOT NULL DEFAULT '[]',
    ball_key TEXT NOT NULL DEFAULT '',
    ball_seen_at TEXT NOT NULL DEFAULT '',
    threads_json TEXT NOT NULL DEFAULT '[]',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_projects_scope_updated ON projects (scope, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_projects_owner_key ON projects (owner_key);
CREATE INDEX IF NOT EXISTS idx_projects_source ON projects (source);
"""
_ADDED_COLUMNS = (
    ("handoff_log_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("negotiation_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("workspace", "TEXT NOT NULL DEFAULT 'general'"),
    ("pool_status", "TEXT NOT NULL DEFAULT 'claimed'"),
    ("comments_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("ball_key", "TEXT NOT NULL DEFAULT ''"),
    ("ball_seen_at", "TEXT NOT NULL DEFAULT ''"),
    ("threads_json", "TEXT NOT NULL DEFAULT '[]'"),
)
_OVERLAY_SOURCES = frozenset({"overlay", "ontology"})   # "ontology": overlays written before 12-02


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _clean_text(value: Any, max_len: int = 240) -> str:
    if value is None:
        return ""
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text[:max_len]


def _clean_list(values: Sequence[Any] | None, max_len: int = 120) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in values or ():
        item = _clean_text(raw, max_len=max_len)
        if item and item.casefold() not in seen:
            seen.add(item.casefold())
            out.append(item)
    return out


def _clean_linked_records(records: Sequence[Mapping[str, Any]] | None) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in records or ():
        if not isinstance(raw, Mapping):
            continue
        handle = _clean_text(raw.get("handle"), 240)
        object_type = _clean_text(raw.get("object_type") or raw.get("type"), 80)
        object_id = _clean_text(raw.get("object_id"), 180)
        label = _clean_text(raw.get("label"), 140)
        open_url = _clean_text(raw.get("open_url"), 280)
        if not open_url:
            if object_type and object_id:
                open_url = f"/object/{quote(object_type, safe='')}/{quote(object_id, safe='')}"
            elif handle:
                open_url = f"/source?handle={quote(handle, safe='')}"
        key = handle or f"{object_type}:{object_id}" or label
        if not key or key in seen:
            continue
        seen.add(key)
        out.append({"handle": handle, "object_type": object_type, "object_id": object_id,
                    "label": label or object_id or handle, "system": _clean_text(raw.get("system"), 60),
                    "open_url": open_url})
    return out


def _clean_handoff_log(entries: Sequence[Mapping[str, Any]] | None) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for raw in entries or ():
        if not isinstance(raw, Mapping):
            continue
        to_owner = _clean_text(raw.get("to_owner"), 120)
        if not to_owner:
            continue
        out.append({"at": _clean_text(raw.get("at"), 64) or _utc_now(),
                    "actor": _clean_text(raw.get("actor"), 120) or "Team member",
                    "from_owner": _clean_text(raw.get("from_owner"), 120), "to_owner": to_owner,
                    "note": _clean_text(raw.get("note"), 400)})
    return out


def _coerce_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num < 0 or num != num:
        return None
    return round(num, 2)


def _iso_day(value: Any) -> Optional[str]:
    text = _clean_text(value, 32)
    return text[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", text) else None  # guard-ok: an ISO date's day part, not a cut


def _clean_negotiation(raw: Mapping[str, Any] | None) -> Optional[dict[str, Any]]:
    if not isinstance(raw, Mapping) or not raw:
        return None
    counterparty = _clean_text(raw.get("counterparty"), 160)
    last_offer = _coerce_float(raw.get("last_offer"))
    target_value = _coerce_float(raw.get("target_value"))
    cur = str(raw.get("currency") or "").strip().upper()
    expires_at = _iso_day(raw.get("expires_at"))
    if not counterparty and last_offer is None and target_value is None and expires_at is None:
        return None
    return {"counterparty": counterparty, "last_offer": last_offer, "target_value": target_value,
            "currency": cur if cur in CURRENCIES else None, "expires_at": expires_at}


def _clean_comments(entries: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for raw in entries or ():
        if not isinstance(raw, Mapping):
            continue
        body = _clean_text(raw.get("body"), 800)
        if not body:
            continue
        out.append({"id": _clean_text(raw.get("id"), 64) or f"cmt-{secrets.token_hex(4)}",
                    "at": _clean_text(raw.get("at"), 64) or _utc_now(),
                    "author": _clean_text(raw.get("author"), 120) or "Team member",
                    "body": body, "mentions": _clean_list(raw.get("mentions"), max_len=80)})
    return out


def _clean_threads(entries: Sequence[Mapping[str, Any]] | None) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in entries or ():
        if not isinstance(raw, Mapping):
            continue
        handle = _clean_text(raw.get("handle"), 400)
        if not handle or handle in seen:
            continue
        seen.add(handle)
        out.append({"handle": handle, "subject": _clean_text(raw.get("subject"), 240),
                    "added_by": _clean_text(raw.get("added_by"), 120),
                    "added_by_key": _clean_text(raw.get("added_by_key"), 400),
                    "at": _clean_text(raw.get("at"), 64) or _utc_now()})
    return out


def _clean_lease(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    data = dict(raw or {})
    job_id = _clean_text(data.get("job_id") or data.get("mc_task_id"), 80) or None
    return {"job_id": job_id, "objective": _clean_text(data.get("objective"), 400),
            "by": _clean_text(data.get("by"), 120), "by_key": _clean_text(data.get("by_key"), 400),
            "at": _clean_text(data.get("at") or data.get("updated_at"), 64) or None}


def _reader_identity(reader: Any) -> tuple[str, str]:
    """``(reader_key, display_label)`` for an authenticated reader."""
    key = str(getattr(reader, "key", "") or "").strip()
    name = _clean_text(getattr(reader, "display_name", "") or getattr(reader, "email", "") or "Team member", 120)
    return key, name


def context_prompt(item: Mapping[str, Any], objective: str = "") -> str:
    """The job text an Assist job gets for a project: what the project is, where it stands
    (its measured progress and blockers), and the person's objective. No role is picked."""
    parts = [f"Project: {item.get('title') or 'Project'}"]
    source = item.get("source")
    if source in ("mc", "planner"):
        parts.append(f"It lives in {'Mission Control' if source == 'mc' else 'Planner'}"
                     + (f" ({item['open_url']})" if item.get("open_url") else "") + ".")
    measure = item.get("measure") or {}
    if measure.get("total"):
        parts.append(f"{measure['done']} of {measure['total']} tasks done, {measure['open']} open.")
    for b in item.get("blockers") or ():
        parts.append(f"Blocker: {b['label']}.")
    if item.get("ball_in_court"):
        parts.append(f"Ball with {item['ball_in_court']}.")
    for t in item.get("threads") or ():
        if t.get("handle") and t.get("mine"):   # only the emails this reader linked go into their job
            parts.append(f"Linked email: {t['handle']}")
    goal = objective.strip() or "Read where this project stands and prepare the next step for the person who has the ball."
    parts.append(f"Job: {goal}")
    return " ".join(parts)


SourceReader = Callable[[Any, Any], tuple[Optional[ps.SourceRows], Optional[str]]]
JobStates = Callable[[Any, Sequence[str]], dict[str, dict[str, Any]]]


@dataclass
class _ConnBox:
    conn: sqlite3.Connection
    lock: threading.RLock


class ProjectsRoadmapStore:
    """The overlay store plus the merge of MC, Planner and a person's own items."""

    def __init__(self, db_path: Optional[Path] = None, *, source_reader: Optional[SourceReader] = None,
                 job_states: Optional[JobStates] = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else None
        self._source_reader = source_reader
        self._job_states = job_states
        self._cache: dict[tuple[str, Optional[str]], tuple[float, Any]] = {}
        self._cache_lock = threading.Lock()
        self._flights: dict[Any, threading.Lock] = {}
        self._box = self._open()

    @classmethod
    def for_state_dir(cls, state_dir: Optional[Path], **kw: Any) -> "ProjectsRoadmapStore":
        if state_dir is None:
            return cls(None, **kw)
        return cls(Path(state_dir) / "projects" / "roadmap.sqlite", **kw)

    def _open(self) -> _ConnBox:
        if self.db_path is not None:
            parent = self.db_path.parent
            parent.mkdir(parents=True, exist_ok=True)
            keep_shared(parent, 0o700)
            make_absent(self.db_path, 0o600)
            keep_shared(self.db_path, 0o600)
            conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=5.0)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            for suffix in ("-wal", "-shm"):
                sidecar = Path(f"{self.db_path}{suffix}")
                if sidecar.exists():
                    keep_shared(sidecar, 0o600)
        else:
            conn = sqlite3.connect(":memory:", check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.executescript(_SCHEMA_SQL)
        have = {str(r[1]) for r in conn.execute("PRAGMA table_info(projects)").fetchall()}
        for col, decl in _ADDED_COLUMNS:
            if col not in have:
                conn.execute(f"ALTER TABLE projects ADD COLUMN {col} {decl}")
        conn.commit()
        return _ConnBox(conn=conn, lock=threading.RLock())

    def close(self) -> None:
        with self._box.lock:
            self._box.conn.close()

    # ------------------------------------------------------------------ reading
    def _sources(self, backend: Any, reader: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]],
                                                           dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
        """``(items, parts, tasks by item id, staff rows)`` from MC and Planner for this reader."""
        read = self._source_reader or ps.read_rows
        if (self._source_reader is None and getattr(backend, "doors", None) is None
                and getattr(backend, "agent_ask", None) is None):
            parts = [{"source": s, "status": "off", "note": "Mission Control and Planner are not connected here.",
                      "projects": 0, "tasks": 0, "unplaced_tasks": 0} for s in ("mc", "planner")]
            return [], parts, {}, []
        key = (str(getattr(reader, "key", "") or ""), _access_mark(backend, reader))
        # One read per reader at a time: the page asks for the list and the people together, and
        # the second waits for the first's answer instead of reading every task row again.
        with self._cache_lock:
            flight = self._flights.setdefault(key, threading.Lock())
        with flight:
            return self._read_sources(backend, reader, key, read)

    def _read_sources(self, backend: Any, reader: Any, key: Any, read: Any) -> tuple[
            list[dict[str, Any]], list[dict[str, Any]], dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
        with self._cache_lock:
            kept = self._cache.get(key)
        if kept is not None and time.monotonic() - kept[0] < SOURCE_CACHE_SECONDS:
            items, parts, tasks_by, staff = kept[1]
            return copy.deepcopy(items), copy.deepcopy(parts), tasks_by, staff
        rows, why = read(backend, reader)
        if rows is None:
            note = "Mission Control and Planner could not be read just now; only Workbench items are shown."
            log.warning("projects: sources unread for reader: %s", why)
            parts = [{"source": s, "status": "failed", "note": note, "projects": 0, "tasks": 0,
                      "unplaced_tasks": 0} for s in ("mc", "planner")]
            return [], parts, {}, []
        items, built_parts, tasks_by = ps.build_items(rows)
        parts = [p.as_dict() for p in built_parts]
        staff = list(rows.staff)
        with self._cache_lock:
            now = time.monotonic()
            self._cache = {k: v for k, v in self._cache.items() if now - v[0] < SOURCE_CACHE_SECONDS}
            self._cache[key] = (now, (copy.deepcopy(items), copy.deepcopy(parts), tasks_by, staff))
        return items, parts, tasks_by, staff

    def _row(self, row: sqlite3.Row) -> dict[str, Any]:
        def j(col: str, default: Any) -> Any:
            try:
                return json.loads(row[col] or json.dumps(default))
            except (ValueError, KeyError, IndexError):
                return default
        return {
            "id": str(row["id"]), "title": str(row["title"]), "scope": str(row["scope"]),
            "stage": str(row["stage"]), "priority": str(row["priority"]), "owner": str(row["owner"] or ""),
            "owner_key": str(row["owner_key"] or ""), "collaborators": _clean_list(j("collaborators_json", [])),
            "ball_in_court": str(row["ball_in_court"] or ""), "ball_key": str(row["ball_key"] or ""),
            "ball_seen_at": str(row["ball_seen_at"] or ""), "waiting_on": str(row["waiting_on"] or ""),
            "value_usd": _coerce_float(row["value_usd"]), "value_cad": _coerce_float(row["value_cad"]),
            "due_date": _iso_day(row["due_date"]), "linked_records": _clean_linked_records(j("linked_records_json", [])),
            "notes": str(row["notes"] or ""), "source": str(row["source"] or "user"),
            "agent_lease": _clean_lease(j("agent_lease_json", {})),
            "handoff_log": _clean_handoff_log(j("handoff_log_json", [])),
            "negotiation": _clean_negotiation(j("negotiation_json", {})),
            "pool_status": str(row["pool_status"] or "claimed"), "comments": _clean_comments(j("comments_json", [])),
            "threads": _clean_threads(j("threads_json", [])), "created_by": str(row["created_by"] or ""),
            "updated_at": str(row["updated_at"] or ""),
        }

    def _user_item(self, row: Mapping[str, Any]) -> dict[str, Any]:
        """A person's own Workbench item as served: it has no counted measure."""
        item = {k: v for k, v in row.items() if k not in ("owner_key", "created_by")}
        item["_created_by"] = row["created_by"]
        item.update({
            "source": "user", "progress_pct": None, "measure": None, "blockers": [], "last_activity": row["updated_at"],
            "open_url": None, "open_label": "", "health": None,
            "measure_note": "A Workbench item: nothing counts its work, so it has no progress measure.",
            "_people_emails": [row["ball_key"]] if row.get("ball_key") else [],
        })
        if item["stage"] not in STAGES:
            item["stage"] = "active"
        if item["scope"] not in SCOPES:
            item["scope"] = "cross_team"
        if item["priority"] not in PRIORITIES:
            item["priority"] = "normal"
        return item

    def _apply_overlay(self, item: dict[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
        """The Workbench's layer on a system's project: never its numbers, title or stage."""
        merged = dict(item)
        for key in ("handoff_log", "comments", "threads", "agent_lease", "linked_records", "pool_status", "priority"):
            merged[key] = overlay[key]
        if overlay.get("ball_key"):
            merged["ball_in_court"] = overlay["ball_in_court"]
            merged["ball_key"] = overlay["ball_key"]
            merged["ball_seen_at"] = overlay.get("ball_seen_at") or ""
            merged["_people_emails"] = sorted(set(item.get("_people_emails") or ()) | {overlay["ball_key"]})
            merged["collaborators"] = _clean_list([*item.get("collaborators", ()), overlay["ball_in_court"]])
        if overlay.get("notes"):
            merged["workbench_notes"] = overlay["notes"]
        return merged

    def _visible(self, backend: Any, reader: Any) -> dict[str, Any]:
        """Everything this reader may see, merged, with the parts and each project's tasks."""
        reader_key, _ = _reader_identity(reader)
        me = ps.reader_email(reader)
        items, parts, tasks_by, staff = self._sources(backend, reader)
        by_id = {i["id"]: i for i in items}
        with self._box.lock:
            rows = [self._row(r) for r in self._box.conn.execute("SELECT * FROM projects ORDER BY updated_at DESC")]
        user_items: list[dict[str, Any]] = []
        for row in rows:
            if row["source"] in _OVERLAY_SOURCES:
                if row["id"] in by_id:   # only while this reader's own door returns the project
                    by_id[row["id"]] = self._apply_overlay(by_id[row["id"]], row)
                continue
            if row["scope"] == "personal" and row["owner_key"] != reader_key:
                continue
            user_items.append(self._user_item(row))
        merged = [*user_items, *by_id.values()]
        for item in merged:
            for key, default in (("handoff_log", []), ("comments", []), ("threads", []), ("linked_records", []),
                                 ("agent_lease", _clean_lease(None)), ("pool_status", "claimed"),
                                 ("priority", "normal"), ("ball_key", ""), ("ball_seen_at", ""), ("negotiation", None),
                                 ("value_usd", None), ("value_cad", None), ("due_date", None), ("updated_at", "")):
                item.setdefault(key, default)
            emails = set(item.get("_people_emails") or ())
            item["mine"] = bool(me and me in emails) or (
                item["source"] == "user" and (item["scope"] == "personal" or item.get("_created_by") == reader_key))
            item["ball_mine"] = bool(me and item.get("ball_key") == me)
            item["passed_to_me"] = bool(item["ball_mine"] and not item.get("ball_seen_at"))
            for t in item["threads"]:   # a linked email's subject is shown only to who linked it
                t["mine"] = t.get("added_by_key") == reader_key
        self._fill_leases(backend, reader, merged)
        return {"items": merged, "parts": parts, "tasks": tasks_by, "staff": staff}

    def _fill_leases(self, backend: Any, reader: Any, items: Sequence[dict[str, Any]]) -> None:
        """Each lease's real Assist job status, read back from the job log."""
        reader_key, _ = _reader_identity(reader)
        ids = [i["agent_lease"]["job_id"] for i in items if i["agent_lease"].get("job_id")]
        states: dict[str, dict[str, Any]] = {}
        failed = False
        if ids:
            read = self._job_states or _job_states_from_backend
            try:
                states = read(backend, ids)
            except Exception as exc:  # noqa: BLE001 - said on the lease, logged
                log.warning("projects: Assist job states unread: %s", type(exc).__name__)
                failed = True
        for item in items:
            lease = dict(item["agent_lease"])
            job_id = lease.get("job_id")
            if not job_id:
                lease["status"] = "none"
            elif failed:
                lease["status"] = "missing"
                lease["note"] = "The Assist job's status could not be read just now."
            else:
                st = states.get(job_id)
                lease["status"] = st["status"] if st and st.get("status") in LEASE_STATUSES else "missing"
                lease["progress"] = _clean_text((st or {}).get("progress"), 240)
                lease["summary"] = _clean_text((st or {}).get("summary"), 400) if lease.get("by_key") == reader_key else ""
                if lease["status"] == "missing":
                    lease["note"] = "The Assist job is not in the job log."
            lease["mine"] = bool(job_id and lease.get("by_key") == reader_key)
            lease["inspect_url"] = f"/assist?tab=jobs&job={quote(job_id, safe='')}" if lease["mine"] else None
            item["agent_lease"] = lease

    def list_projects(self, backend: Any, reader: Any, *, scope: str = "all", stage: Optional[str] = None,
                      source: Optional[str] = None, q: Optional[str] = None) -> dict[str, Any]:
        seen = self._visible(backend, reader)
        all_items = seen["items"]
        counts = {
            "all": len(all_items),
            "company": sum(1 for i in all_items if i["scope"] == "company"),
            "cross_team": sum(1 for i in all_items if i["scope"] == "cross_team"),
            "team_pool": sum(1 for i in all_items if i.get("pool_status") == "unclaimed"),
            "personal": sum(1 for i in all_items if i["mine"]),
            "unclaimed_pool": sum(1 for i in all_items if i.get("pool_status") == "unclaimed" and i["stage"] != "done"),
        }
        source_counts = {s: sum(1 for i in all_items if i["source"] == s) for s in SOURCES}
        filtered = list(all_items)
        if scope == "personal":
            filtered = [i for i in filtered if i["mine"]]
        elif scope == "team_pool":
            filtered = [i for i in filtered if i.get("pool_status") == "unclaimed"]
        elif scope in SCOPES:
            filtered = [i for i in filtered if i["scope"] == scope]
        if source in SOURCES:
            filtered = [i for i in filtered if i["source"] == source]
        if stage in STAGES:
            filtered = [i for i in filtered if i["stage"] == stage]
        tokens = [t for t in (q or "").strip().lower().split() if t]
        if tokens:
            def _hay(item: Mapping[str, Any]) -> str:
                return " ".join([item.get("title", ""), item.get("owner", ""), " ".join(item.get("collaborators") or ()),
                                 item.get("ball_in_court", ""), item.get("waiting_on", ""), item.get("notes", ""),
                                 " ".join(c.get("body", "") for c in item.get("comments") or ())]).lower()
            filtered = [i for i in filtered if all(t in _hay(i) for t in tokens)]
        filtered.sort(key=lambda p: p.get("last_activity") or "", reverse=True)
        filtered.sort(key=lambda p: (not p.get("passed_to_me"), p["stage"] == "done"))
        return {
            "items": [_served(i) for i in filtered],
            "counts": counts,
            "source_counts": source_counts,
            "summary": _summary(filtered, seen["tasks"]),
            "parts": seen["parts"],
            "as_of": _utc_now(),
        }

    def detail(self, backend: Any, reader: Any, project_id: str) -> dict[str, Any]:
        seen = self._visible(backend, reader)
        item = next((i for i in seen["items"] if i["id"] == project_id), None)
        if item is None:
            raise KeyError("project_not_found")
        tasks = ps.tasks_for(seen["tasks"].get(project_id, []))
        return {"project": _served(item), "open_tasks": tasks["open"], "done_7d": tasks["done_7d"],
                "recurring": tasks["recurring"]}

    def people(self, backend: Any, reader: Any) -> list[dict[str, str]]:
        """The staff directory this reader's door returns, for picking a person (name + address)."""
        staff = None
        if self._source_reader is None and getattr(backend, "doors", None) is not None:
            with self._cache_lock:
                kept = self._cache.get((str(getattr(reader, "key", "") or ""), _access_mark(backend, reader)))
            if kept is not None and time.monotonic() - kept[0] < SOURCE_CACHE_SECONDS:
                staff = kept[1][3]
            else:   # the picker needs the directory only, not every task row
                staff, _why = ps.read_staff(backend, reader)
        if staff is None:
            _, _, _, staff = self._sources(backend, reader)
        out = {}
        for row in staff:
            name, email = _clean_text(row.get("name"), 120), _clean_text(row.get("email"), 200).lower()
            if name and email and "@" in email:
                out[email] = {"name": name, "email": email,
                              "person_id": str(row.get("person_id") or "").lower()}
        return sorted(out.values(), key=lambda p: p["name"].casefold())

    def ledger(self, backend: Any, reader: Any) -> list[dict[str, Any]]:
        """Every Assist job handed a project this reader can see, newest first."""
        rows = []
        for item in self._visible(backend, reader)["items"]:
            lease = item["agent_lease"]
            if lease.get("job_id"):
                rows.append({"project_id": item["id"], "project_title": item["title"], "source": item["source"],
                             "status": lease["status"], "by": lease.get("by") or "", "at": lease.get("at"),
                             "objective": lease.get("objective") or "", "progress": lease.get("progress") or "",
                             "mine": lease["mine"], "inspect_url": lease.get("inspect_url"),
                             "note": lease.get("note") or ""})
        rows.sort(key=lambda r: r.get("at") or "", reverse=True)
        return rows

    def passed_to(self, backend: Any, reader: Any) -> list[dict[str, Any]]:
        """Projects someone passed to this reader that they have not taken up yet (Home's Needs-you)."""
        me = ps.reader_email(reader)
        if not me:
            return []
        with self._box.lock:
            pending = self._box.conn.execute(
                "SELECT 1 FROM projects WHERE ball_key = ? AND ball_seen_at = '' LIMIT 1", (me,)).fetchone()
        if pending is None:   # nothing waiting: no source read for Home
            return []
        return [_served(i) for i in self._visible(backend, reader)["items"] if i.get("passed_to_me")]

    # ------------------------------------------------------------------ writing
    def _find(self, backend: Any, reader: Any, project_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        seen = self._visible(backend, reader)
        for item in seen["items"]:
            if item["id"] == project_id:
                return item, seen
        raise KeyError("project_not_found")

    def _save(self, item: Mapping[str, Any], *, reader_key: str) -> None:
        """Store a user item whole, or a system project's overlay (never its numbers)."""
        external = item["source"] in ("mc", "planner")
        now = _utc_now()
        with self._box.lock:
            existing = self._box.conn.execute("SELECT created_at, created_by, owner_key FROM projects WHERE id = ?",
                                              (item["id"],)).fetchone()
            created_at = str(existing["created_at"]) if existing else now
            created_by = str(existing["created_by"]) if existing else reader_key
            owner_key = str(existing["owner_key"]) if existing else (reader_key if item["scope"] == "personal" else "")
            values = {
                "id": item["id"], "title": item["title"], "scope": item["scope"], "stage": item["stage"],
                "priority": item.get("priority") or "normal", "owner": item.get("owner") or "", "owner_key": owner_key,
                "collaborators_json": json.dumps(item.get("collaborators") or [], ensure_ascii=False),
                "ball_in_court": item.get("ball_in_court") or "", "ball_key": item.get("ball_key") or "",
                "ball_seen_at": item.get("ball_seen_at") or "",
                "waiting_on": "" if external else (item.get("waiting_on") or ""), "waiting_days": 0, "progress_pct": 0,
                "value_usd": None if external else item.get("value_usd"),
                "value_cad": None if external else item.get("value_cad"),
                "due_date": None if external else item.get("due_date"),
                "linked_records_json": json.dumps(item.get("linked_records") or [], ensure_ascii=False),
                "notes": (item.get("workbench_notes") or "") if external else (item.get("notes") or ""),
                "source": "overlay" if external else "user",
                "agent_lease_json": json.dumps({k: item["agent_lease"].get(k) for k in ("job_id", "objective", "by", "by_key", "at")},
                                               ensure_ascii=False),
                "handoff_log_json": json.dumps(item.get("handoff_log") or [], ensure_ascii=False),
                "negotiation_json": json.dumps(item.get("negotiation") or {}, ensure_ascii=False),
                "workspace": "general", "pool_status": item.get("pool_status") or "claimed",
                "comments_json": json.dumps(item.get("comments") or [], ensure_ascii=False),
                "threads_json": json.dumps([{k: t.get(k) for k in ("handle", "subject", "added_by", "added_by_key", "at")}
                                            for t in item.get("threads") or []], ensure_ascii=False),
                "created_by": created_by, "created_at": created_at, "updated_at": now,
            }
            cols = ", ".join(values)
            marks = ", ".join("?" for _ in values)
            updates = ", ".join(f"{c} = excluded.{c}" for c in values if c not in ("id", "created_at", "created_by"))
            self._box.conn.execute(f"INSERT INTO projects ({cols}) VALUES ({marks}) ON CONFLICT(id) DO UPDATE SET {updates}",
                                   tuple(values.values()))
            self._box.conn.commit()

    def _after(self, backend: Any, reader: Any, project_id: str) -> dict[str, Any]:
        return _served(self._find(backend, reader, project_id)[0])

    def create_project(self, backend: Any, reader: Any, payload: Mapping[str, Any]) -> dict[str, Any]:
        reader_key, reader_name = _reader_identity(reader)
        title = _clean_text(payload.get("title"), 220)
        if not title:
            raise ValueError("title_required")
        scope = str(payload.get("scope") or "cross_team").strip()
        if scope not in SCOPES:
            raise ValueError("invalid_scope")
        stage = str(payload.get("stage") or "active").strip()
        if stage not in STAGES:
            raise ValueError("invalid_stage")
        priority = str(payload.get("priority") or "normal").strip()
        if priority not in PRIORITIES:
            raise ValueError("invalid_priority")
        owner = _clean_text(payload.get("owner"), 120)
        pool_status = "unclaimed" if (scope == "team_pool" and not owner) else "claimed"
        owner = owner or ("" if pool_status == "unclaimed" else reader_name)
        item = {
            "id": f"proj-{secrets.token_hex(6)}", "title": title, "scope": scope, "stage": stage,
            "priority": priority, "owner": owner,
            "collaborators": _clean_list([owner, *(payload.get("collaborators") or [])]),
            "ball_in_court": owner, "ball_key": "", "ball_seen_at": "",
            "waiting_on": _clean_text(payload.get("waiting_on"), 180),
            "value_usd": _coerce_float(payload.get("value_usd")), "value_cad": _coerce_float(payload.get("value_cad")),
            "due_date": _iso_day(payload.get("due_date")),
            "linked_records": _clean_linked_records(payload.get("linked_records")),
            "notes": _clean_text(payload.get("notes"), 1200), "source": "user", "agent_lease": _clean_lease(None),
            "handoff_log": [], "negotiation": _clean_negotiation(payload.get("negotiation")),
            "pool_status": pool_status, "comments": [], "threads": [],
        }
        self._save(item, reader_key=reader_key)
        return self._after(backend, reader, item["id"])

    def update_project(self, backend: Any, reader: Any, project_id: str, patch: Mapping[str, Any]) -> dict[str, Any]:
        reader_key, _ = _reader_identity(reader)
        current, _ = self._find(backend, reader, project_id)
        external = current["source"] in ("mc", "planner")
        changed = {k for k, v in patch.items() if v is not None}
        if external and changed & SOURCE_OWNED:
            raise ValueError("owned_by_source")
        updated = dict(current)
        if "title" in changed:
            updated["title"] = _clean_text(patch["title"], 220) or current["title"]
        for key, allowed in (("scope", SCOPES), ("stage", STAGES), ("priority", PRIORITIES), ("pool_status", POOL_STATUSES)):
            if key in changed:
                if patch[key] not in allowed:
                    raise ValueError(f"invalid_{key}")
                updated[key] = str(patch[key])
        if "owner" in changed:
            updated["owner"] = _clean_text(patch["owner"], 120)
        if "collaborators" in changed:
            updated["collaborators"] = _clean_list(patch["collaborators"])
        if "waiting_on" in changed:
            updated["waiting_on"] = _clean_text(patch["waiting_on"], 180)
        if "notes" in changed:
            key = "workbench_notes" if external else "notes"
            updated[key] = _clean_text(patch["notes"], 1200)
        for key in ("value_usd", "value_cad"):
            if key in patch:
                updated[key] = _coerce_float(patch[key])
        if "due_date" in patch:
            updated["due_date"] = _iso_day(patch["due_date"])
        if "linked_records" in changed:
            updated["linked_records"] = _clean_linked_records(patch["linked_records"])
        if "negotiation" in patch:
            updated["negotiation"] = _clean_negotiation(patch["negotiation"])
        self._save(updated, reader_key=reader_key)
        return self._after(backend, reader, project_id)

    def handoff_project(self, backend: Any, reader: Any, project_id: str, *, to_email: str, note: str = "") -> dict[str, Any]:
        """Pass the ball to one person from the staff directory this reader's door returns. They
        see it on My Plate and in Home's Needs-you until they take it up."""
        reader_key, reader_name = _reader_identity(reader)
        current, seen = self._find(backend, reader, project_id)
        target = _clean_text(to_email, 200).lower()
        person = next((r for r in seen["staff"] if str(r.get("email") or "").strip().lower() == target), None)
        if not target or person is None:
            raise ValueError("unknown_person")
        name = _clean_text(person.get("name"), 120) or target
        updated = dict(current)
        entry = {"at": _utc_now(), "actor": reader_name or "Team member",
                 "from_owner": _clean_text(current.get("ball_in_court") or current.get("owner"), 120),
                 "to_owner": name, "note": _clean_text(note, 400)}
        updated.update({"ball_in_court": name, "ball_key": target, "ball_seen_at": "", "pool_status": "claimed",
                        "handoff_log": [*current["handoff_log"], entry],
                        "collaborators": _clean_list([*current.get("collaborators", ()), name])})
        self._save(updated, reader_key=reader_key)
        return self._after(backend, reader, project_id)

    def take_up(self, backend: Any, reader: Any, project_id: str) -> dict[str, Any]:
        """The person the ball was passed to says they have it (it leaves their Needs-you)."""
        reader_key, _ = _reader_identity(reader)
        current, _ = self._find(backend, reader, project_id)
        if not current.get("ball_mine"):
            raise ValueError("not_yours")
        updated = dict(current)
        updated["ball_seen_at"] = _utc_now()
        self._save(updated, reader_key=reader_key)
        return self._after(backend, reader, project_id)

    def claim_project(self, backend: Any, reader: Any, project_id: str, *, unclaim: bool = False, note: str = "") -> dict[str, Any]:
        reader_key, reader_name = _reader_identity(reader)
        current, _ = self._find(backend, reader, project_id)
        updated = dict(current)
        prev = _clean_text(current.get("ball_in_court") or current.get("owner"), 120) or "Shared Pool"
        if unclaim:
            updated.update({"pool_status": "unclaimed", "ball_in_court": "", "ball_key": "", "ball_seen_at": ""})
            if current["source"] == "user":
                updated["owner"] = ""
            to = "Shared Pool"
        else:
            me = ps.reader_email(reader)
            updated.update({"pool_status": "claimed", "ball_in_court": reader_name, "ball_key": me,
                            "ball_seen_at": _utc_now()})
            if current["source"] == "user":
                updated["owner"] = reader_name
            updated["collaborators"] = _clean_list([*current.get("collaborators", ()), reader_name])
            to = reader_name
        updated["handoff_log"] = [*current["handoff_log"], {"at": _utc_now(), "actor": reader_name, "from_owner": prev,
                                                             "to_owner": to, "note": _clean_text(note, 400)}]
        self._save(updated, reader_key=reader_key)
        return self._after(backend, reader, project_id)

    def add_comment(self, backend: Any, reader: Any, project_id: str, *, body: str, mentions: Sequence[str] = ()) -> dict[str, Any]:
        reader_key, reader_name = _reader_identity(reader)
        current, _ = self._find(backend, reader, project_id)
        clean_body = _clean_text(body, 800)
        if not clean_body:
            raise ValueError("comment_required")
        updated = dict(current)
        updated["comments"] = [*current["comments"], {"id": f"cmt-{secrets.token_hex(4)}", "at": _utc_now(),
                                                      "author": reader_name or "Team member", "body": clean_body,
                                                      "mentions": _clean_list(mentions, max_len=80)}]
        self._save(updated, reader_key=reader_key)
        return self._after(backend, reader, project_id)

    def link_thread(self, backend: Any, reader: Any, project_id: str, *, handle: str, subject: str = "",
                    unlink: bool = False) -> dict[str, Any]:
        """Link an email (its handle, which the reader opened) to a project, or unlink one they linked.
        Its subject is shown only to who linked it; others see that an email is linked and open it
        through their own door."""
        reader_key, reader_name = _reader_identity(reader)
        current, _ = self._find(backend, reader, project_id)
        handle = _clean_text(handle, 400)
        if not handle.startswith("graph-mail://"):
            raise ValueError("not_an_email")
        threads = [t for t in current["threads"] if t["handle"] != handle]
        if unlink:
            if not any(t["handle"] == handle and t.get("added_by_key") == reader_key for t in current["threads"]):
                raise ValueError("not_yours")
        else:
            threads.append({"handle": handle, "subject": _clean_text(subject, 240), "added_by": reader_name,
                            "added_by_key": reader_key, "at": _utc_now()})
        updated = dict(current)
        updated["threads"] = threads
        self._save(updated, reader_key=reader_key)
        return self._after(backend, reader, project_id)

    def lease_to_agent(self, backend: Any, reader: Any, project_id: str, *, objective: str = "",
                       request_job: Callable[[str, Mapping[str, Any]], str]) -> dict[str, Any]:
        """Hand the project to Assist: one job planned from the project's own context (no role
        picked from its words). ``request_job(text, options)`` logs the job as the reader (the
        caller has the reader's confirm) and returns its id; its status is read back on every list."""
        reader_key, reader_name = _reader_identity(reader)
        current, _ = self._find(backend, reader, project_id)
        text = context_prompt(current, _clean_text(objective, 400))
        job_id = request_job(text, {"project_id": project_id, "source": "projects"})
        updated = dict(current)
        updated["agent_lease"] = {"job_id": _clean_text(job_id, 80), "objective": _clean_text(objective, 400),
                                  "by": reader_name, "by_key": reader_key, "at": _utc_now()}
        self._save(updated, reader_key=reader_key)
        return self._after(backend, reader, project_id)


def _access_mark(backend: Any, reader: Any) -> Optional[str]:
    """The reader's decided door's access digest (a new door is a new cache key), when known."""
    mark = getattr(getattr(backend, "doors", None), "access_mark", None)
    try:
        return mark(reader) if callable(mark) else None
    except Exception as exc:  # noqa: BLE001 - no mark: keyed by the reader alone, said
        log.info("projects: no door mark for the cache key (%s)", type(exc).__name__)
        return None


def _job_states_from_backend(backend: Any, job_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    pool = getattr(getattr(backend, "memory", None), "pool", None)
    if pool is None:
        raise RuntimeError("assist store not connected")
    from operating import assist_job as aj
    with pool.connection() as pg:
        return aj.states_of(pg, list(job_ids))


def _served(item: Mapping[str, Any]) -> dict[str, Any]:
    """An item as the API serves it (internal keys out)."""
    out = {k: v for k, v in item.items() if not k.startswith("_") and k not in ("ball_key", "owner_key", "created_by")}
    # a linked email is the linker's: others see that one is linked, never its handle (its mailbox) or subject
    out["threads"] = [{"handle": t["handle"] if t.get("mine") else "", "subject": t["subject"] if t.get("mine") else "",
                       "added_by": t.get("added_by") or "", "at": t.get("at"), "mine": bool(t.get("mine"))}
                      for t in item.get("threads") or ()]
    lease = dict(item.get("agent_lease") or {})
    lease.pop("by_key", None)
    out["agent_lease"] = lease
    return out


def _summary(items: Sequence[Mapping[str, Any]], tasks_by: Mapping[str, Sequence[Mapping[str, Any]]]) -> dict[str, Any]:
    """The strip over the rows in view: counted from their tasks, nothing else."""
    measured = [i for i in items if i.get("measure")]
    ages = [0, 0, 0]   # overdue open tasks by how long past due: under 7 days, 7 to 30, over 30
    people: dict[str, dict[str, int]] = {}
    week = ps.WEEK_DAYS
    now = datetime.now(timezone.utc)
    recurring: list[dict[str, Any]] = []
    for item in measured:
        recurring += [{"project": item["title"], "project_id": item["id"], **line}
                      for line in ps.series_lines(tasks_by.get(item["id"], ()), now)]
        for t in tasks_by.get(item["id"], ()):
            if t.get("series"):   # a recurring schedule is one line below, not a late task each
                continue
            if t["overdue"] and t.get("due"):
                days = (datetime.now(timezone.utc) - t["due"]).days
                ages[0 if days < 7 else (1 if days <= 30 else 2)] += 1
            if not t.get("assignee"):
                continue
            for name in str(t["assignee"]).split(", "):
                row = people.setdefault(name, {"open": 0, "overdue": 0, "closed_7d": 0, "late_in": {}})
                row["open"] += int(t["open"])
                row["overdue"] += int(t["overdue"])
                if t["overdue"]:
                    row["late_in"][item["title"]] = row["late_in"].get(item["title"], 0) + 1
                if t["done"] and t.get("completed_at") and (datetime.now(timezone.utc) - t["completed_at"]).days < week:
                    row["closed_7d"] += 1
    opened = [i["measure"]["opened_7d"] for i in measured if i["measure"].get("opened_7d") is not None]
    return {
        "projects": len(items),
        "active_projects": sum(1 for i in items if i["stage"] != "done"),
        "blocked": sum(1 for i in items if i.get("blockers")),
        "passed_to_me": sum(1 for i in items if i.get("passed_to_me")),
        "with_agent_job": sum(1 for i in items if (i.get("agent_lease") or {}).get("job_id")),
        "tasks_open": sum(i["measure"]["open"] for i in measured),
        "tasks_closed_7d": sum(i["measure"]["closed_7d"] for i in measured),
        "tasks_opened_7d": sum(opened) if opened else None,
        "tasks_opened_7d_note": "Planner only: Mission Control's capture holds no task creation time.",
        "overdue_by_age": {"under_7d": ages[0], "d7_30": ages[1], "over_30d": ages[2]},
        "gates_pending": sum(i["measure"]["gates_pending"] for i in measured),
        "recurring": sorted(recurring, key=lambda r: (-r["behind"], r["project"].casefold(), r["title"].casefold())),
        "people": [{"name": n, **v, "late_in": [{"project": p, "count": c} for p, c in sorted(v["late_in"].items(), key=lambda pc: -pc[1])]}
                   for n, v in sorted(people.items(), key=lambda kv: (-kv[1]["overdue"], -kv[1]["open"], kv[0]))],
    }
