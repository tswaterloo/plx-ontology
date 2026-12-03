"""The covering-read pass (Fable spec 16.4 F-R1, mechanism 1): after the session wrote its
answer, one call with no tools reads the answer beside the SCOPE of each read it made (the
host's scope line, the rows counted, a LIMIT reached, the grouping, how many rows each value
of a column has; never the rows) and lists the sentences of four kinds:

A. none / all / only without a read that covers the whole set it speaks of;
B. rows given to a named party that the read neither filters on nor shows per row;
C. a count or total stated without a condition its own read carries;
D. a sentence the answer's own table or list contradicts (an opening line counting one of
   four checked where the table verifies two): the answer read against itself, no read.

The listed sentences go back to the asking session as one turn: run the read that settles
each, then write the whole answer again (or say ``stands``). The host never writes into
the answer itself: no sentence of its own, none of the model's reply spliced into the
old text (11-24: a reply that began "stands." was spliced into a bullet). A flag that proves
wrong costs one read and changes nothing. The prompt is Fable's
probe, verbatim (/data/scratch/ask7-1123/finder-probe-p.py): it reads statements and counts,
never words of the question, and names no type of question.

Never silent: a call that fails or whose reply cannot be read is ``not_checked`` with why,
logged, and the answer goes out as written."""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Sequence

from . import ask_patch, ask_refs
from .ask_check import _args, _evidence, _name

LOG = logging.getLogger("operator_api.ask")
FEATURE = "ask_cover"
MODEL_ENV = "PLX_ASK_COVER_MODEL"
MODEL = "claude-sonnet-5-5"
KINDS = ("A", "B", "C", "D")
EFFORT_ENV = "PLX_ASK_COVER_EFFORT"
EFFORT = "low"
EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
SECONDS_ENV = "PLX_ASK_COVER_SECONDS"
SECONDS = 15.0
MODE_ENV = "PLX_ASK_COVER_MODE"
MODE = "smart"
MODES = frozenset({"smart", "always", "background"})
_SQL_MAX_CHARS = 1200
_VALUES_MAX_CHARS = 800
_SCOPE_MAX_CHARS = 600
_COLUMNS_MAX_CHARS = 600
_ERROR_MAX_CHARS = 400
_COVERAGE_MAX_CHARS = 800
# Returned by a pre-warmed cover callable when its standby CLI process could not be used
# (e.g. died before use) so ``check`` falls back cleanly to a fresh ``call_for`` call.
WARM_FALLBACK: Any = object()

# High-risk universal, absence, or exclusivity phrasing that warrants a synchronous
# covering-read check when paired with filtered, grouped, or truncated reads. Everyday
# descriptive/ranking words ("total", "both", "largest", "top 5") or bare table-cell
# placeholders ("| none |") over complete, untruncated, zero-error, zero-untraced reads
# defer to the background cover pass.
_TABLE_LINE = re.compile(r"(?m)^\s*\|.*\|\s*$")
_RISK_CLAIMS = re.compile(
    r"\b(?:none\s+(?:of|were|was|are|is|have|has|found|exist|exists|remain|remains|show|shows)|"
    r"nothing\s+(?:owed|due|open|late|found|recorded|pending|received|shipped|scheduled|matched|matches|on\s+record|in\s+the\s+system)|"
    r"zero\s+(?:open|late|pending|overdue|unpaid|matching|records|orders|invoices|items|meetings|messages|emails|stock|on\s+hand)|"
    r"all\s+\d+\b|"
    r"only\s+(?:\d+|one|two|three|four|five)\b|"
    r"no\s+(?:matching|open|late|other|further|later|record|records|order|orders|invoice|invoices|mail|email|emails|message|messages|meeting|meetings|transcript|transcripts|price|prices|item|items|result|results|data|mention|mentions|reply|replies)|"
    r"not\s+(?:in\s+the\s+system|in\s+our\s+system|found|recorded|billed|paid|shipped|received|mentioned)|"
    r"most\s+overloaded)\b",
    re.I,
)
_SQL_FILTER_OR_AGG = re.compile(
    r"\b(?:where|group\s+by|limit|sum\s*\(|count\s*\(|avg\s*\(|min\s*\(|max\s*\(|having|filter\s*\()\b",
    re.I,
)
_DIRECT_COMPLETE_TOOLS = frozenset({
    "plx.object", "plx.open", "plx.find", "plx.timeline", "plx.around",
    "plx.process", "plx.my_open_work", "plx.my_work", "plx.read_document", "plx.read_web_link",
    "plx.insight", "plx.po_lifecycle", "plx.production", "plx.projects",
    "plx.purchase_order_package", "plx.party_relationship_brief",
    "plx.shipment_cost_package", "plx.pricing_catalog_brief",
})

# Deterministic anti-punt check (shared single source of truth with Assist): catch answers
# that confess they skipped captured files or ask the user to send a workbook/PDF already
# held in the capture store.
from operating.canonical_truth import PUNT_PATTERNS as _PUNT_PATTERNS


def punt_flags(text: str, events: Sequence[Mapping[str, Any]] = ()) -> list[dict[str, str]]:
    """Flag sentences where the draft punted on captured PDFs, workbooks, or attachments
    instead of opening them with ``plx.open``."""
    del events
    if not text or not _PUNT_PATTERNS.search(text):
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for a, b in ask_patch.spans(text):
        sent = text[a:b].strip()
        if not sent or sent in seen:
            continue
        if _PUNT_PATTERNS.search(sent):
            seen.add(sent)
            out.append({
                "kind": "A",
                "sentence": sent,
                "why": "The draft punted on captured files or attachments instead of opening them.",
                "would_settle": (
                    "Open the relevant email attachments, PDFs, or workbooks now with plx.open "
                    "(opened emails return `attachments` with short refs, and the `attachments` "
                    "and `sharepoint_files` SQL views list handles by name) and report the exact details."
                ),
            })
    return out


def handoff_stub_flags(text: str, events: Sequence[Mapping[str, Any]] = ()) -> list[dict[str, str]]:
    """Flag an empty drafting-desk placeholder stub (e.g. 'The drafting desk will draft it')
    when Ask already read data or never called ``plx.hand_off`` — ensuring concrete draft
    content (subject, recipients, and facts from the records) is returned."""
    from . import assistant_tools
    if not assistant_tools.is_handoff_stub(text):
        return []
    has_data_reads = bool(_evidence(events))
    if assistant_tools.handed_off(events) and not has_data_reads:
        return []
    spans = ask_patch.spans(text)
    sent = text[spans[0][0]:spans[0][1]].strip() if spans else str(text).strip()
    if not sent:
        return []
    return [{
        "kind": "A",
        "sentence": sent,
        "why": "The reply returned only a drafting-desk placeholder instead of concrete draft content.",
        "would_settle": (
            "Write the complete, ready-to-send draft directly in the answer (Subject, "
            "recipients, and exact facts, dates, and figures from the records you read) "
            "instead of referring to a drafting desk."
        ),
    }]


