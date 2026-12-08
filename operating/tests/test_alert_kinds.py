"""The alert registry obeys its rule, covers every alert type, and decides My work."""

import unittest

from operating import alert_kinds as ak
from operating.briefing import EVENT_TYPES


class Registry(unittest.TestCase):

    def test_on_by_default_only_when_measured_at_the_bar_and_actionable(self):
        for t in ak.registry()["types"]:
            with self.subTest(t["type"]):
                self.assertIn(t["default"], ("on", "off"))
                if t.get("retired"):
                    self.assertEqual(t["default"], "off", "a retired type is always off")
                    self.assertFalse(t["home"], "a retired type never reaches My work")
                    self.assertTrue(str(t.get("retired_reason", "")).strip(),
                                    "a retired type states why")
                if t["default"] == "on":
                    p = t["precision"]
                    self.assertIsNotNone(p, "an unmeasured type is off")
                    self.assertTrue(ak.passes_bar(p),
                                    f"{t['type']} must have >=0.90 on >=15 or 1.00 on >=1 live: {p}")
                    # an alert must be actionable; a data-health or weekly-trend type is
                    # a page entry (Data health, Weekly review), never an alert
                    if ak.surface(t["kind"]) == "alert":
                        self.assertTrue(t["actionable"])
                    else:
                        self.assertFalse(t["home"], "a page entry never reaches My work")
                if t["home"]:
                    self.assertEqual(t["default"], "on", "My work needs default on")
                    self.assertEqual(ak.surface(t["kind"]), "alert", "My work holds alerts")
                if t["precision"] is not None:
                    self.assertTrue({"value", "checked", "on", "source"} <= set(t["precision"]))
                    # a measurement stating its judged count agrees with its precision
                    if "correct" in t["precision"]:
                        p = t["precision"]
                        self.assertLessEqual(p["correct"], p["checked"])
                        self.assertAlmostEqual(p["value"], p["correct"] / p["checked"],
                                               places=3)
                else:
                    # every type carries a measurement or says why it has none yet
                    self.assertTrue(str(t.get("unmeasured", "")).startswith(
                        "not measurable yet: "), "an unmeasured type states why")

    def test_every_alert_type_has_one_entry_and_a_known_kind(self):
        types = [t["type"] for t in ak.registry()["types"]]
        self.assertEqual(len(types), len(set(types)))
        self.assertEqual(set(EVENT_TYPES) - set(types), set())
        kinds = {k["kind"] for k in ak.registry()["kinds"]}
        for t in ak.registry()["types"]:
            self.assertIn(t["kind"], kinds, t["type"])
        # the merge: dozens of detector types, about eighteen alert kinds (plus the model's)
        alerts = [k for k in ak.registry()["kinds"] if k["surface"] == "alert"
                  and k["kind"] != "model_alert"]
        self.assertLessEqual(len(alerts), 21)
        self.assertGreater(len(types), 3 * len(alerts))

    def test_data_health_and_trends_never_reach_my_work(self):
        for t in ak.registry()["types"]:
            if ak.surface(t["kind"]) != "alert":
                self.assertFalse(t["home"], t["type"])

    def test_unknown_types_fail_closed(self):
        import copy
        from unittest import mock

        self.assertFalse(ak.default_on("no_such_type"))
        self.assertFalse(ak.home("no_such_type"))
        self.assertIsNone(ak.kind_of("no_such_type"))
        # a retired type stays closed even if named in reader_on
        for name in ("chase_escalating", "party_chase_unanswered"):
            self.assertTrue(ak.retired(name), name)
            self.assertFalse(ak.shown(name, reader_on=[name]), name)
            self.assertFalse(ak.home(name), name)
        # restored active-off types may be switched on in Watching, never on My work
        for name in ("po_due", "eta_slipped", "vendor_no_reply", "customer_order_at_risk"):
            self.assertFalse(ak.retired(name), name)
            self.assertFalse(ak.default_on(name), name)
            self.assertTrue(ak.shown(name, reader_on=[name]), name)
            self.assertFalse(ak.home(name), name)
        # a reader may switch a non-retired off type on for Watching, never for My work
        sample = copy.deepcopy(dict(ak._types()["party_chase_unanswered"]))
        sample.pop("retired", None)
        sample["default"] = "off"
        sample["home"] = False
        with mock.patch.object(ak, "_types", return_value={**ak._types(), "party_chase_unanswered": sample}):
            self.assertTrue(ak.shown("party_chase_unanswered", reader_on=["party_chase_unanswered"]))
            self.assertFalse(ak.home("party_chase_unanswered"))

    def test_restored_alert_kinds_are_active_and_not_leaked_to_home(self):
        """The 4 restored operational alert kinds (po_due, eta_slipped, vendor_no_reply,
        customer_order_at_risk) are active (non-retired) and available in Watching, while
        remaining off by default until post-fix live precision is hand-verified."""
        from operator_api import page_sql
        four = {"po_due", "eta_slipped", "vendor_no_reply", "customer_order_at_risk"}
        self.assertEqual({t["type"] for t in ak.registry()["types"] if ak.suggested(t["type"])},
                         set())
        self.assertFalse(ak.suggested("no_such_type"))
        self.assertFalse(ak.suggested("po_undated"))
        plain, cards = page_sql.alert_types(), page_sql.alert_types(suggestions=True)
        self.assertFalse(four & set(plain))
        self.assertFalse(four & set(cards))
        for name in four:
            self.assertFalse(ak.retired(name), name)
            self.assertFalse(ak.default_on(name) or ak.home(name), name)
            self.assertTrue(ak.shown(name, reader_on=[name]), name)

    def test_every_active_non_retired_type_is_on_or_restored_pending_recheck(self):
        """Every kept (non-retired) alert type in the registry is either hand-verified ON
        or one of the 4 restored operational types pending post-fix live re-check."""
        restored_off = {"po_due", "eta_slipped", "vendor_no_reply", "customer_order_at_risk",
                        "model_alert"}   # the model's alerts: off until measured, opt-in
        active = [t for t in ak.registry()["types"] if not t.get("retired")]
        off = {t["type"] for t in active if t["default"] != "on"}
        self.assertEqual(off, restored_off, f"unexpected active OFF types: {off - restored_off}")
        self.assertGreaterEqual(len(active), 43)

    def test_the_design_decisions_hold(self):
        for name in ("needs_my_reply", "po_late", "lot_on_hold", "lot_near_expiry",
                     "certificate_expiring", "duplicate_supplier_payment",
                     "duplicate_supplier_invoice", "customer_credits_rising",
                     "statement_difference", "blocked_account_activity", "inventory_adjustment",
                     "gl_posting_errors", "recurring_task_missed", "negative_margin",
                     "overdue_receivable", "shipped_not_invoiced", "stock_out_risk",
                     "production_late", "customer_order_late", "unit_cost_jump"):
            self.assertTrue(ak.home(name), name)
        for name in ("duplicate_party_candidate", "key_field_missing", "duplicate_customer_order",
                     "source_stale", "customer_paying_slower", "early_pay_discount_missed",
                     "labour_overtime_spike", "promise_date_slip", "mc_task_stuck",
                     "mc_approval_pending"):
            self.assertTrue(ak.default_on(name) and not ak.home(name), name)
        for name in ("po_undated", "reorder_soon", "slow_moving_stock",
                     "party_chase_unanswered", "commitment_missed", "expedite_unanswered",
                     "approval_waiting", "chase_escalating", "watcher_attention",
                     "commitment_due", "priority_order_unfilled",
                     "label_change", "planner_task_overdue", "rd_project",
                     "customer_order_slower_than_usual"):
            self.assertFalse(ak.default_on(name), name)
            self.assertTrue(ak.retired(name), name)
        self.assertEqual(ak.kind_of("teams_unanswered_ask"), "reply_owed")
        self.assertEqual(ak.kind_of("duplicate_supplier_payment"), "duplicate_payable")


