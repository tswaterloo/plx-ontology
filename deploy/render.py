#!/usr/bin/env python3
"""Render the host's systemd units from the templates in deploy/ (no username or home path
is committed; the units name them as ``@PLX_USER@``, ``@PLX_GROUP@``, ``@PLX_HOME@``,
``@PLX_CURRENT@`` and ``@PLX_HOSTNAME@``).

Service users (deploy/service-users.json, before the handover switch, RUNBOOK.md): a unit
named there renders with that service user as ``@PLX_USER@``/``@PLX_GROUP@`` and its home
``/var/lib/<user>`` (``home`` in the file when it differs) as ``@PLX_HOME@``; a drop-in
``<unit>.d/x.conf`` follows its unit. ``@PLX_SECRETS@`` (the services' credential files,
default ``@PLX_HOME@/.config/plx``) and ``@PLX_SETTINGS@`` (plain settings, same default) are
the host's (``/etc/plx/svc`` and ``/etc/plx/host`` once the services moved). A user the map
names that has no account on this host stops the render (exit 1): a unit must never fall
back to the agent's account silently.

    python3 deploy/render.py --out DIR [--env ~/.config/plx/deploy.env] [--user]

System units (default): ``deploy/systemd/*.{service,timer,path}``, the host drop-ins
``deploy/systemd/host/<unit>.d/*.conf`` and ``deploy/backup/*.{service,timer}`` land in DIR
laid out as ``/etc/systemd/system`` (``DIR/<unit>`` and ``DIR/<unit>.d/<conf>``), for the
operator to copy with sudo. ``--user`` renders the user units (``deploy/user``) laid out
as ``~/.config/systemd/user``. A placeholder without a value stops the render (exit 1).
"""
from __future__ import annotations

import argparse
import json
import os
import pwd
from pathlib import Path
import re
import sys

DEPLOY = Path(__file__).resolve().parent
PLACEHOLDER = re.compile(r"@(PLX_[A-Z_]+)@")
UNIT = ("*.service", "*.timer", "*.path", "*.target", "*.slice")
CHECK_DROPINS = "plx-api-check@.service.d"
# The Ask's standby (PLX_ASK_STANDBY_DSN and the tunnel it needs) is defined once, in the
# API's drop-in; every job that reads that standby gets the very same file (12-15: the people
# map's unit read only /etc/plx/workbench-api.env, had no standby named and failed nightly).
ASK_STANDBY_DROPIN = "zz-ask-standby.conf"
ASK_STANDBY_READERS = ("plx-people-map.service.d", "plx-link-judge.service.d")
SERVICE_USERS = DEPLOY / "service-users.json"


def load_env(path: Path, environ=os.environ) -> dict[str, str]:
    """KEY=value lines of the host file over the defaults deploy/lib.sh uses."""
    values = {"PLX_USER": environ.get("USER", ""), "PLX_HOME": environ.get("HOME", ""),
              "PLX_RELEASES": "/data/plx-releases", "PLX_REPO": "/data/OntologyProject"}
    if path.is_file():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip().strip('"').strip("'")
    values.setdefault("PLX_GROUP", values["PLX_USER"])
    values.setdefault("PLX_CURRENT", values["PLX_RELEASES"].rstrip("/") + "/current")
    values.setdefault("PLX_HOSTNAME", "localhost")
    if values.get("PLX_HOME"):
        values.setdefault("PLX_SECRETS", values["PLX_HOME"].rstrip("/") + "/.config/plx")
        values.setdefault("PLX_SETTINGS", values["PLX_HOME"].rstrip("/") + "/.config/plx")
    return {k: v for k, v in values.items() if v and "<" not in v}