def currency_flags(text: str) -> list[dict[str, str]]:
    """Flag sentences with non-unit-price 3-4 decimal currency leaks (e.g. CA$67,898.7677)
    or bare ambiguous '$' amounts when an answer mixes multiple currencies (e.g. CAD and USD)."""
    over = ask_refs.overprecise_currency_amounts(text)
    bare = ask_refs.mixed_currency_bare_dollars(text)
    if not over and not bare:
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for a, b in ask_patch.spans(text):
        sent = text[a:b].strip()
        if not sent or sent in seen:
            continue
        bad_over = [tok for tok in over if tok in sent]
        bad_bare = [tok for tok in bare if tok in sent]
        if bad_over:
            seen.add(sent)
            out.append({
                "kind": "C",
                "sentence": sent,
                "why": ("Money total printed with more than 2 decimal places ("
                        + ", ".join(bad_over[:3]) + ")."),
                "would_settle": (
                    "Round money totals to 2 decimal places (keep 3-4 decimals only for "
                    "explicit per-unit prices or FX rates)."
                ),
            })
        elif bad_bare:
            seen.add(sent)
            out.append({
                "kind": "C",
                "sentence": sent,
                "why": ("Mixed-currency answer uses bare dollar figure(s) without currency code ("
                        + ", ".join(bad_bare[:3]) + ")."),
                "would_settle": (
                    "Label every dollar figure with its currency code (e.g. CAD or USD) when "
                    "both CAD and USD appear in the same answer."
                ),
            })
    return out


def _deterministic_flags(text: str, events: Sequence[Mapping[str, Any]] = ()) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for flag in [*punt_flags(text, events), *handoff_stub_flags(text, events),
                 *currency_flags(text)]:
        if flag["sentence"] not in seen:
            seen.add(flag["sentence"])
            out.append(flag)
    return out


def cover_mode(environ: Mapping[str, str] = os.environ) -> str:
    """Execution mode for ``ask_cover``: ``smart`` (default: sync only on high-risk
    universal/absence/aggregate/truncated/untraced answers, background otherwise),
    ``always`` (always sync), or ``background`` (never block the answer)."""
    raw = str(environ.get(MODE_ENV) or "").strip().lower()
    return raw if raw in MODES else MODE


def _is_schema_describe(name: str, args: Mapping[str, Any], event: Mapping[str, Any],
                        got: Mapping[str, Any]) -> bool:
    """True for a successful schema-only ``plx.sql {"describe": ...}`` read (holds no data
    rows, no filter, no party, and no count)."""
    if name != "plx.sql" or not args.get("describe"):
        return False
    if event.get("is_error") or got.get("error"):
        return False
    return not any(args.get(k) for k in ("sql", "measure", "record", "names", "chain"))


def needs_sync_check(printed: str, events: Sequence[Mapping[str, Any]],
                     untraced: Sequence[str] = ()) -> tuple[bool, str]:
    """Fast deterministic pre-screen deciding whether ``ask_cover`` should run
    synchronously before streaming finishes or asynchronously in the background.

    Sync runs whenever:
    - the answer contains any untraced figures;
    - any SQL or exact search read hit a limit, truncation, or error (excluding fuzzy
      ``meaning_continue`` / ``attachments_continue`` cursors when exact matches are complete);
    - the answer makes universal/absence/ranking/aggregate claims backed by filtered,
      grouped, or aggregated reads.
    """
    if untraced:
        return True, "untraced_figures"
    if headline_vs_table(printed):
        return True, "headline_count_vs_table"
    if punt_flags(printed, events):
        return True, "unopened_files_punt"
    if handoff_stub_flags(printed, events):
        return True, "handoff_stub"
    if currency_flags(printed):
        return True, "currency_formatting"
    ev_list = [e for e in _evidence(events) if not _args(e).get("page")]
    if not ev_list:
        return False, "no_reads"
    has_scoped_or_agg = False
    data_reads = 0
    for e in ev_list:
        args = _args(e)
        got = ask_refs._parsed(e.get("result"))
        got = got if isinstance(got, Mapping) else {}
        name = _name(e)
        if _is_schema_describe(name, args, e, got):
            continue
        data_reads += 1
        if e.get("is_error") or got.get("error"):
            return True, "read_error"
        if name == "plx.sql":
            prof = got.get("profile") if isinstance(got.get("profile"), Mapping) else {}
            if prof.get("limit_hit") or got.get("truncated"):
                return True, "sql_limit_or_truncated"
            sql_text = str(args.get("sql") or "")
            if (prof.get("grouped_by") or args.get("measure")
                    or _SQL_FILTER_OR_AGG.search(sql_text)):
                has_scoped_or_agg = True
        elif name == "plx.search":
            comp = got.get("completeness") if isinstance(got.get("completeness"), Mapping) else {}
            reason = str(comp.get("reason") or "")
            widened_only = reason in ("meaning_continue", "attachments_continue")
            if (comp.get("truncated") or comp.get("next_cursor")) and not widened_only:
                return True, "search_truncated"
            if args.get("since") or args.get("until") or args.get("participant") or args.get("sources"):
                has_scoped_or_agg = True
        elif name in _DIRECT_COMPLETE_TOOLS:
            if got.get("truncated") or got.get("partial") or got.get("next_cursor"):
                return True, "direct_read_truncated"
            if data_reads > 1:
                has_scoped_or_agg = True
        else:
            has_scoped_or_agg = True
    if data_reads == 0:
        return False, "no_reads"
    prose = _TABLE_LINE.sub(" ", str(printed or ""))
    if has_scoped_or_agg and _RISK_CLAIMS.search(prose):
        return True, "scoped_universal_or_aggregate"
    return False, "low_risk_reads_complete"


_BARE_INT = re.compile(r"(?<![\w.,/:-])(\d{1,6})(?![\w.,/:%-]|\s*%)")


def headline_vs_table(printed: str) -> bool:
    """Whether kind D must run before the answer goes out: the opening prose line states a
    whole number and a table of the answer holds a different number of rows, none of them
    that number (live 12-03: "1 open purchase orders are late" over a 4-row table went out
    unchecked, the smart mode's screen having no word of its risk list in it). Structure
    only (the table's rows, the number's digits): the check's model decides whether the
    sentence contradicts the table; this only makes it run in time."""
    lines = str(printed or "").splitlines()
    tables, rows, head = [], 0, None
    for line in lines + [""]:
        if _TABLE_LINE.match(line):
            if not re.fullmatch(r"\s*\|[\s:|-]+\|\s*", line):
                rows += 1
            continue
        if rows:
            tables.append(rows - 1)          # the header row is no data row
            rows = 0
        if head is None and line.strip() and not line.lstrip().startswith("#"):
            head = line
    counts = {n for n in tables if n > 0}
    if head is None or not counts:
        return False
    said = {int(n) for n in _BARE_INT.findall(head)}
    return bool(said) and not (said & counts)


