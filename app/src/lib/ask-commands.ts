// Canonical Ask Optionality catalog, slash-command parser, and resolution helpers.
// Synced cleanly with operator_api/ask_optionality.py (zero em-dashes, supplier terminology).

export type AskModeId = "auto" | "fast" | "deep" | "builder" | "action";

export type AskDisplayFormatId = "brief" | "table" | "chart" | "cards" | "timeline" | "evidence";

export type McpSourceId =
  | "erp"
  | "mission_control"
  | "portal"
  | "mail"
  | "teams"
  | "sharepoint"
  | "meetings"
  | "genie_mcp";

export type SlashCommandCategory = "research" | "build" | "lookup" | "action" | "control";

export type AskDepartment =
  | "all"
  | "purchasing"
  | "sales"
  | "quality"
  | "operations"
  | "finance"
  | "executive";

export interface AskModeSpec {
  id: AskModeId;
  label: string;
  shortLabel: string;
  description: string;
  latencyHint: string;
  defaultSources: readonly McpSourceId[];
  supportsWrites: boolean;
  builder: boolean;
  /** Not offered in the pickers: it runs exactly like another mode (kept so links and commands that
   * name it still resolve). */
  hidden?: boolean;
}

export interface AskDisplayFormatSpec {
  id: AskDisplayFormatId;
  label: string;
  description: string;
  bestFor: string;
}

export interface McpSourceSpec {
  id: McpSourceId;
  label: string;
  shortLabel: string;
  group: "Core systems" | "Comms" | "Docs" | "Analytics";
  description: string;
  defaultEnabled: boolean;
  readOnly: boolean;
  tools: readonly string[];
}

export interface AskSlashCommand {
  id: string;
  command: `/${string}`;
  label: string;
  description: string;
  category: SlashCommandCategory;
  mode: AskModeId;
  defaultFormat: AskDisplayFormatId;
  recommendedSources: readonly McpSourceId[];
  usage: string;
  promptPrefix: string;
  requiresArg: boolean;
  aliases: readonly `/${string}`[];
}

export interface AskSkillSpec {
  id: string;
  title: string;
  department: Exclude<AskDepartment, "all">;
  description: string;
  command: `/${string}`;
  mode: AskModeId;
  defaultFormat: AskDisplayFormatId;
  sources: readonly McpSourceId[];
  prompt: string;
  kind: "department_skill" | "case_playbook" | "alert_playbook";
  readOnly: boolean;
  requiresFinance?: boolean;
}

export interface ParsedSlashInput {
  hasSlash: boolean;
  token: string;
  args: string;
  exactCommand: AskSlashCommand | null;
  filterQuery: string;
}

export interface AskOptionalityConfig {
  mode: AskModeId;
  format: AskDisplayFormatId;
  sources: McpSourceId[];
  skillId?: string | null;
}

export interface ResolvedAskExecution {
  cleanPrompt: string;
  mode: AskModeId;
  deep: boolean;
  format: AskDisplayFormatId;
  sources: McpSourceId[];
  commandId: string | null;
  command: string | null;
  skillId: string | null;
}

export const ALL_MCP_SOURCE_IDS: readonly McpSourceId[] = [
  "erp",
  "mission_control",
  "portal",
  "mail",
  "teams",
  "sharepoint",
  "meetings",
  "genie_mcp",
];

