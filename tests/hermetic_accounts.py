"""``install()`` for a test module's ``setUpModule``: the service accounts
deploy/service-users.json names answer on a test host that lacks them (``tests/hermetic/
sitecustomize.py``), in this process and in every subprocess the test starts (PYTHONPATH);
``uninstall()`` in ``tearDownModule`` puts both back. A host with the accounts (the box) is
answered by its own accounts, unchanged."""
from __future__ import annotations

import os
from pathlib import Path
import pwd

DIR = str(Path(__file__).resolve().parent / "hermetic")
_saved: list = []


def install() -> None:
    _saved.append((os.environ.get("PYTHONPATH"), pwd.getpwnam))
    os.environ["PYTHONPATH"] = os.pathsep.join(
        [DIR] + [p for p in (os.environ.get("PYTHONPATH") or "").split(os.pathsep) if p])
    import runpy
    runpy.run_path(os.path.join(DIR, "sitecustomize.py"))


def uninstall() -> None:
    if not _saved:
        return
    path, getpw = _saved.pop()
    pwd.getpwnam = getpw
    if path is None:
        os.environ.pop("PYTHONPATH", None)
    else:
        os.environ["PYTHONPATH"] = path
