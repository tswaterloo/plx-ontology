"""A PO's lifecycle steps read from its mail (``operating.purchasing_events``): only steps
grounded in the text are kept (every other is dropped and said), a call that answers nothing
or not the JSON asked for fails typed, a long text is read whole in pages, and each reader sees
a step only with a copy of its message their own guarded mail view shows.

Evidence: isolated-fixture (the mail parity fixture's real capture through the door, a
stand-in model)."""
from __future__ import annotations

import datetime as dt
import json
import unittest

from operating import purchasing_events as pe
from operating.tests import test_biz_comms as tbc
from operating.tests import test_table_mail_parity as tmp

POS = [{"handle": "api://public.app_purchase_order/%7B%22id%22%3A%22cm1%22%7D@v1",
        "po_number": "PO100873", "supplier_po_number": "PO5950", "supplier": "Harbor Cartons",
        "order_date": "2026-11-20", "source_systems": "filemaker,portal"},
       {"handle": "bc://production/co-1/purchaseOrders/doc-9@v1", "po_number": "PO100711",
        "supplier_po_number": None, "supplier": "Corda Chemicals", "order_date": "2026-09-23",
        "source_systems": "bc"}]
TEXT = "Good morning Ross, the order for PO 5950 will ship on Dec 5 by a courier."
ATTACH = "ORDER CONFIRMATION 83596  Ship date 12/05/2026"


def _ev(**kw):
    base = {"po": "P1", "kind": "eta", "date": "2026-12-05", "eta_means": "ship",
            "quote": "will ship on Dec 5", "where": "message", "certainty": "stated"}
    base.update(kw)
    return base


class Checked(unittest.TestCase):
    def test_only_steps_grounded_in_the_text_are_kept_and_every_drop_is_said(self):
        texts = {"message": TEXT, "subject": "Re: PO#5950", "A1": ATTACH,
                 "A1:name": "83596.pdf", "A1:handle": "graph-mail://box/m1#attachment=a"}
        raw = {"events": [
            _ev(),                                                    # kept, high
            _ev(kind="acknowledged", where="A1", quote="ORDER  CONFIRMATION 83596",
                supplier_ref="83596", date=None),                    # kept, in the file
            _ev(po="P2", kind="shipped", quote="by a courier", date=None,
                certainty="stated"),                                  # P2 not named: medium
            _ev(kind="paid"),                                         # unknown kind
            _ev(po="P9"),                                             # not a candidate
            _ev(quote="will arrive on Dec 9"),                        # not in the text
            _ev(where="A7"),                                          # no such attachment
            _ev(date="2026-13-40"),                                   # not a date
            _ev(kind="invoiced", amount="twelve", quote="will ship on Dec 5"),
            "not an object",
        ]}
        kept, dropped = pe.checked(raw, POS, texts)
        self.assertEqual([(e["kind"], e["confidence"], e["where"]) for e in kept],
                         [("eta", "high", "message"), ("acknowledged", "high", "attachment"),
                          ("shipped", "medium", "message")])
        self.assertEqual(kept[0]["po"], POS[0]["handle"])
        self.assertEqual((kept[1]["attachment"], kept[1]["supplier_ref"]),
                         ("83596.pdf", "83596"))
        self.assertEqual(kept[2]["po"], POS[1]["handle"])
        self.assertEqual([d["why"] for d in dropped],
                         ["unknown_kind", "unknown_po", "quote_not_in_text", "unknown_source",
                          "bad_date", "bad_amount", "not_an_object"])
        with self.assertRaises(ValueError):          # not the JSON asked for: fails, typed
            pe.checked({"steps": []}, POS, texts)

    def test_a_number_is_matched_on_its_digits_across_systems(self):
        self.assertEqual(pe.digits("PO#5150-1"), "5150")
        self.assertEqual(pe.digits("PO10009701"), "10009701")
        by = pe.numbers_of([*POS, {"handle": "h3", "po_number": "PO100711",
                                   "supplier_po_number": "PO5779"}])
        # two orders share PO100711 (BC at one supplier, the Portal's at another): both given
        self.assertEqual(by["100711"], [POS[1]["handle"], "h3"])
        self.assertEqual(by["5950"], [POS[0]["handle"]])