export const ASK_MODES: readonly AskModeSpec[] = [
  {
    id: "auto",
    label: "Auto",
    shortLabel: "Auto",
    description: "Adapts depth, sources, and display format to your question.",
    latencyHint: "Adaptive",
    defaultSources: ALL_MCP_SOURCE_IDS,
    supportsWrites: false,
    builder: false,
  },
  {
    id: "fast",
    label: "Fast",
    shortLabel: "Fast",
    description: "Runs the same as Auto.",
    latencyHint: "Adaptive",
    defaultSources: ["erp", "portal", "genie_mcp"],
    supportsWrites: false,
    builder: false,
    // Fast only set the same effort Auto runs at ("Instant lookup" took 217 s)
    hidden: true,
  },
  {
    id: "deep",
    label: "Deep Research",
    shortLabel: "Deep",
    description: "Cross-system investigation across ERP, Mail, Teams, SharePoint, Meetings, and PDFs.",
    latencyHint: "Thorough",
    defaultSources: ALL_MCP_SOURCE_IDS,
    supportsWrites: false,
    builder: false,
  },
  {
    id: "builder",
    label: "Builder",
    shortLabel: "Builder",
    description: "Create formatted Excel trackers, Word memos, PowerPoint slides, and CSV outputs.",
    latencyHint: "Deliverable",
    defaultSources: ["erp", "portal", "sharepoint", "genie_mcp"],
    supportsWrites: false,
    builder: true,
    // owner 12-02: Builder runs as Deep (AskRequest.deep) plus one wording line; the real outputs are the
    // finished answer's Excel / document / email actions. Deep (deeper method + effort) and Action (the
    // instruct path that stages writes) change what the server does and stay.
    hidden: true,
  },
  {
    id: "action",
    label: "Action",
    shortLabel: "Action",
    description: "Stage supplier chases, customer notices, Teams notes, and switch proposals for approval.",
    latencyHint: "Review required",
    defaultSources: ["erp", "portal", "mail", "teams", "meetings"],
    supportsWrites: true,
    builder: false,
  },
];

/** The modes offered in the pickers (a hidden mode still resolves when a link or command names it). */
export const PICKABLE_ASK_MODES: readonly AskModeSpec[] = ASK_MODES.filter((m) => !m.hidden);

export const DISPLAY_FORMATS: readonly AskDisplayFormatSpec[] = [
  {
    id: "brief",
    label: "Brief",
    description: "Grounded executive narrative with key numbers and open risks.",
    bestFor: "Summaries and root-cause questions",
  },
  {
    id: "table",
    label: "Table",
    description: "Filterable, sortable rows with CSV and Markdown export.",
    bestFor: "PO lists, order tables, and SQL outputs",
  },
  {
    id: "chart",
    label: "Chart",
    description: "Visual bar, line, or distribution view from metrics or columns.",
    bestFor: "Trends and breakdowns",
  },
  {
    id: "cards",
    label: "Cards",
    description: "Scannable record and metric tiles for triage.",
    bestFor: "Account and supplier comparisons",
  },
  {
    id: "timeline",
    label: "Timeline",
    description: "Chronological events, due dates, and mail milestones.",
    bestFor: "Late order slippage and case history",
  },
  {
    id: "evidence",
    label: "Evidence",
    description: "Exact record handles, SQL queries, and provenance checks.",
    bestFor: "Verification and audit review",
  },
];

export const MCP_SOURCES: readonly McpSourceSpec[] = [
  {
    id: "erp",
    label: "ERP (BC & Sage)",
    shortLabel: "ERP",
    group: "Core systems",
    description: "Purchase orders, sales orders, receipts, invoices, items, and ledger history.",
    defaultEnabled: true,
    readOnly: true,
    tools: ["plx.find", "plx.object", "plx.around", "plx.sql"],
  },
  {
    id: "mission_control",
    label: "Mission Control",
    shortLabel: "MC",
    group: "Core systems",
    description: "Production schedule, assembly orders, BOM availability, and floor tasks.",
    defaultEnabled: true,
    readOnly: true,
    tools: ["plx.find", "plx.object", "plx.investigate"],
  },
  {
    id: "portal",
    label: "Customer Portal",
    shortLabel: "Portal",
    group: "Core systems",
    description: "Receiving logs, QC inspection state, and portal workflows.",
    defaultEnabled: true,
    readOnly: true,
    tools: ["plx.find", "plx.object", "plx.timeline"],
  },
  {
    id: "mail",
    label: "Outlook Mail",
    shortLabel: "Mail",
    group: "Comms",
    description: "Reader-scoped supplier and customer email threads plus attachments.",
    defaultEnabled: true,
    readOnly: true,
    tools: ["plx.search", "plx.object"],
  },
  {
    id: "teams",
    label: "Microsoft Teams",
    shortLabel: "Teams",
    group: "Comms",
    description: "Reader-scoped channel discussions, escalations, and internal threads.",
    defaultEnabled: true,
    readOnly: true,
    tools: ["plx.search", "plx.timeline"],
  },
  {
    id: "sharepoint",
    label: "SharePoint Docs",
    shortLabel: "SharePoint",
    group: "Docs",
    description: "SOPs, COAs, quotes, specs, and indexed PDF or Office files.",
    defaultEnabled: true,
    readOnly: true,
    tools: ["plx.search", "plx.object"],
  },
  {
    id: "meetings",
    label: "Meetings & Notes",
    shortLabel: "Meetings",
    group: "Docs",
    description: "Calendar meetings and their follow-ups.",
    defaultEnabled: true,
    readOnly: true,
    tools: ["plx.search", "plx.timeline"],
  },
  {
    id: "genie_mcp",
    label: "Measures",
    shortLabel: "Measures",
    group: "Analytics",
    description: "Business measures such as revenue, margin and receivables, with their definitions.",
    defaultEnabled: true,
    readOnly: true,
    tools: ["genie_list_measures", "genie_run_measure", "genie_list_views", "genie_space_context"],
  },
];

