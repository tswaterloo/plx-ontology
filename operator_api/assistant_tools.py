"""The Ask's assistant tools: what the person asks the assistant to keep, their templates
and the documents it makes for them. Each is bound to one reader (``agent_session.
LocalTool``) beside the write tools (``simple_ask.write_tools``):

* ``plx.notes``: the company's data notebook (``operator_api.notebook``): what people and
  earlier sessions learned about the data, read, added to and checked with evidence.
* ``plx.remember``: the person's own memory (``operator_api.memory``): keep, correct,
  forget or list items, Autopilot rules included (``operating.learning.autopilot_rules``:
  no draft for a sender, domain or side; who their email drafts copy or never copy). Each
  save answers what was kept and what the Autopilot will now do, so the answer says
  exactly that. Every memory check applies (``Memory.write``: viewing as someone and the
  Ask canary keep nothing, the people exclusion fails closed, pay and finance are never
  kept); a forget or a correction reaches only the person's own items.
* ``plx.template``: the person's templates (``operator_api.templates``): list and read the
  ones they may use, save their own (from a description, or from a document they read: its
  ``source`` handle kept with it) and delete their own. A placeholder names a record field
  (``{{po_number}}``); an unknown one is refused with the fields there are.
* ``plx.read_document``: one document read whole from its original (a SharePoint file the
  reader's host opens, or the person's own file), paged and searchable
  (``operator_api.doc_read_tool``).
* ``plx.make_document``: a Word, Excel, PowerPoint, PDF or CSV file of what the model wrote, made as the
  instruction engine makes its documents (``InstructMixin._prepare_document``: cleaned of
  excluded people and secret-looking text) and kept for this reader only: its download
  link, and its ``file_id`` for an email attachment or a SharePoint upload prepared
  through ``plx.prepare_write`` (``operating.prepared_writes``), which the person confirms.

Nothing here sends or writes outside the person's own memory, templates and files.
Evidence: isolated-fixture (``operator_api/tests/test_assistant_tools.py``).
"""
from __future__ import annotations

import json

import os

import re
from typing import Any, Mapping, Optional, Sequence

from operating import file_measure, learning


REMEMBER = "plx.remember"
TEMPLATE = "plx.template"
DOCUMENT = "plx.make_document"
# a prepared document edit keeps its edited copy for the reader (``prepared_area``)
EDITED = "plx.edit_document"
WATCH = "plx.watch_measure"
READ_DOCUMENT = "plx.read_document"
HAND_OFF = "plx.hand_off"
NAMES = (REMEMBER, TEMPLATE, DOCUMENT, WATCH, READ_DOCUMENT, HAND_OFF)
# the kinds of file plx.make_document makes (``operating.instruct_files.KINDS``)
KINDS = ("docx", "xlsx", "pdf", "pptx", "csv")
MOST_LISTED = 40

REMEMBER_SPEC = {
    "name": REMEMBER,
    "description": (
        "The person's own memory, which shapes every answer and every draft the Autopilot "
        "prepares for them. action save: keep text as kind instruction | preference | "
        "commitment | fact, in the person's own words; replaces: the id of an item it "
        "corrects. An Autopilot rule needs the exact address or domain, so look it up "
        "(their mail) when they name a person or company: 'Stop drafting replies to "
        "<address or domain>', 'Don't draft anything for suppliers', 'Always cc <address> "
        "on supplier emails', 'Never cc <address>'. action forget: id. action list: their "
        "items with ids. A line starting always / never / from now on / remember may "
        "already be kept for them: list before saving it again. When their words could mean "
        "no drafts at all for someone or only something narrower (a topic, a time), ask "
        "which before saving. The result says what was kept and what the Autopilot will now "
        "do, or why nothing was kept: tell the person exactly that, never more."),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["action"],
        "properties": {
            "action": {"type": "string", "enum": ["save", "forget", "list"]},
            "kind": {"type": "string",
                     "enum": ["instruction", "preference", "commitment", "fact"]},
            "text": {"type": "string"}, "id": {"type": "integer"},
            "replaces": {"type": "integer"}}},
    "annotations": {"readOnlyHint": False, "destructiveHint": False},
}

TEMPLATE_SPEC = {
    "name": TEMPLATE,
    "description": (
        "Document templates: the person's manual templates, real learned org templates "
        "(formatted .xlsx, .docx, .pptx files learned from documents the person may read), "
        "and versioned repo templates (multi-tab dual-currency live-formula .xlsx quote and "
        "costing workbooks plus structured Markdown drafts). Whenever creating a quote, "
        "cost sheet, proposal, price list, spec sheet, COA, letter, invoice, or order "
        "confirmation, ALWAYS call action list first (with doc_type or query) to find a "
        "matching template instead of building a raw Markdown file from scratch. "
        "action list (optional doc_type, query): returns manual and learned templates in "
        "'templates' plus versioned repo templates in 'repo_templates' (source: repo, "
        "template_id: 'repo:<id>', name, doc_type, format, renderable). "
        "action get: fetch one manual template by numeric id, one learned template by "
        "template_id, OR one repo template by template_id (e.g. 'repo:<id>': returns its "
        "schema, required fields, currency policy, tabs or placeholders, and render instructions). "
        "action render (template_id, data, optional name): renders a versioned repo template "
        "with your structured data; for .xlsx templates (requiring attributed fx_rate, "
        "fx_source, fx_date), writes a formatted multi-tab live-formula workbook into the "
        "person's own file: store and returns file_id, citation ('file:<id>'), and "
        "download_url; for Markdown templates, returns the rendered draft text. "
        "action clone (template_id, optional name): copies a learned template's real "
        ".xlsx/.docx/.pptx exemplar into the person's own file: store preserving all "
        "formatting, styles, logos, and formulas; returns file_id and citation "
        "'file:<id>'. Inspect with plx.read_document if needed, then call "
        "plx.edit_document with that file: citation to fill cells/fields cleanly (then "
        "attach the edited copy's file_id to an email or SharePoint upload via "
        "plx.prepare_write). "
        "action save: keep a new manual template (name, doc_type, body) from what they "
        "described, or from a document they named (read it first; source: its handle): "
        "write the body with {{field}} placeholders where a record's details go "
        "(po_number, supplier_name, customer_name, required_date, ...; an unknown field "
        "is refused with the list). Templates never hold amounts or prices. id with save: "
        "change one of theirs. action delete: id (manual templates only). "
        "doc_type: quote | cost_sheet | purchasing_followup | order_confirmation | "
        "supplier_email | customer_email | po_note | form | phrasing | price_list | "
        "proposal | spec_sheet | coa | letter | invoice | other."),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["action"],
        "properties": {
            "action": {"type": "string", "enum": ["list", "get", "clone", "render", "save", "delete"]},
            "id": {"type": "integer"},
            "template_id": {"type": "string", "maxLength": 120},
            "name": {"type": "string"},
            "doc_type": {"type": "string"},
            "query": {"type": "string", "maxLength": 200},
            "body": {"type": "string"},
            "source": {"type": "string"},
            "data": {"type": "object"}}},
    "annotations": {"readOnlyHint": False, "destructiveHint": False},
}

