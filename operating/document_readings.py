"""One model reading per captured document: what it IS, who issued it and to whom, read from
the document's own text and its carrier (code audit B 12-08, findings 2 and 10).

Why: the projection types a document by the title words of its class
(``ontology/document_fields.py``), and only the customer-PO class asks who issued it, so
PLX's own sales invoices and order confirmations were held as a supplier's
(``SupplierInvoice`` / ``SupplierConfirmation``) and linked to PLX's own sales orders. What a document is, who issued it and who it is to, is decided by a
model reading it, from evidence; fixed rules only for permissions, safety and plumbing.

A reading (one row of ``ontology.document_readings`` per document, ``doc_key``: the content
digest of its evidence handle, plus the member path for a member of a container, one SQL
expression :func:`key_sql`) holds:

* ``kind``: what the document is, in the model's own words;
* ``record_type``: the document type of the profile file (``document_fields.json``
  ``profiles``: each type with its own description, the one vocabulary) the model maps it
  to, or ``none`` when no type's description fits. The model maps; no word list does;
* ``issuer`` / ``recipient`` (``name``, ``side``: own, outside or unknown) and ``parties``
  (``name``, ``role``, ``side``), each with the words (``quote``) that show it;
* ``about``: the records the document is about as it names them (a product, an order, a
  batch, a formula: ``what``, ``name``, ``quote``), so a formula sheet's product is the
  sheet's own words, never a name-word overlap;
* ``confidence``, ``why`` (the model's one-line reason), ``held_as`` (the types the store
  holds it as when read), ``route`` (``local``: a Spark's open model; ``escalated``: Claude).

FAIL CLOSED, TYPED (never silent): a reading is ``ok`` only when its answer has the shape,
names a listed type or ``none``, and every quote stands word for word (case and spacing
folded) in what the model was shown; otherwise the local reading is escalated, and a
reading Claude cannot give either is stored ``failed`` with its reason (never applied: the
store's type stays, and the counts say how many). A document whose text exceeds the local
model's window goes to Claude whole (``over_local_window``), never cut.

WHAT REACHES A MODEL (``gather``; fail closed): a document is read only when every object
holding it sits on a carrier (its mail message, its SharePoint file) that passes the
reader-independent half of the comms door (``assist_readings._rule``: ``ai_ok``, not
excluded, the people exclusion decided and clear), and only unmarked text
(``assist_readings.message_texts``: a marked field is ``marked``, never sent); card numbers
and credential-shaped values are masked (``card_text.mask_served``). Other documents get no
row and are counted (``withheld`` by reason).

Where it runs (no box egress, owner 12-05): ``export`` runs on a Spark against its own
standby (the text is already there through replication: nothing leaves the box), reads with
the Spark's vLLM server (``--local-url``, OpenAI-compatible, on the Spark itself) and
escalates the uncertain readings (``confidence`` not ``high`` or a failed local reading) to
Claude (``--escalate``, ``claude -p`` on the host's own config). ``load`` puts the JSON lines
in place on the box (Spark to box: AWS ingress, free).

HIDE NOTHING (owner 12-08/12-09): a reading never withholds a document, a link or a value.
``apply`` (box, set-based, one transaction) attaches each reading to every live object
holding its document: one row of ``ontology.document_object_types`` per object (``held_as``:
the type the title rule stored, ``read_as``: the reading's record type, ``doc_key`` naming
the reading, its ``confidence``); ``ontology.document_reading_of`` joins them with the
reading (kind, issuer, recipient, parties, about, why, model) for every reader of the
ontology. Where a reader names one type for a document, the reading's type supersedes the
stored one when the reading ``supersedes`` (``SUPERSEDES``: read ok at high confidence, the
12-08 hand check's line: 46 fixed, 1 harmed of 100 at high; 7 fixed, 4 harmed at medium);
the stored type stays beside it with its origin, never replaced in the store (no objects,
value or link row changes, no digest moves). Every row an apply replaces is kept in
``ontology.document_reading_undo``; ``undo --run`` restores it.

The list of supplier-typed objects PLX itself issued (``ontology.own_issued_documents``, read
by every reader-facing path: ``own_issued.hidden_ids``, the comms views, search, the served
records, the answer cache) is kept by the readings (``_sync_own_list``), not by the retired
Sage record-line rule (``operating.pg.own_issued`` build, 39,934 objects on 12-08, its timer
retired 12-09): an object a high-confidence reading says PLX issued is listed (evidence
``{"rule": "reading", "run": ...}``); a rule row leaves only when a high-confidence reading
says the object IS the supplier type it is held as (the rule was wrong for it); a reading
row leaves when a later reading no longer says PLX issued it. Before 12-15 a read object
left the list whatever the reading said, and no new one was listed, so PLX's own documents
read since 12-10 (and ~30k read before) showed as supplier documents wherever a reader does
not go through ``business_views`` (the one reader that retypes by the reading).

The timer (``plx-document-readings.timer``, ``deploy/spark/document_readings.sh``) reads the
documents no reading covers yet (``--unread``: keys absent from the standby's readings) on
both Sparks (``--shard 0/2`` on s7d3d, ``--shard 1/2`` on sb4ec, each on its own standby:
no box egress but the code push), then loads and applies on the box.

  python3 -m operating.document_readings export --dsn STANDBY --out DIR --local-url URL \\
      --local-model NAME [--escalate haiku|sonnet|off] [--keys FILE] [--share F] [--unread]
  python3 -m operating.document_readings load DIR/readings.jsonl
  python3 -m operating.document_readings apply [--share F] [--dry-run]
  python3 -m operating.document_readings undo --run RUN_ID
  python3 -m operating.document_readings status

Running it live (each check before the next step):

1. Land and deploy (migration 0126 applies with the release).
2. s7d3d, one local server, memory checked first (``free -g`` and ``nvidia-smi``: at least
   25 GB must stay available after it starts; never beside another GPU job)::

     HF_HOME=~/plx-doc-kinds/hf HF_HUB_OFFLINE=1 ~/plx-ocr/vllm/bin/vllm serve \
       cpatonn/Qwen3-30B-A3B-Instruct-2507-AWQ-4bit --host 127.0.0.1 --port 18300 \
       --served-model-name qwen3-30b-a3b --max-model-len 20480 \
       --gpu-memory-utilization 0.19 --max-num-seqs 16 --enable-prefix-caching

   Ready: ``curl -s 127.0.0.1:18300/v1/models``; then ``free -g`` again.
3. Export on that Spark, the supplier and customer documents first, then the rest into the
   same folder (it skips what it holds)::

     deploy/spark/spark_run.sh --host s7d3d --sha <landed sha> --out DIR \
       --env PLX_EXCLUDED_PEOPLE_OIDS --env PLX_EXCLUDED_PEOPLE_CLEAR --state none -- \
       python3 -m operating.document_readings export --dsn postgresql:///plx --out DIR \
       --local-url http://127.0.0.1:18300/v1 --local-model qwen3-30b-a3b --escalate haiku \
       [--types SupplierInvoice,SupplierConfirmation,CustomerPoDocument] [--shard I/N]

   (the two exclusion variables from ``~/.config/plx/proactive.env``). ``counts.json``:
   read, escalated, failed and withheld by reason, Claude dollars.
4. Box: ``python3 -m operating.document_readings load DIR/readings.jsonl``.
5. Box: ``apply --share 0.1 --dry-run`` (rolled back, timed), then ``apply``
   (``undo --run <run>`` takes it back).
6. Live checks: ``status`` (readings by route and type; object types held vs read);
   ``own_issued_listed`` / ``own_issued_retired`` in the apply output, and
   ``SELECT count(*) FROM ontology.own_issued_documents`` at least the high-confidence own
   readings of supplier-typed objects (``status``: ``own_read_unlisted`` is 0).
7. Documents captured later: the timer (above) reads, loads and applies them.

Evidence: isolated-fixture (``operating/tests/test_document_readings.py``) and the measured
before/after on a hand-checked sample of 100 documents (12-08); live-unverified until the
steps above have run.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import functools
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

log = logging.getLogger(__name__)

SCHEMA = "ontology"
TABLE = f"{SCHEMA}.document_readings"
TYPES_TABLE = f"{SCHEMA}.document_object_types"   # object -> held_as / read_as (0126)
VIEW = f"{SCHEMA}.document_reading_of"             # the reading of each object (0126)
UNDO = f"{SCHEMA}.document_reading_undo"
READ_VER = 2              # 2: ``about`` (the records a document names)
NONE = "none"
# When the reading's type supersedes the stored one where a reader names one type: read ok
# at high confidence in both steps (alias ``r``; the 12-08 hand check of 100 documents: at
# high confidence 46 fixed and 1 harmed, at medium 7 fixed and 4 harmed). Both types stay.
SUPERSEDES = "r.status = 'ok' AND r.confidence = 'high'"
# failed readings the timer reads again (the model gave nothing: a timeout, a refused call);
# any other failure (a quote that does not stand, an unknown type) is kept and counted
RETRY = ("no_answer", "map_no_answer", "no_model")
SIDES = ("own", "outside", "unknown")
CONFIDENCE = ("high", "medium", "low")
FEATURE = "document_readings"
PROFILES = Path(__file__).resolve().parents[1] / "ontology" / "schema" / "document_fields.json"
# The local model's window in characters of document text (a 32k-token server with room
# for the instructions and the answer); a longer document goes to Claude whole.
LOCAL_WINDOW_CHARS = 40_000
# Claude's window in characters (200k tokens with room); a longer document is ``failed``
# (``over_window``) and counted: never cut.
CLAUDE_WINDOW_CHARS = 500_000
ANSWER_TOKENS = 1200
LOCAL_SECONDS = 300.0
CLAUDE_SECONDS = 240.0
PAGE = 1000                # documents gathered per round
PARALLEL_LOCAL = 32        # local requests in flight (vLLM batches them)
PARALLEL_CLAUDE = 6       # Claude calls in flight, per pool (escalation, mapping)
MAP_BATCH = 40             # readings mapped to record types in one call (step 2)
QUOTE_MIN_CHARS = 3
NEAR = 3                   # a quote's words must stand within this many times its length
ESCALATE_ENV = "PLX_DOC_READINGS_ESCALATE"
LOCK_WAIT = 300.0          # a hand-run undo waits this long for a running delta cycle
# The timer's apply waits out a whole delta cycle: on 12-18 a burst of 107k Portal records
# made cycles of 62-103 min (they hold the lock throughout), so a 5-minute wait refused at
# every 3-hourly run (00:47 UTC 12-19: unit failed, readings loaded but never attached).
# Under the 3-hour timer slot; a delta stuck longer than this is a failure worth the page.
APPLY_LOCK_WAIT = 7200.0
_HOLD = "SELECT pg_try_advisory_lock(hashtext('ontology_delta'))"
_RELEASE = "SELECT pg_advisory_unlock(hashtext('ontology_delta'))"

Read = Callable[[str, str], Optional[str]]   # (system prompt, user prompt) -> answer text
# what this process's Claude calls cost, as the CLI reports it per call (measured, not a cap)
SPENT: dict[str, float] = {"claude_usd": 0.0, "claude_calls": 0}
_SPENT_LOCK = __import__("threading").Lock()


class Refused(RuntimeError):
    """The apply cannot run as asked: nothing written."""


# --------------------------------------------------------------------------- vocabulary
@functools.lru_cache(maxsize=1)
def _profile_file() -> Mapping[str, Any]:
    return json.loads(PROFILES.read_text(encoding="utf-8"))


def record_types() -> dict[str, str]:
    """Every document type with its own description (the profile file's ``profiles``)."""
    return {p["object_type"]: str(p.get("description") or "")
            for p in _profile_file()["profiles"]}


# Kinds a reader asks the reading for that are no record type of the profile file (no
# projection holds them as objects), each with its own description: the model maps a
# reading to one when it fits (``formula_lines`` reads its sheets as the documents read as
# ``FormulaSheet``, never by a name word).
OTHER_KINDS: dict[str, str] = {
    "FormulaSheet": "A product's formula: the ingredients or raw materials one product is "
                    "made of, with their amounts or shares (a formula sheet, recipe or "
                    "batch formula of a product PLX makes or has made).",
}
# The carriers' own types: a file, an attachment or a member of a container is read too
# (what it is, who issued it); its type names where it came from, so a reading never
# supersedes it: the reading is attached beside it.
FILE_TYPES = ("Attachment", "ContainerMember", "SharePointFile")


def kinds() -> dict[str, str]:
    """The mapping's vocabulary: every record type of the profile file and every other
    kind (``OTHER_KINDS``), each with its own description."""
    return {**record_types(), **OTHER_KINDS}


def read_types() -> tuple[str, ...]:
    """Every object type whose documents are read: the record types, then the carriers."""
    return (*sorted(record_types()), *FILE_TYPES)


def own_names() -> list[str]:
    """How PLX writes itself (the profile file's ``own_parties``): who "we" are."""
    return list(_profile_file()["own_parties"]["names"])


def key_sql(handle: str) -> str:
    """The document key of an evidence handle column, in SQL (the one definition): its
    ``sha256`` digest, plus ``&member=...`` for a member of a container (an attachment
    inside a SharePoint .msg is a document of its own); a handle that names no digest (a
    SharePoint file's version handle) is keyed by the version handle itself (``v:``), so
    one version of one file is one document."""
    return (f"coalesce(substring({handle} from '[#&]sha256=([0-9a-f]{{64}})') || coalesce("
            f"'&' || substring({handle} from '[#&](member=[^&]*)'), ''), "
            f"'v:' || split_part({handle}, '#', 1))")


def share_sql(key: str) -> str:
    """Whether a document key falls in the first share ``%(share)s`` (0..1] of key space."""
    return (f"(('x' || substr(md5({key}), 1, 8))::bit(32)::bigint "
            f"< (%(share)s * 4294967296)::bigint)")


# --------------------------------------------------------------------------- gathering
_OBJECTS_SQL = (
    "SELECT o.object_id, o.object_type, v.l1_handle, {key} AS doc_key "
    "FROM ontology.objects o JOIN ontology.object_versions v ON v.object_id = o.object_id "
    "AND v.superseded_at IS NULL WHERE o.object_type = ANY(%(types)s) "
    "AND o.missing_from_source_since IS NULL")


class Doc:
    """One document: its key, the objects holding it (id, type, handle), what carries it,
    the door's verdict (``None``: may be read; else the reason it is withheld) and its text."""

    def __init__(self, key: str) -> None:
        self.key = key
        self.objects: list[tuple[str, str, str]] = []
        self.carriers: list[dict[str, Any]] = []
        self.withheld: Optional[str] = None
        self.text: Optional[str] = None

    @property
    def held_as(self) -> list[str]:
        return sorted({t for _o, t, _h in self.objects})


def documents(pg: Any, *, types: Optional[Iterable[str]] = None,
              keys: Optional[set[str]] = None, share: Optional[float] = None,
              shard: Optional[tuple[int, int]] = None) -> dict[str, Doc]:
    """Every current object of ``types`` (default: every read type, ``read_types``) grouped
    by its document key (``keys``: only those; ``share``: only keys in that share; ``shard``
    (i, n): only keys whose hash is i modulo n, so n hosts split the documents with no
    overlap and no gap)."""
    sql = _OBJECTS_SQL.format(key=key_sql("v.l1_handle"))
    params: dict[str, Any] = {"types": sorted(types or read_types())}
    if share is not None:
        sql = f"SELECT * FROM ({sql}) d WHERE {share_sql('d.doc_key')}"
        params["share"] = share
    if shard is not None:
        sql = (f"SELECT * FROM ({sql}) s WHERE ('x' || substr(md5(s.doc_key), 1, 8))::bit(32)"
               "::bigint %% %(n)s = %(i)s")
        params.update(i=shard[0], n=shard[1])
    out: dict[str, Doc] = {}
    for object_id, object_type, handle, key in pg.execute(sql, params).fetchall():
        if not key or (keys is not None and key not in keys):
            continue
        out.setdefault(key, Doc(key)).objects.append((object_id, object_type, handle))
    for d in out.values():
        d.objects.sort()
    return out


def _carrier_handle(handle: str) -> str:
    return handle.split("#", 1)[0]


def gather(pg: Any, docs: Sequence[Doc], *, covered: int, ours: Sequence[str]) -> None:
    """Fill each document's carriers, door verdict and text (one statement per carrier
    kind and one for the texts)."""
    from operating.assist_readings import _rule, message_texts
    from operating.crypto.comms import relation
    mail = sorted({_carrier_handle(h) for d in docs for _o, _t, h in d.objects
                   if h.startswith("graph-mail://")})
    files = sorted({_carrier_handle(h) for d in docs for _o, _t, h in d.objects
                    if h.startswith("sharepoint://")})
    from operating.standby_route import survive
    found: dict[str, dict[str, Any]] = {}
    if mail:
        for h, present, sender, to, cc, subject, sent, door in survive(lambda: pg.execute(
                "SELECT w.h, e.handle IS NOT NULL, e.sender, e.to_addresses, e.cc_addresses, "
                f"e.subject, e.sent_at, ({_rule('e')}) FROM unnest(%(h)s::text[]) w(h) "
                f"LEFT JOIN {relation('emails')} e ON e.handle = w.h",
                {"h": mail, "covered": covered}).fetchall(),
                what="document readings: the mail carriers"):
            if not present:
                continue
            found[h] = {"via": "mail", "sender": sender, "to": list(to or ()),
                        "cc": list(cc or ()), "subject": subject,
                        "sent": str(sent or ""), "door": bool(door)}
    if files:
        for h, present, name, path, modified, door in survive(lambda: pg.execute(
                f"SELECT w.h, f.handle IS NOT NULL, f.name, f.path, f.modified_at, "
                f"({_rule('f')}) FROM unnest(%(h)s::text[]) w(h) LEFT JOIN "
                f"{relation('sharepoint_files')} f ON f.handle = w.h",
                {"h": files, "covered": covered}).fetchall(),
                what="document readings: the SharePoint carriers"):
            if not present:
                continue
            found[h] = {"via": "sharepoint", "name": name, "path": path,
                        "sent": str(modified or ""), "door": bool(door)}
    ours_l = {d.lower() for d in ours}
    for d in docs:
        seen: set[str] = set()
        for _o, _t, h in d.objects:
            c = found.get(_carrier_handle(h))
            if c is None:
                d.withheld = d.withheld or "no_carrier"
                continue
            if not c["door"]:
                d.withheld = d.withheld or "door"
            if c["via"] == "mail":
                c = {**c, "sender_side": _side(c["sender"], ours_l),
                     "to_sides": [_side(a, ours_l) for a in c["to"] + c["cc"]]}
            ident = json.dumps({k: v for k, v in c.items() if k != "door"}, sort_keys=True,
                               default=str)
            if ident not in seen:
                seen.add(ident)
                d.carriers.append(c)
        d.carriers.sort(key=lambda c: c.get("sent") or "")
    # every object holding the document is asked for its text (a SharePoint member's
    # object may hold none where its mail copy does); a marked field anywhere withholds it
    wanted = [(h, o) for d in docs if d.withheld is None for o, _t, h in d.objects]
    texts = survive(lambda: message_texts(pg, wanted),
                    what="document readings: the texts") if wanted else {}
    for d in docs:
        if d.withheld is not None:
            continue
        got = [texts.get((h, o), (None, "no_text")) for o, _t, h in d.objects]
        reasons = {why for text, why in got if text is None}
        found = [text for text, _why in got if text is not None]
        if "marked" in reasons:
            d.withheld = "marked"
        elif found:
            d.text = max(found, key=len)
        else:
            d.withheld = "unreadable" if "unreadable" in reasons else "no_text"


def _side(address: Any, ours: set[str]) -> str:
    addr = str(address or "").strip().lower()
    if "@" not in addr:
        return "unknown"
    return "own" if addr.rsplit("@", 1)[1] in ours else "outside"


def _domain(address: Any) -> str:
    addr = str(address or "").strip().lower()
    return addr.rsplit("@", 1)[1] if "@" in addr else "(no address)"


# --------------------------------------------------------------------------- the prompt
def system_prompt(ours: Sequence[str]) -> str:
    """Step 1, the reading: what the document is and who issued it to whom (no type list:
    a model shown one maps by the title it reads, measured 12-08)."""
    return f"""You read one business document that PLX holds (a file attached to mail or \
stored in SharePoint) and say what it is, who issued it and who it is addressed to, from the \
document itself and what carried it.

PLX is the company you read for. It writes its own name as: {", ".join(own_names())}, and \
it also trades through related companies whose documents come from its own mail domains. \
Its mail domains: {", ".join(sorted(ours)) or "(none known)"}.

The issuer is the party whose document it is (its letterhead, its seller or sender block, \
its signature, its own numbering); the recipient is the party it is addressed or billed to \
(bill to, sold to, the buyer, the vendor a purchase order is sent to), not a ship-to \
address the goods go to. The mail that carried it is \
evidence too, but a document can be forwarded: the issuer on the page outweighs the sender \
of the mail. A side is "own" for PLX and its related companies, "outside" for anyone else, \
"unknown" when nothing shows it.

Answer with one JSON object and nothing else:
{{"kind": "<what the document is, in your own words, naming who issued it to whom>", \
"issuer": {{"name": "<as written>", "side": "own|outside|unknown", "quote": "<a short span \
copied exactly from the document or carrier that shows the issuer: a name or one line>"}}, \
"recipient": {{"name": "...", "side": "own|outside|unknown", "quote": "..."}}, \
"parties": [<other parties it names, such as a ship-to or a carrier: {{"name": "...", \
"role": "...", "side": "own|outside|unknown", "quote": "..."}}; [] when none>], \
"about": [<the records it is about, as it names them: a product, an order or invoice \
number, a batch, a formula: {{"what": "<what kind of record, in your words>", "name": "<the \
name or number as written>", "quote": "..."}}; [] when none>], \
"confidence": "high|medium|low", "why": "<at most fifteen words>"}}
Every quote must be copied word for word from what you were shown. Use an empty quote only \
with side "unknown". Confidence is "high" only when the issuer and the recipient are plain."""


def map_prompt() -> str:
    """Step 2, the mapping: the record type a reading describes, from the reading alone."""
    types = "\n".join(f"- {t}: {desc}" for t, desc in sorted(kinds().items()))
    return f"""You map a reading of one business document to PLX's record types. You are \
given what the document is and who issued it to whom.

Record types:
{types}

Every record type is named from PLX's point of view: a supplier is a company PLX buys \
from, a customer is a company that buys from PLX, a carrier or forwarder moves goods for \
PLX. PLX is never its own supplier or customer, even when it sells to someone. A description \
fits only when the document is that kind of document AND was issued by the party the \
description names, seen from PLX: a description of a supplier's, customer's or carrier's \
document never fits a document PLX itself issued. Judge by the kind of document and who \
issued it to whom; what a description says a document holds or covers is an example, not a \
limit. When no description fits, the record type is "{NONE}".

You are given several readings, each numbered [n]. Answer with one JSON object and nothing \
else, one answer per reading:
{{"answers": [{{"n": <n>, "fit": "<one sentence: the description that fits and why, or why \
none does>", "record_type": "<one record type above or {NONE}>", "confidence": \
"high|medium|low"}}]}}"""


_SIDE_WORDS = {"own": "PLX itself", "outside": "a company other than PLX",
               "unknown": "not shown"}


def map_input(reading: Mapping[str, Any]) -> str:
    def end(one: Mapping[str, Any]) -> str:
        return f"{one.get('name') or '(not named)'} ({_SIDE_WORDS[one['side']]})"
    return (f"The document: {reading['kind']}\nIssued by: {end(reading['issuer'])}\n"
            f"Addressed to: {end(reading['recipient'])}")


def carrier_lines(doc: Doc) -> list[str]:
    out: list[str] = []
    for i, c in enumerate(doc.carriers):
        first = " (the earliest copy)" if i == 0 and len(doc.carriers) > 1 else ""
        if c["via"] == "mail":
            to = ", ".join(f"{_domain(a)} ({s})" for a, s in
                           zip(c["to"] + c["cc"], c["to_sides"])) or "(nobody listed)"
            out.append(f"mail{first}: from {_domain(c['sender'])} ({c['sender_side']}) to "
                       f"{to}; subject: {c.get('subject') or '(none)'}")
        else:
            out.append(f"SharePoint file{first}: {c.get('path') or ''}/{c.get('name') or ''}")
    return out


def user_prompt(doc: Doc) -> str:
    from operating.card_text import mask_model
    text = mask_model(doc.text or "")
    carried = "\n".join(carrier_lines(doc)) or "(no carrier)"
    return (f"WHAT CARRIED IT\n{mask_model(carried)}\n\nTHE DOCUMENT (whole, {len(text)} "
            f"characters)\n<<<\n{text}\n>>>")


# --------------------------------------------------------------------------- checking
_QUOTE_MARKS = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
                               "\u2013": "-", "\u2014": "-"})


