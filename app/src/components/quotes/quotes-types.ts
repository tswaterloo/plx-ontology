import { formatMoney, groupDigits } from "@/lib/format";

export type QuoteCurrency = "CAD" | "USD";

export interface QuoteHeadline {
  option?: string | null;
  quantity?: string | null;
  unit?: string | null;
  price?: string | null;
  margin_cad?: string | null;
  margin_usd?: string | null;
  margin_pct?: string | null;
  making_money?: boolean | null;
  status?: string | null;
}

export interface QuoteListItem {
  id: string;
  customer: string | null;
  product: string | null;
  status: string;
  version: number;
  updated_at: string | null;
  headline: QuoteHeadline;
}

export interface QuoteListResponse {
  status: "ok";
  total: number;
  items: QuoteListItem[];
}

export interface QuoteCandidate {
  name?: string | null;
  customer_code?: string | null;
  item_code?: string | null;
  codes?: string | null;
  currency?: string | null;
  source_systems?: string[] | string | null;
}

export interface QuoteFxRate {
  rate: string;
  basis: string;
  label?: string | null;
  as_of?: string | null;
  age_days?: number | null;
  handle?: string | null;
}

export interface QuoteComponentSource {
  kind?: string;
  ref?: string | null;
  supplier?: string | null;
  date?: string | null;
  price?: string | null;
  currency?: string | null;
  how?: string | null;
  quantity?: string | null;
  handle?: string | null;
  why?: string | null;
  label?: string | null;
}

export interface QuoteSupplierChoice {
  supplier: string;
  price: string | null;
  currency: string | null;
  po: string;
  date: string | null;
  handle?: string | null;
}

export interface QuoteCostLine {
  key: string;
  role: string;
  item_code: string;
  name: string;
  qty_per_each?: string | null;
  item_handle?: string | null;
  bom_handle?: string | null;
  unit_price?: string | null;
  currency?: string | null;
  cost_cad_per_each?: string | null;
  price_label?: string | null;
  gap?: string | null;
  zero_price?: string | null;
  replaces?: string | null;
  order_price?: string | null;
  order_ref?: string | null;
  order_date?: string | null;
  basis?: {
    basis?: string;
    supplier?: string;
    from?: string;
    to?: string;
    po?: string;
  };
  newest_po?: {
    ref?: string | null;
    supplier?: string | null;
    date?: string | null;
    price?: string | null;
    currency?: string | null;
    vs_order_pct?: string | null;
  };
  choices?: QuoteSupplierChoice[];
  sources?: QuoteComponentSource[];
}

export interface QuoteDraftOption {
  id: string;
  label: string;
  product: {
    item_code?: string | null;
    fm_code?: string | null;
    name?: string | null;
    handle?: string | null;
    selling_unit?: string | null;
    each_per_unit?: string | null;
    each_basis?: string | null;
  };
  bom?: {
    order?: string | null;
    status?: string | null;
    date?: string | null;
    handle?: string | null;
  };
  lines: QuoteCostLine[];
  gaps: string[];
}

export interface QuoteFixedCost {
  key: string;
  label: string;
  amount: string;
  currency: string;
  source?: {
    kind?: string;
    label?: string | null;
    handle?: string | null;
  };
}

export interface QuoteTierEconomics {
  quantity: string;
  units?: string | null;
  equal_bulk_of?: string | null;
  status?: string | null;
  price?: string | null;
  price_basis?: string | null;
  price_like_status?: string | null;
  unit_cost_cad?: string | null;
  revenue_cad?: string | null;
  cost_cad?: string | null;
  margin_cad?: string | null;
  margin_pct?: string | null;
  making_money?: boolean | null;
  revenue_usd?: string | null;
  cost_usd?: string | null;
  margin_usd?: string | null;
  at_other_rates?: Array<{
    rate: string;
    label?: string | null;
    margin_pct?: string | null;
    margin_cad?: string | null;
    margin_usd?: string | null;
    making_money?: boolean | null;
  }>;
}

export interface QuoteOptionFigures {
  id: string;
  label: string;
  unit: string;
  item_code?: string | null;
  unit_cost_cad?: string | null;
  kg_per_unit?: string | null;
  cost_cad_per_kg?: string | null;
  gaps: string[];
  tiers: QuoteTierEconomics[];
  at_last_price?: {
    price: string;
    currency: string;
    invoice?: string | null;
    quantity?: string | null;
    margin_pct?: string | null;
    margin_cad?: string | null;
    margin_usd?: string | null;
    making_money?: boolean | null;
  } | null;
}

export interface QuoteFigures {
  currency: QuoteCurrency | string;
  rate?: string | null;
  selected?: string | null;
  fixed_cad_per_order?: string | null;
  options: QuoteOptionFigures[];
  recommendation?: {
    option?: string | null;
    why?: string[];
    price_moves?: string[];
  };
}

