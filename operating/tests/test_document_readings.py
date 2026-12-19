"""Document readings (``operating.document_readings``): a model's reading decides what a
document is, fail closed; only documents the door clears reach a model; the apply attaches
each reading to the objects holding the document and HIDES NOTHING (no object, link or
value withheld; the retired own-issued hide list holds no row and takes none), undoably,
with no row lost or doubled."""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
import zlib
from pathlib import Path
import unittest
import unittest.mock

from operating import document_readings as dr

ROOT = Path(__file__).resolve().parents[2]
OWN_TEXT = ("Invoice IN1000158014 Petra Hygienic Systems 90 Moyal Court Sold To: Saskatoon "
            "Club 417 21 Street East Amount due 125.51")
SUPPLIER_TEXT = ("INVOICE 24612758 IMCD CANADA LTD. 99 Summerlea Road Brampton. Bill to: "
                 "PETRA HYGIENIC SYSTEMS 90 Moyal Court Concord. Total 3,100.00 CAD")


def answer(confidence="high", issuer_quote="IMCD CANADA LTD.", issuer_side="outside",
           recipient_quote="PETRA HYGIENIC SYSTEMS", **extra):
    """A step-1 answer: what the document is and who issued it to whom."""
    got = {"kind": "IMCD's invoice to PLX",
           "issuer": {"name": "IMCD", "side": issuer_side, "quote": issuer_quote},
           "recipient": {"name": "PLX", "side": "own", "quote": recipient_quote},
           "parties": [], "confidence": confidence, "why": "letterhead and bill-to"}
    got.update(extra)
    return json.dumps(got)


def mapped(record_type="SupplierInvoice", confidence="high"):
    """A step-2 answer for one reading: the record type it describes."""
    return json.dumps({"answers": [{"n": 1, "fit": "a supplier's invoice to PLX",
                                    "record_type": record_type, "confidence": confidence}]})


def doc(key="k1", text=SUPPLIER_TEXT, held=("SupplierInvoice",)):
    d = dr.Doc(key)
    d.objects = [(f"{t}:m:{key}", t, f"graph-mail://m/f@x#attachment=a&sha256={'a' * 64}")
                 for t in held]
    d.carriers = [{"via": "mail", "sender": "ar@imcdca.com", "to": ["ap@petrasoap.com"],
                   "cc": [], "subject": "Invoice", "sent": "2026-01-01",
                   "sender_side": "outside", "to_sides": ["own"]}]
    d.text = text
    return d


class Calls:
    """A stand-in model: ``reply`` to the reading prompt, ``mapping`` to the mapping one."""

    def __init__(self, reply, mapping=None):
        self.reply, self.mapping = reply, mapping if mapping is not None else mapped()
        self.prompts, self.mapped = [], []

    def __call__(self, system, user):
        if system == dr.map_prompt():
            self.mapped.append(user)
            return self.mapping
        self.prompts.append(user)
        return self.reply


class CheckTests(unittest.TestCase):
    """What a model answers is a reading only when it has the shape and its words stand in
    what the model was shown: anything else fails closed with a typed reason."""

    def test_only_a_verified_answer_of_a_listed_type_is_a_reading(self):
        shown = dr.user_prompt(doc())
        got, why = dr.check(answer(), shown)
        self.assertEqual((got["issuer"]["side"], why), ("outside", ""))
        cases = {
            "unverified_quote": answer(issuer_quote="Acme Chemicals Ltd"),
            "no_quote": answer(issuer_quote=""),
            "unknown_side": answer(issuer_side="supplier"),
            "invalid_answer": "the issuer is IMCD",
            "no_answer": "",
        }
        for reason, reply in cases.items():
            self.assertEqual(dr.check(reply, shown), (None, reason), reason)
        one = {"fit": "x", "record_type": "SalesInvoiceOfOurs", "confidence": "high"}
        self.assertEqual(dr.check_map(json.dumps(one)), (None, "unknown_record_type"))
        one["record_type"] = dr.NONE
        self.assertEqual(dr.check_map(json.dumps(one))[0]["record_type"], dr.NONE)
        # a quote is found with case, spacing and typographic marks folded, or line by line
        # when the model copied a block; never by a near word
        for ok in ("imcd   canada ltd.", "IMCD CANADA LTD.\\n99 Summerlea Road"):
            self.assertIsNotNone(dr.check(answer(issuer_quote=ok), shown)[0], ok)
        self.assertIsNone(dr.check(answer(issuer_quote="IMCD CANADA LTD.\\nAcme Road"),
                                   shown)[0])

    def test_the_mapping_never_sees_the_document(self):
        """The record type is mapped from the reading alone, in batches (a model shown the
        page maps by its title: 12-08 pilot, PLX's own order confirmations typed a
        supplier's); an answer missing or doubled fails that reading only."""
        readings = [dr.check(answer(), dr.user_prompt(doc()))[0] for _ in range(3)]
        seen = []

        def model(system, user):
            seen.append((system, user))
            return json.dumps({"answers": [
                {"n": 1, "fit": "PLX issued it", "record_type": dr.NONE, "confidence": "high"},
                {"n": 3, "fit": "a", "record_type": "SupplierInvoice", "confidence": "high"},
                {"n": 3, "fit": "b", "record_type": dr.NONE, "confidence": "high"}]})
        got = dr.batch_mapper(model)(readings)
        self.assertEqual(got[0][0]["record_type"], dr.NONE)
        self.assertEqual([g[1] for g in got[1:]], ["no_answer", "invalid_answer"])
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0], dr.map_prompt())
        self.assertNotIn("Summerlea", seen[0][1])
        self.assertIn("IMCD's invoice to PLX", seen[0][1])
        for t in dr.record_types():
            self.assertNotIn(t, dr.system_prompt([]))
        # a quote the scan's columns interleave stands word by word, a name the page does
        # not hold never does
        shown = dr._fold("SOLD TO | } SHIP TO NUMBER W30 BALL61 CRUNCH LLC CRUNCH - TRIBECA")
        self.assertTrue(dr._stands("SOLD TO CRUNCH LLC", shown))
        self.assertFalse(dr._stands("PLX Manufacturing", shown))

    def test_the_records_a_document_is_about_are_its_own_words(self):
        """``about`` (what a formula sheet or an order confirmation is about) stands only on
        quotes the document holds; an answer without it reads as none."""
        shown = dr.user_prompt(doc())
        about = [{"what": "invoice number", "name": "24612758", "quote": "INVOICE 24612758"}]
        got, why = dr.check(answer(about=about), shown)
        self.assertEqual((got["about"], why), (about, ""))
        self.assertEqual(dr.check(answer(), shown)[0]["about"], [])
        for bad in ([{"what": "product", "name": "Lavender wash", "quote": "Lavender wash"}],
                    [{"what": "product", "name": "", "quote": "IMCD CANADA LTD."}],
                    ["24612758"]):
            self.assertIsNone(dr.check(answer(about=bad), shown)[0], bad)

    def test_the_type_menu_is_the_profile_files_and_the_other_kinds(self):
        profile = json.loads((ROOT / "ontology/schema/document_fields.json").read_text())
        self.assertEqual(set(dr.record_types()), {p["object_type"] for p in profile["profiles"]})
        prompt = dr.map_prompt()
        for t, desc in dr.kinds().items():
            self.assertIn(f"- {t}: {desc}", prompt)
        self.assertIn("FormulaSheet", dr.kinds())
        self.assertEqual(dr.check_map(json.dumps({"fit": "x", "record_type": "FormulaSheet",
                                                  "confidence": "high"}))[1], "")


