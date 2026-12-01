"""Today's secrets to AWS Secrets Manager, behind a switch (data-protection plan, Phase 3).

Today the units read their secrets from files (root-only ``/etc/plx/*.env`` and the Workbench
user's ``~/.config/plx/plx.env``, all 0600/0640). ``secrets-map.json`` names, per file, the
variables that are secrets and the Secrets Manager secret that will hold them (a JSON object
of exactly those names). The switch is ``PLX_SECRETS_SOURCE`` in ``/etc/plx/secrets-source.conf``
(root-only, read only from that file):

* ``file`` (the default, and what a missing conf means): nothing changes; ``render`` removes any
  rendered file, so the units read their files as today;
* ``aws``: ``render`` (an ``ExecStartPre=+`` of each unit, as root) fetches each mapped secret with
  ``GetSecretValue`` (the instance role; the one AWS sender, operating/crypto/kms_sender.py) and
  writes ``/run/plx-secrets/<render>`` (tmpfs, 0640 root:<group>), which the unit's drop-in lists
  as a later ``EnvironmentFile=-``, so its values win over the file's. Then the plaintext values
  are deleted from the files (an owner-approved step: ``deletion-plan``).

A secret that is missing, holds other names than the map says, or a switch value other than
file/aws fails the render (exit 2, the unit does not start with a half set of secrets), named
without its value. Values are never printed, logged or put on a command line.

    plx_secrets.py plan [--user-home <host user's home>]           # what exists where (names, never values)
    plx_secrets.py upload-plan                          # the AWS commands to create the secrets
    plx_secrets.py render [--conf /etc/plx/secrets-source.conf] [--out /run/plx-secrets]
    plx_secrets.py deletion-plan                        # the plaintext lines to remove after the move
"""
from __future__ import annotations

import argparse
import datetime as dt
import grp
import json
import os
from pathlib import Path
import re
import sys
from typing import Callable, Mapping, Optional

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MAP = Path(__file__).resolve().parent / "secrets-map.json"
CONF = Path("/etc/plx/secrets-source.conf")
OUT = Path("/run/plx-secrets")
SOURCES = ("file", "aws")
_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_SECRET = re.compile(r"^plx/[a-z0-9-]{1,60}$")


class SecretsError(Exception):
    """A switch, map or secret that cannot be used; never carries a value."""


def load_map(path: Path = MAP) -> list[dict]:
    data = json.loads(path.read_text("utf-8"))
    if data.get("format") != "plx-secrets-map/v1":
        raise SecretsError("secrets map is not plx-secrets-map/v1")
    out = []
    for entry in data.get("files") or []:
        if set(entry) - {"file", "secret", "names", "render", "group"}:
            raise SecretsError("unknown field in the secrets map")
        if not _SECRET.match(entry.get("secret", "")) or not entry.get("names") or \
                not all(_NAME.match(n) for n in entry["names"]) or "/" in entry.get("render", "/"):
            raise SecretsError(f"bad map entry for {entry.get('file')}")
        out.append(entry)
    return out


def source(conf: Path = CONF, *, owner_uid: int = 0) -> str:
    """The switch: ``file`` unless the root-only conf says ``aws``; anything else fails."""
    if not conf.exists():
        return "file"
    st = conf.stat()
    if st.st_uid != owner_uid or st.st_mode & 0o022:
        raise SecretsError(f"{conf} must be root-owned and not writable by others")
    values = dict(line.split("=", 1) for line in conf.read_text().splitlines()
                  if "=" in line and not line.lstrip().startswith("#"))
    value = values.get("PLX_SECRETS_SOURCE", "file").strip()
    if value not in SOURCES:
        raise SecretsError(f"PLX_SECRETS_SOURCE must be file or aws, not {value!r}")
    return value


