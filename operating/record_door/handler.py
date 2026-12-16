"""The record door as an AWS Lambda (Crypto account), behind its function URL with IAM auth.

    Handler: operating.record_door.handler.handler     Runtime: python3.12 (arm64)

AWS verifies the caller's SigV4 signature and puts the calling role in
``requestContext.authorizer.iam`` (``accountId``, ``userArn``); the caller identity the policy
names is ``<account id>:<role name>`` (``api_callers`` for the Workbench API's role, ``jobs`` for
a background job's role). A call without that context is refused (the URL's auth type is
AWS_IAM; this is a second check, not the only one).

Configuration (environment, set by the template ``deploy/aws/org`` crypto stack; no secret):
``PLX_DOOR_STATE_TABLE``, ``PLX_DOOR_KEKS`` (JSON ``{"K1": arn, "K2": arn}``),
``PLX_DOOR_JWKS_BUCKET`` / ``PLX_DOOR_JWKS_KEY``, ``PLX_DOOR_ENTRA`` (JSON: tenant, audience,
allowed_callers, required_scope, max_lifetime_seconds), ``PLX_DOOR_RESTRICTED_ROLE`` (the K2
role ARN assumed per grant). The policy and budgets files ship in the signed package
(``policy.json`` / ``budgets.json`` beside this module). ``trust_sessions`` is always False here:
in AWS a person is a checked Entra token or nobody.

Logs: one JSON line per audit event and per alarm on stdout (CloudWatch Logs; the template's
metric filter on ``"alarm"`` mails the owner). Never a value, a token or a key.
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Mapping, Optional

HERE = Path(__file__).resolve().parent
_DOOR: Any = None


def _log(kind: str, event: Mapping[str, Any]) -> None:
    sys.stdout.write(json.dumps({kind: dict(event), "at": time.time()},
                                separators=(",", ":"), default=str) + "\n")
    sys.stdout.flush()


def caller_of(event: Mapping[str, Any]) -> Optional[str]:
    iam = (((event.get("requestContext") or {}).get("authorizer") or {}).get("iam") or {})
    account, arn = iam.get("accountId"), iam.get("userArn")
    if not isinstance(account, str) or not isinstance(arn, str):
        return None
    parts = arn.split(":", 5)
    if len(parts) != 6 or parts[4] != account:
        return None
    resource = parts[5]
    if resource.startswith("assumed-role/"):
        role = resource.split("/")[1]
    elif resource.startswith("role/"):
        role = resource.split("/")[-1]
    else:
        return None   # an IAM user or the root: never a door caller
    return f"{account}:{role}"


def build(environ: Optional[Mapping[str, str]] = None) -> Any:
    from operating.crypto.kms import AwsKmsProvider
    from operating.crypto_service.grants import RestrictedRole
    from operating.crypto_service.providers import ClassMonthContext
    from operating.crypto_service.tokens import TokenPolicy, Validator
    from operating.record_door.aws import DynamoDb, LambdaCredentials
    from operating.record_door.budgets import Budgets, Normals
    from operating.record_door.door import Door
    from operating.record_door.jwks import AgedJwks, s3_loader
    from operating.record_door.policy import Policy
    from operating.record_door.state import DynamoState
    from operating.crypto import kms_sender

    env = environ if environ is not None else os.environ
    region = env["AWS_REGION"]
    creds = LambdaCredentials(env)
    state = DynamoState(env["PLX_DOOR_STATE_TABLE"], DynamoDb(region, creds))

    def alarm(name: str, **fields: Any) -> None:
        _log("alarm", {"name": name, **fields})
        state.put(f"alarm#{time.time():.6f}#{name}", {"name": name, **fields,
                                                       "expires": time.time() + 30 * 86400})
    entra = json.loads(env["PLX_DOOR_ENTRA"])
    validator = Validator(
        TokenPolicy(entra["tenant"], entra["audience"], tuple(entra["allowed_callers"]),
                    entra["required_scope"], int(entra.get("max_lifetime_seconds", 3600))),
        AgedJwks(s3_loader(env["PLX_DOOR_JWKS_BUCKET"], env["PLX_DOOR_JWKS_KEY"], region, creds),
                 state, alarm))
    provider = ClassMonthContext(AwsKmsProvider(region, creds))
    role = RestrictedRole(creds, env["PLX_DOOR_RESTRICTED_ROLE"],
                          kms_sender.STS_URL_PREFIX + region + ".amazonaws.com/", region)

    def restricted(grant: Mapping[str, Any]) -> Any:
        from operating.crypto_service.grants import Grant, GrantCredentials
        g = Grant(grant["grant_id"], grant["issuer"], grant["grantee"], grant["class"],
                  float(grant["not_before"]), float(grant["expires"]), grant["reason_sha256"])
        return ClassMonthContext(AwsKmsProvider(region, GrantCredentials(role, g)))

    return Door(policy=Policy.load(HERE / "policy.json"), validator=validator,
                provider=provider, state=state,
                budgets=Budgets(state, Normals.load(HERE / "budgets.json"), alarm),
                audit=lambda e: _log("audit", e), restricted_provider=restricted,
                trust_sessions=False, keks=list(json.loads(env["PLX_DOOR_KEKS"]).values()))


def _answer(status: int, body: Mapping[str, Any]) -> dict[str, Any]:
    return {"statusCode": status, "headers": {"content-type": "application/json"},
            "body": json.dumps(body, separators=(",", ":"))}


def handler(event: Mapping[str, Any], context: Any = None, door: Any = None) -> dict[str, Any]:
    global _DOOR
    caller = caller_of(event)
    if caller is None:
        return _answer(403, {"ok": False, "error": "not_allowed",
                             "message": "an IAM-signed call from a role only"})
    raw = event.get("body") or ""
    try:
        if event.get("isBase64Encoded"):
            raw = base64.b64decode(raw).decode("utf-8")
        req = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return _answer(400, {"ok": False, "error": "bad_request", "message": "not JSON"})
    if door is None:
        if _DOOR is None:
            _DOOR = build()
        door = _DOOR
    return _answer(200, door.handle(req, caller))
