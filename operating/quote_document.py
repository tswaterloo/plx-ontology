"""What a draft quote's customer document prints besides its items, from the customer's own
records (``quote_evidence.customer_documents``), the way Petra's Sage quotation prints it:

* **header**: the company's letterhead (as its own last sent quotation prints it,
  ``report_page.letterhead_lines``), Sold To and Ship To (who the customer's newest Sage
  invoice was billed and shipped to; the customer's own address where an invoice states
  none), the customer number, salesperson, terms and currency;
* **charges** (``charge_rule``): the misc charges and taxes Sage applies to this customer, read
  from their newest invoice and checked against their other ones: a misc charge (SURG
  "Transportation surcharge") as a share of the item total or a flat amount, whichever their
  invoices show; each tax authority (GST) at the rate Sage applied on their lines, else at
  the rate their invoice's tax is of its subtotal. Never a constant: no invoice, no charge
  and no tax line (said);
* **totals** (``totals``): per tier, the items, each charge, the subtotal, each tax and the
  total, Decimal to the cent (half up, as Sage rounds).

Every value says where it was read (``basis``); what no record holds is a ``gap`` in plain
words, never a blank that reads as nothing. Nothing here reads a store.

Evidence label: ``isolated-fixture`` (``operating/tests/test_quote_draft.py``); the rule was
read on the Fairmont Chateau Lake Louise's invoices on the box (IN1000180793: 370.00 of items,
SURG 29.60, GST 19.98 on 399.60), see the commit message.
"""
from __future__ import annotations

from collections import OrderedDict
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Mapping, Optional, Sequence

CENT = Decimal("0.01")
SHARE = Decimal("0.000001")
HUNDRED = Decimal(100)
PARTY_PARTS = ("name", "city", "province", "postal_code", "country")
# what no served record holds, said once where it is missing
STREET_GAP = ("street line: no record served holds it for this customer (the Portal's "
              "reporting API does not serve Sage street lines: ar_customer textstre1-4, "
              "O/E biladdr/shpaddr); the company's own last quotation or invoice to them "
              "prints it")
TERMS_GAP = ("terms code: no record served holds it (Sage ar_customer codeterm is not on the "
             "Portal reporting API's allowlist); the company's own last quotation to them "
             "prints it")


