#!/usr/bin/env python3
"""The handover switch: the one step, run once by a human at the end of the build phase, after
which coding agents on this box permanently lose direct access to production data.

Until it is applied NOTHING here changes the host: `status`, `check`, `plan` and `verify` only
read. While the owner builds, the agent account keeps today's access (sudo, Postgres
superuser, secrets) on purpose: the control plane stays open during the build phase.

USAGE (as root through sudo, from a named admin's own account at a terminal)
    sudo plx-handover status          the switch's state (building / handed-over), read only
    sudo plx-handover check           what blocks the switch (exit 1 when anything does)
    sudo plx-handover plan            the dry run: every step it would take, and what each
                                      step removes from the agent account; changes nothing
    sudo plx-handover apply           the switch itself: refuses while `check` reports a
                                      blocker, unless run by an admin listed in
                                      /etc/plx/handover.json from a terminal, and until the
                                      admin types the confirmation phrase
    sudo plx-handover verify          whether the handed-over state is in force (exit 1: not)
    sudo plx-handover undo-plan       the way back, as a dry run
    sudo plx-handover undo            break-glass: the agent account as it was before (same
                                      human gate as apply)

What `apply` does, in this order (every file it writes or moves is backed up under
/var/lib/plx-doors/handover/ and in /var/lib/plx-handover/; every step is appended to
/var/log/plx-doors.log):
  1. records what the agent account had (doors.py handover record), and its direct table
     grants;
  2. the agent account's sudo rules come out of /etc/sudoers and /etc/sudoers.d/*, it leaves
     the root-equivalent groups and the groups that own secret files (doors.py handover);
  3. its Postgres role loses superuser/createrole/bypassrls/replication, every grant that
     leads to a superuser, the full-access role or a read-all role, every direct grant on a
     table, and its peer maps to the service roles; the operator door turns off;
  4. its files that hold access move to /var/lib/plx-handover/agent-files (root 0700):
     ~/.config/plx (integration secrets, sign-in signing key copy, sign-in links, backup
     passwords), Spark/SSH keys, the GitHub token, admin PowerShell modules, its
     authorized_keys;
  5. the admin group's sudoers (password, for the humans listed) and the deploy pipeline's
     one allowed command (/usr/local/sbin/plx-deploy-run) are installed;
  6. /etc/plx/handover.json says handed-over and builder_data_identity "off": the crypto
     service reads this and stops serving the builder's data identity.

The services must already run as their own user (not the agent account) and read no file in
its home: `check` names every unit and file that still does, and `apply` refuses until none
does. That move is a separate, earlier step (RUNBOOK.md), because each unit's restart is a
risk to the app and is tested on its own.
"""
from __future__ import annotations

import argparse
import datetime as dt
import grp
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import socket
import sys
from typing import Callable, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "doors"))
import doors  # noqa: E402  (deploy/ops/doors/doors.py: Host, Act, execute, Handover)
sys.path.insert(0, str(HERE))
import deploy_mirror  # noqa: E402  (the pipeline's settings and mirror checks)

CONFIG = "/etc/plx/handover.json"
STATE_DIR = "/var/lib/plx-handover"
ARCHIVE = STATE_DIR + "/agent-files"
GRANTS_RECORD = STATE_DIR + "/grants-before.json"
ITEM = "handover"
ADMIN_GROUP = "plx-admins"
DEPLOY_USER = "plx-deploy"
DEPLOY_RUN = "/usr/local/sbin/plx-deploy-run"
DEPLOY_CHECK = "/usr/local/lib/plx-deploy/deploy_mirror.py"
SUDOERS_ADMINS = "/etc/sudoers.d/80-plx-admins"
SUDOERS_DEPLOY = "/etc/sudoers.d/81-plx-deploy"
STATES = ("building", "handed-over")
CONFIG_KEYS = {"state", "agent_user", "agent_role", "admins", "builder_data_identity",
               "secret_groups", "note"}