def as_claims(flags: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Convert ``ask_cover`` flags into ``ask_check.Verdict`` claim entries so telemetry
    and answer payloads accurately report flagged claim counts."""
    out: list[dict[str, Any]] = []
    for f in flags:
        if not isinstance(f, Mapping):
            continue
        sentence = str(f.get("sentence") or "").strip()
        if not sentence:
            continue
        out.append({
            "claim": sentence,
            "verdict": "inconsistent" if f.get("kind") == "D" else "needs_cover",
            "cells": str(f.get("why") or "").strip(),
            "read": None,
            "would_settle": str(f.get("would_settle") or "").strip(),
            "kind": str(f.get("kind") or "A"),
        })
    return out


def model(environ: Mapping[str, str] = os.environ) -> str:
    """Model for the covering-read check (default ``claude-sonnet-5-5`` via ``PLX_ASK_COVER_MODEL``)."""
    return str(environ.get(MODEL_ENV) or "").strip() or MODEL


def cover_effort(environ: Mapping[str, str] = os.environ) -> Optional[str]:
    """Reasoning effort for the covering-read call (default ``low`` for fast JSON triage)."""
    raw = str(environ.get(EFFORT_ENV) or "").strip().lower()
    if raw == "default":
        return None
    return raw if raw in EFFORTS else EFFORT


def cover_seconds(environ: Mapping[str, str] = os.environ) -> float:
    """Timeout in seconds for the covering-read call (default 15 s)."""
    raw = str(environ.get(SECONDS_ENV) or "").strip()
    if not raw:
        return SECONDS
    try:
        val = float(raw)
        return val if val > 0 else SECONDS
    except ValueError:
        return SECONDS

PROMPT = """You check one answer a company data assistant wrote against a list of the reads it made. You have NO tools. For each read you get its statement or search, how many rows came back, and facts the host computed about it (limit reached, grouped by, how many rows each value of a column has). You do NOT get the rows.
Find only these four kinds of statement in the answer:
A. NONE / ALL / ONLY: the answer says something does not exist, was not found, or that all, every, only, none or both of some set are one way. It is BACKED only if a read's statement covers that whole set (its WHERE is no narrower than the claim, it did not stop at its own LIMIT) and its row count or value counts show it. Otherwise it is unbacked.
B. PARTY: the answer says rows (orders, invoices, items, messages) belong to a named customer or supplier. It is BACKED only if the read those rows came from filters on that party or shows the party per row. A read that selects by item, description or number alone, with no party filter and no party column, does not back it.
C. COUNT WITH A HIDDEN FILTER: the answer states a count or total as if of a whole set, and the read it comes from has an extra condition the sentence does not mention (an exclusion like <> or NOT, a date bound, a status), or another read in the list over the same set without that condition holds a different number.
D. SELF-CONTRADICTION: a sentence (most often the opening or a summary) states a count, verdict or conclusion that the answer's own table or list says otherwise: count the table's rows or verdicts yourself and compare. Reads are not needed for D.
Only flag genuine factual contradictions, unbacked absolute claims, wrong party attribution, or material missing exclusions. Do NOT flag wording/phrasing nitpicks, do NOT ask to repeat a measure definition or caveat already stated elsewhere in the answer, and do NOT flag a sentence if it already states the filter, subset, date range, mailbox/source coverage, search hedge ("I could find", "in what I searched"), or data-gap caveat (for example, "for the 23 orders with a required date", "111 of 112 open POs have no purchaser", or "in the captured mailboxes"), or if it accurately summarizes a complete, untruncated query result with no hidden exclusion. Treat exact_matches_complete (only meaning_continue or attachments_continue remaining) as a complete exact word match for that search.
Ignore everything else (wording, style, other figures, message content). Reply with ONLY a JSON object: {"flags": [{"kind": "A|B|C|D", "sentence": "<the answer's sentence, exact>", "why": "<what the read does not show, in plain words, short; no read numbers and no tool names>", "would_settle": "<the one read that would settle it>"}]}. An empty list is a good result."""


_SCOPE_HEDGE_RX = re.compile(
    r"\b(?:"
    r"i\s+could\s+find|"
    r"i\s+searched|"
    r"what\s+i\s+searched|"
    r"in\s+the\s+(?:captured|searched|linked)\b|"
    r"in\s+captured\b|"
    r"in\s+the\s+(?:mail|emails|messages|records|files)\s+i\b|"
    r"from\s+the\s+(?:records|reads|mail|emails|files)\s+i\b|"
    r"in\s+our\s+captured\b|"
    r"of\s+the\s+\d+\s+\w+\s+(?:checked|read|reviewed|shown|with\b)"
    r")",
    re.I,
)
_NITPICK_WHY_RX = re.compile(
    r"\b(?:stylistic|style\s+nit|tone|nitpick|minor\s+clarification|"
    r"more\s+precise\s+wording|slightly\s+imprecise\s+phrasing|purely\s+wording)\b",
    re.I,
)
_FACTUAL_WHY_RX = re.compile(
    r"\b(?:filter|where|exclud|exclusion|leaves?\s+out|left\s+out|omit|omitted|missing|"
    r"date\s+(?:bound|range|window)|since|until|period|window|source|mailbox|teams|sharepoint|"
    r"count|total|number|amount|row|rows|limit|truncat|subset|narrower|unbacked|"
    r"contradict|different|disagree|conflict|wrong|not\s+covered|never\s+read|not\s+searched)\b",
    re.I,
)
_DATE_MENTION_RX = re.compile(
    r"\b(?:20\d{2}|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|"
    r"since|until|from\s+\d|after|before|last\s+(?:week|month|year|\d+\s+days)|"
    r"past\s+\d+|this\s+(?:week|month|year)|date\s+(?:range|window|bound))\b",
    re.I,
)
_SQL_WHERE_RX = re.compile(r"\bwhere\b", re.I)
_DETERMINISTIC_WHYS = (
    "The draft punted on captured files or attachments",
    "The reply returned only a drafting-desk placeholder",
    "Money total printed with more than 2 decimal places",
    "Mixed-currency answer uses bare dollar figure(s)",
)


def _has_incomplete_or_error_read(events: Sequence[Mapping[str, Any]]) -> bool:
    for e in _evidence(events):
        args = _args(e)
        if args.get("page"):
            continue
        got = ask_refs._parsed(e.get("result"))
        got = got if isinstance(got, Mapping) else {}
        name = _name(e)
        if _is_schema_describe(name, args, e, got):
            continue
        if e.get("is_error") or got.get("error"):
            return True
        if got.get("next_offset") is not None:
            return True
        if name == "plx.sql":
            prof = got.get("profile") if isinstance(got.get("profile"), Mapping) else {}
            if prof.get("limit_hit") or got.get("truncated"):
                return True
        elif name == "plx.search":
            comp = got.get("completeness") if isinstance(got.get("completeness"), Mapping) else {}
            reason = str(comp.get("reason") or "")
            widened_only = reason in ("meaning_continue", "attachments_continue")
            if (comp.get("truncated") or comp.get("next_cursor")) and not widened_only:
                return True
        elif name in _DIRECT_COMPLETE_TOOLS:
            if got.get("truncated") or got.get("partial") or got.get("next_cursor"):
                return True
    return False


def _has_unmentioned_narrowing_filter(events: Sequence[Mapping[str, Any]], sentence: str) -> bool:
    """True when the session's reads were narrowed by a ``WHERE`` clause, ``since``/``until``
    date bound, ``participant``, or narrow ``sources`` subset that ``sentence`` does not
    acknowledge (so a hedged Kind A claim must NOT be silently dropped)."""
    low = sentence.lower()
    for e in _evidence(events):
        args = _args(e)
        if args.get("page"):
            continue
        got = ask_refs._parsed(e.get("result"))
        got = got if isinstance(got, Mapping) else {}
        name = _name(e)
        if _is_schema_describe(name, args, e, got):
            continue
        if name == "plx.sql":
            sql_text = str(args.get("sql") or "")
            if _SQL_WHERE_RX.search(sql_text) or args.get("filter"):
                return True
        elif name == "plx.search":
            if (args.get("since") or args.get("until")) and not _DATE_MENTION_RX.search(sentence):
                return True
            if args.get("participant"):
                part = str(args.get("participant") or "").strip().lower()
                if part and part not in low:
                    return True
            srcs = args.get("sources")
            if isinstance(srcs, list) and srcs:
                src_set = {str(s).lower() for s in srcs}
                # Narrow subset of sources (e.g. only graph_mail when claim says mail/Teams/files)
                if len(src_set) < 3:
                    if ("teams" in low and "teams" not in src_set) \
                            or (("file" in low or "sharepoint" in low) and "sharepoint" not in src_set) \
                            or (("mail" in low or "email" in low) and "graph_mail" not in src_set):
                        return True
    return False


_CAVEAT_ONLY_WHY_RX = re.compile(
    r"\b(?:could\s+mention|should\s+clarify|should\s+add\s+a\s+caveat|doesn'?t\s+repeat|"
    r"already\s+stated\s+elsewhere|might\s+be\s+clearer|add\s+a\s+disclaimer|"
    r"worth\s+noting|minor\s+omission|stylistic|style\s+nit|tone|nitpick|"
    r"more\s+precise\s+wording|slightly\s+imprecise\s+phrasing|purely\s+wording)\b",
    re.I,
)
_ABSOLUTE_CLAIM_RX = re.compile(
    r"(?:\b(?:all|every|none|nothing|only|zero|never|neither|both|entire|sole|0|"
    r"unpaid|unbilled|missing|without|no\s+\w+|does\s+not\s+exist|doesn'?t|hasn'?t|"
    r"haven'?t|wasn'?t|did\s+not\s+reply|not\s+(?:found|recorded|billed|paid|shipped|"
    r"received|in\s+the\s+system))\b|\b100\s*%)",
    re.I,
)


def actionable_flags(
    flags: Sequence[Mapping[str, Any]],
    events: Sequence[Mapping[str, Any]] = (),
    untraced: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Filter ``ask_cover`` flags down to genuine actionable factual defects before
    triggering a blocking ``cover_repair`` / ``sentence_patch`` turn.

    Always keeps:
    - deterministic defect flags (unopened-file punts, handoff stubs, currency formatting),
    - kind ``D`` (self-contradictions between headline/prose and table/list),
    - kind ``B`` (wrong party attribution),
    - ALL flags when ``untraced`` is non-empty or reads had limit_hit/truncation/next_offset/errors,
    - genuine kind ``A`` / ``C`` factual mismatches (unhedged absolute claims or material
      omitted filters/exclusions on totals).

    Drops style/caveat/disclaimer nitpicks and kind ``A`` flags on sentences that carry no
    absolute claim or are already hedged over complete, unnarrowed reads.
    """
    if not flags:
        return []
    incomplete_or_untraced = bool(untraced) or _has_incomplete_or_error_read(events)
    out: list[dict[str, Any]] = []
    for raw in flags:
        if not isinstance(raw, Mapping):
            continue
        kind = str(raw.get("kind") or "")
        sentence = str(raw.get("sentence") or "").strip()
        why = str(raw.get("why") or "").strip()
        if not sentence:
            continue
        # Deterministic flags, self-contradictions (D), and party errors (B) always stand.
        if kind in ("B", "D") or any(why.startswith(p) for p in _DETERMINISTIC_WHYS):
            out.append(dict(raw))
            continue
        # Any incomplete/truncated/errored read or untraced figure keeps EVERY flag intact.
        if incomplete_or_untraced:
            out.append(dict(raw))
            continue
        # Pure style/wording/caveat nitpicks ONLY when why cites no hard factual/filter defect.
        if (_NITPICK_WHY_RX.search(why) or _CAVEAT_ONLY_WHY_RX.search(why)) \
                and not _FACTUAL_WHY_RX.search(why):
            continue
        # Kind A without any absolute/absence wording is a non-actionable caveat nitpick
        # ONLY when why cites no hard factual/filter defect and reads had no unmentioned filter.
        if (kind == "A" and not _ABSOLUTE_CLAIM_RX.search(sentence)
                and not _FACTUAL_WHY_RX.search(why)
                and not _has_unmentioned_narrowing_filter(events, sentence)):
            continue
        # Kind A on an already-hedged sentence over complete, unnarrowed reads.
        if kind == "A" and _SCOPE_HEDGE_RX.search(sentence) \
                and not _has_unmentioned_narrowing_filter(events, sentence):
            continue
        out.append(dict(raw))
    return out


@dataclass
class Cover:
    status: str                       # checked | not_checked
    flags: list[dict[str, Any]] = field(default_factory=list)
    seconds: float = 0.0
    why: Optional[str] = None

    def line(self) -> str:
        """The one log line: counts and kinds only, never a sentence's words."""
        kinds: dict[str, int] = {}
        for f in self.flags:
            kinds[f["kind"]] = kinds.get(f["kind"], 0) + 1
        return json.dumps({"ask_cover": self.status, "flags": len(self.flags), "kinds": kinds,
                           "seconds": round(self.seconds, 1), "why": self.why})


def _values(profile: Mapping[str, Any]) -> str:
    out = []
    for col in profile.get("columns") or ():
        if isinstance(col, Mapping) and col.get("values"):
            out.append(f"{col.get('column')}: " + ", ".join(
                f"{json.dumps(v.get('cell'), default=str)} x{v.get('n')}"
                for v in col["values"] if isinstance(v, Mapping)))
    return " | ".join(out)


def _plain(value: Any) -> Any:
    return value.get("untrusted_text") if isinstance(value, Mapping) else value


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "\u2026"


def _card_body(event: Mapping[str, Any]) -> Optional[str]:
    """One read's body without its ``[read N]`` prefix (None for non-error schema-only
    ``describe`` reads)."""
    args = _args(event)
    got = ask_refs._parsed(event.get("result"))
    got = got if isinstance(got, Mapping) else {"raw": str(got)}
    name = _name(event)
    if _is_schema_describe(name, args, event, got):
        return None
    if name == "plx.sql":
        prof = got.get("profile") if isinstance(got.get("profile"), Mapping) else {}
        grouped = prof.get("grouped_by")
        stmt = _clip(str(args.get("sql") or json.dumps(args, default=str)), _SQL_MAX_CHARS)
        vals = _clip(_values(prof), _VALUES_MAX_CHARS) if prof else ""
        scope_val = _plain(got.get("scope"))
        scope_txt = _clip(str(scope_val), _SCOPE_MAX_CHARS) if scope_val is not None else None
        cols_val = got.get("columns")
        cols_txt = _clip(str(cols_val), _COLUMNS_MAX_CHARS) if cols_val is not None else None
        err_val = got.get("error") or got.get("raw")
        err_txt = _clip(str(err_val), _ERROR_MAX_CHARS) if err_val is not None else None
        return (f"plx.sql {stmt}\n"
                f"   scope: {scope_txt}\n"
                f"   rows: {prof.get('rows', got.get('row_count'))}; columns: {cols_txt}; "
                f"limit reached: {prof.get('limit_hit')}; grouped by: {grouped}; "
                f"error: {err_txt}\n"
                f"   value counts: {vals or 'none computed'}")
    docs = got.get("documents") or got.get("opened") or []
    searched = got.get("searched") if isinstance(got.get("searched"), Mapping) else {}
    comp = got.get("completeness") if isinstance(got.get("completeness"), Mapping) else {}
    widened = searched.get("widened")
    reason = str(comp.get("reason") or "")
    exact_note = ""
    if reason in ("meaning_continue", "attachments_continue"):
        exact_note = f"; exact_matches_complete (exact_returned: {comp.get('returned', 0)}, cursor only continues {reason})"
    widened_line = f"\n   widened: {_clip(str(widened), 300)}" if widened else ""
    cov_txt = _clip(json.dumps(got.get("coverage") or got.get("completeness"), default=str),
                    _COVERAGE_MAX_CHARS)
    err_val = got.get("error")
    err_txt = _clip(str(err_val), _ERROR_MAX_CHARS) if err_val is not None else None
    return (f"{name} {_clip(json.dumps(args, default=str), _SQL_MAX_CHARS)}\n"
            f"   returned: {len(docs)}{exact_note}; coverage: "
            f"{cov_txt}; "
            f"error: {err_txt}{widened_line}")


def card(number: int, event: Mapping[str, Any]) -> str:
    """One read as the check sees it: its statement or arguments and the host's facts about
    its result, never the rows."""
    body = _card_body(event)
    if body is None:
        args = _args(event)
        return (f"[read {number}] plx.sql {_clip(json.dumps(args, default=str), _SQL_MAX_CHARS)}\n"
                "   scope: None\n   rows: None; columns: None; limit reached: None; "
                "grouped by: None; error: None\n   value counts: none computed")
    return f"[read {number}] {body}"


def build_cards(events: Sequence[Mapping[str, Any]]) -> list[str]:
    """Deduplicated, compact ``[read N]`` cards for all non-page, non-describe evidence
    reads in ``events``."""
    out: list[str] = []
    seen: set[str] = set()
    for e in _evidence(events):
        if _args(e).get("page"):
            continue
        body = _card_body(e)
        if body is None or body in seen:
            continue
        seen.add(body)
        out.append(f"[read {len(out)}] {body}")
    return out


def task_body(question: str, answer: str, events: Sequence[Mapping[str, Any]],
              untraced: Sequence[str] = (), *,
              prebuilt_cards: Optional[Sequence[str]] = None) -> str:
    """Dynamic per-answer input for the covering-read check (sent on stdin while ``PROMPT``
    travels in ``--system-prompt`` for prompt-cache reuse)."""
    # a page of a result already listed is that read again (same statement, more rows)
    cards = list(prebuilt_cards) if prebuilt_cards is not None else build_cards(events)
    extra = (f"\n\nUNTRACED FIGURES (check whether backed by the reads): "
             f"{json.dumps(list(untraced)[:20], default=str)}" if untraced else "")
    return (f"QUESTION: {question}\n\nANSWER:\n{answer}{extra}\n\nREADS:\n"
            + "\n".join(cards))


def task(question: str, answer: str, events: Sequence[Mapping[str, Any]],
         untraced: Sequence[str] = (), *,
         prebuilt_cards: Optional[Sequence[str]] = None) -> str:
    return PROMPT + "\n\n" + task_body(question, answer, events, untraced=untraced,
                                       prebuilt_cards=prebuilt_cards)


class Unreadable(ValueError):
    pass


def parse(reply: str) -> list[dict[str, Any]]:
    body = str(reply or "")
    body = body[body.find("{"):body.rfind("}") + 1]
    try:
        got = json.loads(body)
    except ValueError:
        raise Unreadable("the reply is not JSON") from None
    flags = got.get("flags") if isinstance(got, Mapping) else None
    if not isinstance(flags, list):
        raise Unreadable("the reply has no flags list")
    out = []
    for f in flags:
        if not isinstance(f, Mapping) or f.get("kind") not in KINDS \
                or not str(f.get("sentence") or "").strip():
            raise Unreadable("a flag that is not of the kinds asked for")
        out.append({"kind": f["kind"], "sentence": str(f["sentence"]).strip(),
                    "why": str(f.get("why") or "").strip(),
                    "would_settle": str(f.get("would_settle") or "").strip()})
    return out


def call_for(asker: Any) -> Callable[[str], Optional[str]]:
    """The one call, no tools, bounded time, low effort, and static ``PROMPT`` in
    ``--system-prompt`` for prompt-cache reuse."""
    from operating import humanize
    return humanize.rewriter(binary=getattr(asker, "claude_bin", "claude") or "claude",
                             model=model(), seconds=cover_seconds(), feature=FEATURE,
                             effort=cover_effort(), system_prompt=PROMPT,
                             caller="operator_api.ask_cover")


def check(asker: Any, question: str, answer: str, events: Sequence[Mapping[str, Any]], *,
          call: Optional[Callable[[str], Optional[str]]] = None,
          untraced: Sequence[str] = (),
          prebuilt_cards: Optional[Sequence[str]] = None,
          warm_call: Optional[Callable[[str], Any]] = None) -> Cover:
    """The flags for ``answer`` (as the session wrote it). Any failure is ``not_checked``
    with why, logged, never raised."""
    started = time.monotonic()
    punts = _deterministic_flags(answer, events)
    custom = call or getattr(asker, "_cover_call", None)
    why = None
    try:
        fallback_fn: Optional[Callable[[str], Optional[str]]] = None

        def _fallback() -> Callable[[str], Optional[str]]:
            nonlocal fallback_fn
            if fallback_fn is None:
                fallback_fn = custom or call_for(asker)
            return fallback_fn

        prompt = (task(question, answer, events, untraced=untraced, prebuilt_cards=prebuilt_cards)
                  if custom is not None
                  else task_body(question, answer, events, untraced=untraced,
                                 prebuilt_cards=prebuilt_cards))
        for attempt in (1, 2):    # one retry of an unreadable reply
            reply: Any
            if attempt == 1 and custom is None and warm_call is not None:
                reply = warm_call(prompt)
                if reply is WARM_FALLBACK:
                    reply = _fallback()(prompt)
            else:
                reply = _fallback()(prompt)
            if reply is None:
                why = "no reply"
                break
            try:
                parsed = parse(reply)
                if punts:
                    existing = {f["sentence"] for f in parsed}
                    parsed = [p for p in punts if p["sentence"] not in existing] + parsed
                return Cover("checked", parsed, time.monotonic() - started)
            except Unreadable:
                why = "could not read its reply"
    except Exception as exc:  # noqa: BLE001 - said as not checked, logged by type
        why = f"could not run ({type(exc).__name__})"
    if punts:
        return Cover("checked", punts, time.monotonic() - started)
    LOG.warning(json.dumps({"ask_cover_failed": why}))
    return Cover("not_checked", [], time.monotonic() - started, why)


def sentences(printed: str, cover: Cover) -> list[Mapping[str, Any]]:
    """The listed sentences the answer really holds, each flag with the sentence as the
    answer has it (the check read the answer as the person reads it, references printed). A
    quoted sentence not found is skipped and logged: nothing is flagged on a guess."""
    out = []
    for f in cover.flags:
        at = ask_patch.find(printed, f["sentence"])
        if at is None:
            LOG.info(json.dumps({"ask_cover_unplaced": f["kind"]}))
            continue
        out.append({**f, "sentence": printed[at[0]:at[1]].strip()})
    return out


def patches(written: str, printed: str, cover: Cover,
            events: Sequence[Mapping[str, Any]] = ()
            ) -> tuple[list[ask_patch.Patch], list[dict[str, Any]]]:
    """Map ``cover`` flags (quoted from ``printed``) onto exact ``(start, end)`` spans in
    ``written`` (raw session text with ``{{refs}}`` and chart fences intact).
    Returns ``(matched_patches, unplaced_flags)``."""
    flags = sentences(printed, cover)
    if not flags:
        return [], []
    spans = ask_patch.spans(written)
    rendered_spans: Optional[list[tuple[int, int, str]]] = None
    reasons: dict[tuple[int, int], list[str]] = {}
    asks: dict[tuple[int, int], list[str]] = {}
    kinds_by_span: dict[tuple[int, int], list[str]] = {}
    unplaced: list[dict[str, Any]] = []
    for f in flags:
        quoted = " ".join(str(f["sentence"] or "").split())
        at = ask_patch.find(written, quoted)
        if at is None and events:
            if rendered_spans is None:
                rendered_spans = [
                    (a, b, " ".join(ask_refs.print_refs(written[a:b], events)[0].split()))
                    for a, b in spans
                ]
            for a, b, s in rendered_spans:
                if quoted == s:
                    at = (a, b)
                    break
            if at is None:
                for a, b, s in rendered_spans:
                    if quoted in s:
                        at = (a, b)
                        break
            if at is None:
                for i, (a, b, s) in enumerate(rendered_spans):
                    if len(s) > 12 and s in quoted:
                        end_b = b
                        j = i
                        while j + 1 < len(rendered_spans):
                            na, nb, ns = rendered_spans[j + 1]
                            gap = written[end_b:na]
                            if "\n\n" in gap or "\r\n\r\n" in gap:
                                break
                            if ns and ns in quoted:
                                end_b = nb
                                j += 1
                            else:
                                break
                        at = (a, end_b)
                        break
        if at is None:
            unplaced.append(dict(f))
            continue
        reasons.setdefault(at, []).append(f["why"] or "goes beyond what the reads cover")
        if f.get("kind"):
            kinds_by_span.setdefault(at, []).append(str(f["kind"]))
        if f["would_settle"]:
            asks.setdefault(at, []).append(f["would_settle"])
    out = [
        ask_patch.Patch(
            a, b, written[a:b],
            "; ".join(dict.fromkeys(reasons[(a, b)])),
            "; ".join(dict.fromkeys(asks.get((a, b), ()))),
            tuple(dict.fromkeys(kinds_by_span.get((a, b), ()))),
        )
        for (a, b) in sorted(reasons)
    ]
    return out, unplaced


def patch_message(patched: Sequence[ask_patch.Patch]) -> str:
    """Targeted sentence-patch turn for ``ask_cover`` flags (PLAN-A2: patch only the
    flagged sentence(s), never rewrite the whole answer or regenerate chart blocks)."""
    return ask_patch.message(
        patched,
        "A check of your answer against what you read lists these sentences: each says "
        "something wider than the reading behind it covers, or something your own table or "
        "list in the answer contradicts.",
        "For each numbered sentence, narrow it to state only what your existing reads cover "
        "and make it agree with your own table or list, or run at most one quick read if "
        "needed to settle it. Give every figure as a "
        "reference to the result it comes from ({{...}}), formatting money totals to 2 "
        "decimal places (keep 3-4 decimals only for unit prices/rates) and naming currency "
        "(CAD/USD) on every dollar figure when currencies are mixed. Write only the replacement "
        "sentence itself (preserve any leading bullet/indent, keep markdown bold balanced, "
        "never repeat a sentence that already appears before or after it, and obey any "
        "user-requested bullet/length cap without adding sub-bullets): never frame it as a "
        "revision or update, never mention checking, verifying, an earlier draft, or say "
        "'still holds' / 'unchanged', and never mention checks, reads, tools, or handles. "
        "Do not drop requested line-item details or recommendations, and never leave a "
        "section heading empty. Do not rewrite the rest of your answer or any charts.",
    )


STANDS = "stands"

# Opening phrases that signal a cover-rewritten reply leaked revision/update meta-commentary
# or draft-referencing follow-up fragments instead of writing a standalone answer for the reader.
_META_OPENINGS: tuple[str, ...] = (
    "i've rewritten",
    "i have rewritten",
    "i've updated",
    "i have updated",
    "i've revised",
    "i have revised",
    "i've rechecked",
    "i have rechecked",
    "i've re-checked",
    "i have re-checked",
    "i've now checked",
    "i have now checked",
    "i've checked",
    "i have checked",
    "i checked",
    "i just checked",
    "i've also checked",
    "i have also checked",
    "i've verified",
    "i have verified",
    "i verified",
    "i've confirmed",
    "i have confirmed",
    "i rechecked",
    "i re-checked",
    "short update:",
    "brief update:",
    "quick update:",
    "update:",
    "correction:",
    "quick correction:",
    "one correction:",
    "follow-up correction:",
    "second pass",
    "on a second pass",
    "after reading the rest",
    "after checking",
    "after verifying",
    "after rechecking",
    "after re-checking",
    "having checked",
    "having verified",
    "having re-read",
    "having reread",
    "updated answer",
    "revised answer",
    "corrected answer",
    "here is the updated",
    "here is the revised",
    "here is the corrected",
    "here's the updated",
    "here's the revised",
    "here's the corrected",
    "what changed:",
    "nothing changed",
    "no change to",
    "only one thing changed",
    "my earlier",
    "my previous",
    "in my earlier",
    "in my previous",
    "from my earlier",
    "from my previous",
    "the earlier answer",
    "the previous answer",
    "the earlier draft",
    "the previous draft",
    "the original answer",
    "the first answer",
    "as noted previously",
    "as noted earlier",
    "as noted above",
    "as i noted",
    "as i said before",
    "as i said earlier",
    "as stated earlier",
    "as stated previously",
    "as mentioned earlier",
    "as mentioned previously",
    "everything else in my earlier",
    "everything else in the earlier",
    "everything else in my previous",
    "everything else still holds",
    "everything else remains unchanged",
    "everything else is unchanged",
    "the rest of my earlier",
    "the rest of the earlier",
    "the rest of my previous",
    "the rest of the answer",
    "still holds as written",
    "still holds for the rest",
    "still holds —",
    "still holds.",
    "this still holds as written",
    "that still holds as written",
    "it still holds as written",
    "unchanged from before",
    "unchanged from my",
    "unchanged from the earlier",
    "unchanged from the previous",
    "the step that records a question's parts",
    "nothing was left unread",
    "there was only one part to this question",
    "there is only one part to this question",
    "i couldn't use the tool for listing the parts",
    "i could not use the tool for listing the parts",
    "the tool for listing the parts",
    "so i split the question myself",
    "i split the question myself",
)

_EMAIL_DRAFT_HEAD = re.compile(
    r"(?i)^(?:\*\*subject:\*\*|subject:|to:|from:|(?:hi|dear|hello)\s+[A-Z][\w.-]*(?:\s+[A-Z][\w.-]*)?[,:])"
)

_META_PHRASES = re.compile(
    r"(?:"
    r"\bmatch(?:es|ed|ing)?\s+what\s+i\s+(?:said|wrote|reported|listed|stated)\b|"
    r"\b(?:my\s+(?:earlier|previous|prior|initial|original|first)\s+"
    r"(?:answer|reply|response|draft|prep|summary|table|list|breakdown|note|pass|version)|"
    r"the\s+(?:earlier|previous|prior|initial|original|first)\s+"
    r"(?:answer|draft\s+answer|reply|response))\b|"
    r"\bas\s+i\s+(?:said|wrote|noted|mentioned|stated)\s+(?:before|earlier|previously)\b|"
    r"\bas\s+(?:noted|stated|mentioned)\s+(?:previously|earlier)\b|"
    r"\b(?:everything\s+else|the\s+rest(?:\s+of\s+(?:my|the)\s+(?:earlier|previous|prior)?\s*"
    r"(?:answer|reply|prep|summary|table|list|response)?)?)\s+"
    r"(?:still\s+holds?|remains?\s+unchanged|is\s+unchanged|stands?)\b|"
    r"\b(?:still\s+holds?\s+(?:as\s+written|for\s+the\s+rest|from\s+(?:before|earlier))|"
    r"unchanged\s+from\s+(?:before|earlier|my\s+(?:earlier|previous)))\b|"
    r"\bi(?:'ve|\s+have)?\s+(?:now\s+)?(?:re-?checked|checked|verified|confirmed)\s+"
    r"(?:the\s+(?:rest|remaining|full|other|all)|again|back|those|them|it)\b|"
    r"\b(?:the\s+)?(?:ranking|list|totals?|numbers?|counts?|answer|summary|conclusion)\s+"
    r"(?:is|are|remains?)\s+unchanged\b"
    r"(?:\s+from\s+(?:before|earlier|my\s+(?:earlier|previous))"
    r"|(?![ \t]+(?:from|since|after|before|when|whether|across|over|between|for|in|"
    r"vs\.?|versus|compared\s+to)\b))|"
    r"\bthings?\s+changed:|changes?\s+made:|"
    r"\bnothing\s+was\s+left\s+unread|"
    r"\brecords\s+a\s+question's\s+parts\s+isn't\s+available|"
    r"\bthere\s+(?:was|is)\s+only\s+one\s+part\s+to\s+this\s+question\b|"
    r"\bboth\s+readings?\s+i\s+took\s+(?:had\s+)?already\s+covered\b|"
    r"\bso\s+there\s+was\s+nothing\s+new\s+to\s+read\b|"
    r"\bi\s+(?:couldn't|could\s+not|was\s+unable\s+to)\s+use\s+the\s+tool\s+for\s+listing\s+(?:the\s+)?parts\b|"
    r"\bso\s+i\s+split\s+the\s+question\s+(?:myself\s+)?into\b"
    r")",
    re.I,
)

# Deterministic detector for leaked internal plx.legs / parts-splitting / reading-mechanics
# self-talk sentences (never matches business records or operational facts).
_PLANNING_SELF_TALK_RX = re.compile(
    r"(?:"
    r"\bthere\s+(?:was|is)\s+only\s+one\s+part\s+to\s+this\s+question\b|"
    r"\bboth\s+readings?\s+i\s+took\s+(?:had\s+)?already\s+covered\b|"
    r"\bthere\s+was\s+nothing\s+new\s+to\s+read\b|"
    r"\bi\s+(?:couldn't|could\s+not|was\s+unable\s+to)\s+use\s+the\s+tool\s+for\s+listing\s+(?:the\s+)?parts\b|"
    r"\bthe\s+tool\s+for\s+listing\s+(?:the\s+)?parts\b|"
    r"\bthe\s+step\s+that\s+records\s+a\s+question's\s+parts\b|"
    r"\b(?:so\s+)?i\s+split\s+the\s+question\s+(?:myself\s+)?into\b|"
    r"\bi\s+then\s+read\s+the\s+(?:email|mail|teams)\s+threads?\s+in\s+full\s+instead\s+of\s+relying\s+on\s+previews\b|"
    r"\bnothing\s+was\s+left\s+unread\b|"
    r"\bplx\.legs\b"
    r")",
    re.I,
)


def strip_planning_preamble(text: str) -> tuple[str, int]:
    """Deterministically strip leaked internal ``plx.legs`` / parts-splitting / reading-
    mechanics self-talk sentences or paragraphs from ``text`` without touching business facts,
    tables, or fenced code blocks. Never returns empty text if ``text`` had non-empty content."""
    raw = str(text or "")
    if not raw.strip() or not _PLANNING_SELF_TALK_RX.search(raw):
        return raw, 0
    removed = 0
    out_blocks: list[str] = []
    # Preserve fenced blocks (3+ backticks) untouched while processing prose paragraphs
    parts = re.split(r"(```+.*?(?:```+|$))", raw, flags=re.S)
    for idx, chunk in enumerate(parts):
        if idx % 2 == 1:
            out_blocks.append(chunk)
            continue
        paras = re.split(r"(\n[ \t]*\n)", chunk)
        rebuilt: list[str] = []
        for p_idx, para in enumerate(paras):
            if p_idx % 2 == 1:
                rebuilt.append(para)
                continue
            if not para.strip() or para.lstrip().startswith("|") or not _PLANNING_SELF_TALK_RX.search(para):
                rebuilt.append(para)
                continue
            kept_lines: list[str] = []
            for line in para.splitlines():
                if not line.strip() or line.lstrip().startswith("|") or not _PLANNING_SELF_TALK_RX.search(line):
                    kept_lines.append(line)
                    continue
                sents = ask_patch.spans(line)
                if not sents:
                    removed += 1
                    continue
                kept_s: list[str] = []
                for a, b in sents:
                    seg = line[a:b].strip()
                    if _PLANNING_SELF_TALK_RX.search(seg):
                        removed += 1
                    else:
                        kept_s.append(seg)
                if kept_s:
                    kept_lines.append(" ".join(kept_s))
            joined_para = "\n".join(kept_lines).strip()
            if joined_para:
                rebuilt.append(joined_para)
        cleaned_chunk = "".join(rebuilt)
        cleaned_chunk = re.sub(r"\n{3,}", "\n\n", cleaned_chunk)
        out_blocks.append(cleaned_chunk)
    final = "".join(out_blocks).strip()
    if not final:
        return raw, 0
    return final, removed

_PRIOR_REF_RX = re.compile(
    r"\b(?:listed\s+above|shown\s+above|noted\s+above|stated\s+above|covered\s+above|"
    r"confirmed\s+above|as\s+noted\s+earlier|as\s+stated\s+earlier|as\s+mentioned\s+earlier|"
    r"as\s+noted\s+previously|as\s+stated\s+previously|as\s+before|"
    r"already\s+listed|already\s+shown|already\s+covered|"
    r"everything\s+else|the\s+rest\s+of\s+(?:my|the)\s+(?:earlier|previous|answer|prep|table|list)|"
    r"still\s+holds?\s+(?:as\s+written|for\s+the\s+rest)|"
    r"unchanged\s+from\s+(?:before|earlier|my\s+(?:earlier|previous))|"
    r"stands?\s+as\s+written)\b",
    re.I,
)
_BULLET_LINE_RX = re.compile(r"(?m)^[ \t]*(?:[-*+]|\d+[.)])[ \t]+\S")
_HEADING_LINE_RX = re.compile(
    r"(?m)^[ \t]*(?:#{1,6}[ \t]+\S|\*\*[^*\n]{1,120}?:?\*\*:?[ \t]*$)"
)

STANDALONE_RETRY = (
    "Your previous reply opened with revision/update commentary or returned only a short "
    "follow-up fragment instead of a complete standalone answer. Write the complete, "
    "self-contained answer again for the person as if answering their question for the "
    "first time — include every section, table, and bullet in full, never mention "
    "checking, verifying, an earlier draft, or say 'still holds' / 'unchanged', and "
    "never mention checks, reads, search passes, cursors, or filtering steps."
)


def meta_framing(text: str) -> bool:
    """True when ``text`` opens with or leads with meta-revision, verification narration,
    or draft-referencing follow-up framing (e.g. 'I've now checked... match what I said
    before', 'The ranking is unchanged', 'Everything else in my earlier prep still holds').
    Skips email/message draft bodies opening with ``Subject:`` or a greeting header."""
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    if not lines:
        return False
    if any(_EMAIL_DRAFT_HEAD.match(ln) for ln in lines[:3]):
        return False
    norm = lines[0].lstrip("#*_>`- ").casefold()
    if any(norm.startswith(prefix) for prefix in _META_OPENINGS):
        return True
    head = " ".join(lines[:6])
    return bool(_META_PHRASES.search(head))


def is_truncated_fragment(original: str, candidate: str) -> bool:
    """True when a whole-answer rewrite collapsed a substantial structured answer (holding
    tables, multiple headings, or bullet lists) into a severely truncated fragment
    (< 35% of original length) that references prior content (meta-framing or explicit
    prior-reference phrase). Never flags a clean standalone zero-row correction."""
    orig = str(original or "").strip()
    cand = str(candidate or "").strip()
    if len(orig) < 250 or not cand:
        return False
    if len(cand) >= 0.35 * len(orig):
        return False
    orig_has_table = bool(_TABLE_LINE.search(orig))
    orig_headings = len(_HEADING_LINE_RX.findall(orig))
    orig_bullets = len(_BULLET_LINE_RX.findall(orig))
    orig_structured = orig_has_table or orig_headings >= 2 or orig_bullets >= 3
    if not orig_structured:
        return False
    return bool(meta_framing(cand) or _PRIOR_REF_RX.search(cand))


def message(flags: Sequence[Mapping[str, Any]]) -> str:
    """The turn that sends the flags back. The session writes the whole answer again (the
    host never writes into it): every flagged sentence corrected from the read that settles
    it, every other sentence as it was. ``stands`` alone: every flag proved wrong, the
    answer stays as it is."""
    lines = ["A check of your answer against what you read lists these sentences: each says "
             "something wider than the reading behind it covers."]
    for n, f in enumerate(flags, 1):
        lines.append(f'{n}. "{f["sentence"]}"\n   Why: {f["why"]}'
                     + (f'\n   Settle it with: {f["would_settle"]}' if f["would_settle"] else ""))
    lines.append("For each one run the read that settles it. Then write the complete answer "
                 "again for the person as a standalone reply, as if answering their question "
                 "for the first time: each of these sentences corrected, or kept where the "
                 "read shows it holds, every other sentence as it was. Write the complete, "
                 "self-contained answer as if answering the user for the first time — never "
                 "mention checking, verifying, an earlier draft, or say 'still holds' / "
                 "'unchanged' (the person never saw the earlier draft, so every section, "
                 "table, and bullet must appear in full). Give every figure as a "
                 "reference to the result it comes from, formatting money totals to 2 decimal "
                 "places (keep 3-4 decimals only for unit prices/rates) and naming currency "
                 "(CAD/USD) on every dollar figure when currencies are mixed. Write only the "
                 "answer: never frame it as a revision, update, or diff (no \"I've rewritten\", "
                 "\"I've now checked\", \"Updated answer\", \"Short update\", \"The ranking is "
                 "unchanged\", or \"Three things changed\"), no mention of this check, "
                 "of reads, search passes, cursors, filtering steps, reading mechanics, parts, "
                 "tools, handles or references, and nothing about what you did to produce it. "
                 f"If every sentence holds as written, reply with the single word {STANDS}.")
    return "\n".join(lines)
