"""Social insurance numbers and bank account numbers out of every text a model is given
(security plan 12-14, part D: "SIN and bank numbers are masked before anything goes to
Claude").

Who decides: a fixed SAFETY rule (business rule 11; ``tools/decision-rules.json`` keep, class
``safety``), the same kind as payment-card masking (``operating.card_text``). It is applied on
the MODEL's path only: ``card_text.mask_model`` (= ``mask_served`` then this) behind the one
masked entry of every model call (``run_model`` / ``spawn_model`` for model processes, the MCP
hosts' ``mask_model_in`` for tool results, the Messages API body); what people see on screen
(``mask_served``) keeps these numbers until that effect is measured and approved. It is live
(no switch): the owner approved masking before Claude. Nothing here decides what a text or a record IS; it only blanks digits of a
number shaped and placed as below. The capture keeps the source exactly as it is.

**Social insurance number** (Canada): nine digits passing the Luhn check, first digit 1-7
or 9 (0 and 8 are never issued to people), written

* 3-3-3 with one kind of separator (``130 692 544``, ``130-692-544``) or nine unbroken
  digits, within ``NEAR`` characters of a SIN label (``SIN``, ``S.I.N.``, ``NAS``, "social
  insurance", "assurance sociale") or of a word only a pay or tax slip prints beside one (T4,
  CRA, CPP/QPP, RPC/RRQ, ROE, payroll, employee). Measured 12-14 on real mail and documents
  (``tools/id_numbers_measure.py``): a Luhn-valid 3-3-3 number with neither near it was a
  company register number (SIREN, ACN, VAT) or a meeting id, never a SIN; one nine-digit run
  in ten passes Luhn, so an order, lot or tracking number alone is left as it is. A number
  right after a business-number label (``Business #``, ``BN``) is a company's, and stays.

Shown as ``•••-•••-286`` (the last three digits, as a card shows its last four).

**Bank account number**:

* an IBAN (its country's exact registry length, unbroken or in groups of four) whose ISO 13616
  mod-97 check holds: masked wherever it stands; shown as its country,
  check digits and last four (``GB82 •••• •••• 5432``);
* a number written after an account label (account, acct, a/c, compte, with an optional
  "no", "number" or "#") with a bank word within ``NEAR`` characters (bank, transit,
  institution, routing, ABA, IBAN, SWIFT, BIC, ACH/EFT, EFT instructions/details/transfer,
  beneficiary, wire transfer, direct
  deposit, deposit account, void cheque, chequing/checking/savings account): 5-20 digits,
  single blanks or dashes allowed between them.
  A customer, supplier or ledger account number with no bank word near it is a business
  number and stays, and so does one labelled as a customer, vendor, supplier, client or
  ledger account (G/L, GL, ledger, cash, A/P, A/R) even beside a bank word;
* a cheque's MICR line or a written transit-institution-account (``12345-003-1234567``,
  ``12345 003 1234567``) with a bank word near it.

Shown as its last four digits (``••••4567``). Transit, institution, routing and SWIFT/BIC
codes identify a branch, not an account: they are not masked.

The rule is idempotent and never raises; a non-string comes back unchanged.
"""
from __future__ import annotations

import re
from typing import Any

DOT = "•"
NEAR = 80

# a label starts a word, or follows an escaped line break (``\n`` inside JSON text)
_START = r"(?:(?<=\\[nrt])|\b)"

_APART = r"(?:(?<=\\[nrt])|(?<![\w.,/-]))"
_SIN_GROUPED = re.compile(_APART + r"([1-79]\d{2})([ \-])(\d{3})\2(\d{3})(?![\w/-]|[.,]\d)")
_SIN_RUN = re.compile(_APART + r"([1-79]\d{8})(?![\w/-]|[.,]\d)")
# a SIN label, or a word only a pay or tax slip prints next to one (a T4 lists employees'
# SINs under "CRA"/"RPC/RRQ" headings with no "SIN" beside each): measured 12-14, a 3-3-3
# number with neither near it was a company register (SIREN, ACN, VAT) or meeting id
_SIN_LABEL = re.compile(r"(?-i:" + _START + r"(?:NAS|CRA|CPP|QPP|RPC|RRQ|ROE|T4[AE]?)\b)"
                        r"|" + _START + r"(?:S\.?I\.?N|social\s+insurance|assurance\s+sociale|"
                        r"payroll|employee|employ[ée]e?|record\s+of\s+employment)\b", re.I)