def load_service_users(path: Path = SERVICE_USERS) -> dict[str, dict[str, str]]:
    """``{unit: {"user": name, "home": dir}}`` from deploy/service-users.json. Anything
    unexpected fails closed (ValueError), never a silent default."""
    if not path.is_file():
        return {}
    data = json.loads(path.read_text())
    units = data.get("units") if isinstance(data, dict) else None
    homes = data.get("homes", {}) if isinstance(data, dict) else None
    if not isinstance(units, dict) or not isinstance(homes, dict):
        raise ValueError(f"{path}: needs {{'units': {{unit: user}}, 'homes': {{user: dir}}}}")
    out = {}
    for unit, user in units.items():
        if not re.fullmatch(r"[A-Za-z0-9@_.:-]+\.(service|timer|path|socket)", unit) or \
                not isinstance(user, str) or not re.fullmatch(r"plx-[a-z0-9-]+", user):
            raise ValueError(f"{path}: {unit!r} -> {user!r} is not a unit and a plx- user")
        out[unit] = {"user": user, "home": homes.get(user, f"/var/lib/{user}")}
    return out


def unit_of(rel: str) -> str:
    """The unit a rendered path belongs to: ``x.service`` and ``x.service.d/y.conf`` -> x.service."""
    head = rel.split("/", 1)[0]
    return head[:-2] if head.endswith(".d") else head


def values_for(rel: str, values: dict[str, str], users: dict[str, dict[str, str]],
               getpw=None) -> dict[str, str]:
    """The placeholder values for one rendered file: the service user's when its unit is
    mapped (that user must exist: KeyError otherwise). ``getpw``: the account lookup (None:
    ``pwd.getpwnam`` as it is at the call)."""
    entry = users.get(unit_of(rel))
    if not entry:
        return values
    try:
        (getpw or pwd.getpwnam)(entry["user"])
    except KeyError:
        raise KeyError(f"service user {entry['user']} (deploy/service-users.json) has no "
                       "account on this host") from None
    return {**values, "PLX_USER": entry["user"], "PLX_GROUP": entry["user"],
            "PLX_HOME": entry["home"]}


def sources(user: bool, api_user: bool = False) -> list[tuple[Path, str]]:
    """(template, path relative to the install dir). ``api_user``: also the drop-ins that
    run the API as its own user (deploy/systemd/api-user, deploy/release/README-api-user.md),
    a separate switch from the release units."""
    found: list[tuple[Path, str]] = []
    if user:
        for pattern in UNIT:
            found += [(p, p.name) for p in sorted((DEPLOY / "user").glob(pattern))]
        return found
    for folder in (DEPLOY / "systemd", DEPLOY / "backup", DEPLOY / "spark" / "systemd"):
        for pattern in UNIT:
            found += [(p, p.name) for p in sorted(folder.glob(pattern))]
    folders = [DEPLOY / "systemd" / "host"] + ([DEPLOY / "systemd" / "api-user"] if api_user else [])
    for folder in folders:
        for conf in sorted(folder.glob("*.d/*.conf")):
            found.append((conf, f"{conf.parent.name}/{conf.name}"))
            if conf.parent.name == "plx-api.service.d":
                # the preflight runs under the API's very configuration (plx-api-check@)
                found.append((conf, f"{CHECK_DROPINS}/{conf.name}"))
                if conf.name == ASK_STANDBY_DROPIN:
                    found += [(conf, f"{reader}/{conf.name}") for reader in ASK_STANDBY_READERS]
    return found


def render(text: str, values: dict[str, str]) -> str:
    missing = sorted({m for m in PLACEHOLDER.findall(text) if m not in values})
    if missing:
        raise KeyError(", ".join(missing))
    return PLACEHOLDER.sub(lambda m: values[m.group(1)], text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--env", type=Path,
                        default=Path(os.environ.get("PLX_DEPLOY_ENV",
                                                    Path.home() / ".config/plx/deploy.env")))
    parser.add_argument("--user", action="store_true", help="user units (deploy/user)")
    parser.add_argument("--api-user", action="store_true",
                        help="also the drop-ins that run the API as its own user")
    args = parser.parse_args(argv)
    values = load_env(args.env)
    try:
        users = {} if args.user else load_service_users()
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    for template, rel in sources(args.user, args.api_user):
        try:
            text = render(template.read_text(), values_for(rel, values, users))
        except KeyError as missing:
            print(f"{template}: no value for {missing} (set it in {args.env})", file=sys.stderr)
            return 1
        target = args.out / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        print(target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
