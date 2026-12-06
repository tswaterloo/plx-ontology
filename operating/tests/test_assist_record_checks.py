"""Record checks as Assist matters (``operating.assist_record_checks``): which PO and QC
findings open a matter, whose work each is (learned from the mailboxes holding the evidence and
who sent the PO; never a guess), the dedupe against matters already covering the act, the
verdicts that keep them true, and a failed read leaving them unverified (never closed). Also
the AP match the invoice check rests on (``purchasing_loop``): an invoice filed under the other
system's number or supplier copy is in AP.

Evidence: isolated-fixture."""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace
import unittest
from unittest import mock

from operating import assist_record_checks as rc
from operating import needs_rank as nr
from operating import purchasing_loop as pl
from operating import schedule_productivity as sp

TODAY = date(2026, 12, 2)
PORTAL = "api://public.app_purchase_order/%7B%22id%22%3A%22cmw-5950%22%7D@v1"
ROSS, ERIN_BOX, OTHER = "oid-ross", "oid-erin", "oid-other"


def _ev(po, kind, said, quote, *, mailbox=ROSS, n=1, key=None, date_=None, **kw):
    row = {"message_key": key or f"mk-{kind}-{n}", "n": n, "po_handle": po, "kind": kind,
           "event_date": date_, "quote": quote, "cited_in": "message", "attachment": "",
           "attachment_handle": "", "confidence": "high", "said_at": f"{said}T15:00:00+00:00",
           "handle": f"graph-mail://{mailbox}/{key or kind}-{n}@x", "mailbox": mailbox,
           "sender": "Erin <erin@supplier.example>", "subject": "Re: PO", "eta_means": "ship",
           "supplier_ref": "", "carrier": "", "tracking": "", "bol": "", "invoice_number": "",
           "amount": None, "currency": ""}
    row.update(kw)
    return row


class People:
    """``assist_matters.People`` stand-in: staff ids and their names' addresses."""
    ids = frozenset({ROSS, ERIN_BOX, OTHER})

    def person(self, handle):
        return {"luis": ROSS, "ross@petra.example": ROSS}.get(str(handle).lower())


def _po(handle=PORTAL, number="PO100873", supplier_po="PO5950", order="2026-11-01"):
    return {"handle": handle, "po_number": number, "supplier_po_number": supplier_po,
            "supplier": "Harbor Cartons", "order_date": order, "status": "open",
            "source_systems": "filemaker,portal"}


def _report(pos, events):
    return pl.build_purchasing_loop(purchase_orders=pos, events=events, as_of=TODAY,
                                    events_status="ok")


