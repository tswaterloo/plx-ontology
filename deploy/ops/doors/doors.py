#!/usr/bin/env python3
"""The doors around the keys, as host changes that are built and tested but applied only by an
operator: each item has a check (blockers), a plan (the dry run), apply, verify and undo.

USAGE (as root on the box; `plan`, `check` and `verify` change nothing)
    sudo python3 deploy/ops/doors/doors.py <item> check|plan|apply|verify|undo-plan|undo [--yes]

ITEMS (docs/data-protection-doors.md)
    imds      only root and the API's user reach the instance metadata credentials (nftables)
    hygiene   no core dumps on the host; key holders (API, Postgres, sealed search) never dump,
              Postgres and sealed search never swap (systemd drop-ins + one sysctl file)
    swap      swap in compressed memory (zram) instead of the plain swap file: no page reaches a
              volume, and a swap-in is not an EBS read
    pglog     the Postgres log privacy settings (zzz-plx-log-privacy.conf) installed + reloaded
    handover  the coding-agent user loses passwordless sudo, root-equivalent groups, Postgres
              superuser, plx_rls_full, its Postgres peer maps and the operator door

Every file it writes is backed up first under /var/lib/plx-doors/<item>/ (the first original
is kept across re-applies); `undo` restores exactly those files and runs the item's reverse
commands. `apply` refuses while `check` reports a blocker, and refuses without --yes. Each
applied or undone step is appended to /var/log/plx-doors.log.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
from pathlib import Path
import pwd
import grp
import re
import shlex
import shutil
import subprocess
import sys
from typing import Callable, Optional, Sequence

HERE = Path(__file__).resolve().parent
FILES = HERE / "files"
REPO = HERE.parents[2]
PG_PRIVACY_CONF = REPO / "deploy" / "ops" / "host" / "postgres" / "zzz-plx-log-privacy.conf"
SECRETS_MAP = REPO / "deploy" / "aws_secrets" / "secrets-map.json"
STATE = Path("/var/lib/plx-doors")
LOG = Path("/var/log/plx-doors.log")
SYSTEMD = "/etc/systemd/system"
IMDS_V4, IMDS_V6 = "169.254.169.254", "fd00:ec2::254"
IMDS_TABLE = ("inet", "plx_imds")
NFT_FILE = "/etc/plx/doors/imds-guard.nft"
IMDS_UNIT = "plx-imds-guard.service"
SWAP_UNIT = "plx-zram-swap.service"
SWAP_DEV = "zram0"
SYSCTL_FILE = "/etc/sysctl.d/60-plx-no-core.conf"
PG_CONF_D = "/etc/postgresql/17/main/conf.d"
PG_IDENT = "/etc/postgresql/17/main/pg_ident.conf"
DOOR_POLICY = "/etc/plx/operator-door.json"      # operating/crypto/reveal.py DEFAULT_POLICY
FULL_ROLE = "plx_rls_full"                        # operating/pg/rls.py's full-access role
# groups that make a user root (or let it read every disk or the password hashes)
ROOT_GROUPS = ("sudo", "admin", "wheel", "lxd", "docker", "disk", "shadow")
# predefined Postgres roles that read or write everything or run server programs
PG_WIDE_ROLES = ("pg_read_all_data", "pg_write_all_data", "pg_execute_server_program",
                 "pg_read_server_files", "pg_write_server_files")
PROBE = (
    "import sys,urllib.request,urllib.error\n"
    "o=urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
    "r=urllib.request.Request(sys.argv[1],method='PUT',"
    "headers={'X-aws-ec2-metadata-token-ttl-seconds':'60'})\n"
    "try:\n x=o.open(r,timeout=3);x.read();print('reached',x.status)\n"
    "except urllib.error.HTTPError as e:print('reached',e.code)\n"
    "except Exception as e:print('refused',type(e).__name__)\n")


class Refused(Exception):
    """A step the tool will not take; the message says why and what to do."""


@dataclasses.dataclass
class Act:
    """One step. Exactly one of: ``text`` (write ``path``), ``remove`` (remove ``path``),
    ``argv`` (run), ``sql`` (run in Postgres as a superuser), ``restore`` (put back every
    backed-up file of the item). ``expect`` checks a command's output and returns a problem."""
    what: str
    path: Optional[str] = None
    text: Optional[str] = None
    mode: int = 0o644
    remove: bool = False
    argv: Optional[list[str]] = None
    sql: Optional[str] = None
    restore: bool = False
    ok_codes: tuple[int, ...] = (0,)
    expect: Optional[Callable[[str], Optional[str]]] = None
    put_back_on_fail: bool = False      # a failed check puts every written file back at once

    def show(self) -> str:
        if self.text is not None:
            return f"write {self.path} (mode {self.mode:o}): {self.what}"
        if self.remove:
            return f"remove {self.path}: {self.what}"
        if self.argv is not None:
            return f"run {shlex.join(self.argv)}: {self.what}"
        if self.sql is not None:
            return f"sql {self.sql}: {self.what}"
        return f"restore the backed-up files: {self.what}"


