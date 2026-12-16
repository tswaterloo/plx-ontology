"""The at-rest coverage manifest (operating/crypto/coverage.py + coverage.json).

Ratchet (no database): every schema-qualified CREATE TABLE / ADD COLUMN of a content column in
the repository has a manifest decision, so a new column of comms text cannot be added without
one (shown firing on a planted migration and builder); the vault's identity columns are
tokenise entries; the places the 12-01 design review named (H1, M1, M2) never read as kept
plaintext; unknown manifest input fails closed; the conversion tool's specs come from the
manifest.

Live check (real Postgres): plaintext where the manifest says sealed or tokenised, a derived
copy still present, a content column the manifest does not know, a converted column holding a
non-envelope, an index over a plaintext column and a setting that differs are each findings
(exit 1); the treated state is clean (exit 0); a check that cannot run exits 2, never 0; every
planted row is counted at N=1/10/60 with --full."""
from __future__ import annotations

import base64
import contextlib
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import tempfile
import unittest
from unittest import mock
import zlib

from operating.crypto import DataClass, Envelope, Field, KeyRing, MemoryKeyStore, coverage, identity
from operating.crypto import plaintext_meter
from operating.crypto.local import LocalDevProvider
from operating.tests import pg_testdb

try:
    import psycopg
    from operating.crypto import convert
except ImportError:  # pragma: no cover
    psycopg = None


def _token() -> str:
    return "tk_" + "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz234567") for _ in range(26))


class ManifestRatchetTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.manifest = coverage.load()

    def test_every_repo_ddl_content_column_has_a_decision(self):
        self.assertEqual(coverage.unclassified_static(self.manifest), [])

    def test_a_new_comms_column_or_table_without_an_entry_fails_the_ratchet(self):
        root = Path(tempfile.mkdtemp(prefix="plx-cov-"))
        self.addCleanup(shutil.rmtree, root)
        (root / "operating" / "pg" / "migrations").mkdir(parents=True)
        (root / "operating" / "pg" / "migrations" / "9999_new.sql").write_text(
            "ALTER TABLE biz.emails ADD COLUMN body_html text, ADD COLUMN n_parts int;\n"
            "ALTER TABLE biz.emails ADD COLUMN IF NOT EXISTS said text;\n")
        (root / "operating" / "chat_dump.py").write_text(
            'DDL = ("CREATE TABLE IF NOT EXISTS biz.chat_dump (id bigint PRIMARY KEY, "\n'
            '       "said text NOT NULL, n int)")\n'
            'OTHER = f"CREATE TABLE assist.matters (matter_id text PRIMARY KEY, title text, x {1})"\n')
        found = coverage.unclassified_static(self.manifest, root)
        self.assertEqual(found, ["biz.chat_dump (table, operating/chat_dump.py)",
                                 "biz.emails.body_html (operating/pg/migrations/9999_new.sql)"])

    def test_identity_columns_are_tokenise_entries_of_the_same_kind(self):
        for col in identity.COLUMNS:
            entry = self.manifest.decision(col.table, col.column)
            self.assertIsNotNone(entry, col)
            self.assertEqual(entry.treatment, "tokenise", col)
            self.assertIn(col.kind, entry.kind.split("/"))

    def test_the_reviews_named_places_are_never_kept_plaintext(self):
        named = {
            ("biz.emails", "subject"): "seal", ("biz.emails", "said"): "seal",
            ("biz.teams_messages", "said"): "seal", ("biz.emails", "words"): "drop_rebuild_sealed",
            ("ontology.chunk_words", None): "drop_rebuild_sealed",
            ("biz.comm_text", None): "drop_rebuild_sealed",
            ("ontology.text_chunks", "body"): "seal", ("ontology.value_cells", "value"): "seal",
            ("biz.records", "fields"): "seal", ("biz.records", "label"): "seal",
            ("assist.readings", "quote"): "seal", ("assist.matters", "detail"): "seal",
            ("assist.precedents", "situation"): "seal", ("assist.actions", "fields"): "seal",
            ("ontology.link_texts", "text"): "seal",
            ("ontology.link_rows", "evidence_handles"): "tokenise",
            ("search.chunks", "body"): "seal", ("search.chunks", "embedding"): "drop_rebuild_sealed",
            ("search.query_log", "question"): "seal", ("memory.item", "text"): "seal",
            ("biz.alerts", "why"): "seal", ("biz.emails", "audience_keys"): "tokenise",
            ("biz.emails", "sender_domain"): "tokenise", ("biz.emails", "mailbox"): "tokenise",
            ("biz.emails", "message_id"): "blind_index", ("ontology.objects", "native_key"): "blind_index",
        }
        for (table, col), want in named.items():
            entry = self.manifest.decision(table, col or "any")
            self.assertIsNotNone(entry, (table, col))
            self.assertEqual(entry.treatment, want, (table, col))
        settings = {s["name"]: s for s in self.manifest.settings()}
        self.assertEqual(settings["log_min_duration_statement"]["expect"], "-1")
        self.assertEqual(settings["log_parameter_max_length"]["expect"], "0")
        self.assertEqual(settings["temp_tablespaces"]["treatment"], "seal")
        self.assertEqual(self.manifest.raw["databases"]["oldmail"]["treatment"], "drop_rebuild_sealed")
        paths = {f["path"] for f in self.manifest.raw["files"]}
        self.assertTrue({"~/oldmail-store", "/data/plx-state/mail-capture/capture.db"} <= paths)

    def test_the_mail_layout_why_is_kept_only_while_the_model_sees_counts_alone(self):
        """biz.mail_layout_images.why is kept plaintext because the model that writes it is shown
        only a picture's type, size and counts (operating/mail_layout.py line_of): a planted
        subject, name or file name on the row never reaches the model's input. Adding any field
        to what the model reads fails here, so the manifest decision is looked at again."""
        from operating import mail_layout
        self.assertEqual(self.manifest.decision("biz.mail_layout_images", "why").treatment,
                         "keep_plaintext")
        row = {c: None for c in mail_layout._COLS}
        row.update(sha256="ab" * 32, content_type="image/png", bytes=4100, width=120, height=40,
                   inline_copies=9, messages=8, conversations=3, mailboxes=2, senders=1,
                   subject="PLANTED-SUBJECT", name="PLANTED-NAME.png", sender="planted@x.test",
                   body="PLANTED-BODY")
        shown = json.loads(mail_layout.line_of(1, row))
        self.assertEqual(set(shown), {"n", "type", "bytes", "width", "height", "copies",
                                      "messages", "senders", "mailboxes", "conversations",
                                      "first", "last"})
        self.assertNotIn("PLANTED", json.dumps(shown))
        self.assertNotIn("ab" * 32, json.dumps(shown))
        # the row hash is the one trace of a sealed view value left beside it: keyed, never kept
        self.assertEqual(self.manifest.decision("biz.row_hashes", "row_hash").treatment,
                         "blind_index")

    def test_unknown_manifest_input_fails_closed(self):
        base = {"reasons": {"ids": "ids"}, "databases": {"plx": {}}, "tables": {}}
        bad = [
            {"biz.x": {"seal": {"a": {}}, "colour": 1}},                    # unknown field
            {"biz.x": {"keep": {"nope": ["a"]}}},                          # unknown reason
            {"biz.x": {"tokenise": {"a": {}}}},                            # no kind, not in identity
            {"biz.x": {"tokenise": {"a": {"kind": "email", "by": "x", "shape": "json"}}}},  # json w/o keys
            {"biz.x": {"seal": {"a": {"class": "search"}}}},               # not a column class
            {"biz.x": {"drop": {"a": ""}}},                                 # drop without where
            {"biz.x": {"seal": {"a": {}}, "keep": {"ids": ["a"]}}},         # listed twice
            {"biz.x": {"db": "elsewhere", "keep": {"ids": ["a"]}}},         # unknown database
            {"biz.x": {"same_as": "biz.y"}},                                # same_as unknown table
            {"Biz.X": {"keep": {}}},                                        # bad name
            {"biz.x": {"via": "convert", "convert": {"scope": "a"}, "seal": {"a": {}}}},  # no key
        ]
        for tables in bad:
            with self.subTest(tables=tables):
                path = Path(tempfile.mkdtemp()) / "m.json"
                self.addCleanup(shutil.rmtree, path.parent)
                path.write_text(json.dumps({**base, "tables": tables}))
                with self.assertRaises(coverage.CoverageError):
                    coverage.load(path)

    def test_conversion_specs_come_from_the_manifest(self):
        spec = self.manifest.convert_spec("search.chunks")
        self.assertEqual([c["source"] for c in spec["columns"]], ["title", "header", "body"])
        self.assertEqual(sorted(spec["drop_columns"]), ["embedding", "tsv"])
        self.assertTrue(all(c["drop_source"] and c["class"] == "comms" for c in spec["columns"]))
        if psycopg is not None:
            loaded = convert.load_spec(spec)
            self.assertEqual(loaded.table, "search.chunks")
            rehearsal = convert.load_spec(self.manifest.convert_spec("search.chunks", "rehearsal.chunks_5pct"))
            self.assertIn("chunks_5pct.audience_key", rehearsal.columns[0].scope_sql)
        with self.assertRaises(coverage.CoverageError):
            self.manifest.convert_spec("biz.emails")        # rebuilt by its builder, not converted
        for table in self.manifest.convert_tables():
            self.assertTrue(self.manifest.convert_spec(table)["columns"], table)
            if psycopg is not None:   # every conversion says its access label (here: null)
                self.assertIsNone(convert.load_spec(self.manifest.convert_spec(table)).label)
        totals = self.manifest.totals()
        self.assertEqual(sum(t["columns"] for t in totals.values()),
                         len([e for e in self.manifest.entries if e.column]))


