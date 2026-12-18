"""``plx.quote``: a quote the Ask made, prepared for the person's two-step confirm.

There is no pricing here (owner 12-15: "why is the quote tool so hardcoded"). The Ask prices a
quote the way it answers anything: it reads the records with the general tools (contract and
list prices, invoice history, stock, costs, the account's state, freight history; the
guarded views withhold what the reader's door withholds), decides every line itself, makes
the customer's document (``plx.build_file`` or its workspace) and then calls this tool with
the lines it decided. What is kept here is the part with value of its own, the outbound
record of a quote, for any item, recipe or not:

* **the email** to the customer in the model's own words with the made document attached
  (a file this reader made, ``_document``), prepared on the prepared-writes desk;
* **the Business Central sales quote** with the lines as given, prepared on the same desk,
  only when BC holds exactly one customer record for the customer and one record for each
  line in that customer's company (conservative identity: never guessed between two, a line
  BC cannot hold is named, nothing half-prepared);
* **the Sage lines to key in** (Sage has no write path: an entry sheet, ``write_classes`` C).

Nothing is sent or written: each card waits for the person's two-step confirm. The desk keys a
prepared change by its content, so the same call again gives the same cards, never a second
email or quote. Every value is the model's (``source`` of each: the model's lines); a line
that is not a number, a currency that is not a code or an unknown argument is refused before
anything is prepared (fail closed: a write).

Evidence label: ``injected-transport`` (``operator_api/tests/test_quote_api.py``)."""
from __future__ import annotations

import logging
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Callable, Mapping, Optional, Sequence

LOG = logging.getLogger(__name__)
NAME = "plx.quote"
READ_SECONDS = 20.0
CENT = Decimal("0.01")
KINDS = ("item", "charge")
BC_LINE_TYPES = ("Item", "Account", "Charge")
_FILE_ID = re.compile(r"f_[0-9a-f]{24}")
_CURRENCY = re.compile(r"[A-Z]{3}")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")

SPEC = {
    "name": NAME,
    "description": (
        "Prepare a quote you made for the person to confirm: the email to the customer with "
        "your quote document attached, a Business Central sales quote, and the lines to key "
        "into Sage (Sage cannot be written). Making a customer a quote ends here: call it "
        "once the document is made, even when they did not ask to send it, since it only "
        "prepares (nothing is sent or written until they confirm each card), and say what "
        "it prepared. Nothing here prices anything: you decide every "
        "line from the records as for any question (the customer's contract or list price, "
        "what they were invoiced, discount breaks, stock, cost, holds, freight; plx.sql, "
        "plx.search, plx.read_document), make the customer's document first (plx.build_file "
        "or the workspace: laid out as the quote layout this person keeps when your context "
        "names one (their own, else the company's default), otherwise as the company's own "
        "sent quotations; the logo is /work/in/company-logo.<ext>), then call this with the "
        "same lines the document "
        "prints. customer: the name; customer_code: their number in Sage as the records hold "
        "it; reference and valid_until (YYYY-MM-DD): as your document prints them; currency: "
        "its code; lines: [{kind: item|charge, item_code (an item's number as the records hold "
        "it; a charge's code if it has one), description, quantity, unit, unit_price, "
        "bc_number and bc_line_type (Item|Account|Charge) when Business Central knows the "
        "line by another number, e.g. a freight charge's G/L account}]; file_id: the "
        "document; email_subject, email_body: your email for it; to: the customer's "
        "addresses (else the address Business Central holds); bc_customer: a BC customer "
        "number when BC holds several. The result says what was prepared and why anything "
        "was not; tell the person each card waits for their confirm. Called again with the "
        "same values it gives the same cards."),
    "inputSchema": {
        "type": "object", "additionalProperties": False,
        "required": ["customer", "customer_code", "reference", "currency", "lines", "file_id"],
        "properties": {
            "customer": {"type": "string", "maxLength": 200},
            "customer_code": {"type": "string", "maxLength": 60},
            "reference": {"type": "string", "maxLength": 60},
            "valid_until": {"type": "string", "maxLength": 10},
            "currency": {"type": "string", "maxLength": 3},
            "lines": {"type": "array", "items": {
                "type": "object", "additionalProperties": False,
                "required": ["kind", "description", "quantity", "unit_price"],
                "properties": {
                    "kind": {"type": "string", "enum": list(KINDS)},
                    "item_code": {"type": "string", "maxLength": 60},
                    "description": {"type": "string", "maxLength": 300},
                    "quantity": {"type": ["number", "string"]},
                    "unit": {"type": "string", "maxLength": 20},
                    "unit_price": {"type": ["number", "string"]},
                    "bc_number": {"type": "string", "maxLength": 60},
                    "bc_line_type": {"type": "string", "enum": list(BC_LINE_TYPES)}}}},
            "file_id": {"type": "string", "maxLength": 40},
            "email_subject": {"type": "string", "maxLength": 300},
            "email_body": {"type": "string", "maxLength": 20000},
            "to": {"type": "array", "items": {"type": "string", "maxLength": 200}},
            "bc_customer": {"type": "string", "maxLength": 40}}},
    "annotations": {"readOnlyHint": False, "destructiveHint": False},
}
FIELDS = frozenset(SPEC["inputSchema"]["properties"])          # type: ignore[index]
LINE_FIELDS = frozenset(SPEC["inputSchema"]["properties"]["lines"]["items"]["properties"])  # type: ignore[index]

