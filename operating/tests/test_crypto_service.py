"""The crypto service v2 at its boundaries: the socket protocol, Entra tokens, the KMS context,
encrypt-only capture, Restricted grants, canaries, background identities and the builder
switch, interim-to-KMS rewrap, beacon sizing, the process walls. Against the loopback KMS
emulator (isolated-fixture: no AWS)."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest import mock

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from operating.crypto.classes import DataClass
from operating.crypto.envelope import AccessLabel, Envelope, Field
from operating.crypto.errors import ProviderError
from operating.crypto.keys import KeyRing, MemoryKeyStore
from operating.crypto_service import audit, beacons, kms_emulator, providers, server, tokens
from operating.crypto_service.capture import CaptureSealer
from operating.crypto_service.client import CryptoClient, ServiceRefused
from operating.crypto_service.door import StaticDoors

TENANT, AUD, API_APP, SCOPE = "11111111-2222-3333-4444-555555555555", "api://plx-crypto", "api-app", "Crypto.Read"
ARN = f"arn:aws:iam::{kms_emulator.ACCOUNT}:role/plx-crypto-restricted"
PERSON, OWNER, ISSUER = "oid-staff", "oid-owner", "oid-issuer"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _jwk(key, kid):
    n = key.public_key().public_numbers()
    return {"kty": "RSA", "kid": kid, "use": "sig",
            "n": _b64(n.n.to_bytes((n.n.bit_length() + 7) // 8, "big")),
            "e": _b64(n.e.to_bytes(3, "big"))}


class Rows:
    """The service's row source over a dict: (table, key) -> (blob, access_class, handle)."""

    def __init__(self):
        self.data = {}
        self.buckets = {}

    def fetch(self, col, keys):
        return [(k, *self.data[(col.table, k)]) for k in keys if (col.table, k) in self.data]

    def bucket_rows(self, col, buckets):
        return [(k, *self.data[(col.table, k)]) for (t, k), b in self.buckets.items()
                if t == col.table and b in buckets]


class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.env = mock.patch.dict(os.environ, {"PLX_CRYPTO_FAKE_AWS": "1"})
        cls.env.start()
        conf = kms_emulator.dev_config({"plx-crypto": "AKIACRYPTO", "plx-capture": "AKIACAPTURE"})
        cls.emu = kms_emulator.Emulator(conf)
        cls.httpd = kms_emulator.serve(cls.emu)
        cls.endpoint = f"http://127.0.0.1:{cls.httpd.server_address[1]}/"
        cls.creds = {}
        for access, who in conf["principals"].items():
            path = cls.dir / f"{who['principal']}.json"
            fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
            with os.fdopen(fd, "w") as handle:
                json.dump({"access_key_id": access, "secret_access_key": who["secret"]}, handle)
            cls.creds[who["principal"]] = path
        cls.rsa = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.jwks = tokens.Jwks({"keys": [_jwk(cls.rsa, "k1")]})

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.env.stop()
        cls.tmp.cleanup()

    def provider_cfg(self, who="plx-crypto"):
        return {"provider": "kms-emulator", "endpoint": self.endpoint, "region": "us-east-1",
                "credentials_file": str(self.creds[who]), "keks": {"K1": "k1", "K2": "k2"}}

    def token(self, key=None, kid="k1", alg="RS256", **claims):
        now = int(time.time())
        body = {"ver": "2.0", "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
                "tid": TENANT, "aud": AUD, "azp": API_APP, "scp": SCOPE, "oid": PERSON,
                "preferred_username": "staff@example.test", "iat": now, "nbf": now,
                "exp": now + 3000}
        body.update(claims)
        head = _b64(json.dumps({"alg": alg, "kid": kid, "typ": "JWT"}).encode())
        payload = _b64(json.dumps(body).encode())
        sig = (key or self.rsa).sign(f"{head}.{payload}".encode(), padding.PKCS1v15(),
                                     hashes.SHA256())
        return f"{head}.{payload}.{_b64(sig)}"

    def service(self, *, builder="on", alert=None, restricted=True):
        state = Path(tempfile.mkdtemp(dir=self.dir))
        uid = os.getuid()
        (state / "handover.json").write_text(json.dumps({"builder_data_identity": builder}))
        cfg = {"provider": self.provider_cfg(), "state_dir": str(state),
               "entra": {"tenant": TENANT, "audience": AUD, "allowed_callers": [API_APP],
                         "required_scope": SCOPE},
               "columns": {
                   "mail.said": {"table": "biz.emails", "column": "said_enc", "class": "comms",
                                 "key": "id"},
                   "hr.note": {"table": "hr.notes", "column": "note_enc", "class": "restricted",
                               "key": "id"},
                   "doc.number": {"table": "biz.docs", "column": "number_enc",
                                  "class": "identity", "key": "id",
                                  "beacon": {"column": "number_beacon", "bits": 3,
                                             "partitions": 2, "kind": "doc_number",
                                             "expected_rows_per_bucket": 2}}},
               "identities": {
                   "pipeline": {"uids": [uid], "classes": ["comms"], "paths": ["chunking"],
                                "rows_per_day": 5, "alarm_ratio": 2},
                   "builder": {"uids": [uid + 100000], "classes": ["comms", "identity"],
                               "paths": ["eval", "debug"]},
                   "capture": {"uids": [uid + 200000], "encrypt_only": True}},
               "handover_file": str(state / "handover.json"), "interactive_uids": [uid],
               "full_reader_alert": alert or {"values": 1000, "window_seconds": 600}}
        if restricted:
            cfg["restricted"] = {"issuers": {ISSUER: "Named Issuer"}, "max_hours": 4,
                                 "role_arn": ARN, "sts_endpoint": self.endpoint}
        rows = Rows()
        doors = StaticDoors({
            PERSON: {"door": {"settings": {"plx.classes": "{1}", "plx.dclasses": "{7}",
                                           "plx.d_hidden": '{"h-hidden"}'}}},
            OWNER: {"door": {"settings": {"plx.classes": "{1,2,3}"}}, "full": True},
            ISSUER: {"door": {"settings": {"plx.classes": "{}"}}}})
        svc = server.build(cfg, rows=rows, store=MemoryKeyStore(), doors=doors, jwks=self.jwks)
        return svc, rows, state

    def seal(self, svc, rows, table, column, key, value, access_class, handle=None,
             data_class=DataClass.COMMS, month="2026-11"):
        blob = Envelope(svc.keyring).seal(Field(data_class, table, column, "all"), key, value,
                                          month, AccessLabel(access_class, handle))
        rows.data[(table, key)] = (blob, access_class, handle)
        return blob