def _names_in(path: Path) -> set[str]:
    try:
        text = path.read_text("utf-8")
    except OSError:
        return set()
    return {line.split("=", 1)[0].replace("export ", "").strip() for line in text.splitlines()
            if "=" in line and not line.lstrip().startswith("#")}


def plan(entries: list[dict], user_home: Path) -> list[dict]:
    out = []
    for e in entries:
        path = Path(e["file"].replace("~", str(user_home), 1))
        have = _names_in(path)
        out.append({"file": str(path), "secret": e["secret"], "exists": path.exists(),
                    "names_present": sorted(set(e["names"]) & have),
                    "names_missing": sorted(set(e["names"]) - have)})
    return out


def grouped(entries: list[dict]) -> dict[str, list[str]]:
    by: dict[str, list[str]] = {}
    for e in entries:
        names = by.setdefault(e["secret"], [])
        names.extend(n for n in e["names"] if n not in names)
    return by


def upload_plan(entries: list[dict]) -> list[str]:
    """The admin's commands (with the role in place); the values come from the files, piped,
    never typed or echoed."""
    cmds = []
    for secret, names in grouped(entries).items():
        cmds.append(f"# {secret}: {', '.join(names)}")
        cmds.append(f"sudo python3 deploy/aws_secrets/plx_secrets.py export-json {secret} | "
                    f"aws secretsmanager create-secret --name {secret} --secret-string file:///dev/stdin")
    return cmds


class AwsSecrets:
    """GetSecretValue, SigV4 signed with the instance role (IMDSv2), through the one AWS sender."""

    def __init__(self, region: str, credentials=None, sender: Optional[Callable] = None,
                 endpoint: Optional[str] = None, timeout: float = 5.0):
        from operating.crypto import kms_sender
        from operating.crypto.kms import ImdsCredentials
        self.region = region
        self.endpoint = endpoint or f"{kms_sender.SECRETS_URL_PREFIX}{region}.amazonaws.com/"
        self._send = sender or kms_sender.send_aws
        self._creds = credentials or ImdsCredentials(sender=self._send)
        self._timeout = timeout

    def get(self, secret: str) -> dict[str, str]:
        from operating.crypto.kms import sigv4_headers
        body = json.dumps({"SecretId": secret}).encode()
        host = self.endpoint.split("://", 1)[1].split("/", 1)[0]
        amz_date = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        headers = sigv4_headers("POST", host, "/", "", {
            "content-type": "application/x-amz-json-1.1",
            "x-amz-target": "secretsmanager.GetSecretValue"}, body, self._creds.credentials(),
            self.region, "secretsmanager", amz_date)
        status, reply = self._send("POST", self.endpoint, headers, body, self._timeout)
        try:
            data = json.loads(reply)
        except ValueError as error:
            raise SecretsError(f"{secret}: reply {status} is not JSON") from error
        if status != 200:
            raise SecretsError(f"{secret}: {str(data.get('__type', status)).rsplit('#', 1)[-1]}")
        try:
            values = json.loads(data["SecretString"])
        except (KeyError, ValueError) as error:
            raise SecretsError(f"{secret}: SecretString is not a JSON object") from error
        if not isinstance(values, dict) or not all(isinstance(v, str) for v in values.values()):
            raise SecretsError(f"{secret}: SecretString is not an object of strings")
        return values


def _env_line(name: str, value: str) -> str:
    if "\n" in value or "\r" in value:
        raise SecretsError(f"{name}: a value with a line break cannot go in an EnvironmentFile")
    return f'{name}="' + value.replace("\\", "\\\\").replace('"', '\\"') + '"\n'


