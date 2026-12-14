"""PLX's own documents held as supplier documents give no SUPPLIER fact, by the one list
``own_issued.supplier_excluded_ids`` (the retired rule's hide list until a reading retires a
row, plus every object a model reading says PLX issued): the proactive engine's store, its
late-order drafts and the autopilot's events read it (review of doc-kinds v2, 12-09).
Synthetic records only (isolated-fixture)."""
from __future__ import annotations

from collections import Counter
import unittest
from unittest import mock

from operating import autopilot_engine, proactive_engine_drafts
from operating.tests.test_proactive_engine import AS_OF, World, pe, po


def _excluded(ids):
    return mock.patch("operating.pg.own_issued.supplier_excluded_ids",
                      return_value=frozenset(ids))


class ProactiveEngine(unittest.TestCase):
    """A confirmation PLX itself issued (excluded) promises nothing: the store counts it
    removed and reads none of its values; a supplier's own confirmation still promises."""

    def world(self):
        w = World()
        order = po(w, "Pending", "2026-10-10")
        w.link("PurchaseOrderLine.line_of", w.obj("PurchaseOrderLine", {
            "bc_expected_receipt_date": "2026-10-02", "ordered_quantity": ("10", "ea"),
            "received_quantity": ("4", "ea", "received")}), order)
        ours = w.obj("SupplierConfirmation", {"delivery_date": "2026-10-20"})
        w.link("SupplierConfirmation.confirms", ours, order)
        theirs = w.obj("SupplierConfirmation", {"delivery_date": "2026-10-22"})
        w.link("SupplierConfirmation.confirms", theirs, order)
        return w, order, ours, theirs

    def test_the_store_leaves_an_excluded_document_out(self):
        w, _order, ours, theirs = self.world()
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            store = Path(d) / "store.sqlite"
            w.build(store)
            with _excluded({ours}):
                st = pe._Store(store)
                try:
                    removed = st.removed(["SupplierConfirmation"])
                    values = st.values(("SupplierConfirmation",), ("delivery_date",))
                finally:
                    st.close()
        self.assertIn(ours, removed)
        self.assertNotIn(theirs, removed)
        self.assertNotIn(ours, values)
        self.assertIn(theirs, values)

    def test_the_late_order_draft_states_only_the_suppliers_promise(self):
        w, order, ours, theirs = self.world()
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            store = Path(d) / "store.sqlite"
            w.build(store)
            got = {}
            for name, excluded in (("none", set()), ("ours", {ours})):
                with _excluded(excluded):
                    st = pe._Store(store)
                    try:
                        found = proactive_engine_drafts._late_orders(st, AS_OF)
                    finally:
                        st.close()
                self.assertIsNotNone(found)
                facts = next(f for f in found[0] if f["order"] == order)
                # a cite is (l1_handle, object_id, markings)
                got[name] = {c[1] for _day, c in facts["confirmed"] + facts["corroborated"]}
        self.assertEqual(got["none"], {ours, theirs})
        self.assertEqual(got["ours"], {theirs})


class AutopilotEvents(unittest.TestCase):
    """The autopilot raises no event of an excluded record (no AP event of PLX's own
    invoice); the others raise theirs."""

    def test_an_excluded_record_raises_no_event(self):
        seen = []

        def record_events(st, otype, kind, oids, typed, source, skipped, **kw):
            seen.extend(oids)
            return []

        typed = {"SalesInvoice:ours": ("SalesInvoice", ""), "SalesInvoice:theirs": ("SalesInvoice", "")}
        registry = {"sources": {"SalesInvoice": {"event": "invoice"}}}
        with _excluded({"SalesInvoice:ours"}), \
                mock.patch.object(autopilot_engine, "_types", return_value=typed), \
                mock.patch.object(autopilot_engine, "_people_maps", return_value=({}, {}, set())), \
                mock.patch.object(autopilot_engine, "_record_events", side_effect=record_events):
            events, skipped = autopilot_engine.discover(object(), list(typed), registry, None)
        self.assertEqual(seen, ["SalesInvoice:theirs"])
        self.assertEqual(events, [])
        self.assertIsInstance(skipped, Counter)


if __name__ == "__main__":
    unittest.main()