def _dec(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    try:
        got = Decimal(repr(value) if isinstance(value, float) else str(value).strip())
    except ArithmeticError:
        return None
    except ValueError:
        return None
    return got if got.is_finite() else None


def _s(value: Any) -> Optional[str]:
    text = " ".join(str(value or "").split())
    return text or None


def cents(value: Decimal) -> Decimal:
    return value.quantize(CENT, ROUND_HALF_UP)


def _money(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else format(cents(value), "f")


def _withheld(row: Mapping[str, Any], column: str) -> bool:
    return column in (row.get("withheld") or ())


def _party(inv: Mapping[str, Any], side: str) -> dict[str, Optional[str]]:
    return {p: _s(inv.get(f"{side}_{p}")) for p in PARTY_PARTS}


def header(documents: Mapping[str, Any], customer: Mapping[str, Any],
           letterhead: Sequence[str], currency: str) -> dict[str, Any]:
    """The document's header as the records state it: ``company`` (the letterhead lines),
    ``sold_to`` and ``ship_to`` (name, street lines, city, province, postal code, country and
    the record each was read from), ``customer_no``, ``salesperson``, ``terms``, ``currency``
    and ``gaps`` (what no record holds)."""
    own = documents.get("customer") or {}
    gaps: list[str] = []
    invoices = list(documents.get("invoices") or ())
    # the newest invoice that says who it was billed to: Sage prints its own Sold To / Ship To
    stated = next((i for i in invoices if any(_s(i.get(f"bill_to_{p}")) for p in PARTY_PARTS)),
                  None)
    street = [x for x in (_s(own.get("address_line1")), _s(own.get("address_line2"))) if x]
    acct = {"name": _s(customer.get("name")), "city": _s(own.get("city")),
            "province": _s(own.get("province")), "postal_code": _s(own.get("postal_code")),
            "country": _s(own.get("country"))}

    def side(key: str) -> dict[str, Any]:
        if stated is not None and any(_s(stated.get(f"{key}_{p}")) for p in PARTY_PARTS):
            got = _party(stated, key)
            got["name"] = got["name"] or acct["name"]
            basis = (f"as Sage {'billed' if key == 'bill_to' else 'shipped'} invoice "
                     f"{stated.get('invoice_number')} ({stated.get('invoice_date')})")
        else:
            got = dict(acct)
            basis = "the customer's account" if any(
                acct[p] for p in PARTY_PARTS if p != "name") else "the customer's name only"
        got["street"] = list(street)
        got["basis"] = basis + ("; street from the customer's BC card" if street else "")
        return got
    sold, ship = side("bill_to"), side("ship_to")
    if not street:
        gaps.append(STREET_GAP)
    if stated is None and not any(acct[p] for p in ("postal_code",)):
        gaps.append("postal code: no invoice of theirs states who it was billed to and their "
                    "account holds none")
    if not letterhead:
        gaps.append("letterhead: no quotation the company sent is on record to read it from")
    salesperson = _s(customer.get("salesperson")) or _s(own.get("salesperson"))
    if salesperson is None:
        gaps.append("salesperson: their account names none")
    gaps.append(TERMS_GAP)
    return {"company": {"letterhead": list(letterhead),
                        "basis": "as the company's own last sent quotation prints it"},
            "sold_to": sold, "ship_to": ship,
            "customer_no": _s(customer.get("customer_code")), "salesperson": salesperson,
            "terms": None, "currency": currency,
            "tax_group": _s((stated or {}).get("tax_group")) or _s(own.get("tax_group")),
            "gaps": gaps}


def _by_invoice(lines: Sequence[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    out: dict[str, list[Mapping[str, Any]]] = {}
    for ln in lines:
        out.setdefault(str(ln.get("invoice_number") or ""), []).append(ln)
    return out


def _items_and_misc(lines: Sequence[Mapping[str, Any]], currency: str
                    ) -> tuple[Optional[Decimal], "OrderedDict[tuple, Decimal]", list[str]]:
    """An invoice's item total and its misc charges by (code, words), in ``currency``; the
    problems that keep its numbers from being read (a withheld or another-currency amount)."""
    items, misc, problems = Decimal(0), OrderedDict(), []
    for ln in lines:
        kind = str(ln.get("line_type") or "")
        if kind not in ("item", "misc"):
            continue
        rev = _dec(ln.get("revenue"))
        if rev is None:
            if _withheld(ln, "revenue"):
                problems.append("its line amounts are withheld from you")
            continue
        if str(ln.get("revenue_currency") or "").upper() != currency:
            problems.append(f"a line is in {ln.get('revenue_currency')}, not {currency}")
            continue
        if kind == "item":
            items += rev
        elif rev != 0:
            key = (_s(ln.get("misc_charge")), _s(ln.get("description")))
            misc[key] = misc.get(key, Decimal(0)) + rev
    return (items if items > 0 else None), misc, problems


def charge_rule(documents: Mapping[str, Any], currency: str) -> dict[str, Any]:
    """The misc charges and taxes Sage applies to this customer, from their newest invoice in
    the quote's currency with items on it, checked against their other invoices:

    * ``charges``: each misc charge (``code``, ``description``) as ``share`` of the item total
      when their invoices carrying it state one share, ``flat`` when they state one amount
      over different item totals, else the newest invoice's share (said: it varies);
    * ``taxes``: each tax authority at the rate Sage applied on that invoice's lines; without
      stated rates, one tax at the rate its tax (total less subtotal) is of its subtotal,
      named by its tax group;
    * ``basis`` (the invoice read) and ``gaps``. No invoice: no charge, no tax (said)."""
    invoices = [i for i in documents.get("invoices") or ()
                if str(i.get("total_currency") or i.get("subtotal_currency") or "").upper()
                == currency]
    by_inv = _by_invoice(documents.get("lines") or ())
    gaps: list[str] = []
    base, read = None, None
    for inv in invoices:
        items, misc, problems = _items_and_misc(by_inv.get(str(inv.get("invoice_number")), ()),
                                                currency)
        if problems:
            gaps.append(f"invoice {inv.get('invoice_number')}: " + "; ".join(sorted(set(problems))))
            continue
        if items is not None:
            base, read = inv, (items, misc)
            break
    if base is None:
        return {"charges": [], "taxes": [], "basis": None,
                "gaps": gaps + [f"no {currency} invoice of theirs with items is on record, so no "
                                "surcharge or tax is added: add them if they apply"]}
    items, misc = read
    number = str(base.get("invoice_number"))
    where = f"invoice {number} ({base.get('invoice_date')})"
    others = []
    for inv in invoices:
        if inv is base:
            continue
        o_items, o_misc, problems = _items_and_misc(by_inv.get(str(inv.get("invoice_number")), ()),
                                                    currency)
        if not problems and o_items is not None:
            others.append((inv, o_items, o_misc))
    charges = []
    for (code, words), amount in misc.items():
        share = (amount / items).quantize(SHARE, ROUND_HALF_UP)
        seen = [(o_items, o_misc[(code, words)]) for _inv, o_items, o_misc in others
                if (code, words) in o_misc]
        shares = {(a / i).quantize(SHARE, ROUND_HALF_UP) for i, a in seen} | {share}
        amounts = {a for _i, a in seen} | {amount}
        totals = {i for i, _a in seen} | {items}
        label = code or words or "misc charge"
        on = f"on {len(seen) + 1} of their {len(others) + 1} {currency} invoices with items"
        if len(totals) > 1 and len(amounts) == 1 and len(shares) > 1:
            said = (f"{label}: {_money(amount)} {currency} flat, the same amount {on} "
                    f"(newest {where})")
            charges.append({"code": code, "description": words, "how": "flat",
                            "amount": _money(amount), "basis": said})
            continue
        pct = format((share * HUNDRED).normalize(), "f")
        if len(shares) == 1:
            said = f"{label}: {pct}% of the item total, as {on} (newest {where})"
        else:
            low, high = min(shares) * HUNDRED, max(shares) * HUNDRED
            said = (f"{label}: {pct}% of the item total as on {where}; it varies across their "
                    f"invoices ({format(low.normalize(), 'f')}% to "
                    f"{format(high.normalize(), 'f')}%, {on})")
        charges.append({"code": code, "description": words, "how": "share",
                        "share": format(share, "f"), "basis": said})
    taxes = _taxes(base, by_inv.get(number, ()), items + sum(misc.values(), Decimal(0)),
                   documents, where, gaps)
    return {"charges": charges, "taxes": taxes, "basis": where, "invoice": number,
            "invoice_handle": base.get("handle"), "gaps": gaps}


def _taxes(inv: Mapping[str, Any], lines: Sequence[Mapping[str, Any]], net: Decimal,
           documents: Mapping[str, Any], where: str, gaps: list[str]) -> list[dict[str, Any]]:
    """The taxes of ``inv`` as rates: each authority's rate as Sage stated it on the lines
    (when those rates give the invoice's own tax), else the one rate its tax is of ``net``."""
    sub, total = _dec(inv.get("subtotal")), _dec(inv.get("total"))
    if sub is None or total is None:
        gaps.append(f"tax: {where}'s subtotal or total is withheld from you, so no tax is added")
        return []
    tax = total - sub
    if sub <= 0:
        gaps.append(f"tax: {where} states no subtotal to read a rate from")
        return []
    if tax == 0:
        return [{"authority": None, "rate": "0", "basis": f"no tax on {where}"}]
    rates: "OrderedDict[str, set]" = OrderedDict()
    for ln in lines:
        auth, rate = _s(ln.get("tax_authority")), _dec(ln.get("tax_rate"))
        if auth and rate is not None and rate > 0:
            rates.setdefault(auth, set()).add(rate)
    if rates and all(len(v) == 1 for v in rates.values()):
        stated = [(a, next(iter(v))) for a, v in rates.items()]
        want = sum((cents(net * r / HUNDRED) for _a, r in stated), Decimal(0))
        if abs(want - tax) <= CENT * max(1, len(lines)):
            return [{"authority": a, "rate": format(r.normalize(), "f"),
                     "basis": f"{a} {format(r.normalize(), 'f')}% as Sage applied it on {where}"}
                    for a, r in stated]
        gaps.append(f"tax: the rates on {where}'s lines do not give its tax; its tax's share of "
                    "its subtotal is used")
    group = _s(inv.get("tax_group")) or _s((documents.get("customer") or {}).get("tax_group"))
    rate = (tax / sub * HUNDRED).quantize(Decimal("0.0001"), ROUND_HALF_UP).normalize()
    return [{"authority": group, "rate": format(rate, "f"),
             "basis": f"{group or 'tax'} {format(rate, 'f')}%: the tax on {where} "
                      f"({_money(tax)}) is that share of its subtotal ({_money(sub)})"}]


def totals(items: Decimal, rule: Mapping[str, Any]) -> dict[str, Any]:
    """One tier's document figures from its item total (Decimal, the extended prices): each
    charge, the subtotal, each tax and the total, to the cent."""
    lines, subtotal = [], cents(items)
    for c in rule.get("charges") or ():
        amount = (_dec(c.get("amount")) if c.get("how") == "flat"
                  else cents(items * Decimal(str(c.get("share")))))
        lines.append({**c, "extended": amount})
        subtotal += amount
    taxes = [{**t, "amount": cents(subtotal * Decimal(str(t.get("rate") or "0")) / HUNDRED)}
             for t in rule.get("taxes") or ()]
    tax = sum((t["amount"] for t in taxes), Decimal(0))
    return {"items": cents(items), "charges": lines, "subtotal": subtotal, "taxes": taxes,
            "tax": tax, "total": subtotal + tax}


__all__ = ["STREET_GAP", "TERMS_GAP", "charge_rule", "header", "totals"]
