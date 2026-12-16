"""The record door (security plan v4, part B): what opens for whom, budgets and freezes, the
token and caller checks of the Lambda entry, the DynamoDB state's atomic debit, the interim
key's move to KMS, and the first store sealed through it (saved tiles' kept answers).
Evidence: isolated-fixture (interim keys in a temp dir, a fake DynamoDB and a fake KMS)."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from operating.crypto import kms_sender
from operating.crypto.classes import DataClass
from operating.crypto.envelope import AccessLabel
from operating.crypto_service import providers
from operating.record_door import context, handler, local, sealed
from operating.record_door.budgets import Budgets, Normals
from operating.record_door.client import Cell, DoorRefused, Unreadable, WITHHELD
from operating.record_door.policy import Policy, person_label
from operating.record_door.state import Counter, DynamoState, SqliteState

ALICE, BOB, OWNER, VINCE = "oid-alice", "oid-bob", "oid-owner", "oid-vince"
_NAMES = json.loads((Path(__file__).resolve().parents[2] / "deploy" / "aws" / "org"
                     / "names.json").read_text())
ACCOUNT = _NAMES["prod_app_account"]
API = f"{ACCOUNT}:{_NAMES['workbench_role']}"   # the server's own role (names.json)
TENANT, AUD, APP = "tenant-1", "api://door", "app-workbench"


def policy_doc(**over):
    doc = {"columns": [{"table": "t.notes", "column": "text", "class": "confidential"},
                       {"table": "t.hr", "column": "text", "class": "restricted"},
                       {"table": "saved_tiles.answers", "column": "answer",
                        "class": "confidential"},
                       {"table": "saved_tiles.answers", "column": "before",
                        "class": "confidential"},
                       {"table": "work_log.event", "column": "title", "class": "confidential"},
                       {"table": "work_log.event", "column": "detail", "class": "confidential"},
                       {"table": "notebook.note", "column": "text", "class": "confidential"},
                       {"table": "notebook.note", "column": "version",
                        "class": "confidential"},
                       {"table": "sealed_search.index_keys", "column": "dek",
                        "class": "confidential"}],
           "full_roles": ["Door.FullReader"],
           "class_roles": {"7": ["Door.Sales"], "0": ["Door.Staff"]},
           "lifters": {OWNER: "owner", VINCE: "Vince"}, "grant_issuers": {VINCE: "Vince"},
           "grant_max_hours": 8, "api_callers": ["local:api", API],
           "jobs": {"local:index": {"name": "search-index", "classes": ["confidential"]},
                    "local:nobudget": {"name": "unmeasured", "classes": ["confidential"]}}}
    doc.update(over)
    return doc


class Env:
    """A local door in a temp dir: interim credentials, policy, budgets, key table."""

    def __init__(self, tmp: Path, budgets=None, entra=False):
        creds = tmp / "creds"
        creds.mkdir(mode=0o700)
        for name in ("kek-K1", "kek-K2"):
            (creds / name).write_bytes(os.urandom(32))
        x = X25519PrivateKey.generate()
        (creds / "capture-x25519").write_bytes(x.private_bytes(
            serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
            serialization.NoEncryption()))
        for p in creds.iterdir():
            p.chmod(0o600)
        pub = x.public_key().public_bytes(serialization.Encoding.Raw,
                                          serialization.PublicFormat.Raw).hex()
        (tmp / "policy.json").write_text(json.dumps(policy_doc()))
        (tmp / "budgets.json").write_text(json.dumps(budgets or {
            "people": {"default": {"10m": 50, "day": 500, "source": "test"}},
            "jobs": {"search-index": {"10m": 50, "day": 500, "source": "test"}},
            "global": {"day": 10_000, "source": "test"}}))
        self.cfg = {"policy": str(tmp / "policy.json"), "budgets": str(tmp / "budgets.json"),
                    "state_dir": str(tmp / "state"), "credentials_dir": str(creds),
                    "caller": "local:api", "trust_sessions": True,
                    "capture_public_key": pub, "key_table": str(tmp / "keys.sqlite")}
        self.door = local.build_door(self.cfg)
        self.keys = local.KeyTable(Path(self.cfg["key_table"]))
        self.ring = local.writer(self.cfg, self.keys)
        self.sealer = sealed.Sealer(self.ring)
        self.client = local.client(self.cfg, self.door, self.keys)

    def seal(self, table, column, row, text, label):
        return self.sealer.seal(table, column, row, text, label,
                                environ={sealed.SWITCH: "on"})

    def cell(self, ref, table, column, row, label, stored):
        return Cell(ref, table, column, row, label, sealed.blob_of(stored))


def who(oid, roles=()):
    return {"session": {"oid": oid, "roles": list(roles), "name": oid}}


class DoorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = Env(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def note(self, ref, oid, text, row=None):
        row = row or ref
        stored = self.env.seal("t.notes", "text", row, text, person_label(oid))
        return self.env.cell(ref, "t.notes", "text", row, person_label(oid), stored)

    def test_the_writer_seals_but_cannot_open(self):
        stored = self.env.seal("t.notes", "text", "r1", "pay Bob 5k", person_label(ALICE))
        self.assertTrue(stored.startswith(sealed.MARK))
        self.assertNotIn("pay Bob", stored)
        rec = next(iter(self.env.keys.records()))
        self.assertTrue(rec.kek_id.startswith(providers.CAPTURE_PREFIX))
        with self.assertRaises(Exception):
            self.env.ring.read_key(rec.dek_id)

    def test_owner_opens_others_withheld_full_reader_opens(self):
        cells = [self.note("a", ALICE, "alice note"), self.note("b", BOB, "bob note")]
        got = self.env.client.open(who(ALICE), cells, purpose="t")
        self.assertEqual(got["a"], "alice note")
        self.assertIs(got["b"], WITHHELD)
        full = self.env.client.open(who(OWNER, ["Door.FullReader"]), cells, purpose="t")
        self.assertEqual((full["a"], full["b"]), ("alice note", "bob note"))

    def test_class_label_opens_by_role_only(self):
        lab = AccessLabel(7, "h1")
        stored = self.env.seal("t.notes", "text", "r7", "sales note", lab)
        cell = self.env.cell("x", "t.notes", "text", "r7", lab, stored)
        self.assertIs(self.env.client.open(who(ALICE), [cell], purpose="t")["x"], WITHHELD)
        self.assertEqual(self.env.client.open(who(ALICE, ["Door.Sales"]), [cell],
                                              purpose="t")["x"], "sales note")
        other = AccessLabel(8, "h1")
        stored8 = self.env.seal("t.notes", "text", "r8", "x", other)
        cell8 = self.env.cell("y", "t.notes", "text", "r8", other, stored8)
        self.assertIs(self.env.client.open(who(ALICE, ["Door.Sales"]), [cell8],
                                           purpose="t")["y"], WITHHELD)

    def test_a_relabelled_or_moved_value_does_not_open(self):
        stored = self.env.seal("t.notes", "text", "r1", "bob's", person_label(BOB))
        # someone with write access relabels Bob's row as Alice's
        relabelled = self.env.cell("a", "t.notes", "text", "r1", person_label(ALICE), stored)
        got = self.env.client.open(who(ALICE), [relabelled], purpose="t")
        self.assertIsInstance(got["a"], Unreadable)
        moved = self.env.cell("b", "t.notes", "text", "r2", person_label(BOB), stored)
        self.assertIsInstance(self.env.client.open(who(BOB), [moved], purpose="t")["b"],
                              Unreadable)
        other_col = self.env.cell("c", "saved_tiles.answers", "answer", "r1",
                                  person_label(BOB), stored)
        self.assertIsInstance(self.env.client.open(who(BOB), [other_col], purpose="t")["c"],
                              Unreadable)

    def test_unknown_column_and_bad_requests_fail_closed(self):
        stored = self.env.seal("t.other", "text", "r1", "x", person_label(ALICE))
        cell = self.env.cell("a", "t.other", "text", "r1", person_label(ALICE), stored)
        self.assertEqual(self.env.client.open(who(ALICE), [cell], purpose="t")["a"],
                         Unreadable("unknown_column"))
        for req in ({"op": "nope"}, {"op": "open", **who(ALICE), "items": [], "keys": {}},
                    {"op": "open", **who(ALICE), "items": [{"ref": "a"}], "keys": []},
                    {"op": "open", "session": {"oid": ALICE}, "items": [1], "keys": {}}):
            got = self.env.door.handle(req, "local:api")
            self.assertFalse(got["ok"], req)
        # a caller that is neither the API nor a named job
        self.assertEqual(self.env.door.handle({"op": "open", **who(ALICE)}, "local:other")
                         ["error"], "not_allowed")
        # sessions are refused when the door is not in local trust mode
        self.env.door.trust_sessions = False
        with self.assertRaises(DoorRefused) as ctx:
            self.env.client.open(who(ALICE), [self.note("z", ALICE, "x")], purpose="t")
        self.assertIn(ctx.exception.code, ("not_configured", "not_allowed"))

    def test_restricted_needs_a_grant_from_a_named_issuer(self):
        lab = person_label(ALICE)
        stored = self.env.seal("t.hr", "text", "r1", "salary 90k", lab)
        # sealed as confidential class by the default sealer: the column says restricted
        self.assertEqual(self.env.client.open(who(ALICE), [self.env.cell(
            "a", "t.hr", "text", "r1", lab, stored)], purpose="t")["a"],
            Unreadable("restricted_needs_grant"))
        hr = sealed.Sealer(self.env.ring, DataClass.RESTRICTED)
        stored = hr.seal("t.hr", "text", "r1", "salary 90k", lab, environ={sealed.SWITCH: "on"})
        cell = self.env.cell("a", "t.hr", "text", "r1", lab, stored)
        self.assertEqual(self.env.client.open(who(ALICE), [cell], purpose="t")["a"],
                         Unreadable("restricted_needs_grant"))
        with self.assertRaises(DoorRefused) as ctx:
            self.env.client.call("issue_grant", who(ALICE), grantee=ALICE, hours=1, reason="r")
        self.assertEqual(ctx.exception.code, "grant_refused")
        for hours in (0, 9):
            with self.assertRaises(DoorRefused):
                self.env.client.call("issue_grant", who(VINCE), grantee=ALICE, hours=hours,
                                     reason="review")
        grant = self.env.client.call("issue_grant", who(VINCE), grantee=ALICE, hours=1,
                                     reason="pay review")["grant"]
        self.assertEqual(self.env.client.open(who(ALICE), [cell], purpose="t", grant=grant)["a"],
                         "salary 90k")
        with self.assertRaises(DoorRefused) as ctx:
            self.env.client.open(who(BOB), [cell], purpose="t", grant=grant)
        self.assertEqual(ctx.exception.code, "no_grant")
        later = time.time() + 2 * 3600
        with mock.patch.object(self.env.door, "clock", lambda: later):
            with self.assertRaises(DoorRefused):
                self.env.client.open(who(ALICE), [cell], purpose="t", grant=grant)
        self.env.client.call("revoke_grant", who(VINCE), grant=grant)
        with self.assertRaises(DoorRefused):
            self.env.client.open(who(ALICE), [cell], purpose="t", grant=grant)

    def test_jobs_open_their_classes_and_need_a_measured_budget(self):
        cell = self.note("a", ALICE, "alice note")
        job = local.DoorClient(local.InProcess(self.env.door, "local:index"), self.env.keys)
        self.assertEqual(job.open({}, [cell], purpose="index load")["a"], "alice note")
        unmeasured = local.DoorClient(local.InProcess(self.env.door, "local:nobudget"),
                                      self.env.keys)
        with self.assertRaises(DoorRefused) as ctx:
            unmeasured.open({}, [cell], purpose="x")
        self.assertEqual(ctx.exception.code, "no_budget")

    def test_every_cell_answered_once_at_1_10_60(self):
        for n in (1, 10, 60):
            cells = [self.note(f"{n}-{i}", ALICE if i % 2 else BOB, f"v{i}") for i in range(n)]
            got = self.env.client.open(who(OWNER, ["Door.FullReader"]), cells, purpose="t")
            self.assertEqual(sorted(got), sorted(c.ref for c in cells))
            self.assertEqual([got[c.ref] for c in cells], [f"v{i}" for i in range(n)])
            # a whole page of n values: data keys unwrapped once per distinct key, not per row
        self.assertLessEqual(self.env.door.cache.unwraps, len(list(self.env.keys.records())))

    def test_audit_holds_counts_never_values(self):
        self.env.client.open(who(ALICE), [self.note("a", ALICE, "secret words")], purpose="p",
                             why="question text")
        text = (Path(self.env.cfg["state_dir"]) / "audit.jsonl").read_text()
        self.assertNotIn("secret words", text)
        self.assertNotIn("question text", text)
        self.assertIn('"t.notes.text":1', text.replace(" ", ""))


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = Env(Path(self.tmp.name), budgets={
            "people": {"default": {"10m": 1, "day": 2, "source": "test"}},
            "global": {"day": 3, "source": "test"}})   # x10: 10 per 10m, 20 a day, 30 global

    def tearDown(self):
        self.tmp.cleanup()

    def cells(self, oid, n, tag):
        return [Cell(f"{tag}{i}", "t.notes", "text", f"{tag}{i}", person_label(oid),
                     sealed.blob_of(self.env.seal("t.notes", "text", f"{tag}{i}", "v",
                                                  person_label(oid)))) for i in range(n)]

    def test_over_budget_freezes_until_another_lifter_lifts(self):
        self.env.client.open(who(ALICE), self.cells(ALICE, 10, "a"), purpose="t")
        with self.assertRaises(DoorRefused) as ctx:
            self.env.client.open(who(ALICE), self.cells(ALICE, 1, "b"), purpose="t")
        self.assertEqual(ctx.exception.code, "frozen")
        # frozen: even a read within budget gets nothing, and so does a fresh "session"
        with self.assertRaises(DoorRefused):
            self.env.client.open(who(ALICE), [], purpose="t") or \
                self.env.client.open(who(ALICE), self.cells(ALICE, 1, "c"), purpose="t")
        alarms = (Path(self.env.cfg["state_dir"]) / "alarms.jsonl").read_text()
        self.assertIn("record_door_frozen", alarms)
        with self.assertRaises(DoorRefused) as ctx:      # not a lifter
            self.env.client.call("lift", who(BOB), who=ALICE)
        self.assertEqual(ctx.exception.code, "not_a_lifter")
        self.env.client.call("lift", who(OWNER), who=ALICE, why="checked")
        self.assertEqual(len(self.env.client.open(who(ALICE), self.cells(ALICE, 1, "d"),
                                                  purpose="t")), 1)

    def test_nobody_lifts_their_own_freeze(self):
        self.env.client.open(who(OWNER), self.cells(OWNER, 10, "a"), purpose="t")
        with self.assertRaises(DoorRefused):
            self.env.client.open(who(OWNER), self.cells(OWNER, 1, "b"), purpose="t")
        with self.assertRaises(DoorRefused) as ctx:
            self.env.client.call("lift", who(OWNER), who=OWNER)
        self.assertIn(ctx.exception.code, ("own_freeze", "frozen"))
        self.env.client.call("lift", who(VINCE), who=OWNER, why="ok")
        status = self.env.client.call("status", who(VINCE))
        self.assertEqual(status["frozen"], [])

    def test_global_breaker_and_stop_switch(self):
        for i, oid in enumerate(("p1", "p2", "p3")):
            self.env.client.open(who(oid), self.cells(oid, 10, f"g{i}"), purpose="t")
        with self.assertRaises(DoorRefused) as ctx:
            self.env.client.open(who("p4"), self.cells("p4", 1, "h"), purpose="t")
        self.assertEqual(ctx.exception.code, "stopped")
        self.assertEqual(self.env.client.call("status", who(OWNER))["stopped"]["by"], "breaker")
        self.env.client.call("resume", who(OWNER))
        self.env.client.call("stop", who(VINCE), why="drill")
        with self.assertRaises(DoorRefused) as ctx:
            self.env.client.open(who("p5"), self.cells("p5", 1, "k"), purpose="t")
        self.assertEqual(ctx.exception.code, "stopped")


class FakeDynamo:
    """DynamoDB's semantics for the calls ``DynamoState`` makes (conditions evaluated as AWS
    does, all-or-nothing transactions)."""

    def __init__(self):
        self.items: dict[str, dict] = {}

    def call(self, op, p):
        k = lambda key: key["k"]["S"]   # noqa: E731
        if op == "GetItem":
            item = self.items.get(k(p["Key"]))
            return 200, ({"Item": item} if item else {})
        if op == "PutItem":
            key = p["Item"]["k"]["S"]
            if p.get("ConditionExpression") and key in self.items:
                return 400, {"__type": "x#ConditionalCheckFailedException"}
            self.items[key] = dict(p["Item"])
            return 200, {}
        if op == "DeleteItem":
            self.items.pop(k(p["Key"]), None)
            return 200, {}
        if op == "Scan":
            pre = p["ExpressionAttributeValues"][":p"]["S"]
            return 200, {"Items": [v for key, v in self.items.items() if key.startswith(pre)]}
        if op == "TransactWriteItems":
            reasons, ok = [], True
            for t in p["TransactItems"]:
                if "ConditionCheck" in t:
                    c = t["ConditionCheck"]
                    item = self.items.get(k(c["Key"]))
                    now = float(c["ExpressionAttributeValues"][":now"]["N"])
                    good = item is None or ("expires" in item
                                            and float(item["expires"]["N"]) < now)
                else:
                    u = t["Update"]
                    item = self.items.get(k(u["Key"]))
                    mx = int(u["ExpressionAttributeValues"][":max"]["N"])
                    good = item is None or "n" not in item or int(item["n"]["N"]) <= mx
                reasons.append({"Code": "None" if good else "ConditionalCheckFailed"})
                ok = ok and good
            if not ok:
                return 400, {"__type": "x#TransactionCanceledException",
                             "CancellationReasons": reasons}
            for t in p["TransactItems"]:
                if "Update" in t:
                    u = t["Update"]
                    key = k(u["Key"])
                    item = self.items.setdefault(key, {"k": {"S": key}})
                    n = int(item.get("n", {"N": "0"})["N"])
                    item["n"] = {"N": str(n + int(u["ExpressionAttributeValues"][":n"]["N"]))}
                    item["expires"] = u["ExpressionAttributeValues"][":e"]
            return 200, {}
        raise AssertionError(op)


class StateParityTests(unittest.TestCase):
    """SQLite (local) and DynamoDB (Lambda) states debit, guard and refuse the same way."""

    def check(self, state):
        far = time.time() + 3600
        c = lambda n: [Counter("budget#a#10m#1", n, 5, far)]   # noqa: E731
        self.assertTrue(state.debit(c(3), ["freeze#a"]).ok)
        self.assertEqual(state.debit(c(3), ["freeze#a"]).counter, "budget#a#10m#1")
        self.assertTrue(state.debit(c(2), ["freeze#a"]).ok)
        self.assertEqual(state.get("budget#a#10m#1")["n"], 5)
        self.assertTrue(state.put("freeze#a", {"who": "a"}, if_absent=True))
        self.assertFalse(state.put("freeze#a", {"who": "a"}, if_absent=True))
        self.assertEqual(state.debit(c(0), ["freeze#a"]).guard, "freeze#a")
        self.assertEqual([k for k, _ in state.prefixed("freeze#")], ["freeze#a"])
        state.delete(["freeze#a"])
        self.assertIsNone(state.get("freeze#a"))
        # two counters: one over its limit refuses both, the other unchanged
        two = [Counter("x#1", 1, 10, far), Counter("y#1", 7, 5, far)]
        self.assertFalse(state.debit(two, []).ok)
        self.assertIsNone(state.get("x#1"))

    def test_sqlite(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.check(SqliteState(Path(tmp) / "s.sqlite"))

    def test_dynamodb(self):
        self.check(DynamoState("door", FakeDynamo()))


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class LambdaEntryTests(unittest.TestCase):
    """The handler: caller from the IAM context only; a person is a checked Entra token, its
    roles deciding; a signing key younger than a day is refused."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        self.env = Env(tmp)
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        nums = self.key.public_key().public_numbers()
        jwks = {"keys": [{"kty": "RSA", "kid": "k1", "use": "sig",
                          "n": _b64u(nums.n.to_bytes(256, "big")), "e": _b64u(b"\x01\x00\x01")}]}
        (tmp / "jwks.json").write_text(json.dumps(jwks))
        cfg = dict(self.env.cfg, trust_sessions=False, jwks_file=str(tmp / "jwks.json"),
                   entra={"tenant": TENANT, "audience": AUD, "allowed_callers": [APP],
                          "required_scope": "door.open"})
        self.now = [time.time()]
        self.door = local.build_door(cfg)
        self.door.validator._clock = lambda: self.now[0]
        self.door.validator._jwks.clock = lambda: self.now[0]

    def tearDown(self):
        self.tmp.cleanup()

    def token(self, oid, app_roles=(), **over):
        now = int(self.now[0])
        claims = {"ver": "2.0", "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
                  "tid": TENANT, "aud": AUD, "exp": now + 3000, "nbf": now, "iat": now,
                  "azp": APP, "scp": "door.open", "oid": oid, "roles": list(app_roles), **over}
        head = _b64u(json.dumps({"alg": "RS256", "kid": "k1"}).encode())
        body = _b64u(json.dumps(claims).encode())
        sig = self.key.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{head}.{body}.{_b64u(sig)}"

    def event(self, req, arn=f"arn:aws:sts::{ACCOUNT}:assumed-role/{_NAMES['workbench_role']}/i-1"):
        return {"body": json.dumps(req), "requestContext": {"authorizer": {"iam": {
            "accountId": ACCOUNT, "userArn": arn}}}}

    def call(self, req, **kw):
        got = handler.handler(self.event(req, **kw), None, door=self.door)
        return got["statusCode"], json.loads(got["body"])

    def open_req(self, token, cells):
        keys = self.env.keys.many([sealed.blob_of(s)[2:18] for s in cells.values()])
        return {"op": "open", "token": token, "purpose": "t",
                "keys": {d.hex(): {"kek": r.kek_id, "class": r.data_class.value,
                                   "scope": r.scope, "period": r.period,
                                   "wrapped": base64.b64encode(r.wrapped).decode()}
                         for d, r in keys.items()},
                "items": [{"ref": ref, "table": "t.notes", "column": "text", "row": ref,
                           "label": {"class": None, "handle": f"person:{oid}"},
                           "blob": base64.b64encode(sealed.blob_of(s)).decode()}
                          for (ref, oid), s in ((k.split("/"), v) for k, v in cells.items())]}

    def test_caller_comes_from_the_iam_context_only(self):
        self.assertEqual(handler.caller_of(self.event({})), API)
        self.assertIsNone(handler.caller_of(self.event({}, arn=f"arn:aws:iam::{ACCOUNT}:user/x")))
        self.assertIsNone(handler.caller_of(self.event(
            {}, arn=f"arn:aws:sts::999999999999:assumed-role/{_NAMES['workbench_role']}/s")))
        self.assertEqual(handler.handler({"body": "{}"}, None, door=self.door)["statusCode"], 403)
        status, body = self.call({"op": "status", "token": self.token(OWNER)},
                                 arn=f"arn:aws:sts::{ACCOUNT}:assumed-role/other/s")
        self.assertEqual(body["error"], "not_allowed")

    def test_young_signing_key_refused_then_roles_decide(self):
        a = "a/" + ALICE
        b = "b/" + BOB
        cells = {a: self.env.seal("t.notes", "text", "a", "alice", person_label(ALICE)),
                 b: self.env.seal("t.notes", "text", "b", "bob", person_label(BOB))}
        _, body = self.call(self.open_req(self.token(ALICE), cells))
        self.assertEqual((body["ok"], body["error"]), (False, "token_refused"))
        alarms = (Path(self.env.cfg["state_dir"]) / "alarms.jsonl").read_text()
        self.assertIn("record_door_new_signing_key", alarms)
        self.now[0] += 86400 + 1
        self.door.validator._jwks._loaded_at = -1e18
        _, body = self.call(self.open_req(self.token(ALICE), cells))
        self.assertTrue(body["ok"], body)
        self.assertEqual(base64.b64decode(body["values"]["a"]), b"alice")
        self.assertEqual(body["withheld"], ["b"])
        _, body = self.call(self.open_req(self.token(OWNER, ["Door.FullReader"]), cells))
        self.assertEqual(sorted(body["values"]), ["a", "b"])
        for bad in (self.token(ALICE, aud="api://other"), self.token(ALICE, azp="evil"),
                    self.token(ALICE, roles="Door.FullReader"), "x.y.z"):
            _, body = self.call(self.open_req(bad, cells))
            self.assertEqual(body.get("error"), "token_refused")
        # a session in place of a token is not accepted in Lambda mode
        _, body = self.call({**self.open_req(None, cells), **who(OWNER, ["Door.FullReader"])})
        self.assertFalse(body["ok"])


