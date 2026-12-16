"""Social insurance and bank account numbers never reach a model (security plan 12-14, part D),
while what people see on screen is unchanged (owner/coordinator 12-14: the screen effect is
not switched on until measured and approved). Rule cases are the shapes measured on real
mail and documents on 12-14 (``tools/id_numbers_measure.py``), with made-up numbers.
Evidence: isolated-fixture."""
from __future__ import annotations

import json
import unittest

from operating import card_text
from operating.id_numbers import counts, mask_id_numbers as m

SIN = "130692544"          # Luhn-valid, first digit 1
SIN_G = "130 692 544"


class RuleTests(unittest.TestCase):
    def test_sin_masked_only_near_a_sin_or_pay_slip_label(self):
        for text in (f"Social insurance number {SIN_G}", f"SIN: {SIN}", f"S.I.N. {SIN_G}",
                     f"T4 CRA employee 130-692-544", f"numéro d'assurance sociale {SIN_G}"):
            out = m(text)
            self.assertNotIn("692", out, text)
            self.assertIn("544", out)          # the last three stay, as a card's last four
        # the measured false positives: company registers, meeting ids, a business number
        for text in (f"RCS Lyon B {SIN_G}", f"ACN {SIN_G}", f"Meeting ID: {SIN_G}",
                     f"CRA Business # {SIN} Year-end", f"PO {SIN} shipped",
                     "SIN: 130 692 545"):      # Luhn fails
            self.assertEqual(m(text), text, text)

    def test_iban_by_registry_length_and_checksum(self):
        self.assertEqual(m("IBAN: GB82 WEST 1234 5698 7654 32."), "IBAN: GB82 •••• •••• 5432.")
        self.assertEqual(m("IBAN DE89370400440532013000"), "IBAN DE89 •••• •••• 3000")
        for text in ("BR123SC PINA COLADA SUPER CONC", "GB82 WEST 1234 5698 7654 33",
                     "OR1234567890 NUMBER", "DE8937040044053201300"):
            self.assertEqual(m(text), text, text)

    def test_account_numbers_only_beside_a_bank_word(self):
        self.assertEqual(m("Bank: TD Transit # 01234 Account #: 1234567"),
                         "Bank: TD Transit # 01234 Account #: ••••4567")
        self.assertEqual(m("Wire transfer: A/C NO.: 12-3456-78"),
                         "Wire transfer: A/C NO.: ••••5678")
        self.assertEqual(m("void cheque 01234-003-1234567"), "void cheque ••••4567")
        # the review's false positives (12-15): AR/AP words beside a customer or vendor number
        for text in ("Customer account 8821045 deposit received",
                     "Acct # 12345678 ENBRIDGE BANKID: BANK", "Account #: 1234567 Deposit",
                     "Vendor account 7654321 paid by bank transfer",
                     "3rd party bill FedEx acct 1234-5678-9 eft payment was received",
                     "Customer account number 1234567", "G/L Account: 12-34567-890 Bank",
                     "Cash Account: 1234567890; Pay Method: Wire",
                     "Routing 021000021 SWIFT CHASUS33"):   # branch ids are not accounts
            self.assertEqual(m(text), text, text)

    def test_json_stays_json_idempotent_and_never_raises(self):
        doc = json.dumps({"t": f"S.I.N.\n{SIN_G}", "b": "Bank RBC Account # 1234567"})
        out = m(doc)
        self.assertNotIn("692", json.loads(out)["t"])
        self.assertEqual(m(out), out)
        for odd in (None, 5, "", "123", b"SIN 130692544"):
            self.assertEqual(m(odd), odd)
        self.assertEqual(counts(f"SIN {SIN} IBAN GB82WEST12345698765432 bank acct 1234567"),
                         {"sin": 1, "iban": 1, "account": 1})


class FunnelTests(unittest.TestCase):
    TEXT = f"Payroll: SIN {SIN_G}; pay to Bank RBC Account # 1234567"

    def test_model_paths_get_masked_text(self):
        seen = []
        card_text.masked_call(lambda prompt: seen.append(prompt))(self.TEXT)
        spawned = []
        card_text.masked_spawn(lambda argv, cwd, env, timeout, **o:
                               spawned.append((argv, o["feed"]())))(
            ["claude", "-p", self.TEXT], "/", {}, 1, feed=lambda: self.TEXT)
        line = json.dumps({"id": 1, "result": {"content": [{"type": "text",
                                                            "text": self.TEXT}]}}).encode()
        tool = card_text.masked_mcp_line(line).decode()
        for got in (seen[0], spawned[0][0][2], spawned[0][1], tool,
                    json.dumps(card_text.mask_model_in({"a": [self.TEXT]}))):
            self.assertNotIn("692", got)
            self.assertNotIn("1234567", got)

    def test_screens_are_unchanged(self):
        self.assertEqual(card_text.mask_served(self.TEXT), self.TEXT)
        self.assertEqual(card_text.mask_served_in({"a": self.TEXT}), {"a": self.TEXT})


if __name__ == "__main__":
    unittest.main()
