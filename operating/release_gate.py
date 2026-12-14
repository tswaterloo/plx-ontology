"""The release stability gate: a broken alarm that opens within an hour of a deploy blocks landings.

12-13: after each deploy, any NEW broken alarm within 60 minutes is reported
against that release and blocks further landings until it is fixed or the release is rolled
back. The lander (``deploy/ops/lander/batch_land.sh``) asks ``check`` before it takes a
batch:

* the release is the one ``/data/plx-releases/current`` names; it went live when that link
  was switched (the link's own change time);
* broken means the reliability page's ``open`` list (``operating.ops_alarms.read_status``:
  one incident per failing job, quality scores and items waiting on a person apart); an
  incident is new for the release when any of its alarms (the lead or one in ``also``)
  opened in the hour after the switch;
* it blocks while that incident is still open; it clears when the incident closes (fixed),
  when another release is switched in (rolled back or replaced: that release gets its own
  hour), or when a person records why it is not the release's doing (``ack``: the key, the
  release and the reason, kept in the state dir with who and when).

When the alarm checks are not running nothing can be judged: that blocks too (fail closed),
said as that. A gate that cannot run at all (this module broken or missing its imports in the
live release) also holds every landing: the lander treats any exit but 0 as closed and its
stall watch alarms a person. The way out is the release tool, never a landing: roll the live
release back (``plx-release switch <previous release>``, then ``plx-release restart``), which
gives the gate the previous code and starts a new hour for that release. ``check`` writes ``<state>/release-gate/status.json`` and exits 0 (open) or 3
(blocked), printing one line per blocking incident.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

WINDOW = timedelta(minutes=60)
CURRENT = Path(os.environ.get("PLX_CURRENT", "/data/plx-releases/current"))
GATE_DIR = "release-gate"


def _parse(value: Any) -> Optional[datetime]:
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else None


def live_release(current: Path = CURRENT) -> tuple[Optional[str], Optional[datetime]]:
    """(release name, when its link was switched) or (None, None) when unreadable."""
    try:
        name = os.readlink(current)
        at = datetime.fromtimestamp(os.lstat(current).st_mtime, timezone.utc)
    except OSError:
        return None, None
    return Path(name).name, at


def _acks(state: Path) -> list[dict[str, Any]]:
    try:
        got = json.loads((state / GATE_DIR / "acks.json").read_text())
        return [a for a in got if isinstance(a, dict)] if isinstance(got, list) else []
    except (OSError, ValueError):
        return []


def judge(status: dict[str, Any], release: Optional[str], switched: Optional[datetime],
          acks: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
    """The gate's verdict over a read_status result."""
    out: dict[str, Any] = {"release": release, "switched_at": switched.isoformat() if switched else None,
                           "checked_at": now.isoformat(), "new": [], "acked": []}
    if release is None or switched is None:
        return {**out, "blocked": True, "why": "the live release link cannot be read"}
    if not status.get("running"):
        return {**out, "blocked": True,
                "why": "the alarm checks are not running: nothing can be judged"}
    end = switched + WINDOW
    acked = {a.get("key") for a in acks if a.get("release") == release and a.get("why")}
    for inc in status.get("open") or []:
        members = [inc] + [a for a in inc.get("also") or [] if isinstance(a, dict)]
        fresh = [m for m in members
                 if (at := _parse(m.get("opened_at"))) is not None and switched <= at <= end]
        if not fresh:
            continue
        keys = {m.get("key") for m in members}
        row = {"key": inc.get("key"), "level": inc.get("level"), "line": inc.get("line"),
               "opened_at": min(str(m.get("opened_at")) for m in fresh)}
        (out["acked"] if keys & acked else out["new"]).append(row)
    out["blocked"] = bool(out["new"])
    out["why"] = (f"{len(out['new'])} broken alarm(s) opened within 60 min of release {release}"
                  if out["new"] else "")
    out["window_open"] = now <= end
    return out


def check(state: Path, now: Optional[datetime] = None, current: Path = CURRENT) -> dict[str, Any]:
    from operating.ops_alarms import read_status
    now = now or datetime.now(timezone.utc)
    release, switched = live_release(current)
    verdict = judge(read_status(state, now), release, switched, _acks(state), now)
    d = state / GATE_DIR
    try:
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f".status.{os.getpid()}"
        tmp.write_text(json.dumps(verdict, indent=1, sort_keys=True))
        os.replace(tmp, d / "status.json")
    except OSError as exc:
        verdict["record"] = f"not written: {type(exc).__name__}"
    return verdict


def ack(state: Path, key: str, release: str, why: str) -> None:
    """Record that ``key`` is not ``release``'s doing, with the reason and the OS account that
    said so (read from the process, never typed)."""
    if not why.strip():
        raise ValueError("an acknowledgement needs the reason")
    import getpass
    by = f"{getpass.getuser()} (uid {os.getuid()})"
    d = state / GATE_DIR
    d.mkdir(parents=True, exist_ok=True)
    acks = _acks(state)
    acks.append({"key": key, "release": release, "why": why.strip(), "by": by,
                 "at": datetime.now(timezone.utc).isoformat()})
    tmp = d / f".acks.{os.getpid()}"
    tmp.write_text(json.dumps(acks, indent=1))
    os.replace(tmp, d / "acks.json")


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--state-dir", type=Path, required=True)
    a = sub.add_parser("ack", help="record why a new alarm is not the release's doing")
    a.add_argument("--state-dir", type=Path, required=True)
    a.add_argument("--key", required=True)
    a.add_argument("--release", required=True)
    a.add_argument("--why", required=True)
    args = p.parse_args(argv)
    if args.cmd == "ack":
        ack(args.state_dir, args.key, args.release, args.why)
        return 0
    v = check(args.state_dir)
    if v["blocked"]:
        print(f"release gate: landings held: {v['why']}")
        for row in v["new"]:
            print(f"  {row['key']} ({row['level']}, opened {row['opened_at']}): {str(row['line'])[:200]}")
        return 3
    print(f"release gate: open (release {v['release']}"
          + (", inside its first hour" if v.get("window_open") else "") + ")")
    return 0


if __name__ == "__main__":
    sys.exit(main())
