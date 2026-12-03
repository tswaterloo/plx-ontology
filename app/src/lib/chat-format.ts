import { stripPortedContextPrefix } from "@/lib/ask-port";

const TITLE_MAX_CHARS = 36;
const SPACE_PREFIX = /^Focus\s+on\s+[^:]{1,140}:\s*/i;
const TRAILING_PARENS = /\s*\([^)]*\)?\s*$/;
const TRAILING_FILLER = /(?:\s+(?:right\s+now|this\s+today|today\s+please|for\s+me|please|asap|thanks|thank\s+you))+[.?!,;:]*\s*$/i;
const LEADING_FILLER = /^(?:hey\s+petra[,:]?\s*|hi[,:]?\s*|hello[,:]?\s*|no[,\s]+any\s+other\s+|no[,\s]+|any\s+other\s+|actually[,\s]+|wait[,\s]+|also[,\s]+|okay[,\s]+|ok[,\s]+|well[,\s]+|so[,\s]+|can\s+you\s+|could\s+you\s+|would\s+you\s+|please\s+|figure\s+out\s+|find\s+out\s+|show\s+me\s+|tell\s+me\s+|give\s+me\s+|help\s+me\s+|list\s+(?:all\s+|me\s+)?|plot\s+(?:me\s+|our\s+|the\s+)?|graph\s+(?:me\s+|our\s+|the\s+)?|chart\s+(?:me\s+|our\s+|the\s+)?|check\s+(?:on\s+|our\s+|my\s+)?|i\s+want\s+to\s+know\s+|i\s+need\s+to\s+know\s+|i\s+need\s+to\s+|remember\s+(?:that\s+)?(?:i\s+(?:want|prefer|like|always\s+want|need)\s+(?:to\s+)?)?|our\s+|my\s+|the\s+)/i;

