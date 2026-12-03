// Sample questions for the Insights question box, per team. Each one is a question the pilot
// people ask (people profiles, 12-02) and each was asked live and its answer checked against
// the database before it was listed here (bank /data/scratch/pilot-1202/insights, the run named
// in `checked`). A question that stops answering right is taken out, never reworded to pass.
// Periods are said relative to today ("last month", "right now") so a listed question stays
// the one that was checked.

export type SampleGroup = {
  id: "leadership" | "purchasing" | "quality" | "customer_service";
  label: string;
  /** The reader's work roles (Me.roles) this group is shown first for. */
  roles: readonly string[];
  questions: readonly string[];
};

/** The run whose answers were checked against the database for every question below. */
export const SAMPLES_CHECKED = "12-02 live run, each answer matched the database";

export const SAMPLE_GROUPS: readonly SampleGroup[] = [
  {
    id: "leadership",
    label: "Leadership",
    roles: ["owner", "finance", "receivables"],
    questions: [
      "What were our sales last month?",
      "Who were our top 5 customers by revenue this year?",
      "How much do customers owe us that is overdue, per currency?",
      "How much have we invoiced Sidia this year?",
    ],
  },
  {
    id: "purchasing",
    label: "Purchasing",
    roles: ["purchasing", "payables"],
    questions: [
      "How many purchase orders did we place last month?",
      "Which suppliers did we spend the most with on purchase orders in the last 90 days?",
      "When did we last buy Plantaren 818, from whom, and at what price?",
      "How much do we owe suppliers that is overdue, per currency?",
    ],
  },
  {
    id: "quality",
    label: "Quality",
    roles: ["quality", "production_planning"],
    questions: [
      "How many batches are on quality hold right now?",
      "How many batches did we make last month?",
      "How many batches did each production line make last month?",
      "How many batches did QC reject in the last 90 days?",
    ],
  },
  {
    id: "customer_service",
    label: "Customer service",
    roles: ["customer_service"],
    questions: [
      "How many customer orders are late right now?",
      "Which customers have the most late orders?",
      "How many open sales orders do we have?",
      "How many sales orders did we book last month?",
    ],
  },
];

/** Sample questions for Deep (the box's multi-step mode): why and what-next questions, the
 * Decision Bot's insights prompts folded into the one box (owner 12-02). A why question has no
 * single database figure to match, so these are not in the checked bank above: the report's own
 * figures carry their sources. */
export const DEEP_QUESTIONS: readonly string[] = [
  "What drove the change in revenue and gross margin last month?",
  "Which of our numbers moved furthest from its usual level last month, and why?",
  "Why are customer orders late right now, and which customers are hit most?",
];

export interface SampleGroupHint {
  homeBasis?: string | null;
  itemIds?: readonly string[];
  withheldIds?: ReadonlySet<string>;
}

const ROLE_GROUP_PATTERNS: readonly { id: SampleGroup["id"]; re: RegExp }[] = [
  { id: "leadership", re: /\b(owner|ceo|cfo|coo|chief|president|executive|exec|founder|financ|accounting|controller|receivable)\b/ },
  { id: "purchasing", re: /purchas|procure|buyer|supply|sourc|payable/ },
  { id: "quality", re: /quality|qa|qc|regulat|lab\b|chemist|formulat|batch|production_planning|manufactur/ },
  { id: "customer_service", re: /sales|customer|service|account\s+manag|operations|shipping|receiving|warehouse|logistics|order/ },
];

function groupById(id: SampleGroup["id"]): SampleGroup {
  return SAMPLE_GROUPS.find((g) => g.id === id) ?? SAMPLE_GROUPS[0];
}

function inferGroupFromHint(hint: SampleGroupHint): SampleGroup | null {
  if (hint.homeBasis === "company") return groupById("leadership");
  const withheld = hint.withheldIds;
  const readable = (hint.itemIds ?? []).filter((id) => !withheld?.has(id));
  if (readable.length === 0) return null;

  const hasReadableFinance =
    hint.homeBasis !== "work" &&
    (readable.includes("measure_revenue") || readable.includes("measure_gross_margin"));
  if (hasReadableFinance) return groupById("leadership");

  const lead = readable.slice(0, 6);
  const scores: Record<Exclude<SampleGroup["id"], "leadership">, number> = {
    purchasing: 0,
    quality: 0,
    customer_service: 0,
  };
  for (let i = 0; i < lead.length; i++) {
    const id = lead[i];
    const weight = lead.length - i;
    if (/purchase|supplier|payable/.test(id)) scores.purchasing += weight;
    else if (/batch|complaint|quality|feedback/.test(id)) scores.quality += weight;
    else if (/order|customer|stock_vs_open/.test(id)) scores.customer_service += weight;
  }
  const best = (Object.entries(scores) as [Exclude<SampleGroup["id"], "leadership">, number][])
    .sort((a, b) => b[1] - a[1])[0];
  return best && best[1] > 0 ? groupById(best[0]) : null;
}

/** The group shown first: the first whose roles the reader has (the owner counts as the role
 * "owner"), or inferred from the viewer's scoped catalog/homeFit when roles are absent/View-As;
 * Leadership when none matches (roles unknown). */
export function firstGroup(
  roles: readonly string[] | undefined,
  owner: boolean | undefined,
  hint?: SampleGroupHint,
): SampleGroup {
  const mine = new Set([...(owner ? ["owner"] : []), ...(roles ?? [])]);
  const exact = SAMPLE_GROUPS.find((g) => g.roles.some((r) => mine.has(r)));
  if (exact) return exact;
  const lower = (roles ?? []).map((x) => x.toLowerCase());
  if (lower.length > 0) {
    const fuzzy = ROLE_GROUP_PATTERNS.find((p) => lower.some((r) => p.re.test(r)));
    if (fuzzy) return groupById(fuzzy.id);
  }
  if (hint) {
    const inferred = inferGroupFromHint(hint);
    if (inferred) return inferred;
  }
  return SAMPLE_GROUPS[0];
}