def _fold(text: str) -> str:
    import unicodedata
    text = unicodedata.normalize("NFKC", text).translate(_QUOTE_MARKS)
    return re.sub(r"\s+", " ", text).strip().casefold()


def _stands(quote: str, folded: str) -> bool:
    """Whether a quote stands in the folded text: word for word; or, a block the model
    copied across lines or columns (an address), every line of it verbatim; or, a span
    a scan's columns interleave ('SOLD TO ... CRUNCH LLC'), every word of it (two or more)
    within one stretch of the text no longer than ``NEAR`` times the quote. A name the
    text does not hold never stands."""
    if _fold(quote) in folded:
        return True
    parts = [p for p in re.split(r"(?:\\n|\\t|\n|\t| {2,})+", quote) if p.strip()]
    if len(parts) > 1 and all(len(p.strip()) >= QUOTE_MIN_CHARS and _fold(p) in folded
                              for p in parts):
        return True
    words = re.findall(r"[^\W_]+", _fold(quote))
    if len(words) < 2:
        return False
    span = max(200, NEAR * len(quote))
    rarest = min(words, key=folded.count)
    for m in re.finditer(r"(?<![^\W_])" + re.escape(rarest) + r"(?![^\W_])", folded):
        window = folded[max(0, m.start() - span):m.end() + span]
        if all(re.search(r"(?<![^\W_])" + re.escape(w) + r"(?![^\W_])", window)
               for w in words):
            return True
    return False


