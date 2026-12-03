"""Wave 18A: Ask accuracy rescue regression tests (zero hardcoding).

Covers the 5 general systemic fixes:
1. ask_patch.apply & ask_round.patched_cover markdown/section/bullet safety;
2. ask_cover.meta_framing, is_truncated_fragment, and ask_round._checked retry/fallback;
3. plx.hand_off contract and empty drafting-desk stub guard;
4. operating.ontology_tools_sql_catalog view discovery & definition hints + PROMPT_MOST cap;
5. ask_refs & ask_cover currency decimal precision and mixed-currency code guards.
"""
from __future__ import annotations

import json
import unittest
from dataclasses import dataclass, field
from unittest import mock

from operator_api import (
    ask_cover as ac,
    ask_patch as ap,
    ask_refs as ar,
    ask_round,
    assistant_tools as at,
    simple_ask as sa,
)


@dataclass
class _FakeRun:
    final_text: str
    events: list = field(default_factory=list)
    usage: dict = field(default_factory=dict)


class _FakeSession:
    alive = True

    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts = []

    def turn(self, prompt, on_line, cancel):
        self.prompts.append(prompt)
        return _FakeRun(self.replies.pop(0), usage={"subtype": "success"})


class Bug1PatchMarkdownSafetyTests(unittest.TestCase):
    def test_bullet_replacement_preserves_exact_indent_and_marker_and_rejects_multi_bullet_splice(self):
        text = (
            "- Item one is open.\n"
            "   - Item two is delayed.\n"
            "- Item three is fine.\n"
            "- Item four is pending.\n"
            "- Item five is closed."
        )
        p_indented = ap.find(text, "   - Item two is delayed.")
        p_single = ap.find(text, "- Item three is fine.")
        patches = [
            ap.Patch(*p_indented, text[slice(*p_indented)], "narrow"),
            ap.Patch(*p_single, text[slice(*p_single)], "narrow"),
        ]
        # Model sends wrong indent & duplicated marker for #1, and splices 3 bullets into #2
        reply = (
            "1. - - Item two is delayed in transit.\n"
            "2. - Item three split A.\n- Extra bullet B.\n- Extra bullet C."
        )
        done = ap.apply(text, patches, reply)
        self.assertIn("   - Item two is delayed in transit.", done.text)
        self.assertNotIn("- - ", done.text)
        # Multi-bullet splice on single bullet slot must be rejected cleanly
        self.assertIn("- Item three is fine.", done.text)
        self.assertNotIn("Extra bullet B", done.text)
        self.assertEqual(done.replaced, 1)
        self.assertEqual(done.rejected, 1)
        # Bullet count stays 5, never inflated to 7+
        self.assertEqual(len(done.text.splitlines()), 5)

    def test_bold_span_replace_and_drop_never_leave_unmatched_markers(self):
        text = "**First claim is broad. Second claim is narrow.** Tail stays."
        p1 = ap.find(text, "**First claim is broad.")
        done = ap.apply(text, [ap.Patch(*p1, text[slice(*p1)], "narrow")],
                        "1. First claim covers the read.")
        self.assertEqual(done.text, "**First claim covers the read. Second claim is narrow.** Tail stays.")
        self.assertEqual(ap._unbalanced_bold_count(done.text), 0)

        p2 = ap.find(text, "Second claim is narrow.**")
        dropped = ap.apply(text, [ap.Patch(*p2, text[slice(*p2)], "drop")], "1. drop")
        self.assertEqual(dropped.text, "**First claim is broad.** Tail stays.")
        self.assertEqual(ap._unbalanced_bold_count(dropped.text), 0)

        # A replacement that introduces an unbalanced bold marker inside itself is rejected
        broken = ap.apply(
            "Plain sentence here. Next stays.",
            [ap.Patch(0, 20, "Plain sentence here.", "w")],
            "1. **Broken bold sentence.",
        )
        self.assertEqual(broken.text, "Plain sentence here. Next stays.")
        self.assertEqual(broken.rejected, 1)
        self.assertEqual(broken.replaced, 0)

    def test_same_line_replacement_preserves_terminal_punctuation_preventing_word_collision(self):
        text = "The shipments carry no tracking number at all. 4 orders remain open."
        p = ap.find(text, "The shipments carry no tracking number at all.")
        # Model omits trailing period
        done = ap.apply(
            text,
            [ap.Patch(*p, text[slice(*p)], "narrow")],
            "1. The 3 listed shipments carry no tracking number at all",
        )
        self.assertEqual(
            done.text,
            "The 3 listed shipments carry no tracking number at all. 4 orders remain open.",
        )
        self.assertNotIn("at all 4", done.text)

    def test_dropping_all_items_under_section_heading_is_rejected_never_leaves_dangling_heading(self):
        text = (
            "Summary line.\n\n"
            "**What to chase, in order:**\n"
            "- Acme PO-90001 (12 days late).\n"
            "- Beta PO-90002 (5 days late).\n\n"
            "## Other notes\n"
            "- Only one note here."
        )
        p1 = ap.find(text, "- Acme PO-90001 (12 days late).")
        p2 = ap.find(text, "- Beta PO-90002 (5 days late).")
        p3 = ap.find(text, "- Only one note here.")
        patches = [
            ap.Patch(*p1, text[slice(*p1)], "w"),
            ap.Patch(*p2, text[slice(*p2)], "w"),
            ap.Patch(*p3, text[slice(*p3)], "w"),
        ]
        # Dropping every item under both headings would leave empty dangling headings
        done = ap.apply(text, patches, "1. drop\n2. drop\n3. drop")
        self.assertEqual(done.text, text)
        self.assertEqual(done.dropped, 0)
        self.assertEqual(done.rejected, 3)

        # Dropping only 1 of 2 items under the heading IS allowed and keeps the list clean
        partial = ap.apply(text, patches[:1], "1. drop")
        self.assertNotIn("PO-90001", partial.text)
        self.assertIn("- Beta PO-90002 (5 days late).", partial.text)
        self.assertEqual(partial.dropped, 1)
        self.assertEqual(partial.rejected, 0)

    def test_patched_cover_reports_rejected_structure_when_patch_corrupts_markdown(self):
        written = "**What to chase, in order:**\n- Only bullet here."
        p = [ap.Patch(*ap.find(written, "- Only bullet here."), "- Only bullet here.", "w")]
        first = _FakeRun(final_text=written, usage={"subtype": "success"})
        res = ask_round.patched_cover(first, _FakeRun(final_text="1. drop"), p, written)
        self.assertEqual(res.final_text, written)
        self.assertEqual(res.usage["cover_repair"], "rejected_structure")
        self.assertEqual(res.usage["cover_patch"]["rejected_structure"], 1)

    def test_table_pipe_count_ignores_ref_pipes_and_escaped_pipes(self):
        rid = "sql://" + "d" * 20
        text = (
            "| Customer | Share |\n"
            "|---|---|\n"
            f"| Acme | {{{{{rid}#row=0.share | 1}}}}% |"
        )
        row = f"| Acme | {{{{{rid}#row=0.share | 1}}}}% |"
        p = [ap.Patch(*ap.find(text, row), row, "narrow")]
        # Replacement uses escaped \| and a literal \| inside text: same 3 cell separator pipes
        done = ap.apply(text, p, f"1. | Acme \\| North | {{{{{rid}#row=0.share \\| 2}}}}% |")
        self.assertEqual(done.replaced, 1)
        self.assertEqual(done.rejected, 0)
        self.assertIn(f"| Acme \\| North | {{{{{rid}#row=0.share \\| 2}}}}% |", done.text)

        # Missing column separator pipe is still rejected
        broken = ap.apply(text, p, "1. | Acme only |")
        self.assertEqual(broken.rejected, 1)
        self.assertEqual(broken.text, text)

    def test_trailing_source_mark_punctuation_and_inline_code_bold_guards(self):
        # Trailing source-mark {{graph-mail://...}} must never produce ". ."
        text = "The shipments have no tracking. {{graph-mail://r.abc12345}} 4 orders remain."
        orig_sent = "The shipments have no tracking. {{graph-mail://r.abc12345}}"
        start = text.index(orig_sent)
        p = [ap.Patch(start, start + len(orig_sent), orig_sent, "narrow")]
        already_punct = ap.apply(
            text, p, "1. The 3 shipments have no tracking. {{graph-mail://r.abc12345}}"
        )
        self.assertNotIn(". .", already_punct.text)
        self.assertEqual(
            already_punct.text,
            "The 3 shipments have no tracking. {{graph-mail://r.abc12345}} 4 orders remain.",
        )
        # Missing period before trailing source mark is inserted BEFORE the ref
        missing_punct = ap.apply(
            text, p, "1. The 3 shipments have no tracking {{graph-mail://r.abc12345}}"
        )
        self.assertEqual(
            missing_punct.text,
            "The 3 shipments have no tracking. {{graph-mail://r.abc12345}} 4 orders remain.",
        )

        # Inline code ** does not confuse bold balance, and **Note:** is never doubled to ****Note:**
        bold_text = "**First part with `a ** b`. Second part.**"
        p_bold = [ap.Patch(0, 27, "**First part with `a ** b`.", "narrow")]
        res_bold = ap.apply(bold_text, p_bold, "1. **Note:** First part narrowed.")
        self.assertNotIn("****", res_bold.text)
        self.assertEqual(res_bold.rejected, 1)  # even ** on replacement vs odd ** on orig -> safely rejected