# files in the agent's home that hold access (relative to its home); each is moved, not copied
AGENT_FILES = (
    ".config/plx",
    ".config/gh/hosts.yml",
    ".ssh/id_ed25519", ".ssh/id_rsa", ".ssh/id_ecdsa", ".ssh/plx_spark",
    ".ssh/authorized_keys",
    ".local/share/powershell/Modules/ExchangeOnlineManagement",
    ".local/share/powershell/Modules/MicrosoftTeams",
    ".pgpass",
)
# where host config may still point into the agent's home (a blocker: that service or job
# would break, or keep a secret in the agent's reach)
HOST_REFERENCES = ("/etc/systemd/system", "/usr/local/sbin", "/usr/local/bin", "/etc/cron.d")
# secret-shaped files in /etc/plx the agent must not read afterwards
SECRET_SUFFIXES = (".env", ".pass", ".key", ".conf")
PHRASE = "hand over {host}"


class Refused(doors.Refused):
    pass


# --------------------------------------------------------------------------------- config

def default_config(agent_user: str) -> dict:
    return {"state": "building", "agent_user": agent_user, "agent_role": agent_user,
            "admins": [], "builder_data_identity": "on", "secret_groups": ["plx-state"],
            "note": "plx-handover (deploy/ops/handover): building = agents keep full access; "
                    "handed-over = the switch was applied"}


def load_config(host: doors.Host) -> dict:
    """The switch's config. Missing = never set up (building). Anything unexpected fails
    closed: the tool refuses rather than guessing what an odd value means."""
    text = doors._read(host, CONFIG)
    if text is None:
        raise Refused(f"{CONFIG} is missing: run `plx-handover init --agent-user USER` first")
    try:
        cfg = json.loads(text)
    except ValueError as error:
        raise Refused(f"{CONFIG} is not JSON ({error})") from None
    if not isinstance(cfg, dict):
        raise Refused(f"{CONFIG} must be a JSON object")
    unknown = set(cfg) - CONFIG_KEYS
    if unknown:
        raise Refused(f"{CONFIG} has unknown keys {sorted(unknown)}")
    if cfg.get("state") not in STATES:
        raise Refused(f"{CONFIG} state must be one of {STATES}, not {cfg.get('state')!r}")
    if cfg.get("builder_data_identity") not in ("on", "off"):
        raise Refused(f"{CONFIG} builder_data_identity must be on or off")
    if not isinstance(cfg.get("agent_user"), str) or not cfg["agent_user"]:
        raise Refused(f"{CONFIG} agent_user is missing")
    admins = cfg.get("admins")
    if not isinstance(admins, list) or not all(isinstance(a, str) and a for a in admins):
        raise Refused(f"{CONFIG} admins must be a list of user names")
    groups = cfg.get("secret_groups", [])
    if not isinstance(groups, list) or not all(isinstance(g, str) for g in groups):
        raise Refused(f"{CONFIG} secret_groups must be a list of group names")
    cfg.setdefault("agent_role", cfg["agent_user"])
    cfg.setdefault("secret_groups", [])
    return cfg


# ------------------------------------------------------------------------------- checks

def _home(host: doors.Host, user: str) -> str:
    return host.passwd(user).pw_dir


def _agent_gids(host: doors.Host, user: str, dropping: set[str]) -> set[int]:
    gids = {host.passwd(user).pw_gid}
    gids |= {g.gr_gid for g in host.groups() if user in g.gr_mem and g.gr_name not in dropping}
    return gids


def _groups_to_drop(host: doors.Host, cfg: dict) -> list[str]:
    user = cfg["agent_user"]
    mine = doors._member_groups(host, user)
    primary = host.passwd(user).pw_gid
    wanted = set(doors.ROOT_GROUPS) | set(cfg.get("secret_groups", []))
    return [g for g in mine if g in wanted
            and not any(x.gr_name == g and x.gr_gid == primary for x in host.groups())]


def _password_set(host: doors.Host, user: str) -> bool:
    out = host.run(["passwd", "-S", user], ok=(0, 1, 3)).stdout.split()
    return len(out) > 1 and out[1] == "P"


