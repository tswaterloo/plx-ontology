#!/usr/bin/env python3
"""The box's AWS egress meter, alarm and kill switch (every minute, plx-egress-meter.timer).

Every byte the box sends out of its AWS interface costs money (``price_usd_per_gb`` in
deploy/spark/egress_budget.json, $0.09/GB). 12-04/05 the Spark runs' relay to the box's
Postgres, a warm-up reading the Spark standby and two WAL streams cost ~$50-270/day for
weeks before anyone looked. This makes the cost a number that is read every minute:

* each run samples the interface's transmitted bytes (``/proc/net/dev``) and every
  established TCP socket's ``bytes_acked`` (``ss -tinpH``), each socket's process mapped to
  its systemd unit; a socket's growth since the last sample is charged to its unit. Sockets
  counted: a remote outside the box (the internet, Microsoft, the Sparks' public paths)
  and the clients of the Petra tailnet SOCKS proxy (remote 127.0.0.1:1055: the box's ssh
  tunnels, rsync and spark runs to the Sparks); never the proxy's own leg (it would count
  them twice). What the interface sent beyond the sockets is ``unattributed`` (closed
  sockets, UDP, headers), said, never dropped.
* the pace: bytes over the last 10, 15 and 60 minutes as $/day, and per unit over the
  last hour, each against its budget (``paths``; a unit sending to the tailnet that is not
  listed is ``unlisted``).
* alarm: the 15-minute pace over ``alarm_usd_per_day`` (default $5) -> ``alarm`` in the
  status, read by the in-app pass (``operating.ops_alarms_egress``, mailed to the owner),
  and raised on the host's own list (``unit_alarm.py raise egress-pace``).
* kill switch: the 10-minute pace over ``kill_usd_per_day`` (default $15) -> stop what
  sends bytes that are not owed: the old relay if it is back, a listed path with
  ``kill: true`` (a read path that ran away before) over its own budget whose OWN rate ran
  away (at least RUNAWAY_BPS over the kill window: 12-15 05:55 the restore test's dump
  stream put the box over the line and the Ask's standby tunnel, at its usual ~0.013 MB/s
  (1.1 GB/day against 1.0), was stopped for it: stopping it saved nothing and the Ask read
  the primary; a small path over its budget is alarmed in ``over_budget``), and an ad-hoc
  process (ssh/nc/rsync/scp/socat outside our services) whose OWN rate to the tailnet ran
  away (``runaways``: over 1 MB/s for 5 minutes); a Spark run's own push (spark_test,
  spark_run in its ancestry) is listed in ``exempt``, never ended. A scheduled job (any plx- service, listed or not) is never stopped: its bytes are
  needed anyway and a kill only delays them; over its budget or unlisted, it is named in
  ``over_budget`` and in the alarm. What
  it stopped is in the status and in a critical alarm. A stopped service is held, not
  ended: once the 10-minute pace has stayed under the kill line for ``resume_after_minutes``
  it is started again (``resume_held``; unless someone disabled it meanwhile), and said.
  ``--no-kill`` (or
  ``PLX_EGRESS_NO_KILL=1``) measures and alarms only.

Writes: ``<state>/samples.jsonl`` (the last 3 h of samples, root disk,
/var/lib/plx-ops/egress), ``/data/plx-state/egress/status.json`` (the pace, the units, what
was stopped) and, once an hour, a row in ``/data/scratch/egress-meter.tsv``. Stdlib only,
run as root (``ss -p`` names other users' processes only for root).

    egress_meter.py [--no-kill] [--registry PATH]      one sample + decisions
    egress_meter.py report                             print the status
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

IFACE = os.environ.get("PLX_EGRESS_IFACE", "enp39s0")
# the Petra tailnet's namespace link: everything the box sends to the Sparks (and the Portal
# replica) crosses it, short-lived connections too (it leaves enp39s0 inside WireGuard)
TAILNET_IFACE = os.environ.get("PLX_EGRESS_TAILNET_IFACE", "tsp0")
SOCKS = "127.0.0.1:1055"           # the Petra tailnet's SOCKS proxy (ts_petra_netns)
STATE = Path(os.environ.get("PLX_EGRESS_STATE", "/var/lib/plx-ops/egress"))
STATUS = Path(os.environ.get("PLX_EGRESS_STATUS", "/data/plx-state/egress/status.json"))
TSV = Path(os.environ.get("PLX_EGRESS_TSV", "/data/scratch/egress-meter.tsv"))
NET_DEV = Path("/proc/net/dev")
HELD_FILE = "held.json"   # the services the kill switch stopped, until resume_held starts them
REGISTRY = Path(__file__).resolve().parents[2] / "spark" / "egress_budget.json"
UNIT_ALARM = os.environ.get("PLX_UNIT_ALARM", "/usr/local/lib/plx-ops/unit_alarm.py")
KEEP_SECONDS = 3 * 3600
KILLABLE_COMMS = {"ssh", "nc", "rsync", "scp", "socat"}
# an ad-hoc sender is ended only when ITS OWN rate runs away: at least this many bytes/s
# averaged over RUNAWAY_MINUTES, sending in all but one of those minutes
RUNAWAY_BPS = float(os.environ.get("PLX_EGRESS_RUNAWAY_BPS", "1000000"))
RUNAWAY_MINUTES = 5
# a process whose ancestry runs these is a Spark run's own push: logged, never ended
EXEMPT_ANCESTRY = ("spark_test", "spark_run", "land_shard")
ALWAYS_STOP = ("plx-spark-pg-relay.socket", "plx-spark-pg-relay.service")
TSV_HEAD = "hour_et\tmb_out\tusd_day\ttop_units\n"


def usd_day(bytes_per_s: float, price: float) -> float:
    return bytes_per_s * 86400 / 1e9 * price


def template(unit: str) -> str:
    """``plx-x@a:1.service`` -> ``plx-x@.service`` (the registry lists templates)."""
    return re.sub(r"@[^.]*\.", "@.", unit)


def iface_tx(dev_text: str, iface: str = IFACE) -> int:
    for line in dev_text.splitlines():
        name, _, rest = line.partition(":")
        if name.strip() == iface:
            return int(rest.split()[8])
    raise ValueError(f"interface {iface} not in /proc/net/dev")


def is_egress(local: str, remote: str) -> bool:
    """A socket whose sent bytes leave the box: a remote outside it, or a tailnet SOCKS
    client. Loopback, the proxy's namespace leg (10.201.0.x) and the proxy's own server
    side are not."""
    if remote == SOCKS:
        return True
    host = remote.rsplit(":", 1)[0].strip("[]")
    if local == SOCKS or host.startswith(("127.", "::1", "10.201.0.")) or host in ("::1", "*"):
        return False
    return True


def parse_ss(text: str) -> list[dict[str, Any]]:
    """``ss -tinpH`` -> [{local, remote, pid, comm, acked}] for every socket with a byte count."""
    out: list[dict[str, Any]] = []
    cur: Optional[dict[str, Any]] = None
    for line in text.splitlines():
        if line and not line[0].isspace():
            parts = line.split()
            if len(parts) < 4:
                cur = None
                continue
            local, remote = parts[2], parts[3]   # Recv-Q Send-Q Local Peer (state filtered)
            m = re.search(r'\("([^"]+)",pid=(\d+)', line)
            cur = {"local": local, "remote": remote, "comm": m.group(1) if m else "",
                   "pid": int(m.group(2)) if m else 0, "acked": None}
            out.append(cur)
            continue
        if cur is None:
            continue
        a = re.search(r"bytes_acked:(\d+)", line)
        if a:
            cur["acked"] = int(a.group(1))
        if not cur["comm"]:
            m = re.search(r'\("([^"]+)",pid=(\d+)', line)
            if m:
                cur["comm"], cur["pid"] = m.group(1), int(m.group(2))
    return [s for s in out if s["acked"] is not None]


def unit_of(pid: int, proc: Path = Path("/proc")) -> str:
    """The systemd unit (service or scope) holding ``pid``; '' when it is gone."""
    try:
        cg = (proc / str(pid) / "cgroup").read_text().strip().splitlines()[-1]
    except OSError:
        return ""
    parts = [p for p in cg.split("/") if p.endswith((".service", ".scope", ".socket"))]
    if not parts:
        return ""
    user = next((p for p in cg.split("/") if p.startswith("user@") and p.endswith(".service")), "")
    return ("user:" if user and parts[-1] != user else "") + parts[-1]


def ledgers(reg: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """What units that count their own sent bytes say (``ledger`` in a registry path:
    ``glob`` of status files, the ``*`` being the template's instance, ``sent`` the key of
    the cumulative bytes sent, ``run`` the key that changes when the process restarts).
    A sender that opens a connection per batch (the WAL shipper: one ssh per 2-minute
    batch, done in 6-60 s) is never seen by a once-a-minute socket listing; its own count
    is exact. A status file that cannot be read or has no count is left out (said in the
    status as ``ledger_missing``), never guessed."""
    out: dict[str, dict[str, Any]] = {}
    for name, entry in (reg.get("paths") or {}).items():
        spec = entry.get("ledger")
        if not spec:
            continue
        pattern = str(spec["glob"])
        head, _, tail = pattern.partition("*")
        for path in sorted(Path("/").glob(pattern.lstrip("/"))) if "*" in pattern else [Path(pattern)]:
            text = str(path)
            instance = text[len(head):len(text) - len(tail)] if "*" in pattern else ""
            unit = name.replace("@.", f"@{instance}.") if instance else name
            try:
                got = json.loads(path.read_text())
                sent = int(got[spec["sent"]])
            except (OSError, ValueError, KeyError, TypeError):
                out[unit] = {"missing": True}
                continue
            out[unit] = {"sent": sent, "run": got.get(spec.get("run", "")), "missing": False}
    return out


def sample(dev_text: str, ss_text: str, now: float,
           unit_for: Callable[[int], str] = unit_of, ss_ok: bool = True,
           ledger: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    socks = {}
    for s in parse_ss(ss_text):
        if not is_egress(s["local"], s["remote"]):
            continue
        key = f"{s['local']}>{s['remote']}"
        socks[key] = {"acked": s["acked"], "unit": unit_for(s["pid"]) if s["pid"] else "",
                      "pid": s["pid"], "comm": s["comm"], "tailnet": s["remote"] == SOCKS}
    try:
        tail = iface_tx(dev_text, TAILNET_IFACE)
    except ValueError:
        tail = None
    return {"t": now, "tx": iface_tx(dev_text), "tailnet_tx": tail, "socks": socks,
            "ss_ok": ss_ok, "ledgers": dict(ledger or {})}


def label(s: Mapping[str, Any]) -> str:
    """The name a socket's bytes are charged to: its unit, else its process name."""
    return s["unit"] or f"pid:{s['comm'] or '?'}"


