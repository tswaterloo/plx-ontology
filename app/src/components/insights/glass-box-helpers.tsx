"use client";

import { Check, Code2, DollarSign, RotateCw } from "@/lib/icons";
import { createContext, useContext, useMemo } from "react";
import { ago, formatDate } from "@/lib/format";
import type { InsightInfo, InsightResult, MeasureInfo } from "@/lib/types";

const SQL_SOURCE_RE = /\b(?:from|join)\s+((?:[a-z_][a-z0-9_]*\.)?[a-z_][a-z0-9_]*)/gi;
const SQL_KEYWORDS = new Set(["select", "where", "lateral", "unnest", "values", "generate_series"]);

/** Pure: where a source table's link goes. There is no record list to open (owner 12-02); the source
 *  is read through Ask, which knows every governed view. */
export function recordsHrefFor(_source: string | undefined, _domain: string): string {
  return "/ask";
}

/** Pure: extract table/view names referenced in a SQL query when `work.views` is absent. */
export function extractSqlSources(sql?: string | null, declaredViews?: readonly string[] | null): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  const add = (raw: string) => {
    const clean = raw.trim().replace(/^"+|"+$/g, "");
    if (!clean || SQL_KEYWORDS.has(clean.toLowerCase())) return;
    if (!seen.has(clean.toLowerCase())) {
      seen.add(clean.toLowerCase());
      out.push(clean);
    }
  };
  for (const v of declaredViews ?? []) add(v);
  if (out.length === 0 && sql) {
    let m: RegExpExecArray | null;
    const re = new RegExp(SQL_SOURCE_RE.source, "gi");
    while ((m = re.exec(sql)) !== null) {
      add(m[1]);
    }
  }
  return out;
}

export const CURRENCY_CODE_RE = /^(CAD|USD|EUR|GBP|MXN)$/;
export const MONETARY_COL_RE =
  /(^|_)(value|amount|total|revenue|cost|price|balance|owed|spend|overdue|past_due|due|receivable|payable|invoiced|margin|profit|credit|debit|ar|ap)(_|$)/i;
export const NON_MONEY_SUFFIX_RE = /(?:^|_)(pct|percent|days?|count|rate|ratio|hours?|qty|quantity|score|index|age|rank)$/i;

export interface CurrencyBasis {
  primary: string | null;
  currencies: string[];
  isMonetary: boolean;
  erpBasis: string | null;
  /** the rate the rows themselves state (their Sage invoices'); null when none: no conversion is drawn */
  fxRateUsdToCad: number | null;
  fxSourceLabel: string;
}

export interface DualCurrencyConversion {
  primaryCurrency: string;
  primaryFormatted: string;
  counterpartCurrency: "CAD" | "USD";
  counterpartAmount: number;
  counterpartFormatted: string;
  rateLabel: string;
  erpBasis: string | null;
}

export interface GlassBoxScope {
  formula: string;
  dateWindow: string | null;
  entityScope: string;
  sources: string[];
  freshnessParts: string[];
  includedRules: string[];
  excludedRules: string[];
  currency: CurrencyBasis;
  rowCount: number;
  totalRows: number | null;
  truncated: boolean;
}

export type TrustTierKind = "verified_measure" | "measure" | "live_sql";

export interface TrustTierInfo {
  kind: TrustTierKind;
  label: string;
  badgeText: string;
  detail: string;
  version: string | null;
  owner: string | null;
  definedOn: string | null;
}

export type InlineWindowFilter = "all" | "30d" | "90d" | "ytd";
export type InlineCurrencyDisplay = "both" | "CAD" | "USD";

export interface InlineFilterSelection {
  windowFilter: InlineWindowFilter;
  currencyDisplay: InlineCurrencyDisplay;
  prompt: string;
}

export const INLINE_WINDOW_OPTIONS: readonly { id: InlineWindowFilter; label: string; promptText: string }[] = [
  { id: "30d", label: "Last 30d", promptText: "last 30 days" },
  { id: "90d", label: "Last 90d", promptText: "last 90 days" },
  { id: "ytd", label: "YTD", promptText: "year to date" },
  { id: "all", label: "All", promptText: "all available periods" },
];

export const INLINE_CURRENCY_OPTIONS: readonly { id: InlineCurrencyDisplay; label: string }[] = [
  { id: "both", label: "Both CAD & USD" },
  { id: "CAD", label: "CAD" },
  { id: "USD", label: "USD" },
];

