#!/usr/bin/env python3
"""The offline web toolchain the Ask's workspace (plx.shell) offers: Node.js, pnpm and a
snapshot of npm packages with their registry metadata, so the skills' package scripts
(web-artifacts-builder's ``init-artifact.sh`` and ``bundle-artifact.sh``, vendored unchanged in
``operating/file_skills``) run in a sandbox with no network, as Claude runs them where it has
one. The model decides what to build with it; nothing here says how a page should look.

    web_toolchain.py install [--root DIR] [--release-age-days N] [--keep N] [--bundles N]
    web_toolchain.py verify  [--root DIR]      # the installed snapshot, checked again offline
    web_toolchain.py status  [--root DIR]

``install`` (online; as an unprivileged user, never root: the registry's scripts run in it):

1. Node.js (``NODE_VERSION``, its SHA-256 for this machine) and pnpm (``PNPM_VERSION``, its
   registry integrity) are fetched and checked; a mismatch stops it.
2. The skill's own scripts run once against the registry in a scratch project, then ``pnpm add``
   of ``EXTRA`` (charting, motion, tables: the libraries a data page commonly uses), so the
   store and the metadata cache hold everything they resolved. pnpm resolves only versions
   published before a fixed cutoff (``--release-age-days`` before now; the wrapper keeps that
   same date at every later run, so offline resolution finds what the store holds): a release
   from the last days that breaks the build (12-14's @lezer/lr 1.4.14 broke Parcel) is never
   taken.
3. Every package's licence is recorded (``MANIFEST.json``); one whose every alternative is a
   strong-copyleft or proprietary licence (``REFUSED``) stops it.
4. The snapshot is checked in the Ask's real sandbox (``operating.ask_shell.Workspace``, no
   network, the snapshot read-only): the same scripts, offline, must build and bundle a page
   that uses the extra libraries into one self-contained HTML file. Only then does
   ``<root>/current`` point to it (one rename); otherwise nothing changes and it says why.
5. The newest ``--keep`` snapshots stay (``current`` among them); older ones are removed.

Layout: ``<root>/snapshots/<id>/`` = ``bin/`` (node, npm, npx, the pnpm wrapper), ``node/``,
``pnpm/``, ``store/``, ``cache/``, ``README.md`` (what it holds and what a build needed, read by
the model), ``MANIFEST.json``, ``sandbox.json`` (the folders pnpm writes, each a session tmpfs;
``ask_shell.web_toolchain`` validates it and binds the snapshot at /opt/plx-web).

Evidence: isolated-fixture (``tests/test_web_toolchain.py``); the real install and offline check
are run on a host (its MANIFEST.json says when, with the timings)."""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, Optional

REPO = Path(__file__).resolve().parents[2]
SKILL = REPO / "operating" / "file_skills" / "web-artifacts-builder" / "scripts"
DEFAULT_ROOT = "/opt/plx-web"
NODE_VERSION = "22.24.0"
# https://nodejs.org/dist/v22.24.0/SHASUMS256.txt
NODE_SHA256 = {
    "x86_64": ("x64", "d97f6cf3dcda8aac8401ffc168b0e6b6debb387a10816752e40e4bc88de33fa2"),
    "aarch64": ("arm64", "2c80687029b236cb3db838be270e061391b6cee0bf32ac9aa303a3f15c405152"),
}
PNPM_VERSION = "10.34.10"
PNPM_INTEGRITY = ("sha512-0/VP2B0ZRYbSINWus5ieYnqjzQrYomFiuuKkpuCkF41emQVtjTP2MDSwYz2pQsf1n4Q7q6"
                  "Nxapg3qCbJqqAeSg==")
# installed beside the skill's own set: what a data page commonly reaches for (all MIT, ISC or
# Apache-2.0); anything they depend on installs offline too
EXTRA = ("recharts", "motion", "framer-motion", "d3", "@types/d3", "chart.js",
         "react-chartjs-2", "echarts", "echarts-for-react", "@tanstack/react-table")
