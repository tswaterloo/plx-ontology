"""Egress firewall for the services that read business data and run models (security plan
v3 L4, step 3): one nftables table, ``inet plx_egress``, matching their sockets by OS user
(``uids``) and by systemd unit (``units``: the unit's cgroup, resolved when the table is
loaded; a unit started again gets a new cgroup, so each listed unit re-applies the table
after it starts: ``deploy/egress/README.md``).

Modes (``deploy/egress/egress.json``; ``mode`` for the users, ``units_mode`` for the units,
which are enforced only once they run with the proxy in their environment):

* ``log``: every new outbound connection of a listed user or unit that is not loopback is
  logged (kernel log, prefix ``plx-egress <who> ``) and let through. Read with
  ``python3 deploy/egress/egress_nft.py report --since '2 hours ago'``.
* ``enforce``: the same connections are logged and dropped, except loopback (the egress
  proxy ``egress_proxy.py`` and the local tunnels live there) and the destinations listed
  under ``direct`` (address ranges a service reaches without the proxy). Everything else
  leaves through the proxy, which admits only ``allowlist.json``'s names.

Rollback (one command, tested before any apply): ``sudo nft delete table inet plx_egress``
(``rollback``). Nothing else on the host is touched: the table is ours alone, at a priority
after the existing filter tables, and it only drops in ``enforce`` mode.

  sudo python3 deploy/egress/egress_nft.py render|apply|rollback|status [--mode log|enforce]
  python3 deploy/egress/egress_nft.py report [--since '2 hours ago']
"""
from __future__ import annotations

import argparse
import collections
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "egress.json"
TABLE = "plx_egress"
PREFIX = "plx-egress"


def load(path: Path = CONFIG) -> dict[str, Any]:
    cfg = json.loads(path.read_text(encoding="utf-8"))
    if cfg.get("mode") not in ("log", "enforce"):
        raise SystemExit(f"egress.json: mode must be log or enforce, not {cfg.get('mode')!r}")
    return cfg


def _cgroup(unit: str) -> str | None:
    """The unit's cgroup path (without the leading /) while it is active, else None."""
    out = subprocess.run(["systemctl", "show", unit, "-p", "ControlGroup", "-p",
                          "ActiveState", "--value"], capture_output=True, text=True,
                         timeout=10).stdout.split("\n")
    # --value prints in property order: ControlGroup, ActiveState
    cg, state = (out + ["", ""])[:2]
    return cg.strip().lstrip("/") or None if state.strip() == "active" else None


def _tag(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.@-]", "_", name)[:40]


def render(cfg: dict[str, Any], mode: str | None = None) -> tuple[str, list[str]]:
    """The table's text and the listed units left out (not active now)."""
    mode = mode or cfg["mode"]
    # the units follow their own mode (``units_mode``, default the table's): a unit is
    # enforced only once it runs with the proxy in its environment
    unit_mode = cfg.get("units_mode") or mode
    if unit_mode not in ("log", "enforce"):
        raise SystemExit(f"egress.json: units_mode must be log or enforce, not {unit_mode!r}")
    direct4 = [d for d in cfg.get("direct") or () if ":" not in d]
    direct6 = [d for d in cfg.get("direct") or () if ":" in d]
    who: list[tuple[str, str, str]] = []
    for uid in cfg.get("uids") or ():
        who.append((f'meta skuid "{uid}"', f"u:{uid}", mode))
    skipped = []
    for unit in cfg.get("units") or ():
        cg = _cgroup(unit)
        if cg is None:
            skipped.append(unit)
            continue
        level = cg.count("/") + 1
        who.append((f'socket cgroupv2 level {level} "{cg}"', f"s:{unit}", unit_mode))
    lines = [f"table inet {TABLE} {{",
             "  chain out {",
             "    type filter hook output priority filter + 10; policy accept;",
             '    oifname "lo" accept',
             "    ct state established,related accept"]
    for i, (match, _, _) in enumerate(who):
        lines.append(f"    {match} jump w{i}")
    lines.append("  }")
    for i, (_, tag, m) in enumerate(who):
        verdict = "drop" if m == "enforce" else "accept"
        lines += [f"  chain w{i} {{",
                  "    ip daddr 127.0.0.0/8 accept",
                  "    ip6 daddr ::1 accept"]
        if direct4:
            lines.append(f"    ip daddr {{ {', '.join(direct4)} }} accept")
        if direct6:
            lines.append(f"    ip6 daddr {{ {', '.join(direct6)} }} accept")
        lines += [f'    log prefix "{PREFIX} {m} {_tag(tag)} " level info flags skuid',
                  f"    {verdict}",
                  "  }"]
    lines.append("}")
    return "\n".join(lines) + "\n", skipped