class PoFindings(unittest.TestCase):
    def test_shipped_and_invoiced_mail_ahead_of_records_open_update_and_ap_checks(self):
        events = [_ev(PORTAL, "shipped", "2026-11-28", "shipped today, tracking 1Z99",
                      date_="2026-11-28", tracking="1Z99"),
                  _ev(PORTAL, "invoiced", "2026-11-28", "Invoice 113704", n=2,
                      invoice_number="113704")]
        found = rc.po_findings(_report([_po()], events), events)
        by = {f.finding: f for f in found}
        self.assertEqual(set(by), {"po_update", "invoice_no_ap"})
        self.assertEqual(by["po_update"].check["step"], "prepare")
        self.assertTrue(by["po_update"].check["update_key"])
        self.assertEqual(by["po_update"].links[0]["href"], "/po/PO100873")
        self.assertIn("1Z99", by["po_update"].detail)
        # every evidence message with each of its copies, so the owner's own copy is cited
        self.assertEqual(set(by["invoice_no_ap"].evidence), {"mk-invoiced-2"})

    def test_ap_invoice_under_the_other_systems_number_and_supplier_copy_is_in_ap(self):
        """12-02: Sage files the invoice under 5433 and its own vendor copy; the Portal PO is
        PO100368 / PO5433. The invoice is in AP: no check, the step says recorded."""
        po = {**_po(number="PO100368", supplier_po="PO5433"), "supplier_handle": "bc://v/portal",
              "supplier_party": ["bc://v/portal", "bc://v/sage"]}
        events = [_ev(PORTAL, "invoiced", "2026-11-16", "Invoice 47162643",
                      invoice_number="47162643")]
        filed = {"handle": "api://sage.ap/1", "supplier": "BRENNTAG CANADA INC (EFT)",
                 "supplier_handle": "bc://v/sage", "document_number": "47162643",
                 "document_type": "invoice", "document_date": "2026-11-16", "po_number": "5433"}
        rep = pl.build_purchasing_loop(purchase_orders=[po, _po(handle="po:other", number="PO1")],
                                       supplier_invoices=[filed], events=events, as_of=TODAY)
        item = rep.items[0]
        self.assertEqual(item.invoice_numbers, ("47162643",))
        self.assertFalse(any(u.flag == "invoice_no_ap" for u in item.updates))
        # the mail's invoice number alone, filed under no PO, of the same supplier: in AP
        unlinked = {**filed, "po_number": None}
        rep = pl.build_purchasing_loop(purchase_orders=[po, _po(handle="po:other", number="PO1")],
                                       supplier_invoices=[unlinked], events=events, as_of=TODAY)
        self.assertEqual(rep.items[0].invoice_numbers, ("47162643",))
        # the same number at another supplier, or a longer number, is not this PO's
        elsewhere = {**filed, "supplier": "Lee & Martin", "supplier_handle": "bc://v/lm",
                     "po_number": "54331"}
        rep = pl.build_purchasing_loop(purchase_orders=[po, _po(handle="po:other", number="PO1")],
                                       supplier_invoices=[elsewhere], events=events, as_of=TODAY)
        self.assertEqual(rep.items[0].invoice_numbers, ())
        self.assertTrue(any(u.flag == "invoice_no_ap" for u in rep.items[0].updates))

    def test_an_invoice_check_waits_for_a_current_reading(self):
        from operating import purchasing_events as pe
        old = [_ev(PORTAL, "invoiced", "2026-11-28", "Invoice 113704", invoice_number="113704",
                   read_ver=pe.READ_VER - 1)]
        found = rc.po_findings(_report([_po()], old), old)
        self.assertEqual([f.finding for f in found], ["awaiting_reread"])
        with mock.patch.object(rc, "_senders", return_value={}), \
                mock.patch.object(rc, "_threads", return_value={}), \
                mock.patch.object(rc, "_open_threads", return_value=set()), \
                mock.patch.object(rc, "_cited_elsewhere", return_value=set()):
            rows, counts = rc.plan(None, People(), found, old)
        self.assertEqual((rows, counts["found"]), ([], {"awaiting_reread": 1}))

    def test_a_proforma_is_never_the_bill(self):
        """12-02: 4 of 8 "invoice not in AP" were proforma invoices AP had prepaid. A PI is
        its own step: no AP check, the invoiced step says no invoice yet and cites it."""
        pf = [_ev(PORTAL, "proforma", "2026-11-20", "PI No.: FS-2026111701",
                  invoice_number="FS-2026111701")]
        rep = _report([_po()], pf)
        self.assertFalse([f for f in rc.po_findings(rep, pf) if f.finding == "invoice_no_ap"])
        step = next(s for s in rep.items[0].lifecycle if s.step == "invoiced")
        self.assertEqual(step.state, "missing")
        self.assertIn("proforma invoice (FS-2026111701)", step.detail)
        self.assertEqual(len(step.citations), 1)
        from operating import purchasing_events as pe
        kept, dropped = pe.checked({"events": [{"po": "P1", "kind": "proforma", "quote":
                                                "PI No.: FS-2026111701", "invoice_number":
                                                "FS-2026111701"}]},
                                   [{"handle": PORTAL, "po_number": "PO100568"}],
                                   {"message": "PI No.: FS-2026111701 attached", "subject": ""})
        self.assertEqual([k["kind"] for k in kept], ["proforma"])

    def test_only_readings_that_read_an_invoice_are_read_again(self):
        from operating import purchasing_events as pe
        seen = []

        class Pg:
            def execute(self, sql, params=None):
                seen.append(sql)
                rows = [("k1", ["po://h@0000000000000001-1"])] if "FROM biz.emails e WHERE " \
                    "cardinality(e.records)" in sql else []
                return SimpleNamespace(fetchall=lambda: rows, fetchone=lambda: (False,))
        from datetime import datetime, timezone
        pe.candidates(Pg(), since=datetime(2026, 9, 1, tzinfo=timezone.utc),
                      until=datetime(2026, 12, 3, tzinfo=timezone.utc), covered=1,
                      pos=[{"handle": "po://h@0000000000000001-2", "po_number": "PO100568"}])
        due = seen[-1]
        self.assertIn(f"r.read_ver >= {pe.READ_VER}", due)
        self.assertIn("r.read_ver = 2 AND NOT (r.events @> '[{\"kind\": \"invoiced\"}]'", due)

    def test_a_mail_linked_to_an_earlier_version_of_the_po_is_still_its_candidate(self):
        """12-05: a Portal load moved every Portal PO handle's version while the mail's
        record links kept the old one: 2,457 candidate links over 102 days, 6,098 by record.
        A link is the PO's by record (its current handle given), another record's never."""
        from operating import purchasing_events as pe

        class Pg:
            def execute(self, sql, params=None):
                if "FROM biz.emails e WHERE cardinality(e.records)" in sql:
                    rows = [("k1", ["po://a@00000000000000a1-1"]), ("k2", ["po://ab@00000000000000a1-1", "x://y"]),
                            ("k3", ["po://a@00000000000000a2-9", "po://b"])]
                elif "GROUP BY 1 ORDER BY 3 DESC" in sql:
                    rows = [(k, [f"m/{k}"], datetime(2026, 11, 1, tzinfo=timezone.utc), "", "",
                             "", [], False, True, f"m/{k}", "") for k in sorted(params["k"])]
                else:
                    rows = []
                return SimpleNamespace(fetchall=lambda: rows, fetchone=lambda: (False,))
        from datetime import datetime, timezone
        got = pe.candidates(Pg(), since=datetime(2026, 9, 1, tzinfo=timezone.utc),
                            until=datetime(2026, 12, 3, tzinfo=timezone.utc), covered=1,
                            pos=[{"handle": "po://a@00000000000000a3-2", "po_number": "PO100568"},
                                 {"handle": "po://b@00000000000000a3-2", "po_number": "PO100569"}],
                            stored=False)
        self.assertEqual({m["key"]: m["candidates"] for m in got},
                         {"k1": ["po://a@00000000000000a3-2"], "k3": ["po://a@00000000000000a3-2", "po://b@00000000000000a3-2"]})

    def test_chase_only_when_the_supplier_date_passed_with_no_update_since(self):
        eta = _ev(PORTAL, "eta", "2026-11-10", "ships Nov 20", date_="2026-11-20")
        found = rc.po_findings(_report([_po()], [eta]), [eta])
        chase = [f for f in found if f.finding == "po_chase"]
        self.assertEqual(len(chase), 1)
        self.assertEqual(chase[0].check["step"], "chase")
        self.assertEqual(chase[0].due_at.date(), date(2026, 11, 20))
        self.assertIn("12 days ago", chase[0].detail)
        later = _ev(PORTAL, "acknowledged", "2026-11-25", "we are on it", n=2)
        found = rc.po_findings(_report([_po()], [eta, later]), [eta, later])
        self.assertFalse([f for f in found if f.finding == "po_chase"])

    def test_cardinality_no_finding_lost_or_doubled(self):
        for n in (1, 10, 60):
            pos, events = [], []
            for i in range(n):
                h = f"api://public.app_purchase_order/%7B%22id%22%3A%22po-{i}%22%7D@v1"
                pos.append(_po(handle=h, number=f"PO1{i:05d}", supplier_po=None))
                events.append(_ev(h, "shipped", "2026-11-28", f"shipped {i}", key=f"k{i}",
                                  date_="2026-11-28", tracking=f"T{i}"))
            found = rc.po_findings(_report(pos, events), events)
            subjects = [f.subject for f in found if f.finding == "po_update"]
            self.assertEqual(len(subjects), n)
            self.assertEqual(len(set(subjects)), n)