# ISO 13616 IBAN registry: country -> length (an IBAN is its country's exact length, written
# unbroken or in groups of four)
# a business number's own label right before a nine-digit run (``CRA Business # ...``, ``BN``):
# a company's number, not a person's (measured 12-14: 4 of 14 SIN-shaped hits)
_BUSINESS_NUMBER = re.compile(r"(?:business\s*(?:#|no\.?|number)|\bBN)\s*[:#]?\s*$", re.I)

_IBAN_LENGTH = {
    "AD": 24, "AE": 23, "AL": 28, "AT": 20, "AZ": 28, "BA": 20, "BE": 16, "BG": 22, "BH": 22,
    "BR": 29, "BY": 28, "CH": 21, "CR": 22, "CY": 28, "CZ": 24, "DE": 22, "DK": 18, "DO": 28,
    "EE": 20, "EG": 29, "ES": 24, "FI": 18, "FO": 18, "FR": 27, "GB": 22, "GE": 22, "GI": 23,
    "GL": 18, "GR": 27, "GT": 28, "HR": 21, "HU": 28, "IE": 22, "IL": 23, "IQ": 23, "IS": 26,
    "IT": 27, "JO": 30, "KW": 30, "KZ": 20, "LB": 28, "LC": 32, "LI": 21, "LT": 20, "LU": 20,
    "LV": 21, "MC": 27, "MD": 24, "ME": 22, "MK": 19, "MR": 27, "MT": 31, "MU": 30, "NL": 18,
    "NO": 15, "PK": 24, "PL": 28, "PS": 29, "PT": 25, "QA": 29, "RO": 24, "RS": 22, "SA": 24,
    "SC": 31, "SE": 24, "SI": 19, "SK": 24, "SM": 27, "ST": 25, "SV": 28, "TL": 23, "TN": 24,
    "TR": 26, "UA": 29, "VA": 22, "VG": 24, "XK": 20}
_IBAN = re.compile(r"(?:(?<=\\[nrt])|(?<![\w]))([A-Z]{2}\d{2}(?:[A-Z0-9]{11,30}|(?: [A-Z0-9]{4}){2,7}"
                   r"(?: [A-Z0-9]{1,3})?))(?![\w])")

# a bank word that only bank payment details print (measured 12-14/15: a lone "deposit",
# "wire", "EFT", "savings" or "checking" sat beside customer, vendor and carrier account
# numbers in AR/AP text ("FedEx acct ... eft payment was received"),
# and so did the vendor export's own field ``BANKID: BANK``)
_BANK_WORD = re.compile(_START + r"(?<!BANKID: )(?:bank(?:ing)?|transit|institution|routing|ABA|IBAN|"
                        r"SWIFT|BIC|ACH/EFT|EFT\s+(?:instructions|details|information|transfer)|beneficiary|"
                        r"wire\s+transfer|direct\s+deposit|"
                        r"deposit\s+account|void(?:ed)?\s+che(?:que|ck)|"
                        r"(?:chequing|checking|savings)\s+account)\b", re.I)
_ACCOUNT = re.compile(r"(?P<label>" + _START + r"(?<!G/L )(?<!GL )(?<!ledger )(?<!cash )(?<!A/P )(?<!A/R )(?<!customer )(?<!vendor )"
                      r"(?<!supplier )(?<!client )(?:account|acct|a/c|compte)\.?"
                      r"(?:\s*(?:no\.?|number|num\.?|#|n[o°º]))?\s*[:#.\-]?\s{0,3})"
                      r"(?P<value>\d(?:[ \-]?\d){4,19})(?![\w/]|[.,]\d)", re.I)
_MICR = re.compile(_APART + r"(?P<value>\d{5}([ \-])\d{3}\2\d{7,12})(?![\w/-]|[.,]\d)")

