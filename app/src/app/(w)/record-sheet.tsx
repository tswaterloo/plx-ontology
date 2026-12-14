"use client";

import { ArrowLeft, ArrowUpRight, Check, Copy, ExternalLink, X } from "@/lib/icons";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { Dialog } from "radix-ui";
import { RecordSummaryBlock } from "@/components/record-summary";
import {
  bizPage,
  bizPagePath,
  getObjectCore,
  getSource,
  peekFresh,
  peekPane,
  sourceReadPath,
  suggest,
} from "@/lib/api";
import { cleanAlsoNumbered, fieldLabel, fieldValue, isInternalField, isUnsetDate, safeHref, typeLabel } from "@/lib/format";
import { suggestionMatchesQuery } from "@/lib/record-match";
import { handleLabel } from "../(main)/live";
import { Cell } from "@/components/biz-cell";
import {
  CleanMessageBody,
  exactRecordHref,
  externalLinkLabel,
  extractRecordIdentity,
  extractScalarFieldPairs,
  humanizeErpColumnLabel,
  isGenericRecordTitle,
  sourceTitle,
  splitSummaryAndRawFields,
} from "@/components/source-view";
import { SafeBoundary } from "@/components/ui/safe-boundary";
import { useExternalDrawerClaim } from "@/components/ui/sheet";
import type { BizPage, ObjectPage, SourceView } from "@/lib/types";
import { useGlass } from "./glass";
import { ReaderRecordTitle } from "@/components/reader-record-title";
import { readableFields, refFromView, refText } from "../_core/records";
import { useLater } from "@/lib/use-later";

const ONTOLOGY_BIZ_KIND: Record<string, BizPage["kind"]> = {
  Batch: "batch",
  PurchaseOrder: "purchase_order",
  SalesOrder: "sales_order",
  Customer: "customer",
  Supplier: "supplier",
  Vendor: "supplier",
  Product: "product",
  Item: "product",
  FgItem: "product",
  Chain: "chain",
  SupplierInvoice: "supplier_invoice",
  PurchaseInvoice: "supplier_invoice",
};

/** Ontology record types that support a rich structured ObjectCore peek even when no BizPage endpoint exists. */
const OBJECT_CORE_PEEK_TYPES = new Set([
  "SalesInvoice",
  "AssemblyOrder",
  "ManufacturingOrder",
  "Shipment",
  "Receipt",
  "SalesCreditMemo",
  "Lot",
  "InventoryLot",
]);

const ONTOLOGY_OBJECT_RE = /^([A-Z][A-Za-z0-9]+):[a-z0-9_.-]+:/;