const TODAY_PRIORITIES_RE = /^(?:what\s+(?:do\s+i|should\s+i|have\s+i\s+got)\s+(?:have\s+to\s+|need\s+to\s+)?do\b.*(?:today|this\s+morning|now)?|my\s+(?:tasks?|priorities|to[- ]?dos?)\s+(?:for\s+)?(?:this\s+)?today\b)/i;
const NEEDS_ATTENTION_RE = /^(?:is\s+there\s+)?anything\s+(?:that\s+)?needs?\s+(?:my\s+)?attention\b/i;
const CHART_OVERVIEW_RE = /^(?:chart\s+and\s+(?:give|show|tell)\s+me\s+(?:all\s+)?(?:info|information|details?)\s+(?:about|on|for)\s+|(?:give|show|tell)\s+me\s+(?:all\s+)?(?:info|information|details?|everything)\s+(?:about|on|for)\s+)(.+)$/i;
const PREPARE_DOC_RE = /^(?:prepare|create|write|draft|make|build)\s+(?:me\s+)?(?:a\s+|an\s+)?(?:document|doc|report|brief|summary|memo)\s+(?:for|about|on)\s+(?:our\s+|my\s+|the\s+)?(.+)$/i;
const WHATS_GOING_ON_RE = /^(?:what'?s|whats|what\s+is)\s+(?:going\s+on|happening|up|the\s+status)\s+(?:with|on|for)\s+(?:our\s+|the\s+)?(.+)$/i;
const BAR_CHART_RE = /^(?:(?:bar|line|pie|area|stacked)\s+)?chart\s+(?:of|for|showing)\s+(?:our\s+|my\s+|the\s+)?(.+)$/i;
const INVOICE_CURRENCY_RE = /^what\s+did\s+we\s+invoice\s+in\s+(usd|cad|eur|gbp)\b/i;
const TOP_SUPPLIER_RE = /^which\s+suppliers?\s+(?:has|have)\s+the\s+most\b/i;
const WHICH_ARE_RE = /^which\s+(?:of\s+(?:our|my|the)\s+)?(.+?)\s+(?:are|is|were|have)\s+([a-z0-9\s-]{2,24})[?.\s]*$/i;
const WHICH_PREFIX_RE = /^which\s+(?:of\s+(?:our|my|the)\s+)?/i;

const DANGLING_TAIL_WORDS = new Set([
  "and", "or", "but", "so", "why", "how", "what", "when", "where", "which", "who",
  "the", "a", "an", "to", "of", "for", "in", "on", "at", "by", "with", "from",
  "about", "into", "as", "if", "because", "is", "are", "was", "were", "be", "been",
  "that", "this", "these", "those", "it", "my", "our", "your", "their", "create",
  "make", "right", "now", "please", "last", "next", "very", "most", "all",
]);

const MINOR_TITLE_WORDS = new Set([
  "a", "an", "and", "as", "at", "by", "for", "from", "in", "into", "of",
  "on", "or", "per", "the", "to", "vs", "with",
]);

const ACRONYM_MAP: Record<string, string> = {
  usd: "USD",
  cad: "CAD",
  eur: "EUR",
  gbp: "GBP",
  po: "PO",
  pos: "POs",
  so: "SO",
  sos: "SOs",
  qc: "QC",
  qa: "QA",
  erp: "ERP",
  bc: "BC",
  ytd: "YTD",
  mtd: "MTD",
  qtd: "QTD",
  sku: "SKU",
  skus: "SKUs",
  coa: "COA",
  coas: "COAs",
  "3pl": "3PL",
  ap: "AP",
  ar: "AR",
  kpi: "KPI",
  kpis: "KPIs",
  bom: "BOM",
  eta: "ETA",
  etas: "ETAs",
  sql: "SQL",
  pdf: "PDF",
  xlsx: "XLSX",
  rfq: "RFQ",
  rma: "RMA",
  mc: "MC",
  q1: "Q1",
  q2: "Q2",
  q3: "Q3",
  q4: "Q4",
};

function formatTitleWord(word: string, index: number): string {
  if (!word) return word;
  const m = /^([^A-Za-z0-9]*)(.*?)([^A-Za-z0-9]*)$/.exec(word);
  if (!m) return word;
  const [, lead, core, trail] = m;
  if (!core) return word;
  const low = core.toLowerCase();
  if (ACRONYM_MAP[low]) return `${lead}${ACRONYM_MAP[low]}${trail}`;
  if (/\d/.test(core) && /[A-Za-z]/.test(core)) return `${lead}${core.toUpperCase()}${trail}`;
  if (core.length >= 2 && core === core.toUpperCase() && /[A-Z]/.test(core)) return `${lead}${core}${trail}`;
  if (index > 0 && MINOR_TITLE_WORDS.has(low)) return `${lead}${low}${trail}`;
  if (core.includes("-")) {
    const parts = core.split("-").map((p) => {
      const pl = p.toLowerCase();
      if (ACRONYM_MAP[pl]) return ACRONYM_MAP[pl];
      return p ? p[0].toUpperCase() + p.slice(1).toLowerCase() : "";
    });
    return `${lead}${parts.join("-")}${trail}`;
  }
  return `${lead}${core[0].toUpperCase()}${core.slice(1)}${trail}`;
}

function toTitleCase(text: string): string {
  return text
    .split(" ")
    .filter(Boolean)
    .map((w, i) => formatTitleWord(w, i))
    .join(" ");
}

function trimDanglingTail(text: string, minWords = 2): string {
  const words = text.split(" ").filter(Boolean);
  while (words.length > minWords) {
    const tail = words[words.length - 1].toLowerCase().replace(/[^a-z0-9]+$/g, "");
    if (!tail || DANGLING_TAIL_WORDS.has(tail)) words.pop();
    else break;
  }
  return words.join(" ").replace(/[,;:\-?!.]+$/, "").trim();
}

function capOnWordBoundary(text: string, maxChars = TITLE_MAX_CHARS): string {
  const cleaned = text.trim().replace(/[,;:\-]+$/, "").trim();
  if (cleaned.length <= maxChars) {
    return trimDanglingTail(cleaned, 2) || cleaned;
  }
  const window = cleaned.slice(0, maxChars);
  const cutAt = window.lastIndexOf(" ");
  const clipped = (cutAt >= 12 ? window.slice(0, cutAt) : window).replace(/[,;:\-?!.]+$/, "").trim();
  return trimDanglingTail(clipped, 2) || clipped;
}

/**
 * Client-side title cleaner (mirrored 1:1 in `operator_api/chat_titles.py`):
 * turns raw conversational prompts into short topic titles capped at ~36 chars on word boundaries.
 */
export function cleanChatTitle(raw: string, named = false): string {
  const collapsed = raw.trim().replace(/\s+/g, " ");
  if (!collapsed) return "Untitled Chat";
  if (named) return collapsed;

  const withoutPort = stripPortedContextPrefix(raw).cleanQuestion.replace(/\s+/g, " ").trim();
  let cleaned = (withoutPort || collapsed).replace(SPACE_PREFIX, "").trim();

  const firstBreak = cleaned.search(/[?!.]\s+/);
  if (firstBreak >= 10) {
    cleaned = cleaned.slice(0, firstBreak).trim();
  }

  cleaned = cleaned.replace(TRAILING_PARENS, "").trim();
  cleaned = cleaned.replace(/\.{2,}$/, "").trim();
  cleaned = cleaned.replace(/[?!.]+$/, "").trim();
  cleaned = cleaned.replace(TRAILING_FILLER, "").trim();

  if (TODAY_PRIORITIES_RE.test(cleaned)) return "Today's Priorities";
  if (NEEDS_ATTENTION_RE.test(cleaned)) return "Items Needing Attention";

  const overviewMatch = CHART_OVERVIEW_RE.exec(cleaned);
  if (overviewMatch) {
    const subj = capOnWordBoundary(toTitleCase(trimDanglingTail(overviewMatch[1], 1)), TITLE_MAX_CHARS - 9);
    if (subj) return `${subj} Overview`;
  }

  const docMatch = PREPARE_DOC_RE.exec(cleaned);
  if (docMatch) {
    const subj = capOnWordBoundary(toTitleCase(trimDanglingTail(docMatch[1], 1)), TITLE_MAX_CHARS - 9);
    if (subj) return `${subj} Document`;
  }

  const statusMatch = WHATS_GOING_ON_RE.exec(cleaned);
  if (statusMatch) {
    const subj = capOnWordBoundary(
      toTitleCase(trimDanglingTail(statusMatch[1].replace(TRAILING_FILLER, "").trim(), 1)),
      TITLE_MAX_CHARS - 7,
    );
    if (subj) return `${subj} Status`;
  }

  const chartMatch = BAR_CHART_RE.exec(cleaned);
  if (chartMatch) {
    const core = chartMatch[1]
      .replace(TRAILING_FILLER, "")
      .split(/\b(?:for\s+the|over\s+the|in\s+the)\b/i)[0]
      .trim();
    const subj = capOnWordBoundary(toTitleCase(trimDanglingTail(core, 1)), TITLE_MAX_CHARS - 6);
    if (subj) return `${subj} Chart`;
  }

  const invMatch = INVOICE_CURRENCY_RE.exec(cleaned);
  if (invMatch) return `${invMatch[1].toUpperCase()} Invoicing`;

  if (TOP_SUPPLIER_RE.test(cleaned)) return "Top Supplier Comparison";

  const whichAreMatch = WHICH_ARE_RE.exec(cleaned);
  if (whichAreMatch) {
    const noun = whichAreMatch[1].trim();
    const adj = whichAreMatch[2].trim();
    if (
      noun.split(/\s+/).length <= 2 &&
      adj.split(/\s+/).length === 1 &&
      /^(?:late|overdue|open|blocked|missing)$/i.test(adj)
    ) {
      cleaned = `${adj} ${noun}`;
    } else {
      cleaned = noun;
    }
  } else if (WHICH_PREFIX_RE.test(cleaned)) {
    cleaned = cleaned.replace(WHICH_PREFIX_RE, "").replace(/\s+(?:are|is|were)\s*$/i, "").trim();
  }

  for (let i = 0; i < 5; i++) {
    const next = cleaned.replace(LEADING_FILLER, "").trim();
    if (!next || next === cleaned) break;
    cleaned = next;
  }

  cleaned = cleaned
    .replace(TRAILING_PARENS, "")
    .replace(TRAILING_FILLER, "")
    .replace(/\s+for\s+(20\d{2})\b/gi, " $1")
    .replace(/[,;:\-?!.]+$/, "")
    .trim();

  if (cleaned.length > 22) {
    cleaned = cleaned
      .replace(/\bpurchase\s+orders\b/gi, "POs")
      .replace(/\bpurchase\s+order\b/gi, "PO")
      .replace(/\bquality\s+control\b/gi, "QC");
  }

  cleaned = trimDanglingTail(cleaned, 2);
  cleaned = capOnWordBoundary(cleaned, TITLE_MAX_CHARS);

  const finalTitle = toTitleCase(cleaned || collapsed.slice(0, TITLE_MAX_CHARS));
  return finalTitle || "Untitled Chat";
}

/** Compact age label for sidebar rows ("now", "12m", "2h", "3d", "1w", "2mo"). */
export function compactAge(iso: string, now: Date = new Date()): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const s = Math.max(0, Math.round((now.getTime() - d.getTime()) / 1000));
  if (s < 60) return "now";
  const m = Math.round(s / 60);
  if (m < 60) return `${m}m`;
  const h = Math.round(m / 60);
  if (h < 24) return `${h}h`;
  const days = Math.round(h / 24);
  if (days < 7) return `${days}d`;
  if (days < 35) return `${Math.max(1, Math.round(days / 7))}w`;
  return `${Math.max(1, Math.round(days / 30))}mo`;
}