def _json(answer: Optional[str]) -> tuple[Optional[dict[str, Any]], str]:
    if not answer or not answer.strip():
        return None, "no_answer"
    raw = answer.strip()
    m = re.search(r"\{.*\}", raw, re.S)
    try:
        got = json.loads(m.group(0) if m else raw)
    except ValueError:
        return None, "invalid_answer"
    return (got, "") if isinstance(got, dict) else (None, "invalid_answer")


def check(answer: Optional[str], shown: str) -> tuple[Optional[dict[str, Any]], str]:
    """Step 1: (the reading, '') when ``answer`` is a reading whose every quote (its ends,
    its parties, the records it is about) stands in ``shown``; (None, reason) otherwise:
    ``no_answer``, ``invalid_answer``, ``unknown_side``, ``no_quote``, ``unverified_quote``."""
    got, why = _json(answer)
    if got is None:
        return None, why
    if not isinstance(got.get("kind"), str) or not got["kind"].strip() \
            or got.get("confidence") not in CONFIDENCE:
        return None, "invalid_answer"
    folded = _fold(shown)
    parties = got.get("parties") if isinstance(got.get("parties"), list) else None
    about = got.get("about", [])
    if parties is None or not isinstance(about, list) \
            or not all(isinstance(a, dict) for a in about):
        return None, "invalid_answer"
    for one in about:
        quote = str(one.get("quote") or "").strip()
        if not str(one.get("name") or "").strip() or len(quote) < QUOTE_MIN_CHARS \
                or not _stands(quote, folded):
            return None, "unverified_quote"
    for one in [got.get("issuer"), got.get("recipient")] + parties:
        if not isinstance(one, dict):
            return None, "invalid_answer"
        if one.get("side") not in SIDES:
            return None, "unknown_side"
        quote = one.get("quote")
        quote = quote.strip() if isinstance(quote, str) else ""
        if not quote:
            if one["side"] != "unknown":
                return None, "no_quote"
            continue
        if len(quote) < QUOTE_MIN_CHARS or not _stands(quote, folded):
            return None, "unverified_quote"
    return {"kind": got["kind"].strip(), "issuer": _end(got["issuer"]),
            "recipient": _end(got["recipient"]),
            "parties": [_end(p, role=True) for p in parties],
            "about": [{"what": str(a.get("what") or "").strip(),
                       "name": str(a.get("name") or "").strip(),
                       "quote": str(a.get("quote") or "").strip()} for a in about],
            "confidence": got["confidence"], "why": str(got.get("why") or "").strip()}, ""