def blockers(host: doors.Host, cfg: dict) -> list[str]:
    """Everything that must be true before the switch may run; each line says what to do."""
    user = cfg["agent_user"]
    out: list[str] = []
    try:
        uid = host.uid(user)
    except doors.Refused as error:
        return [str(error)]
    if uid == 0:
        return ["the agent user is root"]
    if cfg["state"] == "handed-over":
        out.append("already handed over (state handed-over): nothing to apply")
    # 1. a human keeps the keys: at least one admin who is not the agent, with a password
    #    (sudo asks for it) and an SSH key of their own
    admins = [a for a in cfg["admins"] if a != user]
    if not admins:
        out.append(f"no admin named in {CONFIG} (admins): after the switch nobody could "
                   "use sudo; create the admin's own account (RUNBOOK.md) and list it")
    for admin in admins:
        try:
            info = host.passwd(admin)
        except KeyError:
            out.append(f"admin {admin} has no account on this host")
            continue
        if info.pw_uid == 0:
            out.append(f"admin {admin} is root: name a person's account")
        if not _password_set(host, admin):
            out.append(f"admin {admin} has no password: sudo for admins asks for one")
        if not host.p(f"{info.pw_dir}/.ssh/authorized_keys").is_file():
            out.append(f"admin {admin} has no ~/.ssh/authorized_keys: they could not log in")
    # 2. services no longer run as the agent, nor read files in its home
    users = doors._unit_users(host)
    shared = sorted(u for u, who in users.items() if who == user)
    if shared:
        out.append(f"{len(shared)} services still run as {user} (e.g. "
                   f"{', '.join(shared[:5])}): move them to the service user first "
                   "(RUNBOOK.md, 'Before the handover')")
    home = _home(host, user)
    for ref, path in _agent_owned_references(host, uid, home):
        out.append(f"{ref} uses {path}, which the agent account owns (it could change what "
                   "runs or is read there): move it to a root/service-owned place first")
    deploy_env = doors._read(host, "/etc/plx/deploy.env")
    if deploy_env is not None:
        try:
            env = deploy_mirror.read_env(host.p("/etc/plx/deploy.env"))
            deploy_mirror.check_settings(
                {k: (str(host.p(v)) if k in deploy_mirror.TRUSTED_KEYS else v)
                 for k, v in env.items()}, deploy_mirror.MIRROR, 0 if host.live else os.geteuid(),
                top=host.root)
        except deploy_mirror.Refused as error:
            out.append(f"/etc/plx/deploy.env: {error}")
    if doors._read(host, "/etc/plx/deploy.env") is None:
        out.append("/etc/plx/deploy.env is missing: the deploy pipeline (plx-deploy-run) reads "
                   "its host settings there, root-owned (copy the agent's ~/.config/plx/deploy.env)")
    # 3. the Postgres role owns nothing (else its views and tables would stay its own)
    owned = host.sql(
        "SELECT count(*) FROM pg_shdepend s JOIN pg_roles r ON r.oid = s.refobjid "
        f"WHERE s.deptype = 'o' AND r.rolname = {doors._quote_lit(cfg['agent_role'])}")
    if owned and owned != "0":
        out.append(f"Postgres role {cfg['agent_role']} owns {owned} objects: give them to the "
                   "service owner role first (ALTER ... OWNER TO)")
    # 4. no secret file outside the agent's home stays readable once its groups are dropped
    gids = _agent_gids(host, user, set(_groups_to_drop(host, cfg)))
    for path in _secret_files(host):
        if path.startswith(home + "/"):
            continue                      # moved by the switch itself
        if doors._readable_by(host.p(path), uid, gids):
            out.append(f"{user} would still read {path}: make it root's or the service "
                       "user's group only")
    return out


PATH_IN_TEXT = re.compile(r"(?<![\w$.~-])(/[A-Za-z0-9._@+-]+(?:/[A-Za-z0-9._@+%-]+)*)")
NOT_FILES = ("/dev/", "/proc/", "/sys/", "/data/plx-releases/")