export interface QuoteMovedField {
  what: string;
  before: unknown;
  after: unknown;
}

export interface QuoteChangeRecord {
  version: number;
  at: string;
  by: string;
  ops: Array<Record<string, unknown>>;
  said: string[];
  moved: QuoteMovedField[];
  before: QuoteHeadline;
  after: QuoteHeadline;
}

export interface QuoteFinishDocument {
  made: boolean;
  file_id?: string | null;
  name?: string | null;
  kind?: string | null;
  size?: number | null;
  download_url?: string | null;
  /** the designed quotation page the PDF was printed from */
  page_url?: string | null;
  pdf_url?: string | null;
  why?: string | null;
  content?: string | null;
}

export interface QuoteFinishEmailDraft {
  to: string[];
  cc: string[];
  subject: string;
  body: string;
}

export interface QuoteFinishEmail {
  prepared: boolean;
  prepared_id?: string | null;
  confirm?: string | null;
  why?: string | null;
  draft?: QuoteFinishEmailDraft | null;
}

export interface QuoteFinishBc {
  prepared: boolean;
  prepared_id?: string | null;
  confirm?: string | null;
  why?: string | null;
}

export interface QuoteFinishSageLine {
  item_number?: string | null;
  quantity: string;
  unit?: string | null;
  unit_price: string;
}

export interface QuoteFinishSage {
  system?: string;
  document?: string;
  customer_number?: string | null;
  reference: string;
  expiration_date: string;
  currency: string;
  lines: QuoteFinishSageLine[];
  note?: string | null;
}

export interface QuoteFinishOutput {
  quote_number: string;
  valid_until: string;
  at?: string;
  document: QuoteFinishDocument;
  email: QuoteFinishEmail;
  bc: QuoteFinishBc;
  sage: QuoteFinishSage;
  record: string;
}

export interface QuoteDraft {
  schema?: string;
  id: string;
  version: number;
  owner?: string;
  created_at?: string;
  updated_at?: string;
  status: "draft" | "finished" | string;
  request?: { text?: string | null; origin?: string | null };
  customer?: {
    name?: string | null;
    customer_code?: string | null;
    codes?: string | null;
    currency?: string | null;
    email?: string | null;
    contact_person?: string | null;
    handle?: string | null;
    source_systems?: string[] | string | null;
  };
  product?: {
    item_code?: string | null;
    listed_as?: string | null;
    name?: string | null;
    handle?: string | null;
    selling_unit?: string | null;
    kg_per_unit?: string | null;
  };
  quote_currency: QuoteCurrency | string;
  fx?: QuoteFxRate | null;
  fx_other?: QuoteFxRate[];
  target_margin_pct: string;
  margin_basis?: string;
  tiers: string[];
  prices?: Record<string, string>;
  fixed_costs: QuoteFixedCost[];
  options: QuoteDraftOption[];
  selected: string | null;
  notes?: string[];
  assumptions: string[];
  history: QuoteChangeRecord[];
  evidence?: {
    booked?: {
      per_each?: string | null;
      per_selling_unit?: string | null;
      ref?: string | null;
      date?: string | null;
      label?: string | null;
    } | null;
    last_price?: {
      price?: string | null;
      currency?: string | null;
      unit?: string | null;
      invoice?: string | null;
      date?: string | null;
      quantity?: string | null;
    } | null;
    fill?: {
      label?: string | null;
      per_each?: string | null;
      per_kg?: string | null;
      gap?: string | null;
    } | null;
    variants_available?: Array<{
      item_code?: string | null;
      erp_code?: string | null;
      fm_code?: string | null;
      name?: string | null;
    }>;
    withheld?: string[];
  };
  finish?: QuoteFinishOutput | null;
}

export interface QuoteViewResponse {
  status: "ok";
  draft: QuoteDraft;
  figures: QuoteFigures;
  headline: QuoteHeadline;
}

export interface QuoteAskResponse {
  status: "ask";
  which: string;
  why: string;
  candidates: QuoteCandidate[];
}

export type QuoteStartResponse = QuoteViewResponse | QuoteAskResponse;

export interface QuoteChangeResponse extends QuoteViewResponse {
  change: QuoteChangeRecord;
}

export interface QuoteFinishResponse extends QuoteFinishOutput {
  status: "ok";
  draft_id: string;
}

export interface QuoteStartRequest {
  customer: string;
  product: string;
  quantity?: number | null;
  tiers?: number[];
  options?: string[];
  currency?: QuoteCurrency | null;
  text?: string;
}