class FakeKms:
    """A KMS key: wraps under its own AES key, binding the context (as KMS does)."""

    def __init__(self):
        self.key = AESGCM(os.urandom(32))

    def _aad(self, kek, ctx):
        return (kek + json.dumps(dict(ctx), sort_keys=True)).encode()

    def encrypt(self, kek, plaintext, ctx):
        nonce = os.urandom(12)
        return b"KMS" + nonce + self.key.encrypt(nonce, plaintext, self._aad(kek, ctx))

    def decrypt(self, kek, wrapped, ctx):
        return self.key.decrypt(wrapped[3:15], wrapped[15:], self._aad(kek, ctx))

    def generate_data_key(self, kek, ctx):
        dek = os.urandom(32)
        return dek, self.encrypt(kek, dek, ctx)

    def reencrypt(self, src, wrapped, ctx, dest):
        return self.encrypt(dest, self.decrypt(src, wrapped, ctx), ctx)


class RewrapTests(unittest.TestCase):
    def test_interim_keys_move_under_kms_and_every_value_still_opens(self):
        from operating.record_door import rewrap
        with tempfile.TemporaryDirectory() as tmp:
            env = Env(Path(tmp))
            stored = [env.seal("t.notes", "text", f"r{i}", f"v{i}", person_label(ALICE))
                      for i in range(5)]
            kms = FakeKms()
            interim = providers.InterimKekProvider(Path(env.cfg["credentials_dir"]))
            routing = providers.ClassMonthContext(providers.RoutingProvider(interim, kms))
            got = rewrap.run(env.keys, routing, {DataClass.CONFIDENTIAL: "arn:k1",
                                                 DataClass.RESTRICTED: "arn:k2"})
            self.assertEqual(got["confidential"]["rewrapped"], len(list(env.keys.records())))
            self.assertTrue(all(r.kek_id == "arn:k1" for r in env.keys.records()))
            # the door now unwraps through KMS only: the interim key is not needed
            env.door.provider = providers.ClassMonthContext(providers.RoutingProvider(None, kms))
            cells = [env.cell(f"c{i}", "t.notes", "text", f"r{i}", person_label(ALICE), s)
                     for i, s in enumerate(stored)]
            # a key record naming a KEK the door is not configured for is never sent to KMS
            out = env.client.open(who(ALICE), cells, purpose="t")
            self.assertEqual({out[c.ref] for c in cells}, {Unreadable("foreign_key")})
            env.door.keks = frozenset({"arn:k1", "arn:k2"})
            out = env.client.open(who(ALICE), cells, purpose="t")
            self.assertEqual([out[f"c{i}"] for i in range(5)], [f"v{i}" for i in range(5)])
            self.assertEqual(rewrap.run(env.keys, routing, {DataClass.CONFIDENTIAL: "arn:k1"})
                             ["confidential"]["already_current"], len(list(env.keys.records())))