def _agent_owned_references(host: doors.Host, uid: int, home: str) -> list[tuple[str, str]]:
    """(host file, path it names) for every path named in unit files, root scripts and cron
    that is in the agent's home or is, or sits under, something the agent account owns (the
    agent could rewrite it, or rename what is in it). Releases are sealed and skipped."""
    found, owned_cache = [], {}

    def agent_owned(path: str) -> bool:
        if path.startswith(home.rstrip("/") + "/") or path == home:
            return True
        probe = host.p(path)
        chain = [probe, *probe.parents]
        for p in chain:
            if p == host.root or host.root not in [p, *p.parents]:
                break
            key = str(p)
            if key not in owned_cache:
                try:
                    owned_cache[key] = p.lstat().st_uid == uid
                except OSError:
                    owned_cache[key] = None
            if owned_cache[key]:
                return True
        return False

    for top in HOST_REFERENCES:
        base = host.p(top)
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            name = "/" + str(path.relative_to(host.root))
            try:
                text = path.read_text(errors="replace")
            except OSError:
                found.append((name, "(unreadable)"))
                continue
            seen = set()
            for named in PATH_IN_TEXT.findall(text):
                named = named.split("%", 1)[0].rstrip("/") or "/"
                if named in seen or named == "/" or (named + "/").startswith(NOT_FILES):
                    continue
                seen.add(named)
                if agent_owned(named):
                    found.append((name, named))
    return found


def _secret_files(host: doors.Host) -> list[str]:
    paths = set()
    for entry in json.loads(doors.SECRETS_MAP.read_text())["files"]:
        if not entry["file"].startswith("~"):
            paths.add(entry["file"])
    etc = host.p("/etc/plx")
    if etc.is_dir():
        for path in etc.rglob("*"):
            if path.is_file() and (path.suffix in SECRET_SUFFIXES or ".env" in path.name) \
                    and _may_hold_secret(path):
                paths.add("/" + str(path.relative_to(host.root)))
    return sorted(paths)


SECRET_NAME = re.compile(r"(SECRET|KEY|PASS|TOKEN|DSN|PWD|CREDENTIAL)", re.I)


def _may_hold_secret(path: Path) -> bool:
    """A KEY=value file whose names are all plainly not secrets (no SECRET/KEY/PASS/TOKEN/
    DSN/PWD/CREDENTIAL in any name) is settings; anything else, including a file that is not
    KEY=value or cannot be read, counts as a secret (fail closed)."""
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return True
    names = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:]
        name, sep, _ = line.partition("=")
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name.strip()):
            return True
        names.append(name.strip())
    return any(SECRET_NAME.search(n) for n in names)


def _agent_files(host: doors.Host, cfg: dict) -> list[str]:
    home = _home(host, cfg["agent_user"])
    return [f"{home}/{rel}" for rel in AGENT_FILES if host.p(f"{home}/{rel}").exists()]


def warnings(host: doors.Host, cfg: dict) -> list[str]:
    """What stops working for the agent account (expected after the switch, said up front)."""
    user, home = cfg["agent_user"], _home(host, cfg["agent_user"])
    out = []
    cron = host.run(["crontab", "-l", "-u", user], ok=(0, 1)).stdout
    for line in cron.splitlines():
        if line.strip() and not line.lstrip().startswith("#") and "sudo" in line:
            out.append(f"{user}'s crontab line calls sudo and will fail: {line.strip()[:120]}")
    units = host.p(f"{home}/.config/systemd/user")
    if units.is_dir():
        for path in sorted(units.glob("*.service")):
            if "sudo" in path.read_text(errors="replace"):
                out.append(f"{user}'s user unit {path.name} calls sudo and will fail")
    return out


# ------------------------------------------------------------------------------- the steps

def _grants(host: doors.Host, role: str) -> list[list[str]]:
    """The role's direct grants on tables/views/sequences, as [schema, name, privilege]."""
    text = host.sql(
        "SELECT coalesce(json_agg(json_build_array(n.nspname, c.relname, a.privilege_type) "
        "ORDER BY 1), '[]') FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace, "
        "LATERAL aclexplode(c.relacl) a WHERE a.grantee = "
        f"(SELECT oid FROM pg_roles WHERE rolname = {doors._quote_lit(role)})")
    return json.loads(text or "[]")