/** Pure: build a clear natural-language prompt when a user edits inline window or currency filters. */
export function buildInlineFilterPrompt(
  item: InsightInfo,
  windowFilter: InlineWindowFilter,
  currencyDisplay: InlineCurrencyDisplay,
): string {
  const parts: string[] = [];
  if (windowFilter !== "all") {
    const opt = INLINE_WINDOW_OPTIONS.find((o) => o.id === windowFilter);
    if (opt) parts.push(`for ${opt.promptText}`);
  }
  if (currencyDisplay !== "both") {
    parts.push(`in ${currencyDisplay}`);
  }
  if (parts.length === 0) {
    return `Analyze "${item.title}": explain the top drivers and underlying records`;
  }
  return `Show "${item.title}" ${parts.join(" ")} and break down the main drivers`;
}

type ExcludedCount = NonNullable<InsightResult["excluded"]>[number];

/** The footnotes under a card for what its figure leaves out: a count of nothing says nothing; a count
 * that could not be read says so; the rest as a plain sentence ("587 orders held only in X are not counted"). */
export function excludedNotes(excluded: ExcludedCount[] | null | undefined): { parameter: string; text: string }[] {
  const out: { parameter: string; text: string }[] = [];
  for (const x of excluded ?? []) {
    const says = (x.says ?? "").trim();
    if (!says) continue;
    if (x.n === null || x.n === undefined) {
      out.push({ parameter: x.parameter, text: `Not included: ${says}${x.why ? ` (${x.why})` : ""}` });
    } else if (x.n > 0) {
      out.push({ parameter: x.parameter, text: `${x.n.toLocaleString()} ${says} ${x.n === 1 ? "is" : "are"} not counted` });
    }
  }
  return out;
}

/** The day a nightly check ran, as people read it ("2 Dec"), in Toronto time; empty if unreadable. */
export function checkDay(at?: string | null): string {
  const d = at ? new Date(at) : null;
  if (!d || Number.isNaN(d.getTime())) return "";
  return new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", timeZone: "America/Toronto" }).format(d);
}

/** The one trust wording (owner 12-02), on the card and in How it's calculated alike:
 * "Trusted" when the nightly number check matched this very version of the measure, saying
 * when; "Differs from the nightly check" when it compared and did not match; "Not yet checked"
 * otherwise (a custom query, a changed definition, no run). Fails closed: only the server's
 * ``checked.status === "trusted"`` makes Trusted. */
export function trustWords(item: InsightInfo, checked?: MeasureChecked | null): { label: string; note: string; tone: "trusted" | "differs" | "unchecked" } {
  const tier = deriveTrustTier(item, checked);
  const day = checkDay(checked?.checked_at);
  if (tier.kind === "verified_measure") {
    return { label: "Trusted", note: `matched the database in the nightly check${day ? `, ${day}` : ""}`, tone: "trusted" };
  }
  if (tier.kind === "measure" && checked?.result === "differs") {
    return { label: "Differs from the nightly check", note: day ? `checked ${day}` : "", tone: "differs" };
  }
  return { label: "Not yet checked", note: "", tone: "unchecked" };
}

/** The card's trust line. Shown only when the nightly check said something about this figure
 * (Genie: never a constant "not checked" on every card); it opens How it's calculated, where the
 * check and the definition are spelled out. */
export function TrustFaceLine({ item, onOpen }: { item: InsightInfo; onOpen?: () => void }) {
  const checks = useContext(MeasureChecksContext);
  const checked = item.measure ? checks.get(item.measure.id) : null;
  const tier = deriveTrustTier(item, checked);
  const words = trustWords(item, checked);
  if (words.tone === "unchecked") return null;
  const said = `${words.label}${words.note ? ` · ${words.note}` : ""}`;
  // trusted: a quiet mark beside the title, its words in its name and on hover (12-05 owner: no
  // "Trusted · matched the database..." line under every chart); a figure that differs from the
  // check keeps its words in sight, a warning is never only a mark
  if (words.tone === "trusted") {
    return (
      <button
        type="button"
        onClick={onOpen}
        className="inline-grid size-4 shrink-0 cursor-pointer place-items-center rounded-full text-ok hover:bg-hover"
        data-testid={`trust-face-${item.id}`}
        data-tier={tier.kind}
        aria-label={said}
        title={`${said}. ${tier.detail} Open How it's calculated for the definition.`}
      >
        <Check className="size-3" strokeWidth={2.6} aria-hidden />
      </button>
    );
  }
  return (
    <button
      type="button"
      onClick={onOpen}
      className="shrink-0 cursor-pointer text-left text-[12px] leading-4 text-late hover:underline"
      data-testid={`trust-face-${item.id}`}
      data-tier={tier.kind}
      title={`${tier.detail} Open How it's calculated for the definition.`}
    >
      {said}
    </button>
  );
}