/** What the Sources picker offers: one row per kind of source the search can actually keep apart.
 * ERP, Mission Control, the Customer Portal, meetings and measures are one store on the server
 * (operator_api.ask_optionality._SEARCH_SOURCE_MAP maps them all to `records`), so unticking only one
 * of them restricted nothing: they are one choice here. */
export interface SourceChoice {
  id: string;
  label: string;
  description: string;
  ids: readonly McpSourceId[];
}

export const SOURCE_CHOICES: readonly SourceChoice[] = [
  {
    id: "records",
    label: "Business records",
    description: "Orders, invoices, receipts, items, batches and tasks from Business Central, Sage, Mission Control and the Customer Portal, plus measures.",
    ids: ["erp", "mission_control", "portal", "meetings", "genie_mcp"],
  },
  { id: "mail", label: "Outlook mail", description: "Email threads and their attachments.", ids: ["mail"] },
  { id: "teams", label: "Microsoft Teams", description: "Team chats and channel messages.", ids: ["teams"] },
  { id: "sharepoint", label: "SharePoint files", description: "Documents and files in SharePoint.", ids: ["sharepoint"] },
];

/** True when the search may read `choice`: any of its source ids is in `sources` (the server lets
 * one id open the whole store). */
export function sourceChoiceOn(choice: SourceChoice, sources: readonly McpSourceId[]): boolean {
  return choice.ids.some((id) => sources.includes(id));
}

/** The labels of the source choices the search may read under `sources`. */
export function sourceChoiceLabels(sources: readonly McpSourceId[]): string[] {
  return SOURCE_CHOICES.filter((c) => sourceChoiceOn(c, sources)).map((c) => c.label);
}