class Owners(unittest.TestCase):
    def _f(self, copies):
        return rc.Finding("po_update", PORTAL, "s", "t", "d", basis_at=None,
                          evidence={k: [rc.Copy(f"h-{k}-{b}", b) for b in boxes]
                                    for k, boxes in copies.items()})

    def test_the_po_sender_who_holds_the_evidence_owns_it(self):
        f = self._f({"m1": [ROSS, OTHER]})
        self.assertEqual(rc.po_owner(f, People(), {}, [ROSS]), (ROSS, ""))
        self.assertEqual(rc._own_handles(f, ROSS), [f"h-m1-{ROSS}"])

    def test_one_holder_owns_it_and_a_tie_or_no_staff_mailbox_opens_nothing(self):
        self.assertEqual(rc.po_owner(self._f({"m1": [OTHER]}), People(), {}, [ROSS])[0], OTHER)
        who, why = rc.po_owner(self._f({"m1": [ROSS, OTHER]}), People(), {}, [])
        self.assertIsNone(who)
        self.assertIn("2 people", why)
        who, why = rc.po_owner(self._f({"m1": ["shared-box"]}), People(), {}, [])
        self.assertIsNone(who)
        self.assertIn("no staff mailbox", why)
        # the tie broken by who wrote the PO's mail
        self.assertEqual(rc.po_owner(self._f({"m1": [ROSS, OTHER]}), People(),
                                     {"m1": [OTHER]}, [])[0], OTHER)

    def test_batch_owner_by_the_names_the_batch_states(self):
        f = rc.Finding("qc_hold", "b", "s", "t", "d", basis_at=None, names=["Nobody", "Luis"])
        self.assertEqual(rc.batch_owner(f, People()), (ROSS, ""))
        f.names = ["Nobody"]
        self.assertIsNone(rc.batch_owner(f, People())[0])