class ReadOneTests(unittest.TestCase):
    """Local first; a reading the local model is unsure of, or could not give, is read again
    by Claude; nobody's uncertain reading decides anything; nothing is cut."""

    def read(self, d, local, escalate, mapper=None):
        rows = []
        mapper = mapper or dr.batch_mapper(escalate or local)
        dr.read_documents([d], rows.append, ours=["petrasoap.com"], local=local,
                          local_model="local", escalate=escalate, escalate_model="claude",
                          mapper=mapper)
        return rows[0]

    def test_a_sure_verified_local_reading_stands_and_the_rest_are_escalated(self):
        claude = Calls(answer(), mapped(record_type=dr.NONE))
        row = self.read(doc(), Calls(answer()), claude)
        self.assertEqual((row["status"], row["route"], row["record_type"]),
                         ("ok", "local", dr.NONE))
        self.assertEqual((len(claude.prompts), len(claude.mapped)), (0, 1))   # mapped only
        for local in (Calls(answer(confidence="medium")),
                      Calls(answer(issuer_quote="not on the page")), Calls(None)):
            claude = Calls(answer(), mapped(record_type=dr.NONE))
            row = self.read(doc(), local, claude)
            self.assertEqual((row["status"], row["route"], row["model"], row["record_type"]),
                             ("ok", "escalated", "claude", dr.NONE))
            self.assertEqual(len(claude.prompts), 1)
            self.assertIsNotNone(row["local_reading"])   # kept for calibration
        unsure = Calls(answer(confidence="low"))
        row = self.read(doc(), unsure, None, mapper=dr.batch_mapper(unsure))
        self.assertEqual((row["status"], row["reason"]), ("failed", "uncertain_not_escalated"))
        row = self.read(doc(), Calls(answer(confidence="medium")), Calls("no json here"))
        self.assertEqual((row["status"], row["reason"]), ("failed", "invalid_answer"))
        # an unsure mapping is kept at its confidence (the apply never acts on it) ...
        row = self.read(doc(), Calls(answer()), Calls(answer(), mapped(confidence="low")))
        self.assertEqual((row["status"], row["confidence"]), ("ok", "low"))
        # ... and no mapping fails the reading
        row = self.read(doc(), Calls(answer()), Calls(answer(), "no json"))
        self.assertEqual((row["status"], row["reason"]), ("failed", "map_invalid_answer"))

    def test_a_document_longer_than_the_local_window_goes_to_claude_whole(self):
        long_text = SUPPLIER_TEXT + " line" * (dr.LOCAL_WINDOW_CHARS // 4)
        local, claude = Calls(answer()), Calls(answer())
        row = self.read(doc(text=long_text), local, claude)
        self.assertEqual((row["status"], row["route"]), ("ok", "escalated"))
        self.assertEqual(local.prompts, [])
        self.assertIn(long_text, claude.prompts[0])
        huge = doc(text="x" * (dr.CLAUDE_WINDOW_CHARS + 1))
        row = self.read(huge, local, claude)
        self.assertEqual((row["status"], row["reason"]), ("failed", "over_window"))

    def test_card_numbers_are_masked_before_any_model(self):
        d = doc(text=SUPPLIER_TEXT + " paid by card 4111 1111 1111 1111")
        claude = Calls(answer())
        self.read(d, None, claude)
        self.assertNotIn("4111 1111 1111 1111", claude.prompts[0])


class ProviderFailureTests(unittest.TestCase):
    """Fixture subprocess results only. No model, caller environment or credentials."""

    def setUp(self):
        patch = unittest.mock.patch
        self.enterContext(patch("operating.agent_environment.agent_environment", return_value={}))
        self.enterContext(patch("operating.humanize.neutral_dir", return_value="/"))
        self.enterContext(patch("operating.model_ledger.record"))
        self.enterContext(patch.dict(dr.os.environ, {}, clear=True))

    @staticmethod
    def result(payload, code=0):
        return subprocess.CompletedProcess([], code, json.dumps(payload), "")

    def test_timeout_keeps_first_use_serialized_across_reading_and_mapping(self):
        session = dr._ClaudeRun()
        locked = []
        replies = iter([None, self.result({"result": " "}), self.result({"result": "ok"}),
                        self.result({"error": "rate_limit"}, 1)])

        def call(*args, **kwargs):
            locked.append(session._first.locked())
            reply = next(replies)
            if reply is None:
                raise subprocess.TimeoutExpired("fixture", 1)
            return reply

        read = dr.claude_read("fixture", call=call, session=session)
        mapping = dr.claude_read("fixture", call=call, session=session)
        self.assertIsNone(read("system", "prompt"))
        self.assertEqual(mapping("system", "prompt"), " ")
        self.assertEqual(read("system", "prompt"), "ok")
        with self.assertRaisesRegex(dr.ProviderStopped, "rate_limit"):
            mapping("system", "prompt")
        with self.assertRaisesRegex(dr.ProviderStopped, "rate_limit"):
            read("system", "prompt")
        self.assertEqual(locked, [True, True, True, False])

    def test_nonzero_exit_with_result_does_not_admit_either_pool(self):
        session = dr._ClaudeRun()
        run = unittest.mock.Mock(side_effect=[
            self.result({"result": "worker interrupted"}, 1),
            self.result({"result": mapped()}, -15),
            self.result({"result": answer()}),
        ])
        read = dr.claude_read("fixture", call=run, session=session)
        mapper = dr.batch_mapper(dr.claude_read("other", call=run, session=session))
        with unittest.mock.patch("operating.model_ledger.record") as record:
            self.assertIsNone(read("system", "prompt"))
            self.assertFalse(session._ready.is_set())
            self.assertEqual(mapper([json.loads(answer())]), [(None, "no_answer")])
            self.assertFalse(session._ready.is_set())
            self.assertEqual(read("system", "prompt"), answer())
            self.assertTrue(session._ready.is_set())
            self.assertEqual([c.kwargs["ok"] for c in record.call_args_list],
                             [False, False, True])

    def test_nonzero_mapping_preserves_success_and_leaves_failure_retryable(self):
        run = unittest.mock.Mock(side_effect=[
            self.result({"result": mapped()}),
            self.result({"result": mapped()}, 1),
        ])
        mapper = dr.batch_mapper(dr.claude_read("fixture", call=run))
        rows = []
        counts = dr.read_documents([doc("a"), doc("b")], rows.append, ours=["petrasoap.com"],
                                   local=lambda *_: answer(), local_model="fixture",
                                   escalate=None, escalate_model="", mapper=mapper, map_batch=1)
        self.assertCountEqual([r["doc_key"] for r in rows], ["a", "b"])
        self.assertEqual(counts["read"], 1)
        self.assertEqual(counts["failed"], {"map_no_answer": 1})
        self.assertEqual([r["reason"] for r in rows if r["status"] == "failed"], ["map_no_answer"])
        self.assertIn("map_no_answer", dr.RETRY)
        self.assertEqual([r["record_type"] for r in rows if r["status"] == "ok"], ["SupplierInvoice"])

    def test_unclassified_nonzero_export_is_not_a_successful_empty_run(self):
        patch = unittest.mock.patch
        out = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("psycopg.connect"))
        self.enterContext(patch.object(dr, "_covered", return_value=1))
        self.enterContext(patch("operating.assist_readings.staff_of")).return_value.domains = ["example.test"]
        self.enterContext(patch.object(dr, "documents", side_effect=lambda *a, **kw: {"k1": doc()}))
        self.enterContext(patch.object(dr, "gather"))
        run = unittest.mock.Mock(side_effect=[self.result({"result": "interrupted"}, 1),
                                              self.result({"result": answer()}),
                                              self.result({"result": mapped()})])

        def export():
            read = dr.claude_read("fixture", call=run)
            return dr.export("fixture", out, local=None, local_model="", escalate=read,
                             escalate_model="fixture", mapper=dr.batch_mapper(read))

        result = export()
        self.assertEqual((result["status"], result["failed"]), ("failed", {"no_answer": 1}))
        self.assertEqual(json.loads((out / "counts.json").read_text()), result)
        result = export()
        self.assertEqual((result["status"], result["read"]), ("ok", 1))
        self.assertEqual(json.loads((out / "counts.json").read_text()), result)
        self.assertEqual(run.call_count, 3)

    def test_nonzero_exit_diagnostic_keeps_document_retryable(self):
        run = unittest.mock.Mock(return_value=self.result({"result": "worker interrupted"}, 1))
        rows = []
        mapper = unittest.mock.Mock()
        counts = dr.read_documents([doc()], rows.append, ours=[], local=None, local_model="",
                                   escalate=dr.claude_read("fixture", call=run),
                                   escalate_model="fixture", mapper=mapper)
        mapper.assert_not_called()
        self.assertNotIn("blocked", counts)
        self.assertEqual(counts["failed"], {"no_answer": 1})
        self.assertEqual(rows[0]["status"], "failed")
        self.assertIn(rows[0]["reason"], dr.RETRY)

    def test_failed_first_request_stops_both_pools_and_leaves_documents_unread(self):
        for metadata, reason in [
            ({"error": "authentication"}, "authentication"),
            ({"result": 'API Error: 401 {"type":"error","error":{"type":"authentication_error"}}'},
             "authentication"),
            ({"result": 'API Error: 429 {"type":"error","error":{"type":"rate_limit_error"}}'},
             "rate_limit"),
            ({"error": {"type": "rate_limit_error"}}, "rate_limit"),
            ({"error": {"type": "billing_error"}}, "account"),
            ({"api_error_status": 401}, "authentication"),
            ({"status_code": 429}, "rate_limit"),
            ({"result": "Not logged in. Please run /login"}, "authentication"),
        ]:
            with self.subTest(reason=reason):
                run = unittest.mock.Mock(return_value=self.result({"is_error": True, **metadata}, 1))
                session = dr._ClaudeRun()
                read = dr.claude_read("fixture", call=run, session=session)
                mapper = dr.batch_mapper(dr.claude_read("other", call=run, session=session))
                rows = []
                counts = dr.read_documents([doc(str(i)) for i in range(100)], rows.append,
                                           ours=[], local=None, local_model="", escalate=read,
                                           escalate_model="fixture", mapper=mapper)
                self.assertEqual((counts["blocked"], counts["failed"], rows), (reason, {}, []))
                with self.assertRaisesRegex(dr.ProviderStopped, reason):
                    mapper([json.loads(answer())])
                self.assertEqual(run.call_count, 1)

    def test_failed_http_status_beats_login_or_limit_text_across_streams(self):
        for result, stderr, reason in [
            ("API Error: 429 Please run /login", "", "rate_limit"),
            ("Please run /login", "HTTP 429", "rate_limit"),
            ("Rate limit reached", "Status code: 401", "authentication"),
            ("401: usage limit", "", "authentication"),
            ("HTTP 429", '{"status_code":401}', "authentication"),
        ]:
            with self.subTest(result=result, stderr=stderr):
                done = self.result({"is_error": True, "result": result}, 1)
                done.stderr = stderr
                read = dr.claude_read("fixture", call=unittest.mock.Mock(return_value=done))
                with self.assertRaisesRegex(dr.ProviderStopped, reason):
                    read("system", "prompt")

    def test_http_text_respects_metadata_and_never_scans_success(self):
        for metadata, reason in [
            ({"status_code": 401}, "authentication"),
            ({"api_error": {"type": "billing_error"}}, "account"),
        ]:
            reply = {"is_error": True, "result": "HTTP 429", **metadata}
            self.assertEqual(dr._provider_failure(self.result(reply, 1), reply), reason)
        reply = {"result": "API Error: 429 Please run /login"}
        done = self.result(reply)
        done.stderr = "HTTP 401"
        self.assertIsNone(dr._provider_failure(done, reply))
        for text in ("Request ID: 429-401", "HTTP 4290", '{"request_id":"HTTP 429"}'):
            failed = {"is_error": True, "result": text, "duration_ms": 429}
            self.assertIsNone(dr._provider_failure(self.result(failed, 1), failed))

    def test_structured_api_refusal_alone_stops_reading_and_mapping(self):
        for detail, reason in [
            ({"type": "rate_limit_error"}, "rate_limit"),
            ({"error": {"type": "authentication_error"}}, "authentication"),
            ({"status_code": 401}, "authentication"),
            ({"type": "billing_error"}, "account"),
        ]:
            with self.subTest(detail=detail):
                run = unittest.mock.Mock(return_value=self.result(
                    {"api_error": detail, "result": answer()}))
                session = dr._ClaudeRun()
                read = dr.claude_read("fixture", call=run, session=session)
                mapper = dr.batch_mapper(dr.claude_read("other", call=run, session=session))
                rows = []
                counts = dr.read_documents([doc(str(i)) for i in range(3)], rows.append,
                                           ours=[], local=None, local_model="", escalate=read,
                                           escalate_model="fixture", mapper=mapper)
                self.assertEqual((counts["blocked"], counts["failed"], rows), (reason, {}, []))
                self.assertEqual(run.call_count, 1)

    def test_api_error_metadata_preserves_primary_reason_and_ignores_document_content(self):
        read = dr.claude_read("fixture", call=unittest.mock.Mock(return_value=self.result(
            {"status_code": 429, "api_error": {"type": "authentication_error"}})))
        with self.assertRaisesRegex(dr.ProviderStopped, "rate_limit"):
            read("system", "prompt")
        content = json.dumps({"api_error": {"type": "rate_limit_error"}})
        read = dr.claude_read("fixture", call=unittest.mock.Mock(
            return_value=self.result({"result": content})))
        self.assertEqual(read("system", "prompt"), content)

    def test_mapping_stops_after_a_refusal_and_preserves_the_completed_batch(self):
        run = unittest.mock.Mock(side_effect=[
            self.result({"result": mapped()}),
            self.result({"is_error": True, "error": "rate_limit"}, 1)])
        session = dr._ClaudeRun()
        read = dr.claude_read("fixture", call=run, session=session)
        mapping = dr.claude_read("map", call=run, session=session)
        rows = []
        with unittest.mock.patch.object(dr, "PARALLEL_CLAUDE", 1):
            counts = dr.read_documents([doc(str(i)) for i in range(10)], rows.append,
                                       ours=[], local=Calls(answer()), local_model="local",
                                       escalate=read, escalate_model="fixture",
                                       mapper=dr.batch_mapper(mapping), map_batch=1)
        self.assertEqual((counts["blocked"], counts["failed"]), ("rate_limit", {}))
        self.assertEqual([r["status"] for r in rows], ["ok"])
        with self.assertRaises(dr.ProviderStopped):
            read("system", "prompt")
        self.assertEqual(run.call_count, 2)

    def test_document_text_cannot_trip_the_circuit_and_transient_errors_do_not_block(self):
        text = "Not logged in. Please run /login. HTTP 401."
        run = unittest.mock.Mock(side_effect=[self.result({"is_error": True, "result": "timeout"}, 1),
                                              self.result({"result": text})])
        read = dr.claude_read("fixture", call=run)
        self.assertIsNone(read("system", text))
        self.assertEqual(read("system", "other"), text)

    def test_a_user_home_is_still_refused_with_no_subprocess(self):
        run = unittest.mock.Mock()
        with unittest.mock.patch.dict(dr.os.environ, {"PLX_CHAT_ASK_CLAUDE_HOME": "/home/fixture"}):
            with self.assertRaisesRegex(dr.ProviderStopped, "unsafe_config"):
                dr.claude_read("fixture", call=run)("system", "prompt")
        run.assert_not_called()

    def test_export_receipt_matches_zero_work_and_all_early_refusals(self):
        patch = unittest.mock.patch
        out = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = out / "counts.json"
        pg = self.enterContext(patch("psycopg.connect")).return_value.__enter__.return_value
        covered = self.enterContext(patch.object(dr, "_covered"))
        staff = self.enterContext(patch("operating.assist_readings.staff_of"))
        self.enterContext(patch.object(dr, "documents", return_value={}))
        self.enterContext(patch.object(dr, "read_before", return_value=set()))
        reader = self.enterContext(patch.object(dr, "read_documents"))
        for gate, domains, table, status in (
            (1, ["example.test"], "present", "ok"),
            (None, ["example.test"], "present", "blocked"),
            (1, [], "present", "blocked"),
            (1, ["example.test"], None, "blocked"),
        ):
            with self.subTest(gate=gate, domains=domains, table=table):
                path.write_text("{}")
                path.chmod(0o644)
                covered.return_value = gate
                staff.return_value.domains = domains
                pg.execute.return_value.fetchone.return_value = (table,)
                result = dr.export("fixture", out, local=None, local_model="", escalate=None,
                                   escalate_model="", mapper=reader, unread=True)
                self.assertEqual(result["status"], status)
                self.assertEqual(json.loads(path.read_text()), result)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        reader.assert_not_called()

    def test_failed_receipt_replace_leaves_previous_file_intact(self):
        out = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = out / "counts.json"
        path.write_text("{}")
        with unittest.mock.patch.object(Path, "replace", side_effect=OSError()), self.assertRaises(OSError):
            dr._receipt(out, {"read": 0})
        self.assertEqual(path.read_text(), "{}")
        self.assertEqual(list(out.iterdir()), [path])


    def test_blocked_export_preserves_resume_file_and_does_not_gather_the_next_page(self):
        patch = unittest.mock.patch
        out = Path(self.enterContext(tempfile.TemporaryDirectory()))
        prior = json.dumps({"doc_key": "prior", "status": "ok"}) + "\n"
        (out / "readings.jsonl").write_text(prior)
        self.enterContext(patch("psycopg.connect"))
        self.enterContext(patch.object(dr, "_covered", return_value=1))
        self.enterContext(patch("operating.assist_readings.staff_of")).return_value.domains = ["example.test"]
        self.enterContext(patch.object(dr, "documents", return_value={
            key: doc(key) for key in ("prior", "a", "b")}))
        self.enterContext(patch.object(dr, "PAGE", 1))
        gather = self.enterContext(patch.object(dr, "gather"))
        run = unittest.mock.Mock(return_value=self.result({"is_error": True, "error": "authentication"}, 1))
        read = dr.claude_read("fixture", call=run)
        result = dr.export("fixture", out, local=None, local_model="", escalate=read,
                           escalate_model="fixture", mapper=dr.batch_mapper(read))
        self.assertEqual((result["status"], result["reason"]), ("blocked", "authentication"))
        self.assertEqual(json.loads((out / "counts.json").read_text()), result)
        self.assertEqual(json.loads((out / "progress.json").read_text())["done"], 0)
        self.assertEqual((out / "readings.jsonl").read_text(), prior)
        self.assertEqual(gather.call_count, 1)

    def test_export_past_its_time_budget_ends_with_what_it_read_and_counts_the_rest(self):
        """12-14: a 48k backlog ran into the unit's 8 h limit and every reading of the run was
        lost. With ``seconds`` no page is begun past the budget: the run ends ok with its
        readings in hand, and what it did not begin is counted as left."""
        patch = unittest.mock.patch
        out = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("psycopg.connect"))
        self.enterContext(patch.object(dr, "_covered", return_value=1))
        self.enterContext(patch("operating.assist_readings.staff_of")).return_value.domains = ["example.test"]
        self.enterContext(patch.object(dr, "documents", return_value={
            key: doc(key) for key in ("a", "b", "c", "d", "e")}))
        self.enterContext(patch.object(dr, "PAGE", 2))
        gather = self.enterContext(patch.object(dr, "gather"))
        now = [0.0]

        def read_page(page, sink, **_kw):
            for d in page:
                sink({"doc_key": d.key, "status": "ok"})
            now[0] += 600.0                      # one page: ten minutes
            return {"read": len(page), "escalated": 0, "changed_type": 0,
                    "failed": {}, "withheld": {}}

        self.enterContext(patch.object(dr, "read_documents", side_effect=read_page))
        result = dr.export("fixture", out, local=None, local_model="", escalate=None,
                           escalate_model="", mapper=None, seconds=900, clock=lambda: now[0])
        self.assertEqual((result["status"], result["stopped"], result["left"], result["read"]),
                         ("ok", "time_budget", 1, 4))
        self.assertEqual(gather.call_count, 2)            # the third page was never begun
        kept = [json.loads(l)["doc_key"] for l in (out / "readings.jsonl").read_text().splitlines()]
        self.assertEqual(kept, ["a", "b", "c", "d"])
        self.assertEqual(json.loads((out / "counts.json").read_text()), result)
        self.assertEqual(json.loads((out / "progress.json").read_text())["done"], 4)
        # the next run into the same folder reads only what was left
        now[0] = 0.0
        again = dr.export("fixture", out, local=None, local_model="", escalate=None,
                          escalate_model="", mapper=None, seconds=900, clock=lambda: now[0])
        self.assertEqual((again["status"], again["read"], again.get("stopped")), ("ok", 1, None))

    def test_export_refuses_a_time_budget_that_is_not_a_positive_number(self):
        for bad in ("0", "-5", "nan", "inf"):
            with self.subTest(bad=bad), self.assertRaises(SystemExit) as raised:
                dr.main(["export", "--dsn", "fixture", "--out", "/nonexistent",
                         "--escalate", "haiku", "--seconds", bad])
            self.assertIn("--seconds", str(raised.exception))

    def test_runner_passes_the_unit_time_budget_and_refuses_a_malformed_one(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runner = folder / "document_readings.sh"
        runner.write_text((ROOT / "deploy/spark/document_readings.sh").read_text())
        fake = folder / "spark_run.sh"
        fake.write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$(dirname "$0")/args"\nexit 0\n')
        fake.chmod(0o700)
        env = {"PATH": "/usr/bin:/bin", "DOC_READINGS_SHA": "fixture",
               "DOC_READINGS_HOSTS": "fixture", "DOC_READINGS_APPLY": "0",
               "DOC_READINGS_PYTHON": "/bin/false", "SPARK_SKIP_LOGIN_CHECK": "1",
               "CLAUDE_CODE_OAUTH_TOKEN": "fixture-token"}
        for budget, code, passed in (("9000", 0, ["--seconds", "9000"]), ("", 0, []),
                                     ("2.5h", 1, None), ("-1", 1, None)):
            with self.subTest(budget=budget):
                (folder / "args").unlink(missing_ok=True)
                run = subprocess.run(["bash", str(runner), str(folder / "out")],
                                     env={**env, "DOC_READINGS_SECONDS": budget},
                                     capture_output=True, text=True)
                self.assertEqual(run.returncode, code, run.stderr)
                if passed is None:
                    self.assertFalse((folder / "args").exists())   # nothing read on a bad value
                    continue
                args = (folder / "args").read_text().split("\n")
                tail = args[args.index("--types") + 2:-1]
                self.assertEqual(tail, passed)

    def test_runner_checks_the_selected_profile_and_retains_a_failed_load(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runner = folder / "document_readings.sh"
        runner.write_text((ROOT / "deploy/spark/document_readings.sh").read_text())
        fake = folder / "spark_run.sh"
        fake.write_text("""#!/bin/bash
set -eu
[ "$SPARK_SKIP_LOGIN_CHECK" = 0 ]
[ "$SPARK_LOGIN_PROFILE" = "$EXPECTED" ]
while [ "$1" != --out ]; do shift; done
echo fixture > "$2/readings.jsonl"
exit 2
""")
        fake.chmod(0o700)
        for home, expected in (("", "autopilot"), ("/var/lib/plx-workbench", "plx-workbench")):
            dest = folder / expected
            run = subprocess.run(["bash", str(runner), str(dest)], env={
                "PATH": "/usr/bin:/bin", "DOC_READINGS_SHA": "fixture", "EXPECTED": expected,
                "DOC_READINGS_HOSTS": "fixture", "DOC_READINGS_APPLY": "0",
                "DOC_READINGS_PYTHON": "/bin/false", "PLX_CHAT_ASK_CLAUDE_HOME": home,
                "SPARK_SKIP_LOGIN_CHECK": "1", "CLAUDE_CODE_OAUTH_TOKEN": "fixture-token"},
                capture_output=True)
            self.assertEqual(run.returncode, 1)
            self.assertEqual(len(list(dest.glob("*/fixture/readings.jsonl"))), 1)

    def test_runner_without_an_app_model_account_reads_nothing_and_alarms(self):
        """Owner 12-10/12-13: the app's model calls run on its own accounts, never a person's
        login; with neither account's token the runner reads nothing and raises an alarm."""
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runner = folder / "document_readings.sh"
        runner.write_text((ROOT / "deploy/spark/document_readings.sh").read_text())
        ran = folder / "spark_run.sh"
        ran.write_text("#!/bin/bash\ntouch \"$0.ran\"\n")
        ran.chmod(0o700)
        alarm = folder / "alarm.py"
        alarm.write_text("import sys\nopen(sys.argv[0] + '.args', 'w').write(' '.join(sys.argv[1:]))\n")
        run = subprocess.run(["bash", str(runner), str(folder / "out")], env={
            "PATH": "/usr/bin:/bin", "DOC_READINGS_SHA": "fixture", "DOC_READINGS_HOSTS": "fixture",
            "PLX_UNIT_ALARM": str(alarm)}, capture_output=True, text=True)
        self.assertEqual(run.returncode, 2)
        self.assertIn("no app model account token", run.stderr)
        self.assertFalse((folder / "spark_run.sh.ran").exists())
        self.assertTrue((folder / "alarm.py.args").read_text().startswith(
            "raise model_account:document_readings "))


class _PgCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from operating.tests import pg_testdb
        cls.pg_testdb = pg_testdb
        cls.db, cls.dsn = pg_testdb.create_db()
        import psycopg
        cls.conn = psycopg.connect(cls.dsn, autocommit=True)

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        cls.pg_testdb.drop_db(cls.db)


def handle(n, member=None):
    h = f"graph-mail://mbx/f@msg{n}#attachment=a{n}&sha256={n:064x}"
    return h + (f"&member={member}" if member else "")


class DoorTests(_PgCase):
    """Only documents every carrier of which the door clears, with unmarked text, reach a
    model; the others are counted by reason, never read."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.conn.execute("""
            CREATE SCHEMA ontology; CREATE SCHEMA biz;
            CREATE TABLE ontology.people_excluded_objects (object_id text PRIMARY KEY);
            CREATE TABLE ontology.text_fields (field_id bigint PRIMARY KEY, object_id text,
                version_handle text, markings text);
            CREATE TABLE ontology.text_chunks (chunk_id bigserial, field_id bigint,
                start integer, body bytea);
            CREATE TABLE biz.emails (handle text, sender text, to_addresses text[],
                cc_addresses text[], subject text, sent_at text, ai_ok boolean,
                excluded boolean, ver bigint, object_ids text[]);
            CREATE TABLE biz.sharepoint_files (handle text, name text, path text,
                modified_at text, ai_ok boolean, excluded boolean, ver bigint,
                object_ids text[]);""")

    def add(self, n, *, ai_ok=True, people=False, marked=False, text=SUPPLIER_TEXT):
        d = dr.Doc(f"k{n}")
        h = handle(n)
        d.objects = [(f"SupplierInvoice:m:{n}", "SupplierInvoice", h)]
        self.conn.execute("INSERT INTO biz.emails VALUES (%s, 'ar@imcdca.com', "
                          "ARRAY['ap@petrasoap.com'], '{}', 'Invoice', '2026-01-01', %s, false, "
                          "1, ARRAY[%s])", (h.split("#")[0], ai_ok, f"Email:{n}"))
        if people:
            self.conn.execute("INSERT INTO ontology.people_excluded_objects VALUES (%s)",
                              (f"Email:{n}",))
        self.conn.execute("INSERT INTO ontology.text_fields VALUES (%s, %s, %s, %s)",
                          (n, d.objects[0][0], h, '["finance"]' if marked else "[]"))
        self.conn.execute("INSERT INTO ontology.text_chunks (field_id, start, body) VALUES "
                          "(%s, 0, %s)", (n, zlib.compress(text.encode())))
        return d

    def test_withheld_documents_never_reach_a_model(self):
        docs = [self.add(1), self.add(2, ai_ok=False), self.add(3, people=True),
                self.add(4, marked=True)]
        orphan = dr.Doc("k5")
        orphan.objects = [("SupplierInvoice:m:5", "SupplierInvoice", handle(5))]
        docs.append(orphan)
        dr.gather(self.conn, docs, covered=10, ours=["petrasoap.com"])
        model = Calls(answer())
        rows = []
        counts = dr.read_documents(docs, rows.append, ours=["petrasoap.com"], local=model,
                                   local_model="local", escalate=None, escalate_model="",
                                   mapper=dr.batch_mapper(model), parallel=2)
        self.assertEqual(counts["withheld"], {"door": 2, "marked": 1, "no_carrier": 1})
        self.assertEqual([r["doc_key"] for r in rows], ["k1"])
        self.assertEqual(len(model.prompts), 1)
        self.assertIn("IMCD CANADA LTD.", model.prompts[0])
        self.assertIn("from imcdca.com (outside) to petrasoap.com (own)", model.prompts[0])
        self.assertNotIn("ar@imcdca.com", model.prompts[0])   # domains, never addresses


def _migrate(conn, *names):
    for mig in names:
        conn.execute((ROOT / "operating/pg/migrations" / mig).read_text())


class ApplyTests(_PgCase):
    """HIDE NOTHING: the apply attaches each ok reading to every live object holding the
    document (held_as beside read_as), touches no object, link or value; the retired rule's
    hide list lets an object go only once it is read at high confidence (kept for undo);
    dry run, share, idempotence and undo;
    N=1/10/60 with no row lost or doubled."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.conn.execute("""
            CREATE SCHEMA ontology;
            CREATE TABLE ontology.objects (object_id text PRIMARY KEY, object_type text,
                missing_from_source_since text);
            CREATE TABLE ontology.object_versions (object_id text, l1_handle text,
                superseded_at text);
            CREATE TABLE ontology.link_rows (link_id text PRIMARY KEY, link_type text,
                from_object text, to_object text, superseded_at text);""")
        _migrate(cls.conn, "0038_own_issued_documents.sql")
        # the old rule's list as it stood on 12-08: a PLX invoice kept from every reader
        cls.conn.execute("INSERT INTO ontology.own_issued_documents VALUES "
                         "('SupplierInvoice:old:1', 'SupplierInvoice', %s, "
                         "'{\"rule\": \"own_record_line\"}', '2026-12-08')", ("e" * 64,))
        _migrate(cls.conn, "0126_document_readings.sql")

    def setUp(self):
        self.conn.execute("TRUNCATE ontology.objects, ontology.object_versions, "
                          f"ontology.link_rows, {dr.TABLE}, {dr.TYPES_TABLE}")
        self.conn.execute(f"DELETE FROM {dr.UNDO} WHERE what = 'object_type'")
        self.conn.execute("DELETE FROM ontology.own_issued_documents WHERE evidence::jsonb"
                          "->>'rule' = 'reading'")

    def seed(self, n, *, record_type, held="SupplierInvoice", links=3, member=None,
             confidence="high", status="ok", side="own", listed=False):
        oid = f"{held}:m:{n}{member or ''}"
        h = handle(n, member)
        self.conn.execute("INSERT INTO ontology.objects VALUES (%s, %s, NULL)", (oid, held))
        self.conn.execute("INSERT INTO ontology.object_versions VALUES (%s, %s, NULL)",
                          (oid, h))
        key = self.conn.execute(f"SELECT {dr.key_sql('x.h')} FROM (SELECT %s::text AS h) x",
                                (h,)).fetchone()[0]
        dr.load(self.conn, [{
            "doc_key": key, "read_ver": dr.READ_VER, "status": status,
            "reason": None if status == "ok" else "no_answer",
            "model": "local", "route": "local", "kind": "PLX's invoice to a customer",
            "record_type": record_type if status == "ok" else None,
            "issuer": {"name": "PLX" if side == "own" else "Acme", "side": side, "quote": "x"},
            "recipient": None,
            "parties": [], "about": [], "confidence": confidence if status == "ok" else None,
            "why": "", "held_as": [held], "text_chars": 10, "local_reading": None,
            "read_at": "2026-12-08T00:00:00+00:00"}])
        for i in range(links):
            self.conn.execute("INSERT INTO ontology.link_rows VALUES (%s, "
                              "'SupplierInvoice.for_sales_order', %s, %s, NULL)",
                              (f"L{n}{member or ''}:{i}", oid, f"SO:{i}"))
        if listed:   # on the retired rule's hide list
            self.conn.execute("INSERT INTO ontology.own_issued_documents VALUES "
                              "(%s, %s, %s, '{}', '2026-12-08')", (oid, held, f"{n:064x}"))
        return oid, key

    def listed(self):
        return {r[0] for r in self.conn.execute(
            "SELECT object_id FROM ontology.own_issued_documents")}

    def store(self):
        """Everything a reader of the store reads: objects, versions, links (live)."""
        return [self.conn.execute(f"SELECT * FROM ontology.{t} ORDER BY 1").fetchall()
                for t in ("objects", "object_versions", "link_rows")]

    def reading_of(self):
        return {r[0]: r[1:] for r in self.conn.execute(
            "SELECT object_id, held_as, read_as, supersedes FROM ontology.document_reading_of")}

    def test_readings_attach_beside_the_stored_type_and_nothing_is_hidden(self):
        own, _ = self.seed(1, record_type=dr.NONE)                 # PLX's own invoice
        fit, _ = self.seed(2, record_type="SupplierInvoice")       # a supplier's invoice
        unsure, _ = self.seed(3, record_type=dr.NONE, confidence="medium")
        failed, _ = self.seed(4, record_type=None, status="failed")
        member, _ = self.seed(5, record_type="PackingSlip", member="m1")
        sheet, _ = self.seed(6, record_type="FormulaSheet", held="Attachment")
        before = self.store()
        dry = dr.apply(self.dsn, dry_run=True)
        self.assertEqual((dry["read_objects"], dry["read_as_other_type"]), (5, 4))
        self.assertEqual(self.reading_of(), {})
        got = dr.apply(self.dsn)
        self.assertEqual((got["written"], got["replaced"]), (5, 0))
        self.assertEqual(self.reading_of(), {
            own: ("SupplierInvoice", dr.NONE, True),
            fit: ("SupplierInvoice", "SupplierInvoice", True),
            unsure: ("SupplierInvoice", dr.NONE, False),      # attached, never superseding
            member: ("SupplierInvoice", "PackingSlip", True),
            sheet: ("Attachment", "FormulaSheet", False)})   # a file keeps its own type
        self.assertNotIn(failed, self.reading_of())
        # a view of the stored type reads the superseding type: only the sure readings of
        # another type leave it (``business_views.Reader.hidden``); each stays itself
        self.assertEqual(dr.retyped_ids(self.conn), {own, member})
        # nothing in the store moved: every object, version and live link as it was
        self.assertEqual(self.store(), before)
        self.assertEqual(dr.apply(self.dsn)["written"], 0)   # idempotent
        # and no kept row even locked (an upsert locks every conflicting row before its WHERE
        # skips it: a WAL record per row shipped to the standby, 12-16: 1.1 GB in 8 h)
        self.assertEqual(self.conn.execute(f"SELECT count(*) FROM {dr.TYPES_TABLE} "
                                           "WHERE xmax::text <> '0'").fetchone()[0], 0)
        # a new reading of a document replaces its rows; undo takes it back exactly
        self.conn.execute(f"UPDATE {dr.TABLE} SET record_type = 'SupplierInvoice', "
                          "confidence = 'high' WHERE doc_key = (SELECT doc_key FROM "
                          f"{dr.TYPES_TABLE} WHERE object_id = %s)", (unsure,))
        again = dr.apply(self.dsn)
        self.assertEqual((again["written"], again["replaced"]), (1, 1))
        self.assertEqual(self.reading_of()[unsure], ("SupplierInvoice", "SupplierInvoice", True))
        dr.undo(self.dsn, again["run"])
        self.assertEqual(self.reading_of()[unsure], ("SupplierInvoice", dr.NONE, False))
        dr.undo(self.dsn, got["run"])
        self.assertEqual(self.reading_of(), {})
        self.assertEqual(self.store(), before)

    def test_the_timer_apply_waits_out_a_long_delta_cycle_and_refuses_one_stuck(self):
        """12-19 00:47 UTC: a 62-103 min delta cycle (a 107k-record Portal burst) held the
        delta lock; the apply waited 5 min, refused, and the readings stayed unattached.
        The timer's apply now outlasts such a cycle; a delta stuck past the wait refuses."""
        import psycopg
        self.seed(1, record_type="CertificateOfAnalysis")
        holder = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(holder.close)
        for held_minutes, refused in ((62, False), (dr.APPLY_LOCK_WAIT / 60 + 5, True)):
            holder.execute("SELECT pg_advisory_lock(hashtext('ontology_delta'))")
            clock = [0.0]

            def sleep(s, clock=clock, until=held_minutes * 60):
                clock[0] += s
                if clock[0] >= until:
                    holder.execute("SELECT pg_advisory_unlock_all()")
            with unittest.mock.patch.object(dr.time, "monotonic", lambda: clock[0]), \
                    unittest.mock.patch.object(dr.time, "sleep", sleep):
                if refused:
                    with self.assertRaises(dr.Refused):
                        dr.apply(self.dsn)
                else:
                    self.assertEqual(dr.apply(self.dsn)["dry_run"], False)
            self.assertGreaterEqual(clock[0], min(held_minutes * 60, dr.APPLY_LOCK_WAIT))
            holder.execute("SELECT pg_advisory_unlock_all()")

    def test_the_migration_leaves_the_hide_list_as_it_stood(self):
        self.assertIn("SupplierInvoice:old:1", self.listed())
        self.assertEqual(self.conn.execute(f"SELECT count(*) FROM {dr.UNDO} WHERE run_id = "
                                           "'migration:0126'").fetchone()[0], 0)

    def test_a_rule_row_leaves_the_list_only_when_a_sure_reading_contradicts_it(self):
        """12-15: a read object left the list whatever the reading said, so ~30k objects the
        model ALSO read as PLX's own showed as supplier documents again outside
        ``business_views``. A rule row now leaves only on a high reading that it IS the
        supplier type it is held as."""
        self.conn.execute("DELETE FROM ontology.own_issued_documents WHERE object_id <> "
                          "'SupplierInvoice:old:1'")
        own, _ = self.seed(11, record_type=dr.NONE, listed=True)              # read: PLX's
        theirs, _ = self.seed(12, record_type="SupplierInvoice", side="outside", listed=True)
        # read as no supplier record, issuer misread as outside (an own entity the reading
        # did not know): the reading does not say it is a supplier's document, so it stays
        third, _ = self.seed(15, record_type=dr.NONE, side="outside", listed=True)
        unsure, _ = self.seed(13, record_type="SupplierInvoice", confidence="medium",
                              side="outside", listed=True)
        failed, _ = self.seed(14, record_type=None, status="failed", listed=True)
        everything = {"SupplierInvoice:old:1", own, theirs, third, unsure, failed}
        dry = dr.apply(self.dsn, dry_run=True)
        self.assertEqual((dry["own_issued_retired"], dry["own_issued_listed"]), (1, 0))
        self.assertEqual(self.listed(), everything)
        got = dr.apply(self.dsn)
        self.assertEqual(got["own_issued_retired"], 1)
        self.assertEqual(self.listed(), everything - {theirs})
        self.assertEqual(dr.own_issued_ids(self.conn, ["SupplierInvoice"]), {own})
        self.assertEqual(dr.apply(self.dsn)["own_issued_retired"], 0)   # idempotent
        back = dr.undo(self.dsn, got["run"])
        self.assertEqual(back["own_issued_restored"], 1)
        self.assertEqual(self.listed(), everything)

    def test_every_object_a_sure_reading_says_plx_issued_is_listed_for_every_reader(self):
        """The producer the 12-09 retirement left out: a supplier-typed object read since
        (no rule row) is listed by its reading, so ``own_issued.hidden_ids`` and every SQL
        reader of the list keep it out of supplier documents; an unsure, outside or
        non-supplier-typed reading lists nothing; a re-read that is no longer PLX's lets the
        row go; undo takes back exactly what a run listed; N=1/10/60 lists each once."""
        self.conn.execute("DELETE FROM ontology.own_issued_documents WHERE object_id <> "
                          "'SupplierInvoice:old:1'")
        new_own, key = self.seed(41, record_type=dr.NONE)
        conf, _ = self.seed(42, record_type=dr.NONE, held="SupplierConfirmation")
        self.seed(43, record_type=dr.NONE, confidence="medium")
        self.seed(44, record_type="SupplierInvoice", side="outside")
        self.seed(45, record_type="FormulaSheet", held="Attachment")      # not a supplier type
        got = dr.apply(self.dsn)
        self.assertEqual((got["own_issued_listed"], got["own_issued_unkeyed"]), (2, 0))
        self.assertEqual(self.listed(), {"SupplierInvoice:old:1", new_own, conf})
        row = self.conn.execute("SELECT object_type, content_sha256, evidence FROM "
                                "ontology.own_issued_documents WHERE object_id = %s",
                                (new_own,)).fetchone()
        self.assertEqual(row[0], "SupplierInvoice")
        self.assertEqual(row[1], key[:64])
        self.assertEqual(json.loads(row[2])["run"], got["run"])
        self.assertEqual(dr.status(self.conn)["own_read_unlisted"], 0)
        self.assertEqual(dr.apply(self.dsn)["own_issued_listed"], 0)       # idempotent
        # a later reading says a supplier issued it: the reading's row goes (kept for undo)
        self.conn.execute(f"UPDATE {dr.TABLE} SET issuer = jsonb_set(issuer, '{{side}}', "
                          "'\"outside\"'), record_type = 'SupplierInvoice' WHERE doc_key = %s",
                          (key,))
        reread = dr.apply(self.dsn)
        self.assertEqual(reread["own_issued_retired"], 1)
        self.assertNotIn(new_own, self.listed())
        dr.undo(self.dsn, reread["run"])
        self.assertIn(new_own, self.listed())
        dr.undo(self.dsn, got["run"])
        self.assertEqual(self.listed(), {"SupplierInvoice:old:1"})
        for n_docs in (1, 10, 60):
            self.setUp()
            self.conn.execute("DELETE FROM ontology.own_issued_documents WHERE object_id <> "
                              "'SupplierInvoice:old:1'")
            for n in range(n_docs):
                self.seed(7000 + n, record_type=dr.NONE, links=0)
                self.seed(8000 + n, record_type="SupplierInvoice", side="outside", links=0)
            self.assertEqual(dr.apply(self.dsn)["own_issued_listed"], n_docs)
            self.assertEqual(self.conn.execute(
                "SELECT count(*), count(DISTINCT object_id) FROM ontology.own_issued_documents"
                ).fetchone(), (n_docs + 1, n_docs + 1))

    def test_supplier_facts_leave_out_the_list_and_what_a_reading_says_plx_issued(self):
        from operating.pg import own_issued
        self.conn.execute("DELETE FROM ontology.own_issued_documents WHERE object_id <> "
                          "'SupplierInvoice:old:1'")
        own, _ = self.seed(21, record_type=dr.NONE, listed=True)
        theirs, _ = self.seed(22, record_type="SupplierInvoice", side="outside")
        dr.apply(self.dsn)
        own_issued.forget()
        with unittest.mock.patch.dict("os.environ", {"PLX_ONTOLOGY_PG": "only"}), \
                unittest.mock.patch("operating.pg.config.dsn", return_value=self.dsn), \
                unittest.mock.patch.object(own_issued, "hidden_ids",
                                           side_effect=self.listed):
            got = own_issued.supplier_excluded_ids()
        own_issued.forget()
        self.assertEqual(got, {"SupplierInvoice:old:1", own})
        self.assertNotIn(theirs, got)

    def test_an_apply_reaches_the_supplier_fact_list_at_once_here_and_by_its_mark_elsewhere(self):
        """``read_as_own`` keeps its read: an apply in this process clears it (``forget``);
        an apply by another process moves the mark, so the next check rereads."""
        from operating.pg import own_issued
        self.conn.execute(f"DELETE FROM {dr.TYPES_TABLE}")
        first, _ = self.seed(31, record_type=dr.NONE)
        env = {"PLX_ONTOLOGY_PG": "only"}
        with unittest.mock.patch.dict("os.environ", env), \
                unittest.mock.patch("operating.pg.config.dsn", return_value=self.dsn):
            own_issued.forget()
            self.assertEqual(own_issued.read_as_own(), frozenset())   # nothing applied yet
            dr.apply(self.dsn)                                         # this process
            self.assertEqual(own_issued.read_as_own(), {first})
            second, _ = self.seed(32, record_type=dr.NONE)
            with unittest.mock.patch.object(own_issued, "forget"):    # another process
                dr.apply(self.dsn)
            self.assertEqual(own_issued.read_as_own(), {first})       # kept within the check
            with unittest.mock.patch.object(own_issued, "READ_OWN_S", 0.0):
                self.assertEqual(own_issued.read_as_own(), {first, second})   # mark moved
            own_issued.forget()

    def test_share_attaches_a_stable_subset(self):
        for n in range(1, 41):
            self.seed(n, record_type=dr.NONE, links=1)
        part = dr.apply(self.dsn, share=0.25)
        self.assertTrue(0 < part["written"] < 40, part["written"])
        rest = dr.apply(self.dsn)
        self.assertEqual(rest["written"], 40 - part["written"])
        self.assertEqual(len(self.reading_of()), 40)

    def test_no_row_is_lost_or_doubled_at_1_10_and_60_documents(self):
        for n_docs in (1, 10, 60):
            self.setUp()
            for n in range(n_docs):
                self.seed(1000 + n, record_type=dr.NONE)
                self.seed(5000 + n, record_type="SupplierInvoice")
            before = self.store()
            got = dr.apply(self.dsn)
            self.assertEqual(got["written"], 2 * n_docs)
            self.assertEqual(self.conn.execute(
                f"SELECT count(*), count(DISTINCT object_id) FROM {dr.TYPES_TABLE}"
                ).fetchone(), (2 * n_docs, 2 * n_docs))
            self.assertEqual(self.store(), before)


class LoadTests(_PgCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.conn.execute("CREATE SCHEMA ontology; CREATE TABLE ontology.objects "
                         "(object_id text PRIMARY KEY)")
        _migrate(cls.conn, "0038_own_issued_documents.sql", "0126_document_readings.sql")

    def row(self, status, at, **kw):
        base = {"doc_key": "k", "read_ver": 1, "status": status, "reason": None,
                "model": "m", "route": "local", "kind": "x" if status == "ok" else None,
                "record_type": dr.NONE if status == "ok" else None, "issuer": None,
                "recipient": None, "parties": None, "about": None,
                "confidence": "high" if status == "ok" else None, "why": None,
                "held_as": ["SupplierInvoice"], "text_chars": 1, "local_reading": None,
                "read_at": at}
        return {**base, **kw}

    def test_a_failed_reading_never_replaces_a_read_one(self):
        dr.load(self.conn, [self.row("ok", "2026-12-08T01:00:00+00:00")])
        dr.load(self.conn, [self.row("failed", "2026-12-09T01:00:00+00:00",
                                     reason="no_answer")])
        self.assertEqual(self.conn.execute(f"SELECT status FROM {dr.TABLE}").fetchone()[0],
                         "ok")
        with self.assertRaises(ValueError):
            dr.load(self.conn, [self.row("maybe", "2026-12-09T01:00:00+00:00")])

    def test_the_timer_reads_again_only_what_the_model_gave_nothing_for(self):
        at = "2026-12-09T02:00:00+00:00"
        dr.load(self.conn, [
            self.row("ok", at, doc_key="read", read_ver=dr.READ_VER),
            self.row("failed", at, doc_key="bad-quote", reason="unverified_quote",
                     read_ver=dr.READ_VER),
            self.row("failed", at, doc_key="no-answer", reason="no_answer",
                     read_ver=dr.READ_VER),
            self.row("ok", at, doc_key="old-version", read_ver=dr.READ_VER - 1)])
        got = dr.read_before(self.conn)
        self.assertTrue({"read", "bad-quote"} <= got)
        self.assertFalse({"no-answer", "old-version"} & got)


if __name__ == "__main__":
    unittest.main()