_DIGIT3 = re.compile(r"\d{3}")


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2:
            n = n * 2 - 9 if n > 4 else n * 2
        total += n
    return total % 10 == 0


def _iban_valid(compact: str) -> bool:
    if _IBAN_LENGTH.get(compact[:2]) != len(compact):
        return False
    moved = compact[4:] + compact[:4]
    try:
        number = "".join(str(int(ch, 36)) for ch in moved)
    except ValueError:
        return False
    return int(number) % 97 == 1


def _near(text: str, start: int, end: int, label: "re.Pattern[str]") -> bool:
    return label.search(text, max(0, start - NEAR), min(len(text), end + NEAR)) is not None


def _last(digits: str, keep: int) -> str:
    return digits[-keep:]


def _spans(text: str) -> list[tuple[int, int, str]]:
    """``(start, end, shown)`` of every number this rule masks, not overlapping."""
    found: list[tuple[int, int, str]] = []
    for m in _SIN_GROUPED.finditer(text):
        digits = m.group(1) + m.group(3) + m.group(4)
        if _luhn(digits) and _near(text, m.start(), m.end(), _SIN_LABEL) \
                and not _BUSINESS_NUMBER.search(text, max(0, m.start() - 25), m.start()):
            found.append((m.start(), m.end(), f"{DOT * 3}-{DOT * 3}-{digits[-3:]}"))
    for m in _SIN_RUN.finditer(text):
        if _luhn(m.group(1)) and _near(text, m.start(), m.end(), _SIN_LABEL) \
                and not _BUSINESS_NUMBER.search(text, max(0, m.start() - 25), m.start()):
            found.append((m.start(), m.end(), f"{DOT * 3}-{DOT * 3}-{m.group(1)[-3:]}"))
    for m in _IBAN.finditer(text):
        compact = m.group(1).replace(" ", "")
        if _iban_valid(compact):
            found.append((m.start(), m.end(),
                          f"{compact[:4]} {DOT * 4} {DOT * 4} {compact[-4:]}"))
    for m in _ACCOUNT.finditer(text):
        value = m.group("value")
        digits = re.sub(r"\D", "", value)
        if len(digits) < 5:
            continue
        if not _near(text, m.start(), m.end(), _BANK_WORD):
            continue
        found.append((m.start("value"), m.end("value"), DOT * 4 + _last(digits, 4)))
    for m in _MICR.finditer(text):
        if _near(text, m.start(), m.end(), _BANK_WORD):
            digits = re.sub(r"\D", "", m.group("value"))
            found.append((m.start(), m.end(), DOT * 4 + _last(digits, 4)))
    found.sort()
    out: list[tuple[int, int, str]] = []
    at = -1
    for start, end, shown in found:
        if start >= at:
            out.append((start, end, shown))
            at = end
    return out


def mask_id_numbers(text: Any) -> Any:
    """``text`` with every social insurance number and bank account number masked (module
    doc). A non-string, or a text with no three digits in a row, comes back as it is."""
    if not isinstance(text, str) or len(text) < 9 or _DIGIT3.search(text) is None:
        return text
    spans = _spans(text)
    if not spans:
        return text
    parts: list[str] = []
    at = 0
    for start, end, shown in spans:
        parts.append(text[at:start])
        parts.append(shown)
        at = end
    parts.append(text[at:])
    return "".join(parts)


def counts(text: Any) -> dict[str, int]:
    """How many of each kind ``text`` holds (measuring and audits; never the numbers)."""
    out = {"sin": 0, "iban": 0, "account": 0}
    if not isinstance(text, str) or len(text) < 9 or _DIGIT3.search(text) is None:
        return out
    for _start, _end, shown in _spans(text):
        if shown.startswith(f"{DOT * 3}-"):
            out["sin"] += 1
        elif shown[:2].isalpha():
            out["iban"] += 1
        else:
            out["account"] += 1
    return out


def might_hold(text: str) -> bool:
    """The cheap gate ``card_text`` uses before scanning: False only for a text this rule
    always leaves as it is."""
    return len(text) >= 9 and _DIGIT3.search(text) is not None


__all__ = ["DOT", "NEAR", "counts", "mask_id_numbers", "might_hold"]