def render(entries: list[dict], mode: str, fetch: Callable[[str], Mapping[str, str]],
           out: Path = OUT, chown: bool = True) -> dict:
    """``file``: remove every rendered file (the units read their files). ``aws``: write each
    mapped file from its secret, exactly the mapped names, atomically."""
    if mode == "file":
        removed = 0
        if out.is_dir():
            for path in out.iterdir():
                path.unlink()
                removed += 1
        return {"source": "file", "removed": removed}
    out.mkdir(mode=0o751, parents=True, exist_ok=True)
    cache: dict[str, Mapping[str, str]] = {}
    written = []
    for e in entries:
        values = cache.get(e["secret"])
        if values is None:
            values = cache[e["secret"]] = fetch(e["secret"])
        want = set(grouped(entries)[e["secret"]])
        if set(values) != want:
            raise SecretsError(f"{e['secret']}: holds names {sorted(set(values) - want)} not in the map "
                               f"and lacks {sorted(want - set(values))}")
        target = out / e["render"]
        tmp = target.with_name(target.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
        with os.fdopen(fd, "w") as handle:
            handle.writelines(_env_line(n, values[n]) for n in e["names"])
            handle.flush()
            os.fsync(handle.fileno())
        if chown:
            group = e["group"]
            # "@host-user": the primary group of the host user who owns ~/.config/plx (PLX_HOST_USER,
            # else the user running the render), so no user name is committed under deploy/
            if group == "@host-user":
                import pwd
                host = os.environ.get("PLX_HOST_USER") or pwd.getpwuid(os.getuid()).pw_name
                gid = pwd.getpwnam(host).pw_gid
            else:
                gid = grp.getgrnam(group).gr_gid
            os.chown(tmp, 0, gid)
        os.replace(tmp, target)
        written.append(e["render"])
    return {"source": "aws", "written": written}


def deletion_plan(entries: list[dict], user_home: Path) -> list[str]:
    """After ``aws`` renders cleanly and every unit started on it: the lines to delete from each
    file (names only), and the .bak copies of secret files that also hold them."""
    out = []
    for e in entries:
        path = Path(e["file"].replace("~", str(user_home), 1))
        out.append(f"remove {', '.join(e['names'])} from {path}")
    out.append("remove the backup copies holding the same values: /etc/plx/*.bak-*, /etc/plx/bak/*.env*, "
               "~/.config/plx/*.bak-*")
    return out


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="plx_secrets")
    parser.add_argument("cmd", choices=("plan", "upload-plan", "render", "deletion-plan", "export-json"))
    parser.add_argument("secret", nargs="?")
    parser.add_argument("--user-home", type=Path, default=Path.home())
    parser.add_argument("--conf", type=Path, default=CONF)
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--region", default=os.environ.get("PLX_AWS_REGION", "us-east-1"))
    args = parser.parse_args(argv)
    try:
        entries = load_map()
        if args.cmd == "plan":
            print(json.dumps(plan(entries, args.user_home), indent=1))
        elif args.cmd == "upload-plan":
            print("\n".join(upload_plan(entries)))
        elif args.cmd == "deletion-plan":
            print("\n".join(deletion_plan(entries, args.user_home)))
        elif args.cmd == "export-json":   # for the admin's upload pipe only: values to stdout
            names = grouped(entries).get(args.secret or "")
            if not names or sys.stdout.isatty():
                raise SecretsError("export-json needs a mapped secret and a pipe, never a terminal")
            values: dict[str, str] = {}
            for e in entries:
                if e["secret"] != args.secret:
                    continue
                path = Path(e["file"].replace("~", str(args.user_home), 1))
                for line in path.read_text().splitlines():
                    k, _, v = line.replace("export ", "", 1).partition("=")
                    if k.strip() in e["names"]:
                        values[k.strip()] = v.strip().strip('"').strip("'")
            if set(values) != set(names):
                raise SecretsError(f"{args.secret}: files lack {sorted(set(names) - set(values))}")
            sys.stdout.write(json.dumps(values))
        else:
            mode = source(args.conf)
            print(json.dumps(render(entries, mode, AwsSecrets(args.region).get if mode == "aws"
                                    else lambda s: {}, args.out)))
    except SecretsError as error:
        print(f"plx_secrets: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
