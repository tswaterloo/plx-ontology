"""The AWS layout as code (security plan v4, part C): the policies pasted in Vince's steps and
the templates we deploy hold the plan's rules, and the two Security Tooling functions decide
and write what they should. Evidence: isolated-fixture (rendered JSON, fake senders)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
ORG = ROOT / "deploy" / "aws" / "org"
sys.path.insert(0, str(ORG))
import build_checklist  # noqa: E402
import policies  # noqa: E402,F401
import templates  # noqa: E402

CC = "AWSReservedSSO_PLX-CryptoChange_"


def policy(name: str) -> dict:
    return json.loads((ORG / "policies" / name).read_text())


def statements(doc: dict, sid: str) -> dict:
    return next(s for s in doc["Statement"] if s["Sid"] == sid)


class PolicyTests(unittest.TestCase):
    def test_every_policy_fits_and_the_checklist_is_current(self):
        rendered = build_checklist.render()
        self.assertNotIn("{{", rendered)
        self.assertEqual(rendered, (ORG / "VINCE-AWS-STEPS.md").read_text(),
                         "run deploy/aws/org/build_checklist.py")
        for path in (ORG / "policies").glob("*.json"):
            compact = json.dumps(json.loads(path.read_text()), separators=(",", ":"))
            self.assertLessEqual(len(compact), build_checklist.size_limit(path.name), path.name)

    def test_key_and_logging_changes_only_by_crypto_change(self):
        lock = policy("scp-plx-crypto-lock.json")
        keys = statements(lock, "KeyChangesOnlyByCryptoChange")
        self.assertEqual(keys["Effect"], "Deny")
        for action in ("kms:PutKeyPolicy", "kms:CreateGrant", "kms:ScheduleKeyDeletion"):
            self.assertIn(action, keys["Action"])
        self.assertTrue(all(CC in a for a in keys["Condition"]["ArnNotLike"]["aws:PrincipalArn"]))
        code = statements(lock, "DoorCodeOnlyByCryptoChange")
        for action in ("lambda:UpdateFunctionCode", "lambda:UpdateFunctionConfiguration",
                       "lambda:DeleteFunctionCodeSigningConfig", "lambda:AddPermission"):
            self.assertIn(action, code["Action"])
        base = policy("scp-plx-baseline.json")
        for action in ("cloudtrail:StopLogging", "cloudtrail:DeleteTrail",
                       "guardduty:DeleteDetector"):
            self.assertIn(action, statements(base, "NoLoggingChanges")["Action"])
        self.assertIn("iam:CreateAccessKey", statements(base, "NoIamUsersOrAccessKeys")["Action"])

    def test_only_the_door_decrypts_and_writers_only_generate(self):
        rcp = statements(policy("rcp-plx-crypto-keys.json"), "DecryptOnlyByTheDoor")
        self.assertEqual(rcp["Effect"], "Deny")
        self.assertIn("kms:Decrypt", rcp["Action"])
        roles = rcp["Condition"]["ArnNotLike"]["aws:PrincipalArn"]
        self.assertEqual(sorted(r.rsplit("/", 1)[1] for r in roles),
                         ["plx-door-restricted", "plx-record-door"])
        for name in ("kms-k1-policy.json", "kms-k2-policy.json"):
            doc = policy(name)
            allows = [s for s in doc["Statement"] if s["Effect"] == "Allow"]
            decrypt = [s for s in allows if "kms:Decrypt" in json.dumps(s["Action"])]
            self.assertEqual(len(decrypt), 1, name)
            admin = statements(doc, "KeyAdministrationNeverUse")
            self.assertFalse({"kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey"} &
                             set(admin["Action"]))
            writers = statements(doc, "WritersGenerateOnly")
            self.assertNotIn("kms:Decrypt", writers["Action"])
        k2 = statements(policy("kms-k2-policy.json"), "DecryptOnlyUnderAGrant")
        self.assertEqual(k2["Condition"]["Null"]["aws:PrincipalTag/grant_id"], "false")
        self.assertTrue(k2["Principal"]["AWS"][0].endswith("role/plx-door-restricted"))


class NamesTests(unittest.TestCase):
    """Role, account and resource names live in names.json only (coordinator 12-14: the
    Workbench server keeps its own role; nothing hard-codes it twice)."""

    def test_the_server_role_is_written_only_in_names_json(self):
        names = json.loads((ORG / "names.json").read_text())
        role = names["workbench_role"]
        sources = [p for p in list(ORG.glob("*.py")) + list(ORG.glob("*.template.md"))
                   + list((ROOT / "operating" / "record_door").glob("*.py"))
                   + list((ROOT / "operating" / "record_door").glob("*.json"))]
        for path in sources:
            self.assertNotIn(role, path.read_text(), path)
            self.assertNotIn(names["prod_app_account"], path.read_text(), path)
        # and every generated place that needs it has it
        self.assertIn(role, json.dumps(policy("kms-k1-policy.json")))
        self.assertIn(role, json.dumps(policy("kms-k2-policy.json")))
        self.assertIn(role, json.dumps(templates.crypto_door()["Parameters"]["ApiRoleArn"]))
        self.assertIn("the Workbench server's current IAM role", build_checklist.render())
        self.assertEqual(role, "<SERVER_ROLE>")
        self.assertNotIn("plx-workbench-api", build_checklist.render())

    def test_resolve_uses_env_and_refuses_when_unresolvable(self):
        import os, server_role
        from unittest import mock
        with mock.patch.dict(os.environ, {"PLX_SERVER_ROLE": "some-role"}):
            self.assertEqual(server_role.resolve(), "some-role")
        env = {k: v for k, v in os.environ.items() if k != "PLX_SERVER_ROLE"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("urllib.request.urlopen", side_effect=OSError("no imds")):
            with self.assertRaises(SystemExit):
                server_role.resolve()

    def test_resolved_render_has_no_placeholder_and_refuses_in_repo_dirs(self):
        import os, subprocess, tempfile
        from unittest import mock
        with mock.patch.dict(os.environ, {"PLX_SERVER_ROLE_RESOLVED": "real-role"}):
            text = build_checklist.render()
        self.assertNotIn("<SERVER_ROLE>", text)
        self.assertIn("real-role", text)
        env = {**os.environ, "PLX_SERVER_ROLE": "real-role"}
        for tool, extra in (("policies.py", ["--resolve", str(ORG / "policies")]),
                            ("templates.py", ["--resolve", str(ORG / "out")]),
                            ("build_checklist.py", ["--resolve", "--out", str(ORG / "x.md")])):
            r = subprocess.run(["python3", str(ORG / tool), *extra], env=env, capture_output=True)
            self.assertNotEqual(r.returncode, 0, tool)
        with tempfile.TemporaryDirectory() as d:
            keep = Path(d, "keep.json"); keep.write_text("{}")
            subprocess.run(["python3", str(ORG / "policies.py"), "--resolve", d], env=env, check=True)
            self.assertTrue(keep.exists())
            self.assertNotIn("<SERVER_ROLE>", Path(d, "kms-k1-policy.json").read_text())

    def test_policies_are_current(self):
        import policies
        for name, doc in policies.documents().items():
            self.assertEqual(policy(name), doc, "run deploy/aws/org/policies.py")


class TemplateTests(unittest.TestCase):
    def test_rendered_templates_are_current(self):
        for name, make in templates.TEMPLATES.items():
            self.assertEqual(json.loads((ORG / "out" / name).read_text()), make(),
                             "run deploy/aws/org/templates.py")

    def test_door_is_signed_iam_only_one_caller_no_internet(self):
        r = templates.crypto_door()["Resources"]
        fn = r["Door"]["Properties"]
        self.assertIn("CodeSigningConfigArn", fn)
        self.assertIn("VpcConfig", fn)
        self.assertTrue(fn["Role"]["Fn::Sub"].endswith("role/plx-record-door"))
        self.assertEqual(r["DoorUrl"]["Properties"]["AuthType"], "AWS_IAM")
        perms = [v["Properties"] for v in r.values() if v["Type"] == "AWS::Lambda::Permission"]
        self.assertEqual([p["Principal"] for p in perms], [{"Ref": "ApiRoleArn"}])
        self.assertEqual(r["DoorLive"]["Properties"]["ProvisionedConcurrencyConfig"]
                         ["ProvisionedConcurrentExecutions"], 2)
        self.assertEqual(r["DoorLogs"]["Properties"]["RetentionInDays"], 365)

    def test_role_names_match_the_policies(self):
        st = templates.security_tooling()["Resources"]
        self.assertEqual(st["CutoffRole"]["Properties"]["RoleName"], "plx-key-cutoff")
        lock = json.dumps(policy("scp-plx-crypto-lock.json"))
        self.assertIn("role/plx-key-cutoff", lock)
        m = templates.m365_pickup()["Resources"]
        self.assertEqual(m["PickupRole"]["Properties"]["RoleName"], "plx-mail-pickup")
        self.assertIn("role/plx-mail-pickup", json.dumps(policy("kms-k1-policy.json")))
        self.assertEqual(m["DailySweep"]["Properties"]["State"], "DISABLED")
        actions = json.dumps(m["PickupRole"]["Properties"]["Policies"])
        self.assertNotIn("kms:Decrypt", actions)


class CutoffTests(unittest.TestCase):
    CFG = {"keys": ["arn:k1"], "door_roles": ["arn:aws:iam::1:role/plx-record-door"],
           "burst_normal": "3"}

    def event(self, name, who, key="arn:k1"):
        return {"detail": {"eventName": name, "resources": [{"ARN": key}],
                           "userIdentity": {"sessionContext": {"sessionIssuer": {"arn": who}}}}}

    def test_disables_on_foreign_decrypt_guarded_call_and_burst(self):
        from operating.record_door import cutoff
        door = "arn:aws:iam::1:role/plx-record-door"
        cases = [(self.event("Decrypt", door), 1, "none"),
                 (self.event("Decrypt", "arn:aws:iam::1:role/admin"), 1, "disable"),
                 (self.event("PutKeyPolicy", "arn:aws:iam::1:role/admin"), None, "disable"),
                 (self.event("PutKeyPolicy", f"arn:aws:iam::1:role/aws-reserved/sso/{CC}x"),
                  None, "none"),
                 (self.event("Decrypt", door), 31, "disable"),
                 (self.event("Decrypt", "arn:aws:iam::1:role/admin", key="arn:other"), 1,
                  "none")]
        for event, count, want in cases:
            disabled = []
            got = cutoff.handler(event, cfg=self.CFG, counter=lambda c=count: c or 0,
                                 disable=disabled.append)
            self.assertEqual(got["action"], want, event)
            self.assertEqual(disabled, ["arn:k1"] if want == "disable" else [])
        unarmed = cutoff.decide(self.event("Decrypt", door), {**self.CFG, "burst_normal": ""},
                                10 ** 6)
        self.assertEqual((unarmed["action"], unarmed["burst"]), ("none", "unarmed"))


class JwksCopyTests(unittest.TestCase):
    def test_copies_a_checked_document_and_refuses_anything_else(self):
        from operating.crypto.kms import Credentials
        from operating.record_door import jwks_copy

        class Creds:
            def credentials(self):
                return Credentials("AK", "SK", "T")
        env = {"PLX_TENANT_ID": "dc28356c-e440-4a9e-b8e6-e40967bfee06",
               "PLX_JWKS_BUCKET": "plx-door-jwks-123456789012", "AWS_REGION": "us-east-1"}
        good = {"keys": [{"kty": "RSA", "use": "sig", "kid": "k1", "n": "AQAB", "e": "AQAB"},
                         {"kty": "EC", "kid": "x"}]}
        calls = []

        def sender(doc):
            def send(method, url, headers, body, timeout):
                from operating.crypto.kms_sender import allowed
                self.assertTrue(allowed(method, url), url)
                calls.append((method, url, body))
                return (200, json.dumps(doc).encode()) if method == "GET" else (200, b"")
            return send
        got = jwks_copy.handler(env=env, sender=sender(good), credentials=Creds())
        self.assertEqual(got["kids"], ["k1"])
        self.assertEqual(json.loads(calls[-1][2]), {"keys": [good["keys"][0]]})
        calls.clear()
        for bad in ({"keys": []}, {"nope": 1}, [1]):
            with self.assertRaises(ValueError):
                jwks_copy.handler(env=env, sender=sender(bad), credentials=Creds())
            self.assertEqual([c[0] for c in calls], ["GET"])   # nothing written
            calls.clear()


if __name__ == "__main__":
    unittest.main()