export const SLASH_COMMANDS: readonly AskSlashCommand[] = [
  {
    id: "brief",
    command: "/brief",
    label: "Executive Brief",
    description: "Cross-system executive status brief with top risks and owners.",
    category: "research",
    mode: "deep",
    defaultFormat: "brief",
    recommendedSources: ALL_MCP_SOURCE_IDS,
    usage: "/brief <topic or time window>",
    promptPrefix: "Prepare an executive brief covering status, quantified exposure, and owners for",
    requiresArg: false,
    aliases: ["/exec", "/summary"],
  },
  {
    id: "excel",
    command: "/excel",
    label: "Build Excel Workbook",
    description: "Create a formatted multi-tab Excel tracker (.xlsx) from live records.",
    category: "build",
    mode: "builder",
    defaultFormat: "table",
    recommendedSources: ["erp", "portal", "genie_mcp"],
    usage: "/excel <dataset or tracker to build>",
    promptPrefix: "Build an Excel workbook (.xlsx) with clean columns, totals, and cited sources for",
    requiresArg: true,
    aliases: ["/xlsx", "/sheet"],
  },
  {
    id: "memo",
    command: "/memo",
    label: "Draft Structured Memo",
    description: "Create a cited Word memo (.docx) ready for team or leadership review.",
    category: "build",
    mode: "builder",
    defaultFormat: "brief",
    recommendedSources: ["erp", "mail", "sharepoint", "meetings"],
    usage: "/memo <subject or record>",
    promptPrefix: "Draft a structured memo (Word .docx deliverable) with cited facts for",
    requiresArg: true,
    aliases: ["/doc", "/word"],
  },
  {
    id: "compare",
    command: "/compare",
    label: "Compare & Reconcile",
    description: "Compare two periods, suppliers, SKUs, or ERP versus Portal values.",
    category: "research",
    mode: "deep",
    defaultFormat: "table",
    recommendedSources: ["erp", "portal", "genie_mcp"],
    usage: "/compare <A vs B or period comparison>",
    promptPrefix: "Compare and reconcile the differences, variances, and root causes for",
    requiresArg: true,
    aliases: ["/diff", "/variance"],
  },
  {
    id: "po",
    command: "/po",
    label: "PO Deep Check",
    description: "Trace a purchase order across ERP lines, receipts, QC holds, and mail.",
    category: "lookup",
    mode: "deep",
    defaultFormat: "timeline",
    recommendedSources: ["erp", "portal", "mail", "sharepoint"],
    usage: "/po <PO number or supplier>",
    promptPrefix: "Investigate purchase order status, due dates, receipts, QC state, and supplier comms for",
    requiresArg: true,
    aliases: ["/purchase"],
  },
  {
    id: "customer",
    command: "/customer",
    label: "Customer 360",
    description: "Summarize open orders, slippage risk, AR aging, credits, and emails.",
    category: "lookup",
    mode: "deep",
    defaultFormat: "cards",
    recommendedSources: ["erp", "portal", "mail", "teams", "meetings", "genie_mcp"],
    usage: "/customer <customer name or order>",
    promptPrefix: "Compile a Customer 360 brief covering open orders, on-time risk, AR, and comms for",
    requiresArg: true,
    aliases: ["/account"],
  },
  {
    id: "supplier",
    command: "/supplier",
    label: "Supplier Check",
    description: "Review open POs, lead-time slippage, quality holds, and open threads.",
    category: "lookup",
    mode: "deep",
    defaultFormat: "cards",
    recommendedSources: ["erp", "portal", "mail", "sharepoint", "genie_mcp"],
    usage: "/supplier <supplier name>",
    promptPrefix: "Summarize open POs, delivery reliability, QC holds, and open threads for supplier",
    requiresArg: true,
    aliases: ["/sup"],
  },
  {
    id: "meeting",
    command: "/meeting",
    label: "Meeting Follow-up",
    description: "Pull decisions, open commitments, and owners from attended calls.",
    category: "lookup",
    mode: "deep",
    defaultFormat: "timeline",
    recommendedSources: ["meetings", "mail", "teams", "erp"],
    usage: "/meeting <topic, person, or date>",
    promptPrefix: "Summarize meeting decisions, action commitments, and unresolved follow-ups about",
    requiresArg: false,
    aliases: ["/notes", "/call"],
  },
  {
    id: "chase",
    command: "/chase",
    label: "Draft Chase Note",
    description: "Prepare a cited supplier or customer follow-up draft for explicit approval.",
    category: "action",
    mode: "action",
    defaultFormat: "brief",
    recommendedSources: ["erp", "portal", "mail", "teams"],
    usage: "/chase <PO, SO, invoice, or party>",
    promptPrefix: "Draft a concise, cited follow-up message for explicit approval regarding",
    requiresArg: true,
    aliases: ["/followup"],
  },
  {
    id: "switch",
    command: "/switch",
    label: "Propose a Record Change",
    description: "Prepare a field change for review. Nothing changes until you confirm it.",
    category: "action",
    mode: "action",
    defaultFormat: "evidence",
    recommendedSources: ["erp", "portal", "mission_control"],
    usage: "/switch <record and proposed update>",
    promptPrefix: "Prepare a field change proposal (preview only, no auto-commit) for",
    requiresArg: true,
    aliases: ["/update"],
  },
  {
    id: "sql",
    command: "/sql",
    label: "Query Records and Measures",
    description: "Run a read-only query against business records and measures.",
    category: "lookup",
    mode: "fast",
    defaultFormat: "table",
    recommendedSources: ["erp", "genie_mcp"],
    usage: "/sql <metric, question, or breakdown>",
    promptPrefix: "Query the business records and return the cited rows and SQL statement for",
    requiresArg: true,
    aliases: ["/query", "/measure"],
  },
  {
    id: "chart",
    command: "/chart",
    label: "Visualize Data",
    description: "Produce a trend, comparison, or distribution chart from live figures.",
    category: "build",
    mode: "fast",
    defaultFormat: "chart",
    recommendedSources: ["erp", "genie_mcp"],
    usage: "/chart <metric by dimension or time>",
    promptPrefix: "Generate a chart with clean labels, breakdown, and underlying data for",
    requiresArg: true,
    aliases: ["/plot", "/graph"],
  },
  {
    id: "draft",
    command: "/draft",
    label: "Template-Backed Draft",
    description: "Fill a saved template from verified record facts and highlight checks.",
    category: "action",
    mode: "action",
    defaultFormat: "brief",
    recommendedSources: ["erp", "portal", "mail", "sharepoint"],
    usage: "/draft <template name> for <record>",
    promptPrefix: "Draft using applicable templates and cited record facts for",
    requiresArg: true,
    aliases: ["/template"],
  },
  {
    id: "playbook",
    command: "/playbook",
    label: "Run Operational Playbook",
    description: "Execute a departmental workflow across ERP, Portal, QC, and Comms.",
    category: "research",
    mode: "deep",
    defaultFormat: "cards",
    recommendedSources: ["erp", "mission_control", "portal", "mail", "teams", "sharepoint"],
    usage: "/playbook <department or workflow>",
    promptPrefix: "Run the operational playbook workflow with cited findings and next actions for",
    requiresArg: false,
    aliases: ["/skill"],
  },
];

