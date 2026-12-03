"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import { Toolbar } from "@/components/ui/toolbar";
import { useCommandPalette } from "@/components/command-palette";
import { Button } from "@/components/ui/button";
import { LoadProblem } from "@/components/ui/notice";
import { Pending } from "@/components/ui/skeleton";
import { bizPage, bizPagePath, peekPane, prefetchRecordHref } from "@/lib/api";
import { ApiError, plainError } from "@/lib/errors";
import { cleanPhoneText, formatDate, formatInlineMoney, formatMoneyCents, formatNumber, money, safeHref } from "@/lib/format";
import { hoverPrefetchProps } from "@/lib/prefetch";
import { rememberOpened } from "@/lib/saved";
import { ObjectView } from "@/components/object-view";
import type { BizCell, BizKind, BizPage as Page, BizTable } from "@/lib/types";

/** The record type each page of the business tables shows (Records' tabs file it by it). */
const TYPE_OF_KIND: Record<BizKind, string> = { purchase_order: "PurchaseOrder", sales_order: "SalesOrder", customer: "Customer", supplier: "Supplier", chain: "Chain", product: "Product", batch: "Batch", supplier_invoice: "SupplierInvoice" };

const API_HANDLE_BINDINGS: ReadonlyArray<{
  kind: BizKind;
  pattern: RegExp;
  type: string;
  binding: string;
}> = [
  { kind: "sales_order", pattern: /^api:\/\/sage\.oe_order_header\/([^/@?]+)/i, type: "SalesOrder", binding: "portal.sage_oe_order_header" },
  { kind: "sales_order", pattern: /^api:\/\/public\.app_sales_order\/([^/@?]+)/i, type: "SalesOrder", binding: "portal.app_sales_order" },
  { kind: "sales_order", pattern: /^api:\/\/public\.order_entry\/([^/@?]+)/i, type: "SalesOrder", binding: "portal.fm_order_entry" },
  { kind: "purchase_order", pattern: /^api:\/\/public\.app_purchase_order\/([^/@?]+)/i, type: "PurchaseOrder", binding: "portal.app_purchase_order" },
  { kind: "purchase_order", pattern: /^api:\/\/public\.generated_purchase_order\/([^/@?]+)/i, type: "PurchaseOrder", binding: "portal.fm_generated_purchase_order" },
  { kind: "purchase_order", pattern: /^api:\/\/sage\.po_header\/([^/@?]+)/i, type: "PurchaseOrder", binding: "portal.sage_po_header" },
  { kind: "customer", pattern: /^api:\/\/sage\.ar_customer\/([^/@?]+)/i, type: "Customer", binding: "portal.sage_ar_customer" },
  { kind: "customer", pattern: /^api:\/\/public\.app_customer\/([^/@?]+)/i, type: "Customer", binding: "portal.app_customer" },
  { kind: "customer", pattern: /^api:\/\/public\.customer\/([^/@?]+)/i, type: "Customer", binding: "portal.fm_customer" },
  { kind: "supplier", pattern: /^api:\/\/public\.app_supplier\/([^/@?]+)/i, type: "Supplier", binding: "portal.app_supplier" },
  { kind: "supplier", pattern: /^api:\/\/public\.supplier\/([^/@?]+)/i, type: "Supplier", binding: "portal.fm_supplier" },
];

/** Derive the ontology object id directly from a capture handle when deterministic,
 *  avoiding any waterfall or disambiguation loop before ObjectView starts reading. */
export function objectIdFromHandle(kind: BizKind, rawHandle: string): string | null {
  const h = rawHandle.trim();
  if (!h) return null;
  const bc = /^bc:\/\/[^/]+\/[^/]+\/(purchaseOrders|salesOrders|customers|vendors)\/([^/@?]+)/i.exec(h);
  if (bc) {
    const [, entity, id] = bc;
    const low = entity.toLowerCase();
    if (low === "purchaseorders") return `PurchaseOrder:bc.purchase_orders:${JSON.stringify({ id })}`;
    if (low === "salesorders") return `SalesOrder:bc.sales_orders:${JSON.stringify({ id })}`;
    if (low === "customers") return `Customer:bc.customers:${JSON.stringify({ id })}`;
    if (low === "vendors") return `Supplier:bc.vendors:${JSON.stringify({ id })}`;
  }
  for (const spec of API_HANDLE_BINDINGS) {
    if (spec.kind !== kind) continue;
    const m = spec.pattern.exec(h);
    if (!m) continue;
    try {
      return `${spec.type}:${spec.binding}:${decodeURIComponent(m[1])}`;
    } catch {
      return null;
    }
  }
  return null;
}