class ReadOne(unittest.TestCase):
    M = {"key": "k1", "said": dt.datetime(2026, 11, 23, 15, tzinfo=dt.timezone.utc),
         "subject": "PO#5950", "domain": "harborcartons.example"}

    def test_every_page_is_read_and_a_silent_or_bad_answer_fails_typed(self):
        prompts: list[str] = []

        def read(prompt):
            prompts.append(prompt)
            return json.dumps({"events": [_ev()]}) if "will ship" in prompt else '{"events": []}'
        for n in (1, 10, 60):   # files: every one reaches the model, in as many calls as fit
            with self.subTest(files=n):
                prompts.clear()
                files = [(f"A{i + 1}", f"f{i}.pdf", f"h{i}", "x " * 20_000) for i in range(n)]
                got = pe.read_one(self.M, POS, TEXT, files, ["petrasoap.com"], read)
                said = "".join(prompts)
                self.assertTrue(all(f'Attachment A{i + 1} "f{i}.pdf"' in said for i in range(n)))
                self.assertEqual(len(got["events"]), 1)          # one event, never duplicated
                self.assertEqual(got["text_basis"],
                                 "whole" if len(prompts) == 1 else f"pages({len(prompts)})")
        self.assertNotIn("@", prompts[0])
        with self.assertRaisesRegex(RuntimeError, "no_model_answer"):
            pe.read_one(self.M, POS, TEXT, [], [], lambda p: None)
        with self.assertRaisesRegex(RuntimeError, "bad_answer"):
            pe.read_one(self.M, POS, TEXT, [], [], lambda p: "I cannot tell")

    def test_the_migration_is_the_runners_ddl_and_readers_hold_no_grant(self):
        from operating.pg.migrate import MIGRATIONS_DIR
        text_96 = (MIGRATIONS_DIR / "0096_po_events.sql").read_text(encoding="utf-8")
        text_99 = (MIGRATIONS_DIR / "0099_po_events_view_hash_join.sql").read_text(encoding="utf-8")
        self.assertTrue(all(stmt in text_96 for stmt in pe.ddl("assist")))
        # the view is joined to the mail by equality on the unnested handles (a hash join): the
        # `= ANY(handles)` form ran 3.5k readings x 8k mails as a nested loop, 11 s (12-02)
        # 0099 made it over the guarded mail view of its day, one row per mailbox copy, which
        # is ``email_copies`` since the Ask's ``emails`` is one row per message
        # (``comms_identity``): the runner's DDL reads that view, and ``sql_views install``
        # (``_drop_dependents``, then ``create_view``) remakes the view over it on deploy
        ddl = pe.view_ddl("biz_sql")
        self.assertIn("JOIN biz_sql.email_copies e ON e.handle = h.handle", ddl)
        self.assertNotIn("biz_sql.emails", ddl)
        self.assertIn(ddl.replace("biz_sql.email_copies", "biz_sql.emails").replace("'", "''"),
                      text_99)
        self.assertNotIn("= ANY(f.handles)", ddl)
        self.assertIn("REVOKE ALL ON assist.po_events, assist.po_event_runs FROM "
                      "plx_sql_reader", text_96)


setUpModule = tbc.setUpModule
tearDownModule = tbc.tearDownModule


class EventsThroughTheDoor(unittest.TestCase):
    """Each reader sees an event only with a copy of its message their guarded view shows."""

    @classmethod
    def setUpClass(cls):
        tbc.EmailsThroughTheDoor.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        tbc.EmailsThroughTheDoor.tearDownClass.__func__(cls)

    tool = tbc.EmailsThroughTheDoor.tool
    sql = tbc.EmailsThroughTheDoor.sql
    handles = tbc.EmailsThroughTheDoor.handles

    def test_a_reader_sees_the_steps_of_the_mail_they_read_and_nothing_else(self):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            msgs = pg.execute("SELECT coalesce(message_id, handle), array_agg(handle), "
                              "max(received_at) FROM biz.emails GROUP BY 1").fetchall()
            pe.ensure(pg)
            pe.put_rows(pg, [{"source": "emails", "message_key": k, "handles": list(hs),
                              "said_at": said, "mailboxes": [], "candidates": ["po:1"],
                              "events": [{"po": "po:1", "kind": "eta", "date": "2026-12-05",
                                          "quote": f"ships {i}", "where": "message",
                                          "confidence": "high"}], "dropped": [],
                              "text_basis": "whole", "read_ver": pe.READ_VER, "model": "x",
                              "status": "ok", "reason": "", "attempts": 1,
                              "read_at": said} for i, (k, hs, said) in enumerate(msgs)])
            # a reading naming one message twice: its event is still shown once per copy
            pg.execute(f"UPDATE {pe.SCHEMA}.{pe.TABLE} SET handles = handles || handles")
        counts = []
        for actor in tbc.READERS:
            with self.subTest(actor=sorted(actor.principals)):
                mine = self.handles(actor)
                want = sorted({f"ships {i}" for i, (_k, hs, _s) in enumerate(msgs)
                               if set(hs) & mine})
                out = self.sql(actor, "SELECT DISTINCT quote, handle FROM po_events")
                rows = [(tbc._cell(r["cells"][0]), tbc._cell(r["cells"][1])) for r in out["rows"]]
                self.assertEqual(sorted({q for q, _h in rows}), want)
                self.assertTrue(all(h in mine for _q, h in rows))   # cited on a copy they see
                every = self.sql(actor, "SELECT message_key, n, handle FROM po_events")["rows"]
                self.assertEqual(len(every), len({tuple(tbc._cell(c) for c in r["cells"])
                                                  for r in every}))   # one row per event and copy
                counts.append(len(want))
        self.assertLess(counts[0], counts[-1])
        self.assertGreater(counts[0] + counts[-1], 0)
        # plx.sql reads the view with the communications settings (a view over the guarded
        # mail view): the Ask catalog names it and documents only columns it has
        from operating import ontology_tools_sql_catalog as catalog
        self.assertIn("po_events", catalog.COMMS_DERIVED)
        out = self.sql(tbc.READERS[-1], "SELECT * FROM po_events LIMIT 0")
        self.assertLessEqual(set(catalog.COMMS_DERIVED_ABOUT["po_events"][1]) | {"handle",
                             "withheld"}, set(out["columns"]))


if __name__ == "__main__":
    unittest.main()