export const ASK_DEPARTMENTS: readonly { id: AskDepartment; label: string }[] = [
  { id: "all", label: "All" },
  { id: "purchasing", label: "Purchasing" },
  { id: "sales", label: "Sales" },
  { id: "quality", label: "Quality" },
  { id: "operations", label: "Operations" },
  { id: "finance", label: "Finance" },
  { id: "executive", label: "Executive" },
];

export const DEPARTMENT_SKILLS: readonly AskSkillSpec[] = [
  {
    id: "purchasing-late-po-triage",
    title: "Late & Unconfirmed PO Triage",
    department: "purchasing",
    description: "Rank late and unconfirmed POs, check supplier email threads, and stage chase drafts.",
    command: "/po",
    mode: "deep",
    defaultFormat: "table",
    sources: ["erp", "portal", "mail"],
    prompt: "Which open purchase orders are late or unconfirmed, which customer orders depend on them, and which suppliers have not replied?",
    kind: "department_skill",
    readOnly: true,
  },
  {
    id: "purchasing-supplier-scorecard",
    title: "Supplier Lead-Time & QC Scorecard",
    department: "purchasing",
    description: "Compare supplier delivery reliability, receipt quantity mismatches, and holds.",
    command: "/supplier",
    mode: "deep",
    defaultFormat: "cards",
    sources: ["erp", "portal", "genie_mcp", "mail"],
    prompt: "Compare supplier lead-time slippage, receipt mismatches, and quality holds over the last 90 days.",
    kind: "department_skill",
    readOnly: true,
  },
  {
    id: "sales-customer-at-risk",
    title: "At-Risk Customer Orders & Promise Dates",
    department: "sales",
    description: "Spot customer orders threatened by shortages or slipped promise dates.",
    command: "/customer",
    mode: "deep",
    defaultFormat: "cards",
    sources: ["erp", "mission_control", "portal", "mail"],
    prompt: "Which open sales orders risk missing their promised ship dates due to shortages or late POs, and which customers should we notify first?",
    kind: "department_skill",
    readOnly: true,
  },
  {
    id: "sales-quote-conversion",
    title: "Stale Quotes & Margin Check",
    department: "sales",
    description: "Surface quotes without follow-on orders and pricing below typical margin.",
    command: "/compare",
    mode: "deep",
    defaultFormat: "table",
    sources: ["erp", "mail", "genie_mcp"],
    prompt: "List accepted or aging quotes without sales orders and lines priced below typical margin.",
    kind: "department_skill",
    readOnly: true,
  },
  {
    id: "quality-hold-release",
    title: "QC Hold & Missing Inspection Sweep",
    department: "quality",
    description: "Identify receipts missing QC sign-off, aging holds, expiring COAs, and lots.",
    command: "/playbook",
    mode: "deep",
    defaultFormat: "table",
    sources: ["erp", "portal", "sharepoint", "teams"],
    prompt: "Which received lots are on quality hold, missing inspection records, or nearing certificate expiry?",
    kind: "department_skill",
    readOnly: true,
  },
  {
    id: "quality-lot-traceability",
    title: "Lot Trace & Label Compliance",
    department: "quality",
    description: "Trace lots across receipts, assemblies, and unapproved label revisions.",
    command: "/compare",
    mode: "deep",
    defaultFormat: "timeline",
    sources: ["erp", "mission_control", "sharepoint"],
    prompt: "Check lots with pending label revision approvals or blocked assembly components.",
    kind: "department_skill",
    readOnly: true,
  },
  {
    id: "ops-schedule-shortages",
    title: "Production Schedule & Blockers",
    department: "operations",
    description: "Review Mission Control assembly bottlenecks, stalled tasks, and stock-outs.",
    command: "/playbook",
    mode: "deep",
    defaultFormat: "timeline",
    sources: ["mission_control", "erp", "portal", "teams"],
    prompt: "Which production runs and assembly orders are blocked by component shortages or stalled tasks this week?",
    kind: "department_skill",
    readOnly: true,
  },
  {
    id: "ops-daily-excel-tracker",
    title: "Daily Operations Excel Tracker",
    department: "operations",
    description: "Export prioritized late POs, shortages, and holds into a formatted workbook.",
    command: "/excel",
    mode: "builder",
    defaultFormat: "table",
    sources: ["erp", "mission_control", "portal"],
    prompt: "Build a daily operations Excel tracker covering late POs, component shortages, and open QC holds.",
    kind: "department_skill",
    readOnly: true,
  },
  {
    id: "finance-revenue-margin-why",
    title: "Revenue & Margin Variance Analysis",
    department: "finance",
    description: "Decompose revenue and gross margin shifts by customer, SKU, and currency.",
    command: "/compare",
    mode: "deep",
    defaultFormat: "chart",
    sources: ["erp", "genie_mcp"],
    prompt: "Why did revenue and gross margin change this period versus prior period across currencies and customers?",
    kind: "department_skill",
    readOnly: true,
    requiresFinance: true,
  },
  {
    id: "finance-ar-ap-aging",
    title: "AR Collections & Uninvoiced Shipments",
    department: "finance",
    description: "Track overdue receivables, shipped-not-invoiced orders, and short payments.",
    command: "/sql",
    mode: "fast",
    defaultFormat: "table",
    sources: ["erp", "genie_mcp", "mail"],
    prompt: "Show overdue receivables by customer, shipped orders pending invoice, and recent short payments.",
    kind: "department_skill",
    readOnly: true,
    requiresFinance: true,
  },
  {
    id: "exec-weekly-cross-system-brief",
    title: "Executive Weekly Operating Brief",
    department: "executive",
    description: "Synthesize KPIs, major delivery risks, key customer updates, and commitments.",
    command: "/brief",
    mode: "deep",
    defaultFormat: "brief",
    sources: ALL_MCP_SOURCE_IDS,
    prompt: "Prepare an executive operating brief across revenue, delivery risk, quality holds, and open leadership commitments.",
    kind: "department_skill",
    readOnly: true,
  },
  {
    id: "exec-meeting-commitments",
    title: "Meeting Commitments & Follow-Up Rollup",
    department: "executive",
    description: "Reconcile spoken commitments from attended calls against ERP and email reality.",
    command: "/meeting",
    mode: "deep",
    defaultFormat: "timeline",
    sources: ["meetings", "mail", "teams", "erp"],
    prompt: "List open action items and commitments from recent meetings alongside current record status.",
    kind: "department_skill",
    readOnly: true,
  },
];

