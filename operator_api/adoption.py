"""Adoption log: one per-person usage record (who opened which page, asked how many questions,
and which answers were used or saved), readable by the owner.

**Strict privacy boundary: no content, ever.** Only timestamps (UTC + company business day),
person key/display name, event ``kind`` (from ``KINDS``) and a static page/action ``target``
token (from ``TARGETS``) are recorded. Question text, answer text, SQL, record IDs and query
parameters are never accepted or stored.

Stored at ``<state>/adoption/adoption.sqlite`` (``PLX_ADOPTION_DIR`` overrides; in-memory
without a state directory), ``0600`` in a ``0700`` directory."""

from __future__ import annotations

import argparse
from concurrent.futures import Future, ThreadPoolExecutor
import json
import logging
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from operating.file_modes import keep_private, make_absent
from operating.time_window import BUSINESS_TZ

log = logging.getLogger("operator_api.adoption")

KINDS = ("page_open", "question_asked", "answer_used", "answer_saved")
_KIND_SET = frozenset(KINDS)

# Static target tokens only (never raw URLs, IDs, or user text).
TARGETS = frozenset({
    # pages opened
    "home", "insights", "insight_tile", "insight_page", "records", "biz_page",
    "work_log", "chats", "time_saved", "approvals", "replies", "my_work",
    "autopilot", "digests", "briefing", "prepared", "po_closure",
    # questions asked
    "ask",
    # answers saved
    "save_answer", "save_insight", "save_work", "save_chat",
    # answers / actions used
    "action_sent", "autopilot_decision", "doc_fill", "po_action", "thread_update",
})

# Static FastAPI route template -> (kind, target). Path parameters are NEVER read.
_ROUTE_MAP: dict[tuple[str, str], tuple[str, str]] = {
    ("GET", "/api/home"): ("page_open", "home"),
    ("GET", "/api/home/bundle"): ("page_open", "home"),
    ("GET", "/api/insights"): ("page_open", "insights"),
    ("GET", "/api/insights/pages"): ("page_open", "insights"),
    ("GET", "/api/insights/pages/{page_id}"): ("page_open", "insight_page"),
    ("GET", "/api/insights/{insight_id}"): ("page_open", "insight_tile"),
    ("GET", "/api/records/list"): ("page_open", "records"),
    ("GET", "/api/records/views"): ("page_open", "records"),
    ("GET", "/api/biz/page"): ("page_open", "biz_page"),
    ("GET", "/api/work-log"): ("page_open", "work_log"),
    ("GET", "/api/ask/chats"): ("page_open", "chats"),
    ("GET", "/api/time-saved"): ("page_open", "time_saved"),
    ("GET", "/api/approvals"): ("page_open", "approvals"),
    ("GET", "/api/replies"): ("page_open", "replies"),
    ("GET", "/api/my-work"): ("page_open", "my_work"),
    ("GET", "/api/autopilot"): ("page_open", "autopilot"),
    ("GET", "/api/digests"): ("page_open", "digests"),
    ("GET", "/api/briefing/pages"): ("page_open", "briefing"),
    ("GET", "/api/prepared"): ("page_open", "prepared"),
    ("GET", "/api/purchase-orders/closure"): ("page_open", "po_closure"),
    ("POST", "/api/ask"): ("question_asked", "ask"),
    ("POST", "/api/insights/save-answer"): ("answer_saved", "save_answer"),
    ("POST", "/api/insights"): ("answer_saved", "save_insight"),
    ("POST", "/api/insights/watch"): ("answer_saved", "save_insight"),
    ("POST", "/api/work-log/saved"): ("answer_saved", "save_work"),
    ("POST", "/api/ask/chats/{conversation_id}"): ("answer_saved", "save_chat"),
    ("POST", "/api/work-log/threads/{thread:path}"): ("answer_used", "thread_update"),
    ("POST", "/api/autopilot/items/{item_id}/decision"): ("answer_used", "autopilot_decision"),
    ("POST", "/api/autopilot/items/{item_id}/reply-from-line"): ("answer_used", "autopilot_decision"),
    ("POST", "/api/doc-fill"): ("answer_used", "doc_fill"),
    ("POST", "/api/purchase-orders/close"): ("answer_used", "po_action"),
    ("POST", "/api/purchase-orders/reopen"): ("answer_used", "po_action"),
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS adoption_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT NOT NULL,
    day         TEXT NOT NULL,
    reader_key  TEXT NOT NULL,
    reader_name TEXT NOT NULL DEFAULT '',
    kind        TEXT NOT NULL,
    target      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_adoption_day ON adoption_events(day, reader_key);
CREATE INDEX IF NOT EXISTS idx_adoption_reader ON adoption_events(reader_key, at);
"""


def classify_route(method: str, route_path: str) -> Optional[tuple[str, str]]:
    """Map a FastAPI route template (never a concrete URL with IDs) to ``(kind, target)``."""
    return _ROUTE_MAP.get((str(method or "").upper(), str(route_path or "")))


def business_day(at: Optional[datetime] = None) -> str:
    """YYYY-MM-DD in the company's business time zone."""
    dt = at or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo(BUSINESS_TZ)).date().isoformat()


