"""Ask optionality catalog, slash-command parser, and HTTP API for Workbench Ask.

Dynamically aggregates Ask capabilities from the live backend registries so the UI,
external MCP tools (including Genie MCP), and Ask routing stay aligned:

- Ask Modes (`auto`, `fast`, `deep`, `builder`, `action`)
- Slash Commands (`/brief`, `/excel`, `/memo`, `/compare`, `/po`, `/customer`,
  `/supplier`, `/meeting`, `/chase`, `/switch`, `/sql`, `/chart`, `/draft`,
  `/playbook`, `/mcp`)
- Playbooks & Skills across Purchasing, Sales, Quality, Operations, Finance, Exec
  (combining case playbooks from ``operating.playbooks``, operational alert playbooks
  from ``operating.alert_playbooks``, template kinds from ``operator_api.templates``,
  and governed measures from ``operating.measures``)
- MCP & enterprise data sources (`erp`, `mission_control`, `portal`, `mail`,
  `teams`, `sharepoint`, `meetings`, `genie_mcp`)
- Multi-view Display Formats (`brief`, `table`, `chart`, `cards`, `timeline`, `evidence`)
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Mapping, Optional, Sequence

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from .auth import Reader

ASK_MODES: tuple[dict[str, Any], ...] = (
    {
        "id": "auto",
        "label": "Auto",
        "short_label": "Auto",
        "description": "Adapts depth, sources, and formatting to the question automatically.",
        "latency_hint": "Adaptive",
        "default_sources": [
            "erp",
            "mission_control",
            "portal",
            "mail",
            "teams",
            "sharepoint",
            "meetings",
            "genie_mcp",
        ],
        "supports_writes": False,
        "builder": False,
    },
    {
        "id": "fast",
        "label": "Fast",
        "short_label": "Fast",
        "description": "Snappy single-hop lookup for governed measures, SQL, and exact records.",
        "latency_hint": "Low latency",
        "default_sources": ["erp", "portal", "genie_mcp"],
        "supports_writes": False,
        "builder": False,
    },
    {
        "id": "deep",
        "label": "Deep Research",
        "short_label": "Deep",
        "description": (
            "Thorough cross-system investigation across ERP, Mail, Teams, SharePoint, "
            "Meetings, and PDFs with reconciled citations."
        ),
        "latency_hint": "Thorough",
        "default_sources": [
            "erp",
            "mission_control",
            "portal",
            "mail",
            "teams",
            "sharepoint",
            "meetings",
            "genie_mcp",
        ],
        "supports_writes": False,
        "builder": False,
    },
    {
        "id": "builder",
        "label": "Builder",
        "short_label": "Builder",
        "description": (
            "Generates structured Excel trackers, Word memos, PowerPoint decks, CSV files, "
            "and template-filled deliverables."
        ),
        "latency_hint": "Artifact generation",
        "default_sources": ["erp", "portal", "sharepoint", "genie_mcp"],
        "supports_writes": False,
        "builder": True,
    },
    {
        "id": "action",
        "label": "Action",
        "short_label": "Action",
        "description": (
            "Drafts supplier chases, customer notices, Teams notes, and switch proposals "
            "for explicit review before sending."
        ),
        "latency_hint": "Approval required",
        "default_sources": ["erp", "portal", "mail", "teams", "meetings"],
        "supports_writes": True,
        "builder": False,
    },
)

DISPLAY_FORMATS: tuple[dict[str, str], ...] = (
    {
        "id": "brief",
        "label": "Brief",
        "description": "Executive summary with grounded takeaways and key numbers.",
        "best_for": "Status questions, variance explanations, and handoffs",
    },
    {
        "id": "table",
        "label": "Table",
        "description": "Interactive table with live filtering, column sorting, CSV and Markdown copy.",
        "best_for": "Lists of POs, orders, invoices, lots, and SQL outputs",
    },
    {
        "id": "chart",
        "label": "Chart",
        "description": "Visual bar, line, or distribution view derived from numeric columns or specs.",
        "best_for": "Trends, period comparisons, and category breakdowns",
    },
    {
        "id": "cards",
        "label": "Cards",
        "description": "Scannable record and metric tiles for rapid review and triage.",
        "best_for": "Multi-record comparisons and account summaries",
    },
    {
        "id": "timeline",
        "label": "Timeline",
        "description": "Chronological view of promise dates, receipts, emails, and milestones.",
        "best_for": "Late orders, shipment slippage, and case chronology",
    },
    {
        "id": "evidence",
        "label": "Evidence",
        "description": "Raw citations, SQL statements, handle links, and verification state.",
        "best_for": "Audit trails and strict source checking",
    },
)

MCP_SOURCES: tuple[dict[str, Any], ...] = (
    {
        "id": "erp",
        "label": "ERP (BC & Sage)",
        "short_label": "ERP",
        "group": "Core systems",
        "description": "Purchase orders, sales orders, receipts, invoices, items, and postings.",
        "default_enabled": True,
        "read_only": True,
        "tools": ["plx.find", "plx.object", "plx.around", "plx.sql"],
    },
    {
        "id": "mission_control",
        "label": "Mission Control",
        "short_label": "MC",
        "group": "Core systems",
        "description": "Production schedule, assembly orders, component allocation, and floor holds.",
        "default_enabled": True,
        "read_only": True,
        "tools": ["plx.find", "plx.object", "plx.investigate"],
    },
    {
        "id": "portal",
        "label": "Workbench Portal",
        "short_label": "Portal",
        "group": "Core systems",
        "description": "Operational workflows, QC releases, supplier portal state, and receiving.",
        "default_enabled": True,
        "read_only": True,
        "tools": ["plx.find", "plx.object", "plx.timeline"],
    },
    {
        "id": "mail",
        "label": "Outlook Mail",
        "short_label": "Mail",
        "group": "Comms",
        "description": "Reader-scoped supplier and customer email threads plus attachments.",
        "default_enabled": True,
        "read_only": True,
        "tools": ["plx.search", "plx.object"],
    },
    {
        "id": "teams",
        "label": "Microsoft Teams",
        "short_label": "Teams",
        "group": "Comms",
        "description": "Reader-scoped channel discussions, escalations, and internal replies.",
        "default_enabled": True,
        "read_only": True,
        "tools": ["plx.search", "plx.timeline"],
    },
    {
        "id": "sharepoint",
        "label": "SharePoint Docs",
        "short_label": "SharePoint",
        "group": "Docs",
        "description": "SOPs, COAs, quotes, spec sheets, and indexed PDF/Office files.",
        "default_enabled": True,
        "read_only": True,
        "tools": ["plx.search", "plx.object"],
    },
    {
        "id": "meetings",
        "label": "Meetings & Notes",
        "short_label": "Meetings",
        "group": "Docs",
        "description": "Attended call transcripts, action commitments, and follow-up digests.",
        "default_enabled": True,
        "read_only": True,
        "tools": ["plx.search", "plx.timeline"],
    },
    {
        "id": "genie_mcp",
        "label": "Databricks Genie MCP",
        "short_label": "Genie MCP",
        "group": "Analytics",
        "description": "Governed KPIs, variance drivers, period comparisons, and forecasts.",
        "default_enabled": True,
        "read_only": True,
        "tools": [
            "genie_list_measures",
            "genie_run_measure",
            "genie_list_views",
            "genie_space_context",
        ],
    },
)

SLASH_COMMANDS: tuple[dict[str, Any], ...] = (
    {
        "id": "brief",
        "command": "/brief",
        "label": "Executive Brief",
        "description": "Cross-system executive status brief with top risks and owners.",
        "category": "research",
        "mode": "deep",
        "default_format": "brief",
        "recommended_sources": [
            "erp",
            "mission_control",
            "portal",
            "mail",
            "teams",
            "sharepoint",
            "meetings",
            "genie_mcp",
        ],
        "usage": "/brief <topic or time window>",
        "prompt_prefix": "Prepare an executive brief covering status, quantified exposure, and owners for",
        "requires_arg": False,
        "aliases": ["/exec", "/summary"],
    },
    {
        "id": "excel",
        "command": "/excel",
        "label": "Build Excel Workbook",
        "description": "Create a formatted multi-tab Excel tracker (.xlsx) from live data.",
        "category": "build",
        "mode": "builder",
        "default_format": "table",
        "recommended_sources": ["erp", "portal", "genie_mcp"],
        "usage": "/excel <dataset or tracker to build>",
        "prompt_prefix": "Build an Excel workbook (.xlsx) with clean columns, totals, and cited sources for",
        "requires_arg": True,
        "aliases": ["/xlsx", "/sheet"],
    },
    {
        "id": "memo",
        "command": "/memo",
        "label": "Draft Structured Memo",
        "description": "Create a cited Word memo or briefing document ready for review.",
        "category": "build",
        "mode": "builder",
        "default_format": "brief",
        "recommended_sources": ["erp", "mail", "sharepoint", "meetings"],
        "usage": "/memo <subject or record>",
        "prompt_prefix": "Draft a structured memo (Word .docx deliverable) with cited facts for",
        "requires_arg": True,
        "aliases": ["/doc", "/word"],
    },
    {
        "id": "compare",
        "command": "/compare",
        "label": "Compare & Reconcile",
        "description": "Compare two periods, suppliers, items, or ERP vs Portal records.",
        "category": "research",
        "mode": "deep",
        "default_format": "table",
        "recommended_sources": ["erp", "portal", "genie_mcp"],
        "usage": "/compare <A vs B or period over period>",
        "prompt_prefix": "Compare and reconcile the differences, variances, and root causes for",
        "requires_arg": True,
        "aliases": ["/diff", "/variance"],
    },
    {
        "id": "po",
        "command": "/po",
        "label": "PO Deep Check",
        "description": "Trace a purchase order across ERP lines, receipts, QC holds, and mail.",
        "category": "lookup",
        "mode": "deep",
        "default_format": "timeline",
        "recommended_sources": ["erp", "portal", "mail", "sharepoint"],
        "usage": "/po <PO number or supplier>",
        "prompt_prefix": "Investigate purchase order status, due dates, receipts, QC state, and supplier comms for",
        "requires_arg": True,
        "aliases": ["/purchase"],
    },
    {
        "id": "customer",
        "command": "/customer",
        "label": "Customer 360",
        "description": "Summarize open orders, slippage risk, AR balance, credits, and emails.",
        "category": "lookup",
        "mode": "deep",
        "default_format": "cards",
        "recommended_sources": ["erp", "portal", "mail", "teams", "meetings", "genie_mcp"],
        "usage": "/customer <customer name or order>",
        "prompt_prefix": "Compile a Customer 360 brief covering open orders, on-time risk, AR, and comms for",
        "requires_arg": True,
        "aliases": ["/account"],
    },
    {
        "id": "supplier",
        "command": "/supplier",
        "label": "Supplier Check",
        "description": "Review open POs, lead-time slippage, quality holds, and reply lag.",
        "category": "lookup",
        "mode": "deep",
        "default_format": "cards",
        "recommended_sources": ["erp", "portal", "mail", "sharepoint", "genie_mcp"],
        "usage": "/supplier <supplier name>",
        "prompt_prefix": "Summarize open POs, delivery reliability, QC holds, and open threads for supplier",
        "requires_arg": True,
        "aliases": ["/sup"],
    },
    {
        "id": "meeting",
        "command": "/meeting",
        "label": "Meeting Follow-up",
        "description": "Pull decisions, open commitments, and owners from attended meetings.",
        "category": "lookup",
        "mode": "deep",
        "default_format": "timeline",
        "recommended_sources": ["meetings", "mail", "teams", "erp"],
        "usage": "/meeting <topic, person, or date>",
        "prompt_prefix": "Summarize meeting decisions, action commitments, and unresolved follow-ups about",
        "requires_arg": False,
        "aliases": ["/notes", "/call"],
    },
    {
        "id": "chase",
        "command": "/chase",
        "label": "Draft Chase Note",
        "description": "Prepare a cited supplier or customer follow-up draft for approval.",
        "category": "action",
        "mode": "action",
        "default_format": "brief",
        "recommended_sources": ["erp", "portal", "mail", "teams"],
        "usage": "/chase <PO, SO, invoice, or party>",
        "prompt_prefix": "Draft a concise, cited follow-up message for explicit approval regarding",
        "requires_arg": True,
        "aliases": ["/followup"],
    },
    {
        "id": "switch",
        "command": "/switch",
        "label": "Propose Record Switch",
        "description": "Stage a governed write or field update proposal with impact preview.",
        "category": "action",
        "mode": "action",
        "default_format": "evidence",
        "recommended_sources": ["erp", "portal", "mission_control"],
        "usage": "/switch <record and proposed field update>",
        "prompt_prefix": "Prepare a governed field change proposal (preview only, no auto-commit) for",
        "requires_arg": True,
        "aliases": ["/update"],
    },
    {
        "id": "sql",
        "command": "/sql",
        "label": "Query Views / Measures",
        "description": "Run a direct read-only query against governed views or Genie measures.",
        "category": "lookup",
        "mode": "fast",
        "default_format": "table",
        "recommended_sources": ["erp", "genie_mcp"],
        "usage": "/sql <metric, table question, or breakdown>",
        "prompt_prefix": "Query the governed business views and return the cited rows and SQL statement for",
        "requires_arg": True,
        "aliases": ["/query", "/measure"],
    },
    {
        "id": "chart",
        "command": "/chart",
        "label": "Visualize Data",
        "description": "Produce a trend, comparison, or ranking chart from live metrics.",
        "category": "build",
        "mode": "fast",
        "default_format": "chart",
        "recommended_sources": ["erp", "genie_mcp"],
        "usage": "/chart <metric by dimension or time>",
        "prompt_prefix": "Generate a chart with clean labels, breakdown, and underlying data for",
        "requires_arg": True,
        "aliases": ["/plot", "/graph"],
    },
    {
        "id": "draft",
        "command": "/draft",
        "label": "Template-Backed Draft",
        "description": "Fill one of your saved templates from verified record facts.",
        "category": "action",
        "mode": "action",
        "default_format": "brief",
        "recommended_sources": ["erp", "portal", "mail", "sharepoint"],
        "usage": "/draft <template or message purpose for record>",
        "prompt_prefix": "Draft using applicable templates and cited record facts for",
        "requires_arg": True,
        "aliases": ["/template"],
    },
    {
        "id": "playbook",
        "command": "/playbook",
        "label": "Run Operational Playbook",
        "description": "Execute a departmental workflow across ERP, Portal, QC, and Comms.",
        "category": "research",
        "mode": "deep",
        "default_format": "cards",
        "recommended_sources": ["erp", "mission_control", "portal", "mail", "teams", "sharepoint"],
        "usage": "/playbook <department or workflow name>",
        "prompt_prefix": "Run the operational playbook workflow with cited findings and next actions for",
        "requires_arg": False,
        "aliases": ["/skill"],
    },
    {
        "id": "mcp",
        "command": "/mcp",
        "label": "Inspect MCP Scope",
        "description": "Show connected MCP tools, Genie space context, and active source scope.",
        "category": "control",
        "mode": "fast",
        "default_format": "evidence",
        "recommended_sources": ["genie_mcp", "erp", "portal"],
        "usage": "/mcp [source or capability filter]",
        "prompt_prefix": "Inspect available governed MCP tools, measures, business views, and active sources for",
        "requires_arg": False,
        "aliases": ["/sources", "/tools"],
    },
)

_CURATED_SKILLS: tuple[dict[str, Any], ...] = (
    {
        "id": "purchasing-late-po-triage",
        "title": "Late & Unconfirmed PO Triage",
        "department": "purchasing",
        "description": "Rank late and unconfirmed POs, check supplier mail threads, and stage chase drafts.",
        "command": "/po",
        "mode": "deep",
        "default_format": "table",
        "sources": ["erp", "portal", "mail"],
        "prompt": "Which open purchase orders are late or unconfirmed, which customer orders depend on them, and which suppliers have not replied?",
        "kind": "department_skill",
        "read_only": True,
    },
    {
        "id": "purchasing-supplier-scorecard",
        "title": "Supplier Lead-Time & QC Scorecard",
        "department": "purchasing",
        "description": "Compare supplier on-time delivery, receipt mismatches, and quality holds.",
        "command": "/supplier",
        "mode": "deep",
        "default_format": "cards",
        "sources": ["erp", "portal", "genie_mcp", "mail"],
        "prompt": "Compare supplier lead-time slippage, receipt mismatches, and quality holds over the last 90 days.",
        "kind": "department_skill",
        "read_only": True,
    },
    {
        "id": "sales-customer-at-risk",
        "title": "At-Risk Customer Orders & Promise Dates",
        "department": "sales",
        "description": "Spot customer orders threatened by component shortages or slipped promise dates.",
        "command": "/customer",
        "mode": "deep",
        "default_format": "cards",
        "sources": ["erp", "mission_control", "portal", "mail"],
        "prompt": "Which open sales orders risk missing their promised ship dates due to shortages or late POs, and which customers should we notify first?",
        "kind": "department_skill",
        "read_only": True,
    },
    {
        "id": "sales-quote-conversion",
        "title": "Stale Quotes & Margin Check",
        "department": "sales",
        "description": "Surface quotes without follow-on orders and pricing below typical margin.",
        "command": "/compare",
        "mode": "deep",
        "default_format": "table",
        "sources": ["erp", "mail", "genie_mcp"],
        "prompt": "List accepted or aging quotes without sales orders and lines priced below typical margin.",
        "kind": "department_skill",
        "read_only": True,
    },
    {
        "id": "quality-hold-release",
        "title": "QC Hold & Missing Inspection Sweep",
        "department": "quality",
        "description": "Identify receipts missing QC sign-off, aging holds, expiring COAs, and lots.",
        "command": "/playbook",
        "mode": "deep",
        "default_format": "table",
        "sources": ["erp", "portal", "sharepoint", "teams"],
        "prompt": "Which received lots are on quality hold, missing inspection records, or nearing certificate expiry?",
        "kind": "department_skill",
        "read_only": True,
    },
    {
        "id": "quality-lot-traceability",
        "title": "Lot Trace & Label Compliance",
        "department": "quality",
        "description": "Trace lots across receipts, assemblies, and unapproved label revisions.",
        "command": "/compare",
        "mode": "deep",
        "default_format": "timeline",
        "sources": ["erp", "mission_control", "sharepoint"],
        "prompt": "Check lots with pending label revision approvals or blocked assembly components.",
        "kind": "department_skill",
        "read_only": True,
    },
    {
        "id": "ops-schedule-shortages",
        "title": "Production Schedule & Blockers",
        "department": "operations",
        "description": "Review Mission Control assembly bottlenecks, stalled tasks, and stock-out risks.",
        "command": "/playbook",
        "mode": "deep",
        "default_format": "timeline",
        "sources": ["mission_control", "erp", "portal", "teams"],
        "prompt": "Which production runs and assembly orders are blocked by component shortages or stalled tasks this week?",
        "kind": "department_skill",
        "read_only": True,
    },
    {
        "id": "ops-daily-excel-tracker",
        "title": "Daily Operations Excel Tracker",
        "department": "operations",
        "description": "Export prioritized late POs, shortages, and holds into a formatted workbook.",
        "command": "/excel",
        "mode": "builder",
        "default_format": "table",
        "sources": ["erp", "mission_control", "portal"],
        "prompt": "Build a daily operations Excel tracker covering late POs, component shortages, and open QC holds.",
        "kind": "department_skill",
        "read_only": True,
    },
    {
        "id": "finance-revenue-margin-why",
        "title": "Revenue & Margin Variance Analysis",
        "department": "finance",
        "description": "Decompose revenue and gross margin shifts by customer, SKU, and currency.",
        "command": "/compare",
        "mode": "deep",
        "default_format": "chart",
        "sources": ["erp", "genie_mcp"],
        "prompt": "Why did revenue and gross margin change this period versus prior period across currencies and customers?",
        "kind": "department_skill",
        "read_only": True,
        "requires_finance": True,
    },
    {
        "id": "finance-ar-ap-aging",
        "title": "AR Collections & Uninvoiced Shipments",
        "department": "finance",
        "description": "Track overdue receivables, shipped-not-invoiced orders, and short payments.",
        "command": "/sql",
        "mode": "fast",
        "default_format": "table",
        "sources": ["erp", "genie_mcp", "mail"],
        "prompt": "Show overdue receivables by customer, shipped orders pending invoice, and recent short payments.",
        "kind": "department_skill",
        "read_only": True,
        "requires_finance": True,
    },
    {
        "id": "exec-weekly-cross-system-brief",
        "title": "Executive Weekly Operating Brief",
        "department": "executive",
        "description": "Synthesize KPIs, major delivery risks, key customer updates, and open commitments.",
        "command": "/brief",
        "mode": "deep",
        "default_format": "brief",
        "sources": [
            "erp",
            "mission_control",
            "portal",
            "mail",
            "teams",
            "sharepoint",
            "meetings",
            "genie_mcp",
        ],
        "prompt": "Prepare an executive operating brief across revenue, delivery risk, quality holds, and open leadership commitments.",
        "kind": "department_skill",
        "read_only": True,
    },
    {
        "id": "exec-meeting-commitments",
        "title": "Meeting Commitments & Follow-Up Rollup",
        "department": "executive",
        "description": "Reconcile spoken commitments from attended calls against ERP and email reality.",
        "command": "/meeting",
        "mode": "deep",
        "default_format": "timeline",
        "sources": ["meetings", "mail", "teams", "erp"],
        "prompt": "List open action items and commitments from recent meetings alongside current record status.",
        "kind": "department_skill",
        "read_only": True,
    },
)

_MODE_MAP = {m["id"]: m for m in ASK_MODES}
_FORMAT_MAP = {f["id"]: f for f in DISPLAY_FORMATS}
_SOURCE_MAP = {s["id"]: s for s in MCP_SOURCES}
_CMD_BY_TOKEN: dict[str, dict[str, Any]] = {}
for _cmd in SLASH_COMMANDS:
    _CMD_BY_TOKEN[_cmd["command"].lower()] = _cmd
    _CMD_BY_TOKEN[_cmd["id"].lower()] = _cmd
    for _alias in _cmd.get("aliases", ()):
        _CMD_BY_TOKEN[_alias.lower()] = _cmd

_SLASH_RE = re.compile(r"^\s*(/[A-Za-z][A-Za-z0-9_-]*)(?:\s+(.*))?\s*$", re.DOTALL)


def list_modes() -> list[dict[str, Any]]:
    """Return canonical Ask execution modes."""
    return [dict(m) for m in ASK_MODES]


def list_commands(category: Optional[str] = None) -> list[dict[str, Any]]:
    """Return canonical slash commands, optionally filtered by category."""
    cat = (category or "").strip().lower()
    rows = [dict(c) for c in SLASH_COMMANDS if not cat or c["category"] == cat]
    return rows


def list_mcp_sources(transcripts: Optional[int] = None) -> list[dict[str, Any]]:
    """Return connected MCP and enterprise data sources. ``transcripts``: how many meeting transcripts
    are captured (None: not known); Meetings promises transcripts only when there are some."""
    out = [dict(s) for s in MCP_SOURCES]
    for s in out:
        if s["id"] == "meetings" and not transcripts:
            s["description"] = ("Calendar meetings, attendees and invites. No call transcripts are "
                                "captured yet." if transcripts == 0 else
                                "Calendar meetings, attendees and invites.")
    return out


def _dynamic_transcripts_count() -> Optional[int]:
    """Meeting transcripts captured (``biz.meeting_transcripts``); None when it cannot be read (logged)."""
    def _load() -> Optional[int]:
        try:
            import psycopg
            from operating.pg import config
            with psycopg.connect(config.dsn(), connect_timeout=5) as pg:
                return int(pg.execute("SELECT count(*) FROM (SELECT 1 FROM biz.meeting_transcripts LIMIT 1) t"
                                      ).fetchone()[0])
        except Exception as exc:  # noqa: BLE001 - not known: no transcript is promised
            logging.getLogger(__name__).warning("ask sources: transcripts unread (%s)", type(exc).__name__)
            return None

    return _cached_dynamic(("transcripts_count",), _load)


def list_display_formats() -> list[dict[str, str]]:
    """Return supported Ask result display formats."""
    return [dict(f) for f in DISPLAY_FORMATS]


def _can_see_finance(reader: Any) -> bool:
    if reader is None:
        return True
    session = getattr(reader, "session", reader)
    principals = getattr(session, "principals", None) or ()
    grants = getattr(session, "marking_grants", None) or ()
    held = {str(p).lower() for p in principals} | {str(g).lower() for g in grants}
    if not held:
        return True
    return any(
        token in item
        for item in held
        for token in ("finance", "exec", "ops", "admin", "full", "all")
    )


_DYNAMIC_TTL_S = 60.0
_DYNAMIC_LOCK = threading.Lock()
_DYNAMIC_CACHE: dict[tuple[Any, ...], tuple[float, Any]] = {}


def _cached_dynamic(key: tuple[Any, ...], loader: Any) -> Any:
    now = time.monotonic()
    with _DYNAMIC_LOCK:
        hit = _DYNAMIC_CACHE.get(key)
        if hit is not None and now - hit[0] < _DYNAMIC_TTL_S:
            return hit[1]
    val = loader()
    with _DYNAMIC_LOCK:
        _DYNAMIC_CACHE[key] = (time.monotonic(), val)
    return val


def _dynamic_case_playbooks() -> list[dict[str, Any]]:
    def _load() -> tuple[dict[str, Any], ...]:
        try:
            from operating.playbooks import PlaybookRegistry

            reg = PlaybookRegistry().load_directory()
            out: list[dict[str, Any]] = []
            for entry in reg.listing():
                if entry.get("retired"):
                    continue
                pid = str(entry.get("id") or "")
                ver = entry.get("version")
                out.append(
                    {
                        "id": f"case:{pid}",
                        "title": pid.replace("_", " ").title(),
                        "department": "operations" if "ao_" in pid else "purchasing",
                        "description": f"Verified investigation playbook v{ver} ({entry.get('required_evidence', 0)} checks).",
                        "command": "/playbook",
                        "mode": "deep",
                        "default_format": "evidence",
                        "sources": ["erp", "portal", "sharepoint"],
                        "prompt": f"Run case playbook {pid} v{ver} and report verified findings.",
                        "kind": "case_playbook",
                        "version": ver,
                        "read_only": True,
                    }
                )
            return tuple(out)
        except Exception:  # noqa: BLE001 - optional enrichment
            return ()

    return [dict(item) for item in _cached_dynamic(("case_playbooks",), _load)]


def _dynamic_alert_skills(department: Optional[str]) -> list[dict[str, Any]]:
    def _load() -> tuple[dict[str, Any], ...]:
        try:
            from operating import alert_playbooks as ap

            fn = getattr(ap, "list_playbook_skills", None)
            if not callable(fn):
                return ()
            rows = fn(department=department)
            out: list[dict[str, Any]] = []
            for row in rows:
                out.append(
                    {
                        "id": str(row.get("id") or ""),
                        "title": str(row.get("title") or ""),
                        "department": str(row.get("department") or "operations"),
                        "description": str(row.get("description") or ""),
                        "command": str(row.get("command") or "/playbook"),
                        "mode": str(row.get("mode") or "deep"),
                        "default_format": str(row.get("default_format") or "cards"),
                        "sources": list(row.get("sources") or ("erp", "portal")),
                        "prompt": str(row.get("prompt") or ""),
                        "kind": "alert_playbook",
                        "event_type": row.get("event_type"),
                        "markings": list(row.get("markings") or ()),
                        "read_only": True,
                    }
                )
            return tuple(out)
        except Exception:  # noqa: BLE001 - optional enrichment
            return ()

    return [dict(item) for item in _cached_dynamic(("alert_skills", department or ""), _load)]


def _dynamic_template_kinds() -> list[dict[str, str]]:
    def _load() -> tuple[dict[str, str], ...]:
        try:
            from operator_api import templates as tp

            fn = getattr(tp, "describe_kinds", None)
            if callable(fn):
                return tuple(fn(include_ask=True))
            return tuple({"id": k, "label": v} for k, v in tp.KINDS.items())
        except Exception:  # noqa: BLE001 - fallback when templates module is absent
            return ()

    return [dict(item) for item in _cached_dynamic(("template_kinds",), _load)]


def _dynamic_measures_count() -> int:
    def _load() -> int:
        try:
            from operating import measures as ms

            return len(ms.measures())
        except Exception:  # noqa: BLE001
            return 0

    return int(_cached_dynamic(("measures_count",), _load))


def list_skills(reader: Any = None, *, department: Optional[str] = None) -> list[dict[str, Any]]:
    """Return dynamic departmental skills & playbooks filtered for the caller."""
    dept = (department or "").strip().lower()
    if dept == "all":
        dept = ""
    allow_finance = _can_see_finance(reader)

    combined: list[dict[str, Any]] = [dict(s) for s in _CURATED_SKILLS]
    combined.extend(_dynamic_case_playbooks())
    combined.extend(_dynamic_alert_skills(dept or None))

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for skill in combined:
        sid = str(skill.get("id") or "")
        if not sid or sid in seen:
            continue
        skill_dept = str(skill.get("department") or "operations").lower()
        if dept and skill_dept != dept:
            continue
        marks = {str(m).lower() for m in (skill.get("markings") or ())}
        if not allow_finance and (
            skill.get("requires_finance") or skill_dept == "finance" or "finance" in marks
        ):
            continue
        seen.add(sid)
        out.append(skill)
    return out


def catalog(reader: Any = None, *, department: Optional[str] = None) -> dict[str, Any]:
    """Return the complete dynamic Ask optionality catalog for a reader."""
    skills = list_skills(reader, department=department)
    departments = [
        {"id": "all", "label": "All departments"},
        {"id": "purchasing", "label": "Purchasing"},
        {"id": "sales", "label": "Sales"},
        {"id": "quality", "label": "Quality"},
        {"id": "operations", "label": "Operations"},
        {"id": "finance", "label": "Finance"},
        {"id": "executive", "label": "Executive"},
    ]
    if not _can_see_finance(reader):
        departments = [d for d in departments if d["id"] != "finance"]

    return {
        "modes": list_modes(),
        "commands": list_commands(),
        "display_formats": list_display_formats(),
        "mcp_sources": list_mcp_sources(_dynamic_transcripts_count()),
        "departments": departments,
        "skills": skills,
        "template_kinds": _dynamic_template_kinds(),
        "measures_count": _dynamic_measures_count(),
    }


def resolve_command(
    text: str,
    *,
    mode: Optional[str] = None,
    display_format: Optional[str] = None,
    sources: Optional[Sequence[str]] = None,
    skill_id: Optional[str] = None,
) -> dict[str, Any]:
    """Resolve user input (with optional leading `/command`) into clean Ask hints."""
    raw = (text or "").strip()
    matched_cmd: Optional[dict[str, Any]] = None
    args = raw

    match = _SLASH_RE.match(raw)
    if match:
        token = match.group(1).lower()
        tail = (match.group(2) or "").strip()
        cmd = _CMD_BY_TOKEN.get(token)
        if cmd is not None:
            matched_cmd = cmd
            args = tail

    chosen_mode = mode if mode in _MODE_MAP else None
    if chosen_mode is None:
        chosen_mode = matched_cmd["mode"] if matched_cmd is not None else "auto"

    chosen_format = display_format if display_format in _FORMAT_MAP else None
    if chosen_format is None:
        chosen_format = matched_cmd["default_format"] if matched_cmd is not None else "brief"

    if sources is not None:
        chosen_sources = [s for s in sources if s in _SOURCE_MAP]
    elif matched_cmd is not None:
        chosen_sources = list(matched_cmd["recommended_sources"])
    else:
        chosen_format_sources = _MODE_MAP[chosen_mode]["default_sources"]
        chosen_sources = list(chosen_format_sources)

    if matched_cmd is not None:
        expanded_prompt = (
            f"{matched_cmd['prompt_prefix']}: {args}".strip()
            if args
            else matched_cmd["prompt_prefix"]
        )
    else:
        expanded_prompt = raw

    return {
        "input": raw,
        "command": matched_cmd["command"] if matched_cmd else None,
        "command_id": matched_cmd["id"] if matched_cmd else None,
        "args": args,
        "mode": chosen_mode,
        "deep": chosen_mode in ("deep", "builder"),
        "display_format": chosen_format,
        "sources": chosen_sources,
        "skill_id": skill_id,
        "expanded_prompt": expanded_prompt,
    }


class ResolveRequest(BaseModel):
    text: str = Field(default="", max_length=4000)
    mode: Optional[str] = None
    display_format: Optional[str] = None
    sources: Optional[list[str]] = None
    skill_id: Optional[str] = None


def _reader_from_request(request: Request) -> Reader:
    reader = getattr(request.state, "reader", None)
    if reader is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    return reader


class AskOptionalityMixin:
    """Backend mixin ready for mounting optionality endpoints on the API service."""

    def ask_optionality_catalog(
        self,
        who: Reader | Any = None,
        *,
        department: Optional[str] = None,
    ) -> dict[str, Any]:
        return catalog(who, department=department)

    def ask_optionality_resolve(
        self,
        text: str,
        *,
        mode: Optional[str] = None,
        display_format: Optional[str] = None,
        sources: Optional[Sequence[str]] = None,
        skill_id: Optional[str] = None,
    ) -> dict[str, Any]:
        return resolve_command(
            text,
            mode=mode,
            display_format=display_format,
            sources=sources,
            skill_id=skill_id,
        )


router = APIRouter(prefix="/api/ask/optionality", tags=["ask-optionality"])


@router.get("")
def get_ask_optionality(
    request: Request,
    department: Optional[str] = Query(default=None),
) -> dict[str, Any]:
    """Return dynamic Ask modes, slash commands, skills, MCP sources, and display formats."""
    return catalog(_reader_from_request(request), department=department)


@router.post("/resolve")
def post_resolve_ask_optionality(
    request: Request,
    body: ResolveRequest,
) -> dict[str, Any]:
    """Resolve a slash command, mode, display format, and source scope for Ask."""
    if body.mode is not None and body.mode not in _MODE_MAP:
        raise HTTPException(status_code=422, detail=f"Unknown Ask mode: {body.mode}")
    if body.display_format is not None and body.display_format not in _FORMAT_MAP:
        raise HTTPException(
            status_code=422, detail=f"Unknown display format: {body.display_format}"
        )
    resolved = resolve_command(
        body.text,
        mode=body.mode,
        display_format=body.display_format,
        sources=body.sources,
        skill_id=body.skill_id,
    )
    resolved["reader_authenticated"] = _reader_from_request(request) is not None
    return resolved


_MODE_GUIDANCE: dict[str, str] = {
    "fast": (
        "Execution mode: fast (prioritize direct single-hop governed views and concise "
        "verified facts; keep prose compact)."
    ),
    "deep": (
        "Execution mode: deep (verify key numbers a second way across ERP, comms, and "
        "files, and explicitly note any gaps or unresolved evidence)."
    ),
    "builder": (
        "Execution mode: builder (deliverable-ready framing with clean structured sections, "
        "complete formulas or column breakdowns, and export-ready tables)."
    ),
    "action": (
        "Execution mode: action (act on the request by staging concrete changes rather "
        "than only describing them: call plx.prepare_write to stage business-system updates "
        "for explicit two-step confirmation, or plx.hand_off for email/Teams drafts, "
        "supplier chases, and template-backed deliverables; identify decision owners, open "
        "questions, and verifiable next steps without executing unconfirmed writes)."
    ),
}

# what each Sources choice is in ``plx.search`` (enforced by the session's host:
# ``ontology_tools_search.SCOPE_ENV``). ERP, Mission Control and Portal records are one source there
# (``records``: every system's records, one door), so leaving out only some of them cannot be enforced
# yet (``scope_gaps`` says so to the person); meetings and Genie measures are no search source (they are
# read through ``plx.sql`` and the measures), so they add none.
_SEARCH_SOURCE_MAP: dict[str, tuple[str, ...]] = {
    "mail": ("graph_mail",),
    "teams": ("teams",),
    "sharepoint": ("sharepoint", "original"),
    "erp": ("records",),
    "mission_control": ("records",),
    "portal": ("records",),
    "meetings": (),
    "genie_mcp": (),
}
# the Sources choices every one of which reads the business records through the one shared door
_SHARED_RECORDS = ("erp", "mission_control", "portal", "meetings", "genie_mcp")


def scope_gaps(sources: Optional[Sequence[str]]) -> list[str]:
    """What a Sources choice cannot leave out, in words for the person (never a silent no-op): the
    business-record sources share one door, so leaving out only some of them still reads them all."""
    if sources is None:
        return []
    chosen = {s for s in sources if s in _SOURCE_MAP}
    left_out = [s for s in _SHARED_RECORDS if s not in chosen]
    kept = [s for s in _SHARED_RECORDS if s in chosen]
    if not left_out or not kept:
        return []
    names = ", ".join(_SOURCE_MAP[s]["label"] for s in left_out)
    return [f"{names} could not be left out on {'its' if len(left_out) == 1 else 'their'} own: business "
            f"records from ERP, Mission Control, the Portal and meetings are read as one source, so they "
            "were all read."]


def search_sources_for(sources: Optional[Sequence[str]]) -> Optional[list[str]]:
    """Map a strict subset of Ask MCP source ids to allowed ``plx.search`` source names.

    Returns ``None`` when ``sources`` is unset or covers all known ``MCP_SOURCES`` (no restriction)."""
    if sources is None:
        return None
    selected = [s for s in dict.fromkeys(sources) if s in _SOURCE_MAP]
    if not selected or len(selected) >= len(_SOURCE_MAP):
        return None
    mapped: list[str] = []
    for src in selected:
        for target in _SEARCH_SOURCE_MAP.get(src, ()):
            if target not in mapped:
                mapped.append(target)
    return mapped


def mode_effort(mode: Optional[str], base_effort: Optional[str]) -> Optional[str]:
    """Return an explicit effort override for an Ask optionality mode, or None for default."""
    if mode == "fast":
        return "medium"
    if mode == "deep":
        order = ("low", "medium", "high", "xhigh", "max")
        if base_effort in order and order.index(base_effort) > order.index("high"):
            return base_effort
        return "high"
    return None


def optionality_context_lines(
    reader: Any = None,
    *,
    mode: Optional[str] = None,
    display_format: Optional[str] = None,
    skill: Optional[str] = None,
    sources: Optional[Sequence[str]] = None,
    focus: Optional[str] = None,
) -> list[str]:
    """Build non-prescriptive context guidance lines for selected Ask optionality controls.
    ``focus``: the department focus the person picked, said as their direction (an
    instruction), never fenced as page data."""
    lines: list[str] = []
    clean_focus = " ".join(str(focus or "").split())[:400]
    if clean_focus:
        lines.append(f"The person asked inside a department focus; look there first: {clean_focus}")
    if mode in _MODE_GUIDANCE:
        lines.append(_MODE_GUIDANCE[mode])
    if display_format in _FORMAT_MAP and display_format != "brief":
        fmt = _FORMAT_MAP[display_format]
        lines.append(f"Preferred output layout: {display_format} ({fmt['description']}).")
    if skill:
        visible = {s["id"]: s for s in list_skills(reader)}
        chosen = visible.get(skill)
        if chosen is not None:
            lines.append(
                f"Active playbook ({chosen['label']}): {chosen['prompt_prefix']}."
            )
        else:
            clean_skill = " ".join(str(skill).split())[:120]
            if clean_skill:
                lines.append(f"Active playbook: {clean_skill}.")
    if sources is not None:
        selected = [s for s in dict.fromkeys(sources) if s in _SOURCE_MAP]
        labels = [_SOURCE_MAP[s]["label"] for s in selected]
        if labels:
            search_allowed = search_sources_for(selected)
            if search_allowed is not None:
                excluded_labels = [
                    _SOURCE_MAP[s]["label"]
                    for s in _SOURCE_MAP
                    if s not in selected
                ]
                search_hint = ", ".join(f'"{x}"' for x in search_allowed)
                excl_part = (
                    f"; do NOT query excluded sources ({', '.join(excluded_labels)})"
                    if excluded_labels else ""
                )
                lines.append(
                    f"Restricted MCP source scope: ONLY consult {', '.join(labels)} "
                    f"(pass sources=[{search_hint}] to plx.search{excl_part}; "
                    "only read records the current reader is cleared for, and report gaps)."
                )
            else:
                lines.append(
                    f"Prioritized MCP source scopes: {', '.join(labels)} "
                    "(only read records the current reader is cleared for, and report gaps)."
                )
    return lines


__all__ = [
    "ASK_MODES",
    "AskOptionalityMixin",
    "DISPLAY_FORMATS",
    "MCP_SOURCES",
    "SLASH_COMMANDS",
    "catalog",
    "list_commands",
    "list_display_formats",
    "list_mcp_sources",
    "list_modes",
    "list_skills",
    "mode_effort",
    "optionality_context_lines",
    "resolve_command",
    "router",
    "scope_gaps",
    "search_sources_for",
]