def charge(prev: Mapping[str, Any], cur: Mapping[str, Any]) -> dict[str, Any]:
    """Bytes per unit between two samples, the interface's total, and what neither the
    sockets nor the ledgers explain (``unattributed``).

    A socket seen at both samples is charged its growth. A socket first seen now (or whose
    count went back: its address pair was reused) was opened since the last sample, so all
    it sent is in this interval: it is charged whole, but only when the last listing was
    complete (``ss_ok``) and its count fits in what the interface sent meanwhile; else it
    was open before and missed, and its history is never charged (from here on it is).
    A unit with a ledger (``ledgers``) is charged its own count's growth instead of its
    sockets (never both): a new run (``run`` changed, or the count went back) is charged
    its whole count; with no count at both samples (first seen, unreadable) its sockets are
    charged as any unit's."""
    per: dict[str, int] = {}
    tailnet: dict[str, int] = {}
    pids: dict[str, list[Any]] = {}
    total = max(0, cur["tx"] - prev["tx"])
    # the ledgers first: a unit whose count is known at both samples is charged by it
    led_before = prev.get("ledgers") or {}
    ledger_bytes: dict[str, int] = {}
    for unit, now_l in (cur.get("ledgers") or {}).items():
        was = led_before.get(unit)
        if now_l.get("missing") or was is None or was.get("missing"):
            continue     # no count to compare: its sockets are charged instead
        if now_l.get("run") != was.get("run") or now_l["sent"] < was["sent"]:
            ledger_bytes[unit] = now_l["sent"]   # restarted since: all it counted is new
        else:
            ledger_bytes[unit] = now_l["sent"] - was["sent"]
    for unit, grew in ledger_bytes.items():
        if grew > 0:
            per[unit] = per.get(unit, 0) + grew
            tailnet[unit] = tailnet.get(unit, 0) + grew
    complete = bool(prev.get("ss_ok", False))
    for key, s in cur["socks"].items():
        before = prev["socks"].get(key)
        if before is not None and s["acked"] >= before["acked"]:
            grew = s["acked"] - before["acked"]
        elif complete and s["acked"] <= total:
            grew = s["acked"]    # opened since the last (complete) listing
        else:
            grew = 0             # open before and not listed: its history is unknown
        unit = label(s)
        if grew <= 0 or unit in ledger_bytes:
            continue
        per[unit] = per.get(unit, 0) + grew
        if s["tailnet"]:
            tailnet[unit] = tailnet.get(unit, 0) + grew
            if s["pid"]:
                got = pids.setdefault(str(s["pid"]), [unit, s["comm"], 0])
                got[2] += grew
    a, b = prev.get("tailnet_tx"), cur.get("tailnet_tx")
    tail_total = max(0, b - a) if a is not None and b is not None else None
    return {"t0": prev["t"], "t1": cur["t"], "total": total, "units": per, "tailnet": tailnet,
            "tailnet_total": tail_total, "pids": pids, "ledger": ledger_bytes,
            "unattributed": max(0, total - sum(per.values()))}