DOCUMENT_SPEC = {
    "name": DOCUMENT,
    "description": (
        "Make a file the person can download from a page or typed tables. For any other "
        "file, or one you want to design yourself in full (a workbook with formulas, "
        "charts and formats of your choosing, a Word or PowerPoint file, an interactive "
        "page), write it with plx.build_file instead. Anything a person reads (a report, a "
        "quote, a letter, a memo, a deck, a one-pager) is a page you design: give page "
        "(and slides when they asked for a deck or PowerPoint), with kind pdf, docx or "
        "pptx; content, sheets and tables are for data files (xlsx, csv). "
        "page: one self-contained HTML document with its own <style> and inline SVG, "
        "designed by you for this content and this reader, the way you would make an "
        "artifact: there is no house template, layout or block set; you choose the "
        "structure, type, grid, colour and the visual forms (charts, timelines, process "
        "diagrams, comparisons, annotated tables, a letter, a quotation form) that say this "
        "best, and how much of each. Make it look professional: a printed piece a careful "
        "designer made, with a clear hierarchy and deliberate type and spacing; nothing "
        "that reads as machine-made (no rounded cards, icon grids, gradient blobs, emoji, "
        "badges or pills, no filler or marketing words, no headings that only label). Give "
        "it light and dark: colours as CSS variables on :root and again under "
        ":root[data-theme=dark]; a drawn chart takes --plx-s0..--plx-s9, --plx-ink, "
        "--plx-ink2, --plx-muted, --plx-rule, --plx-paper when you set them. Fonts: "
        "\"Report Sans\" (embedded) or system fonts. It prints on A4 (@media print; nothing "
        "wider than the page; let tables longer than a few rows break across pages, their "
        "header repeats, so no page is left half empty). A quantity prints with its "
        "result's unit column (select uom with it), else it says the result holds none. Every "
        "money figure in your words carries its currency: {{sum(sql://<id>.amount, USD)}} "
        "says it; beside a row's amount give its currency too ({{sql://<id>#row=0.currency}} "
        "or the code the result holds), never a bare amount. MONEY: an amount you computed "
        "in your SQL (a price, an extended price, a subtotal, a tax, a total) carries no "
        "money type, so say it is one: {{sql://<id>#row=0.unit_price|money}} prints it to "
        "the cent of its currency, grouped (185 is 185.00, 1185 is 1,185.00); its currency "
        "is its row's (select the currency column with it) or, where the rows hold none, "
        "the part's: data-plx-currency=\"CAD\" on an element round those amounts (a "
        "currency the records you read hold). A count or measure is {{<ref>|0}} (or | N "
        "decimals), a code or year {{<ref>|id}}; a quantity with its unit column and a "
        "share need nothing. In a quote or letter, or where a row or part states a "
        "currency, a number printed without saying what it is is refused; in a table give "
        "each number column its type (money, integer, number, id). No script, image, iframe, form, "
        "meta, base or link element, outside link, url(), @import or image-set(); one <style> "
        "outside any <svg>; links only #fragments; no figure in CSS content. "
        "FIGURES: never type a quantity (an amount, price, count, measure, share or total): "
        "write each as a reference in double braces, as in your answer "
        "({{sum(sql://<id>.amount, USD)}}, {{sql://<id>#row=0.total}}, {{count(sql://<id>)}}, "
        "{{a / b * 100 | 1}}), or an element data-plx-ref=\"<ref>\" "
        "data-plx-format=\"exact|compact\" (compact: 7.23M); the host fills each from the "
        "result and refuses the page for a typed one. TEXT FIELDS: an identifier or text "
        "that only holds digits (an address with its street number and postal code, a phone "
        "or fax number, an item, quote, invoice or PO number, a date of record) is no "
        "quantity: write it in full, never leave a part of it out; bind it to the cell that "
        "holds it, {{sql://<id>#row=0.<column>}} (a text column prints exactly as stored), "
        "or type it exactly as a record you read in this answer holds it (an address the "
        "results do not hold as a column: from the record, document or message you read "
        "it in; read it again in this answer if an earlier one read it). The date the "
        "document is issued: {{today}} (the host prints today's date, Eastern time). Mark "
        "a field the document cannot go without data-plx-required=\"<its label>\" (a quote's "
        "date and Sold To): printed empty, the page is refused, never made with a blank. "
        "Rows of a result: <table data-plx-table='{\"from\": \"sql://<id>\", "
        "\"columns\": [{\"column\": \"amount\", \"name\": \"Amount\", \"type\": \"money\"}], "
        "\"where\": {...}, \"rename\": {...}}' data-plx-rows=\"10\"></table> (every row "
        "is filled in; give a column type id for a year, code or number that is not a "
        "quantity, so it is never grouped as 2,025; say an amount's currency in its column "
        "or its words; style it with your CSS: the host writes thead/tbody, th, td, td.n "
        "for numbers, tr.total). A chart of a result: <figure data-plx-chart='{\"type\": "
        "\"bar|line|area|waterfall\", \"from\": \"sql://<id>\", \"x\": ..., \"y\": [...], "
        "\"split\", \"stacked\", \"horizontal\", \"order\", \"rename\", \"over_time\": "
        "\"flow|level\" or {column: ...}, \"over_time_why\"}' (over 180 points over time are "
        "drawn by week, month or year: a flow is added up, a level, or unsaid, keeps each "
        "period's last value) or '{\"type\", "
        "\"points\": [{\"label\", \"ref\"}]}' data-plx-width=\"<px of its column>\">"
        "<figcaption>the finding</figcaption></figure>, drawn from the rows. Your own SVG "
        "(a timeline, a flow, a small multiple, a bar you draw yourself) may size and place "
        "shapes by reference (width=\"{{sql://<id>#row=0.share * 3}}\") and label them by "
        "reference, never with typed figures. An empty element marked data-plx-sources "
        "(a <p>, a <footer>) is filled, in words, with what its part read; one marked "
        "data-plx-asof with when the data was read (a block: \"Data as of <time>\"; an "
        "inline <span> or <time>: the time alone) (a report without them gets both, at "
        "its end and top). purpose: report, quote, "
        "letter, memo or other. A quote or letter to a customer is the company's own "
        "document: <div data-plx-letterhead></div> is filled with its letterhead (name, "
        "address, phone, as on its own sent quotations); a quote's layout is read, never "
        "assumed: call layout_from house (or the document they point to) first. Every "
        "price, quantity, rate and total is a reference to the records you read, every "
        "amount in the currency its own record states (its currency column read beside "
        "it), that currency printed on the page; nothing on it the records do not hold (a "
        "value not on record is left blank and said in your "
        "answer). layout_from: the layout the page follows: house (the company's own, as "
        "it sends them) or any document's handle: file:<id> of a file they uploaded or you "
        "made, a sharepoint:// or mail-attachment handle you found ('like the quote we sent "
        "<customer>' is that sent quotation's attachment: find it). Call first with "
        "layout_from and no page: you get its layout (its rows of fixed words, [value] where "
        "a value goes, page size, fonts, where its pictures and logo sit, its table headers; "
        "for house also the letterhead and the person's remembered choices), then design "
        "the page to match it and call again with the same layout_from and the page. Its "
        "values (another customer's name, items, prices) are never copied: every value on "
        "the page comes from this answer's records, and one typed from the reference "
        "refuses the page. The company's logo is printed by the host inside <div "
        "data-plx-letterhead></div>; you never write an image. When the layout matters and "
        "the choice is not clear (no remembered choice for this purpose and customer, more "
        "than one layout plausible), ask the person with plx.ask_person (for example: our "
        "standard quote / match the one we sent <customer> / upload your own / tell me "
        "where to look); a standard quote with nothing unclear uses the house layout "
        "without asking. When they chose, give remember: person (their choice for every "
        "document of this purpose) or customer (with customer: for that customer only), "
        "and it is read back next time. slides: only for a deck: the same language, one <section "
        "data-plx-slide> per slide, each 1280 x 720 px (it shares the page's <style>; a "
        "few large elements a slide, nothing past its edges). A page that breaks a rule is "
        "refused with each problem named: fix those and call again. "
        "Otherwise: laid out and formatted for them (headings, "
        "tables, numbers aligned, dates and amounts typed in Excel). content is Markdown, one "
        "paragraph per line: '# '/'## ' headings, '- ' bullets, **bold**, *italic*, tables as "
        "'| a | b |' rows with a '|---|---|' row under the header, '---' a divider, and for "
        "a marked-up version {++added++} / {--removed--} (Word tracked changes). kind docx "
        "(Word) or pdf (the same Markdown), xlsx (Excel, laid out by the Workbench's own "
        "renderer: a Read Me tab, each table on its own tab, a Sources tab). For an "
        "xlsx give typed tables: sheets [{name, title, subtitle, columns: [{name, type, "
        "currency, currency_column, total}], rows}], type one of text, id (codes, invoice, "
        "PO and batch numbers: never summed), integer, number, money, percent (12.5 is "
        "12.5%), date (2026-12-14), link (a cell {text, url} to an original); currency an "
        "ISO code for the whole column, or currency_column the column holding each row's; "
        "a column gets a total row only when you set total: true on it (never one total "
        "across currencies: the file then states the sum per currency). figures: the key figures for the Read Me, each {label, value, type, "
        "currency, note, of: {table, column, how: sum|count|smallest|largest}}: with of, the "
        "file computes it from that table and marks it checked; without, it shows as stated "
        "in the answer. summary: short sentences, the first the document's "
        "message ('Petra paid USD 55.5k to Robertet; 5 of 8 invoices were Sidia's "
        "material'); next_steps: what the reader should do, if the question asks it; title "
        "each chart with its finding as a sentence. Write numbers as numbers, never with "
        "units in the cell), pptx "
        "(PowerPoint: a slide per '# ' heading, its lines and one table below it; a "
        "'[chart N]' line under a heading with up to 3 lines puts the chart on that slide), "
        "csv (rows only, cells split by | as xlsx; no charts). A file for a customer or "
        "supplier holds only what is on record or asked for: no terms, dates, conditions or "
        "notes you made up, no internal ids, statuses or tool words: a figure no result of "
        "yours holds stays out of the file or goes in a plain note, and you say so in the "
        "answer; a figure from a result is written as its {{...}} reference, as in the answer. charts: "
        "each {\"sql\": <a SELECT you ran with plx.sql>, \"type\", \"title\", "
        "\"x\", \"y\": [...], options as in a chart block}: the statement is read again as "
        "the person and the chart drawn from its rows (a native chart in Word, Excel and "
        "PowerPoint); a line '[chart N]' in content places chart N, the rest go at the end. "
        "tables: each {\"sql\": <a SELECT you ran with plx.sql>, "
        "\"title\"}: name each column as the reader should read it (AS \"PO number\"), "
        "EVERY row of the statement is read again as the person and put in the "
        "file, so a list "
        "of all orders, customers or lines is a table, never rows you type into content; "
        "a line '[table N]' in content places table N (the rest go at the end); a csv "
        "of one table needs only content '[table 1]'. The result says each table's row "
        "count: state that count. "
        "citations: statements behind prose figures not in a table or chart, each "
        "{\"label\" or \"title\", \"sql\", \"as_of\", \"count\", \"measure\"}; these go in "
        "a Sources section, slide or sheet. "
        "name: the file name. It answers file_id and download_url: to email it, call "
        "plx.prepare_write (system mail, operation send_email) with change.attachments: "
        "[file_id]; to save it to SharePoint, operation file_upload with change.file_id "
        "and change.name. Nothing is sent or saved anywhere by this tool."),
    "inputSchema": {
        "type": "object", "additionalProperties": False,
        "required": ["name", "kind", "content"],
        "properties": {"name": {"type": "string"},
                       "kind": {"type": "string", "enum": ["docx", "xlsx", "pdf", "pptx", "csv"]},
                       "content": {"type": "string"},
                       "charts": {"type": "array",
                                  "items": {"type": "object", "required": ["sql", "type", "y"]}},
                       "tables": {"type": "array",
                                  "items": {"type": "object", "required": ["sql"],
                                            "properties": {"sql": {"type": "string"},
                                                           "title": {"type": "string"}}}},
                       "sheets": {
                           "type": "array",
                           "maxItems": 20,
                           "items": {
                               "type": "object",
                               "required": ["name"],
                               "properties": {
                                   "name": {"type": "string"},
                                   "title": {"type": "string"},
                                   "subtitle": {"type": "string"},
                                   "columns": {"type": "array", "items": {
                                       "type": "object", "required": ["name", "type"],
                                       "properties": {
                                           "name": {"type": "string"},
                                           "type": {"type": "string", "enum": [
                                               "text", "id", "integer", "number", "money",
                                               "percent", "date", "link"]},
                                           "currency": {"type": "string"},
                                           "currency_column": {"type": "string"},
                                           "total": {"type": "boolean"}}}},
                                   "headers": {"type": "array", "items": {"type": "string"}},
                                   "rows": {"type": "array", "items": {"type": "array"}},
                               },
                           },
                       },
                       "summary": {"type": "array", "items": {"type": "string"}},
                       "next_steps": {"type": "array", "items": {"type": "string"}},
                       "figures": {
                           "type": "array",
                           "items": {
                               "type": "object", "required": ["label", "value"],
                               "properties": {
                                   "label": {"type": "string"},
                                   "value": {},
                                   "type": {"type": "string", "enum": [
                                       "text", "id", "integer", "number", "money", "percent",
                                       "date"]},
                                   "currency": {"type": "string"},
                                   "note": {"type": "string"},
                                   "of": {"type": "object", "properties": {
                                       "table": {"type": "string"},
                                       "column": {"type": "string"},
                                       "how": {"type": "string", "enum": [
                                           "sum", "count", "smallest", "largest"]}}}}}},
                       "page": {"type": "string"},
                       "purpose": {"type": "string", "enum": [
                           "report", "quote", "letter", "memo", "other"]},
                       "layout_from": {"type": "string", "maxLength": 2000},
                       "customer": {"type": "string", "maxLength": 300},
                       "remember": {"type": "string", "enum": ["person", "customer"]},
                       "slides": {"type": "string"},
                       "citations": {
                           "type": "array",
                           "items": {
                               "type": "object",
                               "properties": {
                                   "label": {"type": "string"},
                                   "title": {"type": "string"},
                                   "sql": {"type": "string"},
                                   "as_of": {"type": "string"},
                                   "count": {"type": "integer"},
                                   "measure": {
                                       "type": "object",
                                       "properties": {
                                           "id": {"type": "string"},
                                           "name": {"type": "string"},
                                           "owner": {"type": "string"},
                                           "version": {"type": "string"},
                                           "definition": {"type": "string"},
                                           "period": {"type": "string"}}}}}}}},
    "annotations": {"readOnlyHint": False, "destructiveHint": False},
}