def _sudoers_admins(admins: list[str]) -> str:
    return ("# plx-handover: the named people keep full sudo, with their own password (and the\n"
            "# MFA their PAM setup asks for). Members: " + ", ".join(admins) + "\n"
            f"Defaults:%{ADMIN_GROUP} timestamp_timeout=5, log_output\n"
            f"%{ADMIN_GROUP} ALL=(ALL:ALL) ALL\n")


def _sudoers_deploy() -> str:
    return ("# plx-handover: the deploy pipeline's one command (its arguments are checked by\n"
            "# the command itself: approved main SHAs only). Nothing else runs as root.\n"
            f"Defaults:{DEPLOY_USER} !requiretty, log_output\n"
            f"{DEPLOY_USER} ALL=(root) NOPASSWD: {DEPLOY_RUN}\n")


class Step:
    def __init__(self, what: str, run: Callable[[], None]):
        self.what, self.run = what, run


def apply_steps(host: doors.Host, cfg: dict, tool_dir: Path) -> tuple[list[str], list[Step]]:
    """(the dry-run lines, the steps). The doors acts are shown one per line, as they run."""
    user, role = cfg["agent_user"], cfg["agent_role"]
    lines, steps = [], []
    args = argparse.Namespace(agent_user=user, agent_role=role, full_role=doors.FULL_ROLE,
                              pg_ident=doors.PG_IDENT, door_policy=doors.DOOR_POLICY,
                              secrets_home=None)
    grants = _grants(host, role)
    record = json.dumps({"role": role, "grants": grants}, indent=1) + "\n"

    def keep_grants():
        target = host.p(GRANTS_RECORD)
        target.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(target.parent, 0o700)
        if not target.exists():
            target.write_text(record)
            os.chmod(target, 0o600)
    lines.append(f"record {len(grants)} direct table grant(s) of {role} in {GRANTS_RECORD}")
    steps.append(Step("record the role's table grants", keep_grants))

    acts = doors.Handover().apply(host, args)
    acts += [doors.Act(f"{user} leaves {g}", argv=["gpasswd", "-d", user, g])
             for g in _groups_to_drop(host, cfg) if g not in doors.ROOT_GROUPS]
    for schema, name, priv in grants:
        acts.append(doors.Act(f"{role} loses {priv} on {schema}.{name}", sql=(
            f"REVOKE {priv} ON {doors._quote_ident(schema)}.{doors._quote_ident(name)} "
            f"FROM {doors._quote_ident(role)}")))
    acts += [doors.Act(f"the sudo group for the named admins ({', '.join(cfg['admins'])})",
                       path=SUDOERS_ADMINS + ".candidate", text=_sudoers_admins(cfg["admins"]),
                       mode=0o440),
             doors.Act("visudo accepts it", argv=["visudo", "-c", "-f",
                                                   str(host.p(SUDOERS_ADMINS + ".candidate"))]),
             doors.Act("installed", path=SUDOERS_ADMINS, text=_sudoers_admins(cfg["admins"]),
                       mode=0o440),
             doors.Act("candidate removed", remove=True, path=SUDOERS_ADMINS + ".candidate"),
             doors.Act(f"{ADMIN_GROUP} exists", argv=["groupadd", "-f", ADMIN_GROUP])]
    acts += [doors.Act(f"{a} in {ADMIN_GROUP}", argv=["gpasswd", "-a", a, ADMIN_GROUP])
             for a in cfg["admins"]]
    deploy_src = tool_dir / "plx-deploy-run"
    acts += [doors.Act("the deploy pipeline's command", path=DEPLOY_RUN,
                       text=deploy_src.read_text(), mode=0o755),
             doors.Act("its settings and mirror check", path=DEPLOY_CHECK,
                       text=(tool_dir / "deploy_mirror.py").read_text(), mode=0o644),
             # no home: nothing on the deploy path may belong to the deploy user (the mirror
             # and every directory above it are root's: deploy_mirror.closed)
             doors.Act(f"{DEPLOY_USER} exists", argv=[
                 "sh", "-c", f"id -u {DEPLOY_USER} >/dev/null 2>&1 || useradd --system "
                 f"--no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "
                 f"{DEPLOY_USER}"]),
             doors.Act("deploy sudoers candidate", path=SUDOERS_DEPLOY + ".candidate",
                       text=_sudoers_deploy(), mode=0o440),
             doors.Act("visudo accepts it", argv=["visudo", "-c", "-f",
                                                   str(host.p(SUDOERS_DEPLOY + ".candidate"))]),
             doors.Act("installed", path=SUDOERS_DEPLOY, text=_sudoers_deploy(), mode=0o440),
             doors.Act("candidate removed", remove=True, path=SUDOERS_DEPLOY + ".candidate")]
    lines += [a.show() for a in acts]
    steps.append(Step(f"{len(acts)} sudo/group/Postgres/sudoers steps",
                      lambda: doors.execute(host, ITEM, acts)))

    moved = _agent_files(host, cfg)
    for path in moved:
        lines.append(f"move {path} -> {ARCHIVE}{path} (root 0700): out of the agent's reach")

    def move_files():
        for path in moved:
            src, dst = host.p(path), host.p(ARCHIVE + path)
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(host.p(ARCHIVE), 0o700)
            os.replace(src, dst)
            doors._journal(host, ITEM, f"moved {path} -> {ARCHIVE}{path}")
    steps.append(Step(f"move {len(moved)} agent file(s)", move_files))

    final = dict(cfg, state="handed-over", builder_data_identity="off")
    lines.append(f"write {CONFIG}: state handed-over, builder_data_identity off "
                 "(the crypto service stops serving the builder's data identity)")
    steps.append(Step("the switch's state", lambda: _write_config(host, final)))
    lines.append("then: rotate every secret the agent account could read (RUNBOOK.md, "
                 "'After the handover'): it may hold copies")
    return lines, steps