const CSV_FORMULA_LEAD_RE = /^[=+\-@\t\r]/;
const NUMERIC_CELL_RE = /^-?\d+(?:\.\d+)?$/;

type MeasureChecked = NonNullable<MeasureInfo["checked"]>;

/** Each agreed measure's nightly number check (``InsightList.measures[].checked``), by id: the
 * dashboard provides it so a tile's badge says Trusted only when the check vouches for it. */
export const MeasureChecksContext = createContext<ReadonlyMap<string, MeasureChecked>>(new Map());

/**
 * Pure: the tile's trust tier (Genie's "trusted asset" mark), never a blanket verified:
 * - `verified_measure` (Trusted): an agreed measure whose nightly number check matched the
 *   database for this very definition version (the server ties the check to the version);
 * - `measure`: an agreed measure the check does not vouch for now, with why;
 * - `live_sql`: a statement that is not an agreed measure.
 */
export function deriveTrustTier(item: InsightInfo, checked?: MeasureChecked | null): TrustTierInfo {
  if (item.measure) {
    const version = item.measure.version?.trim() || null;
    const owner = item.measure.owner?.trim() || null;
    const definedOn = item.measure.defined_on?.trim() || null;
    const metaParts = [
      owner ? `Owner: ${owner}` : null,
      version ? `Version ${version}` : null,
      definedOn ? `Defined ${definedOn}` : null,
    ].filter(Boolean);
    const meta = metaParts.length ? ` (${metaParts.join(" · ")})` : "";
    if (checked?.status === "trusted") {
      return {
        kind: "verified_measure",
        label: "Trusted",
        badgeText: version ? `Trusted · ${version}` : "Trusted",
        detail: `An agreed measure${meta}. ${checked.why}`,
        version,
        owner,
        definedOn,
      };
    }
    return {
      kind: "measure",
      label: "Not yet checked",
      badgeText: checked?.result === "differs" ? "Differs from the nightly check" : "Not yet checked",
      detail: `An agreed measure${meta}. ${checked?.why ?? "Its nightly number check result is not available here."}`,
      version,
      owner,
      definedOn,
    };
  }
  return {
    kind: "live_sql",
    label: "Not yet checked",
    badgeText: "Not yet checked",
    detail: "A query written for this chart, not an agreed measure: no nightly check compares it with the database.",
    version: null,
    owner: null,
    definedOn: null,
  };
}

function formatCompactMoney(amount: number, currency: string): string {
  const sign = amount < 0 ? "-" : "";
  const abs = Math.abs(amount);
  let body: string;
  if (abs >= 1e9) body = `${(abs / 1e9).toFixed(abs >= 1e10 ? 1 : 2)}B`;
  else if (abs >= 1e6) body = `${(abs / 1e6).toFixed(abs >= 1e7 ? 1 : 2)}M`;
  else if (abs >= 1e4) body = `${(abs / 1e3).toFixed(1)}k`;
  else body = abs.toLocaleString("en-CA", { minimumFractionDigits: abs >= 100 ? 0 : 2, maximumFractionDigits: 2 });
  return `${sign}${body} ${currency}`;
}

function formatFullMoney(amount: number, currency: string): string {
  return `${amount.toLocaleString("en-CA", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ${currency}`;
}

function detectErpBasis(sources: readonly string[], sql?: string | null): string | null {
  const hay = `${sources.join(" ")} ${sql ?? ""}`.toLowerCase();
  if (/\bsage\b/.test(hay)) return "Sage ERP";
  if (/\bbc\b|business_central|biz\./.test(hay)) return "BC functional";
  if (/\bportal\b|app_/.test(hay)) return "Portal";
  return null;
}