def _resolve_guard(guard: Any) -> Any:
    """Resolve a guard instance, a zero-arg guard supplier (like ``WorkspaceBackend.people_guard``),
    or fall back to ``feedback.exclusion()``."""
    from . import feedback as fb
    if guard is None:
        return fb.exclusion()
    if callable(guard):
        try:
            return guard()
        except Exception:  # noqa: BLE001 - fail closed when supplier errors
            return None
    return guard


def _key_tokens(reader_key: str, reader_email: Optional[str] = None) -> list[str]:
    """Expand comma-joined ``Reader.key`` principals, any embedded UUIDs, and email."""
    from . import feedback as fb
    out: list[str] = []
    for part in str(reader_key or "").split(","):
        p = part.strip()
        if p:
            out.append(p)
    for uid in fb._UUID.findall(str(reader_key or "")):
        if uid not in out:
            out.append(uid)
    if reader_email and reader_email.strip():
        out.append(reader_email.strip())
    return out


def _excluded(guard: Any, reader_key: str, reader_email: Optional[str] = None,
              *, actor: Any = None) -> bool:
    """Fail-closed people-exclusion check using the real ``PeopleExclusion`` guard."""
    from . import feedback as fb
    resolved = _resolve_guard(guard)
    if resolved is None:
        return True
    try:
        if actor is not None and fb.reader_excluded(actor, resolved):
            return True
        if getattr(resolved, "unavailable", None):
            return True
        tokens = _key_tokens(reader_key, reader_email)
        if tokens and fb.person_excluded(resolved, tokens):
            return True
        for tok in tokens:
            if "@" in tok and fb._excluded_address(resolved, tok):
                return True
    except Exception:  # noqa: BLE001 - fail closed when guard errors
        return True
    return False


