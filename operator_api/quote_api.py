"""Draft quotes a person works on with the Workbench (``operating.quote_draft``): the Ask's
``plx.quote`` tool and the app's ``/api/quotes`` routes, over one store.

* **start**: a customer, a product, a quantity (or tiers), optionally more packaging variants
  to offer: every fact read now through the person's own door (``quote_evidence`` over the
  guarded views, ``scoped_read``), the draft built and kept for that person only.
* **change**: structured changes (``quote_draft.OPS``): the model turns the person's words
  ("I don't like this packaging", "use last quarter's box price", "add freight") into them;
  no words are parsed here. Each answer says what moved and the margin before and after.
* **results**: every answer about one priced draft carries its customer document as
  results a page binds to (``quote_results``: ``header`` with Sold To, Ship To, customer
  no., salesperson, terms; ``lines`` with the items and the surcharge Sage applies to the
  customer; ``taxes``; ``totals``), so the customer's document is a page the model
  designs in the company's own quotation layout (``plx.make_document``, purpose quote, or
  ``quote_design`` on the app's finish) with every figure a reference to the draft, never
  a fixed template.
* **finish**: the designed document attached to the email to the customer, and the BC
  sales quote prepared on the prepared-writes desk for their two-step confirm, and the
  Sage lines to key in (Sage has no write path). The Ask finishes with the page its model
  made (``file_id``); the app's Quotes page has the same page designed for it
  (``quote_design``). Nothing is sent or written here.

A draft is the person's own: another reader's id reads as not found. The store is a 0600 JSON
file per draft under the state directory (in memory without one).
Evidence label: ``isolated-fixture`` (``operator_api/tests/test_quote_api.py``).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import threading
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from pydantic import BaseModel, Field

from operating import quote_draft as qd
from operating import quote_evidence as qe
from operating import quote_finish as qf

LOG = logging.getLogger(__name__)
NAME = "plx.quote"
READ_SECONDS = 20.0
_ID = re.compile(r"^qd_[0-9a-f]{16}$")

SPEC = {
    "name": NAME,
    "description": (
        "Draft quotes the person works on: a working object, not a fixed record. "
        "action start (customer: its code or name; product: its item code or name, or "
        "products: [item codes or names] for several items at once, one draft each; quantity "
        "in the item's selling unit, or tiers: [quantities]; price_like: a customer whose "
        "invoiced prices the tiers follow (each tier priced as that customer was invoiced for "
        "the item at the largest order size at or below it, cited; without quantity or tiers "
        "the tiers are the sizes they were invoiced at); options: more item codes of "
        "packaging variants filled from the same bulk; currency CAD|USD, default the "
        "customer's): reads what it is made of (the newest manufacturing order), each input's "
        "price with its source, the booked cost, what the customer last paid and the "
        "exchange rate, and builds options with cost, price per tier (as the price_like "
        "customer pays, else at the target margin) and margin in CAD and USD, a "
        "recommendation and why. If several customers or products match it lists them: ask "
        "which. Use it for any quote, price or margin of our products for a customer, before "
        "reading costs or prices yourself; then read only what it says is missing. "
        "action change (id, changes: [...]): each change is {op: ...}: select_option "
        "{option}; drop_option {option}; add_option {item_code} (a variant from the same "
        "bulk); swap_component {option?, component, item_code, qty_per_each?}; "
        "reprice_component {component, option?, basis: filemaker_order|latest_po|supplier|"
        "period|po|person, supplier?, from?, to? (YYYY-MM-DD), po?, price?, currency?}; "
        "add_cost {label, source: a record handle (freight bill, supplier invoice, forwarder "
        "quote, PO line) OR amount and currency} (per order, spread over each tier); "
        "remove_cost {key}; set_tiers {quantities}; set_margin {pct}; set_price {price, "
        "quantity?}; clear_price; set_fx {basis: bc_rate_table|sage_posted|person, rate?}; "
        "set_currency {currency}; note {text} (a line on the customer's quote). Translate the "
        "person's words into these; 'last quarter' is a period with its dates. The result says "
        "what moved and the margin before and after: tell them that. "
        "action get (id) and list. "
        "THE CUSTOMER'S DOCUMENT is a page you design with plx.make_document (kind pdf, "
        "purpose quote) in the layout plx.make_document layout_from house reads from the "
        "company's own sent quotations (or the one the person chose), never a fixed "
        "template. Every answer about a priced draft carries results (results[]: each "
        "part's result id sql://<id>): header (customer, customer_no, salesperson, terms, "
        "currency, sold_to_* and ship_to_* name, street_1, street_2, city, province, "
        "postal_code, country, tax_group, basis, not_in_records), lines (per tier: the item, "
        "then each charge Sage applies to this customer, as SURG Transportation surcharge, "
        "with item_code, description, quantity, uom, unit_price, extended_price, currency), "
        "taxes (per tier each tax: authority, rate, taxable, amount) and totals (per tier "
        "items, charges, subtotal, tax, total, currency). Bind every figure "
        "({{sql://<id>#row=0.extended_price|money}}) and every header field to them; put "
        "<div data-plx-letterhead></div> where the letterhead goes. Where not_in_records "
        "names a field no record holds (a Sage street line, the terms code), read the "
        "company's own last quotation or invoice to this customer (plx.search, "
        "plx.read_document) and write it as that document prints it; never invent one, "
        "and leave it out when no document holds it. "
        "action finish (id, file_id: the quote document you made with plx.make_document, "
        "to?: customer email addresses, bc_customer?: a BC customer number when BC holds "
        "several): prepares the email with that document attached and a Business Central "
        "sales quote for the person to confirm, and lists the lines to key into Sage (Sage "
        "cannot be written). Make the document first: finish without it is refused. "
        "Nothing is sent or written until the person confirms each card."),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["action"],
        "properties": {
            "action": {"type": "string", "enum": ["start", "change", "get", "list", "finish"]},
            "id": {"type": "string", "maxLength": 40},
            "customer": {"type": "string", "maxLength": 200},
            "product": {"type": "string", "maxLength": 200},
            "products": {"type": "array", "items": {"type": "string", "maxLength": 200}},
            "price_like": {"type": "string", "maxLength": 200},
            "quantity": {"type": "number"},
            "tiers": {"type": "array", "items": {"type": "number"}},
            "options": {"type": "array", "items": {"type": "string", "maxLength": 80}},
            "currency": {"type": "string", "enum": ["CAD", "USD"]},
            "text": {"type": "string", "maxLength": 2000},
            "changes": {"type": "array", "items": {"type": "object"}},
            "to": {"type": "array", "items": {"type": "string", "maxLength": 200}},
            "file_id": {"type": "string", "maxLength": 40},
            "bc_customer": {"type": "string", "maxLength": 40}}},
    "annotations": {"readOnlyHint": False, "destructiveHint": False},
}


class QuoteStore:
    """Each draft one 0600 JSON file under ``<state>/quote-drafts/<reader digest>/``; in
    memory without a state directory. A reader reads only its own."""

    def __init__(self, directory: Optional[Path]) -> None:
        self.dir = directory
        self._lock = threading.Lock()
        self._mem: dict[tuple[str, str], dict[str, Any]] = {}

    @classmethod
    def for_state_dir(cls, state_dir: Any) -> "QuoteStore":
        return cls(Path(state_dir) / "quote-drafts" if state_dir else None)

    @staticmethod
    def _who(reader_key: str) -> str:
        return hashlib.sha256(str(reader_key).encode()).hexdigest()[:24]

    def put(self, reader_key: str, draft: Mapping[str, Any]) -> None:
        if not reader_key:
            raise ValueError("a draft needs its reader")
        with self._lock:
            if self.dir is None:
                self._mem[(reader_key, draft["id"])] = json.loads(json.dumps(draft))
                return
            from operating.file_modes import keep_private
            folder = self.dir / self._who(reader_key)
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            keep_private(self.dir, 0o700)
            keep_private(folder, 0o700)
            tmp = folder / f".{draft['id']}.{secrets.token_hex(4)}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(draft, sort_keys=True, default=str))
            os.replace(tmp, folder / f"{draft['id']}.json")

    def get(self, reader_key: str, draft_id: str) -> Optional[dict[str, Any]]:
        if not reader_key or not _ID.match(str(draft_id or "")):
            return None
        with self._lock:
            if self.dir is None:
                got = self._mem.get((reader_key, draft_id))
                return json.loads(json.dumps(got)) if got else None
            path = self.dir / self._who(reader_key) / f"{draft_id}.json"
            try:
                got = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return None
        return got if got.get("owner") == reader_key else None

    def list(self, reader_key: str) -> list[dict[str, Any]]:
        if not reader_key:
            return []
        with self._lock:
            if self.dir is None:
                rows = [v for (k, _), v in self._mem.items() if k == reader_key]
            else:
                folder = self.dir / self._who(reader_key)
                rows = [json.loads(p.read_text(encoding="utf-8"))
                        for p in sorted(folder.glob("qd_*.json"))] if folder.is_dir() else []
        rows = [r for r in rows if r.get("owner") == reader_key]
        return sorted(rows, key=lambda r: str(r.get("updated_at") or ""), reverse=True)


def _today() -> str:
    from operating.po_status import business_today
    return business_today().isoformat()


def view(draft: Mapping[str, Any]) -> dict[str, Any]:
    """What the person and the model see: the draft, its figures now, the headline and its
    customer document as results a page binds to (``quote_results``: ``results``, the
    ``lines`` among them; why not, when the draft is not priced)."""
    figs = qd.figures(draft)
    out = {"draft": dict(draft), "figures": figs, "headline": qd.headline(draft, figs)}
    try:
        parts = quote_results(draft, figs)
    except qd.QuoteRefused as refused:
        out["lines_why"] = refused.message
        return out
    out["results"] = parts
    out["lines"] = next(r for r in parts if r["part"] == "lines")
    doc = draft.get("document")
    if not isinstance(doc, Mapping):
        out["document_why"] = ("This draft was made before a quote read its customer's "
                               "header, surcharge and tax from the records: start it again "
                               "to have them.")
    else:
        gaps = list((doc.get("header") or {}).get("gaps") or []) + list(
            (doc.get("charges") or {}).get("gaps") or [])
        if gaps:
            out["document_gaps"] = gaps
    return out


# the customer document's results (``quote_results``): each part's columns; the money ones
# typed money in the quote's currency by the profile
PARTS = {
    "header": ["customer", "customer_no", "salesperson", "terms", "currency",
               *(f"{side}_{p}" for side in ("sold_to", "ship_to") for p in (
                   "name", "street_1", "street_2", "city", "province", "postal_code",
                   "country")), "tax_group", "basis", "not_in_records"],
    "lines": ["tier", "line", "item_code", "description", "quantity", "uom", "unit_price",
              "extended_price", "currency", "basis", "notes"],
    "taxes": ["tier", "authority", "rate", "taxable", "amount", "currency", "basis"],
    "totals": ["tier", "items", "charges", "subtotal", "tax", "total", "currency"],
}
MONEY = {"unit_price", "extended_price", "taxable", "amount", "items", "charges", "subtotal",
         "tax", "total"}
NUMBERS = MONEY | {"quantity", "rate", "tier"}
ABOUT = {"header": "the quote's header: customer, Sold To, Ship To, salesperson, terms",
         "lines": "the quote draft's priced lines: its items and the charges Sage applies",
         "taxes": "the quote's taxes, each at the rate Sage applies to this customer",
         "totals": "the quote's subtotal, tax and total per quantity quoted"}


def _result(draft: Mapping[str, Any], part: str, cells: list[list[Any]]) -> dict[str, Any]:
    """One part as a ``plx.sql``-shaped result: its id names the draft, its version and the
    part (a changed draft is a new result); numbers profiled exactly, money typed money in
    the quote's currency."""
    from decimal import Decimal
    cols = PARTS[part]
    ccy = str(draft.get("quote_currency") or "")
    rid = "sql://" + hashlib.sha256(
        f"plx.quote:{draft.get('id')}:{draft.get('version')}:{part}".encode()).hexdigest()[:20]

    def prof(i: int, c: str) -> dict[str, Any]:
        vals = [row[i] for row in cells]
        held = [v for v in vals if v is not None]
        out: dict[str, Any] = {"column": c, "nulls": len(vals) - len(held),
                               "distinct": len(set(held))}
        if c in NUMBERS and held:
            nums = [Decimal(v) for v in held]
            total = format(sum(nums, Decimal(0)), "f")
            out.update({"min": format(min(nums), "f"), "max": format(max(nums), "f"),
                        "sum": [{"currency": ccy, "sum": total}] if c in MONEY else total})
        if c in MONEY:
            out["kind"] = "money"
        return out
    return {"result": rid, "part": part, "about": ABOUT[part], "columns": list(cols),
            "row_count": len(cells),
            "rows": [{"cite": f"{rid}#row={n}", "cells": c} for n, c in enumerate(cells)],
            "profile": {"rows": len(cells), "exact": True,
                        "columns": [prof(i, c) for i, c in enumerate(cols)]},
            "as_of": draft.get("updated_at")}


