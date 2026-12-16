"""The hourly copy of Entra's public signing keys into the Crypto account (security plan v4
section 2.4, step 1): the decrypt function has no internet, so this function in Security
Tooling GETs ``https://login.microsoftonline.com/<tenant>/discovery/v2.0/keys`` and PUTs the
document, checked, to the Crypto account's bucket (``entra-jwks.json``). Both requests go
through the one pinned AWS sender (``operating.crypto.kms_sender``: the keys URL of one tenant
and that one S3 object only).

Checked before it is written: JSON, a ``keys`` list of RSA signing keys each with ``kid``,
``n`` and ``e``, at least one key. Anything else is NOT written (the door keeps the last good
copy) and the run fails loudly (an exception: Lambda records the error and the template's
alarm on errors mails the owner). New keys are noticed by the door itself (``jwks.AgedJwks``),
which refuses a key younger than a day.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import time
from typing import Any, Callable, Mapping, Optional

from operating.crypto import kms_sender
from operating.crypto.kms import sigv4_headers

OBJECT = kms_sender.aws_names().get("jwks_object") or ""   # names.json, the one place


def check(doc: Any) -> bytes:
    if not isinstance(doc, Mapping) or not isinstance(doc.get("keys"), list):
        raise ValueError("not a JWKS document")
    keys = [k for k in doc["keys"] if isinstance(k, Mapping) and k.get("kty") == "RSA"
            and k.get("use", "sig") == "sig" and k.get("kid") and k.get("n") and k.get("e")]
    if not keys:
        raise ValueError("no RSA signing key in the document")
    return json.dumps({"keys": keys}, separators=(",", ":"), sort_keys=True).encode("utf-8")


def handler(event: Any = None, context: Any = None, *,
            env: Optional[Mapping[str, str]] = None, sender: Callable = kms_sender.send_aws,
            credentials: Any = None, clock: Callable[[], float] = time.time) -> dict[str, Any]:
    env = env if env is not None else os.environ
    tenant, bucket, region = env["PLX_TENANT_ID"], env["PLX_JWKS_BUCKET"], env["AWS_REGION"]
    url = kms_sender.ENTRA_KEYS_URL_PREFIX + tenant + "/discovery/v2.0/keys"
    status, body = sender("GET", url, {}, None, 10.0)
    if status != 200:
        raise RuntimeError(f"Entra keys GET returned {status}")
    data = check(json.loads(body))
    if credentials is None:
        from operating.record_door.aws import LambdaCredentials
        credentials = LambdaCredentials(env)
    path = f"/{bucket}/{OBJECT}"
    put = kms_sender.S3_URL_PREFIX + region + ".amazonaws.com" + path
    amz = dt.datetime.fromtimestamp(clock(), dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    headers = sigv4_headers("PUT", f"s3.{region}.amazonaws.com", path, "",
                            {"content-type": "application/json",
                             "x-amz-content-sha256": hashlib.sha256(data).hexdigest()},
                            data, credentials.credentials(), region, "s3", amz)
    status, _ = sender("PUT", put, headers, data, 10.0)
    if status != 200:
        raise RuntimeError(f"S3 PUT returned {status}")
    kids = sorted(k["kid"] for k in json.loads(data)["keys"])
    return {"ok": True, "kids": kids}