def check_map(answer: Optional[str]) -> tuple[Optional[dict[str, Any]], str]:
    """Step 2: ({record_type, fit, confidence}, '') or (None, ``no_answer``,
    ``invalid_answer`` or ``unknown_record_type``)."""
    got, why = _json(answer)
    if got is None:
        return None, why
    rt = got.get("record_type")
    if rt != NONE and rt not in kinds():
        return None, "unknown_record_type"
    if got.get("confidence") not in CONFIDENCE:
        return None, "invalid_answer"
    return {"record_type": rt, "fit": str(got.get("fit") or "").strip(),
            "confidence": got["confidence"]}, ""


Map = Callable[[Sequence[Mapping[str, Any]]], list[tuple[Optional[dict[str, Any]], str]]]


def batch_mapper(read: Read) -> Map:
    """Step 2 with one model: a batch of readings mapped in one call (the type list is
    sent once); each answer through ``check_map``, a reading with no answer or two
    answers is that reading's failure (``no_answer``, ``invalid_answer``)."""
    def mapper(readings: Sequence[Mapping[str, Any]]
               ) -> list[tuple[Optional[dict[str, Any]], str]]:
        user = "\n\n".join(f"[{i}]\n{map_input(r)}" for i, r in enumerate(readings, 1))
        got, why = _json(read(map_prompt(), user))
        answers = got.get("answers") if got is not None else None
        if not isinstance(answers, list):
            return [(None, why or "invalid_answer")] * len(readings)
        by_n: dict[int, list[Any]] = {}
        for one in answers:
            if isinstance(one, dict) and isinstance(one.get("n"), int):
                by_n.setdefault(one["n"], []).append(one)
        out: list[tuple[Optional[dict[str, Any]], str]] = []
        for i in range(1, len(readings) + 1):
            mine = by_n.get(i, [])
            out.append((None, "no_answer") if not mine else
                       (None, "invalid_answer") if len(mine) > 1 else
                       check_map(json.dumps(mine[0])))
        return out
    return mapper


def merge_map(reading: dict[str, Any], mapped: Mapping[str, Any]) -> dict[str, Any]:
    """The reading with its record type; its confidence the lower of the two steps'."""
    rank = {c: i for i, c in enumerate(CONFIDENCE)}
    return {**reading, "record_type": mapped["record_type"],
            "why": " ".join(x for x in (mapped["fit"], reading["why"]) if x),
            "confidence": max(reading["confidence"], mapped["confidence"], key=rank.get)}


def _end(one: Mapping[str, Any], role: bool = False) -> dict[str, Any]:
    out = {"name": str(one.get("name") or "").strip(), "side": one["side"],
           "quote": str(one.get("quote") or "").strip()}
    if role:
        out["role"] = str(one.get("role") or "").strip()
    return out


def uncertain(reading: Optional[Mapping[str, Any]]) -> bool:
    """A local reading Claude reads again: none, or one the model itself is not sure of."""
    return reading is None or reading.get("confidence") != "high"


