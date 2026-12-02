"""Finishing a draft quote (``operating.quote_draft``): the customer's document in the PLX
quote layout checked into the repo (``templates/plx/customer_quote.json``, learned from the
PLX quotes staff sent), the email to the customer, and the record wherever quotes live.

* **Document**: the template's header, one row for the quoted option with one price column
  per tier, its terms and closing lines. Prices only: never a cost, margin or rate.
* **Email**: the template's subject and lines, the document attached; prepared for the
  person's two-step confirm, never sent here.
* **Record**: Sage is the live ERP and has no write path, so the quote is kept in the
  Workbench's own store with the exact lines to key into Sage (``sage_entry``); a Business
  Central sales quote is prepared for confirm only when BC holds exactly one customer record
  for the customer and every quoted item (``bc_change``); otherwise it says why not.

Pure: nothing here reads a store or writes anywhere. Evidence label: ``isolated-fixture``.
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from operating import quote_draft as qd

TEMPLATE = Path(__file__).resolve().parent.parent / "templates" / "plx" / "customer_quote.json"


def template(path: Optional[Path] = None) -> dict[str, Any]:
    """The checked-in PLX quote template; a missing or malformed one refuses (never a default
    layout in its place)."""
    try:
        got = json.loads((path or TEMPLATE).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise qd.QuoteRefused("template_unreadable",
                              f"The PLX quote template could not be read ({type(exc).__name__}).")
    if got.get("schema") != "plx-quote-template/v1":
        raise qd.QuoteRefused("template_unreadable", "The PLX quote template is not one this "
                                                     "version reads.")
    return got


def quote_number(draft: Mapping[str, Any], today: str, tpl: Mapping[str, Any]) -> str:
    day = dt.date.fromisoformat(today[:10])
    pattern = str(tpl.get("quote_number") or "Q_{ddmmyyyy}.{n}")
    return pattern.replace("{ddmmyyyy}", day.strftime("%d%m%Y")).replace(
        "{n}", str(draft["id"])[-4:].upper())


def _fill(text: str, values: Mapping[str, Any]) -> str:
    out = str(text)
    for k, v in values.items():
        out = out.replace("{" + k + "}", str(v))
    return out


def priced_rows(draft: Mapping[str, Any], figs: Mapping[str, Any]) -> dict[str, Any]:
    """The selected option's price per tier, or why it cannot be quoted (a tier with no
    price: its cost is not stated)."""
    opt = next((o for o in figs["options"] if o["id"] == draft.get("selected")), None)
    if opt is None:
        raise qd.QuoteRefused("no_option", "No option is selected.")
    missing = [t["quantity"] for t in opt["tiers"] if not t.get("price")]
    if missing:
        raise qd.QuoteRefused("not_priced", "These quantities have no price because a cost is "
                              "not stated: " + ", ".join(missing) + ". " +
                              "; ".join(opt.get("gaps") or []))
    src = next(o for o in draft["options"] if o["id"] == opt["id"])
    return {"option": src, "figures": opt,
            "prices": [(t["quantity"], t["price"]) for t in opt["tiers"]]}


def document_content(draft: Mapping[str, Any], figs: Mapping[str, Any], *, today: str,
                     tpl: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """``{"name", "content", "quote_number", "valid_until"}``: the customer's quote as Markdown
    (headings, a table) in the template's layout, made into a file by the document maker."""
    tpl = tpl or template()
    rows = priced_rows(draft, figs)
    number = quote_number(draft, today, tpl)
    valid = (dt.date.fromisoformat(today[:10])
             + dt.timedelta(days=int(tpl.get("valid_days") or 30))).isoformat()
    cust = (draft.get("customer") or {}).get("name") or ""
    product = rows["option"]["product"]
    unit = product.get("selling_unit") or "unit"
    values = {"customer": cust, "quote_number": number, "date": today[:10],
              "valid_until": valid, "currency": draft["quote_currency"], "unit": unit}
    lines = [f"# {_fill(tpl['title'], values)}", ""]
    for label, key in tpl["header"]:
        lines.append(f"**{label}** {values.get(key, '')}  ")
    lines.append("")
    cols = list(tpl["table"]["item_columns"])
    tiers = [q for q, _ in rows["prices"]]
    lines.append("| " + " | ".join(cols + [f"{int(qd.dec(q)):,}" if qd.dec(q) == int(qd.dec(q))
                                            else q for q in tiers]) + " |")
    lines.append("|" + "---|" * (len(cols) + len(tiers)))
    case_qty = product.get("each_per_unit") or ""
    item_cells = [product.get("item_code") or "", product.get("name") or "",
                  f"{case_qty} {'EA' if case_qty else ''}".strip()]
    money_sign = "US$" if draft["quote_currency"] == "USD" else "CA$"
    lines.append("| " + " | ".join(item_cells + [f"{money_sign}{p}" for _, p in rows["prices"]])
                 + " |")
    lines.append("")
    lines.append(f"{tpl['table']['quantity_row_label']} " + ", ".join(
        f"{q} {unit}" for q in tiers))
    lines.append("")
    lines.append(_fill(tpl["table"]["price_note"], values))
    lines.append("")
    lines.append(f"**{tpl['terms_heading']}**")
    for t in tpl["terms"]:
        lines.append(f"- {_fill(t, values)}")
    for note in draft.get("notes") or []:
        lines.append(f"- {note}")
    lines.append("")
    lines.extend(tpl["closing"])
    return {"name": f"{_fill(tpl['title'], values)} {number}", "content": "\n".join(lines),
            "quote_number": number, "valid_until": valid}


