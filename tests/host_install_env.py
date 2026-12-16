"""One isolated host for the installer's tests (``deploy/ops/host/install.py``): every path
the installer reads or writes (systemd dirs, host.d, the ops lib and state, runtime
controls, the Caddy funnel, its env and backups) under a test's own root, so no test reads
or names a path of the host it runs on (12-15: the funnel's /etc/plx path made the installer
tests pass on the box, which holds it, and fail on a Spark, which does not)."""
from __future__ import annotations

from pathlib import Path
from typing import Any


def isolated_env(root: Path, ops: Path | None = None) -> Path:
    """A deploy env file under ``root`` naming only paths under it."""
    env = root / "deploy.env"
    env.write_text("\n".join([
        "PLX_USER=someone", f"PLX_HOME={root}/home", "PLX_RELEASES=/srv/rel",
        f"PLX_SYSTEMD_DIR={root}/etc", f"PLX_USER_SYSTEMD_DIR={root}/user",
        f"PLX_HOST_D={root}/host.d", f"PLX_OPS_LIB={root}/lib",
        f"PLX_HOST_OPS={ops or root / 'var'}", f"PLX_CONTROL_DIRS={root}/control",
        f"PLX_CADDYFILE_FUNNEL={root}/etc-plx/Caddyfile-funnel",
        f"PLX_CADDY_ENV={root}/etc-plx/workbench-caddy.env",
        f"PLX_CADDY_BAK_DIR={root}/etc-plx/bak", ""]))
    return env


def lay_down(install: Any, values: Any, layout: Any) -> None:
    """What an install writes, without sudo: every file deploy/ and host.d render, the ops
    scripts and the Caddy funnel, and the ``enable`` link of every expected timer and path
    unit it switches on (systemd's record of it)."""
    want = install.wanted(values, layout)
    for scope, root in (("system", layout.system), ("user", layout.user)):
        for rel, text in want[scope].items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(text)
    for scope, unit, _note in install.unenabled(want, layout):
        root = layout.system if scope == "system" else layout.user
        link = root / "timers.target.wants" / unit
        link.parent.mkdir(parents=True, exist_ok=True)
        if not link.is_symlink():
            link.symlink_to(root / unit)
    for source, rel in install.scripts():
        (layout.lib / rel).parent.mkdir(parents=True, exist_ok=True)
        (layout.lib / rel).write_bytes(source.read_bytes())
    layout.funnel.parent.mkdir(parents=True, exist_ok=True)
    layout.funnel.write_text(install.funnel_wanted())