class SavedTilesSealedTests(unittest.TestCase):
    """The first store through the door: kept answers sealed at rest, opened per page."""

    def setUp(self):
        from operating.saved_tiles import TileStore
        self.tmp = tempfile.TemporaryDirectory()
        self.env = Env(Path(self.tmp.name))
        context.use_door(self.env.sealer, self.env.client)
        self.addCleanup(context.reset_door)
        self.store = TileStore(Path(self.tmp.name) / "api")

    def tearDown(self):
        self.tmp.cleanup()

    def pin(self, reader, oid, text):
        tile = self.store.add(reader, "late orders?", "home")
        with self.store._db() as conn:
            conn.execute("INSERT INTO answers (tile_id, reader, oid, question, status) VALUES "
                         "(?, ?, ?, ?, 'asking')", (tile["id"], reader, oid, "late orders?"))
        self.store.pin(reader, tile["id"], answer={"direct_answer": text}, marks=None,
                       door_mark=None, as_of=None)
        return tile["id"]

    def test_switch_on_seals_at_rest_and_opens_for_its_owner_only(self):
        with mock.patch.dict(os.environ, {sealed.SWITCH: "on"}):
            tid = self.pin("k-alice", ALICE, "3 late, PO 5598")
            raw = sqlite3.connect(self.store.path).execute(
                "SELECT answer FROM answers").fetchone()[0]
            self.assertTrue(raw.startswith(sealed.MARK))
            self.assertNotIn("5598", raw)
            with context.reading_as(who(ALICE)["session"] and who(ALICE)):
                self.assertEqual(self.store.answer("k-alice", tid)["answer"]["direct_answer"],
                                 "3 late, PO 5598")
            with context.reading_as(who(BOB)):
                self.assertEqual(self.store.answer("k-alice", tid)["answer"],
                                 {"sealed": True, "not_opened": "withheld"})
            self.assertEqual(self.store.pinned(None)[0]["answer"],
                             {"sealed": True, "not_opened": "no_reader"})
            # a fresh answer replacing it keeps the old one's words as ``before``, sealed
            with context.reading_as(who(ALICE)):
                with self.store._db() as conn:
                    conn.execute("UPDATE answers SET status = 'asking'")
                self.store.pin("k-alice", tid, answer={"direct_answer": "2 late"}, marks=None,
                               door_mark=None, as_of=None)
                got = self.store.answer("k-alice", tid)
            self.assertEqual(got["before"]["text"], "3 late, PO 5598")
            self.assertEqual(got["answer"]["direct_answer"], "2 late")

    def test_switch_off_is_byte_for_byte_today(self):
        tid = self.pin("k-alice", ALICE, "3 late")
        raw = sqlite3.connect(self.store.path).execute("SELECT answer FROM answers").fetchone()[0]
        self.assertEqual(json.loads(raw), {"direct_answer": "3 late"})
        self.assertEqual(self.store.answer("k-alice", tid)["answer"]["direct_answer"], "3 late")
        self.assertEqual(list(self.env.keys.records()), [])

    def test_unknown_switch_value_fails_closed(self):
        with mock.patch.dict(os.environ, {sealed.SWITCH: "maybe"}):
            with self.assertRaises(sealed.RecordSealConfigError):
                self.pin("k-alice", ALICE, "x")


class StoreBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = Env(Path(self.tmp.name))
        context.use_door(self.env.sealer, self.env.client)
        self.addCleanup(context.reset_door)
        self.addCleanup(self.tmp.cleanup)
        self.on = mock.patch.dict(os.environ, {sealed.SWITCH: "on"})
        self.on.start()
        self.addCleanup(self.on.stop)


class WorkLogSealedTests(StoreBase):
    """Ask history: question and answer sealed for the asker; the log's own SQL still reads
    its timing; word search runs on the opened text."""

    def setUp(self):
        super().setUp()
        from types import SimpleNamespace
        from operator_api import work_log as wl
        from operator_api.tests.test_work_log import Guard   # the real people exclusion
        guard = Guard()
        self.log = wl.WorkLog(None, guard=lambda: guard)
        self.reader = lambda oid: SimpleNamespace(   # noqa: E731
            key=f"employee:{oid}", display_name=oid, email="ana@plx.example",
            session=SimpleNamespace(canary=False, view_as=False))
        for oid, q, a in ((ALICE, "late orders?", "PO 5598 is 3 days late"),
                          (BOB, "stock of lavender", "120 kg on hand")):
            self.log.record(self.reader(oid), kind="ask", verb="asked", title=q,
                            thread=f"ask:c-{oid}", source="ask", source_id=f"a-{oid}",
                            detail={"question": q, "direct_answer": a, "answer_id": f"a-{oid}",
                                    "_review": {"stream_ms": 900, "steps": [1, 2]}})

    def test_stored_sealed_and_metrics_still_read_in_sql(self):
        rows = self.log._conn.execute("SELECT title, detail FROM event").fetchall()
        for title, detail in rows:
            self.assertTrue(title.startswith(sealed.MARK))
            self.assertNotIn("5598", detail)
            self.assertNotIn("lavender", detail)
        ms = self.log._conn.execute(
            "SELECT json_extract(detail, '$._review.stream_ms') FROM event").fetchall()
        self.assertEqual({m[0] for m in ms}, {900})

    def test_history_search_opens_for_its_owner_only(self):
        with context.reading_as(who(ALICE)):
            got = self.log.asks_matching(f"employee:{ALICE}", ["5598"])
            self.assertEqual([r["title"] for r in got], ["late orders?"])
            self.assertEqual(self.log.ask_detail(f"employee:{ALICE}", f"a-{ALICE}")
                             ["direct_answer"], "PO 5598 is 3 days late")
            chats = self.log.chats(f"employee:{ALICE}")
            self.assertEqual(chats[0]["question"], "late orders?")
            page, n = self.log.events(reader=f"employee:{ALICE}", q="5598")
            self.assertEqual((n, page[0]["title"]), (1, "late orders?"))
        with context.reading_as(who(BOB)):      # Bob searching everyone's (as if owner)
            got = self.log.asks_matching(None, [])
            mine = [r for r in got if r["reader"] == f"employee:{BOB}"]
            alices = [r for r in got if r["reader"] == f"employee:{ALICE}"]
            self.assertEqual(mine[0]["title"], "stock of lavender")
            self.assertEqual(alices[0]["title"], "")
            self.assertIn('"_not_opened": "withheld"', alices[0]["detail"])
            self.assertEqual(self.log.asks_matching(None, ["5598"]), [])
        with context.reading_as(who(OWNER, ["Door.FullReader"])):
            self.assertEqual(len(self.log.asks_matching(None, ["5598", "lavender"])), 2)