const COMMAND_BY_TOKEN = new Map<string, AskSlashCommand>();
for (const cmd of SLASH_COMMANDS) {
  COMMAND_BY_TOKEN.set(cmd.command.toLowerCase(), cmd);
  COMMAND_BY_TOKEN.set(`/${cmd.id.toLowerCase()}`, cmd);
  for (const alias of cmd.aliases) {
    COMMAND_BY_TOKEN.set(alias.toLowerCase(), cmd);
  }
}

const SLASH_INPUT_RE = /^\s*(\/[A-Za-z0-9_-]*)(?:\s+([\s\S]*))?$/;

/** Parse leading `/command args` from composer or palette input. */
export function parseSlashInput(raw: string): ParsedSlashInput {
  const match = SLASH_INPUT_RE.exec(raw ?? "");
  if (!match) {
    return {
      hasSlash: false,
      token: "",
      args: (raw ?? "").trim(),
      exactCommand: null,
      filterQuery: "",
    };
  }
  const token = match[1].toLowerCase();
  const args = (match[2] ?? "").trim();
  const exactCommand = COMMAND_BY_TOKEN.get(token) ?? null;
  const hasTrailingSpace = /^\s*\/[A-Za-z0-9_-]+\s/.test(raw ?? "");
  return {
    hasSlash: true,
    token,
    args,
    exactCommand,
    filterQuery: hasTrailingSpace && exactCommand ? "" : token.slice(1),
  };
}