/** Pure: inspect a tile's chart, rows, columns, and SQL to determine its exact currency basis. */
export function detectTileCurrency(item: InsightInfo, data?: InsightResult | null): CurrencyBasis {
  const found: string[] = [];
  const add = (raw?: string | null) => {
    const code = String(raw ?? "").trim().toUpperCase();
    if (CURRENCY_CODE_RE.test(code) && !found.includes(code)) {
      found.push(code);
    }
  };

  add(data?.drawn?.currency);
  for (const p of data?.drawn?.panels ?? []) {
    add(p.title);
  }

  const cols = data?.columns ?? [];
  const rows = data?.rows ?? [];
  const ccyColIndices = cols
    .map((c, idx) => ({ c, idx }))
    .filter(({ c }) => /(?:^|_)(?:currency|currency_code|ccy)$/i.test(c))
    .map(({ idx }) => idx);

  for (const r of rows.slice(0, 40)) {
    for (const idx of ccyColIndices) {
      add(r[idx]);
    }
  }

  let liveFx: number | null = null;
  let fxSourceLabel = "No exchange rate stated in these rows";
  const fxColIdx = cols.findIndex((c) => /(?:^|_)(?:fx_rate|exchange_rate|cad_usd|usd_cad)$/i.test(c));
  if (fxColIdx >= 0) {
    for (const r of rows) {
      const n = Number(String(r[fxColIdx] ?? "").trim());
      if (Number.isFinite(n) && n > 0.5 && n < 2.5) {
        liveFx = n;
        fxSourceLabel = `Invoice FX 1 USD = ${n.toFixed(4)} CAD`;
        break;
      }
    }
  }

  const unit = (item.measure as { unit?: string } | null | undefined)?.unit ?? "";
  const hasMoneyCol = cols.some((c) => !NON_MONEY_SUFFIX_RE.test(c) && MONETARY_COL_RE.test(c));
  const titleLooksMonetary = /\b(revenue|spend|receivable|payable|invoice|margin|profit|sales|balance|cost|ar|ap)\b/i.test(
    `${item.title} ${item.about ?? ""} ${unit}`,
  );
  const isMonetary = found.length > 0 || /money|currency|cad|usd/i.test(unit) || (hasMoneyCol && titleLooksMonetary);

  const sources = extractSqlSources(data?.sql, data?.work?.views);
  const erpBasis = detectErpBasis(sources, data?.sql);

  return {
    primary: found[0] ?? null,
    currencies: found,
    isMonetary,
    erpBasis,
    fxRateUsdToCad: liveFx,
    fxSourceLabel,
  };
}

/** Pure: compute a Dual CAD/USD display conversion with explicit FX rate attribution. */
export function computeDualCurrencyDisplay(
  amount: number | null | undefined,
  currency: string | null | undefined,
  opts?: { fxRateUsdToCad?: number | null; fxSourceLabel?: string; erpBasis?: string | null; compact?: boolean },
): DualCurrencyConversion | null {
  if (amount === null || amount === undefined || !Number.isFinite(amount)) return null;
  const code = String(currency ?? "").trim().toUpperCase();
  if (code !== "CAD" && code !== "USD") return null;

  // never a constant: without the rate the rows state (their invoices' own), no converted figure
  const rate = opts?.fxRateUsdToCad;
  if (!rate || !Number.isFinite(rate) || rate <= 0) return null;
  const counterpartCurrency: "CAD" | "USD" = code === "USD" ? "CAD" : "USD";
  const counterpartAmount = code === "USD" ? amount * rate : amount / rate;
  const fmt = opts?.compact === false ? formatFullMoney : formatCompactMoney;

  return {
    primaryCurrency: code,
    primaryFormatted: fmt(amount, code),
    counterpartCurrency,
    counterpartAmount,
    counterpartFormatted: fmt(counterpartAmount, counterpartCurrency),
    rateLabel: opts?.fxSourceLabel ?? `FX 1 USD = ${rate.toFixed(4)} CAD`,
    erpBasis: opts?.erpBasis ?? null,
  };
}

function formatDateSpan(labels: readonly string[]): string | null {
  const dated = labels
    .map((l) => String(l ?? "").trim())
    .filter((l) => /^\d{4}-\d{2}(?:-\d{2})?$/.test(l) || /^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{4}$/i.test(l));
  if (dated.length === 0) return null;
  if (dated.length === 1) return dated[0];
  return `${dated[0]} to ${dated[dated.length - 1]}`;
}

