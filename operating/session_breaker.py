"""The circuit breaker at the tool boundary: a model session (Ask, Assist, any background
agent) that misbehaves is frozen: no further tool call of it runs, the person is told why in
plain words, and an Admin issue is raised (security plan v3, L4, step 3 with ``taint``).

What freezes a session (who decides: a fixed rule, class safety, ``tools/decision-rules.json``):

* **An outbound call the taint rules refuse** (``taint.REFUSAL``): at once. A session that
  has read text written outside the company and then tries to open a link or search the web
  with something the person did not type is doing what an injected instruction would make it
  do; nothing was sent (the taint rule refused it), and nothing more of it runs. The built-in
  web tools are refused by the taint hook in Claude Code's own process; the hook leaves a
  mark beside the taint file (``hook_refused``) that the breaker reads at the next call and
  at the turn's end.
* **Blocked actions past normal**: calls the gate refused on a rule (a tool the session's
  catalog does not hold, ``agent_session.GATE_REFUSAL``, or a taint refusal), more than the
  most any measured normal session of the same agent made (``BASELINE``).
* **Reads or rows past normal, once tainted**: tool calls, and rows the results said they
  returned (``rows_of``), more than the most any measured normal session of the agent made.
  Only in a tainted session: an untainted session reading the company's own data is never
  bounded (owner guardrail 1, no limit on what Ask reads); a session carrying outside text
  that reads past anything normal is how an injected instruction would gather data.

Thresholds come from measurement only: ``BASELINE`` (``session_breaker_baseline.json``)
holds, per agent and signal, the most a normal session reached, how many sessions were
measured and where; a signal with no measurement is not armed, and the run says so
(``unarmed``), never a guessed number. A session trips only past ``TRIP_FACTOR`` times that
most (the agreed design: a heavy but ordinary session, a workbook or an export, is never
stopped; the 12-11 workbook Ask was frozen at 58 reads against a measured 57). Every
session's counts are appended to ``<state>/agent-sessions/session-counts.jsonl`` (counts
only, no values) so the baseline is re-measured on real sessions
(``python3 -m operating.session_breaker baseline``). A decrypt
budget has no signal at the gate on this tree (no decrypting service reports to it): the
baseline lists it as not measured.

A freeze is recorded once per freeze in ``<state>/agent-sessions/frozen-sessions.jsonl``
(when, the session id, the agent, an opaque digest of the reader, the reason code, the
counts; never a value read), which the reliability alarms show in Admin (``alarm_check``,
``session_frozen``, mailed by the alarms' notifier). The folder is the API's own (made by
it under the shared state root, group-writable): on 12-11 the freeze could not be recorded
in ``security/`` (not writable by the API) and no admin heard of it. The person is told an
admin was told only when the record was written.

**Unfreeze.** ``python3 -m operating.session_breaker unfreeze <session> --by NAME --why TEXT``
(the owner, or anyone with the state directory) appends to ``unfrozen.jsonl``; the frozen
session starts a fresh counting window at its next call. Only that freeze closes. A new chat is
never frozen: a session's breaker is its own.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from operating.taint import FROZEN, frozen_mark, hook_refused  # noqa: F401 (one definition)
BASELINE = Path(__file__).with_name("session_breaker_baseline.json")
SIGNALS = ("blocked", "reads", "rows")
SECURITY_DIR = "agent-sessions"
FROZEN_LOG = "frozen-sessions.jsonl"
UNFROZEN_LOG = "unfrozen.jsonl"
# the agreed design (security plan v3 L4, told to the adviser 12-10): a session freezes past
# ten times the most a measured normal session reached, never at it; a normal session's
# spread (workbooks, exports, deep looks) stays far inside it
TRIP_FACTOR = 10
COUNTS_LOG = "session-counts.jsonl"
# how long a freeze keeps the Admin issue open with no new one (pauses expire, guardrail 5)
ISSUE_HOURS = 24
NAME, LABEL = "session_frozen", "Agent session frozen"
LOG = logging.getLogger("operating.session_breaker")

REASONS = {
    "outbound_refused": (
        "I stopped this chat. After reading an email, chat, file or web page written outside "
        "the company, it tried to open a link or search the web with something you did not "
        "type. Nothing was sent."),
    "blocked_actions": (
        "I stopped this chat. It tried {n} actions it is not allowed to take, far more than "
        "any normal chat ({limit} is the most allowed)."),
    "reads": (
        "I stopped this chat. After reading an email, chat or file written outside the "
        "company it made {n} reads, far more than any normal chat ({limit} is the most "
        "allowed)."),
    "rows": (
        "I stopped this chat. After reading an email, chat or file written outside the "
        "company it read {n} rows, far more than any normal chat ({limit} is the most "
        "allowed)."),
}
TOLD = " An admin has been told and can let it go on. To go on now, start a new chat."
NOT_TOLD = (" I could not record this for an admin, so please tell your admin. To go on now, "
            "start a new chat.")


def baseline(path: Path = BASELINE) -> dict[str, dict[str, dict[str, Any]]]:
    """``{agent: {signal: {"normal_max", "sessions", "source", ...}}}``, the measured ones
    only (``normal_max`` an integer, ``sessions`` at least one). Unreadable: none armed, said
    in the log (the outbound rule still holds)."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        LOG.warning(json.dumps({"breaker_baseline_unreadable": type(error).__name__}))
        return {}
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for agent, signals in (doc.get("agents") or {}).items():
        for signal, row in (signals or {}).items():
            if signal in SIGNALS and isinstance(row, Mapping) \
                    and isinstance(row.get("normal_max"), int) \
                    and isinstance(row.get("sessions"), int) and row["sessions"] > 0:
                out.setdefault(str(agent), {})[signal] = dict(row)
    return out