function fuzzyScore(query: string, haystacks: readonly string[]): number {
  const q = query.trim().toLowerCase().replace(/^\/+/, "");
  if (!q) return 1;
  let best = 0;
  for (const raw of haystacks) {
    const s = raw.toLowerCase();
    const cleaned = s.replace(/^\/+/, "");
    if (cleaned === q) return 100;
    if (cleaned.startsWith(q)) {
      best = Math.max(best, 80);
      continue;
    }
    const idx = cleaned.indexOf(q);
    if (idx !== -1) {
      best = Math.max(best, 60 - Math.min(idx, 20));
      continue;
    }
    // Ordered character subsequence match
    let qi = 0;
    for (let si = 0; si < cleaned.length && qi < q.length; si++) {
      if (cleaned[si] === q[qi]) qi++;
    }
    if (qi === q.length) best = Math.max(best, 30);
  }
  return best;
}

function scoreSlashCommand(query: string, cmd: AskSlashCommand): number {
  const q = query.trim().toLowerCase().replace(/^\/+/, "");
  if (!q) return 1;

  const primaryNames = [cmd.command.replace(/^\/+/, "").toLowerCase(), cmd.id.toLowerCase()];
  for (const name of primaryNames) {
    if (name === q) return 1000;
  }
  for (const name of primaryNames) {
    if (name.startsWith(q)) return 800;
  }

  const aliasNames = cmd.aliases.map((a) => a.replace(/^\/+/, "").toLowerCase());
  for (const alias of aliasNames) {
    if (alias === q) return 700;
  }
  for (const alias of aliasNames) {
    if (alias.startsWith(q)) return 600;
  }

  for (const name of primaryNames) {
    const idx = name.indexOf(q);
    if (idx !== -1) return 500 - Math.min(idx, 20);
  }
  for (const alias of aliasNames) {
    const idx = alias.indexOf(q);
    if (idx !== -1) return 400 - Math.min(idx, 20);
  }

  // Subsequence on primary command/alias beats loose description matches
  const primarySub = fuzzyScore(q, primaryNames);
  if (primarySub >= 30) return 300 + primarySub;
  const aliasSub = fuzzyScore(q, aliasNames);
  if (aliasSub >= 30) return 200 + aliasSub;

  return fuzzyScore(q, [cmd.label, cmd.category, cmd.description]);
}

/** Filter and rank slash commands by fuzzy query, prioritizing primary command matches over aliases. */
export function filterSlashCommands(
  query: string,
  commands: readonly AskSlashCommand[] = SLASH_COMMANDS,
): AskSlashCommand[] {
  const cleaned = query.trim();
  if (!cleaned) return [...commands];
  return commands
    .map((cmd) => ({
      cmd,
      score: scoreSlashCommand(cleaned, cmd),
    }))
    .filter((entry) => entry.score > 0)
    .sort((a, b) => b.score - a.score || a.cmd.command.localeCompare(b.cmd.command))
    .map((entry) => entry.cmd);
}

/** Filter skills/playbooks by department and fuzzy query. */
export function filterSkills(
  query: string,
  department: AskDepartment = "all",
  skills: readonly AskSkillSpec[] = DEPARTMENT_SKILLS,
): AskSkillSpec[] {
  const byDept =
    department === "all" ? skills : skills.filter((s) => s.department === department);
  const cleaned = query.trim();
  if (!cleaned) return [...byDept];
  return byDept
    .map((skill) => ({
      skill,
      score: fuzzyScore(cleaned, [
        skill.title,
        skill.department,
        skill.command,
        skill.description,
        skill.prompt,
      ]),
    }))
    .filter((entry) => entry.score > 0)
    .sort((a, b) => b.score - a.score || a.skill.title.localeCompare(b.skill.title))
    .map((entry) => entry.skill);
}

