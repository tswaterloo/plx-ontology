"""Secrets to AWS Secrets Manager behind a switch (deploy/aws_secrets/plx_secrets.py): with the
switch off nothing changes (rendered files removed); on, each unit's file is rendered from its
secret with exactly the mapped names; anything unexpected fails without a value in the error;
the one AWS sender sends Secrets Manager only GetSecretValue."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest import mock

from operating.crypto import kms_sender
from operating.crypto.kms import Credentials

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("plx_secrets", ROOT / "deploy" / "aws_secrets" / "plx_secrets.py")
plx_secrets = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plx_secrets)
SECRET_VALUE = 'v@lue "with" quotes\\and slash'


class Creds:
    def credentials(self):
        return Credentials("ASIATEST", "not-real", "tok", 4102444800.0)


class SecretsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="plx-secrets-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.entries = plx_secrets.load_map()

    def test_the_map_is_consistent(self):
        grouped = plx_secrets.grouped(self.entries)
        self.assertIn("plx/sign-in-signing-key", grouped)
        self.assertTrue({"AZURE_CLIENT_SECRET", "MICROSOFT_GRAPH_CLIENT_SECRET"} <= set(grouped["plx/microsoft"]))
        self.assertEqual(grouped["plx/business-central"], ["BC_CLIENT_SECRET"])
        renders = [e["render"] for e in self.entries]
        self.assertEqual(len(renders), len(set(renders)))
        self.assertFalse(any("=" in line for line in plx_secrets.upload_plan(self.entries)
                             if not line.startswith("#") and "file:///dev/stdin" not in line))

    def test_switch_defaults_off_and_fails_closed(self):
        conf = self.tmp / "secrets-source.conf"
        uid = os.getuid()
        self.assertEqual(plx_secrets.source(conf, owner_uid=uid), "file")
        conf.write_text("PLX_SECRETS_SOURCE=aws\n")
        conf.chmod(0o600)
        self.assertEqual(plx_secrets.source(conf, owner_uid=uid), "aws")
        for bad in ("PLX_SECRETS_SOURCE=vault\n", "PLX_SECRETS_SOURCE=AWS\n"):
            conf.write_text(bad)
            with self.assertRaises(plx_secrets.SecretsError):
                plx_secrets.source(conf, owner_uid=uid)
        conf.write_text("PLX_SECRETS_SOURCE=aws\n")
        conf.chmod(0o666)
        with self.assertRaises(plx_secrets.SecretsError):     # writable by others
            plx_secrets.source(conf, owner_uid=uid)
        conf.chmod(0o600)
        with self.assertRaises(plx_secrets.SecretsError):     # not root's
            plx_secrets.source(conf, owner_uid=uid + 1)

    def test_render_on_writes_exact_names_off_removes(self):
        out = self.tmp / "run"
        values = {s: {n: SECRET_VALUE for n in names} for s, names in plx_secrets.grouped(self.entries).items()}
        done = plx_secrets.render(self.entries, "aws", values.__getitem__, out, chown=False)
        self.assertEqual(sorted(done["written"]), sorted(e["render"] for e in self.entries))
        body = (out / "microsoft.env").read_text()
        self.assertIn('AZURE_CLIENT_SECRET="v@lue \\"with\\" quotes\\\\and slash"\n', body)
        self.assertNotIn("BC_CLIENT_SECRET", body)
        self.assertEqual((out / "microsoft.env").stat().st_mode & 0o777, 0o640)
        # a secret holding a name the map does not list, or lacking one: refused, value unnamed
        bad = dict(values)
        bad["plx/business-central"] = {"BC_CLIENT_SECRET": "x", "EXTRA": SECRET_VALUE}
        with self.assertRaises(plx_secrets.SecretsError) as caught:
            plx_secrets.render(self.entries, "aws", bad.__getitem__, self.tmp / "run2", chown=False)
        self.assertNotIn(SECRET_VALUE, str(caught.exception))
        self.assertEqual(plx_secrets.render(self.entries, "file", lambda s: {}, out)["removed"],
                         len(self.entries))
        self.assertEqual(list(out.iterdir()), [])

    def test_get_secret_value_through_the_one_sender(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                seen.append((self.headers.get("x-amz-target"), "Authorization" in self.headers,
                             body["SecretId"]))
                if body["SecretId"] == "plx/missing":
                    reply, code = {"__type": "ResourceNotFoundException"}, 400
                else:
                    reply, code = {"SecretString": json.dumps({"BC_CLIENT_SECRET": SECRET_VALUE})}, 200
                data = json.dumps(reply).encode()
                self.send_response(code)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        with mock.patch.dict(os.environ, {"PLX_CRYPTO_FAKE_AWS": "1"}):
            client = plx_secrets.AwsSecrets("us-east-1", credentials=Creds(),
                                            endpoint=f"http://127.0.0.1:{server.server_address[1]}/")
            self.assertEqual(client.get("plx/business-central"), {"BC_CLIENT_SECRET": SECRET_VALUE})
            with self.assertRaises(plx_secrets.SecretsError) as caught:
                client.get("plx/missing")
        self.assertIn("ResourceNotFoundException", str(caught.exception))
        self.assertEqual(seen[0], ("secretsmanager.GetSecretValue", True, "plx/business-central"))

    def test_sender_allows_secrets_manager_reads_only(self):
        url = "https://secretsmanager.us-east-1.amazonaws.com/"
        self.assertTrue(kms_sender.allowed("POST", url))
        for method, bad in (("GET", url), ("POST", "https://secretsmanager.us-east-1.amazonaws.com/x"),
                            ("POST", "https://secretsmanager.evil.com/"),
                            ("POST", "https://secretsmanager.us-east-1.amazonaws.com.evil.com/")):
            self.assertFalse(kms_sender.allowed(method, bad), (method, bad))
        with self.assertRaises(kms_sender.SenderRefused):
            kms_sender.send_aws("POST", url, {"x-amz-target": "secretsmanager.PutSecretValue"}, b"{}", 1)


if __name__ == "__main__":
    unittest.main()