class Bug2MetaFramingAndFragmentRejectionTests(unittest.TestCase):
    def test_meta_framing_catches_draft_referencing_and_unchanged_fragments(self):
        for bad in (
            "I've now checked all open orders and the numbers match what I said before.",
            "The ranking is unchanged — Acme is still #1 and Beta is #2.",
            "Everything else in my earlier prep still holds.",
            "My earlier answer covered the remaining invoices.",
            "As noted previously, the three CAD invoices remain open.",
            "Still holds for the rest of the suppliers.",
            "Still holds as written.",
            "I checked those rows again and they match what I wrote earlier.",
            "The totals are unchanged from my previous summary.",
        ):
            self.assertTrue(ac.meta_framing(bad), bad)

        for clean in (
            "Acme still holds 3 open purchase orders totaling CA$12,500.00.",
            "The ranking is unchanged from Q3 2026 to Q4 2026.",
            "The ranking is unchanged since last quarter.",
            "The totals are unchanged across both systems.",
            "The order is unchanged.",
            "The earlier summary from the vendor showed 2 backordered items.",
            "Subject: Follow-up on my earlier summary\n\nHi Pat,\nAs noted earlier, PO-90001 is open.",
            "Hi Pat,\n\nAs noted previously, please confirm the ship date for PO-90001.",
            "590 open sales orders remain across all systems.",
            "All 4 overdue invoices are billed in CAD.",
        ):
            self.assertFalse(ac.meta_framing(clean), clean)

    def test_is_truncated_fragment_catches_collapsed_structured_rewrites_but_allows_clean_zero_row_corrections(self):
        structured = (
            "## Open Receivables Summary\n\n"
            "| Customer | Currency | Open Balance | Over 90 Days |\n"
            "|---|---|---|---|\n"
            "| Acme Corp | CAD | CA$45,000.00 | CA$12,000.00 |\n"
            "| Beta Inc | USD | US$18,500.00 | US$0.00 |\n"
            "| Gamma Ltd | CAD | CA$9,250.00 | CA$4,100.00 |\n\n"
            "**What to chase, in order:**\n"
            "- Acme Corp (CA$12,000.00 over 90 days).\n"
            "- Gamma Ltd (CA$4,100.00 over 90 days)."
        )
        frag = "Gamma Ltd has CA$4,100.00 over 90 days. The rest is already listed above."
        self.assertTrue(ac.is_truncated_fragment(structured, frag))
        self.assertFalse(ac.is_truncated_fragment(structured, structured))
        # Clean standalone zero-row correction (no meta-framing or prior-ref phrase) must NOT roll back
        clean_zero = "No open receivables over 90 days were found for those accounts in Sage AR."
        self.assertFalse(ac.is_truncated_fragment(structured, clean_zero))
        # Plain short unstructured answer replaced by short rewrite is NOT flagged
        self.assertFalse(ac.is_truncated_fragment("Short answer.", "Shorter."))

    def test_checked_retries_truncated_fragment_and_falls_back_to_original_if_retry_stays_broken(self):
        structured = (
            "## Open Orders\n\n"
            "| Customer | Orders | Value |\n"
            "|---|---|---|\n"
            "| Acme Corp | 12 | CA$120,000.00 |\n"
            "| Beta Inc | 8 | CA$80,000.00 |\n\n"
            "**Next steps:**\n"
            "- Follow up with Acme Corp.\n"
            "- Follow up with Beta Inc."
        )
        # Case 1: cover rewrite returns truncated delta fragment, retry returns clean full answer
        sess_ok = _FakeSession([
            "The ranking is unchanged: Acme is #1. Everything else in my earlier prep still holds.",
            structured.replace("12", "13"),
        ])
        ran_ok = ask_round._checked(
            _FakeRun(final_text=structured, usage={"subtype": "success"}),
            sess_ok,
            ("cover msg", ask_round.covered),
            None,
        )
        self.assertEqual(len(sess_ok.prompts), 2)
        self.assertEqual(sess_ok.prompts[1], ac.STANDALONE_RETRY)
        self.assertIn("| Acme Corp | 13 |", ran_ok.final_text)
        self.assertEqual(ran_ok.usage["cover_retry"], "rewritten")

        # Case 2: retry ALSO returns a meta-framing fragment -> safe fallback to pre-repair answer
        sess_bad = _FakeSession([
            "I've now checked the counts and they match what I said before.",
            "Still holds — everything else in my earlier answer is unchanged.",
        ])
        ran_fb = ask_round._checked(
            _FakeRun(final_text=structured, usage={"subtype": "success"}),
            sess_bad,
            ("cover msg", ask_round.covered),
            None,
        )
        self.assertEqual(ran_fb.final_text, structured)
        self.assertEqual(ran_fb.usage["cover_repair"], "rejected_fragment")

    def test_cover_repair_prompts_explicitly_forbid_meta_and_unchanged_framing(self):
        msg = ac.message([{"kind": "A", "sentence": "None found.", "why": "limit", "would_settle": ""}])
        self.assertIn("never mention checking, verifying, an earlier draft", msg)
        self.assertIn("still holds", msg)
        self.assertIn("unchanged", msg)
        self.assertIn("still holds", ac.STANDALONE_RETRY)
        pmsg = ac.patch_message([ap.Patch(0, 11, "None found.", "limit")])
        self.assertIn("still holds", pmsg)


