"""The Workbench server's own IAM role, filled in at render/apply time.

names.json keeps a placeholder (the real role name is not committed). To
render for applying, ``resolve()`` returns the role from ``PLX_SERVER_ROLE`` (runs off the box)
or from the instance's own metadata (IMDSv2 ``iam/info`` gives the instance profile ARN; the
role is the profile's role, which has the profile's name). It refuses (SystemExit) when it
cannot resolve, so a placeholder never reaches a file that is applied.
"""
from __future__ import annotations

import json
import os
import urllib.request

_IMDS = "http://169.254.169.254/latest"


def _imds(path: str, token: str, timeout: float) -> str:
    req = urllib.request.Request(f"{_IMDS}/{path}", headers={"X-aws-ec2-metadata-token": token})
    return urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8")


def resolve(timeout: float = 2.0) -> str:
    env = os.environ.get("PLX_SERVER_ROLE", "").strip()
    if env:
        return env
    try:
        tok = urllib.request.Request(f"{_IMDS}/api/token", method="PUT",
                                     headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"})
        token = urllib.request.urlopen(tok, timeout=timeout).read().decode("utf-8")
        arn = json.loads(_imds("meta-data/iam/info", token, timeout))["InstanceProfileArn"]
        profile = arn.rsplit("/", 1)[-1]
        roles = _imds("meta-data/iam/security-credentials/", token, timeout).split()
        role = roles[0] if len(roles) == 1 else profile
    except Exception as exc:  # noqa: BLE001 - refuse, never render a placeholder for apply
        raise SystemExit("cannot resolve the server's IAM role (set PLX_SERVER_ROLE off the "
                         f"box, or run on the instance): {type(exc).__name__}")
    if not role:
        raise SystemExit("cannot resolve the server's IAM role: empty")
    return role