def _nft(args: Sequence[str], text: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["nft", *args], input=text, capture_output=True, text=True,
                          timeout=30)


def apply(cfg: dict[str, Any], mode: str | None = None) -> dict[str, Any]:
    """Check, then replace the table in one transaction (the delete and the add together)."""
    text, skipped = render(cfg, mode)
    exists = _nft(["list", "table", "inet", TABLE]).returncode == 0
    full = (f"delete table inet {TABLE}\n" if exists else "") + text
    check = _nft(["-c", "-f", "-"], full)
    if check.returncode != 0:
        raise SystemExit(f"nft refused the table (nothing changed): {check.stderr.strip()}")
    done = _nft(["-f", "-"], full)
    if done.returncode != 0:
        raise SystemExit(f"nft apply failed: {done.stderr.strip()}")
    return {"applied": mode or cfg["mode"], "skipped_inactive_units": skipped}


def rollback() -> dict[str, Any]:
    if _nft(["list", "table", "inet", TABLE]).returncode != 0:
        return {"rollback": "no table"}
    done = _nft(["delete", "table", "inet", TABLE])
    if done.returncode != 0:
        raise SystemExit(f"rollback failed: {done.stderr.strip()}")
    return {"rollback": "table deleted"}


_LINE = re.compile(rf"{PREFIX} (\w+) (\S+) .*?DST=(\S+) .*?PROTO=(\w+)(?: .*?DPT=(\d+))?")


def report(since: str) -> dict[str, Any]:
    """Who went where, from the kernel log (counts per mode, who, destination, port)."""
    out = subprocess.run(["journalctl", "-k", "--since", since, "--no-pager", "-o", "cat",
                          "--grep", PREFIX], capture_output=True, text=True, timeout=120)
    counts: collections.Counter = collections.Counter()
    for line in out.stdout.splitlines():
        m = _LINE.search(line)
        if m:
            counts[(m.group(1), m.group(2), m.group(3), m.group(4), m.group(5) or "")] += 1
    return {"since": since, "lines": sum(counts.values()),
            "by_destination": [{"mode": k[0], "who": k[1], "dst": k[2], "proto": k[3],
                                "port": k[4], "n": n} for k, n in counts.most_common()]}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("command", choices=("render", "apply", "rollback", "status", "report"))
    ap.add_argument("--mode", choices=("log", "enforce"))
    ap.add_argument("--since", default="2 hours ago")
    a = ap.parse_args(argv)
    if a.command == "render":
        text, skipped = render(load(), a.mode)
        sys.stdout.write(text)
        if skipped:
            sys.stderr.write(f"not active, left out: {', '.join(skipped)}\n")
        return 0
    if a.command == "rollback":
        got = rollback()
    elif a.command == "apply":
        got = apply(load(), a.mode)
    elif a.command == "status":
        listed = _nft(["list", "table", "inet", TABLE])
        got = {"table": listed.returncode == 0,
               "mode": ("enforce" if " drop" in listed.stdout else "log")
               if listed.returncode == 0 else None}
    else:
        got = report(a.since)
    sys.stdout.write(json.dumps(got, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