def ask_refs_session(args: Mapping[str, Any]) -> bool:
    """Whether the call came from an Ask session (its results handed over by
    ``ask_refs.rendering``): only there can a page be filled, so only there is it required."""
    from . import ask_refs
    return isinstance(args.get(ask_refs.SESSION_RESULTS), list)


def _words(text: Any) -> str:
    return " ".join(str(text or "").split())


def autopilot_effect(text: Any) -> list[str]:
    """What the Autopilot does because of one memory item, in plain words (its stated
    rules, ``learning.autopilot_rules`` per sentence); [] when it states none."""
    return [r["text"] for r in learning.stated_rules(text)
            if str(r.get("key", "")).startswith(learning.RULE_PREFIXES)]


HAND_OFF_SPEC = {
    "name": HAND_OFF,
    "description": (
        "Hands an interactive Workbench workflow to the drafting desk ONLY when the person "
        "is acting on a specific open email/Teams thread on the current page (to reply or "
        "forward in-thread), an Autopilot item, a form they attached to fill in, or a "
        "recurring scheduled job. Do NOT call plx.hand_off for general requests to draft "
        "an email, message, follow-up, or status update from company records: read the "
        "records yourself and write the complete, ready-to-send draft directly in your "
        "answer (Subject, recipients, and exact facts/figures from the records read; use "
        "plx.prepare_write only if they asked to queue or send it). Even when you do call "
        "plx.hand_off, still include the concrete draft (Subject, recipients, key facts "
        "and numbers) in your reply as a self-contained fallback — never return only a "
        "placeholder saying the drafting desk will draft it. No arguments."),
    "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
    "annotations": {"readOnlyHint": True, "destructiveHint": False},
}

_HANDOFF_STUB_RX = re.compile(
    r"\b(?:(?:the|a)\s+drafting\s+desk\s+(?:will|is\s+going\s+to|answers?|handles?|"
    r"takes?\s+over|can)\b|"
    r"hand(?:ing|ed)?\s+(?:this|it|your\s+request)\s+(?:over|off)\s+to\s+(?:the|a)\s+"
    r"drafting\s+desk\b|"
    r"routed\s+to\s+(?:the|a)\s+drafting\s+desk\b|"
    r"sent\s+to\s+(?:the|a)\s+drafting\s+desk\b)",
    re.I,
)
_HAS_DRAFT_BODY_RX = re.compile(r"(?im)^(?:\*\*subject:\*\*|subject:|to:|hi\s+\w|dear\s+\w|hello\s+\w)")


def is_handoff_stub(text: str) -> bool:
    """True when ``text`` is an empty drafting-desk placeholder stub (e.g. 'The drafting
    desk will draft it') with no concrete draft content."""
    s = str(text or "").strip()
    if not s or len(s) > 320:
        return False
    if _HAS_DRAFT_BODY_RX.search(s):
        return False
    return bool(_HANDOFF_STUB_RX.search(s))


def handed_off(events: Sequence[Mapping[str, Any]]) -> bool:
    """Whether the session gave the line to the drafting desk (a ``plx.hand_off`` call that
    did not fail; the catalog name or Claude Code's mcp__<server>__plx_hand_off)."""
    return any(e.get("type") == "tool_call" and not e.get("is_error")
               and str(e.get("name") or "").split("__")[-1].replace(".", "_")
               == HAND_OFF.replace(".", "_") for e in events)


# when a monitor runs (``insights_runs``: business time zone)
RUNS = {"hourly": "every hour", "daily": "every morning", "weekly": "Monday mornings"}
WATCH_SPEC = {
    "name": WATCH,
    "description": (
        "Watch a number for the person and tell them on their Home when it crosses a "
        "line. It runs by itself as them, on their own access, at the schedule given "
        "(default daily), and the alert offers the why question so the reason is read when "
        "it fires. The number is a line on one of their pinned charts "
        "(insight: its id, s<n>; a question asked on the page /insights#insight-s<n> is "
        "about that chart): call with insight alone first to see its columns and latest "
        "rows, then with column, op (above/below), value, row (latest: the last row along "
        "the chart's axis, the usual choice for a chart over time, earlier periods never "
        "fire; total: the column's sum; any: some row, never for a chart over time) and "
        "where (column and value: one currency when the rows hold more than one). That "
        "call keeps nothing: it returns the watch read back as a sentence with its number "
        "now and a token; tell them that sentence and, only once they say yes, set it with "
        "the same line, confirmed: true and that token. "
        "Use it when they ask to watch, monitor, track or be alerted on a number; never "
        "for a record (a customer, an order). The result says what was set up and where to "
        "see it, or why nothing was kept: tell them exactly that."),
    "inputSchema": {
        "type": "object", "additionalProperties": False,
        "properties": {
            "schedule": {"type": "string", "enum": ["hourly", "daily", "weekly"]},
            "insight": {"type": "string", "pattern": "^s[0-9]{1,18}$"},
            "column": {"type": "string", "maxLength": 63},
            "op": {"type": "string", "enum": ["above", "below"]},
            "value": {"type": "number"},
            "row": {"type": "string", "enum": ["latest", "total", "any"]},
            "where": {"type": "object", "additionalProperties": False,
                      "required": ["column", "value"],
                      "properties": {"column": {"type": "string", "maxLength": 63},
                                     "value": {"type": "string", "maxLength": 200}}},
            "confirmed": {"type": "boolean"},
            "token": {"type": "string", "maxLength": 200},
        },
    },
}
CHART_ONLY = ("insight", "column", "op", "value", "row", "where", "confirmed", "token")
SHOWN_ROWS = 6     # a pinned chart's last rows shown to choose a line from


WATCH_TOKEN_SECONDS = 1800    # a read-back's token is good this long
_PROCESS_KEY = __import__("secrets").token_bytes(32)


def _watch_mac(key: bytes, owner: str, sid: str, schedule: str, line: Mapping[str, Any],
               until: int) -> str:
    import hashlib
    import hmac
    import json
    said = json.dumps([owner, sid, schedule, dict(line), until], sort_keys=True,
                      separators=(",", ":"))
    return hmac.new(key, b"watch-read-back|" + said.encode(), hashlib.sha256).hexdigest()


def sentence(title: str, line: Mapping[str, Any], runs: str) -> str:
    """A chart's watched line read back in plain words."""
    col = line["column"].replace("_", " ")
    of = f" in {line['where']['value']}" if line.get("where") else ""
    what = {"latest": f"the latest {col}{of}" + (f" (along {line['order'].replace('_', ' ')})"
                                                  if line.get("order") else ""),
            "total": f"the total {col}{of}"}.get(line.get("row") or "any",
                                                  f"any row's {col}{of}")
    value = f"{line['value']:,.2f}".rstrip("0").rstrip(".")
    return (f"On \"{title}\", tell you on Home when {what} goes {line['op']} {value}; "
            f"checked {runs}.")