/** Pure: derive the full Glass-Box provenance & scope model for any KPI or chart tile. */
export function deriveGlassBoxScope(item: InsightInfo, data?: InsightResult | null, opts?: { advanced?: boolean }): GlassBoxScope {
  const sources = extractSqlSources(data?.sql, data?.work?.views);
  const currency = detectTileCurrency(item, data);

  const definition = item.measure?.definition?.trim();
  const about = (data?.about ?? item.about ?? "").trim();
  const formula =
    definition ||
    about ||
    (opts?.advanced && sources.length > 0
      ? `Computed directly from ${sources.join(", ")} (${item.title}).`
      : `Live calculation for ${item.title}.`);

  const labels = data?.drawn?.labels?.length
    ? data.drawn.labels
    : data?.drawn?.panels?.[0]?.labels ?? [];
  const labelSpan = formatDateSpan(labels);
  const asOf = data?.drawn?.as_of ?? data?.as_of ?? null;
  const dateWindow =
    item.fixed_dates ||
    labelSpan ||
    (asOf ? `Snapshot as of ${formatDate(asOf, { short: true })}` : null);

  const entityScope =
    item.measure?.owner ||
    (item.group ? item.group.replace(/^Measures:\s*/i, "") : "Operations");

  const freshnessParts: string[] = [];
  if (data?.read_at) freshnessParts.push(`refreshed ${ago(data.read_at)}`);
  if (asOf) freshnessParts.push(`as of ${formatDate(asOf, { short: true })}`);
  const rowCount = data?.row_count ?? data?.rows?.length ?? 0;
  const totalRows = data?.total_rows ?? null;
  freshnessParts.push(
    data?.truncated && totalRows
      ? `${rowCount.toLocaleString()} of ${totalRows.toLocaleString()} rows`
      : `${rowCount.toLocaleString()} ${rowCount === 1 ? "row" : "rows"}`,
  );

  const includedRules: string[] = [];
  for (const f of data?.work?.filters ?? []) {
    const label = String(f.text ?? "").trim();
    if (label) includedRules.push(label);
  }
  if (currency.currencies.length > 1) {
    includedRules.push(`Split by currency (${currency.currencies.join(" / ")}) without silent summing`);
  } else if (currency.primary) {
    includedRules.push(`Functional currency: ${currency.primary}${currency.erpBasis ? ` (${currency.erpBasis})` : ""}`);
  }

  const excludedRules: string[] = [];
  for (const x of data?.excluded ?? []) {
    if (x.n === null || x.n === undefined) {
      excludedRules.push(`${x.says}${x.why ? ` (${x.why})` : ""}`);
    } else if (x.n > 0) {
      excludedRules.push(`${x.n.toLocaleString()} ${x.says}`);
    }
  }

  return {
    formula,
    dateWindow,
    entityScope,
    sources,
    freshnessParts,
    includedRules,
    excludedRules,
    currency,
    rowCount,
    totalRows,
    truncated: Boolean(data?.truncated),
  };
}

/** Pure: build a rich 1-click `/ask?q=...` drill-down URL carrying metric name, date window, currency, and active filters. */
export function buildDrillDownAskHref(
  item: InsightInfo,
  data?: InsightResult | null,
  opts?: {
    focusPrompt?: string;
    selectedPoint?: string | null;
    activeFilters?: readonly string[];
    windowFilter?: InlineWindowFilter;
    currencyDisplay?: InlineCurrencyDisplay;
    advanced?: boolean;
  },
): string {
  const scope = deriveGlassBoxScope(item, data, { advanced: opts?.advanced });
  const contextBits: string[] = [];
  if (opts?.windowFilter && opts.windowFilter !== "all") {
    const opt = INLINE_WINDOW_OPTIONS.find((o) => o.id === opts.windowFilter);
    contextBits.push(`window: ${opt?.label ?? opts.windowFilter}`);
  } else if (scope.dateWindow) {
    contextBits.push(`window: ${scope.dateWindow}`);
  }
  if (opts?.currencyDisplay && opts.currencyDisplay !== "both") {
    contextBits.push(`currency: ${opts.currencyDisplay}`);
  } else if (scope.currency.currencies.length > 0) {
    contextBits.push(`currency: ${scope.currency.currencies.join("/")}`);
  }
  if (opts?.advanced && scope.sources.length > 0) contextBits.push(`views: ${scope.sources.slice(0, 3).join(", ")}`);
  const filters = [...scope.includedRules.filter((r) => !/^Functional currency:|^Split by currency/.test(r)), ...(opts?.activeFilters ?? [])];
  if (filters.length > 0) contextBits.push(`filters: ${filters.slice(0, 3).join("; ")}`);

  const baseQuestion = opts?.focusPrompt?.trim()
    ? opts.focusPrompt.trim()
    : opts?.selectedPoint
      ? `Break down "${item.title}" for ${opts.selectedPoint} and explain what drove it`
      : opts?.windowFilter && opts.windowFilter !== "all" || (opts?.currencyDisplay && opts.currencyDisplay !== "both")
        ? buildInlineFilterPrompt(item, opts?.windowFilter ?? "all", opts?.currencyDisplay ?? "both")
        : `Analyze "${item.title}": explain the top drivers and underlying records`;

  const fullQuery = contextBits.length > 0 ? `${baseQuestion} (${contextBits.join(" | ")})` : baseQuestion;
  return `/ask?q=${encodeURIComponent(fullQuery)}`;
}