class Bug3HandOffStubProtectionTests(unittest.TestCase):
    def test_hand_off_spec_and_return_contract_require_concrete_draft_content(self):
        desc = at.HAND_OFF_SPEC["description"]
        self.assertIn("Do NOT call plx.hand_off for general requests to draft", desc)
        self.assertIn("Subject", desc)
        self.assertNotIn("Nothing you write after the call is shown", desc)

        class _MixinHost(at.AssistantToolsMixin):
            def instruct_ask(self, reader, req):
                return iter(())

        reader = type("R", (), {"session": type("S", (), {"view_as": False, "canary": False})()})()
        tools = {t.spec["name"]: t for t in _MixinHost().assistant_tools(reader)}
        res = tools["plx.hand_off"].call({})
        self.assertTrue(res["handed_off"])
        self.assertIn("full concrete draft", res["note"])
        self.assertIn("never reply with only a placeholder", res["note"])

    def test_is_handoff_stub_and_cover_flags_catch_empty_drafting_desk_placeholders(self):
        self.assertTrue(at.is_handoff_stub("The drafting desk will draft it."))
        self.assertTrue(at.is_handoff_stub("A drafting desk will draft it for you."))
        self.assertTrue(at.is_handoff_stub("Handing this over to the drafting desk."))
        self.assertFalse(at.is_handoff_stub(
            "Subject: Open invoice reminder\n\nHi Alex,\nPlease confirm payment for INV-1001."
        ))

        sql_ev = {"type": "tool_call", "name": "plx.sql", "arguments": {"sql": "SELECT 1"},
                  "result": json.dumps({"result": "sql://" + "a" * 20, "columns": ["x"],
                                        "rows": [{"cite": "c", "cells": [1]}], "profile": {"rows": 1}})}
        handoff_ev = {"type": "tool_call", "name": "plx.hand_off", "arguments": {},
                      "result": json.dumps({"handed_off": True})}

        # Pure immediate UI handoff with NO data reads is NOT flagged
        self.assertEqual(ac.handoff_stub_flags("The drafting desk will draft it.", [handoff_ev]), [])
        # Stub WITHOUT handoff call IS flagged
        self.assertEqual(len(ac.handoff_stub_flags("A drafting desk will draft it.", [])), 1)
        # Stub AFTER reading company data IS flagged so the draft uses the read facts
        self.assertEqual(
            len(ac.handoff_stub_flags("The drafting desk will draft it.", [sql_ev, handoff_ev])),
            1,
        )
        self.assertEqual(
            ac.needs_sync_check("The drafting desk will draft it.", [sql_ev, handoff_ev]),
            (True, "handoff_stub"),
        )