def quote_results(draft: Mapping[str, Any], figs: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The customer document of a priced draft as results (``ask_refs.results_of`` reads
    them from a ``plx.quote`` answer; ``quote_design`` from the draft): ``header`` (one row),
    ``lines`` (per tier its item and each charge Sage applies to the customer), ``taxes`` (per
    tier each tax) and ``totals`` (per tier items, charges, subtotal, tax, total), every
    amount Decimal to the cent from ``quote_document``. Refused when a tier has no price."""
    from decimal import Decimal
    from operating import quote_document as qdoc
    rows = qf.priced_rows(draft, figs)
    product = rows["option"]["product"]
    cust = draft.get("customer") or {}
    ccy = str(draft.get("quote_currency") or "")
    notes = "; ".join(str(n) for n in draft.get("notes") or [] if str(n).strip()) or None
    doc = draft.get("document") if isinstance(draft.get("document"), Mapping) else {}
    head = doc.get("header") or {}
    rule = doc.get("charges") or {"charges": [], "taxes": []}
    lines, taxes, sums = [], [], []
    for qty, price in rows["prices"]:
        q, pr = Decimal(qty), Decimal(price)
        figs_t = qdoc.totals(q * pr, rule)
        lines.append([qty, "item", product.get("item_code"), product.get("name"), qty,
                      product.get("selling_unit"), price, format(figs_t["items"], "f"), ccy,
                      None, notes])   # never how it was priced: no margin reaches a customer
        for c in figs_t["charges"]:
            lines.append([qty, "charge", c.get("code"), c.get("description"), None, None,
                          None, format(c["extended"], "f"), ccy, c.get("basis"), None])
        for t in figs_t["taxes"]:
            taxes.append([qty, t.get("authority"), t.get("rate"),
                          format(figs_t["subtotal"], "f"), format(t["amount"], "f"), ccy,
                          t.get("basis")])
        sums.append([qty, format(figs_t["items"], "f"),
                     format(figs_t["subtotal"] - figs_t["items"], "f"),
                     format(figs_t["subtotal"], "f"), format(figs_t["tax"], "f"),
                     format(figs_t["total"], "f"), ccy])
    out = [_result(draft, "lines", lines), _result(draft, "taxes", taxes),
           _result(draft, "totals", sums)]
    if head:
        sold, ship = head.get("sold_to") or {}, head.get("ship_to") or {}

        def party(p: Mapping[str, Any]) -> list[Any]:
            street = list(p.get("street") or []) + [None, None]
            return [p.get("name"), street[0], street[1], p.get("city"), p.get("province"),
                    p.get("postal_code"), p.get("country")]
        basis = "; ".join(x for x in (
            f"Sold To {sold.get('basis')}" if sold.get("basis") else None,
            f"Ship To {ship.get('basis')}" if ship.get("basis") else None,
            f"letterhead {(head.get('company') or {}).get('basis')}"
            if (head.get("company") or {}).get("letterhead") else None,
            f"charges and taxes as on {rule.get('basis')}" if rule.get("basis") else None) if x)
        out.insert(0, _result(draft, "header", [[
            cust.get("name"), head.get("customer_no"), head.get("salesperson"),
            head.get("terms"), ccy, *party(sold), *party(ship), head.get("tax_group"),
            basis or None, "; ".join(head.get("gaps") or []) or None]]))
    return out


class QuoteMixin:
    """Mixed into the backend: needs ``doors`` (the reader's door for the business views),
    ``state_dir``; for finish ``_prepare_document``/``_instruct_guard`` (the document maker)
    and ``prepare_proposal`` (the prepared-writes desk)."""

    def quote_store(self) -> QuoteStore:
        store = getattr(self, "_quote_store", None)
        if store is None:
            store = QuoteStore.for_state_dir(getattr(self, "state_dir", None))
            self._quote_store = store
        return store

    # -- reading through the person's door -----------------------------------------------

    def _quote_read(self, reader: Any, work: Callable[[qe.Q], Any]) -> Any:
        """``work(q)`` with ``q`` reading the guarded business views as ``reader`` (their
        classes and markings, one snapshot). No door: refused (fail closed)."""
        reads = getattr(self, "quote_reads", None)
        if callable(reads):   # a host (tests, a scratch store) that reads its own way
            return work(reads(reader))
        doors = getattr(self, "doors", None)
        held = (doors.get(reader) or doors.decide_now(reader)) if doors is not None else None
        if held is None:
            raise qd.QuoteRefused("not_ready", "Your access to the business records is not "
                                               "decided yet; try again in a moment.")
        door_obj, dsn, comms = held
        from operating.ontology_tools_sql import Door, ToolError, scoped_read
        from operating.page_reads import pool_for
        from operating.pg import row_reads
        from psycopg.rows import dict_row
        raw = self._quote_raw_door(reader)
        extra = {**(comms if isinstance(comms, Mapping) else {}), **raw["settings"]}

        def run(pg: Any) -> Any:
            def q(sql: str, params: Mapping[str, Any]) -> list:
                with pg.cursor(row_factory=dict_row) as cur:
                    cur.execute(row_reads.resolve_on(pg, sql), params)
                    return cur.fetchall()
            q.raw_masked = raw["masked"]   # type: ignore[attr-defined]
            return work(q)
        try:
            with pool_for(dsn).connection() as pg:
                # ``quote_evidence``'s fixed statements read the raw records and links, and the
                # source systems' copies it names through the reader's raw door
                return scoped_read(pg, Door(door_obj.grant), run, READ_SECONDS, person=False,
                                   extra=extra or None, raw=True)
        except ToolError as exc:
            LOG.warning("quote read failed: %s", exc.code)
            raise qd.QuoteRefused("read_failed", "The records could not be read right now "
                                                 f"({exc.code}); nothing was changed.") from None

    def _quote_raw_door(self, reader: Any) -> dict[str, Any]:
        """The reader's raw door over the relations the quote reads (``qe.RAW_RELATIONS``),
        decided as ``plx.sql`` decides it (``SqlTool.raw_door``, on the reader's own workspace
        policy): ``{"settings": the transaction settings, "masked": {relation: columns masked for
        this reader}}``. A relation the reader may not read has no row read (its setting is
        absent); nothing else is guessed. No decision: refused (fail closed)."""
        from operating import page_reads
        worker = getattr(self, "access_worker", None) or getattr(self, "reads", None)
        if worker is None:
            raise qd.QuoteRefused("not_ready", "Your access to the source records is not "
                                               "decided yet; try again in a moment.")

        def job(view: Any) -> Any:
            return page_reads.raw_door_ahead(view, qe.RAW_RELATIONS)
        try:
            got = (worker.submit(reader, job).result() if hasattr(worker, "submit")
                   else worker.run(reader, job))
        except Exception as exc:  # noqa: BLE001 - said to the person, logged; never read open
            LOG.warning("quote raw door not decided: %s", type(exc).__name__)
            raise qd.QuoteRefused("read_failed", "Your access to the source records could "
                                                 "not be decided; nothing was changed.") from None
        read: set[str] = set()
        units: set[str] = set()
        settings: dict[str, str] = {}
        masked: dict[str, list[str]] = {}
        for rel in qe.RAW_RELATIONS:
            entry = got.get(rel) or {"refused": "no decision"}
            if "refused" in entry:
                LOG.info("quote: %s not readable by this reader: %s", rel, entry["refused"])
                if rel == qe.FM_PRODUCTS_RELATION:   # no product to price from: said, not "none"
                    raise qd.QuoteRefused("not_readable", "Your access does not include "
                                          "FileMaker's finished products, so a quote cannot be "
                                          "built for you.")
                continue   # the rate table: the quote goes on with Sage's posted rate, as before
            for k, v in entry["settings"].items():
                if k == "plx.raw_read":
                    read.update(json.loads(v))
                elif k == "plx.raw_units":
                    units.update(json.loads(v))
                else:
                    settings[k] = v
            masked[rel] = list(entry.get("masked") or [])
        if read:
            settings["plx.raw_read"] = json.dumps(sorted(read))
            settings["plx.raw_units"] = json.dumps(sorted(units))
        return {"settings": settings, "masked": masked}

    # -- actions -------------------------------------------------------------------------

    def quote_start(self, reader: Any, args: Mapping[str, Any]) -> dict[str, Any]:
        """One draft for ``product``; for ``products`` (several items), one draft each, every
        item read in one snapshot, each answered in the order asked (a draft, a question back
        or why it was refused), none dropped."""
        today = _today()
        req = {k: args.get(k) for k in ("customer", "product", "quantity", "tiers", "options",
                                        "currency", "text", "price_like")}
        req["origin"] = args.get("origin") or "ask"
        many = args.get("products")
        if many is not None and (not isinstance(many, list) or not many
                                 or str(req.get("product") or "").strip()):
            raise qd.QuoteRefused("missing", "Give product (one item) or products (a list of "
                                             "items), not both.")
        items = [str(p) for p in many] if many is not None else [str(req.get("product") or "")]
        if not str(req.get("customer") or "").strip() or not all(p.strip() for p in items):
            raise qd.QuoteRefused("missing", "Name the customer and the product.")
        reqs = [{**req, "product": p} for p in items]
        found_all = self._quote_read(reader, lambda q: [qe.gather(q, r, today=today)
                                                        for r in reqs])
        if many is None:
            return self._started(reader, reqs[0], found_all[0], today)
        drafts = []
        for r, found in zip(reqs, found_all):
            try:
                got = self._started(reader, r, found, today)
            except qd.QuoteRefused as refused:
                got = {"status": "refused", "code": refused.code, "why": refused.message}
            drafts.append({"product": r["product"], **got})
        return {"status": "ok", "drafts": drafts}

    def _started(self, reader: Any, req: Mapping[str, Any], found: Mapping[str, Any],
                 today: str) -> dict[str, Any]:
        if "ask" in found:
            return {"status": "ask", "which": found["ask"], "why": found["why"],
                    "candidates": [{k: c.get(k) for k in ("name", "customer_code", "item_code",
                                                          "codes", "currency", "source_systems")
                                    if c.get(k) is not None} for c in found["candidates"]]}
        if "documents" in found:
            # the company's letterhead as its own last sent quotation prints it
            from .report_page import letterhead_lines
            found = {**found, "letterhead": letterhead_lines(getattr(self, "state_dir", None))}
        draft = qd.build(req, found, today=today, owner=reader.key)
        if found.get("options_not_found"):
            draft["assumptions"].append(
                "Not offered (no variant of the same bulk has that code): "
                + ", ".join(found["options_not_found"]) + ".")
        draft["evidence"]["variants_available"] = found.get("variants_available") or []
        draft["evidence"]["withheld"] = _withheld(found)
        if draft["evidence"]["withheld"]:
            draft["assumptions"].append(
                "Some costs or prices are withheld from you (" + ", ".join(
                    draft["evidence"]["withheld"]) + "): where a cost is withheld the option "
                "has no cost and no margin.")
        self.quote_store().put(reader.key, draft)
        return {"status": "ok", **view(draft)}

    def quote_get(self, reader: Any, draft_id: str) -> dict[str, Any]:
        draft = self.quote_store().get(reader.key, draft_id)
        if draft is None:
            raise qd.QuoteRefused("not_found", "No draft quote of yours has that id.")
        return {"status": "ok", **view(draft)}

    def quote_list(self, reader: Any) -> dict[str, Any]:
        rows = self.quote_store().list(reader.key)
        return {"status": "ok", "total": len(rows), "items": [
            {"id": d["id"], "customer": (d.get("customer") or {}).get("name"),
             "product": (d.get("product") or {}).get("name"), "status": d.get("status"),
             "version": d.get("version"), "updated_at": d.get("updated_at"),
             "headline": qd.headline(d)} for d in rows]}

    def quote_change(self, reader: Any, draft_id: str, changes: Any) -> dict[str, Any]:
        store = self.quote_store()
        draft = store.get(reader.key, draft_id)
        if draft is None:
            raise qd.QuoteRefused("not_found", "No draft quote of yours has that id.")
        today = _today()

        def lookup(what: str, args: Mapping[str, Any]) -> Any:
            return self._quote_read(reader, lambda q: _lookup(q, draft, what, args, today))
        new, change = qd.apply(draft, changes if isinstance(changes, list) else [],
                               today=today, by=reader.key, lookup=lookup)
        store.put(reader.key, new)
        return {"status": "ok", "change": change, **view(new)}

    def quote_finish(self, reader: Any, draft_id: str, args: Mapping[str, Any], *,
                     need_document: bool = False) -> dict[str, Any]:
        """The finished quote: its designed document attached to the email, the BC quote
        prepared and the Sage lines. ``need_document`` (the Ask): the page the model made
        (``file_id``), refused without it, the draft left open for it; the app's finish
        (no ``file_id``): the page designed now (``quote_design.design``)."""
        store = self.quote_store()
        draft = store.get(reader.key, draft_id)
        if draft is None:
            raise qd.QuoteRefused("not_found", "No draft quote of yours has that id.")
        today = _today()
        figs = qd.figures(draft)
        tpl = qf.template()
        qf.priced_rows(draft, figs)   # every tier priced, or refused before anything
        doc = qf.reference(draft, today=today, tpl=tpl)
        out: dict[str, Any] = {"status": "ok", "quote_number": doc["quote_number"],
                               "valid_until": doc["valid_until"]}
        file_id = str(args.get("file_id") or "").strip()
        made = self._quote_document(reader, file_id)
        if need_document and not made.get("made"):
            raise qd.QuoteRefused("needs_document", made["why"])
        if not file_id and not need_document:
            # the app's finish: the page designed now over this draft (``quote_design``),
            # the same page and checks the Ask's plx.make_document makes
            from . import quote_design
            made = quote_design.design(self, reader, draft)
            if not made.get("made"):   # the draft stays open: finish again to retry
                raise qd.QuoteRefused("not_made", made["why"])
        out["document"] = made
        cust = draft.get("customer") or {}
        codes = [c.split(":", 1)[-1].strip() for c in str(cust.get("codes") or "").split(",")
                 if c.strip()] + [str(cust.get("customer_code") or "")]
        product = next(o for o in draft["options"] if o["id"] == draft["selected"])["product"]
        bc = self._quote_read(reader, lambda q: qe.bc_targets(
            q, sorted({c for c in codes if c}),
            sorted({x for x in (product.get("fm_code"), product.get("item_code")) if x})))
        wanted_bc = str(args.get("bc_customer") or "").strip()
        if wanted_bc:
            bc = {**bc, "customers": [c for c in bc["customers"] if c.get("number") == wanted_bc]}
        to = [str(a).strip() for a in args.get("to") or [] if str(a).strip()]
        if not to:
            to = sorted({str(x).strip() for x in [cust.get("email"), *[
                c.get("email") for c in bc["customers"]]] if x and "@" in str(x)})
        mail = qf.email(draft, figs, doc, sender=_display_name(reader), to=to, tpl=tpl)
        out["email"] = self._quote_prepare(reader, {
            "system": "mail", "operation": "send_email", "target": {},
            "change": {**mail, "attachments": [made["file_id"]]},
            "reason": f"Send quote {doc['quote_number']} to {cust.get('name')}."},
            draft) if to and made.get("made") else {
                "prepared": False, "why": made["why"] if not made.get("made") else
                "No email address for the customer is in the records: give one (to) to "
                "prepare the email."}
        out["email"]["draft"] = mail
        bc_req = qf.bc_change(draft, figs, doc, bc, today=today)
        out["bc"] = (self._quote_prepare(reader, bc_req["request"], draft)
                     if "request" in bc_req else {"prepared": False, "why": bc_req["why"]})
        out["sage"] = qf.sage_entry(draft, figs, doc)
        out["record"] = ("Quotes live in Sage, which the Workbench cannot write: the quote is "
                         "kept here as finished with the lines to key into Sage"
                         + ("; a Business Central sales quote is prepared for you to confirm."
                            if out["bc"].get("prepared") else
                            "; no Business Central quote was prepared: " + out["bc"]["why"]))
        new = dict(draft, status="finished", finish={
            "at": today, "quote_number": doc["quote_number"], "valid_until": doc["valid_until"],
            "document": made, "email": {k: v for k, v in out["email"].items() if k != "draft"},
            "bc": out["bc"], "sage": out["sage"], "record": out["record"]})
        store.put(reader.key, new)
        out["draft_id"] = draft["id"]
        return out

    def _quote_document(self, reader: Any, file_id: str) -> dict[str, Any]:
        """The customer's quote document: a file this reader made (``plx.make_document``,
        the page designed in the company's quotation layout over the draft's ``lines``),
        or why there is none. Never a document made here from a fixed template."""
        how = ("The customer's quote is a page designed in the company's own quotation "
               "layout: in Ask, make it with plx.make_document (kind pdf, purpose quote) "
               "over this draft's lines, then finish with its file_id.")
        if not file_id:
            return {"made": False, "why": how}
        uploads = getattr(self, "_uploads", None)
        desk = uploads() if callable(uploads) else None
        row = None
        if desk is not None and re.fullmatch(r"f_[0-9a-f]{24}", file_id):
            row = next((r for r in reversed(desk._rows()) if r.get("event") == "prepared"
                        and r.get("reader") == reader.key and r.get("file_id") == file_id),
                       None)
        if row is None:
            return {"made": False, "why": f"{file_id} is no file you made here. " + how}
        return {"made": True, "file_id": file_id, "name": row.get("name"),
                "kind": row.get("kind"), "size": row.get("size"),
                "download_url": f"/api/instruct/files/{file_id}"}

    def _quote_prepare(self, reader: Any, request: Mapping[str, Any],
                       draft: Mapping[str, Any]) -> dict[str, Any]:
        prepare = getattr(self, "prepare_proposal", None)
        if not callable(prepare):
            return {"prepared": False, "why": "Changes can't be prepared on this server."}
        from .errors import UserFacing
        try:
            pid = prepare(reader, {"tool": "plx.prepare_write", "arguments": dict(request)},
                          origin="quote_draft", citations=[f"quote:{draft['id']}"])
        except UserFacing as refused:
            return {"prepared": False, "why": refused.message}
        return {"prepared": True, "prepared_id": pid,
                "confirm": "The person confirms it in two steps on its card; nothing is sent "
                           "or written until then."}

    # -- the Ask tool ----------------------------------------------------------------------

    def quote_call(self, reader: Any, args: Mapping[str, Any]) -> dict[str, Any]:
        action = (args or {}).get("action")
        try:
            if action == "start":
                return self.quote_start(reader, args)
            if action == "change":
                return self.quote_change(reader, str(args.get("id") or ""), args.get("changes"))
            if action == "get":
                return self.quote_get(reader, str(args.get("id") or ""))
            if action == "list":
                return self.quote_list(reader)
            if action == "finish":
                return self.quote_finish(reader, str(args.get("id") or ""), args,
                                         need_document=True)
        except qd.QuoteRefused as refused:
            return {"status": "refused", "code": refused.code, "why": refused.message}
        return {"status": "refused", "code": "bad_action",
                "why": "action is start, change, get, list or finish."}

    def quote_tool(self, reader: Any) -> Any:
        from operating.agent_session import LocalTool
        return LocalTool(spec=SPEC, call=lambda a: self.quote_call(reader, a))


def _display_name(reader: Any) -> str:
    for attr in ("name", "display_name"):
        v = getattr(reader, attr, None) or getattr(getattr(reader, "session", None), attr, None)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _withheld(found: Mapping[str, Any]) -> list[str]:
    """Every column a read row says was withheld from the reader (its ``withheld``)."""
    cols: set[str] = set()
    rows: list[Any] = [*(found.get("po_lines") or []), *(found.get("invoice_lines") or []),
                       *(found.get("customer_lines") or []), *(found.get("variants") or []),
                       *(found.get("price_like_lines") or [])]
    for bom in (found.get("boms") or {}).values():
        rows.extend({"withheld": ln.get("line_withheld")} for ln in bom.get("lines") or [])
    for r in rows:
        for c in r.get("withheld") or []:
            cols.add(str(c))
    return sorted(cols)


def _lookup(q: qe.Q, draft: Mapping[str, Any], what: str, args: Mapping[str, Any],
            today: str) -> Any:
    """What a change reads from the records, as the person."""
    if what == "po_lines":
        return qe.purchase_lines(q, list(args.get("item_codes") or []))
    if what == "rates":
        return qe.exchange_rates(q, today)
    if what == "cost_source":
        return qe.cost_source(q, str(args.get("handle") or ""))
    if what == "item":
        return qe.item_records(q, str(args.get("item_code") or ""))
    if what == "variant":
        code = str(args.get("item_code") or "").strip()
        base = next((o for o in draft["options"] if o["id"] == draft["selected"]), None)
        fm_code = (base or {}).get("product", {}).get("fm_code")
        fm_rows = qe.finished_products(q, fm_code) if fm_code else []
        bulk = str((fm_rows[0] if fm_rows else {}).get("bulk_id") or "")
        hit = next((v for v in qe.siblings(q, bulk) if code.upper() in (
            str(v.get("erp_code") or "").upper(), str(v.get("fm_code") or "").upper())), None)
        if hit is None:
            raise qd.QuoteRefused("no_variant", f"No product filled from the same bulk has the "
                                                f"code {code}.")
        more = qe.variant_option_inputs(q, hit)
        comps = [ln for ln in more["bom"].get("lines") or [] if ln.get("role") != "fill"]
        current = qe.newest_order_prices(q, [str(ln.get("item_handle") or "") for ln in comps])
        for ln in comps:
            ln["current"] = current.get(str(ln.get("item_handle") or ""))
        codes = [str(ln.get("item_code") or "") for ln in comps]
        po = qe.purchase_lines(q, codes)
        fill = {k: (qd.dec(v) if k in ("per_kg", "per_each", "kg_per_each") else v)
                for k, v in ((draft.get("evidence") or {}).get("fill") or {}).items()}
        ep, eb = qd.each_per_unit(more["units"], more["selling"], hit.get("units_per_box"))
        return qd.build_option("?", str(hit.get("name") or code), hit, more["bom"], po, fill,
                               draft.get("fx"), each_per=ep, each_basis=eb,
                               selling_unit=more["selling"].upper(), same_product=False)
    raise qd.QuoteRefused("needs_records", f"Unknown read {what}.")


class QuoteStartBody(BaseModel):
    customer: str = Field(..., max_length=200)
    product: str = Field(..., max_length=200)
    quantity: Optional[float] = None
    tiers: list[float] = Field(default_factory=list)
    options: list[str] = Field(default_factory=list)
    currency: Optional[str] = None
    text: str = Field(default="", max_length=2000)


class QuoteChangeBody(BaseModel):
    changes: list[dict[str, Any]] = Field(..., min_length=1, max_length=40)


class QuoteFinishBody(BaseModel):
    to: list[str] = Field(default_factory=list)
    bc_customer: str = Field(default="", max_length=40)
    file_id: str = Field(default="", max_length=40)


def install(app: Any, backend: Any, reader: Callable[..., Any]) -> None:
    """``/api/quotes``: the person's draft quotes (the same store and steps as ``plx.quote``)."""
    from fastapi import Depends
    from .errors import UserFacing

    def run(step: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        try:
            got = step()
        except qd.QuoteRefused as refused:
            status = 404 if refused.code == "not_found" else \
                503 if refused.code in ("not_ready", "read_failed") else 422
            raise UserFacing(refused.code, refused.message, status) from None
        return got

    if not callable(getattr(backend, "quote_start", None)):
        return

    @app.get("/api/quotes", tags=["quotes"])
    def quotes_list(who: Any = Depends(reader)) -> dict[str, Any]:
        """Your draft quotes, newest first."""
        return run(lambda: backend.quote_list(who))

    @app.post("/api/quotes", tags=["quotes"])
    def quotes_start(body: QuoteStartBody, who: Any = Depends(reader)) -> dict[str, Any]:
        """Start a draft quote: every cost read now as you may read it."""
        return run(lambda: backend.quote_start(who, body.model_dump()))

    @app.get("/api/quotes/{draft_id}", tags=["quotes"])
    def quotes_get(draft_id: str, who: Any = Depends(reader)) -> dict[str, Any]:
        """One of your draft quotes with its figures now."""
        return run(lambda: backend.quote_get(who, draft_id))

    @app.post("/api/quotes/{draft_id}/changes", tags=["quotes"])
    def quotes_change(draft_id: str, body: QuoteChangeBody,
                      who: Any = Depends(reader)) -> dict[str, Any]:
        """Change a draft quote; the answer says what moved and the margin before and after."""
        return run(lambda: backend.quote_change(who, draft_id, body.changes))

    @app.post("/api/quotes/{draft_id}/finish", tags=["quotes"])
    def quotes_finish(draft_id: str, body: QuoteFinishBody,
                      who: Any = Depends(reader)) -> dict[str, Any]:
        """Make the customer's document, prepare the email and the BC quote for your confirm,
        and list the Sage lines. Nothing is sent or written."""
        return run(lambda: backend.quote_finish(who, draft_id, body.model_dump()))


__all__ = ["NAME", "QuoteMixin", "QuoteStore", "SPEC", "install", "view"]