/**
 * Compact Dual CAD/USD currency badge with explicit ERP basis and FX rate attribution.
 * Never mixes currencies silently; displays functional currency + reference counterpart.
 */
export function DualCurrencyBadge({
  amount,
  currency,
  fxRateUsdToCad,
  fxSourceLabel,
  erpBasis,
  compact = true,
  testId,
}: {
  amount?: number | null;
  currency?: string | null;
  fxRateUsdToCad?: number | null;
  fxSourceLabel?: string;
  erpBasis?: string | null;
  compact?: boolean;
  testId?: string;
}) {
  const conv = useMemo(
    () => computeDualCurrencyDisplay(amount, currency, { fxRateUsdToCad, fxSourceLabel, erpBasis, compact }),
    [amount, currency, fxRateUsdToCad, fxSourceLabel, erpBasis, compact],
  );
  if (!conv) return null;

  return (
    <span
      data-testid={testId ?? "dual-currency-badge"}
      title={`${conv.primaryFormatted} (${conv.erpBasis ?? "Functional currency"}) · ${conv.counterpartFormatted} at ${conv.rateLabel}`}
      className="inline-flex flex-wrap items-center gap-1 rounded-md border border-border bg-surface px-1.5 py-0.5 text-[11px] font-medium text-muted tabular-nums"
    >
      <DollarSign className="size-3 shrink-0 text-accent" strokeWidth={2} aria-hidden />
      <span className="text-fg">{conv.primaryCurrency}</span>
      <span className="text-faint" aria-hidden>
        /
      </span>
      <span>~{conv.counterpartFormatted}</span>
      <span className="text-[10px] text-faint">({conv.rateLabel})</span>
    </span>
  );
}

/**
 * Glass-Box Empty / Sparse Chart Notice: explains *why* 0 rows rendered instead of showing a blank canvas.
 */
export function EmptyChartNotice({
  item,
  data,
  filtered,
  onResetFilters,
  onInspectQuery,
  advanced = false,
}: {
  advanced?: boolean;
  item: InsightInfo;
  data: InsightResult;
  filtered?: boolean;
  onResetFilters?: () => void;
  onInspectQuery?: () => void;
}) {
  const scope = useMemo(() => deriveGlassBoxScope(item, data, { advanced }), [item, data, advanced]);
  const reason = filtered
    ? "0 rows matched this filter."
    : scope.dateWindow
      ? `0 rows returned for ${scope.dateWindow}.`
      : "0 rows returned for this view right now.";

  return (
    <div
      data-testid={`empty-chart-notice-${item.id}`}
      className="flex min-h-[124px] flex-col items-center justify-center gap-2 rounded-lg border border-dashed border-border bg-surface/40 px-4 py-5 text-center"
    >
      <p className="text-[13px] font-medium text-fg">{reason}</p>
      <p className="max-w-md text-[12px] text-muted">
        {advanced && scope.sources.length > 0
          ? `Checked ${scope.sources.join(", ")}.`
          : "No matching records were visible in the active scope."}
        {scope.excludedRules.length > 0 ? ` Excluded: ${scope.excludedRules[0]}.` : ""}
      </p>
      <div className="flex flex-wrap items-center justify-center gap-2 pt-0.5">
        {filtered && onResetFilters && (
          <button
            type="button"
            onClick={onResetFilters}
            data-testid={`empty-reset-filters-${item.id}`}
            className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-bg px-2.5 text-[12px] font-medium text-fg hover:border-border-strong hover:bg-hover cursor-pointer"
          >
            <RotateCw className="size-3 shrink-0" strokeWidth={2} aria-hidden />
            Reset filters
          </button>
        )}
        {onInspectQuery && (
          <button
            type="button"
            onClick={onInspectQuery}
            data-testid={`empty-inspect-query-${item.id}`}
            className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-bg px-2.5 text-[12px] font-medium text-muted hover:border-border-strong hover:bg-hover hover:text-fg cursor-pointer"
          >
            <Code2 className="size-3 shrink-0" strokeWidth={2} aria-hidden />
            Inspect query
          </button>
        )}
      </div>
    </div>
  );
}