def undo_steps(host: doors.Host, cfg: dict) -> tuple[list[str], list[Step]]:
    user, role = cfg["agent_user"], cfg["agent_role"]
    args = argparse.Namespace(agent_user=user, agent_role=role, full_role=doors.FULL_ROLE,
                              pg_ident=doors.PG_IDENT, door_policy=doors.DOOR_POLICY,
                              secrets_home=None)
    lines, steps = [], []
    saved = doors._read(host, GRANTS_RECORD)
    grants = json.loads(saved)["grants"] if saved else []
    acts = doors.Handover().undo(host, args)
    acts[:0] = [doors.Act(f"{user} back in {g}", argv=["gpasswd", "-a", user, g])
                for g in cfg.get("secret_groups", [])
                if any(x.gr_name == g for x in host.groups())]
    acts += [doors.Act(f"{role} gets {priv} on {schema}.{name} again", sql=(
        f"GRANT {priv} ON {doors._quote_ident(schema)}.{doors._quote_ident(name)} "
        f"TO {doors._quote_ident(role)}")) for schema, name, priv in grants]
    # the admins keep their sudo through an undo (the restore takes the switch's files away)
    keep = _sudoers_admins(cfg["admins"])
    acts += [doors.Act("admin sudoers candidate", path=SUDOERS_ADMINS + ".candidate", text=keep,
                       mode=0o440),
             doors.Act("visudo accepts it", argv=["visudo", "-c", "-f",
                                                   str(host.p(SUDOERS_ADMINS + ".candidate"))]),
             doors.Act("the named admins keep sudo", path=SUDOERS_ADMINS, text=keep, mode=0o440),
             doors.Act("candidate removed", remove=True, path=SUDOERS_ADMINS + ".candidate")]
    lines += [a.show() for a in acts]
    steps.append(Step("sudo/group/Postgres/sudoers back", lambda: doors.execute(host, ITEM, acts)))
    archive = host.p(ARCHIVE)
    back = sorted("/" + str(p.relative_to(archive)) for p in archive.rglob("*")
                  if _is_leaf_archived(archive, p)) if archive.is_dir() else []
    for path in back:
        lines.append(f"move {ARCHIVE}{path} -> {path}")

    def move_back():
        uid, gid = host.passwd(user).pw_uid, host.passwd(user).pw_gid
        for path in back:
            src, dst = host.p(ARCHIVE + path), host.p(path)
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.replace(src, dst)
            if host.live:
                os.chown(dst, uid, gid)
            doors._journal(host, ITEM, f"moved back {path}")
    steps.append(Step("agent files back", move_back))
    final = dict(cfg, state="building", builder_data_identity="on")
    lines.append(f"write {CONFIG}: state building, builder_data_identity on")
    steps.append(Step("the switch's state", lambda: _write_config(host, final)))
    return lines, steps