class Host:
    """Where the steps act. Tests point ``root`` at a temporary tree, swap the command runner
    and give Postgres a DSN; on the box everything is the real path as root."""

    def __init__(self, root: Path = Path("/"), state: Path = STATE, log: Path = LOG,
                 runner: Optional[Callable[[list[str]], subprocess.CompletedProcess]] = None,
                 psql: Optional[list[str]] = None,
                 passwd: Optional[Callable[[str], pwd.struct_passwd]] = None,
                 groups: Optional[Callable[[], list[grp.struct_group]]] = None):
        self.root, self.state, self.log = Path(root), Path(state), Path(log)
        self._runner = runner
        self.psql = psql or ["runuser", "-u", "postgres", "--", "psql", "-X", "-At",
                             "-v", "ON_ERROR_STOP=1", "-d", "postgres"]
        self.passwd = passwd or pwd.getpwnam
        self.groups = groups or grp.getgrall
        self.live = self.root == Path("/")

    def p(self, path: str) -> Path:
        return self.root / str(path).lstrip("/")

    def run(self, argv: list[str], ok: Sequence[int] = (0,)) -> subprocess.CompletedProcess:
        if self._runner is not None:
            done = self._runner(argv)
        else:
            done = subprocess.run(argv, capture_output=True, text=True)
        if done.returncode not in ok:
            raise Refused(f"{shlex.join(argv)} exited {done.returncode}: "
                          f"{(done.stderr or done.stdout or '').strip()[:400]}")
        return done

    def sql(self, statement: str) -> str:
        return self.run([*self.psql, "-c", statement]).stdout.strip()

    def uid(self, user: str) -> int:
        try:
            return self.passwd(user).pw_uid
        except KeyError:
            raise Refused(f"no such user: {user}") from None


# ----------------------------------------------------------------------- backups and journal

def _manifest_path(host: Host, item: str) -> Path:
    return host.state / item / "manifest.json"


def _manifest(host: Host, item: str) -> dict:
    path = _manifest_path(host, item)
    return json.loads(path.read_text()) if path.is_file() else {}


def _backup(host: Host, item: str, path: str) -> None:
    """Keep the first original of ``path`` (or that it did not exist) before the item touches it."""
    manifest = _manifest(host, item)
    if path in manifest:
        return
    target = host.p(path)
    entry: dict = {"existed": target.exists()}
    if entry["existed"]:
        store = host.state / item / "files" / str(len(manifest))
        store.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target, store)
        st = target.stat()
        entry.update(backup=str(store.relative_to(host.state / item)), mode=st.st_mode & 0o7777,
                     uid=st.st_uid, gid=st.st_gid)
    manifest[path] = entry
    out = _manifest_path(host, item)
    out.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(out.parent, 0o700)
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(manifest, indent=1, sort_keys=True))
    os.replace(tmp, out)


def _restore(host: Host, item: str) -> list[str]:
    done = []
    manifest = _manifest(host, item)
    for path, entry in sorted(manifest.items()):
        target = host.p(path)
        if entry["existed"]:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".plx-doors")
            shutil.copy2(host.state / item / entry["backup"], tmp)
            os.chmod(tmp, entry["mode"])
            if host.live:
                os.chown(tmp, entry["uid"], entry["gid"])
            os.replace(tmp, target)
            done.append(f"restored {path}")
        elif target.exists() or target.is_symlink():
            target.unlink()
            done.append(f"removed {path} (it did not exist before)")
    _manifest_path(host, item).unlink(missing_ok=True)
    return done


def _journal(host: Host, item: str, line: str) -> None:
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    who = os.environ.get("SUDO_USER") or pwd.getpwuid(os.getuid()).pw_name
    for path in (host.log, host.state / item / "journal.log"):
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{stamp} {who} {item}: {line}\n")


def execute(host: Host, item: str, acts: list[Act]) -> None:
    for act in acts:
        try:
            _step(host, item, act)
        except Refused as error:
            if not act.put_back_on_fail:
                raise
            for line in _restore(host, item):
                _journal(host, item, line)
            raise Refused(f"{error} (the files this item wrote are back as they were; "
                          "commands already run are not undone)") from None
        _journal(host, item, act.show())