def window(charges: Iterable[Mapping[str, Any]], now: float, seconds: float
           ) -> tuple[int, float, dict[str, int], dict[str, int]]:
    """(bytes, seconds covered, per unit, per tailnet unit) of the charges ending in the
    last ``seconds``."""
    total, covered, units, tail = 0, 0.0, {}, {}
    for c in charges:
        if c["t1"] <= now - seconds:
            continue
        total += c["total"]
        covered += c["t1"] - c["t0"]
        for k, v in c["units"].items():
            units[k] = units.get(k, 0) + v
        for k, v in c.get("tailnet", {}).items():
            tail[k] = tail.get(k, 0) + v
    return total, covered, units, tail


def scheduled(unit: str) -> bool:
    """One of our scheduled jobs (a plx- service, system or user): its bytes are needed, so it
    is alarmed when unlisted or over budget, never killed."""
    name = unit.split(":", 1)[-1]
    return name.startswith("plx-") and name.endswith(".service")


def ancestry(pid: int, proc: Path = Path("/proc"), depth: int = 6) -> str:
    """The command lines of ``pid`` and its parents (a few levels), joined."""
    out = []
    for _ in range(depth):
        try:
            out.append((proc / str(pid) / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace"))
            pid = int((proc / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
        if pid <= 1:
            break
    return " | ".join(out)


def runaways(charges: list[Mapping[str, Any]], now: float) -> list[dict[str, Any]]:
    """Processes sending to the tailnet over RUNAWAY_BPS on average for RUNAWAY_MINUTES, in
    all but one of those minutes."""
    recent = [c for c in charges if c["t1"] > now - RUNAWAY_MINUTES * 60]
    if len(recent) < RUNAWAY_MINUTES - 1:
        return []
    covered = sum(c["t1"] - c["t0"] for c in recent)
    seen: dict[str, list[Any]] = {}
    for c in recent:
        for pid, (unit, comm, n) in (c.get("pids") or {}).items():
            got = seen.setdefault(pid, [unit, comm, 0, 0])
            got[2] += n
            got[3] += n >= RUNAWAY_BPS * (c["t1"] - c["t0"]) / 2
    return [{"pid": int(pid), "unit": unit, "comm": comm, "bps": round(n / covered)}
            for pid, (unit, comm, n, busy) in seen.items()
            if covered and n / covered >= RUNAWAY_BPS and busy >= len(recent) - 1]


HOURS_FILE = "unit_hours.json"   # bytes per unit per hour, the last DAY_HOURS + 1 hours
DAY_HOURS = 24


def add_hours(held: Mapping[str, Mapping[str, int]], charge_row: Mapping[str, Any],
              now: float) -> dict[str, dict[str, int]]:
    """``held`` ({hour start: {unit: bytes}}) with one charge's bytes added to its hour; hours
    older than ``DAY_HOURS`` + 1 dropped."""
    out = {h: dict(u) for h, u in held.items() if float(h) > now - (DAY_HOURS + 1) * 3600}
    if charge_row:
        hour = str(int(charge_row["t1"] // 3600 * 3600))
        bucket = out.setdefault(hour, {})
        for unit, n in charge_row["units"].items():
            bucket[unit] = bucket.get(unit, 0) + n
    return out


def day_bytes(held: Mapping[str, Mapping[str, int]], now: float) -> dict[str, int]:
    """Bytes per unit over the last ``DAY_HOURS`` hours (whole hours: the current one counts)."""
    out: dict[str, int] = {}
    for hour, units in held.items():
        if float(hour) > now - DAY_HOURS * 3600:
            for unit, n in units.items():
                out[unit] = out.get(unit, 0) + n
    return out


def judged_by_day(entry: Optional[Mapping[str, Any]]) -> bool:
    """A listed scheduled job whose bytes come in one nightly run (``"judge": "day"`` in its
    registry entry): held to its own ``budget_gb_day`` over the last day, never to a pace
    (12-10: the nightly dump restore test, 8.6 GB in ~50 min, read as $20/day for 50 min and
    held the box alarm on every night while its day stayed inside its budget)."""
    return bool(entry) and entry.get("judge") == "day"


def decide(charges: list[Mapping[str, Any]], now: float, reg: Mapping[str, Any],
           current: Mapping[str, Any], lineage: Callable[[int], str] = ancestry,
           day: Optional[Mapping[str, int]] = None) -> dict[str, Any]:
    """The status: paces, per-unit use against budgets, the alarm and what to stop. ``day``:
    bytes per unit over the last day (``day_bytes``); None: what ``charges`` hold."""
    price = float(reg["price_usd_per_gb"])
    paths = reg["paths"]
    if day is None:
        day = window(charges, now, DAY_HOURS * 3600)[2]
    out: dict[str, Any] = {"checked_at": now, "price_usd_per_gb": price}
    for label, minutes in (("10m", 10), ("15m", 15), ("60m", 60)):
        b, cov, _, _ = window(charges, now, minutes * 60)
        out[f"pace_{label}"] = None if cov < minutes * 60 * 0.8 else round(usd_day(b / cov, price), 2)
        out[f"mb_s_{label}"] = None if not cov else round(b / cov / 1e6, 3)
    b, cov, units, tail = window(charges, now, 3600)
    rows = []
    for unit, n in sorted(units.items(), key=lambda kv: -kv[1]):
        rate = n / cov if cov else 0.0
        entry = paths.get(template(unit.split(":", 1)[-1]))
        budget = None if entry is None else float(entry["budget_gb_day"])
        rows.append({"unit": unit, "mb": round(n / 1e6, 1), "usd_day": round(usd_day(rate, price), 2),
                     "gb_day": round(rate * 86400 / 1e9, 2), "budget_gb_day": budget,
                     "over_budget": budget is not None and rate * 86400 / 1e9 > budget,
                     "tailnet": unit in tail, "listed": entry is not None})
    out["units"] = rows[:25]
    tail_60 = [c.get("tailnet_total") for c in charges if c["t1"] > now - 3600]
    out["tailnet_mb_60m"] = (round(sum(tail_60) / 1e6, 1)
                             if tail_60 and None not in tail_60 else None)   # to the Sparks, all of it
    out["unattributed_mb_60m"] = round(sum(c["unattributed"] for c in charges
                                           if c["t1"] > now - 3600) / 1e6, 1)
    alarm_line = float(reg["alarm_usd_per_day"])
    out["alarm_usd_per_day"], out["kill_usd_per_day"] = alarm_line, float(reg["kill_usd_per_day"])
    # the box's pace without the jobs held to their own day (said beside the whole pace)
    b15, cov15, units15, _ = window(charges, now, 15 * 60)
    by_day = {u for u in units15 if judged_by_day(paths.get(template(u.split(":", 1)[-1])))}
    paced = b15 - sum(units15[u] for u in by_day)
    out["pace_15m_paced"] = (None if cov15 < 15 * 60 * 0.8 else
                             round(usd_day(max(paced, 0) / cov15, price), 2))
    judged = []
    for unit, n in sorted(day.items()):
        entry = paths.get(template(unit.split(":", 1)[-1]))
        if judged_by_day(entry):
            gb = n / 1e9
            judged.append({"unit": unit, "gb_day": round(gb, 2),
                           "budget_gb_day": float(entry["budget_gb_day"]),
                           "over": gb > float(entry["budget_gb_day"])})
    out["day_judged"] = judged
    out["alarm"] = (out["pace_15m_paced"] is not None and out["pace_15m_paced"] > alarm_line) \
        or any(j["over"] for j in judged)
    kill_line = float(reg["kill_usd_per_day"])
    out["kill_due"] = out["pace_10m"] is not None and out["pace_10m"] > kill_line
    stop: list[dict[str, Any]] = []
    # senders over budget or not listed, alarmed whatever the pace (a scheduled job's bytes
    # are needed anyway: it is never killed for them, only named)
    _, cov60, units60, tail60 = window(charges, now, 3600)
    flagged = []
    for unit, n in units60.items():
        name = unit.split(":", 1)[-1]
        entry = paths.get(template(name))
        rate_gb = n / cov60 * 86400 / 1e9 if cov60 else 0.0
        if entry is None and unit in tail60:
            flagged.append(f"{unit} sends to the Sparks and is not in the egress budget")
        elif judged_by_day(entry):
            continue   # held to its day below, never to its hour's pace
        elif entry is not None and rate_gb > float(entry["budget_gb_day"]) > 0:
            flagged.append(f"{unit} {rate_gb:.1f} GB/day over its budget {entry['budget_gb_day']}")
    flagged += [f"{j['unit']} {j['gb_day']:.1f} GB over the last day, over its budget "
                f"{j['budget_gb_day']:g} GB/day" for j in judged if j["over"]]
    out["over_budget"] = sorted(flagged)
    if out["kill_due"]:
        _, cov10, units10, tail10 = window(charges, now, 600)
        for unit, n in sorted(units10.items(), key=lambda kv: -kv[1]):
            name = unit.split(":", 1)[-1]
            entry = paths.get(template(name))
            rate_gb = n / cov10 * 86400 / 1e9 if cov10 else 0.0
            if entry is None:
                continue   # ad-hoc senders: by their own runaway rate, below
            # a kill:true path is ended for its own runaway rate, never for the box's pace
            if entry is not None and entry.get("kill") and rate_gb > float(entry["budget_gb_day"]) \
                    and cov10 and n / cov10 >= RUNAWAY_BPS:
                stop.append({"unit": unit, "why": f"{rate_gb:.1f} GB/day over its budget "
                                                  f"{entry['budget_gb_day']} GB/day"})
        out["exempt"] = []
        for r in runaways(charges, now):
            if scheduled(r["unit"]) or paths.get(template(r["unit"].split(":", 1)[-1])):
                continue   # ours and listed or scheduled: alarmed, never ended
            line = lineage(r["pid"])
            why = f"its own {r['bps'] / 1e6:.1f} MB/s to the Sparks for {RUNAWAY_MINUTES} min, unlisted"
            if any(x in line for x in EXEMPT_ANCESTRY):
                out["exempt"].append({**r, "why": "a Spark run's own push"})
                continue
            stop.append({**r, "why": why})
    out["stop"] = stop
    return out


def systemctl(args: list[str], user: bool = False) -> int:
    if user:   # the user manager of the Workbench login (owner of the repository checkout)
        import pwd
        who = pwd.getpwuid(os.stat(os.environ.get("PLX_EGRESS_USER_HOME_OF", "/data/OntologyProject")).st_uid)
        argv = ["runuser", "-u", who.pw_name, "--", "env", f"XDG_RUNTIME_DIR=/run/user/{who.pw_uid}",
                "systemctl", "--user", *args]
    else:
        argv = ["systemctl", *args]
    try:
        return subprocess.run(argv, capture_output=True, timeout=60).returncode
    except (OSError, subprocess.TimeoutExpired):
        return 1


def enforce(status: dict[str, Any], current: Mapping[str, Any],
            run: Callable[..., int] = systemctl,
            kill: Callable[[int, int], None] = os.kill,
            held: Optional[dict[str, Any]] = None, now: Optional[float] = None) -> list[str]:
    """Carry out ``status['stop']`` (the relay first, if it is back). A service is stopped
    and recorded in ``held`` (``resume_held`` starts it again once the box is calm); a
    process outside a service (a session's scope) is never stopped as a whole: only its
    own ssh/nc/rsync/scp/socat processes sending to the tailnet get SIGTERM."""
    done: list[str] = []
    for unit in ALWAYS_STOP:
        if run(["is-active", "--quiet", unit]) == 0 and run(["stop", unit]) == 0:
            done.append(f"stopped {unit} (the old Spark relay)")
    for item in status["stop"]:
        unit = item["unit"]
        name = unit.split(":", 1)[-1]
        if name.endswith(".service"):
            if run(["stop", name], user=unit.startswith("user:")) == 0:
                done.append(f"stopped {unit}: {item['why']}")
                if held is not None:
                    held[unit] = {"at": time.time() if now is None else now,
                                  "why": item["why"]}
            continue
        pid, comm = item.get("pid"), item.get("comm")
        if pid and comm in KILLABLE_COMMS:   # only that runaway process, never its session
            try:
                kill(pid, signal.SIGTERM)
                done.append(f"ended {comm} pid {pid} in {unit}: {item['why']}")
            except OSError:
                pass
    return done


def resume_held(state: dict[str, Any], now: float, kill_due: bool, resume_s: float,
                run: Callable[..., int] = systemctl) -> list[str]:
    """Start again the services the kill switch stopped (``state['units']``) once the box has
    been under the kill line for ``resume_s``. A kill is a pause, never a permanent stop: 12-13
    and 12-14 near 5 AM ET it stopped plx-ask-standby-tunnel (Restart=always restarts an exit,
    never a stop), and the Ask stayed on the box primary until a person noticed hours later.
    A unit someone disabled meanwhile is left stopped and dropped; one already running is
    dropped; a failed start stays held and is said every run. Mutates ``state``."""
    units = state.setdefault("units", {})
    if kill_due:
        state["last_kill_due_at"] = now
        return []
    last = state.get("last_kill_due_at")
    if not units or (last is not None and now - float(last) < resume_s):
        return []
    out = []
    for unit, info in sorted(units.items()):
        name, user = unit.split(":", 1)[-1], unit.startswith("user:")
        stopped_min = (now - float(info.get("at") or now)) / 60
        if run(["is-active", "--quiet", name], user=user) == 0:
            units.pop(unit)
            out.append(f"{unit} is running again (started by someone else)")
        elif run(["is-enabled", "--quiet", name], user=user) != 0:
            units.pop(unit)
            out.append(f"left {unit} stopped: it is no longer enabled")
        elif run(["start", name], user=user) == 0:
            units.pop(unit)
            out.append(f"started {unit} again after {stopped_min:.0f} min: the box has been "
                       f"under the kill line for {resume_s / 60:g} min (stopped for: "
                       f"{info.get('why')})")
        else:
            info["start_failed_at"] = now
            out.append(f"could not start {unit} again (stopped {stopped_min:.0f} min ago)")
    return out


def load_samples(path: Path) -> list[dict[str, Any]]:
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def write_atomic(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def tsv_row(status: Mapping[str, Any], when: float) -> str:
    hour = time.strftime("%Y-%m-%d %H:00", time.localtime(when))
    top = ", ".join(f"{u['unit']} ${u['usd_day']}" for u in status["units"][:4])
    mb = status["mb_s_60m"] * 3600 if status["mb_s_60m"] is not None else 0
    return f"{hour}\t{mb:.0f}\t{status['pace_60m']}\t{top}\n"


def run_once(no_kill: bool, registry: Path) -> dict[str, Any]:
    os.environ.setdefault("TZ", "America/New_York")
    time.tzset()
    reg = json.loads(registry.read_text())
    now = time.time()
    got = subprocess.run(["ss", "-tinpH", "state", "established"], capture_output=True,
                         text=True, timeout=60)
    led = ledgers(reg)
    cur = sample(NET_DEV.read_text(), got.stdout, now,
                 ss_ok=got.returncode == 0, ledger=led)
    STATE.mkdir(parents=True, exist_ok=True)
    last_path, charges_path = STATE / "last.json", STATE / "charges.jsonl"
    prev = None
    try:
        prev = json.loads(last_path.read_text())
    except (OSError, ValueError):
        pass
    charges = [c for c in load_samples(charges_path) if c["t1"] > now - KEEP_SECONDS]
    new_charge = None
    if prev and cur["tx"] >= prev["tx"] and 0 < now - prev["t"] < 900:
        new_charge = charge(prev, cur)
        charges.append(new_charge)
    write_atomic(charges_path, "".join(json.dumps(c) + "\n" for c in charges), 0o600)
    write_atomic(last_path, json.dumps(cur), 0o600)
    hours_path = STATE / HOURS_FILE
    try:
        held = json.loads(hours_path.read_text())
    except (OSError, ValueError):
        held = None   # a first run (or a lost file): the day is what the charges hold, said
    hours = add_hours(held or {}, new_charge or {}, now)
    write_atomic(hours_path, json.dumps(hours), 0o600)
    status = decide(charges, now, reg, cur, day=None if held is None else day_bytes(hours, now))
    status["day_from"] = "charges (3 h)" if held is None else "hourly tally"
    status["ledger_missing"] = sorted(u for u, v in led.items() if v.get("missing"))
    held_path = STATE / HELD_FILE
    try:
        held = json.loads(held_path.read_text())
        if not isinstance(held, dict) or not isinstance(held.get("units", {}), dict):
            raise ValueError(held_path)
    except (OSError, ValueError):
        held = {"units": {}}
    held.setdefault("units", {})
    status["stopped"] = [] if no_kill or not status["kill_due"] else \
        enforce(status, cur, systemctl, held=held["units"], now=now)
    # every run, kill or not: a unit the switch stopped comes back once the box is calm
    if "resume_after_minutes" in reg:
        status["resumed"] = resume_held(held, now, bool(status["kill_due"]),
                                        float(reg["resume_after_minutes"]) * 60, systemctl)
    else:   # an older registry beside this meter: hold, and say why nothing comes back
        status["resumed"] = [f"{u} held: the registry has no resume_after_minutes"
                             for u in sorted(held["units"])]
    write_atomic(held_path, json.dumps(held), 0o600)
    status["held"] = sorted(held["units"])
    prior = {}
    try:
        prior = json.loads(STATUS.read_text())
    except (OSError, ValueError):
        pass
    status["stopped_log"] = (status["stopped"] and
                             [{"at": now, "what": status["stopped"]}] or []) + \
        (status["resumed"] and [{"at": now, "what": status["resumed"]}] or []) + \
        list(prior.get("stopped_log") or [])[:20]
    write_atomic(STATUS, json.dumps(status, indent=1))
    if status["alarm"] or status["stopped"] or status["resumed"]:
        msg = (f"box egress at ${status['pace_15m_paced']}/day (15 min, without the jobs held to "
               f"their own day budget; ${status['pace_15m']}/day with them), over "
               f"${reg['alarm_usd_per_day']}/day; top: "
               + ", ".join(f"{u['unit']} ${u['usd_day']}" for u in status["units"][:3]))
        if status["stopped"]:
            msg += "; kill switch: " + "; ".join(status["stopped"])
        if status["resumed"]:
            msg += "; after the kill switch: " + "; ".join(status["resumed"])
        if status["over_budget"]:
            msg += "; over budget or unlisted: " + "; ".join(status["over_budget"])
        subprocess.run([sys.executable, UNIT_ALARM, "raise", "egress-pace", msg],
                       capture_output=True, timeout=60)
    hour_key = time.strftime("%Y-%m-%d %H", time.localtime(now))
    mark = STATE / "tsv_hour"
    if (mark.read_text() if mark.exists() else "") != hour_key and status["pace_60m"] is not None:
        if not TSV.exists():
            write_atomic(TSV, TSV_HEAD)
        with TSV.open("a") as f:
            f.write(tsv_row(status, now))
        mark.write_text(hour_key)
    return status


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", nargs="?", default="sample", choices=("sample", "report"))
    ap.add_argument("--no-kill", action="store_true")
    ap.add_argument("--registry", type=Path, default=REGISTRY)
    a = ap.parse_args(argv)
    if a.cmd == "report":
        print(STATUS.read_text())
        return 0
    status = run_once(a.no_kill or os.environ.get("PLX_EGRESS_NO_KILL") == "1", a.registry)
    print(f"egress: 10m ${status['pace_10m']}/day, 15m ${status['pace_15m']}/day, "
          f"60m ${status['pace_60m']}/day; alarm={status['alarm']}; stopped={status['stopped']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