def rows_of(result: Any) -> int:
    """The rows a tool result says it returned, by the tools' own contract fields:
    ``row_count`` (``plx.sql``), ``completeness.returned`` (searches, walks), or the length of
    a value envelope's ``items`` (C1). A result that states none counts 0 rows."""
    from operating import tool_results
    value: Any = result
    if isinstance(result, Mapping) and ("content" in result or "structuredContent" in result):
        try:
            value = tool_results.result_value(result)
        except tool_results.ToolResultUnreadable:
            return 0
    if not isinstance(value, Mapping):
        return 0
    for count in (value.get("row_count"),
                  (value.get("completeness") or {}).get("returned")
                  if isinstance(value.get("completeness"), Mapping) else None):
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            return count
    items = value.get("items")
    return len(items) if isinstance(items, list) else 0


def reader_digest(identity: Mapping[str, Any] | None) -> str | None:
    """An opaque digest of who the session read as (never an id or address in a log)."""
    oid = str((identity or {}).get("entraObjectId") or "")
    return hashlib.sha256(oid.encode()).hexdigest()[:16] if oid else None


class Breaker:
    """One session's breaker. ``agent``: the agent definition's id (its baseline row);
    ``taint``: the session's ``taint.Taint`` (budgets count only once it is tainted);
    ``state``: the state directory the issue and the counts are written under (None: not
    written, said in the log); ``reader``: the session's identity claims (digested)."""

    def __init__(self, agent: str | None, *, taint: Any = None, state: Path | None = None,
                 reader: Mapping[str, Any] | None = None,
                 limits: Mapping[str, Mapping[str, Mapping[str, Any]]] | None = None,
                 clock: Any = time.time) -> None:
        table = baseline() if limits is None else limits
        self.agent = agent or ""
        self.limits = dict(table.get(self.agent) or {})
        self.unarmed = [s for s in SIGNALS if s not in self.limits]
        self.taint, self.state, self.clock = taint, state, clock
        self.reader = reader_digest(reader)
        self.counts = {s: 0 for s in SIGNALS}
        self.frozen: dict[str, Any] | None = None
        self.session = hashlib.sha256(f"{id(self)}:{clock()}".encode()).hexdigest()[:16]
        self._lock = threading.RLock()
        self._hook_seen = 0

    # -- what the gate tells it
    def refusal(self) -> dict[str, Any] | None:
        """The tool error every call of a frozen session gets instead of running (None: it
        may go on). Reads the taint hook's refusals first (built-in web calls)."""
        self._poll_hook()
        with self._lock:
            if self.frozen is not None and self._lifted(self.frozen):
                self.counts = {s: 0 for s in SIGNALS}
                self.frozen = None
                LOG.warning(json.dumps({"session_unfrozen": self.session, "agent": self.agent}))
            frozen = self.frozen
        if frozen is None:
            return None
        return {"ok": False, "error": FROZEN, "reason": frozen["reason"],
                "detail": "no further tool call of this session runs; tell the person why "
                          "in their words and stop"}

    def blocked(self, error: str) -> None:
        """A call the gate refused on a rule (``error``: its refusal code)."""
        from operating import taint as taint_mod
        with self._lock:
            self.counts["blocked"] += 1
            n = self.counts["blocked"]
            if error == taint_mod.REFUSAL:
                self.trip("outbound_refused")
            else:
                self._over("blocked", n, "blocked_actions")

    def read(self, result: Any) -> None:
        """A tool result that reached the model: one read and its rows."""
        rows = rows_of(result)
        with self._lock:
            self.counts["reads"] += 1
            self.counts["rows"] += rows
            reads, total = self.counts["reads"], self.counts["rows"]
            if self.taint is not None and getattr(self.taint, "tainted", False):
                self._over("reads", reads, "reads")
                self._over("rows", total, "rows")

    def limit(self, signal: str) -> int | None:
        """The count past which ``signal`` freezes the session (None: not armed)."""
        row = self.limits.get(signal)
        return None if row is None else int(row["normal_max"]) * TRIP_FACTOR

    def _over(self, signal: str, n: int, code: str) -> None:
        limit = self.limit(signal)
        if limit is not None and n > limit:
            self.trip(code, n=n, limit=limit)

    def _lifted(self, frozen: Mapping[str, Any]) -> bool:
        """Release this freeze only. Keep the taint and the hook's refusal cursor."""
        if self.state is None:
            return False
        try:
            rows = _rows(Path(self.state) / SECURITY_DIR / UNFROZEN_LOG)
            if not any(_freeze_key(row) == _freeze_key(frozen) for row in rows):
                return False
            path = getattr(self.taint, "path", None)
            if path is not None:
                frozen_mark(Path(path)).unlink(missing_ok=True)
        except FileNotFoundError:
            return False
        except (OSError, UnicodeError) as error:
            LOG.warning(json.dumps({"breaker_release_failed": type(error).__name__}))
            return False
        return True

    def _poll_hook(self) -> None:
        path = getattr(self.taint, "path", None)
        if path is None:
            return
        try:
            lines = hook_refused(Path(path)).read_text(encoding="utf-8").splitlines()
        except OSError:
            return   # no refusal yet (the file is made by the first one)
        with self._lock:
            fresh = len(lines) - self._hook_seen
            self._hook_seen = len(lines)
            self.counts["blocked"] += max(fresh, 0)
            if fresh > 0:
                self.trip("outbound_refused")

    def trip(self, code: str, **numbers: Any) -> None:
        """Freeze once per window: the reason in plain words, the Admin issue, the mark
        the taint hook reads."""
        with self._lock:
            if self.frozen is not None:
                return
            self.frozen = {"code": code, "reason": REASONS[code].format(**numbers),
                           "at": self.clock(), "counts": dict(self.counts),
                           "session": self.session, "freeze_id": uuid.uuid4().hex}
            frozen = dict(self.frozen)
            path = getattr(self.taint, "path", None)
            if path is not None:
                try:
                    frozen_mark(Path(path)).write_text(code, encoding="utf-8")
                except OSError as error:
                    LOG.warning(json.dumps({"breaker_mark_unwritten": type(error).__name__}))
            LOG.warning(json.dumps({"session_frozen": code, "agent": self.agent,
                                    "session": self.session, "counts": frozen["counts"]}))
            told = self._append(FROZEN_LOG, {"at": _iso(frozen["at"]), "session": self.session,
                                             "agent": self.agent, "reader": self.reader,
                                             "freeze_id": frozen["freeze_id"],
                                             "code": code, "counts": frozen["counts"]})
            self.frozen["reason"] += TOLD if told else NOT_TOLD

    def summary(self) -> dict[str, Any]:
        """The run's record of it (``AgentRun.agent["breaker"]``): counts, limits, unarmed
        signals and the freeze, if any."""
        self._poll_hook()
        with self._lock:
            return {"counts": dict(self.counts), "unarmed": list(self.unarmed),
                    "limits": {s: self.limit(s) for s in self.limits},
                    "tainted": bool(getattr(self.taint, "tainted", False)),
                    "frozen": dict(self.frozen) if self.frozen else None}

    def close(self) -> None:
        """The session ended: its counts are kept for the next measurement."""
        s = self.summary()
        self._append(COUNTS_LOG, {"at": _iso(self.clock()), "agent": self.agent,
                                  "session": self.session, "tainted": s["tainted"],
                                  "frozen": (s["frozen"] or {}).get("code"), **s["counts"]})

    def _append(self, name: str, row: Mapping[str, Any]) -> bool:
        """Append ``row`` to ``name`` (True: written; False: said in the log)."""
        if self.state is None:
            LOG.warning(json.dumps({"breaker_unrecorded": name, "why": "no state directory"}))
            return False
        return append(Path(self.state), name, row)