# the folders pnpm writes inside the snapshot at run time (its store's project registry, the
# cache ``pnpm create`` installs into): each a session tmpfs in the sandbox
WRITABLE = ("store/v10/projects", "cache/dlx")
PROJECT = "plxcheck"
# legal safety (class 3): a package whose every alternative names one of these stops the
# install (SPDX ids; "UNLICENSED" is npm's word for proprietary)
REFUSED = ("GPL", "AGPL", "LGPL", "SSPL", "BUSL", "UNLICENSED", "Commons-Clause", "Elastic")
NET_SECONDS = 120        # one download: a hung socket only
STEP_SECONDS = 1800      # one seeding step against the registry: a hung run only
SECRETS = ("KEY", "SECRET", "TOKEN", "PASSWORD", "CREDENTIAL", "DSN")


class Refused(Exception):
    """The install stops here, saying why; nothing installed changes."""


# ---------------------------------------------------------------------------------------------
# what a build here needs (the README says these; the check runs exactly them)

BUILD_NOTES = (
    "The Vite template's index.html links /favicon.svg, which the project does not have: the "
    "bundle fails until that line is removed.",
    "Parcel follows a package's \"exports\" only with \"@parcel/resolver-default\": "
    "{\"packageExports\": true} in package.json; the Radix packages shadcn/ui uses import "
    "through them.",
)


def build_script(skill: str, extra: tuple[str, ...]) -> str:
    """The skill's own flow, plus the two notes, ending in ``bundle.html``: run once online to
    fill the store, then offline in the sandbox as the check."""
    app = (
        'import { useState } from "react"\n'
        'import { motion } from "motion/react"\n'
        'import { LineChart, Line, XAxis, YAxis, ResponsiveContainer } from "recharts"\n'
        'import * as d3 from "d3"\n'
        'import { Slider } from "@/components/ui/slider"\n'
        'import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"\n'
        'export default function App() {\n'
        '  const [k, setK] = useState([3])\n'
        '  const rows = d3.range(12).map((x) => ({ x, v: x * k[0] }))\n'
        '  return <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }}>\n'
        '    <Tabs defaultValue="a"><TabsList><TabsTrigger value="a">A</TabsTrigger></TabsList></Tabs>\n'
        '    <Slider value={k} onValueChange={setK} max={10} />\n'
        '    <div style={{ height: 200 }}><ResponsiveContainer><LineChart data={rows}>\n'
        '      <XAxis dataKey="x" /><YAxis /><Line dataKey="v" /></LineChart></ResponsiveContainer></div>\n'
        '  </motion.div>\n'
        '}\n')
    exports = ("const f='package.json',p=JSON.parse(require('fs').readFileSync(f,'utf8'));"
               "p['@parcel/resolver-default']={packageExports:true};"
               "require('fs').writeFileSync(f,JSON.stringify(p,null,2))")
    return "\n".join([
        "set -euo pipefail",
        f"rm -rf {PROJECT}",
        "s=$(date +%s)",
        f"bash {skill}/init-artifact.sh {PROJECT} > init.log 2>&1 || {{ tail -n 30 init.log; exit 11; }}",
        "echo INIT_SECONDS=$(( $(date +%s) - s ))",
        f"cd {PROJECT}",
        "sed -i '/favicon\\.svg/d' index.html",
        f"node -e \"{exports}\"",
        f"pnpm add {' '.join(extra)} > ../add.log 2>&1 || {{ tail -n 30 ../add.log; exit 12; }}",
        "cat > src/App.tsx <<'PLXAPP'",
        app + "PLXAPP",
        "s=$(date +%s)",
        f"bash {skill}/bundle-artifact.sh > ../bundle.log 2>&1 || {{ tail -n 30 ../bundle.log; exit 13; }}",
        "echo BUNDLE_SECONDS=$(( $(date +%s) - s ))",
        "test -s bundle.html",
        "echo BUNDLE_BYTES=$(stat -c %s bundle.html)",
        # one self-contained file: nothing it loads from anywhere
        "if grep -Eo '(src|href)=\"(https?:)?//[^\"]*\"' bundle.html; then exit 14; fi",
        "echo CHECK_OK",
    ])


# ---------------------------------------------------------------------------------------------
# licences