/** Strip redundant "SO OR..." or "PO PO..." double prefixes in order titles/refs. */
function normalizeOrderRef(kind: BizKind, raw: string): string {
  const t = raw.trim();
  if (kind === "purchase_order") return t.replace(/^PO\s+/i, "").trim();
  if (kind === "sales_order") return t.replace(/^SO\s+(?=(?:OR|SO)[- ]?\d)/i, "").replace(/^SO\s+/i, "").trim();
  return t;
}

/** Fallback ontology lookup ref extracted from a loaded BizPage when the handle format is non-BC. */
function objectRefFromPage(kind: BizKind, page: Page): string | null {
  const title = (page.title ?? "").trim();
  if (kind === "purchase_order" || kind === "sales_order") return normalizeOrderRef(kind, title) || null;
  if (kind === "supplier" || kind === "customer") {
    const codes = page.facts.find((f) => /^codes?$/i.test(f.label))?.value.text ?? "";
    const firstCode = /^([A-Za-z0-9_-]+)/.exec(codes.trim())?.[1];
    return firstCode || title || null;
  }
  return null;
}

const KINDS: readonly BizKind[] = ["customer", "chain", "supplier", "purchase_order", "sales_order"];

/** The kind a URL names, from the kinds this page shows; anything else is not a page. */
export function kindFrom(raw: string | null, allowed: readonly BizKind[]): BizKind | null {
  return raw && (allowed as readonly string[]).includes(raw) && (KINDS as readonly string[]).includes(raw) ? (raw as BizKind) : null;
}

export function Cell({ c, numeric, fixedCents }: { c: BizCell; numeric?: boolean; fixedCents?: boolean }) {
  if (c.hidden) return <span className="text-muted" title="You don't have access to this value">Restricted</span>;
  const text = c.money
    ? fixedCents
      ? formatMoneyCents(c.money.amount, c.money.currency)
      : money(c.money)
    : c.day
      ? formatDate(c.day, { short: true })
      : c.number != null
        ? formatNumber(c.number)
        : c.text ?? "";
  const href = safeHref(c.href);
  const body = href ? (
    <Link
      href={href}
      {...hoverPrefetchProps(`biz-cell:${href}`, () => prefetchRecordHref?.(href))}
      className="text-accent hover:underline"
    >
      {text}
    </Link>
  ) : (
    text
  );
  return <span className={numeric ? "tabular-nums" : undefined}>{body}</span>;
}

function isNumeric(rows: BizCell[][], i: number): boolean {
  return rows.some((r) => r[i]?.money || r[i]?.number);
}