def append(state: Path, name: str, row: Mapping[str, Any]) -> bool:
    """Append ``row`` to ``<state>/agent-sessions/<name>``: the folder made group-writable in
    the shared state root (``file_modes.keep_shared``), so the API, the CLI and the alarms all
    reach it. False (and said in the log) when it cannot be written."""
    from operating.file_modes import keep_shared
    try:
        folder = Path(state) / SECURITY_DIR
        if not folder.is_dir():
            folder.mkdir(parents=True, exist_ok=True)
            keep_shared(folder, 0o700)
        path = folder / name
        with path.open("a", encoding="utf-8") as out:
            out.write(json.dumps(dict(row), sort_keys=True) + "\n")
        keep_shared(path, 0o600)
        return True
    except OSError as error:
        LOG.warning(json.dumps({"breaker_unrecorded": name, "why": type(error).__name__}))
        return False


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="seconds") \
        .replace("+00:00", "Z")


# --------------------------------------------------------------------------- Admin issue

def _rows(path: Path) -> list[dict[str, Any]]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _freeze_key(row: Mapping[str, Any]) -> tuple[str, str]:
    """Legacy records without an id can only lift legacy freezes."""
    return str(row.get("session")), str(row.get("freeze_id", ""))


def alarm_check(state: Path, now: datetime) -> Optional[dict[str, Any]]:
    """``session_frozen`` (``operating.ops_alarms``): high while a session frozen in the last
    ``ISSUE_HOURS`` has not been unfrozen; the line names each (session id, agent, why: codes
    only) and the command that lets it go on. No record: no check."""
    from operating.ops_health import _check
    folder = Path(state) / SECURITY_DIR
    try:
        frozen = _rows(folder / FROZEN_LOG)
    except FileNotFoundError:
        return None
    except OSError as error:
        return _check(NAME, None, 0, None, "sessions",
                      f"the frozen-session record cannot be read ({type(error).__name__})")
    try:
        lifted = {_freeze_key(r) for r in _rows(folder / UNFROZEN_LOG)}
    except FileNotFoundError:
        lifted = set()
    except OSError as error:
        return _check(NAME, None, 0, None, "sessions",
                      f"the unfreeze record cannot be read ({type(error).__name__})")
    recent = []
    for row in frozen:
        try:
            at = datetime.fromisoformat(str(row["at"]).replace("Z", "+00:00"))
        except (ValueError, KeyError, TypeError):
            continue
        if (now - at).total_seconds() <= ISSUE_HOURS * 3600 \
                and _freeze_key(row) not in lifted:
            recent.append(row)
    why = [f"{r.get('session')} ({r.get('agent') or 'agent'}: {r.get('code')})"
           for r in recent]
    check = _check(NAME, len(recent), 0, bool(recent), "sessions",
                   (f"{len(recent)} agent session(s) frozen in the last {ISSUE_HOURS} h: "
                    + "; ".join(why[:5]) + ". To let one go on: python3 -m "
                    "operating.session_breaker unfreeze <session> --by <name> --why <text>")
                   if recent else "")
    check["level"] = "high"
    return check