class Bug4CatalogViewDiscoveryHintsTests(unittest.TestCase):
    def test_catalog_view_descriptions_cover_all_seven_views_and_respect_prompt_budget(self):
        from operating import ontology_tools_sql as sql

        d = sql._dictionary()

        # 1. meetings
        meetings_about = d["meetings"]["about"]
        self.assertIn("Canonical source for captured calendar meetings", meetings_about)
        self.assertIn("start_at", meetings_about)
        self.assertIn("end_at", meetings_about)
        self.assertIn("ical_uid", meetings_about)
        self.assertIn("configured Exchange mailboxes", meetings_about)

        # 2. records (SharePointListItem)
        records_about = d["records"]["about"]
        self.assertIn("SharePointListItem", records_about)
        self.assertIn("SharePoint lists", records_about)
        self.assertIn("SharePointListItem", d["records"]["columns"]["type"])

        # 3. sales_orders
        so_about = d["sales_orders"]["about"]
        self.assertIn("status = 'open'", so_about)
        self.assertIn("open_state = 'live'", so_about)
        self.assertIn("open_state", d["sales_orders"]["columns"]["status"])

        # 4. batches
        batches_about = d["batches"]["about"]
        self.assertIn("Committed", batches_about)
        self.assertIn("on_hold", batches_about)
        self.assertIn("status = 'Committed' AND on_hold", batches_about)

        # 5. customer_balances
        cb_about = d["customer_balances"]["about"]
        self.assertIn("days_overdue > 90", cb_about)
        self.assertIn("distinct from total open AR balance", cb_about)
        self.assertIn("days_overdue > 90", d["customer_balances"]["columns"]["days_overdue"])

        # 6. supplier_invoices
        si_about = d["supplier_invoices"]["about"]
        self.assertIn("invoice and payment", si_about)
        self.assertIn("po_number", si_about)
        self.assertIn("audit ALL paid invoices", si_about)
        self.assertIn("po_number IS NOT NULL", d["supplier_invoices"]["columns"]["po_number"])

        # 7. purchase_orders
        po_cols = d["purchase_orders"]["columns"]
        self.assertIn("supplier_po_number", po_cols["po_number"])
        self.assertIn("po_number", po_cols["supplier_po_number"])
        self.assertIn("full count", po_cols["pilot"])
        self.assertIn("source_systems", po_cols["pilot"])
        self.assertNotIn("held in BC", po_cols["pilot"])

        # PROMPT_MOST budget stays <= 35,450 (leaving >= 550 chars headroom below 36,000)
        with mock.patch.object(sql, "served_views", return_value=None):
            prompt = sa.system_prompt()
        self.assertLessEqual(len(prompt), 35_450)
        self.assertLessEqual(len(prompt), sa.PROMPT_MOST)
        self.assertLessEqual(sa.PROMPT_MOST, 36_000)