class OffMeansNothing(unittest.TestCase):
    """An off type yields nothing on any reader surface unless the reader switched it on."""

    def _with_active_off(self, name: str):
        import copy
        from unittest import mock
        reg = copy.deepcopy(ak.registry())
        for t in reg["types"]:
            if t["type"] == name:
                t.pop("retired", None)
                t["default"] = "off"
                t["home"] = False
        by_type = {t["type"]: t for t in reg["types"]}
        return mock.patch.multiple(ak, registry=mock.Mock(return_value=reg),
                                   _types=mock.Mock(return_value=by_type))

    def inbox(self):
        def gap(n, kind, summary):
            return {"id": f"g{n}", "kind": kind, "state": "open", "object_id": f"PurchaseOrder:{n}",
                    "object_type": "PurchaseOrder", "summary": summary, "citations": [],
                    "follow_up": {}, "first_seen": "2026-11-01", "last_seen": "2026-11-08"}
        return {"status": "read", "as_of": "2026-11-08", "complete": True,
                "gaps": [gap(1, "party_chase_unanswered", "PO-1 was chased 4 times"),
                         gap(2, "lot_on_hold", "Batch 7 is on hold")]}

    def test_briefing_items_and_digest_leave_off_types_out(self):
        from operating import briefing as bf
        routing = bf.Routing(basis="fixture", everything=True)
        with self._with_active_off("party_chase_unanswered"):
            built = bf.build(self.inbox(), routing=routing, hidden=None, last_visit=None)
            types = [i["event_type"] for i in built["items"]]
            self.assertNotIn("party_chase_unanswered", types)
            self.assertIn("lot_on_hold", types)
            self.assertNotIn("PO-1 was chased", bf.digest_text(built, first_name="Sam"))
            on = bf.build(self.inbox(), routing=routing, hidden=None, last_visit=None,
                          enabled=["party_chase_unanswered"])
            self.assertIn("party_chase_unanswered", [i["event_type"] for i in on["items"]])

    def test_every_reader_read_of_the_inbox_filters_off_types(self):
        # agent tools (mcp_server), alerts (watch), the record workspace and the briefing all
        # read through proactive_engine.read_inbox, whose default leaves off types out; only
        # the Late POs at-risk panel asks for them, by name
        import re
        from pathlib import Path
        root = Path(__file__).resolve().parents[2]
        split = [str(p.relative_to(root)) for pattern in ("operating/mcp_server_*.py",
                                                           "operator_api/backend_*.py")
                 for p in sorted(root.glob(pattern))]
        for path in ("operating/mcp_server.py", "operator_api/watch.py",
                     "operating/briefing.py", "operator_api/backend.py",
                     "operator_api/answers.py", "operator_api/page_parts.py",
                     "operator_api/briefing_view.py", "operator_api/serving.py", *split):
            text = (root / path).read_text(encoding="utf-8")
            for m in re.finditer(r"include_off=True", text):
                line = text[text.rfind("\n", 0, m.start()) + 1:text.find("\n", m.end())]
                self.assertIn("AT_RISK_KINDS", line, f"{path}: {line.strip()}")
        with self._with_active_off("party_chase_unanswered"):
            self.assertIn("party_chase_unanswered", ak.off_gap_kinds())
            self.assertNotIn("party_chase_unanswered", ak.off_gap_kinds(["party_chase_unanswered"]))
        self.assertIn("party_chase_unanswered", ak.off_gap_kinds(["party_chase_unanswered"]))  # retired stays off
        self.assertIn("chase_escalating", ak.off_gap_kinds(["chase_escalating"]))  # retired stays off
        self.assertNotIn("late_po", ak.off_gap_kinds())