def refused(licence: Any) -> bool:
    """Whether a package's licence (npm's ``license`` field) leaves no acceptable alternative:
    an SPDX expression passes when any ``OR`` branch names nothing in ``REFUSED``."""
    if not isinstance(licence, str) or not licence.strip():
        return False          # unstated: recorded and listed for a person, not refused
    branches = re.split(r"\s+OR\s+", licence.strip().strip("()"))
    return all(any(tok.upper().startswith(r.upper()) for r in REFUSED
                   for tok in re.findall(r"[A-Za-z0-9.+-]+", b)) for b in branches)


def licences(project: Path) -> list[dict[str, Any]]:
    """Every package installed in ``project`` (pnpm's virtual store: each entry's own
    package), with its licence as it states it."""
    seen: dict[tuple[str, str], Any] = {}
    store = project / "node_modules" / ".pnpm"
    for entry in sorted(store.iterdir()) if store.is_dir() else []:
        mods = entry / "node_modules"
        if not mods.is_dir():
            continue
        for pkg in mods.iterdir():
            dirs = sorted(pkg.iterdir()) if pkg.name.startswith("@") and pkg.is_dir() else [pkg]
            for d in dirs:
                if d.is_symlink():
                    continue      # a dependency link, listed under its own entry
                try:
                    meta = json.loads((d / "package.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                lic = meta.get("license")
                if lic is None and isinstance(meta.get("licenses"), list):
                    lic = " OR ".join(str(x.get("type")) for x in meta["licenses"]
                                      if isinstance(x, dict))
                if isinstance(lic, dict):
                    lic = lic.get("type")
                seen[(str(meta.get("name")), str(meta.get("version")))] = lic
    return [{"name": n, "version": v, "license": lic} for (n, v), lic in sorted(seen.items())]


# ---------------------------------------------------------------------------------------------
# fetching

def _fetch(url: str, dest: Path) -> Path:
    req = urllib.request.Request(url, headers={"User-Agent": "plx-web-toolchain"})
    with urllib.request.urlopen(req, timeout=NET_SECONDS) as resp, open(dest, "wb") as fh:
        shutil.copyfileobj(resp, fh)
    return dest


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _integrity(path: Path) -> str:
    h = hashlib.sha512()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return "sha512-" + base64.b64encode(h.digest()).decode("ascii")


def _extract(archive: Path, into: Path) -> None:
    """``archive``'s one top folder as ``into`` (tarfile's ``data`` filter: nothing outside
    it, no device, no setuid, no group or other write)."""
    tmp = into.with_name(into.name + ".x")
    with tarfile.open(archive) as tar:
        tar.extractall(tmp, filter="data")
    tops = list(tmp.iterdir())
    if len(tops) != 1 or not tops[0].is_dir() or tops[0].is_symlink():
        raise Refused(f"{archive.name}: not one top folder")
    tops[0].rename(into)
    tmp.rmdir()


def node_and_pnpm(snap: Path, dl: Path) -> None:
    """Node.js and pnpm into ``snap``, each checked against its pinned digest."""
    machine = platform.machine()
    if machine not in NODE_SHA256:
        raise Refused(f"no pinned Node.js for {machine}")
    arch, want = NODE_SHA256[machine]
    name = f"node-v{NODE_VERSION}-linux-{arch}.tar.xz"
    got = _fetch(f"https://nodejs.org/dist/v{NODE_VERSION}/{name}", dl / name)
    if _sha256(got) != want:
        raise Refused(f"{name}: SHA-256 differs from the pinned one")
    _extract(got, snap / "node")
    name = f"pnpm-{PNPM_VERSION}.tgz"
    got = _fetch(f"https://registry.npmjs.org/pnpm/-/{name}", dl / name)
    if _integrity(got) != PNPM_INTEGRITY:
        raise Refused(f"{name}: integrity differs from the pinned one")
    _extract(got, snap / "pnpm")
    (snap / "bin").mkdir()
    for tool in ("node", "npm", "npx"):
        os.symlink(f"../node/bin/{tool}", snap / "bin" / tool)


def wrapper(cutoff: int) -> str:
    """bin/pnpm: pnpm over this snapshot's own store and cache, offline unless the caller says
    otherwise (only ``install`` does), resolving only versions published before ``cutoff``
    (epoch seconds; pnpm counts minutes back from now, so the count grows with the date).
    Host protection: a run holds one of
    the snapshot's ``locks/`` files (``--bundles``) with flock, which works on a file opened
    read-only, so every sandbox sharing the snapshot shares the slots; a run that waits says so
    once. A pnpm run inside a held one (``PLX_BUILD_SLOT``) takes no second slot."""
    return "\n".join([
        "#!/bin/bash",
        "# pnpm over this snapshot's own store (deploy/ask-shell/web_toolchain.py)",
        'top=$(dirname "$(dirname "$(readlink -f "$0")")")',
        'if [ -z "${PLX_BUILD_SLOT:-}" ] && [ -d "$top/locks" ]; then',
        '  said=""',
        '  while :; do',
        '    for f in "$top"/locks/*; do',
        '      exec 9<"$f"',
        '      if flock -n 9; then export PLX_BUILD_SLOT="$f"; break 2; fi',
        '      exec 9<&-',
        '    done',
        '    [ -n "$said" ] || { echo "pnpm: every build slot on this server is in use;' 
        ' waiting for one" >&2; said=1; }',
        '    sleep 1',
        '  done',
        'fi',
        'export npm_config_store_dir="${npm_config_store_dir:-$top/store}"',
        'export npm_config_cache_dir="${npm_config_cache_dir:-$top/cache}"',
        'export npm_config_offline="${npm_config_offline:-true}"',
        f'export npm_config_minimum_release_age=$(( ($(date +%s) - {cutoff}) / 60 ))',
        "export npm_config_update_notifier=false",
        'exec "$top/node/bin/node" "$top/pnpm/bin/pnpm.cjs" "$@"',
        ""])


def _clean_env(home: Path, snap: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not any(s in k.upper() for s in SECRETS)
           and not k.startswith(("npm_config_", "NPM_CONFIG_", "PLX_"))}
    env.update({"HOME": str(home), "PATH": f"{snap}/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
                "npm_config_offline": "false"})
    return env


# ---------------------------------------------------------------------------------------------
# the check in the real sandbox

def check(web_root: Path) -> dict[str, Any]:
    """The snapshot ``web_root/current`` names, checked in the Ask's own sandbox, offline:
    ``{"ok": bool, "seconds": {...}, "bytes": n, "said": tail}``."""
    sys.path.insert(0, str(REPO))
    from operating import ask_shell
    from operating.tmp import mkdtemp
    ok, why = ask_shell.available()
    if not ok:
        return {"ok": False, "said": f"the Ask's sandbox cannot be made here: {why}"}
    web, why = ask_shell.web_toolchain(str(web_root))
    if not web:
        return {"ok": False, "said": f"the sandbox would not bind it: {why}"}
    base = Path(mkdtemp(prefix="plx-web-check-"))
    ws = ask_shell.Workspace(lambda name, args: {"refused": "no data in the toolchain check"},
                             base=base, session_seconds=STEP_SECONDS, web_root=str(web_root))
    try:
        t = time.monotonic()
        got = ws.run(build_script(f"{ask_shell.SKILLS_AT}/web-artifacts-builder/scripts", EXTRA))
        took = round(time.monotonic() - t, 1)
    finally:
        ws.close()
        shutil.rmtree(base, ignore_errors=True)
    out = str(got.get("stdout") or "")
    vals = dict(re.findall(r"^([A-Z_]+)=(\d+)$", out, re.M))
    return {"ok": got.get("exit_code") == 0 and "CHECK_OK" in out.split(),
            "exit_code": got.get("exit_code"), "seconds": {
                "init": int(vals.get("INIT_SECONDS", -1)),
                "bundle": int(vals.get("BUNDLE_SECONDS", -1)), "whole": took},
            "bytes": int(vals.get("BUNDLE_BYTES", 0)),
            "said": (out + str(got.get("stderr") or ""))[-3000:]}


# ---------------------------------------------------------------------------------------------
# install

def _readme(snap_id: str, cutoff: int, top: list[dict[str, Any]], counts: dict[str, int],
            checked: dict[str, Any]) -> str:
    day = dt.datetime.fromtimestamp(cutoff, dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        "# Offline web toolchain (plx.shell)", "",
        f"Snapshot {snap_id}. Node.js {NODE_VERSION}, pnpm {PNPM_VERSION} (`pnpm` here is "
        "offline: it installs from this snapshot's store only). The store holds the packages "
        "below at these versions and everything they depend on, as published on the npm "
        f"registry before {day}; pnpm here resolves only versions published before then. A "
        "package or version outside it fails to install, saying it is not in the store. npm "
        "and npx have no offline copy and no network.", "",
        "Installed when the snapshot was made (web-artifacts-builder's init-artifact.sh and "
        "bundle-artifact.sh, unchanged, then `pnpm add` of the rest):", ""]
    lines += [f"- {p['name']} {p['version']} ({p['license'] or 'licence unstated'})"
              for p in top]
    lines += ["", "What a build here needed when the snapshot was checked (the check ran "
              "exactly these):", ""] + [f"- {n}" for n in BUILD_NOTES]
    secs = checked.get("seconds") or {}
    lines += ["", f"The check: init-artifact.sh {secs.get('init')} s, bundle-artifact.sh "
              f"{secs.get('bundle')} s for a page using recharts, motion, d3 and shadcn/ui "
              f"({checked.get('bytes')} bytes, one file), offline in the sandbox.", "",
              "Licences of all " + str(sum(counts.values())) + " packages in the store: "
              + ", ".join(f"{k} {v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1]))
              + " (MANIFEST.json lists each).", ""]
    return "\n".join(lines)


def _top(project: Path, all_pkgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    meta = json.loads((project / "package.json").read_text(encoding="utf-8"))
    names = sorted({*meta.get("dependencies", {}), *meta.get("devDependencies", {})})
    out = []
    for name in names:
        try:
            got = json.loads((project / "node_modules" / name / "package.json")
                             .read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise Refused(f"{name} is in package.json but not installed")
        lic = next((p["license"] for p in all_pkgs if p["name"] == name
                    and p["version"] == got.get("version")), got.get("license"))
        out.append({"name": name, "version": got.get("version"), "license": lic})
    return out


def _safe_mode(path: Path) -> None:
    """No group or other write anywhere in the snapshot (``ask_shell.web_toolchain`` checks)."""
    for d, dirs, files in os.walk(path):
        for name in [*dirs, *files]:
            p = os.path.join(d, name)
            if not os.path.islink(p):
                mode = os.lstat(p).st_mode
                if mode & 0o022:
                    os.chmod(p, mode & ~0o022)
    os.chmod(path, os.stat(path).st_mode & ~0o022)


def install(root: Path, release_age_days: int, keep: int, bundles: int = 2
            ) -> dict[str, Any]:
    if os.geteuid() == 0:
        raise Refused("run as an unprivileged user (the registry's scripts run in it); "
                      "deploy/ask-shell/install.sh runs it as the API's user")
    root.mkdir(mode=0o755, parents=True, exist_ok=True)
    (root / "snapshots").mkdir(mode=0o755, exist_ok=True)
    now = int(time.time())
    cutoff = (now - release_age_days * 86400) // 60 * 60
    snap_id = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    # built and checked under its own staging root, moved into place only once it passed
    stage = Path(tempfile.mkdtemp(prefix=".staging-", dir=root))
    os.chmod(stage, 0o755)
    try:
        snap = stage / "snapshots" / snap_id
        snap.mkdir(parents=True)
        os.chmod(stage / "snapshots", 0o755)
        dl, seed = stage / "dl", stage / "seed"
        dl.mkdir()
        (seed / "home").mkdir(parents=True)
        node_and_pnpm(snap, dl)
        (snap / "bin" / "pnpm").write_text(wrapper(cutoff), encoding="utf-8")
        os.chmod(snap / "bin" / "pnpm", 0o755)
        env = _clean_env(seed / "home", snap)
        done = subprocess.run(["bash", "-c", build_script(str(SKILL), EXTRA)], cwd=seed,
                              env=env, capture_output=True, text=True, timeout=STEP_SECONDS)
        if done.returncode != 0 or "CHECK_OK" not in done.stdout.split():
            raise Refused("the online build did not finish (exit "
                          f"{done.returncode}): {(done.stdout + done.stderr)[-2000:]}")
        pkgs = licences(seed / PROJECT)
        bad = [p for p in pkgs if refused(p["license"])]
        if bad:
            raise Refused("licences refused: " + ", ".join(
                f"{p['name']}@{p['version']} ({p['license']})" for p in bad))
        top = _top(seed / PROJECT, pkgs)
        (snap / "locks").mkdir()      # the build slots the wrapper takes (``wrapper``)
        for i in range(1, bundles + 1):
            (snap / "locks" / f"slot-{i}").write_text("", encoding="utf-8")
        for rel in WRITABLE:          # pnpm's own run-time folders: emptied, a tmpfs later
            shutil.rmtree(snap / rel, ignore_errors=True)
            (snap / rel).mkdir(parents=True)
        (snap / "sandbox.json").write_text(json.dumps(
            {"version": 1, "writable": list(WRITABLE)}) + "\n", encoding="utf-8")
        shutil.rmtree(seed, ignore_errors=True)
        shutil.rmtree(dl, ignore_errors=True)
        _safe_mode(snap)
        os.symlink(f"snapshots/{snap_id}", stage / "current")
        checked = check(stage)
        if not checked["ok"]:
            raise Refused("the offline check in the sandbox failed: " + checked["said"])
        counts: dict[str, int] = {}
        for p in pkgs:
            counts[str(p["license"] or "unstated")] = counts.get(
                str(p["license"] or "unstated"), 0) + 1
        (snap / "README.md").write_text(_readme(snap_id, cutoff, top, counts, checked),
                                        encoding="utf-8")
        manifest = {"id": snap_id, "made_at": now, "cutoff": cutoff,
                    "release_age_days": release_age_days, "machine": platform.machine(),
                    "node": NODE_VERSION, "pnpm": PNPM_VERSION, "extra": list(EXTRA),
                    "top": top, "packages": pkgs, "check": checked}
        (snap / "MANIFEST.json").write_text(json.dumps(manifest, indent=1) + "\n",
                                            encoding="utf-8")
        _safe_mode(snap)
        os.rename(snap, root / "snapshots" / snap_id)
        link = root / f".current-{snap_id}"
        os.symlink(f"snapshots/{snap_id}", link)
        os.replace(link, root / "current")       # one rename: sessions see old or new
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    removed = prune(root, keep)
    return {"installed": snap_id, "check": checked, "removed": removed,
            "packages": len(pkgs)}


def prune(root: Path, keep: int) -> list[str]:
    """The newest ``keep`` snapshots stay, and always the one ``current`` names."""
    snaps = sorted(p.name for p in (root / "snapshots").iterdir() if p.is_dir())
    current = os.path.basename(os.path.realpath(root / "current"))
    gone = [s for s in snaps[:-max(1, keep)] if s != current]
    for s in gone:
        shutil.rmtree(root / "snapshots" / s)
    return gone


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("action", choices=("install", "verify", "status"))
    ap.add_argument("--root", default=DEFAULT_ROOT)
    ap.add_argument("--release-age-days", type=int, default=30)
    ap.add_argument("--keep", type=int, default=2)
    ap.add_argument("--bundles", type=int, default=2,
                    help="pnpm runs (installs, bundles) at once across every session")
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()
    try:
        if a.action == "install":
            if a.release_age_days < 1 or a.bundles < 1:
                raise Refused("--release-age-days and --bundles are at least 1")
            print(json.dumps(install(root, a.release_age_days, a.keep, a.bundles)))
            return 0
        if a.action == "verify":
            got = check(root)
            print(json.dumps(got))
            return 0 if got["ok"] else 1
        sys.path.insert(0, str(REPO))
        from operating import ask_shell
        web, why = ask_shell.web_toolchain(str(root))
        print(json.dumps({"bound": bool(web), "snapshot": web[0] if web else None,
                          "why_not": why}))
        return 0 if web else 1
    except Refused as exc:
        print(json.dumps({"refused": str(exc)}), file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