class Bug5CurrencyDecimalFormattingTests(unittest.TestCase):
    def test_print_refs_rounds_4_decimal_currency_totals_but_preserves_unit_prices_fx_tables_and_subdollar(self):
        rid = "sql://" + "c" * 20
        ev = {
            "type": "tool_call",
            "name": "plx.sql",
            "result": json.dumps({
                "result": rid,
                "columns": ["total_cad", "unit_price", "raw_num", "sub_val", "fx", "ratio"],
                "rows": [
                    {"cite": f"{rid}#row=0", "cells": ["67898.7677", "0.0425", "14.2505", "0.1875", "1.3845", "1.23456"]},
                    {"cite": f"{rid}#row=1", "cells": ["12500.4321", "0.0850", "2.3456", "0.0425", "1.3910", "2.34567"]},
                ],
                "profile": {
                    "rows": 2,
                    "exact": True,
                    "columns": [
                        {"column": "total_cad", "nulls": 0, "distinct": 2, "sum": "80399.1998"},
                        {"column": "unit_price", "nulls": 0, "distinct": 2, "sum": "0.1275"},
                        {"column": "raw_num", "nulls": 0, "distinct": 2, "sum": "16.5961"},
                        {"column": "sub_val", "nulls": 0, "distinct": 2, "sum": "0.2300"},
                        {"column": "fx", "nulls": 0, "distinct": 2, "sum": "2.7755"},
                        {"column": "ratio", "nulls": 0, "distinct": 2, "sum": "3.58023"},
                    ],
                },
            }),
        }
        # Money totals round cleanly to 2 decimals
        self.assertEqual(ar.print_refs(f"CA${{{{{rid}#row=0.total_cad}}}}", [ev])[0], "CA$67,898.77")
        self.assertEqual(ar.print_refs(f"{{{{{rid}#row=0.total_cad}}}} CAD", [ev])[0], "67,898.77 CAD")
        # Space-separated unit tokens (ea, carton, bag, M, 1,000, pcs) preserve 4 decimals
        self.assertEqual(ar.print_refs(f"CA${{{{{rid}#row=0.raw_num}}}} ea", [ev])[0], "CA$14.2505 ea")
        self.assertEqual(ar.print_refs(f"US${{{{{rid}#row=0.raw_num}}}} carton", [ev])[0], "US$14.2505 carton")
        self.assertEqual(ar.print_refs(f"CA${{{{{rid}#row=0.raw_num}}}} M", [ev])[0], "CA$14.2505 M")
        self.assertEqual(ar.print_refs(f"CA${{{{{rid}#row=0.raw_num}}}} per 1,000", [ev])[0], "CA$14.2505 per 1,000")
        self.assertEqual(ar.print_refs(f"CA${{{{{rid}#row=0.unit_price}}}}/kg", [ev])[0], "CA$0.0425/kg")
        # FX conversion quotes preserve 4 decimals
        self.assertEqual(ar.print_refs(f"1 USD = {{{{{rid}#row=0.fx}}}} CAD", [ev])[0], "1 USD = 1.3845 CAD")
        self.assertEqual(ar.print_refs(f"FX: CA${{{{{rid}#row=0.fx}}}}", [ev])[0], "FX: CA$1.3845")
        # Sub-dollar (< 1) values preserve 4 decimals unless explicitly in a sum/total context
        self.assertEqual(ar.print_refs(f"CA${{{{{rid}#row=0.sub_val}}}}", [ev])[0], "CA$0.1875")
        self.assertEqual(ar.print_refs(f"Total CA${{{{{rid}#row=0.sub_val}}}}", [ev])[0], "Total CA$0.19")
        # Multi-row markdown table preserves Unit Price column cells while rounding Extended Total column
        tbl = (
            "| Item | Unit Price | Extended Total |\n"
            "|---|---|---|\n"
            f"| Cap A | CA${{{{{rid}#row=0.raw_num}}}} | CA${{{{{rid}#row=0.total_cad}}}} |\n"
            f"| Cap B | CA${{{{{rid}#row=1.raw_num}}}} | CA${{{{{rid}#row=1.total_cad}}}} |"
        )
        rendered_tbl = ar.print_refs(tbl, [ev])[0]
        self.assertIn("| Cap A | CA$14.2505 | CA$67,898.77 |", rendered_tbl)
        self.assertIn("| Cap B | CA$2.3456 | CA$12,500.43 |", rendered_tbl)
        # Explicit | 4 precision is honored
        self.assertEqual(ar.print_refs(f"CA${{{{{rid}#row=0.total_cad | 4}}}}", [ev])[0], "CA$67,898.7677")
        # Non-currency numbers are untouched
        self.assertEqual(ar.print_refs(f"Ratio {{{{{rid}#row=0.ratio}}}}", [ev])[0], "Ratio 1.2346")

    def test_currency_flags_detect_4_decimal_leaks_and_mixed_currency_bare_dollars_without_false_positives(self):
        # 4-decimal currency leak flagged; unit prices, FX quotes, table price cols, and sub-dollar ignored
        self.assertEqual(ar.overprecise_currency_amounts("Total is CA$67,898.7677."), ["CA$67,898.7677"])
        self.assertEqual(ar.overprecise_currency_amounts("Unit price is CA$0.0425/kg."), [])
        self.assertEqual(ar.overprecise_currency_amounts("Price is CA$14.2505 each and US$2.3456 carton."), [])
        self.assertEqual(ar.overprecise_currency_amounts("FX: 1.3845 CAD (1 USD = 1.3845 CAD)."), [])
        self.assertEqual(ar.overprecise_currency_amounts("Cap cost CA$0.1875."), [])
        self.assertEqual(
            ar.overprecise_currency_amounts(
                "| Item | Unit Price | Amount |\n"
                "|---|---|---|\n"
                "| Bottle A | CA$1.2345 | CA$500.00 |\n"
                "| Bottle B | CA$2.3456 | CA$600.00 |"
            ),
            [],
        )

        # Mixed CAD & USD with bare $ is flagged
        mixed = "Acme owes CA$12,000.00 and Beta owes US$8,000.00. Total exposure is $20,000.00."
        self.assertEqual(ar.mixed_currency_bare_dollars(mixed), ["$20,000.00"])
        self.assertEqual(len(ac.currency_flags(mixed)), 1)
        self.assertEqual(ac.needs_sync_check(mixed, []), (True, "currency_formatting"))

        # "CAD $12,000.00" and "USD -$500.00" are explicitly labeled -> NOT flagged
        spaced_curr = "Acme owes CAD $12,000.00 and Beta has USD -$500.00 credit."
        self.assertEqual(ar.mixed_currency_bare_dollars(spaced_curr), [])

        # Table headers declaring explicit currency codes (Balance (CAD), Balance (USD)) -> NOT flagged
        curr_header_tbl = (
            "Balances across currencies (CAD and USD):\n\n"
            "| Customer | Balance (CAD) | Balance (USD) |\n"
            "|---|---|---|\n"
            "| Acme | $12,000.00 | $0.00 |\n"
            "| Beta | $0.00 | $8,000.00 |"
        )
        self.assertEqual(ar.mixed_currency_bare_dollars(curr_header_tbl), [])

        # Single-currency section headings propagate to lines & tables underneath, and reset on peer heading
        sectioned = (
            "### CAD Receivables\n"
            "- Acme owes $12,000.00.\n\n"
            "| Customer | Open Balance |\n"
            "|---|---|\n"
            "| Acme | $12,000.00 |\n\n"
            "### USD Receivables\n"
            "- Beta owes $8,000.00.\n\n"
            "### Combined Notes\n"
            "Unlabeled combined figure: $20,000.00."
        )
        self.assertEqual(ar.mixed_currency_bare_dollars(sectioned), ["$20,000.00"])

        # Single-currency answer with $ is NOT flagged
        single = "All balances are in CAD. Acme owes $12,000.00 and Beta owes $8,000.00."
        self.assertEqual(ar.mixed_currency_bare_dollars(single), [])
        self.assertEqual(ac.currency_flags(single), [])

        # Mixed currencies with explicit codes on every figure (or table with Currency column) is NOT flagged
        clean_mixed = (
            "Acme owes CA$12,000.00 and Beta owes US$8,000.00.\n\n"
            "| Customer | Currency | Balance |\n"
            "|---|---|---|\n"
            "| Acme | CAD | $12,000.00 |\n"
            "| Beta | USD | $8,000.00 |"
        )
        self.assertEqual(ar.mixed_currency_bare_dollars(clean_mixed), [])
        self.assertEqual(ac.currency_flags(clean_mixed), [])


if __name__ == "__main__":
    unittest.main()