# the person's words when no email could be prepared: no address given or on record
NO_EMAIL = ("No email was prepared: no address was given (to) and Business Central holds none "
            "for {customer}. Download the quote document and send it yourself, or give the "
            "customer's address and prepare it again.")
SAGE_NOTE = ("Sage is the live ERP and the Workbench has no write path to it: key these lines "
             "into a Sage O/E quote.")


class QuoteRefused(ValueError):
    """Nothing was prepared: ``code`` and the plain ``message`` the model is told."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


# ---- the lines, as the model decided them ----------------------------------------------------

def _number(value: Any, what: str) -> Decimal:
    """``value`` as a Decimal (a JSON number or its text), or refused: never a float's guess,
    a bool, NaN or infinity."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise QuoteRefused("bad_line", f"{what} is a number.")
    try:
        got = Decimal(str(value).strip())
    except InvalidOperation:
        raise QuoteRefused("bad_line", f"{what} is a number, not {str(value)[:40]!r}.") from None
    if not got.is_finite():
        raise QuoteRefused("bad_line", f"{what} is a number.")
    return got


def _text(value: Any) -> str:
    return str(value or "").strip()


def lines_of(raw: Any) -> list[dict[str, Any]]:
    """The model's lines, each checked: kind, a number for quantity and unit price (as given,
    their extension to the cent), an item's number; refused on the first that is not."""
    if not isinstance(raw, list) or not raw:
        raise QuoteRefused("bad_line", "lines: the quote's lines as your document prints them.")
    out = []
    for n, line in enumerate(raw, 1):
        if not isinstance(line, Mapping):
            raise QuoteRefused("bad_line", f"line {n} is an object.")
        unknown = set(line) - LINE_FIELDS
        if unknown:
            raise QuoteRefused("bad_line", f"line {n}: unknown field " + ", ".join(sorted(unknown)))
        kind = line.get("kind")
        if kind not in KINDS:
            raise QuoteRefused("bad_line", f"line {n}: kind is item or charge.")
        desc = _text(line.get("description"))
        if not desc:
            raise QuoteRefused("bad_line", f"line {n}: description is what the line says.")
        code = _text(line.get("item_code"))
        if kind == "item" and not code:
            raise QuoteRefused("bad_line", f"line {n} ({desc[:60]}): item_code is the item's "
                                           "number as the records hold it.")
        qty = _number(line.get("quantity"), f"line {n} quantity")
        if qty == 0:
            raise QuoteRefused("bad_line", f"line {n} ({desc[:60]}): quantity is not zero.")
        price = _number(line.get("unit_price"), f"line {n} unit_price")
        bc_type = line.get("bc_line_type")
        if bc_type is not None and bc_type not in BC_LINE_TYPES:
            raise QuoteRefused("bad_line", f"line {n}: bc_line_type is Item, Account or Charge.")
        if bc_type in ("Account", "Charge") and not _text(line.get("bc_number")):
            raise QuoteRefused("bad_line", f"line {n} ({desc[:60]}): a BC {bc_type} line needs "
                                           "its bc_number (the G/L account or charge item).")
        out.append({"n": n, "kind": kind, "item_code": code or None, "description": desc,
                    "quantity": qty, "unit": _text(line.get("unit")) or None,
                    "unit_price": price,
                    "extended": (qty * price).quantize(CENT, rounding=ROUND_HALF_UP),
                    "bc_number": _text(line.get("bc_number")) or None, "bc_line_type": bc_type})
    return out