function ontologyObjectFromHandle(handle: string): { type: string; id: string; href: string; bizKind: BizPage["kind"] | null } | null {
  const h = handle.trim();
  if (!h || /^[a-z][a-z0-9+.-]*:\/\//i.test(h)) return null;
  const m = ONTOLOGY_OBJECT_RE.exec(h);
  if (!m) return null;
  const type = m[1];
  return {
    type,
    id: h,
    href: `/object/${encodeURIComponent(type)}/${encodeURIComponent(h)}`,
    bizKind: ONTOLOGY_BIZ_KIND[type] ?? null,
  };
}

const VALID_BIZ_KINDS = new Set<BizPage["kind"]>([
  "batch",
  "purchase_order",
  "sales_order",
  "customer",
  "supplier",
  "product",
  "chain",
  "supplier_invoice",
]);

export type BizPeekTarget = { kind: BizPage["kind"]; key: { record?: string; h?: string } };

/**
 * Resolve ANY supported record handle or app URL (`/order`, `/account`, `/object/...`, `bc://`, `api://`)
 * to a structured `BizPage` peek target so RecordSheet renders rich cards for all business entity kinds.
 */
export function resolveBizPeekTarget(handle: string | null | undefined, resolvedPage: string | null | undefined): BizPeekTarget | null {
  const h = (handle ?? "").trim();
  if (h) {
    const ont = ontologyObjectFromHandle(h);
    if (ont?.bizKind) {
      return { kind: ont.bizKind, key: { record: ont.id } };
    }
    const bc = /^bc:\/\/[^/]+\/[^/]+\/(purchaseOrders|salesOrders|customers|vendors|items|purchaseInvoices)\//i.exec(h);
    if (bc) {
      const low = bc[1].toLowerCase();
      if (low === "purchaseorders") return { kind: "purchase_order", key: { h } };
      if (low === "salesorders") return { kind: "sales_order", key: { h } };
      if (low === "customers") return { kind: "customer", key: { h } };
      if (low === "vendors") return { kind: "supplier", key: { h } };
      if (low === "items") return { kind: "product", key: { h } };
      if (low === "purchaseinvoices") return { kind: "supplier_invoice", key: { h } };
    }
    if (/^api:\/\/(?:public\.app_sales_order|sage\.oe_order_header)\//i.test(h)) return { kind: "sales_order", key: { h } };
    if (/^api:\/\/(?:public\.app_purchase_order|sage\.po_)/i.test(h)) return { kind: "purchase_order", key: { h } };
    if (/^api:\/\/(?:public\.app_customer|sage\.ar_customer)\//i.test(h)) return { kind: "customer", key: { h } };
    if (/^api:\/\/(?:public\.app_(?:supplier|vendor)|sage\.ap_vendor)\//i.test(h)) return { kind: "supplier", key: { h } };
    if (/^api:\/\/public\.app_(?:product|item)\//i.test(h)) return { kind: "product", key: { h } };
    const batch = /^api:\/\/public\.app_batch_record\/([^/@?]+)/i.exec(h);
    if (batch) {
      try {
        return { kind: "batch", key: { record: `Batch:portal.app_batch_record:${decodeURIComponent(batch[1])}` } };
      } catch {
        return { kind: "batch", key: { h } };
      }
    }
  }
  if (resolvedPage) {
    try {
      const u = new URL(resolvedPage, "http://x");
      if (u.pathname === "/order" || u.pathname === "/account") {
        const k = u.searchParams.get("kind") as BizPage["kind"] | null;
        const paramH = u.searchParams.get("h");
        const paramRec = u.searchParams.get("record");
        if (k && VALID_BIZ_KINDS.has(k) && (paramH || paramRec)) {
          return { kind: k, key: paramH ? { h: paramH } : { record: paramRec! } };
        }
      }
      const objMatch = /^\/object\/([^/?#]+)\/([^/?#]+)/.exec(u.pathname);
      if (objMatch) {
        const t = decodeURIComponent(objMatch[1]);
        const oid = decodeURIComponent(objMatch[2]);
        const bizKind = ONTOLOGY_BIZ_KIND[t];
        if (bizKind && oid) {
          return { kind: bizKind, key: { record: oid } };
        }
      }
    } catch {
      // ignore malformed URL
    }
  }
  return null;
}

export { splitSummaryAndRawFields };

/** Derive the Workbench full-record route from any capture handle (and optional loaded SourceView). */
export function pageHrefFromHandle(handle: string, view?: SourceView | null): string | null {
  const h = handle.trim();
  if (!h) return null;
  const ont = ontologyObjectFromHandle(h);
  if (ont) return ont.href;
  const enc = encodeURIComponent(h);
  const bc = /^bc:\/\/[^/]+\/[^/]+\/(purchaseOrders|salesOrders|customers|vendors|items|purchaseInvoices|salesInvoices)\//i.exec(h);
  if (bc) {
    const low = bc[1].toLowerCase();
    if (low === "purchaseorders") return `/order?kind=purchase_order&h=${enc}`;
    if (low === "salesorders") return `/order?kind=sales_order&h=${enc}`;
    if (low === "customers") return `/account?kind=customer&h=${enc}`;
    if (low === "vendors") return `/account?kind=supplier&h=${enc}`;
    if (low === "purchaseinvoices") return `/order?kind=supplier_invoice&h=${enc}`;
  }
  if (/^api:\/\/public\.app_sales_order\//i.test(h)) return `/order?kind=sales_order&h=${enc}`;
  if (/^api:\/\/public\.app_purchase_order\//i.test(h)) return `/order?kind=purchase_order&h=${enc}`;
  if (/^api:\/\/public\.app_customer\//i.test(h)) return `/account?kind=customer&h=${enc}`;
  if (/^api:\/\/public\.app_(?:supplier|vendor)\//i.test(h)) return `/account?kind=supplier&h=${enc}`;
  const batch = /^api:\/\/public\.app_batch_record\/([^/@?]+)/i.exec(h);
  if (batch) {
    try {
      return `/object/Batch/${encodeURIComponent(`Batch:portal.app_batch_record:${decodeURIComponent(batch[1])}`)}`;
    } catch {
      return `/source?handle=${enc}`;
    }
  }
  const identity = extractRecordIdentity({
    handle: h,
    system: view?.system ?? null,
    label: view?.label ?? null,
    title: view?.title ?? null,
    fields: view?.fields ?? null,
  });
  return exactRecordHref(h, identity);
}

function decodeXmlEscapes(raw: string): string {
  return raw
    .replace(/_x([0-9a-fA-F]{4})_/g, (_m, hex: string) => String.fromCharCode(parseInt(hex, 16)))
    .replace(/\s+/g, " ")
    .trim();
}

const INTERNAL_NAMESPACE_RE = /(?:^|(?<=[\s,;(]))(?:bc|filemaker|portal|sage|fm|mc|erp):(?=[A-Za-z0-9_-])/gi;

/** Strip raw internal namespace prefixes (`bc:`, `filemaker:`, `portal:`, `sage:`) and deduplicate repeated tokens (`OR1000153737 OR1000153737`). */
export function sanitizePeekValue(raw: string): string {
  let out = decodeXmlEscapes(raw).replace(INTERNAL_NAMESPACE_RE, "").trim();
  if (!out) return "";
  const parts = out.split(/\s+/);
  if (parts.length >= 2 && parts.length % 2 === 0) {
    const half = parts.length / 2;
    const left = parts.slice(0, half).join(" ");
    const right = parts.slice(half).join(" ");
    if (left.toLowerCase() === right.toLowerCase()) {
      out = left;
    }
  }
  const commaParts = out.split(/\s*,(?!\d{3}(?:\D|$))\s*/);
  if (commaParts.length > 1) {
    const seen = new Set<string>();
    const deduped: string[] = [];
    for (const p of commaParts) {
      const k = p.trim().toLowerCase();
      if (!k || seen.has(k)) continue;
      seen.add(k);
      deduped.push(p.trim());
    }
    out = deduped.join(", ");
  } else {
    const tokens = out.split(/\s+/);
    if (tokens.length > 1) {
      const collapsed: string[] = [];
      for (const tok of tokens) {
        if (collapsed.length > 0 && collapsed[collapsed.length - 1].toLowerCase() === tok.toLowerCase()) continue;
        collapsed.push(tok);
      }
      out = collapsed.join(" ");
    }
  }
  return out;
}

const PEEK_LABEL_MAP: Record<string, string> = {
  "bc email": "Email",
  "erp code": "ERP code",
  "bc blocked": "Blocked",
  "bc balance due": "Balance due",
  "bc credit limit": "Credit limit",
  "bc balance due currency": "Balance due currency",
  "bc credit limit currency": "Credit limit currency",
  "bc phone": "Phone",
  "bc phone number": "Phone",
  "bc currency": "Currency",
  "bc currency code": "Currency",
  "bc payment terms": "Payment terms",
  "bc address": "Address",
  "bc city": "City",
  "bc country": "Country",
};

export function humanizePeekLabel(raw: string): string {
  const cleaned = decodeXmlEscapes(raw);
  const low = cleaned.toLowerCase();
  if (PEEK_LABEL_MAP[low]) return PEEK_LABEL_MAP[low];
  const erpLabel = humanizeErpColumnLabel(cleaned);
  if (erpLabel) return erpLabel;
  let out = cleaned.replace(/^(?:bc|erp|portal|filemaker|sage)\s+/i, (m) => (/^erp/i.test(m) ? "ERP " : ""));
  if (out) out = out.charAt(0).toUpperCase() + out.slice(1);
  return out
    .replace(/\bErp\b/g, "ERP")
    .replace(/\bPo\b/g, "PO")
    .replace(/\bSo\b/g, "SO")
    .replace(/\bAr\b/g, "AR")
    .replace(/\bAp\b/g, "AP")
    .replace(/\bQc\b/g, "QC")
    .replace(/\bUom\b/g, "UOM")
    .replace(/\bSku\b/g, "SKU");
}

function idCanonicalGroup(lowLabel: string): string | null {
  if (/^(?:batch code|batch number|batch no|lot number|lot no|lot code|lot)$/.test(lowLabel)) return "batch_id";
  if (/^(?:code|erp code|number|no|customer code|customer number|vendor code|vendor number|supplier code|item code|item number|sku)$/.test(lowLabel)) return "erp_code";
  if (/^(?:order number|order no|sales order number|purchase order number|document number|document no)$/.test(lowLabel)) return "doc_number";
  return null;
}

const RAW_ERP_KEY_HINT_RE =
  /^(?:row\.)?(?:amt|audt|cnt|sw|idinvc|docnbr|invnumber|idcust|namcust|idvend|vendname|dateinvc|datedoc|datedue|codecurn|currcode|exchrate|textdesc|pk|version_?id|batch_?id)/i;

export function cleanPeekFields(raw: [string, string][]): [string, string][] {
  const hasErpRaw = raw.some(([k]) => RAW_ERP_KEY_HINT_RE.test(String(k).trim()));
  const sourcePairs = hasErpRaw ? splitSummaryAndRawFields(raw).summary : raw;
  const currencies = new Map<string, string>();
  const units = new Map<string, string>();
  const decoded: [string, string][] = [];

  for (const [k, v] of sourcePairs) {
    const label = humanizePeekLabel(String(k));
    const val = sanitizePeekValue(String(v ?? ""));
    if (!label || !val) continue;
    const low = label.toLowerCase();
    const curMatch = /^(.+?)\s+currency$/i.exec(low);
    if (curMatch && /^[A-Z]{3}$/.test(val)) {
      currencies.set(curMatch[1].trim(), val);
    }
    const unitMatch = /^(.+?)\s+(?:unit|uom|unit of measure)$/i.exec(low);
    if (unitMatch && val.length <= 16) {
      units.set(unitMatch[1].trim(), val);
    } else if (/^(?:unit|uom|unit of measure|unit of measure code)$/i.test(low) && val.length <= 16) {
      units.set("quantity", val);
    }
    decoded.push([label, val]);
  }

  const hasQtyRow = decoded.some(([l]) => /^(?:quantity|qty)$/i.test(l.toLowerCase()));
  const seen = new Set<string>();
  const seenIdValues = new Set<string>();
  const out: [string, string][] = [];

  for (const [label, val] of decoded) {
    const low = label.toLowerCase();
    const curMatch = /^(.+?)\s+currency$/i.exec(low);
    if (curMatch && decoded.some(([other]) => other.toLowerCase() === curMatch[1].trim())) {
      continue;
    }
    const unitMatch = /^(.+?)\s+(?:unit|uom|unit of measure)$/i.exec(low);
    if (unitMatch && decoded.some(([other]) => other.toLowerCase() === unitMatch[1].trim())) {
      continue;
    }
    if (hasQtyRow && /^(?:unit|uom|unit of measure|unit of measure code)$/i.test(low)) {
      continue;
    }

    let display = val;
    if (low === "credit limit" && /^0(?:\.0+)?$/.test(val)) {
      display = "No credit limit set";
    } else if (currencies.has(low) && /^-?\d[\d,]*(?:\.\d+)?$/.test(val)) {
      const cur = currencies.get(low)!;
      const num = Number(val.replace(/,/g, ""));
      display = Number.isFinite(num)
        ? `${cur} ${num.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
        : `${cur} ${val}`;
    } else {
      const unitForField = units.get(low) ?? (low === "qty" ? units.get("quantity") : undefined);
      if (unitForField && /^-?\d[\d,]*(?:\.\d+)?$/.test(val)) {
        display = `${val} ${unitForField}`;
      }
    }

    const dedupe = `${low}::${display.toLowerCase()}`;
    if (seen.has(dedupe)) continue;
    seen.add(dedupe);

    const idGroup = idCanonicalGroup(low);
    if (idGroup) {
      const idKey = `${idGroup}::${display.toLowerCase()}`;
      if (seenIdValues.has(idKey)) continue;
      seenIdValues.add(idKey);
    }

    out.push([label, display]);
  }
  return out;
}

const PEEK_INTERACTIVE_RE =
  /(\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b)|(\b(?:BC-\d{4,6}[A-Z]?|AO[- ]?\d{4,7}[A-Z]?|OR\d{6,12}|QT\d{6,12}|SO[- ]?\d{5,10}|IN\d{6,12}|PO[- ]?\d{4,8})\b)/g;

function PeekValue({ value, onOpenRef }: { value: string; onOpenRef?: (refId: string) => void }) {
  const parts: React.ReactNode[] = [];
  let last = 0;
  for (const m of value.matchAll(PEEK_INTERACTIVE_RE)) {
    const idx = m.index ?? 0;
    if (idx > last) parts.push(<Fragment key={`t${idx}`}>{value.slice(last, idx)}</Fragment>);
    if (m[1]) {
      parts.push(
        <a
          key={`e${idx}`}
          href={`mailto:${m[1]}`}
          className="text-[var(--w-accent)] underline decoration-[var(--w-accent)]/35 underline-offset-2 hover:decoration-[var(--w-accent)]"
        >
          {m[1]}
        </a>,
      );
    } else if (m[2] && onOpenRef) {
      const refId = m[2];
      parts.push(
        <button
          key={`r${idx}`}
          type="button"
          onClick={() => onOpenRef(refId)}
          data-testid="peek-record-chip"
          className="inline-flex cursor-pointer items-center rounded-md border border-[var(--w-line-2)] bg-[var(--w-well)] px-1.5 py-px font-mono text-[12.5px] font-medium text-[var(--w-ink)] transition-colors hover:border-[var(--w-accent)] hover:text-[var(--w-accent)]"
        >
          {refId}
        </button>,
      );
    } else {
      parts.push(<Fragment key={`x${idx}`}>{m[0]}</Fragment>);
    }
    last = idx + m[0].length;
  }
  if (parts.length === 0) return <>{value}</>;
  if (last < value.length) parts.push(<Fragment key="end">{value.slice(last)}</Fragment>);
  return <>{parts}</>;
}

function isSingleTokenValue(v: string): boolean {
  return !/\s/.test(v.trim()) && v.trim().length > 16;
}

function PeekFieldRows({
  fields,
  dense,
  onOpenRef,
  testId,
}: {
  fields: [string, string][];
  dense?: boolean;
  onOpenRef?: (refId: string) => void;
  testId?: string;
}) {
  return (
    <dl className={`card ${dense ? "mt-2" : ""} overflow-hidden`} data-testid={testId}>
      {fields.map(([k, v], i) => {
        const hasInteractive = PEEK_INTERACTIVE_RE.test(v);
        PEEK_INTERACTIVE_RE.lastIndex = 0;
        const single = !hasInteractive && isSingleTokenValue(v);
        return (
          <div
            key={`${k}-${i}`}
            className={`grid grid-cols-[minmax(108px,152px)_minmax(0,1fr)] items-start gap-3 px-4 ${dense ? "py-2 text-[14px]" : "py-2.5 text-[15px]"} ${i ? "border-t border-[var(--w-line)]" : ""}`}
          >
            <dt className="text-[var(--w-ink-3)]">{k}</dt>
            <dd
              title={v}
              className={`min-w-0 font-medium tabular-nums ${single ? "truncate" : "break-words [overflow-wrap:anywhere]"}`}
            >
              <PeekValue value={v} onOpenRef={onOpenRef} />
            </dd>
          </div>
        );
      })}
    </dl>
  );
}

function fieldsFromObjectCore(obj: ObjectPage): [string, string][] {
  const raw: [string, string][] = [];
  for (const f of obj.facts ?? []) {
    const colon = f.text.indexOf(":");
    if (colon > 0 && colon < 48) {
      const k = f.text.slice(0, colon).trim();
      const v = f.text.slice(colon + 1).trim();
      if (!v || isInternalField(k) || isUnsetDate(v)) continue;
      if (/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(v.replace(/^\{|\}$/g, ""))) continue;
      const lbl = fieldLabel(k);
      const val = fieldValue(k, v);
      if (lbl && val) raw.push([lbl, val]);
    }
  }
  return cleanPeekFields(raw);
}

/** A record read from its system: the number people use, who it is for, every filled field in
 *  plain words, and a link to open it in its own system when there is one. */
export function RecordSheet({ handle, page, onClose, fromAsk = false }: { handle: string | null; page?: string | null; onClose: () => void; fromAsk?: boolean }) {
  // Keep the same dialog and record stack across resizes. Only Ask replaces the drawer.
  const media = useMemo(() => fromAsk && typeof window !== "undefined" ? window.matchMedia?.("(min-width: 1024px)") : undefined, [fromAsk]);
  const [desktop, setDesktop] = useState(() => !!media?.matches);
  useEffect(() => {
    if (!media) return;
    const sync = () => setDesktop(media.matches);
    sync();
    media.addEventListener("change", sync);
    return () => media.removeEventListener("change", sync);
  }, [media]);
  const reader = fromAsk && desktop;
  const opener = useRef<HTMLElement | null>(null);
  const later = useLater();
  const router = useRouter();
  const glass = useGlass<HTMLDivElement>({ bezel: 14, depth: 26, blur: 6, saturate: 1.8, legible: 0, bright: 1.02, dispersion: 0.06 });

  const [navStack, setNavStack] = useState<{ handle: string; page?: string | null }[]>([]);
  const [showRawFields, setShowRawFields] = useState(false);
  const [copiedRef, setCopiedRef] = useState(false);
  useEffect(() => {
    setNavStack([]);
  }, [handle, page]);

  const activeEntry = navStack.length > 0 ? navStack[navStack.length - 1] : handle ? { handle, page } : null;
  const activeHandle = activeEntry?.handle ?? null;
  const activePage = activeEntry?.page ?? null;

  useEffect(() => {
    setShowRawFields(false);
    setCopiedRef(false);
  }, [activeHandle]);

  const { returnLabel, dismissHostDrawers } = useExternalDrawerClaim(Boolean(activeHandle));

  const ont = useMemo(() => (activeHandle ? ontologyObjectFromHandle(activeHandle) : null), [activeHandle]);
  const initialPage = activePage || (activeHandle ? pageHrefFromHandle(activeHandle) : null);
  const bizTarget = useMemo(() => resolveBizPeekTarget(activeHandle, initialPage), [activeHandle, initialPage]);
  const useCorePeek = Boolean(ont && !bizTarget && OBJECT_CORE_PEEK_TYPES.has(ont.type));

  const cachedView = activeHandle && !ont ? peekFresh?.<SourceView>(sourceReadPath(activeHandle, 0)) ?? null : null;
  const cachedPeek = bizTarget ? peekPane?.<BizPage>(bizPagePath(bizTarget.kind, bizTarget.key)) ?? null : null;
  const [view, setView] = useState<SourceView | "error" | null>(() => cachedView);
  const [peek, setPeek] = useState<BizPage | null>(() => cachedPeek);
  const [coreObj, setCoreObj] = useState<ObjectPage | null>(null);
  const [peekError, setPeekError] = useState(false);

  const loadedView = view && view !== "error" ? view : null;
  const resolvedPage = activePage || (activeHandle ? pageHrefFromHandle(activeHandle, loadedView) : null);

  useEffect(() => {
    if (!ont || bizTarget || useCorePeek) return;
    const dest = initialPage || ont.href;
    dismissHostDrawers();
    onClose();
    router.push(dest);
  }, [ont, bizTarget, useCorePeek, initialPage, onClose, router, dismissHostDrawers]);

  useEffect(() => {
    if (!activeHandle || ont) {
      setView(null);
      return;
    }
    const seed = peekFresh?.<SourceView>(sourceReadPath(activeHandle, 0)) ?? null;
    setView(seed);
    if (seed) return;
    const c = new AbortController();
    getSource(activeHandle, 0, c.signal).then(setView, () => !c.signal.aborted && setView("error"));
    return () => c.abort();
  }, [activeHandle, ont]);

  useEffect(() => {
    setPeekError(false);
    setCoreObj(null);
    if (bizTarget) {
      const seed = peekPane?.<BizPage>(bizPagePath(bizTarget.kind, bizTarget.key)) ?? null;
      setPeek(seed);
      if (seed) return;
      const c = new AbortController();
      bizPage(bizTarget.kind, bizTarget.key, c.signal, true).then(setPeek, () => {
        if (!c.signal.aborted) setPeekError(true);
      });
      return () => c.abort();
    }
    setPeek(null);
    if (useCorePeek && ont) {
      const c = new AbortController();
      getObjectCore(ont.type, ont.id, c.signal).then(setCoreObj, () => {
        if (!c.signal.aborted) setPeekError(true);
      });
      return () => c.abort();
    }
  }, [bizTarget?.kind, bizTarget?.key.record, bizTarget?.key.h, useCorePeek, ont?.type, ont?.id]);

  const ref = activeHandle && loadedView ? refFromView(activeHandle, loadedView) : null;
  const identity = useMemo(
    () =>
      extractRecordIdentity({
        handle: activeHandle,
        system: loadedView?.system ?? ref?.system ?? null,
        label: loadedView?.label ?? null,
        title: loadedView?.title ?? peek?.title ?? coreObj?.label ?? null,
        fields: loadedView?.fields ?? null,
      }),
    [activeHandle, loadedView, ref?.system, peek?.title, coreObj?.label],
  );

  const { summaryFields, rawFields } = useMemo(() => {
    if (loadedView) {
      const scalarPairs = extractScalarFieldPairs(loadedView.fields);
      const basePairs =
        scalarPairs.length > 0
          ? scalarPairs
          : readableFields(loadedView).map(([k, v]) => [String(k), String(v)] as [string, string]);
      const split = splitSummaryAndRawFields(basePairs, {
        system: loadedView.system,
        handle: activeHandle,
      });
      return {
        summaryFields: cleanPeekFields(split.summary),
        rawFields: split.raw,
      };
    }
    if (coreObj) {
      return { summaryFields: fieldsFromObjectCore(coreObj), rawFields: [] as [string, string][] };
    }
    return { summaryFields: [] as [string, string][], rawFields: [] as [string, string][] };
  }, [loadedView, coreObj, activeHandle]);
  const wide = Boolean(bizTarget || useCorePeek);

  const handleOpenRef = async (refId: string) => {
    try {
      const r = await suggest(refId, undefined, 5);
      const matching = r.suggestions.filter((s) => suggestionMatchesQuery(s, refId));
      const hit = matching.find((s) => s.match === "exact") ?? matching[0];
      if (hit) {
        setNavStack((prev) => [...prev, { handle: hit.object_id, page: hit.open_url }]);
      }
    } catch {
      // ignore failed quick-lookup
    }
  };

  const handlePeekHref = (href: string): boolean => {
    const target = resolveBizPeekTarget(null, href);
    if (target) {
      const nextHandle = target.key.h ?? target.key.record ?? href;
      setNavStack((prev) => [...prev, { handle: nextHandle, page: href }]);
      return true;
    }
    return false;
  };

  if (ont && !bizTarget && !useCorePeek) return null;

  const canGoBack = reader || navStack.length > 0 || returnLabel !== null;
  const handleBack = () => {
    if (navStack.length > 0) {
      setNavStack((prev) => prev.slice(0, -1));
    } else {
      onClose();
    }
  };
  const handleCloseAll = () => {
    dismissHostDrawers();
    onClose();
  };

  const loading = !peek && !coreObj && !peekError && (ont ? true : view === null);
  const failed = !peek && !coreObj && (ont ? peekError : view === "error");
  const quickMeta = activeHandle && !ont ? handleLabel(activeHandle) : null;
  const sheetLabel =
    identity.onPremSystem ??
    ref?.system ??
    (ont ? typeLabel(ont.type) : peek ? typeLabel(peek.kind) : quickMeta?.system ?? "Record");

  const refTitleCandidate = ref ? refText(ref) : null;
  const sheetTitle = loadedView
    ? sourceTitle(loadedView)
    : peek?.title && !isGenericRecordTitle(peek.title)
      ? peek.title
      : coreObj?.label && !isGenericRecordTitle(coreObj.label)
        ? coreObj.label
        : failed
          ? "This record could not be read"
          : identity.title
            ? identity.title
            : refTitleCandidate && !isGenericRecordTitle(refTitleCandidate)
              ? refTitleCandidate
              : quickMeta?.label && !isGenericRecordTitle(quickMeta.label)
                ? quickMeta.label
                : ont
                  ? typeLabel(ont.type)
                  : "Reading the record...";

  const extUrl =
    safeHref(loadedView?.external_url) ??
    safeHref(ref?.href) ??
    (activeHandle && /^https:\/\//i.test(activeHandle) ? safeHref(activeHandle) : null);
  const extLabel = externalLinkLabel(
    loadedView?.system ?? ref?.system ?? null,
    extUrl,
    loadedView?.external_label ?? null,
  );
  const copyRefValue = identity.docRef ?? ref?.id ?? identity.partyCode ?? null;
  const handleCopyRef = () => {
    if (!copyRefValue) return;
    try {
      void navigator.clipboard?.writeText(copyRefValue);
    } catch {
      // ignore clipboard errors in restricted contexts
    }
    setCopiedRef(true);
    later(() => setCopiedRef(false), 1800);
  };

  const isEmailView = Boolean(loadedView && loadedView.system === "Email");
  const isTeamsView = Boolean(loadedView && loadedView.system === "Teams");

  return (
    <Dialog.Root open={!!activeHandle} onOpenChange={(o) => !o && handleCloseAll()}>
      <Dialog.Portal>
        <Dialog.Overlay className={reader ? "fixed inset-0 z-50 bg-[var(--w-page)]" : "w-scrim fixed inset-0 z-50 bg-[var(--w-scrim)] backdrop-blur-[2px]"} />
        <Dialog.Content
          ref={reader ? undefined : glass}
          onOpenAutoFocus={() => {
            if (fromAsk && document.activeElement instanceof HTMLElement) opener.current = document.activeElement;
          }}
          onCloseAutoFocus={(event) => {
            if (reader && opener.current?.isConnected && !opener.current.closest("[inert]")) {
              event.preventDefault();
              opener.current.focus({ preventScroll: true });
            }
          }}
          data-dir="w"
          data-testid="record-sheet"
          className={reader
            ? "wn ask-record-reader fixed inset-0 z-50 flex h-dvh flex-col overflow-clip bg-[var(--w-page)] px-[max(0px,calc((100vw-72rem)/2))]"
            : `wn glass sheet fixed inset-0 z-50 flex h-[100dvh] max-h-[100dvh] flex-col overflow-clip sm:inset-y-auto sm:top-3 sm:right-3 sm:left-auto sm:h-auto sm:min-h-[300px] sm:max-h-[calc(100dvh-24px)] ${wide ? "sm:w-[min(560px,calc(100vw-24px))]" : "sm:w-[min(480px,calc(100vw-24px))]"} sm:rounded-[var(--r-sheet)] shadow-[var(--w-shadow-sheet)]`}
        >
          <div className="flex items-start justify-between gap-3 px-6 pt-5 pb-4">
            <div className="min-w-0 flex-1">
              {canGoBack && (
                <button
                  type="button"
                  onClick={handleBack}
                  data-testid="record-sheet-back"
                  className="-ml-1.5 mb-1.5 inline-flex h-7 cursor-pointer items-center gap-1 rounded-md px-1.5 text-[12.5px] font-medium text-[var(--w-ink-2)] transition-colors hover:bg-[var(--w-hover)] hover:text-[var(--w-ink)]"
                >
                  <ArrowLeft className="size-3.5" aria-hidden />
                  <span>{navStack.length > 0 ? "Back" : returnLabel ? `Back to ${returnLabel}` : reader ? "Back to Ask" : "Back"}</span>
                </button>
              )}
              <p className="t-meta" data-testid="record-sheet-system">
                {sheetLabel}
                {reader && !extUrl && identity.onPremSystem && (
                  <span data-testid="record-onprem-badge">
                    {" · On premises"}
                    {copyRefValue && copyRefValue !== sheetTitle ? ` · Ref ${copyRefValue}` : ""}
                  </span>
                )}
              </p>
              <Dialog.Title className="t-page mt-0.5" data-testid="record-sheet-title">
                {reader ? <ReaderRecordTitle title={sheetTitle} /> : sheetTitle}
              </Dialog.Title>
            </div>
            <Dialog.Close aria-label="Close" className="btn btn-quiet btn-sm !px-2"><X className="size-5" /></Dialog.Close>
          </div>
          <Dialog.Description className="sr-only">The record&apos;s fields as read from the system that holds it, with a link to open it there when one exists.</Dialog.Description>
          {(extUrl || resolvedPage || copyRefValue || (!reader && identity.onPremSystem)) && (
            <div className="flex flex-wrap items-center gap-2 px-6 pb-4" data-testid="record-sheet-actions">
              {extUrl && (
                <a
                  href={extUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  data-testid="record-open-external"
                  className="btn btn-primary font-semibold"
                >
                  <span>{extLabel}</span>
                  <ExternalLink className="size-4" aria-hidden />
                </a>
              )}
              {resolvedPage && (
                <Link
                  href={resolvedPage}
                  prefetch={false}
                  onClick={handleCloseAll}
                  data-testid="record-open-full"
                  className={extUrl ? "btn" : "btn btn-primary"}
                >
                  <span>Open full record</span>
                  <ArrowUpRight className="size-4" aria-hidden />
                </Link>
              )}
              {copyRefValue && (
                <button
                  type="button"
                  onClick={handleCopyRef}
                  data-testid="record-copy-ref"
                  className="btn"
                >
                  {copiedRef ? <Check className="size-3.5" aria-hidden /> : <Copy className="size-3.5" aria-hidden />}
                  <span>{copiedRef ? "Copied!" : "Copy ref"}</span>
                </button>
              )}
              {!reader && !extUrl && identity.onPremSystem && (
                <span
                  data-testid="record-onprem-badge"
                  className="inline-flex items-center rounded-md border border-[var(--w-line-2)] bg-[var(--w-well)] px-2.5 py-1 text-[12px] font-medium text-[var(--w-ink-3)]"
                >
                  On-prem {identity.onPremSystem}
                  {copyRefValue ? ` · Ref ${copyRefValue}` : ""}
                </span>
              )}
            </div>
          )}
          <div className="min-h-0 flex-1 overflow-y-auto px-3 pb-4">
            <SafeBoundary label="Record details" resetKey={activeHandle ?? ""}>
            {loading && <div className="space-y-2 px-3">{[0, 1, 2, 3, 4].map((i) => <div key={i} className="h-10 rounded-[10px] bg-[var(--w-well)]" />)}</div>}
            {failed && <p className="px-3 text-[15px] text-[var(--w-ink-2)]">The system that holds this record did not answer. Try again in a minute.</p>}
            {peek && <OrderPeek page={peek} primaryTitle={sheetTitle} onOpenRef={handleOpenRef} onOpenHref={handlePeekHref} onNavigateAway={handleCloseAll} />}
            {coreObj && !peek && summaryFields.length > 0 && (
              <PeekFieldRows fields={summaryFields} onOpenRef={handleOpenRef} testId="record-summary-fields" />
            )}
            {loadedView && peek && summaryFields.length > 0 && (
              <details className="peek-raw mt-3">
                <summary>Every field from {sheetLabel}</summary>
                <PeekFieldRows fields={summaryFields} dense onOpenRef={handleOpenRef} />
              </details>
            )}
            {loadedView && !peek && (
              <>
                <div className="px-3 pb-3">
                  <RecordSummaryBlock
                    summary={loadedView.summary}
                    note={loadedView.summary_note}
                    onOpen={(h) => setNavStack((prev) => [...prev, { handle: h, page: null }])}
                  />
                </div>
                {summaryFields.length > 0 && !loadedView.summary && (
                  <PeekFieldRows fields={summaryFields} onOpenRef={handleOpenRef} testId="record-summary-fields" />
                )}
                {rawFields.length > 0 && (
                  <details className="peek-raw mt-3" data-testid="record-raw-fields" open={showRawFields}>
                    <summary
                      onClick={(e) => {
                        e.preventDefault();
                        setShowRawFields((v) => !v);
                      }}
                      className="cursor-pointer select-none"
                    >
                      All raw ERP fields ({rawFields.length})
                    </summary>
                    {showRawFields && <PeekFieldRows fields={rawFields} dense onOpenRef={handleOpenRef} />}
                  </details>
                )}
                {loadedView.text && (
                  <div className="mt-4 px-3">
                    <CleanMessageBody text={loadedView.text} isEmail={isEmailView} isTeams={isTeamsView} />
                  </div>
                )}
              </>
            )}
            </SafeBoundary>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

/** A business record at a glance: status, key facts, and primary lines/rows. */
function OrderPeek({
  page,
  primaryTitle,
  onOpenRef,
  onOpenHref,
  onNavigateAway,
}: {
  page: BizPage;
  primaryTitle?: string | null;
  onOpenRef?: (refId: string) => void;
  onOpenHref?: (href: string) => boolean;
  onNavigateAway?: () => void;
}) {
  const seenIds = new Set<string>();
  const seenPairs = new Set<string>();
  const primaryDisplay = primaryTitle && !isGenericRecordTitle(primaryTitle) ? primaryTitle : page.title;
  const altFromPageTitle =
    primaryTitle &&
    !isGenericRecordTitle(primaryTitle) &&
    page.title &&
    !isGenericRecordTitle(page.title)
      ? page.title
      : null;
  const facts = page.facts
    .map((f) => {
      // The PO page already labels this fact. The raw ERP alias means invoice total.
      const label = page.kind === "purchase_order" && f.label === "Total" ? f.label : humanizePeekLabel(f.label);
      if (f.value.text == null) return { ...f, label };
      const cleaned = sanitizePeekValue(f.value.text);
      if (/^also\s+numbered$/i.test(label.trim())) {
        const combined = [cleaned, altFromPageTitle].filter(Boolean).join(", ");
        const deduped = cleanAlsoNumbered(combined, [primaryDisplay]);
        return { ...f, label, value: { ...f.value, text: deduped ?? "" } };
      }
      return { ...f, label, value: { ...f.value, text: cleaned } };
    })
    .filter((f) => {
      const hasVal = f.value.hidden || f.value.money || f.value.day || f.value.number != null || (f.value.text ?? "").trim().length > 0;
      if (!hasVal) return false;
      const valStr = (f.value.text ?? f.value.day ?? (f.value.number != null ? String(f.value.number) : "")).trim().toLowerCase();
      if (valStr) {
        const pairKey = `${f.label.toLowerCase()}::${valStr}`;
        if (seenPairs.has(pairKey)) return false;
        seenPairs.add(pairKey);
        const idGroup = idCanonicalGroup(f.label.toLowerCase());
        if (idGroup) {
          const idKey = `${idGroup}::${valStr}`;
          if (seenIds.has(idKey)) return false;
          seenIds.add(idKey);
        }
      }
      return true;
    })
    .slice(0, 10);
  const status = facts.find((f) => /^status$/i.test(f.label));
  const lines = page.sections.find((x) => /line/i.test(x.title) || /line/i.test(x.key)) ?? page.sections[0];
  const keep = lines ? lines.columns.map((_, i) => i).filter((i) => lines.rows.some((r) => { const c = r[i]; return !!c && !!(c.text || c.number || c.day || c.money); })).slice(0, 5) : [];
  const numCol = (i: number) => !!lines && lines.rows.some((r) => !!(r[i]?.money || r[i]?.number));
  const colIs = (re: RegExp) => keep.find((i) => !!lines && re.test(lines.columns[i] ?? ""));
  const wide = colIs(/desc/i) ?? colIs(/product|name|article/i) ?? colIs(/item/i) ?? keep.find((i) => !numCol(i));
  const handleLinkClick = (e: React.MouseEvent<HTMLDivElement>) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
    const anchor = (e.target as HTMLElement | null)?.closest("a[href]") as HTMLAnchorElement | null;
    if (!anchor) return;
    const href = anchor.getAttribute("href") ?? "";
    if (!href.startsWith("/")) return;
    if (onOpenHref && onOpenHref(href)) {
      e.preventDefault();
      e.stopPropagation();
      return;
    }
    onNavigateAway?.();
  };
  return (
    <div className="peek space-y-3" data-testid="order-peek" onClick={handleLinkClick}>
      <div className="card px-4 py-3.5">
        {status && <span className="status-pill" data-s={String(status.value.text ?? "").trim().toLowerCase().replace(/[^a-z]+/g, "-")}>{status.value.text}</span>}
        <dl className={`${status ? "mt-3" : ""} grid grid-cols-2 gap-x-5 gap-y-2.5`}>
          {facts.filter((f) => f !== status).map((f) => {
            const plainText = f.value.text && !f.value.href && !f.value.money && !f.value.day && f.value.number == null ? f.value.text : null;
            return (
              <div key={f.label} className="min-w-0">
                <dt className="text-[12.5px] text-[var(--w-ink-3)]">{f.label}</dt>
                <dd className="break-words [overflow-wrap:anywhere] text-[15px] font-medium" title={f.value.text ?? undefined}>
                  {plainText ? <PeekValue value={plainText} onOpenRef={onOpenRef} /> : <Cell c={f.value} />}
                </dd>
              </div>
            );
          })}
        </dl>
      </div>
      {lines && lines.rows.length > 0 && (
        <div className="card overflow-hidden">
          <p className="px-4 pt-3 pb-1.5 text-[13px] font-semibold text-[var(--w-ink-2)]">{lines.title} <span className="font-normal text-[var(--w-ink-3)]">{lines.rows.length}</span></p>
          <div className="overflow-x-auto">
            <table className="w-full text-[13.5px]">
              <thead><tr className="text-left text-[12px] text-[var(--w-ink-3)]">{keep.map((i) => <th key={i} className={`py-1.5 pr-3 font-medium first:pl-4 last:pr-4 ${numCol(i) ? "text-right whitespace-nowrap" : ""} ${i === wide ? "w-full" : "whitespace-nowrap"}`}>{lines.columns[i]}</th>)}</tr></thead>
              <tbody>{lines.rows.slice(0, 8).map((r, j) => <tr key={j} className="border-t border-[var(--w-line)]">{keep.map((i) => <td key={i} className={`py-2 pr-3 align-top first:pl-4 last:pr-4 tabular-nums ${numCol(i) ? "text-right whitespace-nowrap" : ""} ${i === wide ? "peek-wide min-w-[180px] leading-[1.35]" : "whitespace-nowrap"}`}>{r[i] ? <Cell c={r[i]} fixedCents numeric={!!(r[i].money || r[i].number)} /> : null}</td>)}</tr>)}</tbody>
            </table>
          </div>
          {lines.rows.length > 8 && <p className="border-t border-[var(--w-line)] px-4 py-2 text-[12.5px] text-[var(--w-ink-3)]">{lines.rows.length - 8} more on the full record</p>}
        </div>
      )}
    </div>
  );
}