class QcFindings(unittest.TestCase):
    def test_only_live_holds_that_hold_an_order_or_run(self):
        rows = [
            {"batch_code": "BC-1", "product": "Jelly", "realized_date": "2026-11-20",
             "order_list": "OR1", "handle": "h1", "tested_by": "Luis", "waiting_runs": []},
            {"batch_code": "BC-2", "product": "Old", "realized_date": "2024-01-01",
             "order_list": "OR1", "handle": "h2", "waiting_runs": []},
            {"batch_code": "BC-3", "product": "Alone", "realized_date": "2026-11-25",
             "order_list": "", "handle": "h3", "waiting_runs": []},
        ]
        holds = sp.build_qc_holds(rows, TODAY, {"OR1": "Three Ships"})
        found = rc.qc_findings(holds, rows, TODAY)
        self.assertEqual([f.record for f in found], ["h1"])
        self.assertEqual(found[0].names, ["Luis"])
        self.assertIn("order OR1 Three Ships", found[0].detail)
        self.assertTrue(sp.is_open_to_ship({"status": "open", "open_state": "live"}))
        self.assertFalse(sp.is_open_to_ship({"status": "open", "open_state": "nothing_outstanding"}))


class Plan(unittest.TestCase):
    def _found(self):
        chase = rc.Finding("po_chase", PORTAL, "check:po_chase:x", "Chase", "d",
                           basis_at=rc._day_start(TODAY), check={"step": "chase"},
                           evidence={"m1": [rc.Copy("h1", ROSS)]}, threads_of=["m1"])
        hold = rc.Finding("qc_hold", "batch-h", "check:qc_hold:batch-h", "Held", "d",
                          basis_at=rc._day_start(TODAY), check={"step": "enter"}, names=["Luis"])
        return [chase, hold]

    def _plan(self, busy=(), elsewhere=()):
        with mock.patch.object(rc, "_senders", return_value={}), \
                mock.patch.object(rc, "_threads", return_value={"m1": "t1"}), \
                mock.patch.object(rc, "_open_threads", return_value=set(busy)), \
                mock.patch.object(rc, "_cited_elsewhere", return_value=set(elsewhere)):
            return rc.plan(None, People(), self._found(), [])

    def test_opens_each_for_its_owner_citing_their_own_copy(self):
        rows, counts = self._plan()
        self.assertEqual([(r["owner"], r["next_act"]) for r in rows],
                         [(ROSS, "new_message"), (ROSS, "system_write")])
        self.assertEqual(rows[0]["sources"]["records"], [PORTAL, "h1"])
        self.assertEqual(rows[0]["audiences"], [])
        self.assertEqual(counts["per_person"], {ROSS: 2})

    def test_dedupes_a_chase_on_a_thread_already_open_and_a_hold_already_listed(self):
        rows, counts = self._plan(busy={(ROSS, "t1")}, elsewhere={"batch-h"})
        self.assertEqual(rows, [])
        self.assertEqual(counts["deduped"], {"po_chase": 1, "qc_hold": 1})


