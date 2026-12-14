"""Test hosts only (``tests.hermetic_accounts`` puts this directory first on PYTHONPATH of a
test's subprocesses and applies the same in-process).

deploy/service-users.json names service accounts the box has (plx-ops, plx-spark-ops) that a
Spark test host does not, and ``deploy/render.py`` refuses (rightly) to render a unit for an
account the host lacks. Here an account the host does not have is answered as an unprivileged
stand-in ONLY when the map names it; every other name is the host's own answer (a real
account wins, an unknown one still raises KeyError). Nothing in the product imports this."""
from __future__ import annotations

import json
from pathlib import Path
import pwd

_MAP = Path(__file__).resolve().parents[2] / "deploy" / "service-users.json"
_real = getattr(pwd.getpwnam, "_plx_real", pwd.getpwnam)


def _mapped() -> dict[str, str]:
    try:
        data = json.loads(_MAP.read_text())
    except (OSError, ValueError):
        return {}
    homes = data.get("homes") or {}
    return {u: homes.get(u, f"/var/lib/{u}") for u in (data.get("units") or {}).values()
            if isinstance(u, str)}


def getpwnam(name: str) -> pwd.struct_passwd:
    try:
        return _real(name)
    except KeyError:
        home = _mapped().get(name)
        if home is None:
            raise
        return pwd.struct_passwd((name, "x", 65534, 65534, name, home, "/usr/sbin/nologin"))


getpwnam._plx_real = _real  # type: ignore[attr-defined]
pwd.getpwnam = getpwnam