def _step(host: Host, item: str, act: Act) -> None:
    if act.text is not None:
        _backup(host, item, act.path)
        target = host.p(act.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        # an existing file keeps its owner and mode (pg_ident.conf is postgres's, the
        # door policy is read by its callers); a new one is root's with act.mode
        old = target.stat() if target.exists() else None
        tmp = target.with_name(target.name + ".plx-doors")
        tmp.write_text(act.text)
        os.chmod(tmp, (old.st_mode & 0o7777) if old else act.mode)
        if host.live:
            os.chown(tmp, old.st_uid if old else 0, old.st_gid if old else 0)
        os.replace(tmp, target)
    elif act.remove:
        _backup(host, item, act.path)
        host.p(act.path).unlink(missing_ok=True)
    elif act.argv is not None:
        out = host.run(act.argv, act.ok_codes).stdout
        problem = act.expect(out) if act.expect else None
        if problem:
            raise Refused(f"{act.what}: {problem}")
    elif act.sql is not None:
        out = host.sql(act.sql)
        problem = act.expect(out) if act.expect else None
        if problem:
            raise Refused(f"{act.what}: {problem}")
    else:
        for line in _restore(host, item):
            _journal(host, item, line)


# ------------------------------------------------------------------------------- helpers

def _render(template: str, values: dict[str, str]) -> str:
    out = template
    for key, value in values.items():
        out = out.replace(f"@{key}@", value)
    left = re.findall(r"@[A-Z_]+@", out)
    if left:
        raise Refused(f"template placeholders without a value: {sorted(set(left))}")
    return out


def _read(host: Host, path: str) -> Optional[str]:
    try:
        return host.p(path).read_text()
    except FileNotFoundError:
        return None


def _record(host: Host, path: str, what: str, text: str) -> list[Act]:
    """A record of the state before the first apply; a re-apply keeps the first record (it
    would otherwise record the applied state as "before")."""
    if _read(host, path) is not None:
        return []
    return [Act(what, path=path, text=text, mode=0o600)]


def _member_groups(host: Host, user: str) -> list[str]:
    primary = host.passwd(user).pw_gid
    return sorted(g.gr_name for g in host.groups() if user in g.gr_mem or g.gr_gid == primary)


def _readable_by(path: Path, uid: int, gids: set[int]) -> bool:
    try:
        st = path.stat()
    except OSError:
        return False
    if st.st_uid == uid:
        return bool(st.st_mode & 0o400)
    if st.st_gid in gids:
        return bool(st.st_mode & 0o040)
    return bool(st.st_mode & 0o004)


def _unit_users(host: Host) -> dict[str, str]:
    """Every loaded service and the user it runs as (root when none is named)."""
    listing = host.run(["systemctl", "list-units", "--type=service", "--all", "--no-legend",
                        "--plain"]).stdout
    units = [line.split()[0] for line in listing.splitlines() if line.split()]
    units = [u for u in units if u.endswith(".service")]
    users: dict[str, str] = {}
    for start in range(0, len(units), 200):
        chunk = units[start:start + 200]
        shown = host.run(["systemctl", "show", "-p", "Id,User", *chunk]).stdout
        for block in shown.strip().split("\n\n"):
            fields = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
            if fields.get("Id"):
                users[fields["Id"]] = fields.get("User") or "root"
    return users


# ------------------------------------------------------------------------------------ imds

class Imds:
    """Item 1: only root and the allowed users reach the instance metadata service."""
    name = "imds"

    @staticmethod
    def nft_text(uids: Sequence[int], names: Sequence[str]) -> str:
        return _render((FILES / "imds-guard.nft.in").read_text(),
                       {"ALLOWED_UIDS": ", ".join(str(u) for u in sorted(set(uids))),
                        "ALLOWED_NAMES": ", ".join(names)})

    def _uids(self, host: Host, args) -> list[int]:
        return [0, *(host.uid(user) for user in args.allow_user)]

    def check(self, host: Host, args) -> list[str]:
        blockers = []
        if not args.allow_user:
            blockers.append("name the API's user with --allow-user")
        for user in args.allow_user:
            if user == "root":
                continue
            try:
                host.uid(user)
            except Refused as error:
                blockers.append(str(error))
            else:
                if any(g in ROOT_GROUPS for g in _member_groups(host, user)):
                    blockers.append(f"{user} is in a root-equivalent group: it is not a "
                                    "service user")
        return blockers

    def apply(self, host: Host, args) -> list[Act]:
        text = self.nft_text(self._uids(host, args), args.allow_user)
        unit = (FILES / IMDS_UNIT).read_text()
        acts = [Act("the guard's rules", path=NFT_FILE, text=text),
                Act("check the rules parse", argv=["nft", "-c", "-f", NFT_FILE]),
                Act("the unit that loads them at boot", path=f"{SYSTEMD}/{IMDS_UNIT}", text=unit)]
        if args.host_d:
            acts.append(Act("the same unit in host.d, so deploy/ops/host/install.py keeps it",
                            path=f"{args.host_d}/system/{IMDS_UNIT}", text=unit))
        return acts + [Act("pick up the unit", argv=["systemctl", "daemon-reload"]),
                       Act("load the guard now and at every boot",
                           argv=["systemctl", "enable", "--now", IMDS_UNIT])]

    def verify(self, host: Host, args) -> list[str]:
        problems = []
        listed = host.run(["nft", "list", "table", *IMDS_TABLE], ok=(0, 1))
        if listed.returncode != 0:
            return [f"table {' '.join(IMDS_TABLE)} is not loaded"]
        uids = re.findall(r"meta skuid \{ ([0-9, ]+) \}", listed.stdout) or \
            re.findall(r"meta skuid ([0-9]+) accept", listed.stdout)
        want = ", ".join(str(u) for u in sorted(set(self._uids(host, args))))
        if not uids or any(found.strip() != want for found in uids):
            problems.append(f"allowed uids {uids} differ from {want}")
        enabled = host.run(["systemctl", "is-enabled", IMDS_UNIT], ok=(0, 1)).stdout.strip()
        if enabled != "enabled":
            problems.append(f"{IMDS_UNIT} is {enabled or 'unknown'}, so the guard is gone at reboot")
        for user, want_reached in ([(u, True) for u in args.allow_user] +
                                   [(u, False) for u in args.probe_refused]):
            out = host.run(["runuser", "-u", user, "--", "/usr/bin/python3", "-I", "-c", PROBE,
                            f"http://{IMDS_V4}/latest/api/token"], ok=(0, 1)).stdout.strip()
            # an empty or odd answer (no such user, no python) is a problem either way
            if not out.startswith("reached" if want_reached else "refused"):
                problems.append(f"{user}: {out or 'no answer'} "
                                f"(expected {'reached' if want_reached else 'refused'})")
        return problems

    def undo(self, host: Host, args) -> list[Act]:
        return [Act("stop loading the guard at boot", argv=["systemctl", "disable", IMDS_UNIT],
                    ok_codes=(0, 1)),
                Act("remove the guard now", argv=["nft", "delete", "table", *IMDS_TABLE],
                    ok_codes=(0, 1)),
                Act("the rules file, the unit and its host.d copy", restore=True),
                Act("forget the unit", argv=["systemctl", "daemon-reload"])]


# --------------------------------------------------------------------------------- hygiene

class Hygiene:
    """Item 2: no core dumps anywhere; key holders never dump; Postgres and sealed search never swap."""
    name = "hygiene"
    SYSCTLS = ("kernel.core_pattern", "fs.suid_dumpable")
    UNITS = ("plx-api.service", "plx-ingest.service", "postgresql@17-main.service")

    @staticmethod
    def dropins() -> list[tuple[str, str]]:
        base = FILES / "key-hygiene"
        return [(str(p.relative_to(base)), p.read_text()) for p in sorted(base.rglob("*.conf"))]

    def check(self, host: Host, args) -> list[str]:
        return []

    def apply(self, host: Host, args) -> list[Act]:
        before = {k: host.run(["sysctl", "-n", k]).stdout.strip() for k in self.SYSCTLS}
        acts = _record(host, "/etc/plx/doors/sysctl-before.json", "the values before, for undo",
                       json.dumps(before, sort_keys=True) + "\n")
        for rel, text in self.dropins():
            acts.append(Act("key-holder drop-in", path=f"{SYSTEMD}/{rel}", text=text))
            if args.host_d and rel.startswith("plx-"):
                acts.append(Act("its host.d copy (install.py keeps it)",
                                path=f"{args.host_d}/system/{rel}", text=text))
        return acts + [
            Act("no core dumps on the host", path=SYSCTL_FILE,
                text=(FILES / "60-plx-no-core.conf").read_text()),
            Act("apply it now", argv=["sysctl", "-p", SYSCTL_FILE]),
            Act("load the drop-ins (MemorySwapMax applies now, LimitCORE at each unit's next start)",
                argv=["systemctl", "daemon-reload"])]

    def verify(self, host: Host, args) -> list[str]:
        problems = []
        if host.run(["sysctl", "-n", "kernel.core_pattern"]).stdout.strip() != "|/bin/false":
            problems.append("kernel.core_pattern still writes core files")
        if host.run(["sysctl", "-n", "fs.suid_dumpable"]).stdout.strip() != "0":
            problems.append("fs.suid_dumpable is not 0")
        for unit in self.UNITS:
            shown = host.run(["systemctl", "show", "-p", "LimitCORE,MainPID", unit]).stdout
            fields = dict(l.split("=", 1) for l in shown.splitlines() if "=" in l)
            if fields.get("LimitCORE") != "0":
                problems.append(f"{unit}: LimitCORE is {fields.get('LimitCORE')}")
                continue
            pid = fields.get("MainPID", "0")
            limits = _read(host, f"/proc/{pid}/limits") if pid != "0" else None
            if limits and not re.search(r"Max core file size\s+0\s+0", limits):
                problems.append(f"{unit}: configured, live process {pid} keeps its old core "
                                "limit until its next start (pending restart)")
        return problems

    def undo(self, host: Host, args) -> list[Act]:
        saved = _read(host, "/etc/plx/doors/sysctl-before.json")
        if saved is None:
            raise Refused("no record of the sysctl values before apply "
                          "(/etc/plx/doors/sysctl-before.json); set them by hand")
        before = json.loads(saved)
        return [Act("the drop-ins, the sysctl file and the record", restore=True),
                *[Act(f"{k} back to its old value", argv=["sysctl", "-w", f"{k}={v}"])
                  for k, v in sorted(before.items())],
                Act("unload the drop-ins", argv=["systemctl", "daemon-reload"])]


# ------------------------------------------------------------------------------------ swap

def _meminfo(text: str) -> dict[str, int]:
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            out[parts[0].rstrip(":")] = int(parts[1]) * 1024
    return out


def fstab_without_swap(text: str, swapfile: str) -> tuple[str, int]:
    """The fstab with the plain swap file's line commented out, and how many lines that was."""
    out, n = [], 0
    for line in text.splitlines(keepends=True):
        fields = line.split()
        if fields and not fields[0].startswith("#") and fields[0] == swapfile and \
                len(fields) >= 3 and fields[2] == "swap":
            out.append(f"# plx-doors swap: replaced by {SWAP_UNIT} (zram)\n# {line}")
            n += 1
        else:
            out.append(line)
    return "".join(out), n


class Swap:
    """Item 2 (swap): swap in compressed memory (zram) takes over from the plain swap file.

    zram rather than an encrypted file (decided 12-01): a page never reaches a
    volume, so there is no key to make and nothing on disk or in a snapshot, and a swap-in is a
    decompression instead of a read on the IOPS-capped /data2 EBS volume (measured 12-01: the
    volume at its 3,000 r/s cap, 23 ms per read, the API's swapped heap stalling requests 5-14 s).
    ``mem_limit`` caps the RAM the compressed pages may take."""
    name = "swap"
    MARGIN = 8 * 2**30

    @staticmethod
    def _dev() -> str:
        return f"/dev/{SWAP_DEV}"

    def check(self, host: Host, args) -> list[str]:
        blockers = []
        fstab = _read(host, "/etc/fstab") or ""
        if fstab_without_swap(fstab, args.old)[1] != 1:
            blockers.append(f"/etc/fstab has no single active swap line for {args.old}")
        size = (_read(host, f"/sys/block/{SWAP_DEV}/disksize") or "0").strip()
        if size not in ("", "0") and host.run(["systemctl", "is-active", SWAP_UNIT],
                                              ok=(0, 3, 4)).stdout.strip() != "active":
            # ours (the unit is up, e.g. turned on ahead of a quiet hour's swapoff) is fine
            blockers.append(f"{self._dev()} is already set up (disksize {size}): not ours to take")
        mem = _meminfo(_read(host, "/proc/meminfo") or "")
        used = mem.get("SwapTotal", 0) - mem.get("SwapFree", 0)
        if mem.get("MemAvailable", 0) < used + self.MARGIN:
            blockers.append(f"MemAvailable {mem.get('MemAvailable', 0) >> 20} MiB is under swap in "
                            f"use {used >> 20} MiB + {self.MARGIN >> 30} GiB: run in a quiet hour")
        if host.live and host.run(["modinfo", "zram"], ok=(0, 1)).returncode != 0:
            blockers.append("the zram kernel module is not available")
        if args.zram_ram <= 0 or args.zram_ram > mem.get("MemTotal", 0) // 2:
            blockers.append(f"--zram-ram {args.zram_ram >> 20} MiB is not between 1 byte and half "
                            f"of the RAM ({mem.get('MemTotal', 0) >> 21} MiB)")
        return blockers

    def _unit(self, host: Host, args) -> str:
        size = host.p(args.old).stat().st_size if host.p(args.old).exists() else 0
        if size <= 0:
            raise Refused(f"{args.old} is missing or empty")
        return _render((FILES / "plx-zram-swap.service.in").read_text(),
                       {"DEV": self._dev(), "NAME": SWAP_DEV, "SIZE": str(size),
                        "RAM": str(args.zram_ram)})

    def apply(self, host: Host, args) -> list[Act]:
        unit = self._unit(host, args)
        fstab, _ = fstab_without_swap(_read(host, "/etc/fstab") or "", args.old)
        acts = [Act("the unit that sets up the compressed swap at each boot",
                    path=f"{SYSTEMD}/{SWAP_UNIT}", text=unit)]
        if args.host_d:
            acts.append(Act("its host.d copy (install.py keeps it)",
                            path=f"{args.host_d}/system/{SWAP_UNIT}", text=unit))
        dev = self._dev()
        return acts + [
            Act("pick up the unit", argv=["systemctl", "daemon-reload"]),
            Act("compressed swap on (priority 100, so it is used before the old file)",
                argv=["systemctl", "enable", "--now", SWAP_UNIT]),
            Act("the compressed swap is in use",
                argv=["swapon", "--show=NAME", "--noheadings", "--raw"],
                expect=lambda out: None if dev in out.split() else
                "the compressed swap did not come up"),
            Act("move the old file's pages into memory or the compressed swap (may take minutes)",
                argv=["swapoff", args.old]),
            Act("the plain swap file stops at boot", path="/etc/fstab", text=fstab),
            Act("fstab still parses", argv=["findmnt", "--verify", "--tab-file", "/etc/fstab"])]

    def verify(self, host: Host, args) -> list[str]:
        problems = []
        shown = host.run(["swapon", "--show=NAME", "--noheadings", "--raw"]).stdout.split()
        if args.old in shown:
            problems.append(f"the plain swap file {args.old} is still in use")
        if self._dev() not in shown:
            problems.append(f"the compressed swap {self._dev()} is not in use")
        if host.run(["systemctl", "is-enabled", SWAP_UNIT], ok=(0, 1)).stdout.strip() != "enabled":
            problems.append(f"{SWAP_UNIT} is not enabled (no compressed swap after reboot)")
        if host.p(args.old).exists():
            problems.append(f"{args.old} still holds the pages swapped before the change: after "
                            f"the owner's approval, rm {args.old} && fstrim -v "
                            f"{os.path.dirname(args.old) or '/'}")
        return problems

    def undo(self, host: Host, args) -> list[Act]:
        acts = []
        if not host.p(args.old).exists():
            acts += [Act("a plain swap file again", argv=["fallocate", "-l", str(16 * 2**30), args.old]),
                     Act("only root reads it", argv=["chmod", "600", args.old]),
                     Act("format it", argv=["mkswap", args.old])]
        return acts + [
            Act("the plain swap file back on", argv=["swapon", args.old], ok_codes=(0, 255)),
            Act("compressed swap off (its pages move back)",
                argv=["systemctl", "disable", "--now", SWAP_UNIT]),
            Act("fstab and the unit as they were", restore=True),
            Act("forget the unit", argv=["systemctl", "daemon-reload"])]


# ----------------------------------------------------------------------------------- pglog

def conf_settings(text: str) -> dict[str, str]:
    """name -> value of a postgresql.conf fragment (the last one wins, quotes dropped)."""
    out = {}
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if "=" in line:
            name, value = (x.strip() for x in line.split("=", 1))
            out[name] = value.strip("'")
    return out


class PgLog:
    """Item 5: the log privacy settings installed in the main cluster's conf.d and reloaded."""
    name = "pglog"

    def settings(self) -> dict[str, str]:
        return conf_settings(PG_PRIVACY_CONF.read_text())

    def check(self, host: Host, args) -> list[str]:
        blockers = []
        if not host.p(args.conf_d).is_dir():
            blockers.append(f"{args.conf_d} is missing")
        names = ", ".join(f"'{n}'" for n in self.settings())
        overrides = host.sql(
            "SELECT coalesce(r.rolname, '*') || '/' || coalesce(d.datname, '*') || ': ' || s "
            "FROM pg_db_role_setting x CROSS JOIN unnest(x.setconfig) s "
            "LEFT JOIN pg_roles r ON r.oid = x.setrole LEFT JOIN pg_database d ON d.oid = "
            f"x.setdatabase WHERE split_part(s, '=', 1) IN ({names})")
        for line in overrides.splitlines():
            blockers.append(f"a role or database setting overrides the file: {line}")
        return blockers

    AUTO_RECORD = "/etc/plx/doors/pglog-auto-before.json"

    def auto_conf(self, host: Host) -> dict[str, str]:
        """The privacy settings ALTER SYSTEM set (postgresql.auto.conf is read after conf.d, so
        each one would override the file): name -> the value as written there."""
        names = ", ".join(f"'{n}'" for n in self.settings())
        return json.loads(host.sql(
            "SELECT coalesce(json_object_agg(name, setting), '{}') FROM pg_file_settings "
            f"WHERE sourcefile LIKE '%/postgresql.auto.conf' AND name IN ({names})") or "{}")

    def apply(self, host: Host, args) -> list[Act]:
        names = ", ".join(f"'{n}'" for n in self.settings())
        before = host.sql(f"SELECT json_object_agg(name, setting) FROM pg_settings "
                          f"WHERE name IN ({names})")
        auto = self.auto_conf(host)
        target = f"{args.conf_d}/{PG_PRIVACY_CONF.name}"
        acts = _record(host, "/etc/plx/doors/pglog-before.json",
                       "the values before, for the record", before + "\n")
        if auto:
            acts += _record(host, self.AUTO_RECORD, "the ALTER SYSTEM values, for undo",
                            json.dumps(auto, sort_keys=True) + "\n")
        return acts + [
            Act("the privacy settings (loads last in conf.d)", path=target,
                text=PG_PRIVACY_CONF.read_text()),
            Act("the server reads the files without an error (before any reload)",
                sql="SELECT count(*) FROM pg_file_settings WHERE error IS NOT NULL",
                expect=lambda out: None if out.strip() == "0" else
                f"{out.strip()} config lines have errors", put_back_on_fail=True),
            *[Act(f"ALTER SYSTEM's {name} would override the file", sql=f"ALTER SYSTEM RESET {name}")
              for name in sorted(auto)],
            Act("reload (no restart, no effect on queries)", sql="SELECT pg_reload_conf()")]

    def verify(self, host: Host, args) -> list[str]:
        problems = []
        names = ", ".join(f"'{n}'" for n in self.settings())
        live = json.loads(host.sql(
            "SELECT json_object_agg(name, json_build_object('s', setting, 'u', coalesce(unit, '')"
            f", 'f', coalesce(sourcefile, ''))) FROM pg_settings WHERE name IN ({names})") or "{}")
        for name, want in self.settings().items():
            have = live.get(name)
            if have is None:
                problems.append(f"{name}: not a setting of this server")
                continue
            if not have["f"].endswith(PG_PRIVACY_CONF.name):
                problems.append(f"{name} = {have['s']} comes from {have['f'] or 'the default'}, "
                                "not the privacy file")
        return problems

    def undo(self, host: Host, args) -> list[Act]:
        saved = _read(host, self.AUTO_RECORD)
        auto = json.loads(saved) if saved else {}
        return [*[Act(f"ALTER SYSTEM's {name} as it was", sql=f"ALTER SYSTEM SET {name} = "
                      "'" + value.replace("'", "''") + "'") for name, value in sorted(auto.items())],
                Act("the conf file removed, the records removed", restore=True),
                Act("reload", sql="SELECT pg_reload_conf()")]


# -------------------------------------------------------------------------------- handover

def sudoers_without(text: str, user: str) -> tuple[str, list[str]]:
    """``text`` without the rules whose user field is ``user`` (any alias or group is left)."""
    out, cut = [], []
    for line in text.splitlines(keepends=True):
        fields = line.split()
        if fields and not fields[0].startswith(("#", "Defaults", "@", "%")) and \
                fields[0] == user:
            cut.append(line.rstrip("\n"))
            out.append(f"# removed by plx-doors handover: {line}")
        else:
            out.append(line)
    return "".join(out), cut


def ident_without(text: str, user: str) -> tuple[str, list[str]]:
    """pg_ident.conf without the maps whose system user is ``user``."""
    out, cut = [], []
    for line in text.splitlines(keepends=True):
        fields = line.split("#", 1)[0].split()
        if len(fields) == 3 and fields[1] == user:
            cut.append(line.rstrip("\n"))
            out.append(f"# removed by plx-doors handover: {line}")
        else:
            out.append(line)
    return "".join(out), cut


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _quote_lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


class Handover:
    """Item 4: the agent user's paths to everything close; break-glass stays (docs)."""
    name = "handover"

    def _role_state(self, host: Host, role: str, full_role: str) -> dict:
        """The role's attributes, and each role it is directly granted that is, or leads
        through any chain of grants to, the full-access role, a superuser or a wide
        predefined role (revoking those direct grants cuts every path)."""
        got = host.sql(
            "SELECT json_build_object('exists', true, 'super', rolsuper, 'createrole', "
            "rolcreaterole, 'createdb', rolcreatedb, 'replication', rolreplication, "
            "'bypassrls', rolbypassrls, 'member_of', (SELECT coalesce(json_agg(g.rolname "
            "ORDER BY g.rolname), '[]') FROM pg_auth_members m JOIN pg_roles g ON g.oid = "
            "m.roleid WHERE m.member = r.oid AND EXISTS (SELECT 1 FROM pg_roles t WHERE "
            f"(t.rolname = {_quote_lit(full_role)} OR t.rolsuper OR t.rolname IN "
            f"({', '.join(map(_quote_lit, PG_WIDE_ROLES))})) AND pg_has_role(g.oid, t.oid, "
            f"'MEMBER')))) FROM pg_roles r WHERE rolname = {_quote_lit(role)}")
        return json.loads(got) if got else {"exists": False}

    def _sudoers(self, host: Host) -> list[str]:
        paths = ["/etc/sudoers"]
        d = host.p("/etc/sudoers.d")
        if d.is_dir():
            paths += [f"/etc/sudoers.d/{p.name}" for p in sorted(d.iterdir())
                      if p.is_file() and "." not in p.name and not p.name.endswith("~")]
        return paths

    def check(self, host: Host, args) -> list[str]:
        user, role = args.agent_user, args.agent_role or args.agent_user
        blockers = []
        try:
            uid = host.uid(user)
        except Refused as error:
            return [str(error)]
        if uid == 0:
            return ["the agent user is root"]
        shared = sorted(u for u, who in _unit_users(host).items() if who == user)
        if shared:
            blockers.append(f"{len(shared)} services run as {user} (e.g. {', '.join(shared[:4])}): "
                            "services and agents share a user, so the services' secrets and "
                            "logins stay the agent's. Move one of them first "
                            "(devloop/DECISIONS/open-doors-1201-agent-user.md)")
        owned = host.sql(
            "SELECT count(*) FROM pg_shdepend s JOIN pg_roles r ON r.oid = s.refobjid "
            f"WHERE s.deptype = 'o' AND r.rolname = {_quote_lit(role)}")
        if owned and owned != "0":
            blockers.append(f"Postgres role {role} owns {owned} objects in some database: as a "
                            "non-superuser its views would start enforcing its own rights; "
                            "move them to a service owner first")
        gids = {g.gr_gid for g in host.groups() if user in g.gr_mem} | {host.passwd(user).pw_gid}
        home = Path(args.secrets_home or host.passwd(user).pw_dir)
        seen = set()
        for entry in json.loads(SECRETS_MAP.read_text())["files"]:
            path = entry["file"].replace("~", str(home), 1) if entry["file"].startswith("~") \
                else entry["file"]
            if path not in seen and _readable_by(host.p(path), uid, gids):
                seen.add(path)
                blockers.append(f"{user} can read the secrets file {path} "
                                "(deploy/aws_secrets: move it to Secrets Manager or another user)")
        listed = host.run(["nft", "list", "table", *IMDS_TABLE], ok=(0, 1))
        if listed.returncode != 0:
            blockers.append("the metadata guard (doors.py imds) is not loaded: without it the "
                            "agent user fetches the app's AWS credentials")
        elif re.search(rf"meta skuid \{{[^}}]*\b{uid}\b", listed.stdout):
            blockers.append(f"the metadata guard allows {user}'s uid {uid}")
        return blockers

    def apply(self, host: Host, args) -> list[Act]:
        user, role = args.agent_user, args.agent_role or args.agent_user
        acts: list[Act] = []
        for path in self._sudoers(host):
            text = _read(host, path) or ""
            new, cut = sudoers_without(text, user)
            if cut:
                acts += [Act(f"the candidate parses ({len(cut)} rule(s) for {user} cut)",
                             path=f"/etc/plx/doors/sudoers-candidate", text=new, mode=0o440),
                         Act("visudo accepts it", argv=["visudo", "-c", "-f",
                                                        str(host.p("/etc/plx/doors/sudoers-candidate"))]),
                         Act(f"{user}'s sudo rules out of {path}", path=path, text=new, mode=0o440),
                         Act("the candidate removed", remove=True,
                             path="/etc/plx/doors/sudoers-candidate")]
        groups = [g for g in _member_groups(host, user) if g in ROOT_GROUPS]
        state = self._role_state(host, role, args.full_role)
        record = {"user": user, "role": role, "groups": groups, "role_before": state}
        acts[:0] = _record(host, "/etc/plx/doors/handover-before.json", "what the agent had, for undo",
                           json.dumps(record, indent=1, sort_keys=True) + "\n")
        acts += [Act(f"{user} leaves {g}", argv=["gpasswd", "-d", user, g]) for g in groups]
        if state.get("exists"):
            acts.append(Act(f"Postgres role {role} no longer superuser", sql=(
                f"ALTER ROLE {_quote_ident(role)} NOSUPERUSER NOCREATEROLE NOCREATEDB "
                "NOREPLICATION NOBYPASSRLS")))
            for granted in state["member_of"]:
                acts.append(Act(f"{role} loses {granted}",
                                sql=f"REVOKE {_quote_ident(granted)} FROM {_quote_ident(role)}"))
        ident = _read(host, args.pg_ident)
        if ident is not None:
            new, cut = ident_without(ident, user)
            if cut:
                acts += [Act(f"{user}'s Postgres peer maps ({len(cut)}) removed",
                             path=args.pg_ident, text=new, mode=0o640),
                         Act("the server reads pg_ident without an error",
                             sql="SELECT count(*) FROM pg_ident_file_mappings WHERE error IS NOT NULL",
                             expect=lambda out: None if out.strip() == "0" else
                             "pg_ident.conf has errors: run `doors.py handover undo --yes`")]
        policy = json.loads(_read(host, args.door_policy) or '{"principals": []}')
        policy["enabled"] = False
        acts += [Act("the operator door off (soft switch)", path=args.door_policy,
                     text=json.dumps(policy, indent=1, sort_keys=True) + "\n", mode=0o644),
                 Act("reload Postgres's maps", sql="SELECT pg_reload_conf()")]
        return acts

    def verify(self, host: Host, args) -> list[str]:
        user, role = args.agent_user, args.agent_role or args.agent_user
        problems = []
        for path in self._sudoers(host):
            if sudoers_without(_read(host, path) or "", user)[1]:
                problems.append(f"{path} still has a rule for {user}")
        left = [g for g in _member_groups(host, user) if g in ROOT_GROUPS]
        if left:
            problems.append(f"{user} is still in {left}")
        state = self._role_state(host, role, args.full_role)
        if state.get("exists") and (state["super"] or state["createrole"] or state["bypassrls"]):
            problems.append(f"Postgres role {role} keeps superuser, createrole or bypassrls")
        if state.get("exists") and state["member_of"]:
            problems.append(f"Postgres role {role} is still a member of {state['member_of']}")
        if ident_without(_read(host, args.pg_ident) or "", user)[1]:
            problems.append(f"{args.pg_ident} still maps {user}")
        policy = json.loads(_read(host, args.door_policy) or "{}")
        if policy.get("enabled") is not False:
            problems.append("the operator door policy is not off")
        if host.live:
            out = host.run(["sudo", "-n", "-l", "-U", user], ok=(0, 1)).stdout
            if "may run the following" in out:
                problems.append(f"sudo still lists commands for {user}")
        return problems

    def undo(self, host: Host, args) -> list[Act]:
        saved = _read(host, "/etc/plx/doors/handover-before.json")
        if saved is None:
            raise Refused("no record of the agent's access before the handover "
                          "(/etc/plx/doors/handover-before.json): restore by hand")
        record = json.loads(saved)
        acts = [Act(f"{record['user']} back in {g}", argv=["gpasswd", "-a", record["user"], g])
                for g in record["groups"]]
        state = record["role_before"]
        if state.get("exists"):
            attrs = " ".join(("" if state[k] else "NO") + word for k, word in
                             (("super", "SUPERUSER"), ("createrole", "CREATEROLE"),
                              ("createdb", "CREATEDB"), ("replication", "REPLICATION"),
                              ("bypassrls", "BYPASSRLS")))
            acts.append(Act(f"Postgres role {record['role']} as before",
                            sql=f"ALTER ROLE {_quote_ident(record['role'])} {attrs}"))
            acts += [Act(f"{record['role']} back in {g}",
                         sql=f"GRANT {_quote_ident(g)} TO {_quote_ident(record['role'])}")
                     for g in state["member_of"]]
        return acts + [Act("sudoers, pg_ident and the door policy as they were", restore=True),
                       Act("reload Postgres's maps", sql="SELECT pg_reload_conf()")]


ITEMS = {cls.name: cls for cls in (Imds, Hygiene, Swap, PgLog, Handover)}


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("item", choices=sorted(ITEMS))
    ap.add_argument("action", choices=("check", "plan", "apply", "verify", "undo-plan", "undo"))
    ap.add_argument("--yes", action="store_true", help="really apply or undo")
    ap.add_argument("--host-d", default=os.environ.get("PLX_HOST_D"),
                    help="the deploy overlay (deploy/ops/host/install.py PLX_HOST_D) that also "
                    "gets each plx-* unit, so install.py's drift check keeps it")
    ap.add_argument("--allow-user", action="append", default=[],
                    help="imds: a user that may reach the metadata service besides root "
                    "(the API's user, plx-workbench)")
    ap.add_argument("--probe-refused", action="append", default=[],
                    help="imds verify: a user whose probe must be refused (the agent user)")
    ap.add_argument("--old", default="/data2/swapfile", help="swap: the plain swap file")
    ap.add_argument("--zram-ram", type=int, default=8 * 2**30,
                    help="swap: the most RAM (bytes) the compressed pages may take (zram mem_limit)")
    ap.add_argument("--conf-d", default=PG_CONF_D, help="pglog: the cluster's conf.d")
    ap.add_argument("--agent-user", help="handover: the coding agents' OS user")
    ap.add_argument("--agent-role", help="handover: its Postgres role (default: same name)")
    ap.add_argument("--full-role", default=FULL_ROLE)
    ap.add_argument("--pg-ident", default=PG_IDENT)
    ap.add_argument("--door-policy", default=DOOR_POLICY)
    ap.add_argument("--secrets-home", help="handover: the home ~ means in the secrets map "
                    "(default: the agent user's home)")
    return ap


def main(argv: Optional[list[str]] = None, host: Optional[Host] = None) -> int:
    args = parser().parse_args(argv)
    if args.item == "handover" and not args.agent_user:
        print("handover needs --agent-user", file=sys.stderr)
        return 2
    host = host or Host()
    item = ITEMS[args.item]()
    try:
        if args.action == "verify":
            problems = item.verify(host, args)
            for line in problems:
                print(f"PROBLEM {line}")
            print(f"{args.item}: {'not in force' if problems else 'in force'}")
            return 1 if problems else 0
        if args.action in ("check", "plan", "apply"):
            blockers = item.check(host, args)
            for line in blockers:
                print(f"BLOCKER {line}")
            if args.action == "check":
                print(f"{args.item}: {len(blockers)} blocker(s)")
                return 1 if blockers else 0
            acts = item.apply(host, args)
        else:
            blockers, acts = [], item.undo(host, args)
        for n, act in enumerate(acts, 1):
            print(f"{n:2}. {act.show()}")
        if args.action in ("plan", "undo-plan"):
            print("dry run: nothing changed" + (f"; apply would refuse: {len(blockers)} "
                                                "blocker(s)" if blockers else ""))
            return 1 if blockers else 0
        if blockers:
            print(f"refused: {len(blockers)} blocker(s); nothing changed", file=sys.stderr)
            return 1
        if not args.yes:
            print("refused: add --yes to change the host; nothing changed", file=sys.stderr)
            return 2
        if host.live and os.geteuid() != 0:
            print("refused: run as root (sudo); nothing changed", file=sys.stderr)
            return 2
        _journal(host, args.item, f"{args.action} start ({len(acts)} steps)")
        execute(host, args.item, acts)
        _journal(host, args.item, f"{args.action} done")
        print(f"{args.item}: {args.action} done; now run: doors.py {args.item} verify")
        return 0
    except Refused as error:
        print(f"refused: {error}", file=sys.stderr)
        if args.action in ("apply", "undo"):
            _journal(host, args.item, f"{args.action} stopped: {error}")
            print("the steps before this one stay applied; `undo-plan` shows the way back",
                  file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