@unittest.skipIf(psycopg is None, "no psycopg")
class LiveCheckTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="plx-coverage-"))
        cls.env = mock.patch.dict(os.environ, {"PLX_CRYPTO_LOCAL_DEV": "1"})
        cls.env.start()
        keys = LocalDevProvider.create_key_file(cls.tmp / "keks.json", ["comms-kek", "identity-kek"])
        cls.envelope = Envelope(KeyRing(MemoryKeyStore(), LocalDevProvider(keys),
                                        {DataClass.COMMS: "comms-kek", DataClass.IDENTITY: "identity-kek"}))
        cls.db, dsn = pg_testdb.create_db()
        server = {k: os.environ[v] for k, v in (("host", "PGHOST"), ("port", "PGPORT")) if os.environ.get(v)}
        cls.dsn = psycopg.conninfo.make_conninfo(dsn, **server)
        cls.manifest_path = cls.tmp / "m.json"
        cls.manifest_path.write_text(json.dumps({
            "reasons": {"ids": "ids"}, "databases": {"plx": {}},
            "settings": {"extra": {"log_statement": {"treatment": "drop_rebuild_sealed", "check": "equals",
                                                     "expect": "none"}}},
            "tables": {
                "biz.emails": {"seal": {"subject": {}}, "tokenise": {"sender": {}},
                               "drop": {"words": "search service"}, "keep": {"ids": ["handle"]}},
                "ontology.text_chunks": {"seal": {"body": {}}},
                "assist.matters": {"seal": {"detail": {}}, "keep": {"ids": ["matter_id"]},
                                   "tokenise": {"audiences": {"kind": "audience_key", "shape": "json",
                                                              "keys": ["*"], "by": "t"},
                                                "plan": {"kind": "email", "shape": "json",
                                                         "keys": ["email"], "by": "t"}}},
                "ontology.chunk_words": {"drop_table": "search service"}}}))

    @classmethod
    def tearDownClass(cls) -> None:
        pg_testdb.drop_db(cls.db)
        cls.env.stop()
        shutil.rmtree(cls.tmp)

    def setUp(self) -> None:
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            for schema in ("biz", "ontology", "assist"):
                conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
                conn.execute(f"CREATE SCHEMA {schema}")

    def run_check(self, *extra: str) -> tuple[int, dict]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = coverage.main(["check", "--dsn", self.dsn, "--manifest", str(self.manifest_path), *extra])
        return code, json.loads(out.getvalue())

    def sealed_text(self, mbx: str, k: str, value: str) -> str:
        blob = self.envelope.seal(Field(DataClass.COMMS, "biz.emails", "subject", mbx), k, value, "2026-11")
        return coverage.SEALED_TEXT_MARK + base64.b64encode(blob).decode()

    def plant(self, n: int, *, treated: bool, extra_column: bool = False) -> None:
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            conn.execute("CREATE TABLE biz.emails (handle text PRIMARY KEY, subject text, sender text"
                         + ("" if treated else ", words tsvector") + (", note text" if extra_column else "") + ")")
            conn.execute("CREATE INDEX emails_subject ON biz.emails (subject)")
            conn.execute("CREATE TABLE ontology.text_chunks (chunk_id bigint PRIMARY KEY, body bytea)")
            for i in range(n):
                k = f"h{i}"
                if treated:
                    conn.execute("INSERT INTO biz.emails VALUES (%s, %s, %s)",
                                 (k, self.sealed_text("m1", k, f"subject {i}"), _token()))
                    conn.execute("INSERT INTO ontology.text_chunks VALUES (%s, %s)", (i, self.envelope.seal(
                        Field(DataClass.COMMS, "ontology.text_chunks", "body", "m1"), str(i), f"body {i}", "2026-11")))
                else:
                    conn.execute("INSERT INTO biz.emails VALUES (%s, %s, %s, to_tsvector(%s))",
                                 (k, f"subject {i}", f"person{i}@example.com", f"words {i}"))
                    conn.execute("INSERT INTO ontology.text_chunks VALUES (%s, %s)",
                                 (i, zlib.compress(f"body {i}".encode())))

    def by_where(self, report: dict) -> dict:
        return {f["where"]: f for f in report["findings"]}

    def test_plaintext_copies_and_unclassified_columns_are_findings_at_1_10_60(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.setUp()
                self.plant(n, treated=False, extra_column=True)
                code, report = self.run_check("--full")
                self.assertEqual((code, report["ok"]), (1, False))
                got = self.by_where(report)
                self.assertEqual(got["biz.emails.subject"]["untreated"], n)
                self.assertEqual(got["biz.emails.subject"]["found"], "plaintext where sealed")
                self.assertEqual([i["index"] for i in got["biz.emails.subject"]["indexes"]], ["emails_subject"])
                self.assertEqual(got["biz.emails.sender"]["untreated"], n)
                self.assertEqual(got["ontology.text_chunks.body"]["untreated"], n)   # zlib is not sealed
                self.assertEqual(got["biz.emails.words"]["found"], "column still exists")
                self.assertEqual(got["biz.emails"]["found"], "unclassified")
                self.assertEqual(got["biz.emails"]["columns"], ["note"])
                self.assertEqual(report["unclassified"], {"tables": 1, "columns": 1})
                self.assertNotIn(f"person0@example.com", json.dumps(report))   # counts only, never values

    def test_the_plaintext_meter_counts_every_value_per_class_at_1_10_60(self):
        # the meter's report: exact where a table is read whole, an estimate from a sample
        # above --full-below, each value in its treatment's key class; files of an unreachable
        # host and unclassified columns make it partial, never a silent 0
        def failing(paths):
            raise coverage.CoverageError("ssh: no route")
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.setUp()
                self.plant(n, treated=False, extra_column=True)
                report = coverage.check(coverage.Db(self.dsn), coverage.load(self.manifest_path),
                                        sample=5, full_below=1000)
                box = {"host": "box", "files_checked": 1, "findings": [
                    {"where": "/data/plx-state/x", "found": "plaintext store", "treatment": "seal"}]}
                got = plaintext_meter.summarise(report, [box, {"host": "s7d3d", "error": "ssh: no route"}],
                                                "2026-12-10T05:00:00Z")
                by = {t["where"]: t for t in got.value["tables"]}
                self.assertEqual((by["biz.emails.subject"]["values"], by["biz.emails.subject"]["class"],
                                  by["biz.emails.subject"]["exact"]), (n, "comms", True))
                self.assertEqual((by["biz.emails.sender"]["values"], by["biz.emails.sender"]["class"]), (n, "identity"))
                self.assertEqual((by["biz.emails.words"]["values"], by["biz.emails.words"]["class"]), (n, "search"))
                self.assertEqual(by["ontology.text_chunks.body"]["values"], n)
                self.assertEqual(got.total, 4 * n)
                self.assertEqual(got.value["by_class"], {"comms": 2 * n, "identity": n, "search": n})
                self.assertEqual((got.status, got.value["copies_by_host"]), ("partial", {"box": 1}))
                self.assertIn("1 content columns the manifest does not classify", got.why)
                self.assertIn("copies not checked on s7d3d", got.why)
        # above --full-below the count is the sample's share of the table's rows
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            conn.execute("ANALYZE biz.emails")
        report = coverage.check(coverage.Db(self.dsn), coverage.load(self.manifest_path), sample=5, full_below=10)
        sampled = {t["where"]: t for t in plaintext_meter.summarise(report, [], "t").value["tables"]}
        self.assertEqual((sampled["biz.emails.subject"]["values"], sampled["biz.emails.subject"]["exact"]), (60, False))
        with self.assertRaises(coverage.CoverageError):
            coverage.check_files(coverage.load(self.manifest_path), "box", failing)

    def test_the_treated_state_is_clean_and_one_plaintext_row_is_caught(self):
        self.plant(12, treated=True)
        code, report = self.run_check("--full")
        self.assertEqual((code, report["ok"], report["findings"]), (0, True, []))
        self.assertEqual(report["by_treatment"]["seal"], {"checked": 2, "ok": 2, "empty": 0, "findings": 0})
        self.assertEqual(report["by_treatment"]["tokenise"], {"checked": 1, "ok": 1, "empty": 0, "findings": 0})
        with psycopg.connect(self.dsn, autocommit=True) as conn:   # a writer that forgot to seal
            conn.execute("UPDATE biz.emails SET subject = 'quarterly price list' WHERE handle = 'h3'")
            conn.execute("UPDATE biz.emails SET sender = 'someone@example.com' WHERE handle = 'h4'")
            conn.execute("CREATE TABLE ontology.chunk_words (chunk_id bigint, words tsvector)")
        code, report = self.run_check("--full")
        got = self.by_where(report)
        self.assertEqual(code, 1)
        self.assertEqual((got["biz.emails.subject"]["untreated"], got["biz.emails.subject"]["filled"]), (1, 12))
        self.assertEqual(got["biz.emails.sender"]["untreated"], 1)
        self.assertEqual(got["ontology.chunk_words"]["found"], "table still exists")
        # a sampled check states how much it read per table (it may miss one row: only
        # --full covers every row)
        code, report = self.run_check("--sample", "5")
        self.assertEqual(report["sample"], 5)
        self.assertEqual(report["read"]["biz.emails"], "first 5 rows")
        self.assertEqual(self.by_where(report)["ontology.chunk_words"]["found"], "table still exists")

    def test_a_converted_column_must_hold_envelopes_of_its_class(self):
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            conn.execute("CREATE TABLE assist.matters (matter_id text PRIMARY KEY, detail_enc bytea)")
            good = self.envelope.seal(Field(DataClass.COMMS, "assist.matters", "detail_enc", "s"), "a", "x", "2026-11")
            wrong_class = self.envelope.seal(Field(DataClass.IDENTITY, "assist.matters", "detail_enc", "s"), "b", "x", "2026-11")
            conn.execute("INSERT INTO assist.matters VALUES ('a', %s), ('b', %s), ('c', %s), ('d', NULL)",
                         (good, wrong_class, b"plain detail text that is long enough to pass a length test only"))
        code, report = self.run_check("--full")
        got = self.by_where(report)["assist.matters.detail_enc"]
        self.assertEqual((code, got["untreated"], got["filled"]), (1, 2, 3))
        self.assertEqual(got["found"], "converted column holds values not in the sealed form")

    def test_json_identities_are_judged_at_any_depth(self):
        """An array of strings (every string must be a token) and a key nested in arrays of
        objects; an object without the key holds nothing to judge (empty, not ok)."""
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            conn.execute("CREATE TABLE assist.matters (matter_id text PRIMARY KEY, audiences jsonb, plan jsonb)")
            rows = [("a", ["mail:someone@example.com"], {"steps": [{"email": "x@example.com"}]}),
                    ("b", [_token()], {"steps": [{"email": _token()}]}),
                    ("c", [], {"steps": [{"note": "no identity here"}]}),
                    ("d", [_token(), "plain-audience"], None)]
            for k, aud, plan in rows:
                conn.execute("INSERT INTO assist.matters VALUES (%s, %s, %s)",
                             (k, json.dumps(aud), json.dumps(plan) if plan is not None else None))
        code, report = self.run_check("--full")
        got = self.by_where(report)
        self.assertEqual(code, 1)
        self.assertEqual((got["assist.matters.audiences"]["filled"], got["assist.matters.audiences"]["untreated"]), (3, 2))
        self.assertEqual((got["assist.matters.plan"]["filled"], got["assist.matters.plan"]["untreated"]), (2, 1))

    def test_settings_and_a_check_that_cannot_run(self):
        self.plant(1, treated=True)
        manifest = json.loads(self.manifest_path.read_text())
        manifest["settings"]["extra"]["log_statement"]["expect"] = "mod"
        path = self.tmp / "m2.json"
        path.write_text(json.dumps(manifest))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = coverage.main(["check", "--dsn", self.dsn, "--manifest", str(path), "--full"])
        report = json.loads(out.getvalue())
        self.assertEqual(code, 1)
        self.assertEqual([f["where"] for f in report["findings"]], ["setting log_statement"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = coverage.main(["check", "--dsn", "dbname=plx_no_such_db_for_coverage host=/nonexistent",
                                  "--manifest", str(self.manifest_path)])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue())["status"], "failed")


if __name__ == "__main__":
    unittest.main()
