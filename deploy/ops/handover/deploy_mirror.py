#!/usr/bin/env python3
"""The deploy pipeline's source of code after the handover: a root-owned bare mirror of the
protected repo's main branch, fetched from the URL pinned in root's /etc/plx/deploy.env, never
the agent's checkout (its .git/config, hooks and remotes are the agent's to change: a root
`git fetch` there would run the agent's core.sshCommand/uploadpack, and its "origin" could be a
fake main).

    deploy_mirror.py check --env /etc/plx/deploy.env --sha <40-hex>
        exit 0: the settings are safe, the mirror is synced from the pinned URL and the SHA is
        on its main; exit 2 with the reason on stderr otherwise.
    deploy_mirror.py settings --env /etc/plx/deploy.env
        the settings check alone (every other verb).

Run by plx-deploy-run (root). Every git call gets a clean environment: no system or global
git config, HOME=/root, a fixed PATH, no terminal prompt; the mirror is a bare repository
owned by root with nothing group/other-writable, so it carries no hook or config anyone else
wrote.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import Optional

MIRROR = "/var/lib/plx-deploy-mirror/repo.git"
# URL forms accepted for the pinned upstream: the hosted repo over https or ssh only (a local
# path or file:// would run upload-pack inside a repository someone else may control)
URL = re.compile(r"^(https://[A-Za-z0-9.-]+/[\w.-]+/[\w.-]+?(\.git)?|"
                 r"(ssh://)?git@[A-Za-z0-9.-]+[:/][\w.-]+/[\w.-]+?(\.git)?)$")
SHA = re.compile(r"^[0-9a-f]{40}$")
# paths plx-release executes or writes as root: each must be root's and closed to others
TRUSTED_KEYS = ("PLX_VENV", "PLX_NODE", "PLX_RELEASES")
ALLOWED_KEYS = {"PLX_REPO", "PLX_DEPLOY_MIRROR_URL", "PLX_DEPLOY_SSH_KEY", *TRUSTED_KEYS,
                "PLX_STATE", "PLX_RELEASE_OWNER", "PLX_API_URL", "PLX_ONTOLOGY_PG", "PLX_TZ",
                "PLX_USER", "PLX_GROUP", "PLX_HOME", "PLX_CONFIG", "PLX_SCRATCH"}


class Refused(Exception):
    pass


def read_env(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            raise Refused(f"{path}: a line that is not KEY=value")
        out[key] = value.strip().strip("'\"")
    return out


def closed(path: Path, owner: int, top: Path = Path("/")) -> Optional[str]:
    """None when ``path`` (resolved) and every directory above it up to ``top`` belong to
    ``owner`` and no one else may write them (a directory others may write must be sticky);
    else why not. ``top`` is / on the host (tests: their temporary directory)."""
    try:
        real = path.resolve(strict=True)
    except OSError:
        return f"{path} does not exist"
    top = top.resolve()
    for p in [real, *real.parents]:
        if p != top and top not in p.parents:
            break
        st = p.lstat()
        if st.st_uid != owner:
            return f"{p} is not owned by uid {owner}"
        if st.st_mode & 0o022 and not (stat.S_ISDIR(st.st_mode) and st.st_mode & stat.S_ISVTX):
            return f"{p} is writable by others"
    return None


def closed_tree(path: Path, owner: int, top: Path = Path("/")) -> Optional[str]:
    why = closed(path, owner, top)
    if why:
        return why
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            st = os.lstat(os.path.join(root, name))
            if st.st_uid != owner or (st.st_mode & 0o022 and not stat.S_ISLNK(st.st_mode)):
                return f"{os.path.join(root, name)} is not owned by uid {owner} or is writable by others"
    return None


def check_settings(env: dict[str, str], mirror: str, owner: int,
                   url_ok=URL.fullmatch, top: Path = Path("/")) -> str:
    """The pinned URL, after checking the settings plx-release will read as root."""
    unknown = set(env) - ALLOWED_KEYS
    if unknown:
        raise Refused(f"deploy settings have keys the pipeline does not know: {sorted(unknown)}")
    if env.get("PLX_REPO") != mirror:
        raise Refused(f"PLX_REPO must be the root-owned mirror {mirror}, not "
                      f"{env.get('PLX_REPO')!r} (never the agent's checkout)")
    url = env.get("PLX_DEPLOY_MIRROR_URL", "")
    if not url_ok(url):
        raise Refused("PLX_DEPLOY_MIRROR_URL must be the hosted repo's https or ssh URL")
    for key in TRUSTED_KEYS:
        if key in env:
            why = closed(Path(env[key]), owner, top)
            if why:
                raise Refused(f"{key}: {why}")
    key = env.get("PLX_DEPLOY_SSH_KEY")
    if key:
        why = closed(Path(key), owner, top)
        if why:
            raise Refused(f"PLX_DEPLOY_SSH_KEY: {why}")
    return url


def git_env(home: str, ssh_key: Optional[str]) -> dict[str, str]:
    env = {"PATH": "/usr/bin:/bin", "HOME": home, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    ssh = "ssh -o BatchMode=yes -o IdentitiesOnly=yes -F /dev/null"
    if ssh_key:
        ssh += f" -i {ssh_key}"
    env["GIT_SSH_COMMAND"] = ssh
    return env


def git(mirror: str, args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "--git-dir", mirror, *args], env=env, capture_output=True,
                          text=True, cwd="/")


def sync(mirror: str, url: str, owner: int, env: dict[str, str],
         top: Path = Path("/")) -> None:
    os.umask(0o022)      # the mirror's files: the owner's to write, everyone's to read
    if not Path(mirror).exists():
        Path(mirror).parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        done = subprocess.run(["git", "init", "-q", "--bare", mirror], env=env,
                              capture_output=True, text=True, cwd="/")
        if done.returncode:
            raise Refused(f"cannot create the mirror: {done.stderr.strip()[:200]}")
    why = closed_tree(Path(mirror), owner, top)
    if why:
        raise Refused(f"the mirror is not root's alone: {why}")
    # the URL is given on the command line: no remote in the mirror's config is used
    done = git(mirror, ["fetch", "-q", "--no-tags", "--prune", url,
                        "+refs/heads/main:refs/heads/main"], env)
    if done.returncode:
        raise Refused(f"cannot fetch main from the pinned URL: {done.stderr.strip()[:200]}")


def on_main(mirror: str, sha: str, env: dict[str, str]) -> bool:
    if not SHA.fullmatch(sha):
        raise Refused("a full 40-hex SHA is required")
    if git(mirror, ["cat-file", "-e", f"{sha}^{{commit}}"], env).returncode:
        return False
    return git(mirror, ["merge-base", "--is-ancestor", sha, "refs/heads/main"], env).returncode == 0


def check(env_file: Path, sha: str, mirror: str = MIRROR, owner: int = 0,
          home: str = "/root", url_ok=URL.fullmatch, top: Path = Path("/")) -> None:
    """``top`` is the root the paths live under: / on the host, a fake root in tests (the
    settings name the real paths; the mirror is found at ``top`` + ``mirror``)."""
    why = closed(env_file, owner, top)
    if why:
        raise Refused(f"{env_file}: {why}")
    settings = read_env(env_file)
    url = check_settings(settings, mirror, owner, url_ok, top)
    env = git_env(home, settings.get("PLX_DEPLOY_SSH_KEY"))
    on_disk = str(top / mirror.lstrip("/"))
    sync(on_disk, url, owner, env, top)
    if not on_main(on_disk, sha, env):
        raise Refused(f"{sha} is not on main of the pinned repo: only approved commits deploy")


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("action", choices=("check", "settings"))
    ap.add_argument("--env", required=True)
    ap.add_argument("--sha")
    args = ap.parse_args(argv)
    if os.geteuid() != 0:
        print("deploy_mirror: run as root (plx-deploy-run)", file=sys.stderr)
        return 2
    try:
        if args.action == "settings":
            env_file = Path(args.env)
            why = closed(env_file, 0)
            if why:
                raise Refused(f"{env_file}: {why}")
            check_settings(read_env(env_file), MIRROR, 0)
        else:
            check(Path(args.env), args.sha or "")
    except (Refused, OSError) as error:
        print(f"deploy_mirror: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