/** Expand a chosen slash command plus optional arguments into an executable prompt. */
export function expandCommandPrompt(
  command: AskSlashCommand,
  args: string,
  skill?: AskSkillSpec | null,
): string {
  const cleanArgs = args.trim();
  if (command.id === "draft") {
    if (cleanArgs) {
      return /\btemplate\b/i.test(cleanArgs)
        ? cleanArgs
        : `${command.promptPrefix}: ${cleanArgs}`;
    }
    return skill ? skill.prompt : command.promptPrefix;
  }
  if (cleanArgs) return `${command.promptPrefix}: ${cleanArgs}`;
  if (skill?.prompt) return skill.prompt;
  return command.promptPrefix;
}

/** Combine raw composer text + optionality controls into final Ask submission parameters. */
export function resolveAskExecution(
  input: string,
  config: AskOptionalityConfig,
  skills: readonly AskSkillSpec[] = DEPARTMENT_SKILLS,
): ResolvedAskExecution {
  const parsed = parseSlashInput(input);
  const activeSkill = config.skillId
    ? skills.find((s) => s.id === config.skillId) ?? null
    : null;
  const cmd = parsed.exactCommand;

  let mode: AskModeId = config.mode;
  if (mode === "auto" && cmd) mode = cmd.mode;
  else if (mode === "auto" && activeSkill) mode = activeSkill.mode;

  let format: AskDisplayFormatId = config.format;
  if (cmd && config.format === "brief" && cmd.defaultFormat !== "brief") {
    format = cmd.defaultFormat;
  }

  const validSourceSet = new Set(ALL_MCP_SOURCE_IDS);
  const normalizedSources = config.sources.filter((s): s is McpSourceId =>
    validSourceSet.has(s),
  );
  const sources =
    normalizedSources.length > 0
      ? normalizedSources
      : cmd
        ? [...cmd.recommendedSources]
        : [...ALL_MCP_SOURCE_IDS];

  const trimmedInput = input.trim();
  let cleanPrompt = cmd
    ? expandCommandPrompt(cmd, parsed.args, activeSkill)
    : trimmedInput || activeSkill?.prompt || "";

  // Preserve custom source scope / output hints only when deliberately narrowed below all sources.
  const tags: string[] = [];
  if (sources.length > 0 && sources.length < ALL_MCP_SOURCE_IDS.length) {
    tags.push(`Sources: ${sourceChoiceLabels(sources).join(", ")}`);
  }
  if (mode === "builder" && format !== "brief") {
    tags.push(`Output view: ${format}`);
  }
  if (tags.length > 0 && cleanPrompt) {
    cleanPrompt = `${cleanPrompt} [${tags.join(" | ")}]`;
  }

  return {
    cleanPrompt,
    mode,
    deep: mode === "deep" || mode === "builder",
    format,
    sources,
    commandId: cmd?.id ?? null,
    command: cmd?.command ?? null,
    skillId: activeSkill?.id ?? null,
  };
}

/** Build a clean `/ask?...` route carrying query and optionality parameters. */
export function buildAskHref(options: {
  q?: string;
  mode?: AskModeId;
  format?: AskDisplayFormatId;
  sources?: readonly McpSourceId[];
  skill?: string;
  objectId?: string;
}): string {
  const params = new URLSearchParams();
  if (options.q?.trim()) params.set("q", options.q.trim());
  if (options.objectId?.trim()) params.set("object", options.objectId.trim());
  if (options.mode && options.mode !== "auto") params.set("mode", options.mode);
  if (options.format && options.format !== "brief") params.set("format", options.format);
  if (options.sources && options.sources.length > 0 && options.sources.length < ALL_MCP_SOURCE_IDS.length) {
    params.set("sources", options.sources.join(","));
  }
  if (options.skill?.trim()) params.set("skill", options.skill.trim());
  const qs = params.toString();
  return qs ? `/ask?${qs}` : "/ask";
}