# --------------------------------------------------------------------------- measurement

def measure(rows: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, dict[str, Any]]]:
    """Per agent and signal, the most a normal session (one not frozen) reached and how many
    sessions were measured, from ``session-counts.jsonl`` rows."""
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for row in rows:
        if row.get("frozen") or not row.get("agent"):
            continue
        agent = out.setdefault(str(row["agent"]), {})
        for signal in SIGNALS:
            n = row.get(signal)
            if isinstance(n, int):
                cell = agent.setdefault(signal, {"normal_max": 0, "sessions": 0})
                cell["normal_max"] = max(cell["normal_max"], n)
                cell["sessions"] += 1
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m operating.session_breaker")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("baseline", help="the most normal sessions reached, per agent and "
                                        "signal, from session-counts files (prints JSON)")
    b.add_argument("counts", type=Path, nargs="+")
    u = sub.add_parser("unfreeze", help="let a frozen session go on (its id is in the Admin "
                                        "issue and frozen-sessions.jsonl)")
    u.add_argument("session")
    u.add_argument("--by", required=True)
    u.add_argument("--why", required=True)
    u.add_argument("--state-dir", type=Path, default=Path("/data/plx-state"))
    args = ap.parse_args(argv)
    if args.cmd == "unfreeze":
        folder = args.state_dir / SECURITY_DIR
        try:
            known = {str(r.get("session")): r for r in _rows(folder / FROZEN_LOG)}
        except OSError:
            known = {}
        if args.session not in known:
            print(f"no frozen session {args.session} in {folder / FROZEN_LOG}", file=sys.stderr)
            return 2
        ok = append(args.state_dir, UNFROZEN_LOG, {
            "at": _iso(time.time()), "session": args.session,
            "freeze_id": known[args.session].get("freeze_id", ""), "by": args.by, "why": args.why})
        print("unfrozen: the session goes on at its next call" if ok
              else "not written (see the log)")
        return 0 if ok else 1
    rows = []
    for path in args.counts:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                print(f"unreadable line skipped: {line[:60]!r}", file=sys.stderr)
    print(json.dumps(measure(rows), indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