class PrecisionSample(unittest.TestCase):
    """scripts/alert_precision_sample.py: draw from a served run, write the judgement back."""

    def setUp(self):
        import copy
        import csv
        import json
        import shutil
        import tempfile
        from pathlib import Path
        self.csv, self.json = csv, json
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        reg = copy.deepcopy(ak.registry())
        # Synthesize two unretired unmeasured off types in the test copy of the registry
        # (the live registry has 100% of active types measured and ON)
        self.off = []
        for t in reg["types"]:
            if len(self.off) >= 2:
                break
            if t.get("retired") and EVENT_TYPES.get(t["type"], {}).get("kinds"):
                t.pop("retired", None)
                t.pop("retired_reason", None)
                t["default"] = "off"
                t["home"] = False
                t["precision"] = None
                t["unmeasured"] = "not measurable yet: test fixture"
                self.off.append(t["type"])
        self.on = next(t["type"] for t in reg["types"] if t["default"] == "on")
        self.reg_path = self.tmp / "kinds.json"
        self.reg_path.write_text(json.dumps(reg), encoding="utf-8")
        gaps = []
        for n, name in enumerate(self.off):
            kind = EVENT_TYPES[name]["kinds"][0]
            for i in range(20 if n == 0 else 4):
                gaps.append({"id": f"{name}-{i}", "kind": kind, "object_id": f"O{i}",
                             "summary": f"s{i}", "groups": [[[f"h{n}-{i}", f"O{i}", []]]]})
        gaps.append({"id": "on-1", "kind": EVENT_TYPES[self.on]["kinds"][0],
                     "groups": [[["x"]]]})
        self.run = self.tmp / "run.json"
        self.run.write_text(json.dumps({"gaps": gaps}), encoding="utf-8")

    def _main(self, *argv):
        import contextlib
        import importlib.util
        import io
        from pathlib import Path
        spec = importlib.util.spec_from_file_location(
            "aps", Path(__file__).resolve().parents[2] / "scripts" / "alert_precision_sample.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return mod.main(list(argv))

    def _sample(self, seed="3"):
        out = self.tmp / f"j{seed}.tsv"
        self.assertEqual(self._main("sample", "--run", str(self.run), "--out", str(out),
                                    "--seed", seed, "--registry", str(self.reg_path)), 0)
        with out.open(encoding="utf-8", newline="") as fh:
            return out, list(self.csv.DictReader(fh, delimiter="\t"))

    def _judge(self, path, rows, correct_of):
        with path.open("w", encoding="utf-8", newline="") as fh:
            w = self.csv.DictWriter(fh, list(rows[0]), delimiter="\t", lineterminator="\n")
            w.writeheader()
            seen = {}
            for r in rows:
                k = seen[r["type"]] = seen.get(r["type"], 0) + 1
                w.writerow({**r, "judgement": "y" if k <= correct_of[r["type"]] else "n"})

    def _precision_of(self, name):
        reg = {t["type"]: t for t in self.json.loads(self.reg_path.read_text())["types"]}
        return reg[name]

    def test_sample_is_seeded_fifteen_per_off_type_with_cited_evidence(self):
        _, a = self._sample("3")
        _, b = self._sample("3")
        self.assertEqual(a, b)
        counts = {n: sum(r["type"] == n for r in a) for n in self.off}
        self.assertEqual(counts, {self.off[0]: 15, self.off[1]: 4})
        self.assertNotIn(self.on, {r["type"] for r in a})
        self.assertTrue(all(r["evidence"].startswith("h") and r["judgement"] == "" for r in a))
        _, c = self._sample("4")
        self.assertNotEqual([r["id"] for r in a], [r["id"] for r in c])

    def test_apply_writes_precision_and_never_turns_a_type_on(self):
        path, rows = self._sample()
        self._judge(path, rows, {self.off[0]: 15, self.off[1]: 4})
        self.assertEqual(self._main("apply", "--judged", str(path), "--source", "t",
                                    "--on", "2026-11-14", "--registry", str(self.reg_path)), 0)
        got = self._precision_of(self.off[0])
        self.assertEqual(got["precision"], {"value": 1.0, "checked": 15, "correct": 15,
                                            "on": "2026-11-14", "source": "t"})
        self.assertEqual(got["default"], "off")   # measured at the bar, still a decision
        self.assertIsNone(self._precision_of(self.off[1])["precision"])   # n=4 < MIN_CHECKED
        self.assertEqual(self._precision_of(self.on)["default"], "on")

    def test_apply_turns_off_an_on_type_that_measures_below_the_bar(self):
        path, rows = self._sample()
        reg = self.json.loads(self.reg_path.read_text())
        t = next(t for t in reg["types"] if t["type"] == self.off[0])
        t.update(default="on", home=True, actionable=True)
        self.reg_path.write_text(self.json.dumps(reg))
        self._judge(path, rows, {self.off[0]: 13, self.off[1]: 0})   # 13/15 = 0.867
        self._main("apply", "--judged", str(path), "--source", "t",
                   "--registry", str(self.reg_path))
        got = self._precision_of(self.off[0])
        self.assertEqual((got["default"], got["home"], got["precision"]["value"]),
                         ("off", False, 0.867))

    def test_apply_refuses_unknown_type_or_judgement_and_writes_nothing(self):
        path, rows = self._sample()
        before = self.reg_path.read_text()
        for bad in ({"type": "no_such_type"}, {"judgement": "maybe"}):
            with self.subTest(bad=bad):
                self._judge(path, rows, {self.off[0]: 15, self.off[1]: 4})
                lines = path.read_text().splitlines()
                cells, head = lines[1].split("\t"), lines[0].split("\t")
                for k, v in bad.items():
                    cells[head.index(k)] = v
                lines[1] = "\t".join(cells)
                path.write_text("\n".join(lines) + "\n")
                self.assertEqual(self._main("apply", "--judged", str(path), "--source", "t",
                                            "--registry", str(self.reg_path)), 2)
                self.assertEqual(self.reg_path.read_text(), before)


class VendorNoReplyPrecision(unittest.TestCase):
    """vendor_no_reply suppresses sibling/re-subjected vendor replies and skips draft POs."""

    def _make_store(self):
        import sqlite3
        from types import SimpleNamespace

        conn = sqlite3.connect(":memory:")
        conn.executescript(
            """
            CREATE TABLE objects (
                object_id TEXT PRIMARY KEY,
                object_type TEXT,
                audience_key TEXT
            );
            CREATE TABLE object_values (
                object_id TEXT,
                property TEXT,
                value TEXT,
                superseded_at TEXT
            );
            """
        )
        links = []

        def add_po(oid: str, po_number: str, status: str = "open"):
            conn.execute("INSERT INTO objects VALUES (?, 'PurchaseOrder', 'erp:bc')", (oid,))
            conn.execute("INSERT INTO object_values VALUES (?, 'po_number', ?, NULL)", (oid, po_number))
            conn.execute("INSERT INTO object_values VALUES (?, 'status', ?, NULL)", (oid, status))

        def add_mail(oid: str, conv: str, sender: str, to_addrs: list[str], sent_at: str,
                     subject: str, preview: str, po_links: list[str] | None = None):
            import json
            conn.execute("INSERT INTO objects VALUES (?, 'Email', 'mail:buyer')", (oid,))
            for prop, val in (
                ("conversation_id", conv),
                ("sender", sender),
                ("to_addresses", json.dumps(to_addrs)),
                ("sent_at", sent_at),
                ("subject", subject),
                ("body_preview", preview),
            ):
                conn.execute("INSERT INTO object_values VALUES (?, ?, ?, NULL)", (oid, prop, val))
            for po in po_links or ():
                links.append({"from_object": oid, "to_object": po, "tier": "verified"})

        st = SimpleNamespace(
            conn=conn,
            links=lambda _types, held=False: list(links),
            versions=lambda objects: [{"object_id": o, "source_id": o} for o in objects],
        )
        return st, add_po, add_mail

    def test_sibling_thread_reply_and_draft_po_collisions_are_suppressed(self):
        from datetime import date
        from types import SimpleNamespace
        from operating import proactive_events as ev

        st, add_po, add_mail = self._make_store()
        # PO-100: genuine unanswered request -> should fire
        add_po("PurchaseOrder:open1", "PO-100", "open")
        add_mail(
            "Email:m1", "conv-1", "buyer@company.com", ["sales@vendor-a.com"],
            "2026-11-01T10:00:00Z", "PO-100 ETA request",
            "Please confirm the delivery date for PO-100.", ["PurchaseOrder:open1"],
        )
        # PO-200: vendor replied on a re-subjected sibling thread -> should be suppressed
        add_po("PurchaseOrder:open2", "PO-200", "open")
        add_mail(
            "Email:m2a", "conv-2a", "buyer@company.com", ["orders@chemsynergy.example"],
            "2026-11-01T10:00:00Z", "PO-200 delivery?",
            "Can you confirm the ETA for PO-200?", ["PurchaseOrder:open2"],
        )
        add_mail(
            "Email:m2b", "conv-2b", "shipping@chemsynergy.example", ["buyer@company.com"],
            "2026-11-03T14:00:00Z", "Shipment confirmation - PO-200",
            "PO-200 ships Friday.", ["PurchaseOrder:open2"],
        )
        # PO-300: open PO whose po_number collides with a draft PO -> should be skipped
        add_po("PurchaseOrder:open3", "PO-300", "open")
        add_po("PurchaseOrder:draft3", "PO-300", "draft")
        add_mail(
            "Email:m3", "conv-3", "buyer@company.com", ["sales@vendor-c.com"],
            "2026-11-01T10:00:00Z", "PO-300 status",
            "Please confirm delivery date for PO-300.", ["PurchaseOrder:open3"],
        )
        # DRAFT-400: draft-prefixed PO number -> should be skipped
        add_po("PurchaseOrder:open4", "DRAFT-400", "open")
        add_mail(
            "Email:m4", "conv-4", "buyer@company.com", ["sales@vendor-d.com"],
            "2026-11-01T10:00:00Z", "DRAFT-400 status",
            "Please confirm delivery date for DRAFT-400.", ["PurchaseOrder:open4"],
        )

        people = SimpleNamespace(
            unavailable=None,
            internal=("company.com",),
            unit_clear=lambda _k: True,
            identity_clear=lambda _a: True,
        )
        orders = {
            "PurchaseOrder:open1": ("order:1", "open"),
            "PurchaseOrder:open2": ("order:2", "open"),
            "PurchaseOrder:open3": ("order:3", "open"),
            "PurchaseOrder:draft3": ("order:3d", "draft"),
            "PurchaseOrder:open4": ("order:4", "open"),
        }

        def make_gap(kind, detector, obj_id, obj_type, basis, **kw):
            return {"kind": kind, "detector": detector, "object_id": obj_id,
                    "object_type": obj_type, "basis": basis, "follow_up": {}, **kw}

        from unittest import mock
        with mock.patch.object(ev.ostore, "removed_at_sql", return_value="0"):
            out = ev.vendor_no_reply(
                st, date(2026, 11, 20),
                gap=make_gap,
                cites=lambda rows: rows,
                result=lambda gaps, not_evaluated=None, **kw: {
                    "gaps": gaps, "not_evaluated": dict(not_evaluated or {}), **kw,
                },
                people=people,
                orders=orders,
            )
        fired = [g["object_id"] for g in out["gaps"]]
        self.assertEqual(fired, ["PurchaseOrder:open1"])
        self.assertEqual(out["coverage"]["conversations"].get("answered_sibling_thread"), 1)
        self.assertEqual(out["not_evaluated"].get("draft_po_number"), 2)


if __name__ == "__main__":
    unittest.main()