/** One table of a business page (its columns, rows with record links, its note). */
export function Section({ s }: { s: BizTable }) {
  // a column no row has a value in (an item code a line never carried, a price not on record)
  // is left out, so the columns that say something keep their width on a narrow screen
  const filled = (i: number) => s.rows.length === 0 || s.rows.some((r) => { const c = r[i]; return !!c && (c.hidden || !!(c.text || c.number || c.day || c.money)); });
  const keep = s.columns.map((_, i) => i).filter(filled);
  const rows = s.rows.map((r) => keep.map((i) => r[i]));
  s = { ...s, columns: keep.map((i) => s.columns[i]), rows };
  const numeric = s.columns.map((_, i) => isNumeric(s.rows, i));
  const dense = s.key === "owed" || s.columns.length >= 6;
  const cellPad = dense ? "px-1.5 first:pl-0 last:pr-0" : "pr-3 last:pr-0";
  return (
    <section className="mt-6 min-w-0 max-w-full first:mt-0" aria-labelledby={`biz-${s.key}`} data-testid={`biz-section-${s.key}`}>
      <h2 id={`biz-${s.key}`} className="text-[14px] font-medium text-fg">
        {s.title}
      </h2>
      {s.rows.length > 0 && (
        <div className="mt-2 min-w-0 max-w-full overflow-x-auto overscroll-x-contain pb-1">
          <table
            data-dense={dense ? "true" : undefined}
            className={`w-full border-collapse ${dense ? "text-[12px] leading-[1.35]" : "text-[13px]"}`}
          >
            <thead>
              <tr className={`border-b border-border text-left text-muted ${dense ? "text-[11.5px] leading-tight" : "text-[12px]"}`}>
                {s.columns.map((c, i) => (
                  <th
                    key={c}
                    scope="col"
                    className={`py-1.5 ${cellPad} align-bottom font-normal ${numeric[i] ? "text-right" : ""} ${!dense && numeric[i] ? "whitespace-nowrap" : ""}`}
                  >
                    {c}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {s.rows.map((r, j) => (
                <tr key={j} className="border-b border-border/60">
                  {r.map((c, i) => {
                    const col = (s.columns[i] ?? "").trim();
                    const textVal = (c.text ?? "").trim();
                    const isNumCell = numeric[i] || !!c.money || c.number != null;
                    const isDateCell = !!c.day || /^(?:expected|date|due|ordered|shipped|promised|posted|eta)\b/i.test(col);
                    const isUnitCol = /^(?:unit|uom|curr(?:ency)?|status)$/i.test(col);
                    const isShortToken = textVal.length > 0 && textVal.length <= 18 && /^[A-Z0-9][A-Z0-9._/-]*$/i.test(textVal);
                    const isCodeCol =
                      (/^(?:item\s*(?:no\.?|code)|sku|code|part\s*(?:no\.?|code)?|order|po|so|batch|lot|invoice|number|doc(?:ument)?s?)$/i.test(col) && textVal.length <= 22)
                      || (isShortToken && /^[A-Z]{2,8}-\d[\w-]*$/i.test(textVal));
                    const isDaysLateCol = /^days?\s*late$/i.test(col);
                    const lateNum = isDaysLateCol
                      ? (typeof c.number === "number" ? c.number : c.text ? Number(c.text.trim().replace(/[^\d.-]/g, "")) : NaN)
                      : NaN;
                    const lateTone = Number.isFinite(lateNum) && lateNum > 0
                      ? (lateNum > 14 ? "font-semibold text-late" : "font-medium text-risk")
                      : "";
                    const cellFlow = isNumCell
                      ? "text-right whitespace-nowrap tabular-nums"
                      : isDateCell
                        ? "whitespace-nowrap tabular-nums"
                        : isUnitCol || isCodeCol
                          ? "whitespace-nowrap"
                          : dense
                            ? "min-w-[88px] max-w-[210px] whitespace-normal break-words [overflow-wrap:anywhere]"
                            : "whitespace-normal break-words";
                    return (
                      <td
                        key={i}
                        className={`py-1.5 ${cellPad} align-top ${cellFlow} ${lateTone}`}
                      >
                        <Cell c={c} numeric={numeric[i]} fixedCents={!/unit|price|rate/i.test(col)} />
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {s.note && <p className="mt-2 text-[12px] text-muted">{formatInlineMoney(s.note)}</p>}
    </section>
  );
}

function problemText(e: unknown): string {
  if (e instanceof ApiError && e.detail && (e.status === 404 || e.status === 503)) return e.detail;
  return plainError(e);
}

/** A business record page: the header facts, then each section, then one Sources line.
 * While it reads: a skeleton that ends (a limit, then Retry); never an empty verdict. */
export function BizRecordPage({ allowed, fallbackTitle }: { allowed: readonly BizKind[]; fallbackTitle: string }) {
  const params = useSearchParams();
  const kind = kindFrom(params.get("kind"), allowed);
  const h = params.get("h") ?? "";
  const chain = params.get("chain") ?? "";
  const [page, setPage] = useState<Page | null>(() => (kind ? peekPane?.<Page>(bizPagePath(kind, { h, chain })) ?? null : null));
  const [problem, setProblem] = useState<unknown>(null);
  const [round, setRound] = useState(0);
  const retry = useCallback(() => setRound((n) => n + 1), []);

  useEffect(() => {
    const seed = round === 0 && kind ? peekPane?.<Page>(bizPagePath(kind, { h, chain })) ?? null : null;
    setPage(seed);
    setProblem(null);
    if (!kind || seed) return;
    const ctl = new AbortController();
    const req = round === 0 ? bizPage(kind, { h, chain }, ctl.signal) : bizPage(kind, { h, chain }, ctl.signal, false);
    req.then(setPage, (e) => !ctl.signal.aborted && setProblem(e));
    return () => ctl.abort();
  }, [kind, h, chain, round]);

  const title = page?.title ?? fallbackTitle;
  useEffect(() => {
    if (kind && page?.title) rememberOpened({ type: TYPE_OF_KIND[kind], label: page.title, href: `${window.location.pathname}${window.location.search}` });
  }, [kind, page?.title]);
  return (
    <div className="flex min-h-0 flex-1 flex-col bg-list">
      {/* nothing to pin while no record is open (no record named, or it could not be read) */}
      <Toolbar heading title={title} pin={page ? undefined : false} />
      <div className="w-full max-w-[960px] overflow-y-auto px-6 py-5">
        {!kind ? (
          <NoRecordNamed what={fallbackTitle.toLowerCase()} />
        ) : problem ? (
          <LoadProblem message={problemText(problem)} busy={problem instanceof ApiError && problem.code === "busy"} onRetry={retry} />
        ) : !page ? (
          <Pending label={`Reading ${fallbackTitle.toLowerCase()}`} page onRetry={retry} />
        ) : (
          <BizArticle page={page} />
        )}
      </div>
    </div>
  );
}

/** A record page's body: its header facts, each section, one Sources line. */
export function BizArticle({ page, skipLabels }: { page: Page; skipLabels?: ReadonlySet<string> }) {
  const facts = skipLabels ? page.facts.filter((f) => !skipLabels.has(f.label)) : page.facts;
  return (
    <article className="min-w-0 max-w-full" data-testid="biz-page">
      {page.subtitle && <p className="text-[12px] text-muted">{page.subtitle}</p>}
      {facts.length > 0 && (
        <dl className="mt-4 grid grid-cols-[max-content_minmax(0,1fr)] items-start gap-x-6 gap-y-1.5 text-[13px] sm:grid-cols-[max-content_minmax(0,1fr)_max-content_minmax(0,1fr)]">
          {facts.map((f) => {
            const isDaysLate = /^days?\s*late$/i.test(f.label.trim());
            const lateNum = isDaysLate
              ? (typeof f.value.number === "number" ? f.value.number : f.value.text ? Number(f.value.text.trim().replace(/[^\d.-]/g, "")) : NaN)
              : NaN;
            const urgentLate = Number.isFinite(lateNum) && lateNum > 0;
            const isPhone = /\b(?:phone|fax|tel(?:ephone)?)\b/i.test(f.label.trim());
            const cellValue = isPhone && f.value.text ? { ...f.value, text: cleanPhoneText(f.value.text) } : f.value;
            return (
              <div key={f.label} className="contents">
                <dt className="text-muted">{f.label}</dt>
                <dd className="min-w-0 break-words [overflow-wrap:anywhere]">
                  {urgentLate ? (
                    <span className={`inline-flex items-center rounded-md px-1.5 py-0.5 tabular-nums ${lateNum > 14 ? "bg-late/10 font-semibold text-late" : "bg-risk/12 font-medium text-risk"}`}>
                      <Cell c={cellValue} numeric />
                    </span>
                  ) : (
                    <Cell c={cellValue} />
                  )}
                </dd>
              </div>
            );
          })}
        </dl>
      )}
      {page.sections.map((s) => (
        <Section key={s.key} s={s} />
      ))}
      <p className="mt-8 text-[12px] text-muted" data-testid="biz-sources">
        {page.sources}
      </p>
    </article>
  );
}

/** A record page opened with no record in its address: say what it shows and where to go. */
function NoRecordNamed({ what }: { what: string }) {
  const { open } = useCommandPalette();
  return (
    <div data-testid="no-record-named">
      <p className="text-row text-fg">This page shows one {what}, and this address names none.</p>
      <p className="mt-0.5 text-meta text-muted">Search for it by name or number, or by a file name.</p>
      <div className="mt-3 flex flex-wrap gap-2">
        <Button size="sm" type="button" onClick={open}>
          Search
        </Button>
      </div>
    </div>
  );
}

/** Full structured record view for /order and /account URLs: renders ObjectView with the fast
 *  ERP BizPage as its instant door so POs, Sales Orders, Customers, and Suppliers get the exact
 *  same structured depth (History, linked mail/Teams, landed cost, impact, documents, actions)
 *  whether opened via /po/100589, Ask's peek drawer, or Records tables. Chains keep BizRecordPage. */
export function BizObjectPage({ allowed, fallbackTitle }: { allowed: readonly BizKind[]; fallbackTitle: string }) {
  const params = useSearchParams();
  const kind = kindFrom(params.get("kind"), allowed);
  const h = params.get("h") ?? params.get("handle") ?? "";
  const explicitRecord = (params.get("record") ?? "").trim();
  const canUpgrade = !!kind && kind !== "chain" && (!!h || !!explicitRecord);
  const bizQuery = h ? { h } : { record: explicitRecord };
  const [page, setPage] = useState<Page | null>(() => (canUpgrade && kind ? peekPane?.<Page>(bizPagePath(kind, bizQuery)) ?? null : null));
  const [problem, setProblem] = useState<unknown>(null);
  const [round, setRound] = useState(0);
  const retry = useCallback(() => setRound((n) => n + 1), []);

  const expectedType = kind ? TYPE_OF_KIND[kind] : null;
  const directId =
    canUpgrade && expectedType && explicitRecord.startsWith(`${expectedType}:`)
      ? explicitRecord
      : canUpgrade && kind
        ? objectIdFromHandle(kind, h)
        : null;

  useEffect(() => {
    const query = h ? { h } : { record: explicitRecord };
    const seed = round === 0 && canUpgrade && kind ? peekPane?.<Page>(bizPagePath(kind, query)) ?? null : null;
    setPage(seed);
    setProblem(null);
    if (!canUpgrade || !kind || seed) return;
    const ctl = new AbortController();
    const req = round === 0 ? bizPage(kind, query, ctl.signal) : bizPage(kind, query, ctl.signal, false);
    req.then(setPage, (e) => !ctl.signal.aborted && setProblem(e));
    return () => ctl.abort();
  }, [canUpgrade, kind, h, explicitRecord, round]);

  if (!canUpgrade || !kind) {
    return <BizRecordPage allowed={allowed} fallbackTitle={fallbackTitle} />;
  }

  const resolvedId = directId ?? (page ? objectRefFromPage(kind, page) : null);

  if (!resolvedId) {
    return (
      <div className="flex min-h-0 flex-1 flex-col bg-list">
        <Toolbar heading title={fallbackTitle} pin={false} />
        <div className="w-full max-w-[960px] overflow-y-auto px-6 py-5">
          {problem ? (
            <LoadProblem message={problemText(problem)} busy={problem instanceof ApiError && problem.code === "busy"} onRetry={retry} />
          ) : (
            <Pending label={`Reading ${fallbackTitle.toLowerCase()}`} page onRetry={retry} />
          )}
        </div>
      </div>
    );
  }

  const type = TYPE_OF_KIND[kind];
  return (
    <ObjectView
      key={`${type}:${resolvedId}`}
      type={type}
      id={resolvedId}
      door={page}
      doorError={problem ? problemText(problem) : null}
      onRetryDoor={retry}
      lazySections
      filesFor={h || undefined}
    />
  );
}