# --------------------------------------------------------------------------- the models
def local_read(url: str, model: str, *, seconds: float = LOCAL_SECONDS,
               opener: Callable[..., Any] = urllib.request.urlopen) -> Read:
    """One chat completion per document from an OpenAI-compatible server on the Spark
    itself (vLLM), greedy, JSON only. None when the server answers nothing usable."""
    endpoint = url.rstrip("/") + "/chat/completions"

    def read(system: str, user: str) -> Optional[str]:
        body = json.dumps({"model": model, "temperature": 0, "max_tokens": ANSWER_TOKENS,
                           "response_format": {"type": "json_object"},
                           # a model with a thinking mode answers at once (others ignore it)
                           "chat_template_kwargs": {"enable_thinking": False},
                           "messages": [{"role": "system", "content": system},
                                        {"role": "user", "content": user}]}).encode()
        req = urllib.request.Request(endpoint, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with opener(req, timeout=seconds) as resp:
                got = json.loads(resp.read().decode("utf-8"))
            return got["choices"][0]["message"]["content"]
        except (OSError, urllib.error.URLError, ValueError, KeyError, IndexError,
                TypeError) as exc:
            log.warning("document readings: local model gave nothing: %s", type(exc).__name__)
            return None
    return read


class ProviderStopped(RuntimeError):
    """Host-wide provider failure, never a verdict about a document."""


class _ClaudeRun:
    """One admission check shared by this export's reading and mapping pools.

    The first useful call runs alone. Once admitted, calls run concurrently until
    a provider refusal. Workers arriving after that refusal make no further calls.
    """
    def __init__(self) -> None:
        self._first = threading.Lock()
        self._ready = threading.Event()
        self._blocked = threading.Event()
        self._reason = ""

    def wrap(self, read: Read) -> Read:
        def attempt(system: str, user: str) -> Optional[str]:
            if self._blocked.is_set():
                raise ProviderStopped(self._reason)
            try:
                return read(system, user)
            except ProviderStopped as exc:
                self._reason = str(exc)
                self._blocked.set()
                raise

        def guarded(system: str, user: str) -> Optional[str]:
            if not self._ready.is_set():
                with self._first:
                    if not self._ready.is_set():
                        result = attempt(system, user)
                        # A transient failure returns None. Keep the next attempt
                        # serialized across both pools until a reply arrives.
                        if result and result.strip():
                            self._ready.set()
                        return result
            return attempt(system, user)
        return guarded


def _provider_failure(done: Any, reply: Any) -> Optional[str]:
    """Classify provider metadata only. Never scan a successful model answer."""
    from operating.claude_failures import AUTH_TEXT, HTTP_STATUS, LIMIT_TEXT, provider_code
    data = reply if isinstance(reply, dict) else {}
    code = provider_code(data)
    # The CLI can identify the refusal under api_error alone, even without
    # is_error. Check that explicit envelope before admitting further calls.
    api_error = data.get("api_error")
    if not code and isinstance(api_error, dict):
        code = provider_code(api_error) or provider_code({"error": api_error})
    if code or not (data.get("is_error") or getattr(done, "returncode", 0)):
        return code
    # The CLI can put a nested API error in a failed turn's result or stderr.
    # Never put its diagnostic in logs or a document row.
    diagnostic = data.get("result") if data else getattr(done, "stdout", "")
    # Across both streams prefer structured errors, then explicit status,
    # then the existing text fallback. Match HTTP status only before JSON.
    messages = [m for m in (diagnostic, getattr(done, "stderr", "")) if isinstance(m, str)]
    for message in messages:
        if "{" in message:
            try:
                nested, _ = json.JSONDecoder().raw_decode(message[message.index("{"):])
            except ValueError:
                nested = None
            if isinstance(nested, dict) and (code := provider_code(nested)):
                return code
    for message in messages:
        if match := HTTP_STATUS.search(message.partition("{")[0]):
            return "rate_limit" if match[1] == "429" else "authentication"
    for message in messages:
        if AUTH_TEXT.search(message):
            return "authentication"
        if LIMIT_TEXT.search(message):
            return "rate_limit"
    return None


def claude_read(model: str, *, seconds: float = CLAUDE_SECONDS, session: Optional[_ClaudeRun] = None,
                call: Optional[Callable[..., Any]] = None) -> Read:
    """One ``claude -p`` turn per document, no tools, no settings, on the host's own
    config (``chat_ask_model``; nothing is called when it fails ``credential_path_safe``).
    Every call goes to the model ledger."""
    from operating import chat_ask_model as cam
    run = call or subprocess.run

    def read(system: str, user: str) -> Optional[str]:
        from operating import humanize, model_ledger
        from operating.agent_environment import agent_environment
        exe = os.environ.get(cam.BINARY_ENV) or cam.BINARY
        home = os.environ.get(cam.HOME_ENV) or cam.CLAUDE_HOME
        if not cam.credential_path_safe(exe, home):
            raise ProviderStopped("unsafe_config")
        argv = [exe, "-p", "--setting-sources", "", "--tools", "", "--no-session-persistence",
                "--max-turns", "1", "--output-format", "json", "--system-prompt", system,
                "--exclude-dynamic-system-prompt-sections", "--model", model]
        started = time.monotonic()
        try:
            env = dict(agent_environment(os.environ))
            env["HOME"] = home
            env["CLAUDE_CONFIG_DIR"] = os.path.join(home, ".claude")
            from operating.card_text import run_model   # the one masked model entry
            done = run_model(argv, runner=run, input=user, capture_output=True, text=True, timeout=seconds,
                       env=env, cwd=humanize.neutral_dir(), start_new_session=True)
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            model_ledger.record(FEATURE, prompt=user, ok=False,
                                seconds=time.monotonic() - started, reason=type(exc).__name__)
            return None
        try:
            reply = json.loads(done.stdout or "{}")
        except ValueError:
            reply = None
        reason = _provider_failure(done, reply)
        # An unclassified CLI failure can still carry a diagnostic in result.
        good = not reason and not getattr(done, "returncode", 0) \
            and isinstance(reply, dict) and not reply.get("is_error") \
            and isinstance(reply.get("result"), str)
        turns, tokens = model_ledger.usage_of(reply)
        model_ledger.record(FEATURE, prompt=user, ok=good, turns=turns, tokens=tokens,
                            seconds=time.monotonic() - started, reason=reason)
        if isinstance(reply, dict) and isinstance(reply.get("total_cost_usd"), (int, float)):
            with _SPENT_LOCK:
                SPENT["claude_usd"] += float(reply["total_cost_usd"])
                SPENT["claude_calls"] += 1
        if reason:
            raise ProviderStopped(reason)
        return reply["result"] if good else None
    return (session or _ClaudeRun()).wrap(read)


# --------------------------------------------------------------------------- reading
def read_local(doc: Doc, *, ours: Sequence[str], local: Optional[Read], local_model: str
               ) -> tuple[dict[str, Any], Optional[dict[str, Any]], str]:
    """Step 1 on the local model: (the row so far, the checked reading or None, why not)."""
    size = len(doc.text or "")
    row: dict[str, Any] = {"doc_key": doc.key, "read_ver": READ_VER, "held_as": doc.held_as,
                           "text_chars": size, "local_reading": None, "route": "local",
                           "model": local_model}
    reading: Optional[dict[str, Any]] = None
    reason = "no_model"
    if local is not None:
        if size <= LOCAL_WINDOW_CHARS:
            user = user_prompt(doc)
            raw = local(system_prompt(ours), user)
            reading, reason = check(raw, user)
            # a failed local answer is kept as given (calibration: why it failed)
            row["local_reading"] = dict(reading) if reading is not None else {
                "failed": reason, "answer": raw}
        else:
            reason = "over_local_window"
    return row, reading, reason


def finish(doc: Doc, row: dict[str, Any], reading: Optional[dict[str, Any]], reason: str, *,
           ours: Sequence[str], escalate: Optional[Read], escalate_model: str,
           now: Optional[dt.datetime] = None) -> dict[str, Any]:
    """Step 1's end: an uncertain local reading read again by Claude (module docstring),
    a failure typed."""
    if uncertain(reading):
        if escalate is not None:
            row.update(route="escalated", model=escalate_model)
            if len(doc.text or "") > CLAUDE_WINDOW_CHARS:
                reading, reason = None, "over_window"
            else:
                user = user_prompt(doc)
                reading, reason = check(escalate(system_prompt(ours), user), user)
        elif reading is not None:
            # an uncertain local reading nobody read again decides nothing
            reading, reason = None, "uncertain_not_escalated"
    when = (now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds")
    if reading is None:
        row.update(status="failed", reason=reason or "no_answer", read_at=when)
        return row
    row.update(status="ok", reason=None, read_at=when, **reading)
    return row


def read_one(doc: Doc, *, ours: Sequence[str], local: Optional[Read], local_model: str,
             escalate: Optional[Read], escalate_model: str,
             now: Optional[dt.datetime] = None) -> dict[str, Any]:
    """Step 1 of one gathered document: its reading row without a record type (module
    docstring: local first, the uncertain ones escalated, a failure typed)."""
    row, reading, reason = read_local(doc, ours=ours, local=local, local_model=local_model)
    return finish(doc, row, reading, reason, ours=ours, escalate=escalate,
                  escalate_model=escalate_model, now=now)


def read_documents(docs: Sequence[Doc], sink: Callable[[Mapping[str, Any]], None], *,
                   ours: Sequence[str], local: Optional[Read], local_model: str,
                   escalate: Optional[Read], escalate_model: str, mapper: Map,
                   parallel: int = PARALLEL_LOCAL, map_batch: int = MAP_BATCH
                   ) -> dict[str, Any]:
    """Read every gathered document that may be read (step 1: the local model in its own
    pool, the escalations to Claude in another, so a slow Claude call never holds a local
    slot), map the readings to record types in batches (step 2), put each row; the
    counts."""
    counts: dict[str, Any] = {"read": 0, "escalated": 0, "failed": {}, "withheld": {},
                              "changed_type": 0}
    todo = []
    for d in docs:
        if d.withheld is not None:
            counts["withheld"][d.withheld] = counts["withheld"].get(d.withheld, 0) + 1
        else:
            todo.append(d)
    rows: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    maps: list[tuple[list[dict[str, Any]], Any]] = []

    def mapped_when_full(row: dict[str, Any], *, flush: bool = False) -> None:
        nonlocal pending
        if row["status"] == "ok":
            pending.append(row)
        else:
            rows.append(row)
        if pending and (flush or len(pending) >= map_batch):
            maps.append((pending, map_pool.submit(mapper, pending)))
            pending = []

    with cf.ThreadPoolExecutor(max_workers=max(1, parallel)) as pool, \
            cf.ThreadPoolExecutor(max_workers=PARALLEL_CLAUDE) as esc_pool, \
            cf.ThreadPoolExecutor(max_workers=PARALLEL_CLAUDE) as map_pool:
        local_futs = {pool.submit(read_local, d, ours=ours, local=local,
                                  local_model=local_model): d for d in todo}
        esc_futs = []
        for fut in cf.as_completed(local_futs):
            d = local_futs[fut]
            row, reading, reason = fut.result()
            if uncertain(reading) and escalate is not None:
                esc_futs.append(esc_pool.submit(finish, d, row, reading, reason, ours=ours,
                                                escalate=escalate,
                                                escalate_model=escalate_model))
            else:
                mapped_when_full(finish(d, row, reading, reason, ours=ours, escalate=escalate,
                                        escalate_model=escalate_model))
        for fut in cf.as_completed(esc_futs):
            try:
                mapped_when_full(fut.result())
            except ProviderStopped as exc:
                counts["blocked"] = str(exc)
        if pending:
            maps.append((pending, map_pool.submit(mapper, pending)))
            pending = []
        for batch, fut in maps:
            try:
                got = fut.result()
            except ProviderStopped as exc:
                counts["blocked"] = str(exc)
                continue  # no map, no verdict. Leave the entire batch unread.
            rows.extend(batch)
            if len(got) != len(batch):   # a mapper that lost or added an answer: none stand
                got = [(None, "invalid_answer")] * len(batch)
            for row, (mapped, why) in zip(batch, got):
                if mapped is None:
                    row.update(status="failed", reason=f"map_{why}")
                else:
                    row.update(merge_map(row, mapped))
    rows.sort(key=lambda r: r["doc_key"])
    for row in rows:
        sink(row)
        if row["route"] == "escalated":
            counts["escalated"] += 1
        if row["status"] == "ok":
            counts["read"] += 1
            if row["record_type"] not in row["held_as"] or len(row["held_as"]) > 1:
                counts["changed_type"] += 1
        else:
            counts["failed"][row["reason"]] = counts["failed"].get(row["reason"], 0) + 1
    return counts


def _covered(pg: Any, environ: Optional[Mapping[str, str]]) -> Optional[int]:
    """The people exclusion's covered version here (its list from this process's
    environment or its env file, ``environ_with_exclusion``); None: nothing may be read."""
    from integrations.people_exclusion import environ_with_exclusion
    from operating.assist_readings import _covered as covered
    return covered(pg, environ_with_exclusion(dict(os.environ if environ is None
                                                   else environ)))


def read_before(pg: Any) -> set[str]:
    """The documents the store's readings hold at this ``READ_VER``: read, or failed for a
    reason reading again would give again (a quote that does not stand); a model that gave
    no answer (``RETRY``) is asked again on the next run."""
    return {r[0] for r in pg.execute(
        f"SELECT doc_key FROM {TABLE} WHERE read_ver >= %s AND (status = 'ok' OR "
        "NOT (reason = ANY(%s)))", (READ_VER, list(RETRY))).fetchall()}


def _receipt(out_dir: Path, counts: dict[str, Any]) -> dict[str, Any]:
    """Publish the same terminal verdict to the launcher and the shard directory."""
    result = {"status": "ok", **counts}
    stream = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=out_dir,
                                         prefix=".counts-", delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            json.dump(result, stream, indent=1, sort_keys=True)
        tmp.replace(out_dir / "counts.json")
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return result


def export(dsn: str, out_dir: Path, *, local: Optional[Read], local_model: str,
           escalate: Optional[Read], escalate_model: str, mapper: Map,
           keys: Optional[set[str]] = None,
           share: Optional[float] = None, shard: Optional[tuple[int, int]] = None,
           types: Optional[set[str]] = None, parallel: int = PARALLEL_LOCAL,
           environ: Optional[Mapping[str, str]] = None, unread: bool = False,
           seconds: Optional[float] = None,
           clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """Read the documents of a read-only database (a Spark's standby) into
    ``out_dir/readings.jsonl``; a second export into the same folder skips what it holds
    (a failed reading is read again); ``unread``: also every document the database's own
    readings hold at this ``READ_VER``, read or failed for a reason other than ``RETRY``
    (the timer's new documents). ``seconds``: no new page is begun once this long has passed
    (``stopped`` ``time_budget``, ``left`` the documents not begun): the run ends with what it
    read in hand, so its runner loads it and the next run reads the rest. Without it nothing
    caps the run; the counts say what was read and what is left."""
    import psycopg
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "readings.jsonl"
    done: set[str] = set()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if row.get("status") == "ok":
                done.add(row["doc_key"])
    started = clock()
    # every read below is an autocommit read of the standby, run again when its WAL replay
    # cancelled it (``standby_route.survive``); still cancelled after the tries, it raises
    from operating.standby_route import survive
    with psycopg.connect(dsn, autocommit=True) as pg:
        covered = survive(lambda: _covered(pg, environ), what="document readings: the exclusion")
        if covered is None:
            return _receipt(out_dir, {"status": "blocked", "reason": "the people exclusion is not decided here"})
        from operating.assist_readings import staff_of
        from operating.pg import business_views as bv
        ours = survive(lambda: staff_of(pg, bv.SCHEMA),
                       what="document readings: the staff domains").domains
        if not ours:
            return _receipt(out_dir, {"status": "blocked", "reason": "no staff mail domains: own side unknown"})
        # ``types``: the documents held as these types (an order, never a limit: a later
        # export of the other types reads the rest; the unit reads every stage in turn)
        docs = survive(lambda: documents(pg, types=types, keys=keys, share=share, shard=shard),
                       what="document readings: the documents")
        stored = 0
        if unread:
            if survive(lambda: pg.execute("SELECT to_regclass(%s)", (TABLE,)).fetchone()[0],
                       what="document readings: the readings table") is None:
                return _receipt(out_dir, {"status": "blocked", "reason": f"{TABLE} is missing (migration 0126)"})
            have = survive(lambda: read_before(pg), what="document readings: read before")
            stored = len(have.intersection(docs))
            done |= have
        todo = [d for k, d in sorted(docs.items()) if k not in done]
        total: dict[str, Any] = {"documents": len(docs), "skipped_done": len(docs) - len(todo),
                                 "read_before_in_store": stored,
                                 "types": sorted(types or read_types()),
                                 "read": 0, "escalated": 0, "changed_type": 0,
                                 "failed": {}, "withheld": {}}
        log.info("document readings: %d documents of %s, %d read before, %d to read",
                 len(docs), ",".join(total["types"]), total["skipped_done"], len(todo))
        with path.open("a", encoding="utf-8") as fh:
            def sink(row: Mapping[str, Any]) -> None:
                fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
                fh.flush()
            for i in range(0, len(todo), PAGE):
                if seconds is not None and clock() - started >= seconds:
                    total.update(stopped="time_budget", left=len(todo) - i)
                    progress(out_dir, total, done=i, todo=len(todo), started=started,
                             clock=clock)
                    log.warning("document readings: %d of %d documents left for the next run "
                                "(%.0f s budget spent)", len(todo) - i, len(todo), seconds)
                    break
                progress(out_dir, total, done=i, todo=len(todo), started=started, clock=clock)
                page = todo[i:i + PAGE]
                gather(pg, page, covered=covered, ours=ours)
                got = read_documents(page, sink, ours=ours, local=local,
                                     local_model=local_model, escalate=escalate,
                                     escalate_model=escalate_model, mapper=mapper,
                                     parallel=parallel)
                for k in ("read", "escalated", "changed_type"):
                    total[k] += got[k]
                for k in ("failed", "withheld"):
                    for r, n in got[k].items():
                        total[k][r] = total[k].get(r, 0) + n
                for d in page:
                    d.text = None   # the page's text is not kept past its round
                if got.get("blocked"):
                    total.update(status="blocked", reason=got["blocked"])
                    done_count = total["read"] + sum(total["failed"].values()) + sum(total["withheld"].values())
                    progress(out_dir, total, done=done_count, todo=len(todo), started=started,
                             clock=clock)
                    log.error("document readings stopped: %s. Unfinished documents remain unread.",
                              got["blocked"])
                    break
            else:
                progress(out_dir, total, done=len(todo), todo=len(todo), started=started,
                         clock=clock)
    # A worker may exit without identifying a provider failure. With no
    # completed readings, surface retryable work instead of reporting success.
    if not total.get("status") and not total["read"] and any(
            total["failed"].get(reason) for reason in RETRY):
        total.update(status="failed", reason="No documents read, retryable failures remain")
    total["seconds"] = round(clock() - started, 1)
    total.update(claude_usd=round(SPENT["claude_usd"], 4), claude_calls=SPENT["claude_calls"])
    return _receipt(out_dir, total)


def progress(out_dir: Path, total: Mapping[str, Any], *, done: int, todo: int,
             started: float, clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """Where the export stands (``out_dir/progress.json`` and one log line): documents
    gone through of those to read this run, the measured rate since it started, and the
    hours left at that rate (None before the first page: nothing measured yet)."""
    secs = max(clock() - started, 1e-9)
    rate = done / secs if done else None
    now = {"done": done, "todo": todo, "documents": total["documents"],
           "skipped_done": total["skipped_done"], "types": total.get("types"),
           "read": total["read"], "escalated": total["escalated"],
           "failed": sum(total["failed"].values()), "withheld": sum(total["withheld"].values()),
           "per_second": round(rate, 3) if rate else None,
           "hours_left": round((todo - done) / rate / 3600, 2) if rate else None,
           "claude_usd": round(SPENT["claude_usd"], 4), "claude_calls": SPENT["claude_calls"],
           "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
    tmp = out_dir / ".progress.json"
    tmp.write_text(json.dumps(now, sort_keys=True))
    tmp.replace(out_dir / "progress.json")
    log.info("document readings: %s", json.dumps(now, sort_keys=True))
    return now


# --------------------------------------------------------------------------- the box side
_COLUMNS = ("doc_key", "read_ver", "status", "reason", "model", "route", "kind",
            "record_type", "issuer", "recipient", "parties", "about", "confidence", "why",
            "held_as", "text_chars", "local_reading", "read_at")
_JSON = {"issuer", "recipient", "parties", "about", "local_reading"}


def load(pg: Any, rows: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """Put readings in place: an ``ok`` reading replaces a failed or older one, a failed
    one never replaces an ``ok`` one, a reading of an older ``read_ver`` never replaces a
    newer one. Returns rows given / stored."""
    given = 0
    cols = ", ".join(_COLUMNS)
    casts = {**{c: "::jsonb" for c in _JSON}, "read_at": "::timestamptz"}
    marks = ", ".join(f"%({c})s" + casts.get(c, "") for c in _COLUMNS)
    sets = ", ".join(f"{c} = EXCLUDED.{c}" for c in _COLUMNS if c != "doc_key")
    batch: list[dict[str, Any]] = []

    def put() -> None:
        with pg.cursor() as cur:
            cur.executemany(
                f"INSERT INTO {TABLE} ({cols}) VALUES ({marks}) ON CONFLICT (doc_key) DO "
                f"UPDATE SET {sets} WHERE (EXCLUDED.read_ver, EXCLUDED.status = 'ok', "
                f"EXCLUDED.read_at) >= ({TABLE}.read_ver, {TABLE}.status = 'ok', "
                f"{TABLE}.read_at)", batch)
    with pg.transaction():
        for row in rows:
            given += 1
            if row.get("status") not in ("ok", "failed") or not row.get("doc_key"):
                raise ValueError("document_reading_invalid")
            batch.append({c: (json.dumps(row.get(c)) if c in _JSON and row.get(c) is not None
                              else row.get(c)) for c in _COLUMNS})
            if len(batch) >= 2000:
                put()
                batch = []
        if batch:
            put()
    stored = pg.execute(f"SELECT count(*) FROM {TABLE}").fetchone()[0]
    return {"given": given, "stored": int(stored)}


def _hold(pg: Any, wait: float) -> None:
    end = time.monotonic() + wait
    while not pg.execute(_HOLD).fetchone()[0]:
        if time.monotonic() >= end:
            raise Refused("delta_lock_busy")
        time.sleep(min(2.0, max(0.05, wait / 20)))


def _stamp(now: Optional[dt.datetime] = None) -> str:
    return (now or dt.datetime.now(dt.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# every live object holding a read document, with the reading's type (a failed reading
# attaches nothing: the store's type stands alone, and ``status`` counts it)
_READ_OBJECTS = (
    "CREATE TEMP TABLE dr_read ON COMMIT DROP AS "
    "SELECT o.object_id, o.object_type AS held_as, r.record_type AS read_as, r.doc_key, "
    "r.confidence FROM ontology.objects o JOIN ontology.object_versions v ON "
    "v.object_id = o.object_id AND v.superseded_at IS NULL JOIN {table} r ON "
    "r.doc_key = {key} AND r.status = 'ok' WHERE o.object_type = ANY(%(types)s) AND "
    "o.missing_from_source_since IS NULL {share}")


def apply(dsn: str, *, share: Optional[float] = None, dry_run: bool = False,
          lock_wait: float = APPLY_LOCK_WAIT, now: Optional[dt.datetime] = None) -> dict[str, Any]:
    """Attach every ok reading to the live objects holding its document (module docstring:
    one ``document_object_types`` row each, the rows it changes kept for undo), in one
    transaction under the delta's lock; ``dry_run`` rolls it back (the counts are what a
    run would change). No object, version or link row of the store changes; the list of
    PLX's own documents held as a supplier's follows the readings (``_sync_own_list``)."""
    import psycopg
    if share is not None and not 0 < share <= 1:
        raise Refused("share_out_of_range")
    at = _stamp(now)
    run = f"dr:{at}"
    out: dict[str, Any] = {"run": run, "share": share, "dry_run": dry_run}
    started = time.monotonic()
    with psycopg.connect(dsn, autocommit=True) as pg:
        _hold(pg, lock_wait)
        try:
            try:
                with pg.transaction():
                    pg.execute(_READ_OBJECTS.format(
                        table=TABLE, key=key_sql("v.l1_handle"),
                        share=("AND " + share_sql("r.doc_key")) if share is not None else ""),
                        {"types": sorted(read_types()), "share": share})
                    pg.execute("CREATE UNIQUE INDEX ON dr_read (object_id)")
                    pg.execute("ANALYZE dr_read")
                    out["read_objects"], out["read_as_other_type"] = pg.execute(
                        "SELECT count(*), count(*) FILTER (WHERE read_as <> held_as) "
                        "FROM dr_read").fetchone()
                    # a row the reading changes is kept first (undo restores it)
                    out["replaced"] = pg.execute(
                        f"INSERT INTO {UNDO} (run_id, what, row_data) SELECT %(run)s, "
                        f"'object_type', to_jsonb(t) FROM {TYPES_TABLE} t JOIN dr_read d ON "
                        "d.object_id = t.object_id WHERE (t.held_as, t.read_as, t.doc_key, "
                        "t.confidence) IS DISTINCT FROM (d.held_as, d.read_as, d.doc_key, "
                        "d.confidence)", {"run": run}).rowcount
                    out["written"] = pg.execute(
                        f"INSERT INTO {TYPES_TABLE} (object_id, held_as, read_as, doc_key, "
                        "confidence, run_id, at) SELECT object_id, held_as, read_as, doc_key, "
                        "confidence, %(run)s, %(at)s::timestamptz FROM dr_read d "
                        # only new or moved objects reach the upsert: ON CONFLICT DO UPDATE
                        # locks every conflicting row before its WHERE skips it, a WAL record
                        # per kept row (12-16: 1.1 GB of Heap LOCK in 8 h, shipped off AWS)
                        f"WHERE NOT EXISTS (SELECT 1 FROM {TYPES_TABLE} t WHERE t.object_id = "
                        "d.object_id AND (t.held_as, t.read_as, t.doc_key, t.confidence) IS NOT "
                        "DISTINCT FROM (d.held_as, d.read_as, d.doc_key, d.confidence)) "
                        "ON CONFLICT (object_id) DO UPDATE SET held_as = EXCLUDED.held_as, "
                        "read_as = EXCLUDED.read_as, doc_key = EXCLUDED.doc_key, "
                        "confidence = EXCLUDED.confidence, run_id = EXCLUDED.run_id, "
                        f"at = EXCLUDED.at WHERE ({TYPES_TABLE}.held_as, {TYPES_TABLE}.read_as, "
                        f"{TYPES_TABLE}.doc_key, {TYPES_TABLE}.confidence) IS DISTINCT FROM "
                        "(EXCLUDED.held_as, EXCLUDED.read_as, EXCLUDED.doc_key, "
                        "EXCLUDED.confidence)", {"run": run, "at": at}).rowcount
                    # the list of PLX's own documents held as a supplier's follows the
                    # readings (kept for undo): nothing it kept out is let in unread
                    out.update(_sync_own_list(pg, run, at))
                    if dry_run:
                        raise _DryRun()
            except _DryRun:
                pass
        finally:
            pg.execute(_RELEASE)
    if not dry_run:   # this process's supplier-fact list reads the new rows at once
        from operating.pg import own_issued
        own_issued.forget()
    out["seconds"] = round(time.monotonic() - started, 1)
    return out


class _DryRun(Exception):
    pass


OWN_LIST = "ontology.own_issued_documents"   # supplier-typed objects PLX issued (0038)
OWN_TYPES = ("SupplierInvoice", "SupplierConfirmation")   # the list's CHECK (0038)
_HIGH_OK = "d.confidence = 'high'"
# a high-confidence reading of the object's document says PLX issued it
_OWN_READ = (f"EXISTS (SELECT 1 FROM {TABLE} r WHERE r.doc_key = d.doc_key AND r.status = "
             "'ok' AND r.issuer->>'side' = 'own')")
# every row's evidence is JSON (0038); a row naming no rule is the rule's, never NULL-skipped
_BY_READING = "coalesce(o.evidence::jsonb->>'rule', '') = 'reading'"
# the rows a sync lets go: a rule row the reading contradicts (it IS the supplier type it is
# held as), a reading row whose reading no longer says PLX issued it
_LEAVES = (f"o.object_id = d.object_id AND {_HIGH_OK} AND ((NOT ({_BY_READING}) AND "
           f"d.read_as = d.held_as) OR ({_BY_READING} AND NOT {_OWN_READ}))")


def _sync_own_list(pg: Any, run: str, at: str) -> dict[str, int]:
    """Keep ``OWN_LIST`` to the readings this apply attached (``dr_read``): list each
    supplier-typed object a high-confidence reading says PLX issued; let a row go only on a
    high-confidence reading that contradicts it (``_LEAVES``), kept for undo. Counts:
    ``own_issued_listed``, ``own_issued_retired``, and ``own_issued_unkeyed`` (an own reading
    whose document has no content digest: the list's key cannot hold it, so it is counted,
    never silently left out). No list (a store without 0038): nothing."""
    if pg.execute("SELECT to_regclass(%s)", (OWN_LIST,)).fetchone()[0] is None:
        return {"own_issued_listed": 0, "own_issued_retired": 0, "own_issued_unkeyed": 0}
    pg.execute(f"INSERT INTO {UNDO} (run_id, what, row_data) SELECT %(run)s, "
               f"'own_issued_retired', to_jsonb(o) FROM {OWN_LIST} o, dr_read d WHERE "
               f"{_LEAVES}", {"run": run})
    retired = pg.execute(f"DELETE FROM {OWN_LIST} o USING dr_read d WHERE {_LEAVES}").rowcount
    own = (f"FROM dr_read d WHERE {_HIGH_OK} AND d.held_as = ANY(%(types)s) AND {_OWN_READ}")
    listed = pg.execute(
        f"INSERT INTO {OWN_LIST} (object_id, object_type, content_sha256, evidence, "
        "detected_at) SELECT d.object_id, d.held_as, substring(d.doc_key from 1 for 64), "
        "jsonb_build_object('rule', 'reading', 'run', %(run)s::text, 'doc_key', "
        f"d.doc_key)::text, %(at)s::text {own} AND d.doc_key ~ '^[0-9a-f]{{64}}' "
        "ON CONFLICT (object_id) DO NOTHING",
        {"run": run, "at": at, "types": list(OWN_TYPES)}).rowcount
    unkeyed = pg.execute(f"SELECT count(*) {own} AND d.doc_key !~ '^[0-9a-f]{{64}}'",
                         {"types": list(OWN_TYPES)}).fetchone()[0]
    if unkeyed:
        log.warning("document readings: %d objects read as PLX's own have no content digest "
                    "and cannot be listed in %s", unkeyed, OWN_LIST)
    return {"own_issued_listed": listed, "own_issued_retired": retired,
            "own_issued_unkeyed": int(unkeyed)}


def undo(dsn: str, run: str, *, lock_wait: float = LOCK_WAIT) -> dict[str, int]:
    """Take one apply run back: the rows it wrote removed, the rows it replaced restored."""
    import psycopg
    if not run.startswith("dr:"):
        raise Refused("not_a_run")
    with psycopg.connect(dsn, autocommit=True) as pg:
        _hold(pg, lock_wait)
        try:
            with pg.transaction():
                removed = pg.execute(f"DELETE FROM {TYPES_TABLE} WHERE run_id = %(run)s",
                                     {"run": run}).rowcount
                restored = pg.execute(
                    f"INSERT INTO {TYPES_TABLE} SELECT (jsonb_populate_record(NULL::"
                    f"{TYPES_TABLE}, u.row_data)).* FROM {UNDO} u WHERE u.run_id = %(run)s "
                    "AND u.what = 'object_type' ON CONFLICT (object_id) DO NOTHING",
                    {"run": run}).rowcount
                # the rows this run listed go first, then the rows it let go come back
                unlisted = pg.execute(
                    f"DELETE FROM {OWN_LIST} o WHERE o.evidence::jsonb @> "
                    "jsonb_build_object('rule', 'reading', 'run', %(run)s::text)",
                    {"run": run}).rowcount \
                    if pg.execute("SELECT to_regclass(%s)", (OWN_LIST,)).fetchone()[0] else 0
                back = pg.execute(
                    f"INSERT INTO {OWN_LIST} SELECT (jsonb_populate_record(NULL::{OWN_LIST}, "
                    f"u.row_data)).* FROM {UNDO} u WHERE u.run_id = %(run)s AND u.what = "
                    "'own_issued_retired' ON CONFLICT DO NOTHING", {"run": run}).rowcount \
                    if pg.execute("SELECT to_regclass(%s)", (OWN_LIST,)).fetchone()[0] else 0
                pg.execute(f"DELETE FROM {UNDO} WHERE run_id = %(run)s", {"run": run})
        finally:
            pg.execute(_RELEASE)
    from operating.pg import own_issued
    own_issued.forget()
    return {"removed": removed, "restored": restored, "own_issued_restored": back,
            "own_issued_unlisted": unlisted}


# The objects held as a supplier document type whose reading (ok, high confidence: the
# ``SUPERSEDES`` line) says PLX itself issued the document: kept out of SUPPLIER facts (a
# supplier's confirmation, invoice or promise) by ``own_issued.supplier_excluded_ids``, and
# listed in ``OWN_LIST`` by ``_sync_own_list`` for every reader-facing path.
OWN_ISSUED_SQL = (f"SELECT t.object_id FROM {TYPES_TABLE} t JOIN {TABLE} r ON r.doc_key = "
                  "t.doc_key WHERE r.status = 'ok' AND t.confidence = 'high' AND "
                  "r.issuer->>'side' = 'own' AND t.held_as = ANY(%s)")


def own_issued_mark(pg: Any) -> Any:
    """What moves when an apply or undo changes the readings' object rows: the newest run
    and the row count of ``TYPES_TABLE`` (None before migration 0126)."""
    if pg.execute("SELECT to_regclass(%s)", (TYPES_TABLE,)).fetchone()[0] is None:
        return None
    return tuple(pg.execute(f"SELECT max(run_id), count(*) FROM {TYPES_TABLE}").fetchone())


def own_issued_ids(pg: Any, types: Iterable[str]) -> frozenset[str]:
    """The objects of ``types`` a reading says PLX issued (``OWN_ISSUED_SQL``); none before
    migration 0126."""
    if pg.execute("SELECT to_regclass(%s)", (TYPES_TABLE,)).fetchone()[0] is None:
        return frozenset()
    return frozenset(r[0] for r in pg.execute(OWN_ISSUED_SQL, (sorted(types),)).fetchall())


def retyped_ids(pg: Any) -> frozenset[str]:
    """The objects whose reading supersedes their stored type with another
    (``ontology.document_reading_of``: ``supersedes`` and ``read_as`` <> ``held_as``): the
    one list a reader of a stored type leaves out of that type (``business_views``). Before
    migration 0126 there is none; an unreadable view is logged and raises (a typed read
    never silently counts a retyped document)."""
    # no parameters: the business views read through the store's compat connection
    # (``sqlite_compat``, its own placeholder style) as well as plain psycopg
    if pg.execute(f"SELECT to_regclass('{VIEW}')").fetchone()[0] is None:
        log.warning("document readings: %s missing (migration 0126): no document retyped",
                    VIEW)
        return frozenset()
    return frozenset(r[0] for r in pg.execute(
        f"SELECT object_id FROM {VIEW} WHERE supersedes AND read_as <> held_as").fetchall())


def status(pg: Any) -> dict[str, Any]:
    """The readings by status, reason, route and record type; the objects by the type
    held and the type read (whether it supersedes); the own-issued list's rows and the own
    readings it does not hold."""
    rows = pg.execute(
        f"SELECT status, coalesce(reason, ''), route, coalesce(record_type, ''), count(*) "
        f"FROM {TABLE} GROUP BY 1, 2, 3, 4 ORDER BY 5 DESC").fetchall()
    types = pg.execute(
        f"SELECT held_as, read_as, confidence = 'high', count(*) FROM {TYPES_TABLE} "
        "GROUP BY 1, 2, 3 ORDER BY 4 DESC").fetchall()
    hidden = pg.execute(f"SELECT count(*) FROM {OWN_LIST}").fetchone()[0]
    # objects a high reading says PLX issued that the list does not hold (0 after an apply,
    # but for documents without a content digest: ``own_issued_unkeyed``)
    unlisted = pg.execute(
        f"SELECT count(*) FROM ({OWN_ISSUED_SQL}) x WHERE NOT EXISTS (SELECT 1 FROM "
        f"{OWN_LIST} o WHERE o.object_id = x.object_id)", (list(OWN_TYPES),)).fetchone()[0]
    return {"readings": [list(r) for r in rows], "object_types": [list(r) for r in types],
            "hide_list_rows": int(hidden), "own_read_unlisted": int(unlisted)}


# --------------------------------------------------------------------------- the CLI
def _escalation(name: str, session: _ClaudeRun) -> tuple[Optional[Read], str]:
    name = (name or "").strip()
    if not name or name.lower() in ("off", "none", "0"):
        return None, ""
    return claude_read(name, session=session), name


def _types_arg(value: str) -> Optional[set[str]]:
    """``--types``: a comma list of held types, or ``records`` / ``files`` (the two halves
    of ``read_types``); an unknown type refuses (never a silent empty read)."""
    named = {t.strip() for t in (value or "").split(",") if t.strip()}
    out: set[str] = set()
    for t in named:
        if t == "records":
            out |= set(record_types())
        elif t == "files":
            out |= set(FILE_TYPES)
        elif t in read_types():
            out.add(t)
        else:
            raise SystemExit(f"--types: {t} is no read type")
    return out or None


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m operating.document_readings")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ex = sub.add_parser("export", help="read on a Spark, from its standby, into JSON lines")
    ex.add_argument("--dsn", required=True)
    ex.add_argument("--out", required=True, type=Path)
    ex.add_argument("--local-url", default="")
    ex.add_argument("--local-model", default="")
    ex.add_argument("--escalate", default=os.environ.get(ESCALATE_ENV, "haiku"))
    ex.add_argument("--map", default="", help="the model mapping readings to record types: "
                    "'local' or a Claude model (default: the --escalate model)")
    ex.add_argument("--keys", type=Path, help="read only these document keys (one a line)")
    ex.add_argument("--share", type=float)
    ex.add_argument("--shard", help="I/N: this host reads the keys whose hash is I mod N")
    ex.add_argument("--types", default="", help="comma-separated: only documents held as "
                    "these types (read them first; a later run reads the rest); 'records': "
                    "every record type of the profile file, 'files': the carriers' types")
    ex.add_argument("--parallel", type=int, default=PARALLEL_LOCAL)
    ex.add_argument("--seconds", type=float, help="begin no new page after this many seconds: "
                    "the rest is left for the next run (counted as left)")
    ex.add_argument("--unread", action="store_true", help=(
        "skip every document the database's own readings already hold (new documents)"))
    ld = sub.add_parser("load", help="put an export's readings in place (box)")
    ld.add_argument("path", type=Path)
    ld.add_argument("--dsn", default=os.environ.get("PLX_PG_DSN", "dbname=plx"))
    ap_ = sub.add_parser("apply", help="attach the readings to the objects holding them (box)")
    ap_.add_argument("--dsn", default=os.environ.get("PLX_PG_DSN", "dbname=plx"))
    ap_.add_argument("--share", type=float)
    ap_.add_argument("--dry-run", action="store_true")
    un = sub.add_parser("undo", help="take one apply run back")
    un.add_argument("--dsn", default=os.environ.get("PLX_PG_DSN", "dbname=plx"))
    un.add_argument("--run", required=True)
    st = sub.add_parser("status")
    st.add_argument("--dsn", default=os.environ.get("PLX_PG_DSN", "dbname=plx"))
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(message)s")
    if args.cmd == "export":
        if args.seconds is not None and not 0 < args.seconds < float("inf"):
            raise SystemExit("--seconds needs a positive number of seconds")
        local = local_read(args.local_url, args.local_model) if args.local_url else None
        session = _ClaudeRun()
        escalate, emodel = _escalation(args.escalate, session)
        if local is None and escalate is None:
            print(json.dumps({"status": "off", "reason": "no model given"}))
            return 2
        if args.map == "local":
            if local is None:
                raise SystemExit("--map local needs --local-url")
            mapper = batch_mapper(local)
        else:
            mread, _name = _escalation(args.map or args.escalate, session)
            if mread is None:
                raise SystemExit("no mapping model: give --map local or a Claude model")
            mapper = batch_mapper(mread)
        keys = None
        if args.keys:
            keys = {k.strip() for k in args.keys.read_text().splitlines() if k.strip()}
        shard = None
        if args.shard:
            i, n = (int(x) for x in args.shard.split("/"))
            if not 0 <= i < n:
                raise SystemExit("--shard I/N needs 0 <= I < N")
            shard = (i, n)
        got = export(args.dsn, args.out, local=local, local_model=args.local_model,
                     escalate=escalate, escalate_model=emodel, mapper=mapper, keys=keys,
                     share=args.share, types=_types_arg(args.types),
                     shard=shard, parallel=args.parallel, unread=args.unread,
                     seconds=args.seconds)
        print(json.dumps(got, sort_keys=True))
        return 0 if got["status"] == "ok" else 2
    import psycopg
    if args.cmd == "load":
        with psycopg.connect(args.dsn, autocommit=True) as pg:
            rows = (json.loads(line) for line in
                    args.path.read_text(encoding="utf-8").splitlines() if line.strip())
            print(json.dumps(load(pg, rows)))
        return 0
    if args.cmd == "apply":
        try:
            print(json.dumps(apply(args.dsn, share=args.share, dry_run=args.dry_run),
                             sort_keys=True))
        except Refused as exc:
            print(json.dumps({"status": "refused", "reason": str(exc)}))
            return 2
        return 0
    if args.cmd == "undo":
        print(json.dumps(undo(args.dsn, args.run)))
        return 0
    with psycopg.connect(args.dsn, autocommit=True) as pg:
        print(json.dumps(status(pg), default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