class AssistantToolsMixin:
    """Mixed into the backends: needs ``memory`` (``operator_api.memory.Memory`` or None),
    ``template_store`` (``TemplatesMixin``) and ``_prepare_document`` / ``_instruct_guard``
    (``InstructMixin``)."""

    def assistant_tools(self, reader: Any, *, exact_offset: bool = False) -> list[Any]:
        """The reader's assistant tools (``plx.notes``, ``plx.remember``, ``plx.template``,
        ``plx.make_document``, ``plx.read_document``, ``plx.read_web_link``, ...) for the
        Ask; none that cannot be made, and none for a session that is not the person's own
        (viewing as someone, the Ask canary): it keeps nothing and makes nothing in their
        name."""
        from operating.agent_session import LocalTool
        from . import notebook
        session = getattr(reader, "session", None)
        if getattr(session, "view_as", False) or getattr(session, "canary", False):
            return []
        # the company's data notebook (one per company; what the reader may read of it)
        out = [notebook.tool(self, reader),
               LocalTool(spec=REMEMBER_SPEC, call=lambda a: self._remember_call(reader, a))]
        if callable(getattr(self, "template_store", None)) \
                or callable(getattr(self, "style_store", None)):
            out.append(LocalTool(spec=TEMPLATE_SPEC,
                                 call=lambda a: self._template_call(reader, a)))
        if callable(getattr(self, "_prepare_document", None)):
            out.append(LocalTool(spec=DOCUMENT_SPEC,
                                 call=lambda a: self._document_call(reader, a)))
        if callable(getattr(self, "_uploads", None)):
            from . import file_build   # any file, written by the model's own program
            out.append(LocalTool(spec=file_build.SPEC,
                                 call=lambda a: file_build.call(self, reader, a)))
            # any file the person may read, seen as they see it (``file_build.look``)
            out.append(LocalTool(spec=file_build.LOOK_SPEC,
                                 call=lambda a: file_build.look(self, reader, a)))
            # the files the Ask's workspace gives the person (``plx-give``), kept the same
            # way; reached from the workspace only, never listed to the model
            out.append(LocalTool(spec=file_build.GIVE_SPEC,
                                 call=lambda a: file_build.give(self, reader, a),
                                 shell_only=True))
        if callable(getattr(self, "_pw_doc_bytes", None)):
            from . import doc_read_tool
            out.append(doc_read_tool.tool(self, reader, exact_offset=exact_offset))
        from . import web_read_tool
        out.append(web_read_tool.tool(self, reader))
        if callable(getattr(self, "quote_tool", None)):
            out.append(self.quote_tool(reader))   # draft quotes (``quote_api``)
        if callable(getattr(self, "insight_store", None)):
            out.append(LocalTool(spec=WATCH_SPEC, call=lambda a: self._watch_call(reader, a)))
        if callable(getattr(self, "instruct_ask", None)):
            # the call itself does nothing: the interactive /api/ask route sees it in the
            # answer (``handed_off``) and hands the line to ``instruct_ask``, whereas
            # direct/headless/clarified callers return the model's answer directly — so
            # always ask the model to include concrete draft content rather than a stub.
            out.append(LocalTool(spec=HAND_OFF_SPEC, call=lambda a: {
                "handed_off": True,
                "note": (
                    "Hand-off requested. If an interactive Workbench drafting desk is "
                    "attached, it will take over; otherwise your reply is shown directly "
                    "to the person. Still include the full concrete draft (Subject, "
                    "recipients, and exact facts/figures from the records you read) in "
                    "your answer — never reply with only a placeholder saying a drafting "
                    "desk will draft it."
                ),
            }))
        return out

    # -- plx.watch_measure --------------------------------------------------------------

    def _watch_call(self, reader: Any, args: Mapping[str, Any]) -> Any:
        """Save and schedule a line on one of ``reader``'s pinned charts (``_watch_chart``):
        their own saved insight, run as them, its alert on their Home. A catalogue measure
        is no longer a way in (12-09: the model decides what a term means; the number is a
        chart of a statement the model wrote): any argument the tool does not take is
        refused by name, nothing kept."""
        store = self.insight_store()  # type: ignore[attr-defined]
        if store is None:
            return {"not_kept": "Saved insights are not set up on this server."}
        other = sorted(set(args) - set(WATCH_SPEC["inputSchema"]["properties"]))
        if other:
            return {"not_kept": "plx.watch_measure takes no " + ", ".join(other)
                                + ": watch a line on a pinned chart of the number "
                                  "(insight: s<n>)"}
        schedule = args.get("schedule") or "daily"
        if schedule not in ("hourly", "daily", "weekly"):
            return {"not_kept": "schedule is hourly, daily or weekly"}
        if args.get("insight") is None:
            return {"not_kept": "name a pinned chart (insight: s<n>)"}
        return self._watch_chart(reader, store, args, schedule)

    def _watch_chart(self, reader: Any, store: Any, args: Mapping[str, Any],
                     schedule: str) -> Any:
        """A line on one of ``reader``'s pinned charts (``insights_runs.reading``): its
        columns and latest rows (insight alone), the line read back with its number now
        (kept only with ``confirmed``), or why it cannot be watched. The chart is read now
        through their own door (``insights.read_sql``), as its runs will be."""
        from . import insights as ins
        from . import insights_runs as runs
        from .charts import _period, _text
        from .errors import UserFacing
        spec = store.get(reader.key, str(args.get("insight") or ""))
        if spec is None:
            return {"not_kept": "That is not one of their pinned charts (its id is s<n>, "
                                "in its Insights address /insights#insight-s<n>)."}
        try:
            got = ins.read_sql(self, reader, spec.sql)
        except UserFacing as why:
            return {"not_kept": why.message}
        columns = [str(c) for c in got.get("columns") or ()]
        rows = [r.get("cells", []) for r in got.get("rows") or () if isinstance(r, Mapping)]
        x = str((spec.chart or {}).get("x") or "") or None
        x = x if x in columns else None
        title = spec.title
        if args.get("column") is None:
            return {"chart": title, "columns": columns, "axis": x,
                    "currency_columns": runs.currency_columns(columns),
                    "last_rows": [[(_text(c) or "") if isinstance(c, str) else c
                                   for c in r] for r in rows[-SHOWN_ROWS:]],
                    "row_count": len(rows), "next": "send column, op, value, row and, for "
                    "one currency, where; nothing is kept until they say yes"}
        row = args.get("row") or ("latest" if x else "any")
        line = ins.watch_of({"column": args.get("column"), "op": args.get("op"),
                             "value": args.get("value"), "row": row,
                             "where": args.get("where"), "order": x})
        if not line:
            return {"not_kept": "name the column, above or below, and a number"}
        def timed(cell: Any) -> bool:
            t = (_text(cell) or "").strip()
            return _period(t) is not None or re.match(r"^\d{4}-\d{2}-\d{2}", t) is not None
        at_x = columns.index(x) if x else -1
        if row == "any" and x is not None and rows and all(
                timed(r[at_x] if at_x < len(r) else None) for r in rows):
            return {"not_kept": "This chart runs along time: any row would bring back "
                                "earlier periods. Watch its latest row (or the total)."}
        try:
            now = runs.reading(line, columns, rows)
        except runs.WatchUnread as why:
            return {"not_kept": f"It cannot be watched: {why}."}
        if row == "latest" and len({e["group"] for e in now}) > 1:
            return {"not_kept": "The rows hold more than one currency: name one (where)."}
        said = sentence(title, line, RUNS[schedule])
        state = [{"at": e["at"], "currency": e["group"] or (line.get("where") or {}).get(
                      "value", ""), "value": str(e["value"]),
                  "past_the_line_now": e["past"]} for e in now[:SHOWN_ROWS]]
        bound = (reader.key, spec.id, schedule, line)
        if args.get("confirmed") is not True:
            return {"read_back": said, "now": state, "kept": False,
                    "token": self._watch_token(*bound),
                    "next": "tell them this sentence; once they say yes, call again with "
                            "the same line, confirmed: true and this token"}
        if not self._watch_token_ok(str(args.get("token") or ""), *bound):
            return {"not_kept": "Nothing was set: a monitor is kept only with the token its "
                                "read-back gave, for that same line, within "
                                f"{WATCH_TOKEN_SECONDS // 60} minutes. Read it back again."}
        try:
            kept = store.set_schedule(reader, spec.id, schedule, "crosses", line)
        except UserFacing as why:
            return {"not_kept": why.message}
        if kept is None:
            return {"not_kept": "The monitor could not be scheduled."}
        return {"watching": said, "now": state, "runs": RUNS[schedule],
                "tells_them": "on their Home when it crosses the line"
                              + (f", with the why question to ask: {kept.question}"
                                 if kept.question else ""),
                "open": f"/insights#insight-{kept.id}"}

    def _watch_key(self) -> bytes:
        """The read-back tokens' key: the app's run key (the same for every process of this
        server), else one made for this process."""
        from pathlib import Path
        from .insights_runs import run_key
        data_dir = getattr(self, "data_dir", None)
        if data_dir:
            try:
                return run_key(Path(data_dir))
            except (OSError, ValueError):
                pass
        return _PROCESS_KEY

    def _watch_token(self, owner: str, sid: str, schedule: str, line: Mapping[str, Any],
                     now: Optional[float] = None) -> str:
        """A read-back's token: bound to the person, the chart, the schedule and the exact
        line, good for ``WATCH_TOKEN_SECONDS``."""
        import time
        until = int((time.time() if now is None else now) + WATCH_TOKEN_SECONDS)
        return f"{until}.{_watch_mac(self._watch_key(), owner, sid, schedule, line, until)}"

    def _watch_token_ok(self, token: str, owner: str, sid: str, schedule: str,
                        line: Mapping[str, Any]) -> bool:
        import hmac
        import time
        until, _, mac = token.partition(".")
        if not until.isdigit() or int(until) < time.time() \
                or int(until) > time.time() + WATCH_TOKEN_SECONDS:
            return False
        return hmac.compare_digest(mac, _watch_mac(self._watch_key(), owner, sid, schedule,
                                                   line, int(until)))

    # -- plx.remember -------------------------------------------------------------------

    def _remember_call(self, reader: Any, args: Mapping[str, Any]) -> Any:
        from . import memory as mem
        store = getattr(self, "memory", None)
        if store is None:
            return {"not_kept": "Memory is not set up on this server."}
        action = args.get("action")
        if action == "list":
            items = store.items(reader, limit=MOST_LISTED)
            return {"items": [{"id": i["id"], "kind": i["kind"], "text": i["text"],
                               **({"autopilot": autopilot_effect(i["text"])}
                                  if autopilot_effect(i["text"]) else {})}
                              for i in items]}
        if action == "forget":
            if type(args.get("id")) is not int or not store.forget(reader, args["id"]):
                return {"not_kept": mem.WRITE_REFUSED["not_found"]}
            return {"forgotten": args["id"], "note": "Gone from their memory: answers and "
                    "Autopilot drafts no longer follow it."}
        if action != "save":
            return {"not_kept": "action is save, forget or list."}
        kind = args.get("kind") or "instruction"
        replaces = args.get("replaces") if type(args.get("replaces")) is int else None
        new, why = store.write(reader, kind=kind, text=_words(args.get("text")),
                               replaces=replaces, personal=False)   # model-composed words
        if new is None:
            return {"not_kept": mem.WRITE_REFUSED.get(why or "", "It was not kept.")}
        text = _words(args.get("text"))
        effect = autopilot_effect(text)
        whole_side = any(r.startswith("Autopilot drafts nothing for ")
                         and " from " not in r for r in effect)
        if whole_side:
            effect = effect + ["(no draft at all for anyone on that side: if they meant "
                               "something narrower, correct it with replaces)"]
        return {"kept": new, "kind": kind, "text": text,
                "autopilot": effect or None,
                "note": ("Kept: it applies to their answers from now on, and the Autopilot "
                         "does exactly what 'autopilot' lists.") if effect else
                ("Kept: it applies to their answers and drafts from now on. It names no "
                 "address, domain or side, so the Autopilot cannot apply it as a rule by "
                 "itself (its drafts read it as guidance).")
                if kind in ("instruction", "preference") else "Kept."}

    # -- plx.template -------------------------------------------------------------------

    def _template_call(self, reader: Any, args: Mapping[str, Any]) -> Any:
        from operating import doc_fill as df
        from . import templates as tp
        store_fn = getattr(self, "template_store", None)
        store = store_fn() if callable(store_fn) else None
        roles_fn = getattr(self, "template_roles", None)
        member, shareable = roles_fn(reader) if callable(roles_fn) else (set(), set())
        action = args.get("action")
        try:
            if action == "list":
                doc_type = _words(args.get("doc_type")).lower().replace("-", "_").replace(" ", "_")
                query = _words(args.get("query"))
                manual_out: list[dict[str, Any]] = []
                if store is not None:
                    rows = store.list(reader, roles=member)
                    if rows is None:
                        return {"refused": tp.REFUSED["people_exclusion_unavailable"]}
                    tokens = query.lower().split() if query else []
                    for r in rows:
                        if doc_type and str(r.get("doc_type") or "").lower() != doc_type:
                            continue
                        if tokens:
                            hay = f"{r.get('name', '')} {r.get('doc_type', '')}".lower()
                            if not all(tok in hay for tok in tokens):
                                continue
                        manual_out.append({
                            "id": r["id"], "source": "manual", "name": r["name"],
                            "doc_type": r["doc_type"], "mine": r["mine"]})
                learned_out, learned_err, has_style = self._learned_templates_list(
                    reader, doc_type=doc_type or None, query=query or None)
                repo_out, repo_err = self._repo_templates_list(
                    doc_type=doc_type or None, query=query or None)
                if store is None and not has_style and not repo_out and repo_err is None:
                    return {"refused": tp.REFUSED["unavailable"]}
                if learned_err is not None:
                    if store is None or learned_err == tp.REFUSED["people_exclusion_unavailable"]:
                        return {"refused": learned_err}
                    out_list: dict[str, Any] = {
                        "templates": manual_out[:MOST_LISTED],
                        "learned_refused": learned_err,
                    }
                    if repo_out:
                        out_list["repo_templates"] = repo_out[:MOST_LISTED]
                    return out_list
                if repo_err is not None:
                    if store is None and not has_style:
                        return {"refused": repo_err}
                    if repo_err == tp.REFUSED["people_exclusion_unavailable"]:
                        return {"refused": repo_err}
                out_list = {"templates": manual_out[:MOST_LISTED] + (learned_out or [])[:MOST_LISTED]}
                if repo_out:
                    out_list["repo_templates"] = repo_out[:MOST_LISTED]
                return out_list
            if action == "get":
                template_id = _words(args.get("template_id"))
                if template_id:
                    if template_id.startswith("repo:") or self._is_repo_template_id(template_id):
                        return self._repo_template_get(template_id)
                    return self._learned_template_get(reader, template_id)
                if store is None:
                    return {"refused": tp.REFUSED["unavailable"]}
                row = store.get(reader, int(args.get("id") or 0), roles=member)
                if row is None:
                    return {"refused": tp.REFUSED["not_found"]}
                return {"id": row["id"], "source": "manual", "name": row["name"],
                        "doc_type": row["doc_type"], "body": row["body"],
                        "placeholders": [p["name"] for p in row["placeholders"]]}
            if action == "render":
                return self._repo_template_render(
                    reader,
                    _words(args.get("template_id")),
                    args.get("data"),
                    custom_name=_words(args.get("name")) or None,
                )
            if action == "clone":
                tid = _words(args.get("template_id"))
                if tid and (tid.startswith("repo:") or self._is_repo_template_id(tid)):
                    if args.get("data") is not None:
                        return self._repo_template_render(
                            reader, tid, args.get("data"),
                            custom_name=_words(args.get("name")) or None,
                        )
                    return {
                        "refused": (
                            f"'{tid}' is a structured repo template: call plx.template with "
                            "action 'render', this template_id, and data (use action 'get' first "
                            "to see its required fields)."
                        )
                    }
                return self._learned_template_clone(
                    reader, tid,
                    custom_name=_words(args.get("name")) or None)
            if action == "delete":
                if store is None:
                    return {"refused": tp.REFUSED["unavailable"]}
                if not store.delete(reader, int(args.get("id") or 0)):
                    return {"refused": tp.REFUSED["not_found"]}
                return {"deleted": int(args["id"])}
            if action != "save":
                return {"refused": "action is list, get, clone, render, save or delete."}
            if store is None:
                return {"refused": tp.REFUSED["unavailable"]}
            terms = df.load_terms()
            mine = args.get("id") if type(args.get("id")) is int else None
            kept = store.get(reader, mine, roles=member) if mine else None
            if mine and (kept is None or not kept.get("mine")):
                return {"refused": tp.REFUSED["not_found"]}
            row = store.save(reader, name=_words(args.get("name")),
                             doc_type=str(args.get("doc_type") or "other"),
                             body=str(args.get("body") or "").strip(),
                             source_ref=args.get("source") or (kept or {}).get("source_ref")
                             or None, shared_with=(kept or {}).get("shared_with") or (),
                             template_id=mine, shareable=shareable, terms=terms)
        except tp.TemplateRefused as refused:
            out: dict[str, Any] = {"refused": refused.message}
            if refused.code == "placeholder_unknown":
                out["fields"] = [f["name"] for f in tp.known_fields(df.load_terms())]
            return out
        except df.FillRefused:
            return {"refused": "Templates are paused: the list of record fields could not "
                    "be read."}
        return {"saved": row["id"], "name": row["name"], "doc_type": row["doc_type"],
                "placeholders": [p["name"] for p in row["placeholders"]],
                "note": "Saved in their Templates page; they can use it from there or ask "
                        "you to fill it for a record."}

    def _style_load_for_reader(self) -> tuple[Any, Optional[list[dict[str, Any]]], Any, Optional[str]]:
        """Return ``(root, templates, guard, error_message)`` for learned doc-style templates.
        Fails closed when the people-exclusion guard is unavailable."""
        from operating import doc_style as ds
        from . import doc_style_api as dsa
        from . import templates as tp
        store_fn = getattr(self, "style_store", None)
        usable_fn = getattr(self, "_style_usable", None)
        if not callable(store_fn) or not callable(usable_fn):
            return None, None, None, None
        root = store_fn()
        if root is None:
            return None, None, None, None
        guard_fn = getattr(self, "_instruct_guard", None)
        guard = guard_fn() if callable(guard_fn) else None
        if guard is None or getattr(guard, "unavailable", False):
            return root, None, None, tp.REFUSED["people_exclusion_unavailable"]
        try:
            templates, _learned = ds.load_kept(root / "templates.json")
        except ds.StyleRefused as refused:
            if refused.code == "no_templates":
                return root, [], guard, None
            return root, None, guard, dsa.STYLE_REFUSED.get(
                refused.code, dsa.STYLE_REFUSED["templates_invalid"])
        return root, templates, guard, None

    @staticmethod
    def _learned_author_ok(template: Mapping[str, Any], guard: Any) -> bool:
        from .feedback import _excluded_address
        author = str(template.get("author") or "").strip().lower()
        return not (author and _excluded_address(guard, author))

    @staticmethod
    def _learned_name(template: Mapping[str, Any], guard: Any) -> str:
        from . import doc_style_api as dsa
        from .feedback import clean
        kind = str(template.get("kind") or "other")
        label = dsa.KIND_WORDS.get(kind, kind.replace("_", " "))
        label = label[:1].upper() + label[1:]
        fmt = str(template.get("format") or "").lower().lstrip(".")
        ext = f".{fmt}" if fmt else ""
        author_local = str(template.get("author") or "").split("@", 1)[0].strip()
        author_clean = clean(author_local, guard, 40) if author_local else ""
        base = f"{label} ({ext})" if ext else label
        return f"{base} — {author_clean}" if author_clean else base

    @staticmethod
    def _learned_fields(template: Mapping[str, Any], guard: Any, limit: int = 25) -> list[str]:
        from .feedback import clean
        seen: set[str] = set()
        out: list[str] = []
        for unit in template.get("units") or ():
            if not isinstance(unit, Mapping) or unit.get("role") == "fixed":
                continue
            raw = str(unit.get("label") or "").strip()
            if not raw:
                continue
            cleaned = clean(raw, guard, 120)
            key = cleaned.lower()
            if cleaned and key not in seen:
                seen.add(key)
                out.append(cleaned)
                if len(out) >= limit:
                    break
        return out

    def _learned_templates_list(self, reader: Any, *, doc_type: Optional[str],
                                query: Optional[str]
                                ) -> tuple[Optional[list[dict[str, Any]]], Optional[str], bool]:
        from operating import doc_style as ds
        from . import doc_style_api as dsa
        from .feedback import clean
        root, templates, guard, err = self._style_load_for_reader()
        if root is None:
            return [], None, False
        if err is not None:
            return None, err, True
        assert templates is not None
        want_kind: Optional[str] = None
        if doc_type:
            want_kind = doc_type
            try:
                mapped = ds.kind_of(doc_type.replace("_", " "), ds.load_kinds())
                if mapped:
                    want_kind = mapped
            except ds.StyleRefused:
                pass
        me = (dsa._own_address(reader) or "").lower()
        tokens = query.lower().split() if query else []
        candidates: list[tuple[tuple[bool, int, str], Mapping[str, Any]]] = []
        for t in templates:
            if not self._learned_author_ok(t, guard):
                continue
            kind = str(t.get("kind") or "").lower()
            if doc_type and kind not in (doc_type, want_kind):
                continue
            if tokens:
                blocks = sorted({str(u.get("block") or "") for u in t.get("units") or ()
                                 if isinstance(u, Mapping) and u.get("block")})
                fields = self._learned_fields(t, guard, limit=30)
                fixed = [clean(str(u.get("text") or ""), guard, 120)
                         for u in (t.get("units") or ())[:40]
                         if isinstance(u, Mapping) and u.get("role") == "fixed"]
                hay = " ".join([
                    str(t.get("id") or ""), kind, dsa.KIND_WORDS.get(kind, kind.replace("_", " ")),
                    str(t.get("format") or ""), self._learned_name(t, guard),
                    *blocks, *fields, *fixed[:12]]).lower()
                if not all(tok in hay for tok in tokens):
                    continue
            mine = bool(me and str(t.get("author") or "").lower() == me)
            fmt_cand = str(t.get("format") or "").lower().lstrip(".")
            dig_cand = str((t.get("exemplar") or {}).get("digest") or "")
            editable_cand = fmt_cand in ("xlsx", "docx", "pptx") and bool(dig_cand) and (
                root / "exemplars" / dig_cand).is_file()
            support = int(t.get("support") or len(t.get("members") or ()))
            sent = str((t.get("exemplar") or {}).get("sent") or "")
            candidates.append(((editable_cand, mine, support, sent), t))
        candidates.sort(key=lambda item: item[0], reverse=True)
        opened: dict[str, bool] = {}
        out: list[dict[str, Any]] = []
        for (_ed, mine, support, sent), t in candidates:
            if not self._style_usable(reader, t, opened):  # type: ignore[attr-defined]
                continue
            fmt = str(t.get("format") or "").lower().lstrip(".")
            digest = str((t.get("exemplar") or {}).get("digest") or "")
            has_exemplar = bool(digest) and (root / "exemplars" / digest).is_file()
            out.append({
                "source": "learned",
                "template_id": str(t["id"]),
                "name": self._learned_name(t, guard),
                "kind": str(t["kind"]),
                "doc_type": str(t["kind"]),
                "format": f".{fmt}" if fmt else "",
                "has_exemplar": has_exemplar,
                "editable": fmt in ("xlsx", "docx", "pptx") and has_exemplar,
                "mine": mine,
                "documents": support,
                "last_sent": sent[:10] if sent else None,
                "fields": self._learned_fields(t, guard, limit=25),
            })
            if len(out) >= MOST_LISTED:
                break
        return out, None, True

    def _learned_find_visible(self, reader: Any, template_id: str
                              ) -> tuple[Any, Optional[Mapping[str, Any]], Any, Optional[str]]:
        from . import templates as tp
        if not template_id:
            return None, None, None, "Name template_id (from plx.template action list)."
        root, templates, guard, err = self._style_load_for_reader()
        if root is None:
            return None, None, None, tp.REFUSED["unavailable"]
        if err is not None:
            return root, None, guard, err
        assert templates is not None
        found = next((t for t in templates if str(t.get("id") or "") == template_id), None)
        if found is None or not self._learned_author_ok(found, guard) \
                or not self._style_usable(reader, found):  # type: ignore[attr-defined]
            return root, None, guard, tp.REFUSED["not_found"]
        return root, found, guard, None

    def _learned_template_get(self, reader: Any, template_id: str) -> dict[str, Any]:
        from .feedback import clean
        root, found, guard, err = self._learned_find_visible(reader, template_id)
        if err is not None or found is None:
            return {"refused": err or "Not found."}
        fmt = str(found.get("format") or "").lower().lstrip(".")
        digest = str((found.get("exemplar") or {}).get("digest") or "")
        has_exemplar = bool(digest) and (root / "exemplars" / digest).is_file()
        editable = fmt in ("xlsx", "docx", "pptx") and has_exemplar
        sent = str((found.get("exemplar") or {}).get("sent") or "")
        sections: list[str] = []
        seen_sec: set[str] = set()
        slots: list[dict[str, Any]] = []
        fixed_sections: list[str] = []
        seen_fixed: set[str] = set()
        for unit in found.get("units") or ():
            if not isinstance(unit, Mapping):
                continue
            block = str(unit.get("block") or "").strip()
            if block and block not in seen_sec:
                seen_sec.add(block)
                sections.append(clean(block, guard, 120))
            if unit.get("role") == "fixed":
                txt = clean(str(unit.get("text") or ""), guard, 200)
                if txt and txt.lower() not in seen_fixed and len(fixed_sections) < 20:
                    seen_fixed.add(txt.lower())
                    fixed_sections.append(txt)
            elif len(slots) < 60:
                entry: dict[str, Any] = {
                    "uid": str(unit.get("uid") or ""),
                    "role": str(unit.get("role") or ""),
                    "label": clean(str(unit.get("label") or ""), guard, 120),
                }
                if block:
                    entry["block"] = clean(block, guard, 120)
                if unit.get("types"):
                    entry["types"] = list(unit["types"])
                if unit.get("shape"):
                    entry["shape"] = clean(str(unit["shape"]), guard, 160)
                slots.append(entry)
        tables: list[dict[str, Any]] = []
        for tbl in (found.get("tables") or ())[:12]:
            if not isinstance(tbl, Mapping):
                continue
            headers = [clean(str(c.get("header") or ""), guard, 80)
                       for c in (tbl.get("columns") or ()) if isinstance(c, Mapping)]
            tables.append({
                "block": clean(str(tbl.get("block") or ""), guard, 120),
                "headers": [h for h in headers if h],
                "tiers": tbl.get("tiers") or {},
            })
        next_hint = (
            "Call plx.template with action 'clone' and this template_id to copy the real "
            f".{fmt} exemplar into your file: store, then inspect with plx.read_document "
            "and fill cells/fields using plx.edit_document while preserving all formatting "
            "and formulas."
        ) if editable else (
            "This template's exemplar cannot be edited in place with plx.edit_document; "
            "choose an editable .xlsx/.docx/.pptx template or build a document with "
            "plx.make_document following these sections and conventions."
        )
        return {
            "source": "learned",
            "template_id": str(found["id"]),
            "name": self._learned_name(found, guard),
            "kind": str(found["kind"]),
            "doc_type": str(found["kind"]),
            "format": f".{fmt}" if fmt else "",
            "has_exemplar": has_exemplar,
            "editable": editable,
            "documents": int(found.get("support") or len(found.get("members") or ())),
            "last_sent": sent[:10] if sent else None,
            "sheets_or_sections": sections[:30],
            "tables": tables,
            "fields": self._learned_fields(found, guard, limit=40),
            "slots": slots,
            "fixed_sections": fixed_sections,
            "conventions": dict(found.get("conventions") or {}),
            "next": next_hint,
        }

    def _learned_template_clone(self, reader: Any, template_id: str, *,
                                custom_name: Optional[str] = None) -> dict[str, Any]:
        import hashlib
        from operating import doc_edit
        from operating import instruct_files as files
        from . import doc_style_api as dsa
        from .feedback import _ADDRESS
        uploads_fn = getattr(self, "_uploads", None)
        if not callable(uploads_fn):
            return {"refused": "File storage is not configured on this server."}
        root, found, guard, err = self._learned_find_visible(reader, template_id)
        if err is not None or found is None:
            return {"refused": err or "Not found."}
        fmt = str(found.get("format") or "").lower().lstrip(".")
        if fmt not in ("xlsx", "docx", "pptx"):
            return {"refused": (
                f"This learned template's exemplar is a .{fmt or 'unknown'} file, which "
                "cannot be edited in place with plx.edit_document; pick an .xlsx, .docx, "
                "or .pptx template or use plx.make_document.")}
        digest = str((found.get("exemplar") or {}).get("digest") or "")
        if not digest or "/" in digest or "\\" in digest or ".." in digest:
            return {"refused": dsa.STYLE_REFUSED["exemplar_missing"]}
        try:
            data = (root / "exemplars" / digest).read_bytes()
        except OSError:
            return {"refused": dsa.STYLE_REFUSED["exemplar_missing"]}
        if hashlib.sha256(data).hexdigest() != digest:
            return {"refused": dsa.STYLE_REFUSED["exemplar_changed"]}
        kind = str(found.get("kind") or "document")
        kind_label = dsa.KIND_WORDS.get(kind, kind.replace("_", " "))
        out_name = files.file_name(custom_name or f"{kind_label[:1].upper()}{kind_label[1:]} template",
                                   fmt)
        try:
            text = doc_edit.text_of(out_name, data)
        except doc_edit.Refused:
            return {"refused": dsa.STYLE_REFUSED["unreadable"]}
        people = sorted({a.lower() for a in _ADDRESS.findall(text)})
        row = uploads_fn().prepare(
            reader.key, name=out_name, kind=fmt, data=data, target=None, people=people)
        file_id = str(row["file_id"])
        return {
            "file_id": file_id,
            "citation": f"file:{file_id}",
            "name": str(row["name"]),
            "format": f".{fmt}",
            "kind": fmt,
            "size": int(row["size"]),
            "download_url": f"/api/instruct/files/{file_id}",
            "template_id": str(found["id"]),
            "next": (
                "Use plx.edit_document with this file: citation to fill cells/fields "
                "while preserving all formatting and formulas."
            ),
        }

    # -- repo templates (operating.repo_templates) --------------------------------------

    @staticmethod
    def _strip_repo_prefix(template_id: str) -> str:
        tid = str(template_id or "").strip()
        return tid[len("repo:"):].strip() if tid.startswith("repo:") else tid

    def _repo_templates_dir(self) -> Any:
        fn = getattr(self, "repo_templates_dir", None)
        return fn() if callable(fn) else None

    def _is_repo_template_id(self, template_id: str) -> bool:
        from operating import repo_templates as rt
        key = self._strip_repo_prefix(template_id)
        if not key:
            return False
        try:
            rt.get_repo_template(key, templates_dir=self._repo_templates_dir())
            return True
        except rt.TemplateNotFoundError:
            return False

    def _repo_templates_list(
        self, *, doc_type: Optional[str], query: Optional[str],
    ) -> tuple[list[dict[str, Any]], Optional[str]]:
        from operating import repo_templates as rt
        rows = rt.list_repo_templates(
            doc_type=doc_type or None,
            query=query or None,
            templates_dir=self._repo_templates_dir(),
        )
        out: list[dict[str, Any]] = []
        for r in rows:
            fmt = str(r.get("output_format") or "").lower()
            ext = ".md" if fmt == "markdown" else (f".{fmt}" if fmt else "")
            out.append({
                "source": "repo",
                "template_id": f"repo:{r['template_id']}",
                "repo_id": r["template_id"],
                "name": r["title"],
                "title": r["title"],
                "doc_type": r["doc_type"],
                "kind": r["doc_type"],
                "format": ext,
                "output_format": fmt,
                "version": r["version"],
                "description": r["description"],
                "tags": list(r.get("tags") or []),
                "renderable": True,
            })
        return out, None

    def _repo_template_get(self, template_id: str) -> dict[str, Any]:
        from operating import repo_templates as rt
        from . import templates as tp
        repo_id = self._strip_repo_prefix(template_id)
        try:
            tpl = rt.get_repo_template(repo_id, templates_dir=self._repo_templates_dir())
        except rt.TemplateNotFoundError:
            return {"refused": tp.REFUSED["not_found"]}
        fmt = str(tpl.get("output_format") or "").lower()
        ext = ".md" if fmt == "markdown" else (f".{fmt}" if fmt else "")
        out: dict[str, Any] = {
            "source": "repo",
            "template_id": f"repo:{tpl['template_id']}",
            "repo_id": tpl["template_id"],
            "name": tpl["title"],
            "title": tpl["title"],
            "version": tpl["version"],
            "doc_type": tpl["doc_type"],
            "kind": tpl["doc_type"],
            "output_format": fmt,
            "format": ext,
            "description": tpl["description"],
            "tags": list(tpl.get("tags") or []),
            "renderable": True,
        }
        if fmt == "xlsx":
            spec = tpl.get("spec") or {}
            out["required_fields"] = list(spec.get("required_fields") or [])
            out["currency_policy"] = dict(spec.get("currency_policy") or {})
            out["tabs"] = list(spec.get("tabs") or [])
            out["standard_terms"] = list(spec.get("standard_terms") or [])
            for extra in ("default_tier_breaks", "default_margin_targets_pct",
                          "default_units_per_case", "default_cases_per_pallet"):
                if extra in spec:
                    out[extra] = spec[extra]
            out["next"] = (
                "Call plx.template with action 'render', this template_id, and data "
                "(including attributed fx_rate, fx_source, fx_date, and quote/cost fields) "
                "to render a formatted multi-tab live-formula .xlsx workbook into your file: store."
            )
        else:
            out["body"] = str(tpl.get("body") or "")
            out["placeholders"] = list(tpl.get("placeholders") or [])
            out["next"] = (
                "Call plx.template with action 'render', this template_id, and data "
                "(mapping placeholder names to values) to render this Markdown draft."
            )
        return out

    @staticmethod
    def _clean_repo_data(value: Any) -> Any:
        from operating.card_text import mask_served
        from operating.doc_render import without_doubt_marks
        if isinstance(value, Mapping):
            return {str(k): AssistantToolsMixin._clean_repo_data(v) for k, v in value.items()}
        if isinstance(value, list):
            return [AssistantToolsMixin._clean_repo_data(item) for item in value]
        if isinstance(value, str):
            return mask_served(without_doubt_marks(value))
        return value

    def _repo_template_render(
        self, reader: Any, template_id: str, raw_data: Any, *,
        custom_name: Optional[str] = None,
    ) -> dict[str, Any]:
        from operating import doc_edit
        from operating import instruct_files as files
        from operating import repo_templates as rt
        from . import templates as tp
        from .feedback import _ADDRESS
        if not template_id:
            return {"refused": "Name template_id (from plx.template action list)."}
        repo_id = self._strip_repo_prefix(template_id)
        try:
            tpl = rt.get_repo_template(repo_id, templates_dir=self._repo_templates_dir())
        except rt.TemplateNotFoundError:
            return {"refused": tp.REFUSED["not_found"]}
        if raw_data is None:
            data: Mapping[str, Any] = {}
        elif isinstance(raw_data, Mapping):
            data = self._clean_repo_data(raw_data)
        else:
            return {"refused": "data must be an object mapping template fields to values."}
        clean_name = str(self._clean_repo_data(custom_name)).strip() if custom_name else None

        fmt = str(tpl.get("output_format") or "").lower()
        if fmt == "markdown":
            try:
                rendered = rt.render_markdown_template(
                    repo_id, data, templates_dir=self._repo_templates_dir(),
                )
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                return {"refused": str(exc)}
            return {
                "source": "repo",
                "template_id": f"repo:{repo_id}",
                "name": clean_name or tpl["title"],
                "format": ".md",
                "output_format": "markdown",
                "text": rendered,
            }

        if fmt != "xlsx":
            return {"refused": f"Unsupported repo template output format: {fmt!r}."}
        uploads_fn = getattr(self, "_uploads", None)
        if not callable(uploads_fn):
            return {"refused": "File storage is not configured on this server."}
        try:
            xlsx_bytes = rt.render_quote_workbook_bytes(
                repo_id, data, templates_dir=self._repo_templates_dir(),
            )
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            return {"refused": str(exc)}
        out_name = files.file_name(clean_name or tpl["title"], "xlsx")
        try:
            text = doc_edit.text_of(out_name, xlsx_bytes)
        except doc_edit.Refused:
            return {"refused": "Rendered workbook could not be verified."}
        people = sorted({a.lower() for a in _ADDRESS.findall(text)})
        row = uploads_fn().prepare(
            reader.key, name=out_name, kind="xlsx", data=xlsx_bytes, target=None, people=people,
        )
        file_id = str(row["file_id"])
        spec = tpl.get("spec") or {}
        return {
            "source": "repo",
            "file_id": file_id,
            "citation": f"file:{file_id}",
            "name": str(row["name"]),
            "format": ".xlsx",
            "kind": "xlsx",
            "size": int(row["size"]),
            "download_url": f"/api/instruct/files/{file_id}",
            "template_id": f"repo:{repo_id}",
            "tabs": [str(t.get("name") or "") for t in (spec.get("tabs") or ()) if isinstance(t, Mapping)],
            "next": (
                "Workbook rendered for the person only (shown under your answer to download). "
                "To refine cells or add tabs, call plx.edit_document with this file: citation; "
                "to email or save to SharePoint, pass file_id to plx.prepare_write."
            ),
        }

    # -- plx.make_document --------------------------------------------------------------

    def _document_call(self, reader: Any, args: Mapping[str, Any]) -> Any:
        from .errors import UserFacing
        guard = self._instruct_guard()  # type: ignore[attr-defined]
        if guard is None:
            return {"refused": "This is paused right now; nothing was made. Try again in a few "
                    "minutes."}
        kind = args.get("kind") if isinstance(args.get("kind"), str) \
            and args.get("kind") in KINDS else "docx"
        # the file's text and name are words: an object or list sent for either (a slide
        # outline as JSON) would be written into the file as its Python form, so it is
        # refused with what to send instead, never made
        for key in ("content", "name"):
            if args.get(key) is not None and not isinstance(args.get(key), str):
                return {"refused": f"{key} is text (the document's Markdown: a heading per "
                        "slide or section, its bullets and [table N]/[chart N] lines), not "
                        f"a {type(args.get(key)).__name__}: send it again as text."}
        for n, c in enumerate(args.get("citations") if isinstance(args.get("citations"), list)
                              else (), 1):
            bad = [k for k in ("label", "title", "sql", "as_of") if isinstance(c, Mapping)
                   and c.get(k) is not None and not isinstance(c.get(k), str)]
            if bad:
                return {"refused": f"Citation {n}: {', '.join(bad)} must be text: send it "
                        "again with each as text."}
        layout = args.get("layout_from")
        if layout is not None and (not isinstance(layout, str) or not layout.strip()):
            return {"refused": "layout_from is house or a document's handle (file:<id>, "
                    "sharepoint://..., a mail attachment's graph-mail://...#attachment=...)."}
        if args.get("remember") is not None and (
                args.get("remember") not in ("person", "customer") or not layout
                or (args["remember"] == "customer" and not _words(args.get("customer")))):
            return {"refused": "remember is person or customer (customer needs customer: "
                    "who the document is for), given with the layout_from they chose."}
        if layout and not (isinstance(args.get("page"), str) and args["page"].strip()):
            return self._layout_call(reader, args)
        if isinstance(args.get("page"), str) and args.get("page").strip():
            try:
                return self._page_document_call(reader, args, kind, guard)
            except Exception as err:  # noqa: BLE001 - said to the model and logged, never silent
                import logging
                logging.getLogger("operator_api.assistant_tools").exception(
                    "designed page failed")
                return {"refused": f"The page could not be made here ({type(err).__name__}); "
                        "this is the host's fault, not your page's: say so in the answer "
                        "and nothing was made.", "status": "failed"}
        if args.get("layout") is not None:
            return {"refused": "layout is not taken: design the page yourself and give it "
                    "as page (HTML and CSS, figures as references)."}
        if kind in ("docx", "pdf", "pptx") and str(args.get("content") or "").strip() \
                and ask_refs_session(args):
            # owner 12-05: a document a person reads is designed by you, never our template
            return {"refused": "A document a person reads (a report, quote, letter, memo or "
                    "deck) is a page you design: give page (and slides for a deck) "
                    "instead of content. Only a data file (xlsx, csv) is made from content."}
        if kind == "csv" and args.get("charts"):
            return {"refused": "A CSV file holds rows only, never a chart: make an xlsx "
                    "(Excel) for the chart, or the CSV without it."}
        from operating import instruct_files as files
        placed = files.Placement()   # what the file holds, as its builder made it
        try:
            charts = self._document_charts(reader, args.get("charts"))
            tables, held = self._document_tables(reader, args.get("tables"), kind)
            raw_cites = args.get("citations") if isinstance(args.get("citations"), list) else []
            raw_sheets = args.get("sheets") if kind in ("xlsx", "pptx") \
                and isinstance(args.get("sheets"), list) else []
            raw_figures = [f for f in args.get("figures") or () if isinstance(f, Mapping)] \
                if isinstance(args.get("figures"), list) else []
            doc = self._prepare_document(  # type: ignore[attr-defined]
                reader, {"kind": kind, "content": str(args.get("content") or ""),
                         "name": _words(args.get("name")) or "Document"}, [], guard,
                charts=charts, tables=tables, citations=raw_cites, sheets=raw_sheets,
                figures=raw_figures,
                summary=[x for x in args.get("summary") or () if isinstance(x, str)]
                if isinstance(args.get("summary"), list) else [],
                next_steps=[x for x in args.get("next_steps") or () if isinstance(x, str)]
                if isinstance(args.get("next_steps"), list) else [], placed=placed)
        except UserFacing as refused:
            return {"refused": refused.message}
        file_id = doc.download_url.rsplit("/", 1)[-1]
        out = {"file_id": file_id, "name": doc.name, "kind": doc.kind, "size": doc.size,
               "download_url": doc.download_url,
               "note": "Made and kept for them only. The app shows the file and its "
                       "download link under your answer: say what it holds, never its file "
                       "name or link."}
        out["made"] = placed.made()
        out["note"] += " " + file_measure.note()
        if held:
            out["tables"] = held
        return out


    def _layout_call(self, reader: Any, args: Mapping[str, Any]) -> Any:
        """``layout_from`` without a page: the layout the page is to follow
        (``doc_layout``): the house layout of the purpose with the letterhead, the logo kept
        and the person's remembered choices, or a document's layout read through its door."""
        from operator_api import company_logo, doc_layout, report_page as rp
        state = getattr(self, "state_dir", None)
        purpose = str(args.get("purpose") or "report").lower()
        handle = str(args["layout_from"]).strip()
        if handle == doc_layout.HOUSE:
            best = doc_layout.house(state, purpose)
            logo = company_logo.load(state)
            mine = doc_layout.remembered(getattr(self, "memory", None), reader, purpose,
                                         _words(args.get("customer")))
            return {
                "layout_from": doc_layout.HOUSE, "purpose": purpose,
                "rows": doc_layout.rows(best.get("units") or ()) if best else [],
                "letterhead": rp.letterhead_lines(state),
                "logo": ({"kept": True, "from": (logo["source"] or {}).get("path")}
                         if logo else {"kept": False}),
                "remembered": mine if mine else (
                    "none kept" if mine is not None else "their memory can't be read right "
                    "now: say so if you ask them"),
                "note": ("The company's own layout of a " + purpose + ", from the newest one "
                         "it sent three or more times: follow it and call again with "
                         "layout_from house and the page." if best else
                         "No " + purpose + " layout the company sent repeatedly is on "
                         "record: design it as a careful company document.")
                + " remembered: what the person chose before (for this customer first)."}
        try:
            got = doc_layout.reference(self, reader, handle)
        except doc_layout.Unopened as why:
            return why.result
        # its values and its file name (which may name its own customer) stay here
        got.pop("_guarded", None)
        got.pop("name", None)
        got["note"] = ("Its layout only, never its values. Design the page to match it "
                       "(structure, fixed words, fonts as far as they print here, where the "
                       "logo sits: <div data-plx-letterhead></div> gets the company's) and "
                       "call again with this layout_from and the page.")
        return got

    def _page_document_call(self, reader: Any, args: Mapping[str, Any], kind: str,
                            guard: Any) -> Any:
        """A report page the model designed (``report_page``): checked against the
        allowlist, every figure, table and chart filled from this answer's own results (the
        session's), typed figures refused as an answer's are, printed to A4 and its slides
        to 1280 x 720 without anything running past the page. A page that breaks a rule is
        refused with every problem named (the model fixes them and calls again)."""
        import datetime as _dt
        from operator_api import company_logo, doc_layout, report_files, \
            report_layout as rl, report_page as rp
        from operating import report_pdf
        from operating.doc_house import _clean_words
        from . import ask_refs, doc_tables
        from .errors import UserFacing
        from .feedback import clean
        from .insights import Refused, read_sql
        seen = args.get(ask_refs.SESSION_RESULTS)
        if not isinstance(seen, list):
            return {"refused": "A designed report page is filled from this answer's own "
                    "results; none are here. Make the file with content, tables and charts."}
        if kind == "csv":
            return {"refused": "A page is a report: make it as pptx, pdf, docx or xlsx."}
        slides_raw = args.get("slides") if isinstance(args.get("slides"), str) else ""
        purpose = str(args.get("purpose") or "report").lower()
        if not slides_raw.strip() and kind == "pptx":
            return {"refused": "A PowerPoint file is a deck: give slides too, the same page "
                    "language with one <section data-plx-slide> per slide (1280 x 720 px), "
                    "designed as slides; or make the page as pdf or docx."}
        name = _words(args.get("name")) or "Report"
        layout = str(args.get("layout_from") or "").strip()
        ref_name = "the company's house layout"

        def read_all(statement: str) -> Mapping[str, Any]:
            try:
                return doc_tables.read_all(lambda q: read_sql(self, reader, q), statement)
            except doc_tables.TableRefused as why:
                raise rl.LayoutRefused([f"its rows can't be read whole: {why}"]) from None
            except Refused as why:
                raise rl.LayoutRefused([f"its rows can't be read: {why.message}"]) from None

        def cleaned(text: str) -> str:
            return clean(_clean_words(text), guard, max(len(text), 1)) or ""
        today = _dt.datetime.now(ask_refs.TZ).date()
        typed = rp.typed_check(seen, today)
        found = ask_refs.results(seen)
        problems: list[str] = []
        keep_dir = os.environ.get("PLX_REPORT_KEEP_CALLS")
        if keep_dir:   # a developer's own replay of page calls (off unless set; private dir)
            import hashlib
            body = json.dumps({"args": {k: v for k, v in args.items()
                                        if k != ask_refs.SESSION_RESULTS},
                               "seen": seen, "kind": kind}, default=str)
            path = os.path.join(keep_dir, hashlib.sha256(body.encode()).hexdigest()[:16] + ".json")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(body)
        try:
            sources = rl.sources_from_events(seen, read_all)
            root, out = rp.fill(args["page"], sources, found=found, clean=cleaned, today=today,
                                typed=typed,
                                letterhead=rp.letterhead_lines(getattr(self, "state_dir", None)),
                                logo=company_logo.load(getattr(self, "state_dir", None)),
                                internal=purpose not in ("quote", "letter"),
                                dated=purpose in ("quote", "letter"))
            problems += out.problems
            if layout != doc_layout.HOUSE and layout:
                # a page made after another document: none of that document's own values
                # typed on it (read again now, through its door, as on every call)
                try:
                    ref = doc_layout.reference(self, reader, layout)
                    guarded, ref_name = ref["_guarded"], str(ref.get("name") or layout)
                except doc_layout.Unopened as why:
                    return {"refused": "The layout_from document can't be read now ("
                            + str(why) + "): nothing was made."}
                problems += doc_layout.copied(args["page"] + slides_raw, guarded, seen)
            slides_root = None
            if slides_raw.strip():
                styles = "".join(re.findall(r"<style[^>]*>.*?</style>", args["page"], re.S | re.I))
                slides_root, s_out = rp.fill(styles + slides_raw, sources, found=found,
                                             clean=cleaned, today=today,
                                             typed=typed, extras=False)
                problems += [f"slides: {p}" for p in s_out.problems]
                if not rp.slides(slides_root):
                    problems.append("slides: no <section data-plx-slide>")
        except rl.LayoutRefused as why:
            problems += why.problems
            root = slides_root = None  # type: ignore[assignment]
        kept = None
        if not problems and root is not None:
            kept = rp.kept(root, out, slides_root, sources, cleaned(name))
            # the page as written (its references, never values): drawn again from fresh
            # results when the report is made again
            kept["written"] = {"page": args["page"], "slides": slides_raw}
            if report_pdf._weasy() is not None:
                problems += [f"in print, {p}" for p in report_pdf.overflow(
                    rp.concrete(kept["page"]))]
                if kept.get("deck"):
                    problems += [f"slides, {p}" for p in report_pdf.overflow(
                        kept["deck"]["doc"], height=True)]
        if problems:
            import logging
            logging.getLogger("operator_api.assistant_tools").warning(
                "designed page refused (%d problems): %s", len(problems),
                "; ".join(problems[:12])[:2000])
            return {"refused": f"The page can't be made ({len(problems)} problems): "
                    + "; ".join(problems) + " Fix each and call again."}
        try:
            from . import report_pages
            doc = report_pages.prepare(self, reader, {"kind": kind, "content": "", "name": name},
                                       guard, kept)
        except UserFacing as refused:
            return {"refused": refused.message}
        file_id = doc.download_url.rsplit("/", 1)[-1]
        out_d = {"file_id": file_id, "name": doc.name, "kind": doc.kind, "size": doc.size,
                 "download_url": doc.download_url, "report": True,
                 "note": "Made and kept for them only, with its report page. The app shows "
                         "the file and its report under your answer: say what it holds, "
                         "never its file name or link."}
        if doc.kind != kind:
            out_d["made_as"] = (f"The {kind} could not be made on this server, so it was made "
                                f"as {doc.kind}: say so.")
        if args.get("remember") and layout:
            customer = _words(args.get("customer")) if args["remember"] == "customer" else ""
            kept_id = doc_layout.remember(
                getattr(self, "memory", None), reader, purpose=purpose, customer=customer,
                handle=layout, name=ref_name)
            out_d["remembered"] = (
                f"Kept: their {purpose}s" + (f" for {customer}" if customer else "")
                + " follow this layout from now on." if kept_id else
                "Not kept: their memory could not keep this choice here; say so.")
        return out_d

    def _document_tables(self, reader: Any, raw: Any, kind: str
                         ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """The tables a document asks for, each every row of its statement read again now
        as ``reader`` (``doc_tables.read_all`` over ``insights.read_sql``: their door), and
        what each holds (rows, columns, order) for the answer. One that cannot be read
        whole refuses the document with why: never a file with part of the rows."""
        from operating import instruct_files as files
        from . import doc_tables
        from .errors import UserFacing
        from .insights import Refused, read_sql
        if raw is None:
            return [], []
        if not isinstance(raw, list):
            raise UserFacing("table", "tables is a list of statements.", 422)
        tables, held = [], []
        for n, item in enumerate(raw, 1):
            sql = item.get("sql") if isinstance(item, Mapping) else None
            if not isinstance(sql, str) or not sql.strip() or set(item) - {"sql", "title"} \
                    or not isinstance(item.get("title") or "", str):
                raise UserFacing("table", f"Table {n} is not a table of a statement "
                                 "(sql, title).", 422)
            try:
                got = doc_tables.read_all(lambda q: read_sql(self, reader, q), sql)
            except doc_tables.TableRefused as why:
                raise UserFacing("table", f"Table {n} is not made: {why}", 422) from None
            except Refused as why:
                raise UserFacing("table", f"Table {n} can't be read: {why.message}", 422) from None
            t = files.table(item.get("title"), got["columns"], got["rows"],
                            sql=sql, as_of=got.get("as_of"),
                            profile=got.get("profile") if isinstance(got.get("profile"),
                                                                     Mapping) else None,
                            partial=bool(got.get("partial")))
            tables.append(t)
            held.append({"table": n, "rows": len(got["rows"]), "columns": got["columns"],
                         "ordered": got["ordered"]} | ({"partial": "some cells are values "
                                                       "this person may not read: blank"}
                                                      if got["partial"] else {})
                        | ({"cells_cut": f"{got['cells_cut']} long text cells are cut at "
                                         "400 characters in the file"}
                           if got.get("cells_cut") else {}))
        return tables, held


    def _document_charts(self, reader: Any, raw: Any) -> list[dict[str, Any]]:
        """The charts a document asks for, each drawn from the rows of its statement read
        again now as ``reader`` (their door; ``insights.read_sql``), never from numbers the
        model wrote. One that cannot be read or drawn refuses the document with why."""
        from . import charts as ch
        from .errors import UserFacing
        from .insights import read_sql
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise UserFacing("chart", "charts is a list of charts.", 422)
        out = []
        for n, item in enumerate(raw, 1):
            spec = ch.parse(item)
            sql = item.get("sql") if isinstance(item, Mapping) else None
            if spec is None or not isinstance(sql, str) or not sql.strip():
                raise UserFacing("chart", f"Chart {n} is not a chart of a statement.", 422)
            got = read_sql(self, reader, sql)
            rows = [r.get("cells", []) for r in got.get("rows") or () if isinstance(r, Mapping)]
            try:
                out.append(ch.build(spec, got["columns"], rows, title=str(
                    item.get("title") or ""), as_of=got.get("as_of"), sql=sql,
                    truncated=bool(got.get("truncated"))))
            except ch.NotDrawn as why:
                raise UserFacing("chart", f"Chart {n} can't be drawn: {why}", 422) from None
        return out


def _bare(value: Any) -> Any:
    """A string the output firewall wrapped (``injection_guard``: an ``untrusted_text``
    envelope) as its text; any other value as it is."""
    from operating.injection_guard import is_envelope
    return value["untrusted_text"] if is_envelope(value) else value


def documents(events: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The files the session made (``plx.make_document`` results, and the edited copy a
    ``plx.edit_document`` kept, in order, each once): name, kind, size and download link,
    for the answer to show. A copy edited again (``edited_from`` names it) gives its place
    to the newer copy: the person gets the file with every change, once; so does a file
    made again under the same name and kind (the session's revision of it)."""
    from .simple_ask import _parsed
    out: list[dict[str, Any]] = []
    built: set[str] = set()   # the download links plx.build_file kept
    for event in events:
        name = str(event.get("name") or "").split("__")[-1].replace(".", "_")
        if event.get("type") != "tool_call" or event.get("is_error") \
                or name not in (DOCUMENT.replace(".", "_"), EDITED.replace(".", "_"),
                                TEMPLATE.replace(".", "_"), "plx_quote", "plx_build_file",
                                "plx_shell"):
            continue
        result = _parsed(event.get("result"))
        # the files a program made and the person keeps; the files the workspace gave them
        # (``plx-give``: a plx.shell command's ``kept``, the same keeping)
        if name in ("plx_build_file", "plx_shell"):
            for item in (result.get("kept") or () if isinstance(result, Mapping) else ()):
                if not isinstance(item, Mapping):
                    continue
                # a host tool's strings reach the run as the firewall's envelopes (the
                # workspace's result): the app's own words, read back bare
                item = {k: _bare(v) for k, v in item.items()}
                url = item.get("download_url")
                if isinstance(url, str) and url.startswith("/api/instruct/files/f_"):
                    # a new version (of a file given, or built again under its name) takes
                    # the older one's place; the older file itself is kept
                    older = str(item.get("version_of") or "")
                    older = f"/api/instruct/files/{older[len('file:'):]}" \
                        if older.startswith("file:f_") else None
                    shown = str(item.get("name") or "File")[:200]
                    out = [d for d in out if d["download_url"] not in (url, older)
                           and not (d["name"] == shown and d["download_url"] in built)]
                    built.add(url)
                    out.append({"name": shown,
                                "kind": str(item.get("kind") or "bin")[:12],
                                "size": int(item.get("size") or 0), "download_url": url,
                                "changes": [],
                                **({"artifact_url": item["artifact_url"]}
                                   if item.get("artifact_url") else {})})
            continue
        if name == "plx_quote":   # a finished quote's customer document (``quote_api``)
            result = result.get("document") if isinstance(result, Mapping) else None
        changes: list[dict[str, str]] = []
        if name == EDITED.replace(".", "_"):
            source = result.get("edited_from") if isinstance(result, Mapping) else None
            changes = _changes(result.get("diff") if isinstance(result, Mapping) else None)
            result = result.get("edited_copy") if isinstance(result, Mapping) else None
            if isinstance(source, str) and source.startswith("file:f_") \
                    and isinstance(result, Mapping):
                older = f"/api/instruct/files/{source[len('file:'):]}"
                # the copy edited again: its changes come first in the newer copy's
                changes = [c for d in out if d["download_url"] == older
                           for c in d["changes"]] + changes
                out = [d for d in out if d["download_url"] != older]
        url = result.get("download_url") if isinstance(result, Mapping) else None
        if not isinstance(url, str) or not url.startswith("/api/instruct/files/f_") \
                or any(d["download_url"] == url for d in out):
            continue
        shown = str(result.get("name") or "Document")[:200]
        kind = result.get("kind") if result.get("kind") in (*KINDS, "txt", "md") else "docx"
        if name == DOCUMENT.replace(".", "_"):
            # a file made again under the same name and kind is the session's revision of
            # it: the newer copy takes the older one's place (the person gets it once)
            out = [d for d in out if (d["name"], d["kind"]) != (shown, kind)]
        out.append({"name": shown, "kind": kind,
                    "size": int(result.get("size") or 0), "download_url": url,
                    "changes": changes[:MOST_CHANGES]})
    return out


MOST_CHANGES = 60


def _changes(diff: Any) -> list[dict[str, str]]:
    """An edit's diff (``doc_edit``: field, before, after) as the answer shows it."""
    if not isinstance(diff, list):
        return []
    def text(v: Any) -> str:
        return "" if v is None else str(v)[:600]
    return [{"field": text(d.get("field"))[:120] or "change", "before": text(d.get("before")),
             "after": text(d.get("after"))} for d in diff if isinstance(d, Mapping)]