class NotebookSealedTests(StoreBase):
    def test_notes_and_versions_sealed_and_opened_for_staff(self):
        from operator_api.notebook import NotebookStore
        nb = NotebookStore(Path(self.tmp.name) / "nb")
        with context.reading_as(who(ALICE, ["Door.Staff"])):
            note = nb.add(text="Sage keeps only the outstanding amount", source="person",
                          author="employee:a", author_name="A")
            self.assertEqual(note["text"], "Sage keeps only the outstanding amount")
            nb.revise_fact(note["id"], text="Sage keeps the outstanding amount only",
                           evidence=[], by="employee:a", by_name="A", why="reworded")
            self.assertEqual([v["text"] for v in nb.versions(note["id"])],
                             ["Sage keeps only the outstanding amount"])
            self.assertEqual(nb.all()[0]["text"], "Sage keeps the outstanding amount only")
        raw = nb._conn.execute("SELECT text FROM note").fetchone()[0]
        self.assertTrue(raw.startswith(sealed.MARK))
        self.assertTrue(nb._conn.execute("SELECT text FROM note_version").fetchone()[0]
                        .startswith(sealed.MARK))
        with context.reading_as(who("oid-guest")):          # no staff role
            got = nb.all()[0]
            self.assertEqual((got["text"], got["not_opened"]), ("", "withheld"))


