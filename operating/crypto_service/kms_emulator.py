"""A loopback KMS with the KMS JSON API, for development and the benchmark (never deployed).

    python3 -m operating.crypto_service.kms_emulator --config emu.json --port 0 [--latency 0.005,0.020]

It answers ``TrentService.GenerateDataKey | Decrypt | Encrypt | ReEncrypt`` (JSON 1.1, as
``operating.crypto.kms.AwsKmsProvider`` sends them) and STS ``AssumeRole`` with session tags
(query protocol, XML answer), so the service's code path is the AWS one and switching to real
KMS is the ``provider`` setting. Like KMS it:

* checks the SigV4 signature of every request against the principal's secret (an unsigned or
  wrongly signed call, or one more than 5 minutes off, is refused);
* applies a key policy per key: which principals may call which operation, the encryption
  context keys a call must carry (``{class, month, purpose}``, values checked), the classes the
  key serves, and for Decrypt a session tag a principal must hold (K2: ``grant_id``);
* binds the context to the wrapped blob (a different context does not unwrap);
* waits a simulated round trip per call (``--latency lo,hi`` seconds, uniform).

Config: ``{"principals": {"<access key id>": {"secret": "...", "principal": "plx-crypto"}},
"keys": {"<key id>": {"classes": ["comms", ...], "allow": {"Decrypt": ["plx-crypto"], ...},
"decrypt_tag": "grant_id"}}, "roles": {"<role arn>": {"principal": "plx-crypto-restricted",
"assumed_by": ["plx-crypto"], "max_seconds": 3600}}}``. Key material lives in this process only.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import random
import re
import secrets
import threading
import time
from typing import Any, Mapping, Optional
import urllib.parse

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from operating.crypto.classes import DataClass
from operating.crypto.kms import Credentials, sigv4_headers
from operating.crypto_service.providers import MONTH, PURPOSES, canonical

ACCOUNT = "000000000000"
CONTEXT_KEYS = {"class", "month", "purpose"}
_AUTH = re.compile(r"AWS4-HMAC-SHA256 Credential=([^/]+)/(\d{8})/([^/]+)/([^/]+)/aws4_request, "
                   r"SignedHeaders=([^,]+), Signature=([0-9a-f]{64})$")
MAX_SKEW_SECONDS = 300


class Refused(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


class Emulator:
    def __init__(self, config: Mapping[str, Any], latency: tuple[float, float] = (0.0, 0.0),
                 seed: Optional[int] = None, clock=time.time):
        self.principals = {k: dict(v) for k, v in config.get("principals", {}).items()}
        self.keys = {k: dict(v) for k, v in config.get("keys", {}).items()}
        self.roles = {k: dict(v) for k, v in config.get("roles", {}).items()}
        self.material = {k: AESGCM(os.urandom(32)) for k in self.keys}
        self.latency = latency
        self.rng = random.Random(seed)
        self.clock = clock
        self.sessions: dict[str, dict[str, Any]] = {}
        self.lock = threading.Lock()
        self.calls: dict[str, int] = {}

    # -- identity -------------------------------------------------------------------------
    def authenticate(self, method: str, path: str, headers: Mapping[str, str], body: bytes,
                     service: str) -> dict[str, Any]:
        lower = {k.lower(): v for k, v in headers.items()}
        match = _AUTH.match(lower.get("authorization", ""))
        if not match:
            raise Refused("MissingAuthenticationToken", "request is not SigV4 signed", 403)
        access, day, region, svc, signed, _sig = match.groups()
        if svc != service:
            raise Refused("InvalidSignatureException", "signed for another service", 403)
        amz_date = lower.get("x-amz-date", "")
        try:
            when = dt.datetime.strptime(amz_date, "%Y%m%dT%H%M%SZ").replace(
                tzinfo=dt.timezone.utc).timestamp()
        except ValueError as error:
            raise Refused("InvalidSignatureException", "no x-amz-date", 403) from error
        if abs(self.clock() - when) > MAX_SKEW_SECONDS:
            raise Refused("InvalidSignatureException", "signature expired", 403)
        who = self._principal(access, lower.get("x-amz-security-token"))
        names = signed.split(";")
        given = {n: lower[n] for n in names if n not in ("host", "x-amz-date",
                                                          "x-amz-security-token") and n in lower}
        creds = Credentials(access, who["secret"], lower.get("x-amz-security-token"))
        expect = sigv4_headers(method, lower.get("host", ""), path, "", given, body, creds,
                               region, service, amz_date)
        if not secrets.compare_digest(expect["Authorization"], lower["authorization"]):
            raise Refused("InvalidSignatureException", "signature does not match", 403)
        return who

    def _principal(self, access: str, token: Optional[str]) -> dict[str, Any]:
        with self.lock:
            session = self.sessions.get(access)
        if session is not None:
            if token != session["token"] or self.clock() >= session["expires"]:
                raise Refused("ExpiredTokenException", "session expired or token wrong", 403)
            return session
        who = self.principals.get(access)
        if who is None:
            raise Refused("UnrecognizedClientException", "unknown access key", 403)
        return {"principal": who["principal"], "secret": who["secret"], "tags": {}}

    # -- KMS ------------------------------------------------------------------------------
    def _key(self, key_id: str) -> tuple[str, dict[str, Any]]:
        name = str(key_id or "").rsplit("/", 1)[-1]
        if name not in self.keys:
            raise Refused("NotFoundException", "no such key")
        return name, self.keys[name]

    def _arn(self, name: str) -> str:
        return f"arn:aws:kms:us-east-1:{ACCOUNT}:key/{name}"

    def _allow(self, who: Mapping[str, Any], name: str, key: Mapping[str, Any], op: str,
               context: Mapping[str, str]) -> None:
        if who["principal"] not in (key.get("allow", {}).get(op) or []):
            raise Refused("AccessDeniedException",
                          f"{who['principal']} is not allowed kms:{op} on this key")
        if set(context) != CONTEXT_KEYS:
            raise Refused("AccessDeniedException", "encryption context must be exactly "
                          "{class, month, purpose}")
        purpose, month = context["purpose"], context["month"]
        if context["class"] not in key.get("classes", ()) or purpose not in PURPOSES or (
                purpose != "index-root" and not MONTH.match(month)):
            raise Refused("AccessDeniedException", "encryption context refused by the key policy")
        tag = key.get("decrypt_tag")
        if op == "Decrypt" and tag and not who.get("tags", {}).get(tag):
            raise Refused("AccessDeniedException", f"Decrypt on this key needs session tag {tag}")

    def _wrap(self, name: str, plaintext: bytes, context: Mapping[str, str]) -> bytes:
        nonce = os.urandom(12)
        raw = name.encode()
        return (b"EMU1" + bytes([len(raw)]) + raw + nonce
                + self.material[name].encrypt(nonce, plaintext, canonical(context) + raw))

    def _unwrap(self, blob: bytes, context: Mapping[str, str]) -> tuple[str, bytes]:
        if not blob.startswith(b"EMU1") or len(blob) < 6:
            raise Refused("InvalidCiphertextException", "not a ciphertext of this KMS")
        n = blob[4]
        name = blob[5:5 + n].decode()
        if name not in self.material:
            raise Refused("InvalidCiphertextException", "unknown key")
        rest = blob[5 + n:]
        try:
            return name, self.material[name].decrypt(rest[:12], rest[12:],
                                                     canonical(context) + name.encode())
        except InvalidTag as error:
            raise Refused("InvalidCiphertextException", "wrong key or context") from error

    def kms(self, who: Mapping[str, Any], op: str, req: Mapping[str, Any]) -> dict[str, Any]:
        with self.lock:
            self.calls[op] = self.calls.get(op, 0) + 1
        if op == "GenerateDataKey":
            name, key = self._key(req.get("KeyId"))
            context = dict(req.get("EncryptionContext") or {})
            self._allow(who, name, key, op, context)
            if req.get("KeySpec") != "AES_256":
                raise Refused("ValidationException", "KeySpec AES_256 only")
            plaintext = os.urandom(32)
            return {"KeyId": self._arn(name), "Plaintext": _b64(plaintext),
                    "CiphertextBlob": _b64(self._wrap(name, plaintext, context))}
        if op == "Encrypt":
            name, key = self._key(req.get("KeyId"))
            context = dict(req.get("EncryptionContext") or {})
            self._allow(who, name, key, op, context)
            return {"KeyId": self._arn(name), "CiphertextBlob": _b64(
                self._wrap(name, base64.b64decode(req["Plaintext"]), context))}
        if op == "Decrypt":
            context = dict(req.get("EncryptionContext") or {})
            name, plaintext = self._unwrap(base64.b64decode(req["CiphertextBlob"]), context)
            if req.get("KeyId") and self._key(req["KeyId"])[0] != name:
                raise Refused("IncorrectKeyException", "ciphertext is under another key")
            self._allow(who, name, self.keys[name], op, context)
            return {"KeyId": self._arn(name), "Plaintext": _b64(plaintext)}
        if op == "ReEncrypt":
            src_ctx = dict(req.get("SourceEncryptionContext") or {})
            name, plaintext = self._unwrap(base64.b64decode(req["CiphertextBlob"]), src_ctx)
            self._allow(who, name, self.keys[name], "ReEncryptFrom", src_ctx)
            dest, dkey = self._key(req.get("DestinationKeyId"))
            dst_ctx = dict(req.get("DestinationEncryptionContext") or {})
            self._allow(who, dest, dkey, "ReEncryptTo", dst_ctx)
            return {"KeyId": self._arn(dest),
                    "CiphertextBlob": _b64(self._wrap(dest, plaintext, dst_ctx))}
        raise Refused("UnknownOperationException", f"{op} is not emulated")

    # -- STS ------------------------------------------------------------------------------
    def assume_role(self, who: Mapping[str, Any], form: Mapping[str, str]) -> dict[str, Any]:
        role = self.roles.get(form.get("RoleArn", ""))
        if role is None or who["principal"] not in role.get("assumed_by", ()):
            raise Refused("AccessDenied", "not allowed to assume this role", 403)
        seconds = int(form.get("DurationSeconds") or 900)
        if not 900 <= seconds <= int(role.get("max_seconds", 3600)):
            raise Refused("ValidationError", "DurationSeconds out of range")
        tags, i = {}, 1
        while f"Tags.member.{i}.Key" in form:
            tags[form[f"Tags.member.{i}.Key"]] = form.get(f"Tags.member.{i}.Value", "")
            i += 1
        access = "ASIA" + secrets.token_hex(8).upper()
        session = {"principal": role["principal"], "secret": secrets.token_urlsafe(30),
                   "token": secrets.token_urlsafe(40), "tags": tags,
                   "expires": self.clock() + seconds}
        with self.lock:
            self.sessions[access] = session
        return {"AccessKeyId": access, "SecretAccessKey": session["secret"],
                "SessionToken": session["token"],
                "Expiration": dt.datetime.fromtimestamp(session["expires"], dt.timezone.utc
                                                        ).strftime("%Y-%m-%dT%H:%M:%SZ")}

    def wait(self) -> None:
        lo, hi = self.latency
        if hi > 0:
            with self.lock:
                pause = self.rng.uniform(lo, hi)
            time.sleep(pause)


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _xml(tag: str, values: Mapping[str, str]) -> bytes:
    from xml.sax.saxutils import escape
    inner = "".join(f"<{k}>{escape(str(v))}</{k}>" for k, v in values.items())
    return (f'<{tag}Response xmlns="https://sts.amazonaws.com/doc/2011-06-15/">'
            f"<{tag}Result><Credentials>{inner}</Credentials></{tag}Result></{tag}Response>"
            ).encode()


def handler_for(emulator: Emulator) -> type:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:  # quiet: no request lines on stderr
            return

        def do_POST(self) -> None:  # noqa: N802 - http.server's name
            body = self.rfile.read(int(self.headers.get("content-length") or 0))
            emulator.wait()
            target = self.headers.get("x-amz-target", "")
            try:
                if target.startswith("TrentService."):
                    who = emulator.authenticate("POST", self.path, dict(self.headers), body, "kms")
                    out = json.dumps(emulator.kms(who, target.split(".", 1)[1],
                                                  json.loads(body or b"{}"))).encode()
                    self._send(200, out, "application/x-amz-json-1.1")
                    return
                form = dict(urllib.parse.parse_qsl(body.decode("utf-8")))
                if form.get("Action") == "AssumeRole":
                    who = emulator.authenticate("POST", self.path, dict(self.headers), body, "sts")
                    self._send(200, _xml("AssumeRole", emulator.assume_role(who, form)),
                               "text/xml")
                    return
                raise Refused("UnknownOperationException", "not a KMS or STS call")
            except Refused as error:
                self._send(error.status, json.dumps({"__type": error.code,
                                                     "message": error.message}).encode(),
                           "application/x-amz-json-1.1")

        def _send(self, status: int, body: bytes, kind: str) -> None:
            self.send_response(status)
            self.send_header("content-type", kind)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler


def serve(emulator: Emulator, port: int = 0) -> ThreadingHTTPServer:
    """Start on 127.0.0.1 in a daemon thread; ``server.server_address[1]`` is the port."""
    server = ThreadingHTTPServer(("127.0.0.1", port), handler_for(emulator))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def dev_config(principals: Mapping[str, str]) -> dict[str, Any]:
    """The emulator's policies for the service's principals (name -> access key id): K1 opened
    by ``plx-crypto`` only, keys generated by capture without Decrypt, K2 opened only by the
    restricted role under a ``grant_id`` tag, and its secrets. Secrets are made here."""
    conf: dict[str, Any] = {"principals": {}, "roles": {}}
    for name, access in principals.items():
        conf["principals"][access] = {"principal": name, "secret": secrets.token_urlsafe(30)}
    k1 = [c.value for c in (DataClass.COMMS, DataClass.IDENTITY, DataClass.SEARCH)]
    conf["keys"] = {
        "k1": {"classes": k1, "allow": {"GenerateDataKey": ["plx-crypto", "plx-capture"],
                                        "Decrypt": ["plx-crypto"], "Encrypt": ["plx-crypto"],
                                        "ReEncryptFrom": ["plx-crypto"],
                                        "ReEncryptTo": ["plx-crypto"]}},
        "k2": {"classes": [DataClass.RESTRICTED.value], "decrypt_tag": "grant_id",
               "allow": {"GenerateDataKey": ["plx-crypto", "plx-capture"],
                         "Encrypt": ["plx-crypto"], "Decrypt": ["plx-crypto-restricted"]}}}
    conf["roles"] = {f"arn:aws:iam::{ACCOUNT}:role/plx-crypto-restricted": {
        "principal": "plx-crypto-restricted", "assumed_by": ["plx-crypto"], "max_seconds": 3600}}
    return conf


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--latency", default="0.005,0.020")
    ap.add_argument("--port-file")
    args = ap.parse_args(argv)
    lo, hi = (float(x) for x in args.latency.split(","))
    with open(args.config, encoding="utf-8") as handle:
        emulator = Emulator(json.load(handle), (lo, hi))
    server = serve(emulator, args.port)
    if args.port_file:
        with open(args.port_file, "w", encoding="utf-8") as handle:
            handle.write(str(server.server_address[1]))
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