def _is_leaf_archived(archive: Path, path: Path) -> bool:
    """An archived entry is a path from AGENT_FILES (a file or a whole directory)."""
    rel = "/" + str(path.relative_to(archive))
    return any(rel.endswith("/" + item) for item in AGENT_FILES)


def _write_config(host: doors.Host, cfg: dict) -> None:
    target = host.p(CONFIG)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(cfg, indent=1, sort_keys=True) + "\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, target)
    doors._journal(host, ITEM, f"{CONFIG}: state {cfg['state']}, "
                               f"builder_data_identity {cfg['builder_data_identity']}")


def verify(host: doors.Host, cfg: dict) -> list[str]:
    args = argparse.Namespace(agent_user=cfg["agent_user"], agent_role=cfg["agent_role"],
                              full_role=doors.FULL_ROLE, pg_ident=doors.PG_IDENT,
                              door_policy=doors.DOOR_POLICY, secrets_home=None)
    problems = doors.Handover().verify(host, args)
    if cfg["state"] != "handed-over" or cfg["builder_data_identity"] != "off":
        problems.append(f"{CONFIG} is not handed-over with builder_data_identity off")
    left = _agent_files(host, cfg)
    if left:
        problems.append(f"agent files still in place: {', '.join(left)}")
    grants = _grants(host, cfg["agent_role"])
    if grants:
        problems.append(f"{cfg['agent_role']} still has {len(grants)} direct table grant(s)")
    dropped = set(cfg.get("secret_groups", []))
    still = [g for g in doors._member_groups(host, cfg["agent_user"]) if g in dropped]
    if still:
        problems.append(f"{cfg['agent_user']} is still in {still}")
    return problems


# -------------------------------------------------------------------------- the human gate

def _ancestry(proc: Path, pid: int) -> list[str]:
    """The command lines of pid and its parents (to refuse a run started by an agent)."""
    out = []
    for _ in range(64):
        try:
            cmd = (proc / str(pid) / "cmdline").read_bytes().replace(b"\0", b" ").decode(
                errors="replace")
            stat = (proc / str(pid) / "stat").read_text()
        except OSError:
            break
        out.append(cmd)
        ppid = int(stat.rsplit(")", 1)[1].split()[1])
        if ppid <= 1:
            break
        pid = ppid
    return out


def human_gate(cfg: dict, *, environ=os.environ, isatty=None, ask=input,
               proc: Path = Path("/proc"), pid: Optional[int] = None,
               hostname: Optional[str] = None, euid: Optional[int] = None) -> Optional[str]:
    """None when a listed admin runs it by hand; else why not. Never satisfiable by the agent
    account: its name is refused even if it is (wrongly) listed as an admin."""
    euid = os.geteuid() if euid is None else euid
    if euid != 0:
        return "run it as root (sudo) from your own admin account"
    caller = environ.get("SUDO_USER") or ""
    if not caller or caller == "root":
        return "run it through sudo from your own admin account (SUDO_USER names who you are)"
    if caller == cfg["agent_user"]:
        return f"{caller} is the agent account: a person runs this from their own account"
    if caller not in cfg["admins"]:
        return f"{caller} is not an admin listed in {CONFIG}"
    tty = isatty if isatty is not None else (lambda: sys.stdin.isatty() and sys.stderr.isatty())
    if not tty():
        return "needs a terminal: a person runs it by hand, never a script or an agent"
    chain = _ancestry(proc, pid if pid is not None else os.getpid())
    if any(re.search(r"(^|[/ ])(claude|claude-agent-acp)( |$)", c) for c in chain):
        return "started under an agent session (claude in the process chain): refused"
    phrase = PHRASE.format(host=hostname or socket.gethostname())
    if ask(f"Type '{phrase}' to continue: ").strip() != phrase:
        return "not confirmed"
    return None


