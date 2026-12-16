"""Automatic transcription of every Teams meeting a Petra person organises (fully automatic, company-wide, one switch).

Almost nobody starts a transcript by hand (0 of the owner's meetings this year), so the
meetings capture finds none to read. After each meetings capture run this pass switches the
Teams meetings Petra people organise (one-off and recurring, next ``DAYS_AHEAD`` days,
refreshed each run) to record and transcribe on their own.

What Graph allows (the official ``onlineMeeting`` resource and update pages, v1.0 and beta,
read 2026-12-09): ``PATCH /users/{id}/onlineMeetings/{meetingId}`` takes the Booleans
``allowRecording``, ``allowTranscription`` and ``recordAutomatically``. Neither version has a
transcribe-only automatic switch, so the pass sets exactly those three (``DESIRED``).

The one switch is ``PLX_WRITES_LIVE_SYSTEMS`` naming ``onlinemeeting`` (the guard's own
write switch: no second flag); it stays OFF until Vince grants the Teams application access
policy to the admin app (``New-CsApplicationAccessPolicy`` / ``Grant-CsApplicationAccessPolicy
-Global``): on 12-09 Graph answered 403 "No application access policy found" for every
online-meeting call on the owner. With the switch on, the first organiser is read before
anything else; a 403 there stops the pass with the typed reason
``autotranscribe:policy_missing`` (the host's capture alarm carries it) and no write is sent.

Scope and safety:

* only meetings on a tenant person's own calendar that they organise (``is_organizer``), with
  a Teams join URL, not cancelled; an external organiser's meeting (the person is only an
  invitee) is never touched, nor is one whose organiser or any attendee the people-exclusion
  guard cannot clear now (``withheld``);
* a meeting is read first (by join URL); only the switches that differ are written, so a
  meeting already set is left alone (idempotent, not journaled) and a before value Graph did
  not answer is never overwritten;
* an organiser on the opt-out list (``optout``, admin CLI) is skipped entirely; a meeting is
  flipped only if the pass never touched it, once: a journaled meeting is never written again, and
  one that no longer holds what was set is journaled ``turned_off_by_organizer``;
* every write is journaled before it is sent (previous and new values,
  ``<state>/meetings-autotranscribe/journal.jsonl``) and again with its outcome, then read
  back; one that did not stick is ``not_verified``. ``undo`` puts the previous values back,
  only where the meeting still holds what the pass set;
* the one write path is the guarded ``onlinemeeting`` write system
  (``live_source_guard.WRITE_SHAPES``: that PATCH shape, the three Boolean keys only); the
  token is the meetings capture's app (``PLX_MEETINGS_GRAPH_CREDENTIALS``, the app the
  Teams application access policy names). Never retried; a lost
  answer is read back.

A failure is a typed reason (``autotranscribe:...``) in the run report; the host's meetings
summary makes it a partial unit, which the existing capture alarms carry.

Evidence label of tests: ``injected-transport``; live-unverified until
live check ``graph.meeting_autotranscribe`` has a result.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import tempfile
import uuid
from typing import Any, Callable, Mapping

from . import live_source_grammar as grammar
from . import live_source_guard as guard
from .live_source_guard import SourceUnavailable

SYSTEM = "onlinemeeting"
DIR = "meetings-autotranscribe"
JOURNAL_FILE, OPTOUT_FILE = "journal.jsonl", "optout.json"
OPTOUT_SCHEMA = "plx-meeting-autotranscribe-optout/v1"
DAYS_AHEAD = 14
# Writes one run may send; the rest is picked up by the next run (typed reason, never silent).
MAX_WRITES_PER_RUN = 200
WRITE_CAP = "cap:autotranscribe_writes"
THROTTLED = "autotranscribe:throttled"
# One definition of "transcribes on its own" for Graph today (see the docstring).
DESIRED = {"allowRecording": True, "allowTranscription": True, "recordAutomatically": True}
TIME_BUDGET = "cap:time_budget"
_ADDRESS = re.compile(r"[a-z0-9._+'-]{1,64}@[a-z0-9-]{1,63}(?:\.[a-z0-9-]{1,63})+")


class AutotranscribeError(ValueError):
    pass


# ------------------------------------------------------------------ the journal

def _dir(state_dir: str | Path) -> Path:
    return Path(state_dir) / DIR


def _address(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not _ADDRESS.fullmatch(text):
        raise AutotranscribeError("address_invalid")
    return text


def optouts(state_dir: str | Path) -> dict[str, dict[str, Any]]:
    """Organisers who asked not to be switched (address -> when and by whom): skipped
    entirely. A file that cannot be read raises (the pass then writes nothing and says so)."""
    path = _dir(state_dir) / OPTOUT_FILE
    if not path.exists():
        return {}
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        people = document["people"]
        if document.get("schema") != OPTOUT_SCHEMA or not isinstance(people, dict):
            raise ValueError("schema")
        return {_address(k): dict(v) for k, v in people.items() if isinstance(v, dict)}
    except (OSError, ValueError, KeyError, TypeError, AutotranscribeError):
        raise AutotranscribeError("optout_unreadable") from None


def set_optout(state_dir: str | Path, address: str, out: bool, *, by: str,
               now: datetime | None = None) -> bool:
    """Put a person on (or take them off) the opt-out list; True when it changed."""
    address = _address(address)
    people = optouts(state_dir)
    if out and address not in people:
        people[address] = {"at": (now or datetime.now(timezone.utc)).isoformat(),
                           "by": str(by)[:80]}
    elif not out and address in people:
        del people[address]
    else:
        return False
    folder = _dir(state_dir)
    folder.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".optout-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"schema": OPTOUT_SCHEMA, "people": dict(sorted(people.items()))},
                      handle, indent=1, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, folder / OPTOUT_FILE)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return True


def _append(state_dir: str | Path, entry: Mapping[str, Any]) -> None:
    folder = _dir(state_dir)
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / JOURNAL_FILE, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def journal(state_dir: str | Path) -> dict[str, dict[str, Any]]:
    """Each write by id, its phases merged (intent, then result, then undone)."""
    path = _dir(state_dir) / JOURNAL_FILE
    held: dict[str, dict[str, Any]] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                entry = json.loads(line)
                held[entry["id"]] = {**held.get(entry["id"], {}), **entry}
    return held


# ------------------------------------------------------------------ Graph

def _transport(environ: Mapping[str, str], send: Any = None, bearer: Any = None) -> Any:
    from .write_transports import GraphWriteTransport
    # the meetings capture's app (PLX_MEETINGS_GRAPH_CREDENTIALS, default AZURE): the app the
    # tenant's Teams application access policy names, so lookups and writes share one grant
    from .capture_meetings import credential_prefix
    env = {**environ, "PLX_ACTIONS_GRAPH_CREDENTIALS": credential_prefix(environ)}
    return GraphWriteTransport(SYSTEM, env, send=send, bearer=bearer)


def _by_join(api: Any, oid: str, join: str) -> Mapping[str, Any] | None:
    listed = api.get_json(grammar.url(
        "graph.user_online_meetings",
        {"$filter": "JoinWebUrl eq '" + join.replace("'", "''") + "'"}, user=oid))
    found = [m for m in (listed.get("value") or []) if isinstance(m, Mapping)
             and m.get("joinWebUrl") in (join, None)]
    return found[0] if found else None


def _by_id(api: Any, oid: str, meeting_id: str) -> Mapping[str, Any]:
    return api.get_json(grammar.url("graph.user_online_meeting", user=oid, meeting=meeting_id))


def _values(meeting: Mapping[str, Any], keys: Any) -> dict[str, bool] | None:
    """The switches of ``meeting`` as Booleans; None when Graph answered any not as one."""
    out = {k: meeting.get(k) for k in keys}
    return out if all(isinstance(v, bool) for v in out.values()) else None


def _send(transport: Any, oid: str, meeting_id: str, body: Mapping[str, bool]
          ) -> tuple[str, int | None]:
    """(``sent`` | ``refused`` | ``unknown``, status): one request, never retried."""
    url = f"https://{guard.GRAPH_HOST}/v1.0/users/{oid}/onlineMeetings/{meeting_id}"
    try:
        status, _answer = transport({"method": "PATCH", "url": url, "body": dict(body),
                                     "headers": {"Content-Type": "application/json"}},
                                    str(uuid.uuid4()))
    except (OSError, SourceUnavailable):
        return "unknown", None
    return ("sent" if 200 <= status < 300 else "refused"), status


# ------------------------------------------------------------------ the pass

def run_pass(capture: Any, state_dir: str | Path, environ: Mapping[str, str], *,
             out_of_time: Callable[[], bool] = lambda: False, send: Any = None,
             bearer: Any = None, now: datetime | None = None) -> dict[str, Any]:
    """Switch every tenant organiser's upcoming Teams meetings to transcribe on their own.
    ``capture`` is the ``MeetingsCapture`` that just ran (its store, read client and people
    guard). Returns ``{status, reasons, counts}``; a Graph failure never raises."""
    from .capture_meetings import EVENT_KIND, _moment, _new_counts

    counts = {k: 0 for k in ("meetings", "already_on", "patched", "verified", "not_verified",
                             "failed", "withheld", "not_found", "before_unknown", "opted_out",
                             "left_to_organizer")}
    report: dict[str, Any] = {"counts": counts, "reasons": [], "status": "dormant"}
    if SYSTEM not in guard.writes_enabled(environ):
        return report     # the one switch is off: no request, no write
    try:
        skipped = optouts(state_dir)
        touched = {e["meeting"]: e for e in journal(state_dir).values()
                   if e.get("meeting") and e.get("outcome") != "refused"}
    except (AutotranscribeError, ValueError, KeyError, OSError) as exc:
        return {**report, "status": "failed", "reasons": [
            f"autotranscribe:{exc}" if isinstance(exc, AutotranscribeError)
            else "autotranscribe:journal_unreadable"]}
    now = now or datetime.now(timezone.utc)
    horizon = now + timedelta(days=DAYS_AHEAD)
    transport = _transport(environ, send, bearer)
    reasons: set[str] = set()
    todo: dict[str, tuple[datetime, str, Mapping[str, Any]]] = {}
    for unit in capture.store.units(EVENT_KIND.name):
        for record in capture.store.current_records(EVENT_KIND.name, unit):
            row = (record.payload or {}).get("row") if isinstance(record.payload, Mapping) \
                else None
            if not isinstance(row, Mapping) or row.get("is_cancelled") \
                    or row.get("is_organizer") is not True:
                continue
            address = str((row.get("organizer") or {}).get("address") or "").lower()
            join = (row.get("online_meeting") or {}).get("join_url")
            start = _moment(row.get("start"))
            if address in skipped:
                counts["opted_out"] += 1     # the organiser asked not to be switched
                continue
            if address and join and start is not None and now <= start <= horizon:
                # one join URL is one meeting, a series' occurrences included: its first
                if join not in todo or start < todo[join][0]:
                    todo[join] = (start, address, row)
    cache: dict[str, str | None] = {}
    blocked: list[dict[str, Any]] = []
    probed = False
    for join, (_start, address, row) in sorted(todo.items(), key=lambda kv: kv[1][0]):
        if out_of_time():
            reasons.add(TIME_BUDGET)
            break
        counts["meetings"] += 1
        parties = [address, *(p["address"] for p in row.get("attendees") or ()
                              if isinstance(p, Mapping) and p.get("address"))]
        found: set[str] = set()
        oid = capture._organizer(address, cache, _new_counts(), blocked, found)
        reasons |= found
        if oid is None or capture._decides(parties) is not False:
            counts["withheld"] += 1      # excluded, denied, external or undecided: untouched
            continue
        if not probed:
            # the first organiser is read alone: no application access policy (403) stops
            # the pass with its own reason before anything is written
            probed = True
            try:
                _by_join(capture.api, oid, join)
            except SourceUnavailable as exc:
                if getattr(exc, "http_status", None) == 403:
                    return {**report, "status": "blocked",
                            "reasons": ["autotranscribe:policy_missing"]}
        stop = _one(capture.api, transport, state_dir, oid, address, join, counts, reasons,
                    counts["patched"] + counts["failed"] < MAX_WRITES_PER_RUN, touched)
        if stop:
            reasons.add(stop)    # throttled by Graph, or the run's write cap: the next run goes on
            break
    return {**report, "reasons": sorted(reasons), "status": "partial" if reasons else "complete"}


def _one(api: Any, transport: Any, state_dir: str | Path, oid: str, address: str, join: str,
         counts: dict[str, int], reasons: set[str], may_write: bool = True,
         touched: Mapping[str, Mapping[str, Any]] | None = None) -> str | None:
    """Read one meeting and write what differs. Returns the reason that ends the pass (Graph
    throttled the write, or the run's write cap is spent), else None."""
    try:
        meeting = _by_join(api, oid, join)
    except SourceUnavailable as exc:
        counts["failed"] += 1
        reasons.add(f"autotranscribe:read_failed:{getattr(exc, 'http_status', None) or 'net'}")
        return
    if meeting is None or not isinstance(meeting.get("id"), str):
        counts["not_found"] += 1      # a meeting Teams does not list is not ours to guess
        return
    held = (touched or {}).get(meeting["id"])
    if held is not None:
        # Only a meeting never touched is flipped, once: what is on it now is the organiser's
        # choice. One that no longer holds what the pass set is recorded as turned off.
        counts["left_to_organizer"] += 1
        if held.get("phase") != "declined" and _values(meeting, held.get("after") or {}) \
                != held.get("after"):
            _append(state_dir, {"id": held["id"], "phase": "declined",
                                "declined": "turned_off_by_organizer",
                                "at": datetime.now(timezone.utc).isoformat()})
        return None
    before = _values(meeting, DESIRED)
    if before is None:
        counts["before_unknown"] += 1
        reasons.add("autotranscribe:before_unknown")   # never overwrite what was not read
        return
    change = {k: v for k, v in DESIRED.items() if before[k] != v}
    if not change:
        counts["already_on"] += 1
        return
    if not may_write:
        return WRITE_CAP
    entry_id = str(uuid.uuid4())
    _append(state_dir, {"id": entry_id, "phase": "intent", "person": address, "oid": oid,
                        "meeting": meeting["id"], "at": datetime.now(timezone.utc).isoformat(),
                        "before": {k: before[k] for k in change}, "after": change})
    outcome, status = _send(transport, oid, meeting["id"], change)
    counts["patched"] += outcome == "sent"
    try:
        read_back = _values(_by_id(api, oid, meeting["id"]), change)
    except SourceUnavailable:
        read_back = None
    if read_back == change:
        counts["verified"] += 1
        _append(state_dir, {"id": entry_id, "phase": "result", "outcome": "verified",
                            "status": status})
        return None
    if outcome == "sent":
        counts["not_verified"] += 1
        reasons.add("autotranscribe:not_verified")
    else:
        counts["failed"] += 1
        reasons.add(f"autotranscribe:write_{outcome}" + (f":{status}" if status else ""))
    _append(state_dir, {"id": entry_id, "phase": "result", "outcome": outcome,
                        "status": status, "read_back": read_back})
    return THROTTLED if status in (429, 503) else None


# ------------------------------------------------------------------ undo

def undo(api: Any, state_dir: str | Path, environ: Mapping[str, str], *,
         person: str | None = None, send: Any = None, bearer: Any = None) -> dict[str, int]:
    """Put the previous values back on each journaled write (of ``person``, or all), only
    where the meeting still holds what the pass set. Counts only."""
    if SYSTEM not in guard.writes_enabled(environ):
        raise AutotranscribeError("write_not_opened")
    counts = {"undone": 0, "changed_since": 0, "failed": 0, "skipped": 0}
    transport = _transport(environ, send, bearer)
    wanted = _address(person) if person else None
    for entry_id, entry in journal(state_dir).items():
        # a write whose outcome was never recorded (a crash after the intent) is read, not
        # assumed: the check below finds whether it landed
        if entry.get("phase") in ("undone",) or entry.get("outcome") == "refused" \
                or (wanted and entry["person"] != wanted):
            counts["skipped"] += 1
            continue
        try:
            now = _values(_by_id(api, entry["oid"], entry["meeting"]), entry["after"])
        except SourceUnavailable:
            counts["failed"] += 1
            continue
        if now != entry["after"]:
            counts["changed_since"] += 1      # changed by the person or Teams: left alone
            _append(state_dir, {"id": entry_id, "phase": "undone", "undo": "not_as_set"})
            continue
        outcome, _status = _send(transport, entry["oid"], entry["meeting"], entry["before"])
        if outcome != "sent":
            counts["failed"] += 1
            continue
        counts["undone"] += 1
        _append(state_dir, {"id": entry_id, "phase": "undone", "undo": "restored"})
    return counts


# ------------------------------------------------------------------ admin CLI

def main(argv: list[str] | None = None, *, environ: Mapping[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m integrations.meeting_autotranscribe",
        description="Read the journal of the automatic-transcription pass, or undo what it "
                    "changed. The pass itself runs after the meetings capture while "
                    "PLX_WRITES_LIVE_SYSTEMS names onlinemeeting (off by default).")
    parser.add_argument("--state-dir", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="the journal's counts and who opted out")
    for name in ("optout", "optin"):
        sub = commands.add_parser(name, help="skip an organiser entirely" if name == "optout"
                                  else "take an organiser off the opt-out list")
        sub.add_argument("address")
        sub.add_argument("--by", default=os.environ.get("USER", "admin"))
    revert = commands.add_parser("undo", help="put the previous switches back")
    revert.add_argument("--person", default=None)
    args = parser.parse_args(argv)
    env = os.environ if environ is None else environ
    if args.command == "list":
        done: dict[str, int] = {}
        for entry in journal(args.state_dir).values():
            key = entry.get("undo") and "undone" or entry.get("outcome") or entry["phase"]
            done[key] = done.get(key, 0) + 1
        print(json.dumps({"journal": done, "opted_out": sorted(optouts(args.state_dir))}))
        return 0
    if args.command in ("optout", "optin"):
        print(json.dumps({"command": args.command, "changed": set_optout(
            args.state_dir, args.address, args.command == "optout", by=args.by)}))
        return 0
    from .capture_meetings import build_api
    api, _read = build_api(env)
    print(json.dumps(undo(api, args.state_dir, env, person=args.person)))
    return 0


__all__ = ["DESIRED", "run_pass", "journal", "undo", "set_optout", "optouts", "main"]

if __name__ == "__main__":
    raise SystemExit(main())