class IndexKeyTests(StoreBase):
    def test_only_the_search_job_opens_the_index_key(self):
        from operating.crypto.envelope import Envelope, Field
        from operating.crypto.keys import KeyRing, MemoryKeyStore
        from operating.record_door import index_keys
        from operating.record_door.client import DoorClient, InProcess
        idx = Path(self.tmp.name) / "index"
        idx.mkdir()
        store = MemoryKeyStore()
        ring = index_keys.door_keyring(idx, DataClass.COMMS, store, self.env.cfg)
        field = Field(DataClass.COMMS, "t", "c", "s")
        blob = Envelope(ring).seal(field, "r1", b"index bytes", "build1")
        rec = next(iter(store.records()))
        self.assertTrue(rec.wrapped.decode().startswith(sealed.MARK))
        # a fresh process (empty cache) opens it as the job
        ring.cache.clear()
        self.assertEqual(Envelope(ring).open(field, "r1", blob), b"index bytes")
        # a person, even a full reader, gets nothing
        keys = local.KeyTable(idx / "door-keys.sqlite")
        person = DoorClient(InProcess(self.env.door, "local:api"), keys)
        cell = Cell("k", index_keys.INDEX_TABLE, index_keys.COLUMN, rec.context["plx:dek"],
                    index_keys.JOB_LABEL, sealed.blob_of(rec.wrapped.decode()))
        self.assertIs(person.open(who(OWNER, ["Door.FullReader"]), [cell], purpose="t")["k"],
                      WITHHELD)