export type QuoteChangeOp =
  | { op: "select_option"; option: string }
  | { op: "drop_option"; option: string }
  | { op: "add_option"; item_code: string }
  | { op: "set_margin"; pct: number }
  | { op: "set_price"; price: number; quantity?: number | string }
  | { op: "clear_price" }
  | { op: "set_tiers"; quantities: number[] }
  | { op: "set_currency"; currency: QuoteCurrency }
  | { op: "set_fx"; basis: "bc_rate_table" | "sage_posted" | "person"; rate?: number }
  | { op: "add_cost"; label: string; amount: number; currency: QuoteCurrency }
  | { op: "remove_cost"; key: string }
  | {
      op: "reprice_component";
      component: string;
      option?: string;
      basis: "filemaker_order" | "latest_po" | "supplier" | "period" | "po" | "person";
      supplier?: string;
      from?: string;
      to?: string;
      po?: string;
      price?: number;
      currency?: QuoteCurrency;
      why?: string;
    }
  | { op: "note"; text: string };

export interface QuoteFinishRequest {
  to: string[];
  bc_customer: string;
}

/** Exact decimal multiplication (price * quantity) rounded to 2 decimal places without binary float drift. */
export function computeExactTotal(price: string | null | undefined, quantity: string | null | undefined): string | null {
  if (!price || !quantity) return null;
  const p = price.trim();
  const q = quantity.trim();
  if (!/^\d+(?:\.\d+)?$/.test(p) || !/^\d+(?:\.\d+)?$/.test(q)) return null;
  const [pInt, pFrac = ""] = p.split(".");
  const [qInt, qFrac = ""] = q.split(".");
  const scale = pFrac.length + qFrac.length;
  const prod = BigInt(pInt + pFrac) * BigInt(qInt + qFrac);
  if (scale <= 2) {
    const padded = prod * BigInt(10) ** BigInt(2 - scale);
    const s = padded.toString().padStart(3, "0");
    return `${s.slice(0, -2)}.${s.slice(-2)}`;
  }
  const divisor = BigInt(10) ** BigInt(scale - 2);
  const half = divisor / BigInt(2);
  const rounded = (prod + half) / divisor;
  const s = rounded.toString().padStart(3, "0");
  return `${s.slice(0, -2)}.${s.slice(-2)}`;
}

/** Format a decimal amount with currency (e.g. "$2,041.00 CAD"), or "—" when missing. */
export function formatQuoteMoney(amount: string | null | undefined, currency?: string | null): string {
  if (amount == null || amount === "") return "—";
  if (!currency) return `$${groupDigits(amount)}`;
  return formatMoney(amount, currency);
}

/** Format a per-unit decimal keeping 2-4 significant fractional digits for unit costs. */
export function formatUnitCost(amount: string | null | undefined, currency = "CAD"): string {
  if (amount == null || amount === "") return "—";
  const trimmed = amount.trim();
  if (!/^-?\d+(?:\.\d+)?$/.test(trimmed)) return `${trimmed} ${currency}`;
  const neg = trimmed.startsWith("-");
  const unsigned = neg ? trimmed.slice(1) : trimmed;
  const [whole, frac = ""] = unsigned.split(".");
  const stripped = frac.replace(/0+$/, "");
  const shownFrac = stripped.length <= 2 ? stripped.padEnd(2, "0") : stripped.slice(0, 4);
  return `${neg ? "-" : ""}$${groupDigits(whole)}.${shownFrac} ${currency}`;
}

/** Parse comma/space separated positive numbers for tier quantities. */
export function parseNumberList(raw: string): number[] | null {
  const tokens = raw
    .split(/[\s,;]+/)
    .map((t) => t.trim())
    .filter(Boolean);
  if (tokens.length === 0) return [];
  const nums: number[] = [];
  for (const tok of tokens) {
    if (!/^\d+(?:\.\d+)?$/.test(tok)) return null;
    const n = Number(tok);
    if (!Number.isFinite(n) || n <= 0) return null;
    nums.push(n);
  }
  return nums;
}

/** Build a clean copyable plain-text block of Sage O/E quote entry lines. */
export function formatSageCopyText(sage: QuoteFinishSage): string {
  const lines = [
    `Document: ${sage.document || "O/E quote"}`,
    `Customer #: ${sage.customer_number || "—"}`,
    `Reference: ${sage.reference}`,
    `Expires: ${sage.expiration_date}`,
    `Currency: ${sage.currency}`,
    "",
    "Item\tQty\tUnit\tUnit Price",
    ...sage.lines.map(
      (ln) =>
        `${ln.item_number || ""}\t${ln.quantity}\t${ln.unit || ""}\t${ln.unit_price}`,
    ),
  ];
  return lines.join("\n");
}