class Cycle(unittest.TestCase):
    def _run(self, *, fails=False):
        pg = mock.MagicMock()
        found = [SimpleNamespace(subject="keep"), SimpleNamespace(subject="covered")]
        wanted = [{"owner": ROSS, "subject": "keep"}]
        existing = [("m-keep", ROSS, "keep"), ("m-cov", ROSS, "covered"), ("m-gone", ROSS, "gone")]
        states = []
        with mock.patch.object(rc, "read_findings", side_effect=RuntimeError("down") if fails
                               else None, return_value=(found, [])), \
                mock.patch.object(rc, "plan", return_value=(wanted, {})), \
                mock.patch.object(rc, "_existing", return_value=existing), \
                mock.patch("operating.assist_matters.upsert", return_value={"changed": 1}), \
                mock.patch("operating.assist_matters.set_states",
                           side_effect=lambda _pg, v: states.extend(v) or {"x": len(v)}):
            out = rc.cycle(pg, People(), today=TODAY)
        return out, {s["matter"]: (s["state"], s["reason"]) for s in states}

    def test_keeps_the_true_closes_the_gone_and_the_covered(self):
        out, states = self._run()
        self.assertEqual(out["status"], "ok")
        self.assertEqual(states, {"m-keep": ("open", ""), "m-cov": ("done", "covered_by_other"),
                                  "m-gone": ("done", "no_longer_true")})

    def test_a_failed_read_makes_them_unverified_never_closed(self):
        out, states = self._run(fails=True)
        self.assertEqual(out["status"], "failed")
        self.assertIn("down", out["reason"])
        self.assertEqual({s for s, _ in states.values()}, {"unverified"})


class Step(unittest.TestCase):
    def test_a_check_takes_its_own_step_and_is_never_folded_for_quiet(self):
        import datetime as dt
        self.assertEqual(nr.step_of("record", "", "system_write", 0, "prepare"), "prepare")
        self.assertEqual(nr.STEP_WORDS["prepare"], "Prepare update")
        self.assertEqual(nr.step_of("wait", "", "", 0, "prepare"), "chase")
        now = dt.datetime(2026, 12, 2, tzinfo=dt.timezone.utc)
        old = now - dt.timedelta(days=40)
        fact = nr.Fact(matter_id="m", kind="record", basis_at=old, touched_at=None,
                       next_act="system_write", plan_status="none", plan_why="", title="t",
                       due_at=None, asker="", asker_class="", act_class="", records=0, asks=0,
                       after_at=None, after_asks=None, after_sender="", after_summary="",
                       after_actor="", check_step="prepare")
        prof = nr.Profile(person="p", horizon=dt.timedelta(days=3), horizon_basis="own")
        placed = nr.place(fact, prof, {}, now)
        self.assertEqual((placed.group, placed.step), ("now", "prepare"))
        fact.check_step = ""
        self.assertEqual(nr.place(fact, prof, {}, now).group, "older")


if __name__ == "__main__":
    unittest.main()