class ApiReaderTests(StoreBase):
    """The API names the door's reader per request (review 12-15: ``reading_as`` had no
    caller, so with the switch on every sealed value would read as ``no_reader``)."""

    def test_door_identity_from_the_verified_session(self):
        from types import SimpleNamespace as NS
        emp = NS(principal="employee:oid-x")
        self.assertEqual(context.door_identity(NS(subject_oid="oid-x", employee=emp, access=None,
                                                  email="x@p.com"))["session"]["roles"],
                         ["Door.Staff"])
        self.assertIn("Door.FullReader", context.door_identity(
            NS(subject_oid=None, employee=emp, access="full", email=""))["session"]["roles"])
        for session in (None, NS(employee=None, subject_oid="oid-x"),
                        NS(employee=emp, subject_oid="oid-x", service="canary"),
                        NS(employee=emp, subject_oid="oid-x", view_as=True)):
            self.assertIsNone(context.door_identity(session))

    def test_a_sealed_note_opens_over_http_for_the_signed_in_reader(self):
        from operator_api import feedback as fb, notebook as nb
        from operator_api.mock import MockBackend
        from operator_api.tests.test_feedback import Grants, Guard, client_for
        from operator_api.tests.test_notebook import classes
        tmp = Path(self.tmp.name)
        for p in (mock.patch.dict(os.environ, {"PLX_FEEDBACK_DIR": str(tmp / "fb"),
                                               "PLX_FEEDBACK_ADMINS": "staff:owner"}),
                  mock.patch.object(fb, "exclusion", lambda: Guard())):
            p.start()
            self.addCleanup(p.stop)
        backend = MockBackend()
        backend.held_markings = Grants({})
        backend.feedback_store = fb.FeedbackStore(tmp / "fb")
        backend.notebook_executor = classes()
        backend.notebook_store = nb.NotebookStore(tmp / "nb")
        with context.reading_as(who(ALICE, ["Door.Staff"])):
            backend.notebook_store.add(text="Sage keeps only the outstanding amount",
                                       source="person", author="staff:ana", author_name="Ana")
        self.assertTrue(backend.notebook_store._conn.execute("SELECT text FROM note")
                        .fetchone()[0].startswith(sealed.MARK))
        ids = {"staff:ben": {"session": {"oid": "oid-ben", "roles": ["Door.Staff"]}}}
        with mock.patch.object(context, "door_identity",
                               lambda s: ids.get(next(iter(s.principals)))):
            ben = client_for(backend, "staff:ben").get("/api/notebook")
            self.assertEqual(ben.status_code, 200, ben.text)
            self.assertEqual([n["text"] for n in ben.json()["notes"]],
                             ["Sage keeps only the outstanding amount"])
            ana = client_for(backend, "staff:ana").get("/api/notebook").json()["notes"]
            self.assertEqual([(n["text"], n["not_opened"]) for n in ana], [("", "no_reader")])