def _f(value: Decimal) -> str:
    """A Decimal as plain text as given (an extension to the cent), never exponent notation."""
    return format(value, "f")


def sage_entry(args: Mapping[str, Any], lines: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """What to key into a Sage O/E quote, exactly the model's lines (an entry sheet)."""
    return {"system": "sage", "document": "O/E quote",
            "customer_number": _text(args.get("customer_code")),
            "reference": _text(args.get("reference")),
            "expiration_date": _text(args.get("valid_until")) or None,
            "currency": _text(args.get("currency")),
            "lines": [{"item_number": ln["item_code"], "description": ln["description"],
                       "quantity": _f(ln["quantity"]), "unit": ln["unit"],
                       "unit_price": _f(ln["unit_price"]), "extended": _f(ln["extended"])}
                      for ln in lines if ln["kind"] == "item"],
            "charges": [{"misc_charge": ln["item_code"], "description": ln["description"],
                         "amount": _f(ln["extended"])} for ln in lines if ln["kind"] == "charge"],
            "total": _f(sum((ln["extended"] for ln in lines), Decimal(0))),
            "note": SAGE_NOTE}


# ---- Business Central: the customer and the lines' records ----------------------------------

Q = Callable[[str, Mapping[str, Any]], list]


def _company(handle: Any) -> str:
    parts = str(handle or "").split("/")
    return parts[3] if len(parts) > 4 and str(handle).startswith("bc://") else ""


def bc_targets(q: Q, customer_codes: Sequence[str], item_codes: Sequence[str]
               ) -> dict[str, Any]:
    """Business Central's own records of a customer and items, read as the reader: each BC
    customer whose number (``erp_code``) is one of ``customer_codes`` and each BC item whose
    code is one of ``item_codes``, with the company each lives in (its handle's company)."""
    custs = [dict(r) for r in q(
        "SELECT fields->>'erp_code' AS number, fields->>'name' AS name, "
        "fields->>'currency' AS currency, fields->>'bc_email' AS email, handle "
        "FROM records WHERE type = 'Customer' AND system = 'bc' AND "
        "fields->>'erp_code' = ANY(%(c)s) ORDER BY 1, handle", {"c": list(customer_codes)})]
    items = [dict(r) for r in q(
        "SELECT fields->>'code' AS number, fields->>'name' AS name, handle FROM records "
        "WHERE type = 'Product' AND system = 'bc' AND fields->>'code' = ANY(%(i)s) "
        "ORDER BY 1, handle", {"i": list(item_codes)})] if item_codes else []
    for r in custs + items:
        r["company_id"] = _company(r.get("handle"))
    return {"customers": custs, "items": items}


def bc_type(line: Mapping[str, Any]) -> Optional[str]:
    """How BC holds a line: as given, else an item line is an Item; a charge has none."""
    return line["bc_line_type"] or ("Item" if line["kind"] == "item" else None)


def bc_change(args: Mapping[str, Any], lines: Sequence[Mapping[str, Any]],
              bc: Mapping[str, Any], *, today: str) -> dict[str, Any]:
    """``{"request": the plx.prepare_write arguments}`` for a BC sales quote of exactly the
    model's lines, or ``{"why": ...}`` when BC does not hold exactly one customer record and
    one record for each item line in that customer's company, or a line has no number BC
    knows it by (never guessed, never half a quote)."""
    customer = _text(args.get("customer")) or _text(args.get("customer_code"))
    nameless = [ln for ln in lines if ln["kind"] == "charge"
                and not (ln["bc_number"] and ln["bc_line_type"])]
    if nameless:
        return {"why": "Business Central needs a number for every line and these have none: "
                + "; ".join(f"line {ln['n']} ({ln['description'][:60]})" for ln in nameless)
                + ". Give each its bc_number and bc_line_type (a G/L Account or a Charge item, "
                "as BC's own invoices to customers carry it) and prepare again."}
    custs = list(bc.get("customers") or [])
    wanted = _text(args.get("bc_customer"))
    if wanted:
        custs = [c for c in custs if c.get("number") == wanted]
    if not custs:
        return {"why": f"Business Central holds no customer record for {customer} "
                       f"(number {wanted or _text(args.get('customer_code'))})."}
    looked = [ln for ln in lines if bc_type(ln) == "Item"]
    numbers = {ln["n"]: ln["bc_number"] or ln["item_code"] for ln in looked}
    held: dict[str, dict[str, list[Mapping[str, Any]]]] = {}
    for i in bc.get("items") or ():
        held.setdefault(str(i.get("company_id")), {}).setdefault(str(i.get("number")), []).append(i)
    if len(custs) > 1:
        # a quote is written in a company that holds every item line too
        full = [c for c in custs if all(numbers[n] in held.get(str(c.get("company_id")), {})
                                        for n in numbers)]
        if len(full) == 1:
            custs = full
    if len(custs) > 1:
        return {"why": "Business Central holds more than one customer record for this customer ("
                       + ", ".join(f"{c.get('number')} in company {c.get('company_id')}"
                                   for c in custs) + "): give bc_customer."}
    cust = custs[0]
    company = str(cust.get("company_id"))
    in_company = held.get(company, {})
    bad = [f"line {ln['n']} ({numbers[ln['n']]}): "
           + ("no item record" if not in_company.get(numbers[ln["n"]]) else "more than one item record")
           for ln in looked if len(in_company.get(numbers[ln["n"]], ())) != 1]
    if bad:
        return {"why": f"Business Central's company {company} holds " + "; ".join(bad) + "."}
    change: dict[str, Any] = {
        "customerNumber": cust.get("number"),
        "externalDocumentNumber": _text(args.get("reference")),
        "documentDate": today[:10],
        "lines": [{
            "lineType": bc_type(ln),
            "lineObjectNumber": numbers.get(ln["n"]) or ln["bc_number"],
            "description": ln["description"][:100],
            "quantity": _f(ln["quantity"]), "unitPrice": _f(ln["unit_price"])} for ln in lines]}
    # BC's blank currency is the company's local one (``order_margin.LOCAL_CURRENCY``, the one
    # definition: every book's is CAD); any other is written as its code
    from operating.order_margin import LOCAL_CURRENCY
    if {_text(args.get("currency"))} != set(LOCAL_CURRENCY.values()):
        change["currencyCode"] = _text(args.get("currency"))
    if _text(args.get("valid_until")):
        change["validUntilDate"] = _text(args.get("valid_until"))
    citations = [cust.get("handle")] + [in_company[numbers[ln["n"]]][0].get("handle")
                                        for ln in looked]
    return {"request": {"system": "bc", "operation": "sales_quote_create",
                        "target": {"company_id": company}, "change": change,
                        "reason": f"Record quote {_text(args.get('reference'))} for "
                                  f"{cust.get('name') or customer} in Business Central.",
                        "citations": [c for c in citations if c]},
            "customer": cust}


# ---- the tool --------------------------------------------------------------------------------

def _today() -> str:
    import datetime as dt
    return dt.datetime.now(dt.timezone.utc).date().isoformat()


def checked(args: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The call's arguments and lines, or refused (an unknown argument, a missing one, a
    malformed currency, day, document id or line): nothing is prepared from a guess."""
    if not isinstance(args, Mapping):
        raise QuoteRefused("bad_arguments", "The arguments are an object.")
    unknown = set(args) - FIELDS
    if unknown:
        raise QuoteRefused("bad_arguments", "unknown argument: " + ", ".join(sorted(unknown)))
    missing = [k for k in SPEC["inputSchema"]["required"] if not args.get(k)]  # type: ignore[index]
    if missing:
        raise QuoteRefused("missing", "Give " + ", ".join(missing) + ".")
    if not _CURRENCY.fullmatch(_text(args.get("currency"))):
        raise QuoteRefused("bad_arguments", "currency is its three-letter code (CAD, USD).")
    if _text(args.get("valid_until")) and not _DAY.fullmatch(_text(args.get("valid_until"))):
        raise QuoteRefused("bad_arguments", "valid_until is a day, YYYY-MM-DD.")
    if not _FILE_ID.fullmatch(_text(args.get("file_id"))):
        raise QuoteRefused("needs_document", "file_id is the quote document you made "
                                             "(f_...): make it first, then prepare the quote.")
    to = args.get("to")
    if to is not None and not (isinstance(to, list) and all(isinstance(a, str) for a in to)):
        raise QuoteRefused("bad_arguments", "to is a list of email addresses.")
    return dict(args), lines_of(args.get("lines"))


class QuoteMixin:
    """Mixed into the backend: needs ``doors`` (the reader's door for the records) and, to
    prepare, ``prepare_proposal`` (the prepared-writes desk) and ``_uploads`` (the reader's
    made files)."""

    def _quote_read(self, reader: Any, work: Callable[[Q], Any]) -> Any:
        """``work(q)`` with ``q`` reading the records as ``reader`` (their door, one
        snapshot). No door: refused (fail closed)."""
        reads = getattr(self, "quote_reads", None)
        if callable(reads):   # a host (tests, a scratch store) that reads its own way
            return work(reads(reader))
        doors = getattr(self, "doors", None)
        held = (doors.get(reader) or doors.decide_now(reader)) if doors is not None else None
        if held is None:
            raise QuoteRefused("not_ready", "Your access to the business records is not "
                                            "decided yet; try again in a moment.")
        door_obj, dsn, comms = held
        from operating.ontology_tools_sql import Door, ToolError, scoped_read
        from operating.page_reads import pool_for
        from operating.pg import row_reads
        from psycopg.rows import dict_row

        def run(pg: Any) -> Any:
            def q(sql: str, params: Mapping[str, Any]) -> list:
                with pg.cursor(row_factory=dict_row) as cur:
                    cur.execute(row_reads.resolve_on(pg, sql), params)
                    return cur.fetchall()
            return work(q)
        try:
            with pool_for(dsn).connection() as pg:
                # this module's own fixed statements over the raw records, through the door
                return scoped_read(pg, Door(door_obj.grant), run, READ_SECONDS, person=False,
                                   extra=dict(comms) if isinstance(comms, Mapping) else None,
                                   raw=True)
        except ToolError as exc:
            LOG.warning("quote read failed: %s", exc.code)
            raise QuoteRefused("read_failed", "Business Central's records could not be read "
                                              f"right now ({exc.code}); nothing was prepared."
                               ) from None

    def _quote_document(self, reader: Any, file_id: str) -> Optional[dict[str, Any]]:
        """The quote document: a file this reader made here (its name, kind, size and link),
        or None (another reader's, or none)."""
        uploads = getattr(self, "_uploads", None)
        desk = uploads() if callable(uploads) else None
        if desk is None:
            return None
        row = next((r for r in reversed(desk._rows(reader_keys=(reader.key,), file_id=file_id))
                    if r.get("event") == "prepared" and r.get("reader") == reader.key
                    and r.get("file_id") == file_id), None)
        if row is None:
            return None
        return {"file_id": file_id, "name": row.get("name"), "kind": row.get("kind"),
                "size": row.get("size"), "download_url": f"/api/instruct/files/{file_id}"}

    def _quote_prepare(self, reader: Any, request: Mapping[str, Any]) -> dict[str, Any]:
        prepare = getattr(self, "prepare_proposal", None)
        if not callable(prepare):
            return {"prepared": False, "why": "Changes can't be prepared on this server."}
        from .errors import UserFacing
        try:
            pid = prepare(reader, {"tool": "plx.prepare_write", "arguments": dict(request)},
                          origin="instruction")
        except UserFacing as refused:
            return {"prepared": False, "why": refused.message}
        return {"prepared": True, "prepared_id": pid,
                "confirm": "The person confirms it in two steps on its card; nothing is sent "
                           "or written until then."}

    def quote_prepare(self, reader: Any, raw: Any) -> dict[str, Any]:
        """The model's quote prepared (module doc): the email card, the BC card or why not,
        and the Sage lines; refused before anything is prepared when an argument or line is
        not usable or the document is not this reader's own."""
        args, lines = checked(raw)
        file_id = _text(args.get("file_id"))
        made = self._quote_document(reader, file_id)
        if made is None:
            raise QuoteRefused("needs_document", f"{file_id} is no file you made here: make the "
                               "quote document first (plx.build_file or the workspace), then "
                               "prepare the quote with its file_id.")
        to = [a.strip() for a in args.get("to") or [] if a.strip()]
        codes = [_text(args.get("customer_code")), _text(args.get("bc_customer"))]
        items = [ln["bc_number"] or ln["item_code"] for ln in lines if bc_type(ln) == "Item"]
        bc = self._quote_read(reader, lambda q: bc_targets(
            q, sorted({c for c in codes if c}), sorted(set(items))))
        if not to:
            pool = [c for c in bc["customers"] if not _text(args.get("bc_customer"))
                    or c.get("number") == _text(args.get("bc_customer"))]
            to = sorted({str(c["email"]).strip() for c in pool
                         if c.get("email") and "@" in str(c["email"])})
        subject, body = _text(args.get("email_subject")), _text(args.get("email_body"))
        if to and not (subject and body):
            raise QuoteRefused("needs_email", "Write the customer's email for this quote "
                               "(email_subject, email_body) and prepare it again; nothing was "
                               "prepared.")
        out: dict[str, Any] = {"status": "ok", "reference": _text(args.get("reference")),
                               "document": made}
        mail = {"to": to, "cc": [], "subject": subject, "body": body}
        out["email"] = self._quote_prepare(reader, {
            "system": "mail", "operation": "send_email", "target": {},
            "change": {**mail, "attachments": [file_id]},
            "reason": f"Send quote {out['reference']} to {_text(args.get('customer'))}."}
        ) if to else {"prepared": False, "why": NO_EMAIL.format(
            customer=_text(args.get("customer")) or "the customer")}
        bc_req = bc_change(args, lines, bc, today=_today())
        out["bc"] = (self._quote_prepare(reader, bc_req["request"]) if "request" in bc_req
                     else {"prepared": False, "why": bc_req["why"]})
        out["sage"] = sage_entry(args, lines)
        LOG.info("quote prepared: lines=%d email=%s bc=%s", len(lines),
                 out["email"].get("prepared"), out["bc"].get("prepared"))
        return out

    def quote_call(self, reader: Any, args: Any) -> dict[str, Any]:
        try:
            return self.quote_prepare(reader, args)
        except QuoteRefused as refused:
            return {"status": "refused", "code": refused.code, "why": refused.message}

    def quote_tool(self, reader: Any) -> Any:
        from operating.agent_session import LocalTool
        return LocalTool(spec=SPEC, call=lambda a: self.quote_call(reader, a))


__all__ = ["NAME", "QuoteMixin", "QuoteRefused", "SPEC", "bc_change", "bc_targets", "checked",
           "lines_of", "sage_entry"]