# ----------------------------------------------------------------------------------- main

def _sealed(tool_dir: Path) -> Optional[str]:
    """apply/undo run only from root-owned code no agent can change underneath them."""
    for path in [tool_dir, *tool_dir.rglob("*"), HERE.parent / "doors" / "doors.py"]:
        st = path.lstat()
        if st.st_uid != 0 or st.st_mode & 0o022:
            return f"{path} is not root-owned and closed to others: run the installed copy"
    return None


def main(argv: Optional[list[str]] = None, host: Optional[doors.Host] = None,
         gate: Callable[[dict], Optional[str]] = human_gate,
         tool_dir: Path = HERE) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("action", choices=("init", "status", "check", "plan", "apply", "verify",
                                       "undo-plan", "undo"))
    ap.add_argument("--agent-user", help="init: the coding agents' OS user")
    ap.add_argument("--admin", action="append", default=[], help="init: an admin's user name")
    args = ap.parse_args(argv)
    host = host or doors.Host()
    try:
        if args.action == "init":
            if doors._read(host, CONFIG) is not None:
                print(f"{CONFIG} exists; nothing changed")
                return 0
            if not args.agent_user:
                print("init needs --agent-user", file=sys.stderr)
                return 2
            cfg = default_config(args.agent_user)
            cfg["admins"] = args.admin
            _write_config(host, cfg)
            print(f"{CONFIG} written: state building (nothing else changed)")
            return 0
        cfg = load_config(host)
        if args.action == "status":
            print(f"state {cfg['state']}; builder_data_identity {cfg['builder_data_identity']}; "
                  f"agent user {cfg['agent_user']}; admins {', '.join(cfg['admins']) or 'none'}")
            return 0
        if args.action == "verify":
            problems = verify(host, cfg)
            for line in problems:
                print(f"PROBLEM {line}")
            print("handover: " + ("not in force" if problems else "in force"))
            return 1 if problems else 0
        if args.action in ("check", "plan", "apply"):
            found = blockers(host, cfg)
            for line in found:
                print(f"BLOCKER {line}")
            for line in warnings(host, cfg):
                print(f"WILL STOP {line}")
            if args.action == "check":
                print(f"handover: {len(found)} blocker(s)")
                return 1 if found else 0
            lines, steps = apply_steps(host, cfg, tool_dir)
        else:
            if cfg["state"] != "handed-over":
                print("not handed over: nothing to undo")
                return 0 if args.action == "undo-plan" else 1
            found = []
            lines, steps = undo_steps(host, cfg)
        for n, line in enumerate(lines, 1):
            print(f"{n:3}. {line}")
        if args.action in ("plan", "undo-plan"):
            print("dry run: nothing changed" + (f"; apply would refuse: {len(found)} blocker(s)"
                                                if found else ""))
            return 1 if found else 0
        if found:
            print(f"refused: {len(found)} blocker(s); nothing changed", file=sys.stderr)
            return 1
        if host.live:
            why = _sealed(tool_dir)
            if why:
                print(f"refused: {why}; nothing changed", file=sys.stderr)
                return 2
        why = gate(cfg)
        if why:
            print(f"refused: {why}; nothing changed", file=sys.stderr)
            doors._journal(host, ITEM, f"{args.action} refused: {why}")
            return 2
        doors._journal(host, ITEM, f"{args.action} start ({len(steps)} steps)")
        for step in steps:
            step.run()
            doors._journal(host, ITEM, f"done: {step.what}")
        doors._journal(host, ITEM, f"{args.action} done")
        print(f"handover: {args.action} done; now run: plx-handover verify")
        return 0
    except doors.Refused as error:
        print(f"refused: {error}", file=sys.stderr)
        if args.action in ("apply", "undo"):
            doors._journal(host, ITEM, f"{args.action} stopped: {error}")
            print("the steps before this one stay applied; `undo-plan` shows the way back",
                  file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