class BackupTests(unittest.TestCase):
    """Sealed data stays recoverable (review 12-15): the key table and the door's state are in
    the backup's state set (the restore test integrity-checks every SQLite store it
    restores), and the interim KEKs sit under a config root the backup puts in its ENCRYPTED
    secrets archive (never on the plain allowlist)."""

    def test_door_files_are_backed_up_and_its_keys_encrypted(self):
        import importlib.util
        path = Path(__file__).resolve().parents[2] / "deploy" / "backup" / "plx_backup.py"
        spec = importlib.util.spec_from_file_location("plx_backup_t", path)
        try:
            bk = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(bk)
        except ModuleNotFoundError as error:   # psycopg absent on a bare runner
            self.skipTest(f"backup module needs {error.name}")
        state_root = "/data/plx-state/"
        for wanted in (local.KEY_TABLE, local.STATE_DIR + "/state.sqlite",
                       local.STATE_DIR + "/audit.jsonl"):
            self.assertTrue(wanted.startswith(state_root))
            self.assertIn(wanted[len(state_root):], bk.OPTIONAL_STATE_FILES)
        self.assertIn("notebook/notebook.sqlite", bk.OPTIONAL_STATE_FILES)
        roots = [Path(p).expanduser() for p in bk.CONFIG_PATHS]
        creds = Path(local.CREDENTIALS_DIR)
        self.assertTrue(any(creds.is_relative_to(r) for r in roots if "*" not in str(r)))
        for name in ("kek-K1", "kek-K2", "capture-x25519"):
            self.assertFalse(bk._restore_needed(creds / name))   # never on the plain list


class SenderPinTests(unittest.TestCase):
    """The AWS sender reaches the exact names of deploy/aws/org/names.json only (review
    12-15): the JWKS bucket and object, the door's tables, its function URL."""

    def setUp(self):
        self.names = mock.patch.object(kms_sender, "_NAMES", {
            "jwks_bucket_prefix": "plx-door-jwks-", "jwks_object": "entra-jwks.json",
            "state_table": "plx-door-state", "cutoff_table": "plx-cutoff-state",
            "door_function_url": "https://" + "a" * 32 + ".lambda-url.us-east-1.on.aws/"})
        self.names.start()
        self.addCleanup(self.names.stop)

    def test_new_aws_urls_are_pinned_to_the_names(self):
        ok = kms_sender.allowed
        self.assertTrue(ok("POST", "https://dynamodb.us-east-1.amazonaws.com/"))
        self.assertFalse(ok("GET", "https://dynamodb.us-east-1.amazonaws.com/"))
        good = "https://s3.us-east-1.amazonaws.com/plx-door-jwks-123456789012/entra-jwks.json"
        self.assertTrue(ok("GET", good) and ok("PUT", good))
        for bad in ("https://s3.us-east-1.amazonaws.com/other-bucket/entra-jwks.json",
                    "https://s3.us-east-1.amazonaws.com/plx-door-jwks-123456789012/x.json",
                    "https://s3.us-east-1.amazonaws.com/plx-door-jwks-12/entra-jwks.json",
                    "https://s3.evil.com/plx-door-jwks-123456789012/entra-jwks.json"):
            self.assertFalse(ok("GET", bad), bad)
        url = "https://" + "a" * 32 + ".lambda-url.us-east-1.on.aws/"
        self.assertTrue(ok("POST", url))
        self.assertFalse(ok("POST", "https://" + "b" * 32 + ".lambda-url.us-east-1.on.aws/"))
        with mock.patch.object(kms_sender, "_NAMES", {}):   # unset or unreadable: nothing
            self.assertFalse(ok("POST", url))
            self.assertFalse(ok("GET", good))

    def test_dynamodb_only_the_door_tables(self):
        dyn = "https://dynamodb.us-east-1.amazonaws.com/"
        target = {"x-amz-target": "DynamoDB_20120810.GetItem"}
        for body in (b'{"TableName": "orders"}', b'not json',
                     json.dumps({"TransactItems": [{"Update": {"TableName": "plx-door-state"}},
                                                   {"Update": {"TableName": "x"}}]}).encode()):
            with self.assertRaises(kms_sender.SenderRefused):
                kms_sender.send_aws("POST", dyn, target, body, 1)
        with self.assertRaises(kms_sender.SenderRefused):
            kms_sender.send_aws("POST", dyn, {"x-amz-target": "DynamoDB_20120810.DeleteTable"},
                                b'{"TableName": "plx-door-state"}', 1)


class PolicyTests(unittest.TestCase):
    def test_no_job_opens_restricted_and_bad_files_refuse(self):
        from operating.record_door.policy import PolicyError
        with self.assertRaises(PolicyError):
            Policy.from_json(policy_doc(jobs={"x": {"name": "j", "classes": ["restricted"]}}))
        with self.assertRaises(PolicyError):
            Policy.from_json({"columns": [{"table": "t", "column": "c", "class": "nope"}]})
        p = Policy.from_json(policy_doc())
        self.assertFalse(p.person_may_open("", frozenset({"Door.FullReader"}),
                                           person_label(ALICE)))
        self.assertFalse(p.person_may_open(ALICE, frozenset(), AccessLabel(None, "h")))
        self.assertFalse(p.person_may_open(ALICE, frozenset(), AccessLabel(None, "person:")))
        self.assertEqual(Normals.load().people["default"].per_window["10m"] > 0, True)
        self.assertIsInstance(Budgets, type)


if __name__ == "__main__":
    unittest.main()