class ServiceTest(Fixture):
    def test_relabelled_row_is_refused(self):
        """Someone with write access to the table relabels a sealed row (access_class or
        handle) so the door lets a reader in: the value was sealed bound to its label, so it
        does not open (unreadable, never the value); an unbound (v1) value is refused at the
        door; the rows left alone still open."""
        svc, rows, _ = self.service()
        self.seal(svc, rows, "biz.emails", "said_enc", "ok", "fine", 1)
        self.seal(svc, rows, "biz.emails", "said_enc", "secret", "class three", 3)
        self.seal(svc, rows, "biz.emails", "said_enc", "doc", "doc text", 7, "h-hidden")
        blob, _, _ = rows.data[("biz.emails", "secret")]
        rows.data[("biz.emails", "secret")] = (blob, 1, None)          # 3 -> 1 (PERSON holds 1)
        dblob, _, _ = rows.data[("biz.emails", "doc")]
        rows.data[("biz.emails", "doc")] = (dblob, 7, "h-ok")          # hidden handle -> visible
        rows.data[("biz.emails", "unbound")] = (Envelope(svc.keyring).seal(
            Field(DataClass.COMMS, "biz.emails", "said_enc", "all"), "unbound", "v1 text",
            "2026-11"), 1, None)
        rows.data[("biz.emails", "texty")] = (Envelope(svc.keyring).seal(
            Field(DataClass.COMMS, "biz.emails", "said_enc", "all"), "texty", "label as text",
            "2026-11", AccessLabel(1, None)), "1", None)                # the class read as text
        req = {"token": self.token(), "column": "mail.said",
               "keys": ["ok", "secret", "doc", "unbound", "texty"]}
        for op in ("open", "batch"):
            with self.subTest(op=op):
                if op == "open":
                    got = svc.handle({"op": "open", **req}, os.getuid())
                    values, bad = got["values"], got["unreadable"]
                else:
                    got = svc.open_batch({"token": self.token(), "groups": [
                        {"columns": ["mail.said"], "keys": req["keys"]}]}, os.getuid())
                    values, bad = got["values"]["mail.said"], got["unreadable"]["mail.said"]
                self.assertEqual({k: base64.b64decode(v) if isinstance(v, str) else v
                                  for k, v in values.items()}, {"ok": b"fine"})
                self.assertEqual(bad, {"secret": "DecryptError", "doc": "DecryptError",
                                       "unbound": "LabelError"})
                withheld = got["withheld"] if op == "open" else got["withheld"]["mail.said"]
                self.assertEqual(withheld, ["texty"])   # a class read as text: no door holds it
        # the owner (full reader): a relabelled row does not open for anyone
        got = svc.handle({"op": "open", "token": self.token(oid=OWNER),
                          "column": "mail.said", "keys": ["secret"]}, os.getuid())
        self.assertEqual((got["values"], got["unreadable"]), ({}, {"secret": "DecryptError"}))
        # put back: opens again (the label, not the bytes, was what changed)
        rows.data[("biz.emails", "secret")] = (blob, 3, None)
        got = svc.handle({"op": "open", "token": self.token(oid=OWNER),
                          "column": "mail.said", "keys": ["secret"]}, os.getuid())
        self.assertEqual(base64.b64decode(got["values"]["secret"]), b"class three")

    def test_person_reads_through_the_socket_only_what_the_door_allows(self):
        svc, rows, state = self.service()
        sock = str(state / "s.sock")
        srv = server.serve(svc, sock, [os.getuid()])
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            client = CryptoClient(sock)
            for n in (1, 10, 60):   # cardinality: no row lost, duplicated or leaked
                keys = [f"r{n}-{i}" for i in range(n)]
                for i, k in enumerate(keys):
                    self.seal(svc, rows, "biz.emails", "said_enc", k, f"body {k}",
                              1 if i % 3 else 2)
                self.seal(svc, rows, "biz.emails", "said_enc", f"d{n}", "doc-resolved", 7, "h-ok")
                self.seal(svc, rows, "biz.emails", "said_enc", f"x{n}", "hidden", 7, "h-hidden")
                got = client.call({"op": "open", "token": self.token(), "column": "mail.said",
                                   "keys": keys + [f"d{n}", f"x{n}", "absent"],
                                   "purpose": "ask", "why": "question text"})
                want = {k for i, k in enumerate(keys) if i % 3} | {f"d{n}"}
                self.assertEqual(set(got["values"]), want)
                self.assertEqual(set(got["withheld"]),
                                 {k for i, k in enumerate(keys) if not i % 3} | {f"x{n}"})
                for k in want - {f"d{n}"}:
                    self.assertEqual(base64.b64decode(got["values"][k]).decode(), f"body {k}")
            # 64 callers at once: none refused at the socket (the listen backlog)
            errors = []

            def call():
                try:
                    client.call({"op": "open", "token": self.token(), "column": "mail.said",
                                 "keys": ["r10-1"]})
                except Exception as error:  # noqa: BLE001 - collected and asserted
                    errors.append(error)
            callers = [threading.Thread(target=call) for _ in range(64)]
            for t in callers:
                t.start()
            for t in callers:
                t.join()
            self.assertEqual(errors, [])
            # several columns of the same rows: one read, the same door
            svc.columns["mail.subject"] = server.SealedColumn(
                "mail.subject", "biz.emails", "said_enc", "biz.emails", DataClass.COMMS, "id")
            got = client.call({"op": "open", "token": self.token(), "keys": ["r10-1", "r10-3"],
                               "columns": ["mail.said", "mail.subject"]})
            self.assertEqual({c: set(v) for c, v in got["values"].items()},
                             {"mail.said": {"r10-1"}, "mail.subject": {"r10-1"}})
            self.assertEqual(got["withheld"], ["r10-3"])
            # a page's fields of two tables in one round trip, binary, on one kept connection
            self.seal(svc, rows, "biz.docs", "number_enc", "doc1", "PO-77", 1,
                      data_class=DataClass.IDENTITY)
            kept = client._idle.qsize()
            for _ in range(3):
                got = client.open_batch(self.token(), [
                    {"columns": ["mail.said", "mail.subject"], "keys": ["r10-1", "r10-3"]},
                    {"columns": ["doc.number"], "keys": ["doc1"]}], "page", "record page")
            self.assertEqual(got["values"], {"mail.said": {"r10-1": b"body r10-1"},
                                             "mail.subject": {"r10-1": b"body r10-1"},
                                             "doc.number": {"doc1": b"PO-77"}})
            self.assertEqual(got["withheld"]["mail.said"], ["r10-3"])
            self.assertEqual(client._idle.qsize(), kept)   # kept connections, none opened
            got = client.open_batch(self.token(), [{"columns": ["mail.said"], "keys": ["r10-3"]}],
                                    "page", "all withheld")
            self.assertEqual((got["values"], got["withheld"]), ({"mail.said": {}},
                                                                {"mail.said": ["r10-3"]}))
            with self.assertRaises(ServiceRefused) as refused:
                client.call({"op": "open", "token": self.token(), "keys": ["r10-1"],
                             "columns": ["mail.said", "hr.note"]})
            self.assertEqual(refused.exception.code, "bad_request")
            with self.assertRaises(ServiceRefused) as refused:
                client.call({"op": "nope"})
            self.assertEqual(refused.exception.code, "unknown_op")
            with self.assertRaises(ServiceRefused) as refused:
                client.call({"op": "open", "token": self.token(), "column": "nope", "keys": []})
            self.assertEqual(refused.exception.code, "unknown_column")
        finally:
            srv.shutdown()
            srv.server_close()
        lines = [json.loads(x) for x in (state / "audit.jsonl").read_text().splitlines()]
        decrypts = [x for x in lines if x["event"] == "decrypt"]
        self.assertEqual([x["count"] for x in decrypts], [0 + 1, 6 + 1, 40 + 1] + [1] * 64 + [1, 1] + [1, 1, 1] * 3 + [0])
        self.assertTrue(all(x["who"] == PERSON and x["class"] == (
            "identity" if x["table"] == "biz.docs" else "comms") for x in decrypts))
        self.assertNotIn("question text", (state / "audit.jsonl").read_text())
        self.assertTrue(audit.verify(state / "audit.jsonl")["ok"])
        text = (state / "audit.jsonl").read_text().splitlines()
        text[0] = text[0].replace('"count":1', '"count":5')
        (state / "audit.jsonl").write_text("\n".join(text) + "\n")
        self.assertFalse(audit.verify(state / "audit.jsonl")["ok"])

    def test_app_reads_switch(self):
        from operating.crypto_service import reads
        svc, rows, state = self.service()
        self.seal(svc, rows, "biz.emails", "said_enc", "a", "mine", 1)
        self.seal(svc, rows, "biz.emails", "said_enc", "b", "not mine", 2)
        with mock.patch.dict(os.environ, {reads.SWITCH: "off"}):
            self.assertIsNone(reads.shared())   # off (unset too): read as today
        sock = str(state / "app.sock")
        srv = server.serve(svc, sock, [os.getuid()])
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        group = [{"columns": ["mail.said"], "keys": ["a", "b"]}]
        try:
            with self.assertRaises(reads.SealedReadUnavailable):   # no token source: said
                reads.SealedReads(None, socket_path=sock).open("reader", group, "page", "x")

            class Tokens:
                def token_for(_self, reader):
                    return self.token()
            got = reads.SealedReads(Tokens(), socket_path=sock).open("reader", group, "page", "x")
            self.assertEqual(got, {"mail.said": {"a": "mine", "b": reads.WITHHELD}})
            cell = got["mail.said"]["b"]
            for use in (bool, str, lambda c: f"{c}"):   # never read as empty or shown
                with self.assertRaises(TypeError):
                    use(cell)
            # TEMPORARY session identity (until the service's Entra app): off -> refused,
            # on -> the API uid's verified session reads as that person
            reader = mock.Mock()
            reader.session.employee.object_id = PERSON
            reader.session.email = "staff@example.test"
            session_reads = reads.SealedReads(reads.SessionIdentity(), socket_path=sock)
            with self.assertRaises(reads.SealedReadUnavailable):
                session_reads.open(reader, group, "page", "x")
            svc.session_identity = True
            self.assertEqual(session_reads.open(reader, group, "page", "x"),
                             {"mail.said": {"a": "mine", "b": reads.WITHHELD}})
            no_employee = mock.Mock()
            no_employee.session.employee = None   # a link or service session: not a person
            with self.assertRaises(reads.SealedReadUnavailable):
                session_reads.open(no_employee, group, "page", "x")
            self.assertEqual(svc.handle({"op": "open_batch", "session": {"oid": PERSON},
                                         "groups": group}, os.getuid() + 1)["error"],
                             "not_allowed")   # another uid may not claim a session
        finally:
            srv.shutdown()
            srv.server_close()
        with self.assertRaises(reads.SealedReadUnavailable):   # service gone: fails closed
            reads.SealedReads(Tokens(), socket_path=sock + ".gone").open("r", group, "page", "x")

    def test_page_reads_open_sealed_identity_cells_in_one_round_trip(self):
        from operating.crypto_service import reads
        from operating import page_reads
        on = {reads.SWITCH: "on", reads.CLASSES_ENV: "identity"}
        calls = []

        class Fake:
            def open(_self, actor, groups, purpose, why):
                calls.append(groups)
                return {"customers.salesperson": {"h1": "Ann", "h2": reads.WITHHELD},
                        "customers.phone": {"h1": "+1 555", "h2": "+1 666"},
                        "sales_orders.salesperson": {"o1": "Bob"}}

        def page():
            return {"acct": {"columns": ["name", "salesperson", "phone", "handle"],
                             "rows": [["A", b"x", b"y", "h1"], ["B", b"x", b"y", "h2"]]},
                    "orders": {"columns": ["order_number", "salesperson", "handle"],
                               "rows": [["7", b"z", "o1"]]},
                    "counts": {"columns": ["n"], "rows": [[3]]}}
        views = {"acct": page_reads.QUERIES["customer_accounts"].view(),
                 "orders": page_reads.QUERIES["late_order_list"].view(), "counts": "x"}
        got = page()
        held = reads.open_page_reads(got, views, "actor", Fake(), on)
        self.assertEqual(len(calls), 1)   # the whole page: one round trip
        self.assertEqual(got["acct"]["rows"], [["A", "Ann", "+1 555", "h1"],
                                               ["B", None, "+1 666", "h2"]])
        self.assertEqual(got["orders"]["rows"], [["7", "Bob", "o1"]])
        self.assertEqual(held, {"acct": {"salesperson": ["h2"]}})   # said, not empty
        untouched = page()
        self.assertEqual(reads.open_page_reads(untouched, views, "a", Fake(), {}), {})
        self.assertEqual(untouched, page())   # switch off: read as today
        self.assertEqual(reads.open_page_reads(page(), views, "a", Fake(),
                                               {reads.SWITCH: "on", reads.CLASSES_ENV: "comms"}),
                         {})   # identity not switched on
        no_key = {"acct": {"columns": ["salesperson"], "rows": [[b"x"]]}}
        with self.assertRaises(reads.SealedReadUnavailable):
            reads.open_page_reads(no_key, views, "a", Fake(), on)
        # fail closed on shapes the view-and-name mapping does not see: a join's column read
        # from another view, a subselect under an alias -> refused, never the ciphertext
        svc, rows, _ = self.service()
        blob = self.seal(svc, rows, "biz.emails", "said_enc", "k", "Ann", 1,
                         data_class=DataClass.IDENTITY)
        join = {"orders": {"columns": ["order_number", "rep", "handle"],   # c.salesperson AS rep
                           "rows": [["7", blob, "o1"]]}}
        sub = {"acct": {"columns": ["name", "salesperson_of_chain", "handle"],
                        "rows": [["A", blob, "h1"]]}}  # (SELECT salesperson FROM ...) AS ...
        for page_ in (join, sub):
            with self.assertRaises(reads.SealedReadUnavailable):
                reads.open_page_reads(page_, {"orders": "sales_orders", "acct": "customers"},
                                      "a", Fake(), on)
        self.assertFalse(reads.looks_sealed(b"\x01\x09" + b"x" * 60))   # no such class
        self.assertFalse(reads.looks_sealed("text"))

    def test_tokens_refused(self):
        svc, rows, _ = self.service()
        self.seal(svc, rows, "biz.emails", "said_enc", "a", "v", 1)
        now = int(time.time())
        cases = {
            "signature": self.token(key=self.other),
            "unknown_key": self.token(kid="k9"),
            "algorithm": self.token(alg="RS384"),
            "audience": self.token(aud="api://other"),
            "issuer": self.token(iss="https://sts.windows.net/x/"),
            "tenant": self.token(tid="other-tenant"),
            "expired": self.token(exp=now - 3600, iat=now - 4000, nbf=now - 4000),
            "not_yet_valid": self.token(nbf=now + 3600, exp=now + 4000, iat=now + 3600),
            "lifetime": self.token(exp=now + 5400),
            "caller": self.token(azp="some-other-app"),
            "scope": self.token(scp="User.Read"),
            "subject": self.token(oid=""),
            "malformed": "a.b",
        }
        head = _b64(json.dumps({"alg": "none", "kid": "k1"}).encode())
        cases["algorithm_none"] = head + "." + self.token().split(".")[1] + "."
        hs = _b64(json.dumps({"alg": "HS256", "kid": "k1"}).encode())
        cases["algorithm_hs256"] = hs + "." + self.token().split(".")[1] + ".c2ln"
        for want, tok in cases.items():
            got = svc.handle({"op": "open", "token": tok, "column": "mail.said", "keys": ["a"]},
                             os.getuid())
            self.assertEqual(got["error"], "token_refused", want)
            self.assertEqual(got["message"], want.split("_")[0] if want.startswith("algorithm")
                             else want, want)
        self.assertTrue(svc.handle({"op": "open", "token": self.token(), "column": "mail.said",
                                    "keys": ["a"]}, os.getuid())["ok"])
        # an accepted token is kept only until it expires
        tok = self.token(exp=int(time.time()) + 120)
        later = [time.time()]
        svc.validator._clock = lambda: later[0]
        self.assertTrue(svc.handle({"op": "open", "token": tok, "column": "mail.said",
                                    "keys": ["a"]}, os.getuid())["ok"])
        later[0] += 600
        self.assertEqual(svc.handle({"op": "open", "token": tok, "column": "mail.said",
                                     "keys": ["a"]}, os.getuid())["message"], "expired")
        got = svc.handle({"op": "open", "token": self.token(), "column": "mail.said",
                          "keys": ["a"]}, os.getuid() + 1)
        self.assertEqual(got["error"], "not_allowed")   # person reads only from the API's user

    def test_jwks_reloads_and_nobody_listed_is_nobody_allowed(self):
        svc, rows, state = self.service()
        self.seal(svc, rows, "biz.emails", "said_enc", "a", "v", 1)
        path = state / "jwks.json"
        path.write_text(json.dumps({"keys": [_jwk(self.rsa, "k1")]}))
        jwks = tokens.JwksFile(path, refresh_seconds=3600)
        svc.validator = tokens.Validator(svc.validator.policy, jwks)
        req = {"op": "open", "column": "mail.said", "keys": ["a"]}
        rolled = self.token(key=self.other, kid="k2")
        self.assertEqual(svc.handle({**req, "token": rolled}, os.getuid())["message"],
                         "unknown_key")
        for i in range(20):   # made-up kids: one forced re-read per refresh period, not 20
            svc.handle({**req, "token": self.token(kid=f"x{i}")}, os.getuid())
        self.assertLessEqual(jwks.reloads, 2)
        path.write_text(json.dumps({"keys": [_jwk(self.rsa, "k1"), _jwk(self.other, "k2")]}))
        os.utime(path, ns=(time.time_ns(), time.time_ns() + 10 ** 9))
        self.assertTrue(svc.handle({**req, "token": rolled}, os.getuid())["ok"])   # Entra rolled
        svc.interactive_uids = set()
        self.assertEqual(svc.handle({**req, "token": self.token()}, os.getuid())["error"],
                         "not_allowed")
        sock = str(state / "none.sock")
        srv = server.serve(svc, sock, [])
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with self.assertRaises(ServiceRefused) as refused:
                CryptoClient(sock).call({"op": "status"})
            self.assertEqual(refused.exception.code, "not_allowed")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_context_mismatch_refused(self):
        svc, rows, _ = self.service()
        blob = self.seal(svc, rows, "biz.emails", "said_enc", "a", "v", 1)
        record = next(svc.keyring.store.records(DataClass.COMMS))
        kms = providers.kms_provider(self.provider_cfg())
        good = providers.service_context(record.context)
        self.assertEqual(set(good), {"class", "month", "purpose"})
        self.assertEqual(len(kms.decrypt("k1", record.wrapped, good)), 32)
        for bad in ({**good, "month": "2026-10"}, {**good, "class": "identity"},
                    {**good, "purpose": "capture-batch"}, {"class": "comms"}):
            with self.assertRaises(ProviderError):
                kms.decrypt("k1", record.wrapped, bad)
        for ctx in ({**record.context, "plx:scope": "mailbox-7"},
                    {**record.context, "plx:period": "v1"}):
            with self.assertRaises(ProviderError) as refused:
                providers.service_context(ctx)
            self.assertEqual(refused.exception.code, "ContextRefused")
        rows.data[("biz.emails", "b")] = (blob, 1, None)   # a value copied to another row
        got = svc.handle({"op": "open", "token": self.token(), "column": "mail.said",
                          "keys": ["a", "b"]}, os.getuid())
        self.assertEqual(set(got["values"]), {"a"})
        self.assertEqual(got["unreadable"], {"b": "DecryptError"})

    def test_capture_is_encrypt_only(self):
        svc, rows, _ = self.service()
        capture_kms = providers.kms_provider(self.provider_cfg("plx-capture"))
        sealer = CaptureSealer(svc.keyring.store, capture_kms, "k1", DataClass.COMMS)
        sealed = sealer.seal_batch("biz.emails", "said_enc",
                                   [("c1", "2026-12", "captured one", AccessLabel(1, None)),
                                    ("c2", "2026-11", "two", AccessLabel(1, None))])
        for key, blob in sealed:
            rows.data[("biz.emails", key)] = (blob, 1, None)
        with self.assertRaises(ValueError):   # never sealed without its row's label
            sealer.seal_batch("biz.emails", "said_enc", [("c3", "2026-12", "no label")])
        record = next(r for r in svc.keyring.store.records() if r.scope.startswith("all:capture"))
        self.assertEqual(record.state, "decrypt_only")
        with self.assertRaises(ProviderError) as refused:
            providers.ClassMonthContext(capture_kms).decrypt("k1", record.wrapped, record.context)
        self.assertEqual(refused.exception.code, "AccessDeniedException")
        got = svc.handle({"op": "bulk_open", "path": "chunking", "column": "mail.said",
                          "keys": ["c1", "c2"], "why": "chunk"}, os.getuid())
        self.assertEqual({k: base64.b64decode(v).decode() for k, v in got["values"].items()},
                         {"c1": "captured one", "c2": "two"})
        # interim: wrapped to the service's public key; the capture side cannot open it
        kdir = self._interim_dir()
        interim = providers.InterimKekProvider(kdir)
        wrap = providers.CaptureWrapProvider(interim.capture_public_key())
        ctx = {"class": "comms", "month": "2026-12", "purpose": "capture-batch"}
        dek, wrapped = wrap.generate_data_key("interim-capture:K1", ctx)
        with self.assertRaises(ProviderError):
            wrap.decrypt("interim-capture:K1", wrapped, ctx)
        self.assertEqual(interim.decrypt("interim-capture:K1", wrapped, ctx), dek)
        with self.assertRaises(ProviderError):
            interim.decrypt("interim-capture:K1", wrapped, {**ctx, "month": "2026-11"})
        self.assertEqual(svc.handle({"op": "bulk_open", "path": "x", "column": "mail.said",
                                     "keys": []}, os.getuid() + 200000)["error"], "encrypt_only")
        # the conversion writer: encrypt-only, and a restart needs no unwrap
        from operating.crypto_service.keystore import EncryptOnlyKeyRing, writer_cache
        scope = "all:capture-batch:conv-emails"
        field = Field(DataClass.COMMS, "biz.emails", "said_enc", scope)
        for run in range(2):
            writer = EncryptOnlyKeyRing(svc.keyring.store, providers.ClassMonthContext(capture_kms),
                                        {DataClass.COMMS: "k1"}, writer_cache())
            blob = Envelope(writer).seal(field, f"w{run}", f"converted {run}", "2025-03",
                                         AccessLabel(1, None))
            rows.data[("biz.emails", f"w{run}")] = (blob, 1, None)
            with self.assertRaises(Exception):
                writer.read_key(blob[2:18])
        got = svc.handle({"op": "open", "token": self.token(), "column": "mail.said",
                          "keys": ["w0", "w1"]}, os.getuid())
        self.assertEqual(sorted(base64.b64decode(v) for v in got["values"].values()),
                         [b"converted 0", b"converted 1"])
        self.assertEqual(svc.handle({"op": "open", "token": self.token(), "column": "mail.said",
                                     "keys": "w0"}, os.getuid())["error"], "bad_request")

    def test_restricted_needs_a_grant(self):
        svc, rows, state = self.service()
        self.seal(svc, rows, "hr.notes", "note_enc", "n1", "salary review", 1,
                  data_class=DataClass.RESTRICTED)
        req = {"column": "hr.note", "keys": ["n1"], "why": "case"}
        self.assertEqual(svc.handle({"op": "open", "token": self.token(), **req},
                                    os.getuid())["error"], "restricted")
        self.assertEqual(svc.handle({"op": "open_restricted", "token": self.token(), **req},
                                    os.getuid())["error"], "no_grant")
        self.assertEqual(svc.handle({"op": "issue_grant", "token": self.token(),
                                     "grantee": PERSON, "hours": 1, "reason": "self"},
                                    os.getuid())["error"], "grant_refused")
        too_long = svc.handle({"op": "issue_grant", "token": self.token(oid=ISSUER),
                               "grantee": PERSON, "hours": 9, "reason": "x"}, os.getuid())
        self.assertEqual(too_long["error"], "grant_refused")
        grant = svc.handle({"op": "issue_grant", "token": self.token(oid=ISSUER),
                            "grantee": PERSON, "hours": 1, "reason": "HR case 1"}, os.getuid())
        self.assertTrue(grant["ok"])
        other = svc.handle({"op": "open_restricted", "token": self.token(oid=OWNER),
                            "grant": grant["grant"], **req}, os.getuid())
        self.assertEqual(other["error"], "no_grant")   # another person's grant
        got = svc.handle({"op": "open_restricted", "token": self.token(), "grant": grant["grant"],
                          **req}, os.getuid())
        self.assertEqual(base64.b64decode(got["values"]["n1"]).decode(), "salary review")
        decrypt = [json.loads(x) for x in (state / "audit.jsonl").read_text().splitlines()][-1]
        self.assertEqual((decrypt["kind"], decrypt["grant"]), ("restricted", grant["grant"]))
        # the KMS boundary: the service's own principal cannot unwrap K2 without the tag
        record = next(svc.keyring.store.records(DataClass.RESTRICTED))
        with self.assertRaises(ProviderError) as refused:
            providers.ClassMonthContext(providers.kms_provider(self.provider_cfg())).decrypt(
                "k2", record.wrapped, record.context)
        self.assertEqual(refused.exception.code, "AccessDeniedException")
        svc.grants.clock = lambda: time.time() + 2 * 3600   # past the time box
        self.assertEqual(svc.handle({"op": "open_restricted", "token": self.token(),
                                     "grant": grant["grant"], **req}, os.getuid())["error"],
                         "no_grant")

    def test_canaries(self):
        svc, rows, state = self.service()
        self.seal(svc, rows, "biz.emails", "said_enc", "can", "synthetic", 1)
        svc.canaries.rows.add(("biz.emails", "can"))
        token = svc.canaries.plant("biz.emails", "can2")
        self.seal(svc, rows, "biz.emails", "said_enc", "leak", f"see ref {token} attached", 1)
        got = svc.handle({"op": "bulk_open", "path": "chunking", "column": "mail.said",
                          "keys": ["can"]}, os.getuid())
        self.assertEqual((got["canary_rows"], svc.alarms.raised), (1, []))   # named path: counted
        got = svc.handle({"op": "open", "token": self.token(), "column": "mail.said",
                          "keys": ["can"]}, os.getuid())
        self.assertEqual((got["values"], got["withheld"]), ({}, ["can"]))
        self.assertEqual(svc.alarms.raised[-1]["alarm"], "canary_decrypt_outside_bulk_path")
        got = svc.handle({"op": "open", "token": self.token(), "column": "mail.said",
                          "keys": ["leak"]}, os.getuid())
        self.assertTrue(got["ok"])
        svc.drain()
        self.assertEqual(svc.alarms.raised[-1]["alarm"], "canary_in_response")
        got = svc.handle({"op": "scan", "text": f"GET https://x.test/?q={token}"}, os.getuid())
        self.assertEqual(got["canary_hits"], 1)
        self.assertEqual(svc.handle({"op": "scan", "text": token + "x"}, os.getuid())
                         ["canary_hits"], 0)   # not a standalone token
        self.assertEqual(svc.alarms.raised[-1]["alarm"], "canary_in_outbound")
        self.assertEqual(len((state / "alarms.jsonl").read_text().splitlines()), 3)

    def test_background_identities_and_the_builder_switch(self):
        svc, rows, _ = self.service(builder="on")
        for i in range(12):
            self.seal(svc, rows, "biz.emails", "said_enc", f"m{i}", f"v{i}", 1)
        uid = os.getuid()
        got = svc.handle({"op": "bulk_open", "path": "exports", "column": "mail.said",
                          "keys": ["m0"]}, uid)
        self.assertEqual(got["error"], "unnamed_path")
        self.assertEqual(svc.alarms.raised[-1]["alarm"], "decrypt_outside_named_path")
        self.assertEqual(svc.handle({"op": "bulk_open", "path": "chunking", "column": "doc.number",
                                     "keys": []}, uid)["error"], "class_not_in_scope")
        for i in range(12):
            svc.handle({"op": "bulk_open", "path": "chunking", "column": "mail.said",
                        "keys": [f"m{i}"]}, uid)
        over = [a for a in svc.alarms.raised if a["alarm"] == "identity_over_budget"]
        self.assertEqual(len(over), 1)   # once, when it passed 2 x 5 rows
        got = svc.handle({"op": "bulk_open", "path": "eval", "column": "mail.said",
                          "keys": ["m1"], "why": "eval run", "agent": "lane-x"}, uid + 100000)
        self.assertEqual(base64.b64decode(got["values"]["m1"]), b"v1")
        # the handover file is read on every call: flipped, garbled or gone -> refused at once
        handover = Path(svc.handover.path)
        builder_read = {"op": "bulk_open", "path": "eval", "column": "mail.said", "keys": ["m1"]}
        for body in ('{"builder_data_identity": "removed"}', '{"builder_data_identity": "scoped"}',
                     "not json", None):
            if body is None:
                handover.unlink()
            else:
                handover.write_text(body)
                os.utime(handover, ns=(time.time_ns(), time.time_ns() + len(body)))
            self.assertEqual(svc.handle(builder_read, uid + 100000)["error"], "removed", body)
        handover.write_text('{"builder_data_identity": "on"}')
        self.assertTrue(svc.handle(builder_read, uid + 100000)["ok"])
        self.assertEqual(svc.handle({"op": "bulk_open", "path": "eval", "column": "mail.said",
                                     "keys": []}, uid + 5)["error"], "not_allowed")

    def test_full_reader_bulk_reads_alarm(self):
        svc, rows, _ = self.service(alert={"values": 5, "window_seconds": 600})
        for i in range(8):
            self.seal(svc, rows, "biz.emails", "said_enc", f"o{i}", "v", 1)
        got = svc.handle({"op": "open", "token": self.token(oid=OWNER), "column": "mail.said",
                          "keys": [f"o{i}" for i in range(8)]}, os.getuid())
        self.assertEqual(len(got["values"]), 8)   # alarmed, not cut
        self.assertEqual(svc.alarms.raised[-1]["alarm"], "full_reader_bulk_read")
        svc.handle({"op": "open", "token": self.token(oid=OWNER), "column": "mail.said",
                    "keys": ["o1"]}, os.getuid())
        self.assertEqual(len(svc.alarms.raised), 1)   # once per crossing, not per read

    def _interim_dir(self):
        kdir = Path(tempfile.mkdtemp(dir=self.dir))
        for name, raw in (("kek-K1", os.urandom(32)), ("kek-K2", os.urandom(32)),
                          ("capture-x25519", os.urandom(32))):
            fd = os.open(kdir / name, os.O_WRONLY | os.O_CREAT, 0o400)
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
        return kdir

    def test_interim_kek_then_rewrap_under_kms(self):
        from operating.crypto import rotation
        kdir = self._interim_dir()
        provider, keks = providers.build({"provider": "interim"}, interim_dir=kdir)
        self.assertEqual(keks[DataClass.COMMS], "interim:K1")
        store = MemoryKeyStore()
        ring = KeyRing(store, provider, keks)
        field = Field(DataClass.COMMS, "biz.emails", "said_enc", "all")
        blob = Envelope(ring).seal(field, "a", "interim era", "2026-12")
        # raw key bytes are never stripped (a key may start or end with a whitespace byte)
        edge = Path(tempfile.mkdtemp(dir=self.dir))
        for name, raw in (("kek-K1", b" \n" + os.urandom(29) + b"\t"),
                          ("kek-K2", os.urandom(32).hex().encode() + b"\n")):
            fd = os.open(edge / name, os.O_WRONLY | os.O_CREAT, 0o400)
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
        providers.InterimKekProvider(edge)
        os.chmod(kdir / "kek-K1", 0o444)
        with self.assertRaises(ProviderError):
            providers.InterimKekProvider(kdir)
        os.chmod(kdir / "kek-K1", 0o400)
        both, _ = providers.build(self.provider_cfg(), interim_dir=kdir)
        moved = KeyRing(store, both, keks)
        for batch in rotation.rewrap_deks(moved, DataClass.COMMS, "k1"):
            self.assertEqual(len(batch.rewrapped), 1)
        self.assertEqual(next(store.records()).kek_id, "k1")
        kms_only, kms_keks = providers.build(self.provider_cfg())
        self.assertEqual(Envelope(KeyRing(store, kms_only, kms_keks)).open(field, "a", blob),
                         b"interim era")   # the envelope did not change

    def test_beacons(self):
        for population, bits in ((10, 2), (1000, 8), (10 ** 6, 18), (10 ** 7, 22)):
            self.assertEqual(beacons.bits_for(population), bits, population)
            expected = population / 2 ** bits
            self.assertTrue(2 <= expected < population ** 0.5)
        self.assertIsNone(beacons.bits_for(4))
        col = beacons.Column("biz.emails", "sender", "email")
        with self.assertRaises(beacons.BeaconRefused):
            beacons.size(col, 100, 100, 1)
        plan = beacons.size(beacons.Column("t", "c", "doc_number"), 1000, 100, 200)
        self.assertEqual(plan.bits, 5)
        self.assertEqual(plan.partitions, 7)   # hot value spread: 200 rows / ~31 per bucket
        hot = beacons.size(beacons.Column("t", "c", "message_id"), 6294923, 3351386, 171049)
        self.assertEqual((hot.bits, hot.partitions), (20, beacons.MAX_PARTITIONS))
        self.assertIn("frequency still shows", hot.status)   # said, not hidden
        manifest = json.loads(Path("operating/crypto/coverage.json").read_text())
        cols = beacons.columns_from_manifest(manifest)
        self.assertTrue(cols and not any(c.kind in beacons.ADDRESS_KINDS for c in cols))
        svc, rows, _ = self.service()
        p = beacons.Plan("biz.docs", "number_enc", "doc_number", None, None, None, 3, None,
                         None, 2, "sized")
        for i, value in enumerate(["PO100", "PO101", "PO102", "PO100", "PO103"]):
            self.seal(svc, rows, "biz.docs", "number_enc", f"d{i}", value, 1,
                      data_class=DataClass.IDENTITY)
            rows.buckets[("biz.docs", f"d{i}")] = svc.beacons.write(p, value)
        got = svc.handle({"op": "find_equal", "token": self.token(), "column": "doc.number",
                          "value": "PO100"}, os.getuid())
        self.assertEqual(set(got["values"]), {"d0", "d3"})

    def test_the_process_starts_no_program_and_reaches_only_kms(self):
        code = textwrap.dedent("""
            import socket, subprocess, sys
            from operating.crypto_service.harden import Egress, Refused, install_hook
            install_hook(Egress([], loopback=False))
            out = []
            for name, f in (("spawn", lambda: subprocess.run(["true"])),
                            ("system", lambda: __import__("os").system("true")),
                            ("connect", lambda: socket.create_connection(("10.255.255.1", 443), 1)),
                            ("resolve", lambda: socket.getaddrinfo("example.com", 443))):
                try:
                    f(); out.append(name + ":ran")
                except Refused:
                    out.append(name + ":refused")
            a, b = socket.socketpair(socket.AF_UNIX)
            out.append("unix:ok")
            print(",".join(out))
        """)
        got = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                             cwd=str(Path(__file__).resolve().parents[2]), timeout=60)
        self.assertEqual(got.stdout.strip(),
                         "spawn:refused,system:refused,connect:refused,resolve:refused,unix:ok",
                         got.stderr)


if __name__ == "__main__":
    unittest.main()