class AdoptionLog:
    """Append-only SQLite store of content-free per-person Workbench usage counts and times."""

    def __init__(self, path: Optional[Path] = None, *, guard: Any = None) -> None:
        self.path = path
        self._guard = guard
        self._lock = threading.Lock()
        self._mem_conn: Optional[sqlite3.Connection] = None
        # page opens recorded off the request (``record_later``): one writer thread, in order;
        # every read of the log first waits for what was queued before it
        self._writer: Optional[ThreadPoolExecutor] = None
        self._queued: list[Future] = []
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            keep_private(path.parent, 0o700)
            make_absent(path, 0o600)
            conn = self._connect()
            try:
                conn.executescript(_SCHEMA)
                conn.commit()
            finally:
                conn.close()
            keep_private(path, 0o600)
            for suffix in ("-wal", "-shm"):
                extra = Path(f"{path}{suffix}")
                if extra.exists():
                    keep_private(extra, 0o600)
        else:
            conn = sqlite3.connect(":memory:", check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.executescript(_SCHEMA)
            self._mem_conn = conn

    @classmethod
    def for_backend(cls, backend: Any) -> "AdoptionLog":
        override = (os.environ.get("PLX_ADOPTION_DIR") or "").strip()
        guard = getattr(backend, "people_guard", None) or getattr(backend, "_people_guard", None)
        if override:
            return cls(Path(override) / "adoption.sqlite", guard=guard)
        state = getattr(backend, "state_dir", None)
        if state:
            return cls(Path(state) / "adoption" / "adoption.sqlite", guard=guard)
        return cls(None, guard=guard)

    def _connect(self) -> sqlite3.Connection:
        if self._mem_conn is not None:
            return self._mem_conn
        assert self.path is not None
        conn = sqlite3.connect(str(self.path), timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def record(self, reader_key: str, kind: str, target: str, *,
               reader_name: str = "", reader_email: Optional[str] = None,
               actor: Any = None, guard: Any = None,
               at: Optional[datetime] = None) -> bool:
        """Record one content-free usage event. Refuses unknown kinds or targets."""
        key = str(reader_key or "").strip()
        if not key:
            return False
        if kind not in _KIND_SET:
            raise ValueError(f"unknown adoption kind: {kind!r}")
        if target not in TARGETS:
            raise ValueError(f"unknown adoption target: {target!r}")
        eff_guard = guard if guard is not None else self._guard
        if _excluded(eff_guard, key, reader_email, actor=actor):
            return False
        ts = at or datetime.now(timezone.utc)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        iso = ts.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        day = business_day(ts)
        name = str(reader_name or "").strip()[:120]
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT INTO adoption_events (at, day, reader_key, reader_name, kind, target) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (iso, day, key, name, kind, target),
                )
                conn.commit()
                if self.path is not None:
                    for suffix in ("-wal", "-shm"):
                        extra = Path(f"{self.path}{suffix}")
                        if extra.exists():
                            keep_private(extra, 0o600)
            finally:
                if self._mem_conn is None:
                    conn.close()
        return True

    def record_later(self, reader_key: str, kind: str, target: str, **kwargs: Any) -> None:
        """``record`` on the log's own writer thread: the request that opened a page never
        waits for the SQLite write (a connect, insert and commit per open) and the event loop
        is never held by it. Unknown kinds or targets still raise here, at once. A failed
        write is logged, never raised into the request."""
        if kind not in _KIND_SET:
            raise ValueError(f"unknown adoption kind: {kind!r}")
        if target not in TARGETS:
            raise ValueError(f"unknown adoption target: {target!r}")
        with self._lock:
            if self._writer is None:
                self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="plx-adoption")
            self._queued = [f for f in self._queued if not f.done()]
            self._queued.append(self._writer.submit(self._record_logged, reader_key, kind, target,
                                                    **kwargs))

    def _record_logged(self, *args: Any, **kwargs: Any) -> None:
        try:
            self.record(*args, **kwargs)
        except Exception:  # noqa: BLE001 - adoption logging never breaks a request
            logging.getLogger("operator_api.adoption").debug("adoption record skipped",
                                                              exc_info=True)

    def flush(self) -> None:
        """Wait for every page open queued with ``record_later`` so far."""
        with self._lock:
            queued = list(self._queued)
        for future in queued:
            future.exception()

    def summary(self, *, days: int = 7, exclude_readers: Sequence[str] = (),
                guard: Any = None, now: Optional[datetime] = None) -> dict[str, Any]:
        """Per-person and per-day usage rollup for the last ``days`` business days (1 = today)."""
        self.flush()
        window = max(1, min(int(days), 90))
        ref = now or datetime.now(timezone.utc)
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=timezone.utc)
        today_date = ref.astimezone(ZoneInfo(BUSINESS_TZ)).date()
        since_date = today_date - timedelta(days=window - 1)
        today_str = today_date.isoformat()
        since_str = since_date.isoformat()
        skip = {str(k).strip() for k in exclude_readers if str(k).strip()}
        eff_guard = guard if guard is not None else self._guard

        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT at, day, reader_key, reader_name, kind, target "
                    "FROM adoption_events WHERE day >= ? AND day <= ? ORDER BY at ASC",
                    (since_str, today_str),
                ).fetchall()
            finally:
                if self._mem_conn is None:
                    conn.close()

        people_map: dict[str, dict[str, Any]] = {}
        day_map: dict[str, dict[str, Any]] = {}
        totals = {"page_opens": 0, "questions_asked": 0, "answers_used": 0, "answers_saved": 0}
        active_today: set[str] = set()
        questions_today = 0

        for r in rows:
            rk = str(r["reader_key"])
            if rk in skip or _excluded(eff_guard, rk):
                continue
            at_s, day_s, kind, target = str(r["at"]), str(r["day"]), str(r["kind"]), str(r["target"])
            rname = str(r["reader_name"] or "").strip()

            p = people_map.get(rk)
            if p is None:
                p = {
                    "reader_key": rk,
                    "name": rname or rk,
                    "first_seen_at": at_s,
                    "last_seen_at": at_s,
                    "_days": set(),
                    "page_opens": 0,
                    "pages": {},
                    "questions_asked": 0,
                    "questions_today": 0,
                    "answers_used": 0,
                    "answers_saved": 0,
                }
                people_map[rk] = p
            if rname:
                p["name"] = rname
            p["last_seen_at"] = at_s
            p["_days"].add(day_s)

            d = day_map.get(day_s)
            if d is None:
                d = {
                    "day": day_s,
                    "_people": set(),
                    "page_opens": 0,
                    "questions_asked": 0,
                    "answers_used": 0,
                    "answers_saved": 0,
                }
                day_map[day_s] = d
            d["_people"].add(rk)

            if day_s == today_str:
                active_today.add(rk)

            if kind == "page_open":
                p["page_opens"] += 1
                p["pages"][target] = p["pages"].get(target, 0) + 1
                d["page_opens"] += 1
                totals["page_opens"] += 1
            elif kind == "question_asked":
                p["questions_asked"] += 1
                if day_s == today_str:
                    p["questions_today"] += 1
                    questions_today += 1
                d["questions_asked"] += 1
                totals["questions_asked"] += 1
            elif kind == "answer_used":
                p["answers_used"] += 1
                d["answers_used"] += 1
                totals["answers_used"] += 1
            elif kind == "answer_saved":
                p["answers_saved"] += 1
                d["answers_saved"] += 1
                totals["answers_saved"] += 1

        people_out = []
        for p in sorted(people_map.values(),
                        key=lambda x: (x["last_seen_at"], x["questions_asked"], x["page_opens"]),
                        reverse=True):
            people_out.append({
                "reader_key": p["reader_key"],
                "name": p["name"],
                "first_seen_at": p["first_seen_at"],
                "last_seen_at": p["last_seen_at"],
                "active_days": len(p["_days"]),
                "page_opens": p["page_opens"],
                "pages": dict(sorted(p["pages"].items())),
                "questions_asked": p["questions_asked"],
                "questions_today": p["questions_today"],
                "answers_used": p["answers_used"],
                "answers_saved": p["answers_saved"],
            })

        by_day = []
        for offset in range(window):
            ds = (since_date + timedelta(days=offset)).isoformat()
            d = day_map.get(ds)
            by_day.append({
                "day": ds,
                "active_people": len(d["_people"]) if d else 0,
                "page_opens": d["page_opens"] if d else 0,
                "questions_asked": d["questions_asked"] if d else 0,
                "answers_used": d["answers_used"] if d else 0,
                "answers_saved": d["answers_saved"] if d else 0,
            })

        return {
            "today": today_str,
            "days": window,
            "since_day": since_str,
            "until_day": today_str,
            "anyone_queried_today": questions_today > 0,
            "people_active_today": len(active_today),
            "questions_today": questions_today,
            "totals": totals,
            "people": people_out,
            "by_day": by_day,
        }


def _main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Read the Workbench adoption log (counts, kinds, times only).")
    parser.add_argument("--state-dir", default=os.environ.get("PLX_STATE_DIR", "/data/plx-state"))
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args(argv)
    path = Path(args.state_dir) / "adoption" / "adoption.sqlite"
    store = AdoptionLog(path)
    print(json.dumps(store.summary(days=args.days), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