def email(draft: Mapping[str, Any], figs: Mapping[str, Any], doc: Mapping[str, Any], *,
          sender: str, to: Sequence[str], tpl: Optional[Mapping[str, Any]] = None
          ) -> dict[str, Any]:
    """The customer email for the quote (subject, body, recipients); prepared, never sent."""
    tpl = tpl or template()
    rows = priced_rows(draft, figs)
    product = rows["option"]["product"]
    unit = product.get("selling_unit") or "unit"
    contact = ((draft.get("customer") or {}).get("contact_person") or "").split(" ")[0]
    sign = "US$" if draft["quote_currency"] == "USD" else "CA$"
    values = {"quote_number": doc["quote_number"], "product": product.get("name") or "",
              "currency": draft["quote_currency"], "unit": unit,
              "valid_until": doc["valid_until"], "sender": sender or "",
              "greeting": f"Hi {contact}," if contact else "Hello,",
              "price_lines": "\n".join(f"- {q} {unit}: {sign}{p} per {unit}"
                                       for q, p in rows["prices"])}
    body = "\n\n".join(_fill(line, values) for line in tpl["email"]["body"]).strip()
    return {"to": list(to), "cc": [], "subject": _fill(tpl["email"]["subject"], values),
            "body": body}


def sage_entry(draft: Mapping[str, Any], figs: Mapping[str, Any], doc: Mapping[str, Any]
               ) -> dict[str, Any]:
    """What to key into a Sage O/E quote, exactly (Sage has no write path)."""
    rows = priced_rows(draft, figs)
    product = rows["option"]["product"]
    return {"system": "sage", "document": "O/E quote",
            "customer_number": (draft.get("customer") or {}).get("customer_code"),
            "reference": doc["quote_number"], "expiration_date": doc["valid_until"],
            "currency": draft["quote_currency"],
            "lines": [{"item_number": product.get("item_code"), "quantity": q,
                       "unit": product.get("selling_unit"), "unit_price": p}
                      for q, p in rows["prices"]],
            "note": "Sage is the live ERP and the Workbench has no write path to it: key these "
                    "lines into a Sage O/E quote. Several tiers are several lines of one quote "
                    "or one quote per tier, as you quote them in Sage."}


def bc_change(draft: Mapping[str, Any], figs: Mapping[str, Any], doc: Mapping[str, Any],
              bc: Mapping[str, Any], *, today: str) -> dict[str, Any]:
    """``{"request": the plx.prepare_write arguments}`` for a BC sales quote, or
    ``{"why": ...}`` when BC does not hold exactly one customer record for the customer and
    an item record for the product in that customer's company (never guessed between two)."""
    rows = priced_rows(draft, figs)
    product = rows["option"]["product"]
    custs = list(bc.get("customers") or [])
    if not custs:
        return {"why": "Business Central holds no customer record for "
                       f"{(draft.get('customer') or {}).get('name')} (its codes: "
                       f"{(draft.get('customer') or {}).get('codes') or 'none'})."}
    want = {product.get("fm_code"), product.get("item_code")} - {None, ""}
    # a quote can only be written in a company that holds the item too
    with_item = {i.get("company_id") for i in bc.get("items") or [] if i.get("number") in want}
    if len(custs) > 1 and len([c for c in custs if c.get("company_id") in with_item]) == 1:
        custs = [c for c in custs if c.get("company_id") in with_item]
    if len(custs) > 1:
        return {"why": "Business Central holds more than one customer record for this customer ("
                       + ", ".join(f"{c.get('number')} in company {c.get('company_id')}"
                                   for c in custs) + "): say which one."}
    cust = custs[0]
    company = cust.get("company_id")
    items = [i for i in bc.get("items") or [] if i.get("company_id") == company
             and i.get("number") in want]
    if len({i.get("number") for i in items}) != 1:
        return {"why": f"Business Central's company {company} holds "
                       + ("no item record" if not items else "more than one item record")
                       + f" for {product.get('item_code')} ({', '.join(sorted(want))})."}
    number = items[0]["number"]
    change: dict[str, Any] = {"customerNumber": cust.get("number"),
                              "externalDocumentNumber": doc["quote_number"],
                              "documentDate": today[:10], "validUntilDate": doc["valid_until"],
                              "lines": [{"lineType": "Item", "lineObjectNumber": number,
                                         "description": (product.get("name") or "")[:100],
                                         "quantity": q, "unitPrice": p}
                                        for q, p in rows["prices"]]}
    if draft["quote_currency"] != "CAD":
        change["currencyCode"] = draft["quote_currency"]
    return {"request": {"system": "bc", "operation": "sales_quote_create",
                        "target": {"company_id": company}, "change": change,
                        "reason": f"Record quote {doc['quote_number']} for "
                                  f"{cust.get('name')} in Business Central.",
                        "citations": [cust.get("handle"), items[0].get("handle")]},
            "customer": cust, "item": items[0]}


__all__ = ["TEMPLATE", "bc_change", "document_content", "email", "priced_rows", "quote_number",
           "sage_entry", "template"]
