"use client";

import dynamic from "next/dynamic";
import { ArrowLeft, ArrowUpRight, Bookmark, CalendarClock, ChevronDown, ChevronRight, Ellipsis, FolderOpen, Loader2, Mail } from "@/lib/icons";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { afterReady, usePageReady } from "@/lib/ready";
import { BRIEF_TYPES, DOCUMENT_LIST_TYPES, PACK_TYPES, bizPage, bizPagePath, getActionStates, getObject, getObjectCore, getObjectSection, getSuggestions, mergeSection, PAGE_SECTIONS, peekPane, prefetchRecordHistory, prefetchRecordHref, prefetchSource } from "@/lib/api";
import { cn } from "@/lib/cn";
import { hoverPrefetchProps } from "@/lib/prefetch";
import { portToAsk, recordPortPayload } from "@/lib/ask-port";
import { useStaleRefreshOnReturn } from "@/lib/stale-refresh";
import { custodyOf } from "@/lib/custody";
import { custodyExtra, poNumberOf } from "@/lib/po-lifecycle";
import { useSourceRecords } from "./source-records";
import { ownMessageHandle } from "./email-page";
import { ApiError, noticeKind, plainError } from "@/lib/errors";
import { doorKey, formatDate, groupDigits, isRawGuid, money, objectHref, plural, readable, recordLabel, safeHref, stepWords, SYSTEM_LABEL, typeLabel } from "@/lib/format";
import { activityTitle, emptyFactValue, extractMessageRecord, factMap, fixBrokenSingular, groupLinked, groupRelated, identifierLabel, isAccountingLinkGroup, linkSections, moneyText, plainLinkedHeading, productionSteps, receivedOf, recordHead, resolveLinkedDate, technicalFactsOf, type MessageRecordView, type RecordHead, type Thread } from "@/lib/record";
import { rememberOpened, toggleSaved, useSaved } from "@/lib/saved";
import { viewingAs } from "@/lib/view-as";
import { lateness, recordState, statusWord, type Shown } from "@/lib/status";
import type { ActionResult, BizPage, BizTable, Conflict, CustomerAmount, CustomerSummary, LandedCost, LateLine, KnownRecord, LinkedItem, LinkGroup, LinkRef, ObjectPage, ObjectSection, PersonKnows, ProductFormula, MaterialCost, ObjectRef, OrderRow, Person, ProactiveSuggestion, Profitability, SectionName, Source, TimelineEvent, Tone } from "@/lib/types";
import { conflictSentence, ConflictCard, HiddenNotice, isRealConflict, missingText, SourceLine } from "./answer-parts";
import { CustodyRail } from "./custody-rail";
import { usePoLifecycle } from "./po/use-po-lifecycle";
import { PoDocument } from "./po/po-document";
import { EtaCard } from "./eta-confirmed";
import { History } from "./history";
import { LinkedActivity } from "./linked-activity";
import { EvidenceTrailCard, trailNextAction } from "./evidence-trail";
import { FollowButton } from "./follow-button";
import { Bars, dayOf, Fact, Figure, Glyph, isLongDetailValue, LinkRow, MoreButton, OrderLine, Progress, Property, SectionTitle } from "./record/parts";
import { cleanSenderName, cleanSnippet } from "./comms/clean-message";
import { EvidenceDrawer, SourceChip, SourceChips, sourceName } from "./source-chip";
import { DoneRing, lateFigure, OpenRing, StatusGlyph, SystemCode } from "./ui/glyphs";
import { Toolbar, ToolbarButton } from "./ui/toolbar";
import { useW } from "@/app/(w)/shell";
import { LoadProblem, StaleNote } from "./ui/notice";
import { BizArticle, Section as DoorSection } from "./biz-page";
import { Situation } from "./record/situation";
import { AskNext } from "./record/ask-next";
import { RecordAsk } from "./record/record-ask";

import { OnRecord } from "./record/on-record";
import { KindSections } from "./record/kind-sections";
import { ShowMore } from "./ui/show-more";
import { RECORD_LIMIT_MS, StillReading } from "./ui/skeleton";
import { STATUS_INK, StatusBadge, StatusWord } from "./ui/status-badge";
import { fastLazy } from "@/lib/fast-lazy";
import { ShowAll } from "@/components/show-all";
import { SafeBoundary } from "@/components/ui/safe-boundary";
import { Cell } from "@/components/biz-cell";

const PartyPulse = fastLazy(() => import("./record/party-pulse").then((m) => m.PartyPulse));
const DocumentsSection = fastLazy(() => import("@/components/record/documents").then((m) => m.DocumentsSection));
const DocumentLists = fastLazy(() => import("./record/document-lists").then((m) => m.DocumentLists));
const RecordFiles = fastLazy(() => import("@/components/files").then((m) => m.RecordFiles));
const CostBreakdown = fastLazy(() => import("./cost-breakdown").then((m) => m.CostBreakdown));
const MarginHeadline = fastLazy(() => import("./cost-breakdown").then((m) => m.MarginHeadline));
const NoMargin = fastLazy(() => import("./cost-breakdown").then((m) => m.NoMargin));
const ProfitabilityView = fastLazy(() => import("./cost-breakdown").then((m) => m.ProfitabilityView));
const SageMargin = fastLazy(() => import("./cost-breakdown").then((m) => m.SageMargin));
const PoLifecycleCard = fastLazy(() => import("./po/po-lifecycle").then((m) => m.PoLifecycleCard));
const LabelChangesSection = fastLazy(() => import("./label-changes").then((m) => m.LabelChangesSection));
const LabelRevisionsSection = fastLazy(() => import("./label-revisions").then((m) => m.LabelRevisionsSection));
const LinkExplorer = fastLazy(() => import("./link-explorer").then((m) => m.LinkExplorer));
const RecordHistory = fastLazy(() => import("./record-history").then((m) => m.RecordHistory));
const ProposalCards = fastLazy(() => import("./proposal-cards").then((m) => m.ProposalCards));
const WritePanel = fastLazy(() => import("./write-panel").then((m) => m.WritePanel));
const CleanMessageBody = fastLazy(() => import("./source-view").then((m) => m.CleanMessageBody));
const SourceLoader = fastLazy(() => import("./source-view").then((m) => m.SourceLoader));
const ImpactCard = fastLazy(() => import("./impact-panel").then((m) => m.ImpactCard));
const CloseControl = fastLazy(() => import("./late/close-control").then((m) => m.CloseControl));
const DraftSheet = fastLazy(() => import("./record/next-step").then((m) => m.DraftSheet));
const SuggestionActions = fastLazy(() => import("./record/next-step").then((m) => m.SuggestionActions));

// the records a Files card is shown on without a business page beside them (one with a page
// always has it): the ones files are linked to by record (email attachments and SharePoint files)
const FILE_TYPES: readonly string[] = ["PurchaseOrder", "SalesOrder", "Product", "Batch", "Lot", "Supplier", "Customer", "SupplierInvoice", "SalesInvoice", "Receipt", "Shipment"];

/** Status words the API uses, mapped to a tone (kept for callers outside the record page). */
export function toneOf(state: string): Tone {
  const s = recordState(state);
  return s === "late" ? "bad" : s === "risk" ? "warn" : s === "ok" ? "good" : "neutral";
}

function refHref(r: ObjectRef): string {
  return safeHref(r.open_url) ?? objectHref(r.type, r.object_id);
}

function useElapsed(on: boolean, restart: unknown = 0): number {
  const [s, setS] = useState(0);
  useEffect(() => {
    if (!on) return;
    setS(0);
    const t0 = Date.now();
    const id = setInterval(() => setS(Math.round((Date.now() - t0) / 1000)), 1000);
    return () => clearInterval(id);
  }, [on, restart]);
  return s;
}

const INSPECTOR = "bg-bg-subtle/60";

/** The page's frame: the toolbar over a main column and the inspector beside it (under it below xl). */
/** The record toolbar's More menu: actions used now and then, out of the main row. */
function RecordMore({ children }: { children: ReactNode }) {
  const [open, setOpen] = useState(false);
  const wrap = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const down = (e: MouseEvent) => {
      if (wrap.current && !wrap.current.contains(e.target as Node)) setOpen(false);
    };
    const key = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", down);
    document.addEventListener("keydown", key);
    return () => {
      document.removeEventListener("mousedown", down);
      document.removeEventListener("keydown", key);
    };
  }, [open]);
  return (
    <div ref={wrap} className="relative ml-1 inline-flex">
      <ToolbarButton aria-expanded={open} aria-haspopup="menu" onClick={() => setOpen((v) => !v)} title="More" data-testid="record-more">
        <Ellipsis strokeWidth={2} aria-hidden />
        <span className="max-sm:sr-only">More</span>
      </ToolbarButton>
      {open && (
        <div role="menu" className="absolute right-0 top-full z-40 mt-1.5 w-[min(360px,calc(100vw-24px))] space-y-0.5 rounded-lg border border-border-strong bg-raised p-1.5 shadow-pop" data-testid="record-more-menu">
          {children}
        </div>
      )}
    </div>
  );
}

/** A PO business page's lines total beside its header total, when it holds both. */
function linesVsHeaderOf(door: BizPage | null | undefined) {
  if (door?.kind !== "purchase_order") return null;
  const lines = door.facts.find((x) => x.label === "Lines total" && x.value.money)?.value.money;
  const header = door.facts.find((x) => x.label === "Total" && x.value.money)?.value.money;
  return lines && header ? { lines, header } : null;
}

/** Ask, scoped to this record, with the question run (the record page's "Ask about this"). */
function askAboutRecordHref(question: string, objectId: string): string {
  return `/ask?${new URLSearchParams({ q: question, object: objectId }).toString()}`;
}

function Frame({ crumb, actions, pin, main, inspector, ask }: { crumb: ReactNode; actions?: ReactNode; pin?: string | false; main: ReactNode; inspector?: ReactNode; ask?: ReactNode }) {
  return (
    <div className="flex min-h-0 flex-1 flex-col" data-testid="record-page" data-solid-bar="">
      <Toolbar title={crumb} actions={actions} pin={pin} />
      <div className={cn("grid flex-1", inspector && "xl:grid-cols-[minmax(0,1fr)_308px]")}>
        {/* the record's own column; its "Ask about this" sits at its foot, same edge and width */}
        <div className="min-w-0 max-w-full overflow-x-clip px-5 pt-5 pb-12 sm:px-6 sm:pt-6">
          {main}
          {ask}
        </div>
        {inspector && (
          <aside
            className={cn("grid min-w-0 max-w-full content-start gap-5 overflow-x-clip border-t border-border px-5 py-5 sm:grid-cols-2 sm:px-6 xl:grid-cols-1 xl:border-t-0 xl:border-l xl:px-5 xl:pt-6", INSPECTOR)}
            aria-label="Details"
          >
            {inspector}
          </aside>
        )}
      </div>
    </div>
  );
}

/** Where Back goes when there is no history (a record opened in a new tab): Home, or the team page for a person. */
function listHrefForType(type: string): string {
  return type === "Person" ? "/team" : "/";
}

/** "← Purchase order › PO 106001", in the toolbar's quiet size. */
function Crumb({ type, title, typeName }: { type: string; title?: string | null; typeName?: string | null }) {
  const listHref = listHrefForType(type);
  const goBack = () => {
    if (typeof window !== "undefined" && window.history.length > 1) {
      window.history.back();
    } else if (typeof window !== "undefined") {
      window.location.assign(listHref);
    }
  };
  return (
    <span className="inline-flex min-w-0 items-center gap-1.5 text-[13px] font-normal tracking-normal">
      <button
        type="button"
        onClick={goBack}
        aria-label="Back"
        title="Back"
        data-testid="record-back"
        className="inline-flex size-6 shrink-0 cursor-pointer items-center justify-center rounded-md text-muted transition-colors hover:bg-hover hover:text-fg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/60"
      >
        <ArrowLeft className="size-3.5" strokeWidth={2} aria-hidden />
      </button>
      <span className={cn("shrink-0 text-muted", title && "max-sm:hidden")}>
        {typeName || typeLabel(type)}
      </span>
      {title && (
        <>
          <span className="px-0.5 text-faint max-sm:hidden" aria-hidden>
            ›
          </span>
          <span className="truncate font-medium text-fg" title={title}>{title}</span>
        </>
      )}
    </span>
  );
}

/** The page's shape while it gathers: the header from the link's label at once, then a step line. */
function ObjectSkeleton({ type, label, onRetry }: { type: string; label?: string | null; onRetry?: () => void }) {
  const [tries, setTries] = useState(0);
  const t = useElapsed(true, tries);
  const step = t < 8 ? "Reading its systems" : t < 20 ? "Searching mail and files" : "Linking receipts and emails";
  return (
    <Frame
      crumb={<Crumb type={type} title={label} />}
      pin={false}
      main={
        <div className="space-y-9" role="status" aria-label="Loading">
          <header className="flex gap-4">
            <div className="skeleton size-12 shrink-0 rounded-[3px]" />
            <div className="min-w-0 space-y-2 pt-0.5">
              {label ? <h1 className="break-words text-[24px] leading-[30px] font-semibold tracking-[-0.025em]">{label}</h1> : <div className="skeleton h-7 w-56" />}
              <p className="text-[13px] leading-5 text-muted" data-pending="">
                {t < 3 ? "Loading the record" : step}
              </p>
            </div>
          </header>
          <div className="flex gap-10">
            {[0, 1, 2].map((i) => (
              <div key={i} className="space-y-2">
                <div className="skeleton h-3 w-14" />
                <div className="skeleton h-6 w-28" />
              </div>
            ))}
          </div>
          <Bars n={4} className="max-w-xl" />
          {t >= 20 && t * 1000 < RECORD_LIMIT_MS && <p className="text-[12px] text-muted" data-testid="record-slow">{t < 60 ? "Records with a lot of mail take up to a minute." : "Taking longer than usual. Still reading."}</p>}
          {t * 1000 >= RECORD_LIMIT_MS && <StillReading label={`Reading ${label ?? `this ${typeLabel(type).toLowerCase()}`}`} since={Date.now() - t * 1000} onRetry={onRetry && (() => (setTries((n) => n + 1), onRetry()))} />}
        </div>
      }
      inspector={
        <section>
          <SectionTitle>Details</SectionTitle>
          <Bars n={4} />
        </section>
      }
    />
  );
}

/** Lines of the order, late first. A line the API sends without an item reads "Line n", never the PO's own label. */
export function LinesTable({ lines, title = "Lines" }: { lines: LateLine[]; title?: string }) {
  if (lines.length === 0) return null;
  const sorted = [...lines].sort((a, b) => (b.days_late ?? -1) - (a.days_late ?? -1));
  const name = (l: LateLine, i: number) => (l.item ? l.item : /^\d+$/.test(l.line.trim()) ? `Line ${l.line.trim()}` : `Line ${i + 1}`);
  const shownOf = (l: LateLine, phone = false) => lateness(typeof l.days_late === "number" && l.days_late > 0 ? "late" : !phone && l.days_late === 0 ? "on_time" : null, l.days_late);
  return (
    <section data-testid="late-lines">
      <SectionTitle aside={<span className="text-[12px] text-muted">{plural(lines.length, "line")}</span>}>{title}</SectionTitle>
      <div className="hidden overflow-x-auto sm:block">
        <table className="w-full text-[13px]">
          <caption className="sr-only">{title}, late first</caption>
          <thead>
            <tr className="h-8 border-b border-border text-left text-[12px] text-muted">
              <th scope="col" className="pr-3 font-normal">Item</th>
              <th scope="col" className="pr-3 text-right font-normal">Ordered</th>
              <th scope="col" className="pl-6 font-normal">Needed by</th>
              <th scope="col" className="text-right font-normal">Status</th>
            </tr>
          </thead>
          <tbody>
            {sorted.map((l, i) => {
              const st = shownOf(l);
              return (
                <tr key={i} className="h-10 border-b border-border">
                  <td className="pr-3 font-medium">
                    {name(l, i)} {l.sources && l.sources.length > 0 && <SourceChips sources={l.sources} max={1} />}
                  </td>
                  <td className="whitespace-nowrap pr-3 text-right tabular-nums">{l.quantity ?? ""}</td>
                  <td className="whitespace-nowrap pl-6 tabular-nums">{l.due_date ? formatDate(l.due_date) : ""}</td>
                  <td className="text-right">{st ? <StatusWord shown={st} /> : null}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <ul className="divide-y divide-border border-y border-border sm:hidden">
        {sorted.map((l, i) => {
          const st = shownOf(l, true);
          return (
            <li key={i} className="py-2.5">
              <div className="flex items-center justify-between gap-2 text-[13px] font-medium">
                <span className="min-w-0 truncate">{name(l, i)}</span>
                {st && <StatusWord shown={st} />}
              </div>
              <p className="text-[12px] text-muted">{[l.quantity ? `Ordered ${l.quantity}` : null, l.due_date ? `Needed ${formatDate(l.due_date, { short: true })}` : null].filter(Boolean).join(" · ") || "No quantity or date"}</p>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

/** A supplier's purchase orders: late first (from the late rows), then the rest, two columns on a wide screen. */
function SupplierOrders({ obj }: { obj: ObjectPage }) {
  const [all, setAll] = useState(false);
  const pos = (obj.related ?? []).filter((r) => r.type === "PurchaseOrder");
  const lateLabels = new Map<string, LateLine>();
  for (const l of obj.late_lines ?? []) {
    const m = /PO number:\s*([\w-]+)/.exec(l.line);
    if (m) lateLabels.set(m[1], l);
  }
  const days = /Late by (\d+) days/i.exec(obj.status?.text ?? "")?.[1];
  // a line names its order by number ("PO number: 90412"); the related order may be labelled "PO 90412"
  const rows = pos.map((p) => ({ p, late: lateLabels.get(p.label) ?? lateLabels.get(p.label.replace(/^PO\s*/i, "")) ?? null })).sort((a, b) => Number(!!b.late) - Number(!!a.late));
  if (rows.length === 0) return null;
  const cap = rows.length > 18 ? 12 : rows.length;
  const shown = all ? rows : rows.slice(0, cap);
  return (
    <section data-testid="supplier-orders">
      <SectionTitle aside={rows.length > cap && <MoreButton onClick={() => setAll((v) => !v)} expanded={all}>{all ? "Fewer" : `All ${rows.length}`}</MoreButton>}>Purchase orders</SectionTitle>
      <ul className="-mx-3 grid grid-cols-2 gap-x-2 sm:grid-cols-3 lg:grid-cols-4 2xl:grid-cols-5">
        {shown.map(({ p, late }) => {
          const d = late?.days_late ?? (days && lateLabels.size === 1 ? Number(days) : null);
          return (
            <li key={p.object_id}>
              <Link prefetch={false}
                href={refHref(p)}
                {...hoverPrefetchProps(`rel-po:${p.object_id}`, () => prefetchRecordHref?.(refHref(p)))}
                className="group flex h-10 items-center gap-3 rounded-[3px] px-3 text-[13px] hover:bg-hover"
              >
                <span className="min-w-0 flex-1 truncate font-medium">{recordLabel(p.type, p.label)}</span>
                {late && (
                  <span className={cn("shrink-0 text-[12px] tabular-nums", d != null ? lateFigure(d) : "text-late")}>{d != null ? `${d}d` : "Late"}</span>
                )}
                <ArrowUpRight className="size-3.5 shrink-0 text-faint opacity-0 group-hover:opacity-100" aria-hidden />
              </Link>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

/** A customer's orders as rows: number, date, status in ink with its shape, amount at the right. */
/** An amount as a number, for the rows' bars: "4505.00" -> 4505. */
const amountOf = (m: OrderRow["amount"]) => (m ? Math.abs(Number(String(m.amount).replace(/[^\d.-]/g, ""))) || 0 : 0);

function OrderTable({ title, rows, testId }: { title: string | null; rows: OrderRow[]; testId: string }) {
  if (rows.length === 0) return null;
  const top = Math.max(...rows.map((r) => amountOf(r.amount)), 1);
  return (
    <div data-testid={testId}>
      {title && <h3 className="mb-1 text-[12px] leading-4 text-muted">{title}</h3>}
      <ul className="-mx-3">
        {rows.map((r) => {
          const href = safeHref(r.open_url) ?? objectHref("SalesOrder", r.object_id);
          return (
          <li key={`${r.object_id}-${r.label}`}>
            <Link prefetch={false}
              href={href}
              {...hoverPrefetchProps(`rel-so:${r.object_id}`, () => prefetchRecordHref?.(href))}
              className="grid h-10 grid-cols-[minmax(0,1fr)_auto] items-center gap-x-6 rounded-[3px] px-3 text-[13px] hover:bg-hover sm:grid-cols-[132px_96px_minmax(0,1fr)_auto]"
            >
              <span className="min-w-0 truncate font-semibold">{r.label}</span>
              <span className="whitespace-nowrap tabular-nums text-muted max-sm:hidden">{r.date ? formatDate(r.date, { short: true }) : ""}</span>
              <span className="flex min-w-0 items-center gap-4 max-sm:hidden">
                {r.status && <StatusWord status={recordState(r.status)} label={r.status} />}
                {r.amount && (
                  <span className="relative h-1.5 w-full max-w-[220px] overflow-hidden rounded-[999px] bg-[color-mix(in_srgb,var(--fg)_7%,transparent)]" aria-hidden>
                    <span className="absolute inset-y-0 left-0 rounded-[999px] bg-[color-mix(in_srgb,var(--fg)_38%,transparent)]" style={{ width: `${Math.max(3, (amountOf(r.amount) / top) * 100)}%` }} />
                  </span>
                )}
              </span>
              {r.amount ? (
                <span className="text-right num" title={r.amount_note ? `Value ${r.amount_note}` : undefined}>{money(r.amount)}</span>
              ) : (
                <span className="text-right text-[12px] text-muted">{r.amount_note ?? ""}</span>
              )}
            </Link>
          </li>
          );
        })}
      </ul>
    </div>
  );
}

/** A customer's open and recent orders, and what is not on record about them. */
function CustomerOrders({ c, fallbackOrders }: { c: CustomerSummary; fallbackOrders: ObjectRef[] }) {
  const orders = (c.open_list ?? []).length + (c.recent_orders ?? []).length;
  if (orders === 0 && fallbackOrders.length === 0 && (c.not_established ?? []).length === 0 && (c.contacts ?? []).length === 0) return null;
  return (
    <section className="space-y-3" data-testid="customer">
      <SectionTitle
        className="mb-0"
        aside={
          typeof c.orders_total === "number" ? (
            <span className="text-[12px] text-muted" data-testid="orders-total">{plural(c.orders_total, "order")}</span>
          ) : typeof c.orders_at_least === "number" ? (
            <span className="text-[12px] text-muted" data-testid="orders-total">{c.orders_at_least}+ orders</span>
          ) : null
        }
      >
        {(c.open_list ?? []).length && !(c.recent_orders ?? []).length ? "Open orders" : !(c.open_list ?? []).length && (c.recent_orders ?? []).length ? "Recent orders" : "Orders"}
      </SectionTitle>
      <OrderTable title={(c.recent_orders ?? []).length ? "Open" : null} rows={c.open_list ?? []} testId="open-orders" />
      <OrderTable title={(c.open_list ?? []).length ? "Recent" : null} rows={c.recent_orders ?? []} testId="recent-orders" />
      {orders === 0 && fallbackOrders.length > 0 && (
        <ul className="-mx-2">
          {fallbackOrders.map((o) => (
            <li key={o.object_id}>
              <LinkRow href={refHref(o)}>{o.label}</LinkRow>
            </li>
          ))}
        </ul>
      )}
      {(c.contacts ?? []).length > 0 && (
        <p className="text-[13px] leading-5" data-testid="customer-contacts">
          <span className="text-muted">Contacts </span>
          {c.contacts!.map((p) => p.name).join(" · ")}
          <span className="text-muted"> (wrote from this customer's mail)</span>
        </p>
      )}
      {(c.not_established ?? []).length > 0 && <Missing items={c.not_established!.map((n) => readable(n))} />}
    </section>
  );
}

/** Things not on record: an open ring each, the words in ink. */
function Missing({ items, testId }: { items: string[]; testId?: string }) {
  return (
    <ul className="space-y-1.5" data-testid={testId}>
      {items.map((m, i) => (
        <li key={i} className="flex gap-2.5 text-[13px] leading-5">
          <OpenRing size={14} tone="neutral" className="mt-[3px]" />
          <span className="min-w-0">{m}</span>
        </li>
      ))}
    </ul>
  );
}

/** Activity in the inspector: newest first, repeats collapsed, eight then "All". */
function Activity({ events }: { events: TimelineEvent[] }) {
  const [all, setAll] = useState(false);
  if (events.length === 0) return null;
  // newest first, a run of the same title on one day said once with its count
  const sorted = [...events].sort((a, b) => (b.at ?? "").localeCompare(a.at ?? ""));
  const rows: { e: TimelineEvent; count: number }[] = [];
  for (const e of sorted) {
    const prev = rows[rows.length - 1];
    if (prev && prev.e.title === e.title && (prev.e.at ?? "").slice(0, 10) === (e.at ?? "").slice(0, 10)) prev.count += 1;
    else rows.push({ e, count: 1 });
  }
  const shown = all ? rows : rows.slice(0, 8);
  return (
    <section data-testid="timeline">
      <SectionTitle aside={rows.length > 8 && <MoreButton onClick={() => setAll((v) => !v)} expanded={all}>{all ? "Fewer" : `All ${events.length}`}</MoreButton>}>Activity</SectionTitle>
      <ol className="-mx-2 space-y-px">
        {shown.map(({ e, count }, i) => (
          <ActivityRow key={i} e={e} count={count} />
        ))}
      </ol>
    </section>
  );
}

function ActivityRow({ e, count }: { e: TimelineEvent; count: number }) {
  const [open, setOpen] = useState(false);
  const title = activityTitle(e.title, count);
  const body = (
    <>
      <SystemCode system={e.system} size={16} className="mt-[2px]" />
      <span className="min-w-0 flex-1">
        {/* one line per row; the whole subject on hover */}
        <span className="block truncate text-[13px] leading-5" title={title}>{title}</span>
        {e.summary && count === 1 && <span className="block truncate text-[12px] leading-4 text-muted">{readable(e.summary)}</span>}
        <span className="sr-only">{SYSTEM_LABEL[e.system] ?? e.system}</span>
      </span>
      <span className="shrink-0 pt-0.5 text-[12px] leading-4 tabular-nums text-muted">{e.at ? formatDate(e.at, { short: true }) : ""}</span>
    </>
  );
  return (
    <li>
      {e.source && count === 1 ? (
        <>
          <button
            type="button"
            onClick={() => setOpen(true)}
            {...hoverPrefetchProps(e.source?.handle ? `act-src:${e.source.handle}` : null, () => prefetchSource?.(e.source?.handle))}
            className="flex w-full items-start gap-2.5 rounded-lg px-2 py-1 text-left hover:bg-hover cursor-pointer"
          >
            {body}
          </button>
          {open && <EvidenceDrawer source={e.source} open={open} onOpenChange={setOpen} />}
        </>
      ) : (
        <div className="flex items-start gap-2.5 px-2 py-1">{body}</div>
      )}
    </li>
  );
}

const LINK_SYSTEM = { email: "Email", teams: "Teams", document: "File", record: "BC", task: "Portal" } as const;
const LINK_TAG = { email: "Email", teams: "Teams", document: "File", record: "Record", task: "Task" } as const;

const GENERIC_THREAD_LABEL = /^(?:email message|teams message(?:\s+naming\s+this\b.*)?|message)$/i;

function pickSourceField(fields: Record<string, string> | null | undefined, keys: string[]): string {
  if (!fields) return "";
  for (const k of keys) {
    const v = fields[k] ?? fields[`row.${k}`];
    if (v && v.trim() && !/^(?:null|none|undefined|\[\]|\{\})$/i.test(v.trim())) return v.trim();
  }
  const byLow = new Map<string, string>();
  for (const [k, v] of Object.entries(fields)) {
    if (!v || !v.trim()) continue;
    const norm = k.replace(/^row\./i, "").toLowerCase();
    if (!byLow.has(norm)) byLow.set(norm, v.trim());
  }
  for (const k of keys) {
    const hit = byLow.get(k.toLowerCase());
    if (hit && !/^(?:null|none|undefined|\[\]|\{\})$/i.test(hit)) return hit;
  }
  return "";
}

export interface LinkedMessageMeta {
  sender: string;
  channel: string;
  snippet: string;
  timestamp: string | null;
  formattedTime: string | null;
  isGenericLabel: boolean;
}

/**
 * Resolve clean sender, channel, snippet, and timestamp from a `LinkedItem` (checking
 * `sent_at`, `created_at`, `recorded_at`, `date`, and `source.as_of` before falling back).
 */
export function describeLinkedMessage(item: LinkedItem): LinkedMessageMeta {
  const fields = item.source?.fields ?? null;
  const rawSender =
    pickSourceField(fields, ["from", "sender", "author", "from_name", "sender_name", "user_name"]) ||
    (/^(?:email|teams|message)\s+from\s+(.+)$/i.exec((item.source?.label ?? "").trim())?.[1] ?? "");
  const sender = cleanSenderName(rawSender);
  const channel = pickSourceField(fields, ["channel_name", "channel", "chat_topic", "chat_name", "team_name", "chat"]);
  const rawSnippet =
    item.source?.quote ||
    pickSourceField(fields, ["body_preview", "snippet", "excerpt", "preview", "summary", "body", "text", "message", "content"]);
  const snippet = cleanSnippet(rawSnippet, 140);
  const timestamp =
    item.at ||
    pickSourceField(fields, ["sent_at", "received_at", "created_at", "created_date_time", "recorded_at", "date", "timestamp"]) ||
    item.source?.as_of ||
    null;

  let formattedTime: string | null = null;
  if (timestamp) {
    const d = new Date(timestamp);
    if (!Number.isNaN(d.getTime()) && /T\d{2}:\d{2}/.test(timestamp)) {
      const datePart = formatDate(timestamp, { short: true }).replace(/ \d{4}$/, "");
      const timePart = d.toLocaleTimeString("en-US", {
        hour: "numeric",
        minute: "2-digit",
        timeZone: "America/Toronto",
      });
      formattedTime = `${datePart}, ${timePart}`;
    } else {
      formattedTime = formatDate(timestamp, { short: true }).replace(/ \d{4}$/, "");
    }
  }

  return {
    sender,
    channel,
    snippet,
    timestamp,
    formattedTime,
    isGenericLabel: GENERIC_THREAD_LABEL.test((item.label ?? "").trim()),
  };
}

function normalizeSubjectForCompare(s: string): string {
  return s
    .replace(/^(?:(?:RE|FW|FWD|AW|TR)\s*:\s*)+/gi, "")
    .replace(/\s+/g, " ")
    .trim()
    .toLowerCase();
}

export function ThreadRow({ t }: { t: Thread }) {
  const [open, setOpen] = useState<LinkedItem | null>(null);
  const [expanded, setExpanded] = useState(false);
  const tag = LINK_TAG[t.kind] ?? "Message";
  const metas = t.items.map((item) => ({ item, meta: describeLinkedMessage(item) }));
  // Newest first when timestamps are available
  metas.sort((a, b) => (b.meta.timestamp ?? "").localeCompare(a.meta.timestamp ?? ""));
  const lead = metas[0];
  const first = lead?.item ?? t.items[0];
  const latestTs = t.latest || lead?.meta.timestamp || null;

  const isGenericSubject = GENERIC_THREAD_LABEL.test(t.subject.trim());
  let displaySubject = /^email message$/i.test(t.subject.trim()) ? "(no subject)" : t.subject;
  if (isGenericSubject && lead) {
    const parts: string[] = [];
    if (lead.meta.sender && lead.meta.channel) parts.push(`${lead.meta.sender} in ${lead.meta.channel}`);
    else if (lead.meta.sender) parts.push(lead.meta.sender);
    else if (lead.meta.channel) parts.push(lead.meta.channel);
    if (lead.meta.snippet) parts.push(`“${lead.meta.snippet}”`);
    if (parts.length > 0) displaySubject = parts.join(" — ");
  }

  const parentNorm = normalizeSubjectForCompare(t.subject);
  const uniqueSenders = [...new Set(metas.map((m) => m.meta.sender).filter(Boolean))];
  const leadChannel = metas.find((m) => m.meta.channel)?.meta.channel ?? "";
  const leadSnippet = !isGenericSubject ? (lead?.meta.snippet ?? "") : "";

  return (
    <li data-testid="thread-row">
      <button
        type="button"
        onClick={() => (t.count > 1 ? setExpanded((v) => !v) : setOpen(first))}
        {...hoverPrefetchProps(t.count === 1 && first?.source?.handle ? `thr-src:${first.source.handle}` : null, () => prefetchSource?.(first?.source?.handle))}
        className="flex w-full items-start gap-3 rounded-[3px] px-3 py-2 text-left hover:bg-hover cursor-pointer"
        aria-expanded={t.count > 1 ? expanded : undefined}
      >
        <SystemCode system={first?.source?.system ?? LINK_SYSTEM[t.kind]} size={20} className="mt-px" />
        <span className="min-w-0 flex-1">
          <span className="line-clamp-2 text-[13px] leading-5 font-medium">{displaySubject}</span>
          {leadSnippet && (
            <span className="block truncate text-[12px] leading-4 text-fg/75">{leadSnippet}</span>
          )}
          <span className="mt-0.5 flex flex-wrap items-center gap-x-1.5 text-[12px] leading-4 text-muted">
            <span>{tag}</span>
            {leadChannel && !displaySubject.includes(leadChannel) && (
              <>
                <span aria-hidden>·</span>
                <span className="truncate max-w-[160px]">{leadChannel}</span>
              </>
            )}
            {uniqueSenders.length > 0 && !displaySubject.startsWith(uniqueSenders[0]) && (
              <>
                <span aria-hidden>·</span>
                <span className="truncate max-w-[200px]">
                  {uniqueSenders.slice(0, 2).join(", ")}
                  {uniqueSenders.length > 2 ? ` +${uniqueSenders.length - 2}` : ""}
                </span>
              </>
            )}
            {t.count > 1 && (
              <>
                <span aria-hidden>·</span>
                <span>{t.count} messages</span>
              </>
            )}
          </span>
        </span>
        {latestTs && <span className="shrink-0 pt-0.5 text-[12px] leading-4 tabular-nums text-muted">{formatDate(latestTs, { short: true })}</span>}
        {t.count > 1 && <ChevronDown className={cn("mt-0.5 size-4 shrink-0 text-faint transition-transform", expanded && "rotate-180")} aria-hidden />}
      </button>
      {expanded && (
        <ul className="mb-1 ml-[44px] space-y-px border-l border-border pl-2" data-testid="thread-children">
          {metas.map(({ item: l, meta }, i) => {
            const labelMatchesParent = normalizeSubjectForCompare(l.label) === parentNorm;
            const senderLabel = meta.sender || (meta.channel ? meta.channel : "");
            const snippetText =
              meta.snippet ||
              (!labelMatchesParent && !meta.isGenericLabel ? l.label : "") ||
              (senderLabel ? "" : `Message ${i + 1}`);
            return (
              <li key={l.source?.handle ? `${l.source.handle}-${i}` : i}>
                <button
                  type="button"
                  onClick={() => setOpen(l)}
                  {...hoverPrefetchProps(l.source?.handle ? `thr-src:${l.source.handle}` : null, () => prefetchSource?.(l.source?.handle))}
                  data-testid="thread-child-row"
                  className="flex w-full items-baseline gap-2 rounded-md px-2 py-1.5 text-left text-[12.5px] leading-[18px] hover:bg-hover cursor-pointer"
                >
                  {senderLabel && (
                    <span className="max-w-[140px] shrink-0 truncate font-medium text-fg">{senderLabel}</span>
                  )}
                  {senderLabel && snippetText && <span className="shrink-0 text-faint" aria-hidden>·</span>}
                  <span className="min-w-0 flex-1 truncate text-fg/80">{snippetText || `Message ${i + 1}`}</span>
                  <span className="shrink-0 pl-2 text-[11.5px] tabular-nums text-muted">
                    {meta.formattedTime ?? "Date unavailable"}
                  </span>
                </button>
              </li>
            );
          })}
        </ul>
      )}
      {open && <EvidenceDrawer source={open.source} open={!!open} onOpenChange={(o) => !o && setOpen(null)} />}
    </li>
  );
}

function linkedCount(n: number, countedAll: boolean): string {
  const words = n === 1 ? "1 linked document" : `${n} linked documents`;
  return countedAll ? words : `at least ${words}`;
}

/**
 * Messages and files that only mention the record (its number in their text) with no
 * second fact to confirm them: folded, each saying why, never the record's history. System
 * files are counted, never listed.
 */
export function PossiblyRelated({ items, leftOut, olderUnchecked = false, label = "" }: { items: LinkedItem[]; leftOut: number; olderUnchecked?: boolean; label?: string }) {
  return (
    <section data-testid="possibly-related">
      {olderUnchecked && (
        <p className="mb-2 text-[12px] leading-4 text-muted" data-testid="older-unchecked">
          None of the newest linked messages and files is confirmed as this record&apos;s; older ones were not checked here.{" "}
          <Link prefetch={false} href={`/ask?q=${encodeURIComponent(`Find the mail and files about ${label}, oldest included`)}`} className="text-fg underline decoration-border-strong underline-offset-2 hover:decoration-fg">
            Show older
          </Link>
        </p>
      )}
      {items.length > 0 && (
        <details className="group">
          <summary className="cursor-pointer list-none text-[13px] font-medium text-fg">
            <span className="mr-1.5 inline-block text-muted transition-transform group-open:rotate-90" aria-hidden>
              ›
            </span>
            Possibly related, unconfirmed ({items.length})
          </summary>
          <p className="mt-1 text-[12px] leading-4 text-muted">They mention this record, but nothing else ties them to it: not its history.</p>
          <ul className="mt-2 space-y-2" data-testid="possibly-related-rows">
            {items.map((it, i) => (
              <li key={`${it.source.handle}-${i}`} className="text-[13px] leading-5">
                <span className="block truncate">{it.label}</span>
                <span className="block text-[12px] leading-4 text-muted">
                  {[SYSTEM_LABEL[it.source.system] ?? it.source.system, it.at ? formatDate(it.at, { short: true }) : null, it.basis].filter(Boolean).join(" · ")}
                </span>
              </li>
            ))}
          </ul>
        </details>
      )}
      {leftOut > 0 && (
        <p className="mt-1 text-[12px] text-muted" data-testid="system-files-left-out">
          {leftOut === 1 ? "1 other file mentions it (a log or program file, hidden)" : `${leftOut} other files mention it (logs and program files, hidden)`}
        </p>
      )}
    </section>
  );
}

function Linked({
  items,
  withheld = 0,
  unavailable = 0,
  countedAll = true,
  title = "Conversations (Mail & Teams)",
}: {
  items: LinkedItem[];
  withheld?: number;
  unavailable?: number;
  countedAll?: boolean;
  title?: string;
}) {
  const [all, setAll] = useState(false);
  const threads = groupLinked(items);
  if (threads.length === 0 && withheld === 0 && unavailable === 0) return null;
  const shown = all ? threads : threads.slice(0, 8);
  return (
    <section data-testid="linked">
      <SectionTitle
        aside={
          threads.length > 8 ? (
            <MoreButton onClick={() => setAll((v) => !v)} expanded={all}>
              {all ? "Fewer" : `All ${threads.length}`}
            </MoreButton>
          ) : threads.length > 0 ? (
            <span className="text-[12px] text-muted">{threads.reduce((n, t) => n + t.count, 0)}</span>
          ) : undefined
        }
      >
        {title}
      </SectionTitle>
      <ul className="-mx-3 grid gap-x-4 2xl:grid-cols-2">
        {shown.map((t) => (
          <ThreadRow key={`${t.kind}-${t.subject}`} t={t} />
        ))}
      </ul>
      {withheld > 0 && (
        <p className="mt-1 text-[12px] text-muted" data-testid="linked-withheld">
          Not listed: {linkedCount(withheld, countedAll)} you can&apos;t open.
        </p>
      )}
      {unavailable > 0 && (
        <p className="mt-1 text-[12px] text-muted" data-testid="linked-unavailable">
          Not listed: {linkedCount(unavailable, countedAll)} not available yet.
        </p>
      )}
    </section>
  );
}

function readableEmailName(raw: string): string {
  const s = raw.trim();
  if (!s.includes("@")) return s;
  const local = s.split("@")[0].replace(/[._-]+/g, " ").trim();
  if (!local) return s;
  return local
    .split(/\s+/)
    .map((w) => (w ? w[0].toUpperCase() + w.slice(1) : ""))
    .join(" ");
}

function People({ people }: { people: Person[] }) {
  if (people.length === 0) return null;
  return (
    <section data-testid="people">
      <SectionTitle>People</SectionTitle>
      <ul className="space-y-2.5">
        {people.map((p, i) => {
          const display = readableEmailName(p.name);
          const isEmail = p.name.includes("@");
          const initials = display
            .split(/\s+/)
            .filter(Boolean)
            .slice(0, 2)
            .map((w) => w[0]?.toUpperCase() ?? "")
            .join("") || "?";
          return (
            <li key={i} className="flex items-center gap-2.5">
              <span
                aria-hidden
                className="inline-flex size-7 shrink-0 items-center justify-center rounded-[8px] border border-border bg-surface text-[11px] font-semibold text-muted"
              >
                {initials}
              </span>
              <span className="min-w-0">
                <span className="block truncate text-[13px] leading-[18px] font-medium" title={isEmail ? p.name : undefined}>
                  {display}
                </span>
                <span className="block truncate text-[12px] leading-4 text-muted">
                  {[p.role, p.organisation].filter(Boolean).join(" · ")}
                </span>
              </span>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

/** What a person corresponds about most, counted over the messages this reader may read,
 *  and the threads waiting on their reply. Counts only: never a message's text. */
function KnowsCard({ k }: { k: PersonKnows | null }) {
  if (!k) return null;
  const groups: [string, KnownRecord[]][] = [["Customers", k.customers ?? []], ["Suppliers", k.suppliers ?? []], ["Items", k.items ?? []]];
  return (
    <section data-testid="knows">
      <SectionTitle>Works on</SectionTitle>
      <p className="text-[13px] leading-[18px] text-muted">
        {k.messages} message{k.messages === 1 ? "" : "s"} you can see
        {k.waiting_on_them != null ? ` · ${k.waiting_on_them} waiting on their reply` : ""}
        {k.complete ? "" : " · some could not be counted"}
      </p>
      {groups.filter(([, rows]) => rows.length > 0).map(([title, rows]) => (
        <div key={title} className="mt-2">
          <span className="block text-[12px] leading-4 text-muted">{title}</span>
          <ul className="space-y-1">
            {rows.map((r) => {
              const rowHref = safeHref(r.url);
              return (
                <li key={r.object_id} className="flex justify-between gap-2 text-[13px] leading-[18px]">
                  {rowHref ? <a href={rowHref} className="min-w-0 truncate">{r.label}</a> : <span className="min-w-0 truncate">{r.label}</span>}
                  <span className="text-muted">{r.messages}</span>
                </li>
              );
            })}
          </ul>
        </div>
      ))}
    </section>
  );
}

/** A sheet's raw-material cost per kg from the last PO prices: what it covers, and every
 *  line left out and why (never filled in). */
function MaterialCostLine({ cost }: { cost: MaterialCost }) {
  const missing = cost.missing ?? [];
  return (
    <div className="mt-2 max-w-3xl text-[13px] leading-[18px]" data-testid="material-cost">
      {cost.per_kg ? (
        <p>
          Materials {cost.per_kg} {cost.currency ?? ""} per kg at the last PO prices
          {cost.complete ? "" : <span className="text-muted">{` · ${cost.priced_share}% of the formula priced`}</span>}
        </p>
      ) : (
        <p className="text-muted">Materials cost not worked out.</p>
      )}
      {missing.length > 0 && (
        <ul className="mt-0.5 text-[12px] leading-4 text-muted">
          {missing.map((m) => <li key={m}>{m}</li>)}
        </ul>
      )}
    </div>
  );
}

/** What a product is made of, read from its formula sheets as this reader may read them:
 *  each sheet's lines as the sheet states them, a part linked to the raw material its code
 *  names. Shares are the sheet's own text, never recomputed or filled in. */
function FormulaCard({ f }: { f: ProductFormula | null }) {
  if (!f || (f.sheets ?? []).length === 0) return null;
  const notes = [
    f.unresolved_parts ? `${f.unresolved_parts} part code${f.unresolved_parts === 1 ? "" : "s"} name no record` : "",
    f.withheld ? `${f.withheld} line${f.withheld === 1 ? "" : "s"} or sheet${f.withheld === 1 ? "" : "s"} you can't open` : "",
    f.complete ? "" : "not every sheet could be read",
  ].filter(Boolean);
  return (
    <section data-testid="formula">
      <SectionTitle>Formula</SectionTitle>
      {(f.sheets ?? []).map((sh) => {
        const priced = (sh.components ?? []).some((c) => c.last_price);
        const docHref = safeHref(sh.document.open_url);
        return (
        <div key={sh.document.object_id} className="mb-4">
          <p className="mb-1 text-[13px] leading-[18px]">
            {docHref ? <a href={docHref} className="hover:underline">{sh.formula_code ?? sh.document.label}</a> : <span>{sh.formula_code ?? sh.document.label}</span>}
            <span className="text-muted">
              {sh.formula_code ? ` · ${sh.document.label}` : ""}
              {sh.dated ? ` · ${sh.dated}` : ""}
              {sh.status === "partial" ? ` · ${sh.missing_lines || "some"} line${sh.missing_lines === 1 ? "" : "s"} unreadable` : ""}
              {sh.basis === "name" ? " · matched by name, no code on the sheet" : ""}
            </span>
          </p>
          <table className="w-full max-w-3xl text-[13px]">
            <thead>
              <tr className="border-b border-border text-left text-[12px] text-muted">
                <th className="py-1.5 pr-3 font-normal">Part</th>
                <th className="py-1.5 pr-3 font-normal">Material</th>
                <th className="py-1.5 pr-3 text-right font-normal">Share %</th>
                <th className="py-1.5 pr-3 text-right font-normal">Qty</th>
                {priced && <th className="py-1.5 text-right font-normal">Last PO price</th>}
              </tr>
            </thead>
            <tbody>
              {(sh.components ?? []).map((c, i) => {
                const itemHref = safeHref(c.item?.open_url);
                const poHref = safeHref(c.last_price?.po?.open_url);
                return (
                <tr key={`${c.part}-${i}`} className="border-b border-border align-top">
                  <td className="py-1.5 pr-3 num whitespace-nowrap">{itemHref ? <a href={itemHref} className="hover:underline">{c.part}</a> : c.part}</td>
                  <td className="py-1.5 pr-3">
                    {c.description}
                    {c.check ? <span className="block text-[12px] text-risk">{c.check}</span> : null}
                  </td>
                  <td className="py-1.5 pr-3 text-right num">{c.share_percent ?? ""}</td>
                  <td className="py-1.5 pr-3 text-right num whitespace-nowrap">{c.quantity ? `${c.quantity}${c.unit ? ` ${c.unit}` : ""}` : ""}</td>
                  {priced && (
                    <td className="py-1.5 text-right num whitespace-nowrap">
                      {c.last_price ? (
                        poHref ? (
                          <a href={poHref} className="hover:underline" title={[c.last_price.po?.label, c.last_price.dated].filter(Boolean).join(", ")}>
                            {c.last_price.price} {c.last_price.currency ?? ""}{c.last_price.uom ? ` / ${c.last_price.uom}` : ""}
                          </a>
                        ) : (
                          <span title={[c.last_price.po?.label, c.last_price.dated].filter(Boolean).join(", ")}>
                            {c.last_price.price} {c.last_price.currency ?? ""}{c.last_price.uom ? ` / ${c.last_price.uom}` : ""}
                          </span>
                        )
                      ) : ""}
                    </td>
                  )}
                </tr>
                );
              })}
            </tbody>
            {sh.share_total ? (
              <tfoot>
                <tr className="text-muted">
                  <td className="py-1.5 pr-3" colSpan={2}>Total</td>
                  <td className="py-1.5 pr-3 text-right num">{sh.share_total}</td>
                  <td />
                  {priced && <td />}
                </tr>
              </tfoot>
            ) : null}
          </table>
          {sh.material_cost && <MaterialCostLine cost={sh.material_cost} />}
        </div>
        );
      })}
      {notes.length > 0 && <p className="text-[12px] leading-4 text-muted">{notes.join(" · ")}</p>}
      {!f.portal_lines_served && <p className="text-[12px] leading-4 text-muted">From the formula sheets; the Portal&apos;s formula lines aren&apos;t read yet.</p>}
    </section>
  );
}

function RelatedGroup({ g }: { g: ReturnType<typeof groupRelated>[number] }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="min-w-0">
      <p className="mb-0.5 text-[12px] text-muted">
        {plainLinkedHeading(g.label)}
        {g.items.reduce((n, x) => n + x.times, 0) + g.unnamed > 1 && <>{" "}<span className="ml-1 tabular-nums text-faint">{g.items.reduce((n, x) => n + x.times, 0) + g.unnamed}</span></>}
      </p>
      <ul className="min-w-0 space-y-0.5">
        {g.items.slice(0, open ? undefined : 6).map((r) => (
          <li key={r.object_id} className="min-w-0">
            <LinkRow href={refHref(r)} aside={r.times > 1 ? <span className="text-[12px] text-muted">×{r.times}</span> : undefined}>
              {cleanLineLabel(recordLabel(r.type, readable(r.label)))}
            </LinkRow>
          </li>
        ))}
        {g.items.length > 6 && (
          <li className="px-2">
            <ShowMore hidden={g.items.length - 6} open={open} onToggle={() => setOpen((v) => !v)} />
          </li>
        )}
      </ul>
    </div>
  );
}

function RelatedCard({ refs }: { refs: ObjectRef[] }) {
  // a group of rows named only by their type ("PO line", "Receipt") says nothing: left out
  const groups = groupRelated(refs).filter((g) => g.items.length > 0);
  if (groups.length === 0) return null;
  const primary = groups.filter((g) => !isAccountingLinkGroup({ type: g.type }, g.label));
  const accounting = groups.filter((g) => isAccountingLinkGroup({ type: g.type }, g.label));
  return (
    <section data-testid="related">
      <SectionTitle>Linked</SectionTitle>
      <div className="space-y-3">
        {primary.map((g) => (
          <RelatedGroup key={g.type} g={g} />
        ))}
        {accounting.length > 0 && (
          <details className="rounded-md border border-border bg-surface/40 px-3 py-2" data-testid="accounting-records">
            <summary className="cursor-pointer select-none text-[12px] font-medium text-muted hover:text-fg">
              Accounting records{" "}
              <span className="ml-1 tabular-nums text-faint">{accounting.length}</span>
            </summary>
            <div className="mt-2.5 space-y-3 border-t border-border pt-2.5">
              {accounting.map((g) => (
                <RelatedGroup key={g.type} g={g} />
              ))}
            </div>
          </details>
        )}
      </div>
    </section>
  );
}

type LinkSection = { group: LinkGroup; heading: string; records: (LinkRef & { times?: number })[] };

/** "Suggested" beside a link read from a reference (a mail naming the order), not a key. */
function TierNote({ tier, possible }: { tier?: string | null; possible?: boolean }) {
  if (tier === "contradicted") return <span className="text-[12px] text-muted">Disputed link</span>;
  // a suggested link is one only a lead or disputed link reaches (``possible``); a corroborated
  // one is counted with the confirmed ones and says nothing (owner walk 11-17 C6)
  if (!possible) return null;
  return <span className="text-[12px] text-muted">Suggested link</span>;
}

/** One link group's records, each opening its page, with the mail, documents and rows its link was read from. */
function LinkGroupRows({ s: section, max, evidence, suggested = true }: { s: LinkSection; max: number; evidence: boolean; suggested?: boolean }) {
  const [open, setOpen] = useState(false);
  // suggested links folded away: only the confirmed records, and no count of the others
  const s = suggested ? section : { ...section, records: section.records.filter((r) => !r.possible), group: { ...section.group, possible: 0 } };
  // solid records are counted; possibly related ones (lead links) are said apart, never counted;
  // what is loaded opens in place, what the page never loaded is said as a count of its own
  const shown = open ? s.records : s.records.slice(0, max);
  const solidShown = shown.filter((r) => !r.possible).reduce((n, r) => n + (r.times ?? 1), 0);
  const count = Math.max(s.group.count ?? 0, s.records.filter((r) => !r.possible).reduce((n, r) => n + (r.times ?? 1), 0));
  const moreSolid = count - solidShown;
  const morePossible = Math.max(0, (s.group.possible ?? 0) - shown.filter((r) => r.possible).reduce((n, r) => n + (r.times ?? 1), 0));
  // loaded but folded: the Show control opens these, so the "not listed" counts leave them out
  const folded = s.records.slice(shown.length);
  const unopened = folded.filter((r) => !r.possible).reduce((n, r) => n + (r.times ?? 1), 0);
  const unopenedPossible = folded.filter((r) => r.possible).reduce((n, r) => n + (r.times ?? 1), 0);
  return (
    <div className="min-w-0" data-testid={`link-group-${s.group.link_type}`}>
      <p className="mb-0.5 text-[12px] text-muted">
        {plainLinkedHeading(s.heading)}
        {count > 1 && <>{" "}<span className="ml-1 num text-faint">{count}</span></>}
      </p>
      <ul className="min-w-0 space-y-0.5">
        {shown.map((r) => (
          <li key={r.object_id} className="min-w-0">
            <LinkRow href={refHref(r)} aside={(r.times ?? 1) > 1 ? <span className="text-[12px] text-muted">×{r.times}</span> : <TierNote tier={r.tier} possible={r.possible} />}>
              {cleanLineLabel(recordLabel(r.type, readable(r.label)))}
            </LinkRow>
            {evidence && (r.evidence ?? []).length > 0 && (
              <div className="mb-1 flex flex-wrap items-center gap-1.5 px-2 text-[12px] text-muted" data-testid="link-evidence">
                <span>From</span>
                <SourceChips sources={r.evidence} max={3} />
              </div>
            )}
          </li>
        ))}
        {s.records.length > max && (
          <li className="px-2">
            <ShowMore hidden={s.records.length - max} open={open} onToggle={() => setOpen((v) => !v)} />
          </li>
        )}
        {moreSolid - unopened > 0 && <li className="px-2 text-[12px] text-muted">{plural(moreSolid - unopened, "other record")} not listed here</li>}
        {morePossible - unopenedPossible > 0 && <li className="px-2 text-[12px] text-muted">{plural(morePossible - unopenedPossible, "possibly related record")} not listed here</li>}
      </ul>
    </div>
  );
}

/** The record's shipments and invoices: every link kind that reaches one, its evidence beside each. */
function FulfilmentCard({ sections }: { sections: LinkSection[] }) {
  if (sections.length === 0) return null;
  return (
    <section data-testid="fulfilment">
      <SectionTitle>Shipments and invoices</SectionTitle>
      <div className="grid gap-x-8 gap-y-4 sm:grid-cols-2">
        {sections.map((s) => (
          <LinkGroupRows key={`${s.group.link_type}-${s.group.direction}`} s={s} max={8} evidence />
        ))}
      </div>
    </section>
  );
}

/** How many records a confirmed link reaches in a group. */
const confirmedIn = (s: LinkSection) => Math.max(s.group.count ?? 0, s.records.filter((r) => !r.possible).length);

/** Everything else one hop away that a confirmed link reaches, grouped by link kind. Suggested
 * ones (a lead or disputed link only: 102 on PO4344, mostly mail naming the number) are not
 * listed here: "Explore what this links to" reaches them. */
function LinkGroupsCard({ sections }: { sections: LinkSection[] }) {
  if (sections.length === 0) return null;
  const shown = sections.filter((s) => confirmedIn(s) > 0);
  if (shown.length === 0) return null;
  const primary = shown.filter((s) => !isAccountingLinkGroup(s.group, s.heading));
  const accounting = shown.filter((s) => isAccountingLinkGroup(s.group, s.heading));
  return (
    <section data-testid="related">
      <SectionTitle>Linked</SectionTitle>
      <div className="space-y-3">
        {primary.map((s) => (
          <LinkGroupRows key={`${s.group.link_type}-${s.group.direction}`} s={s} max={6} evidence={false} suggested={false} />
        ))}
        {accounting.length > 0 && (
          <details className="rounded-md border border-border bg-surface/40 px-3 py-2" data-testid="accounting-records">
            <summary className="cursor-pointer select-none text-[12px] font-medium text-muted hover:text-fg">
              Accounting records{" "}
              <span className="ml-1 tabular-nums text-faint">{accounting.length}</span>
            </summary>
            <div className="mt-2.5 space-y-3 border-t border-border pt-2.5">
              {accounting.map((s) => (
                <LinkGroupRows key={`${s.group.link_type}-${s.group.direction}`} s={s} max={6} evidence={false} suggested={false} />
              ))}
            </div>
          </details>
        )}
      </div>
    </section>
  );
}

/** A value in the details, opening the record it is read from. */
function SourcedValue({ source, children }: { source?: Source; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  if (!source?.handle) return <>{children}</>;
  return (
    <>
      <button type="button" onClick={() => setOpen(true)} className="max-w-full min-w-0 cursor-pointer text-left break-words [overflow-wrap:anywhere] hover:underline decoration-border-strong underline-offset-2" title={`From ${source.label}`}>
        {children}
      </button>
      {open && <EvidenceDrawer source={source} open={open} onOpenChange={setOpen} />}
    </>
  );
}

function MessagePeople({ label, people, fold = 3 }: { label: string; people: string[]; fold?: number }) {
  const [expanded, setExpanded] = useState(false);
  if (people.length === 0) return null;
  const shown = expanded || people.length <= fold ? people : people.slice(0, fold);
  return (
    <div className="grid grid-cols-[64px_minmax(0,1fr)] items-start gap-2">
      <dt className="text-[12px] leading-5 text-muted">{label}</dt>
      <dd className="min-w-0 break-words [overflow-wrap:anywhere] text-fg/90">
        {shown.join(", ")}
        {people.length > fold && (
          <button
            type="button"
            onClick={() => setExpanded((v) => !v)}
            aria-expanded={expanded}
            className="ml-1.5 text-[12px] font-medium text-muted underline decoration-border-strong underline-offset-2 hover:text-fg cursor-pointer"
          >
            {expanded ? "fewer" : `+${people.length - fold} more`}
          </button>
        )}
      </dd>
    </div>
  );
}

/** Executive message reader card for Email, MailMessage, and Message records. */
function MessageRecordCard({ msg }: { msg: MessageRecordView }) {
  return (
    <section className="rounded-xl border border-border/80 bg-surface/40 p-5" data-testid="message-record-card">
      <div className="flex flex-wrap items-center justify-between gap-2 pb-3">
        <span className="inline-flex items-center gap-1.5 text-[12px] font-medium text-muted">
          <Mail className="size-3.5" strokeWidth={2} aria-hidden />
          {msg.kind === "email" ? "Email" : "Teams"}
        </span>
        {msg.when && <span className="text-[12px] tabular-nums text-muted">{msg.when}</span>}
      </div>
      <dl className="space-y-1.5 border-t border-border/60 pt-3 text-[13px] leading-5">
        {msg.sender && (
          <div className="grid grid-cols-[64px_minmax(0,1fr)] items-start gap-2">
            <dt className="text-[12px] leading-5 text-muted">From</dt>
            <dd className="min-w-0 font-medium break-words [overflow-wrap:anywhere] text-fg">{msg.sender}</dd>
          </div>
        )}
        <MessagePeople label="To" people={msg.to} fold={3} />
        <MessagePeople label="Cc" people={msg.cc} fold={2} />
        <MessagePeople label="Bcc" people={msg.bcc} fold={2} />
        {msg.subject && (
          <div className="grid grid-cols-[64px_minmax(0,1fr)] items-start gap-2">
            <dt className="text-[12px] leading-5 text-muted">Subject</dt>
            <dd className="min-w-0 font-medium break-words [overflow-wrap:anywhere] text-fg">{msg.subject}</dd>
          </div>
        )}
      </dl>
      <div className="mt-4 border-t border-border/60 pt-4 space-y-3">
        {msg.body ? (
          <CleanMessageBody
            text={msg.body}
            isEmail={msg.kind === "email"}
            isTeams={msg.kind !== "email"}
          />
        ) : (
          <p className="text-[13px] text-muted">No message preview on record.</p>
        )}
      </div>
    </section>
  );
}

function LandedCostCard({ lc }: { lc: LandedCost }) {
  const lines = lc.lines ?? [];
  return (
    <section data-testid="landed-cost">
      <SectionTitle aside={<StatusBadge status={lc.status === "computed" ? "ok" : "risk"} label={lc.status === "computed" ? "Complete" : "Partial"} />}>Landed cost</SectionTitle>
      <dl className="max-w-xl text-[13px]">
        {lines.map((l, i) => (
          <div key={i} className="flex h-9 items-center justify-between gap-3 border-b border-border">
            <dt className="min-w-0 truncate text-muted">{l.label}</dt>
            <dd className="shrink-0 num">{money(l.amount)}</dd>
          </div>
        ))}
        {lc.total ? (
          <div className="flex h-10 items-center justify-between gap-3 font-semibold">
            <dt>Total</dt>
            <dd className="num">{money(lc.total)}</dd>
          </div>
        ) : (
          <p className="flex items-start gap-2.5 pt-2.5 leading-5">
            <OpenRing size={14} tone="neutral" className="mt-[3px]" />
            <span>Landed cost isn&apos;t known yet{(lc.missing ?? []).length ? `: ${lc.missing!.join("; ")}` : "."}</span>
          </p>
        )}
        {lc.per_unit && (
          <div className="flex items-center justify-between gap-3 text-muted">
            <dt>Per unit</dt>
            <dd className="num">{money(lc.per_unit)}</dd>
          </div>
        )}
      </dl>
    </section>
  );
}

/** Conflicts said in the header with their shape; opened, one plain row each. */
function ConflictsToggle({ conflicts, open, onToggle }: { conflicts: Conflict[]; open: boolean; onToggle: () => void }) {
  if (conflicts.length === 0) return null;
  return (
    <button type="button" onClick={onToggle} aria-expanded={open} className="inline-flex items-center gap-1.5 rounded-md hover:underline cursor-pointer" data-testid="conflicts-badge">
      <StatusGlyph status="suspect" size={14} />
      {plural(conflicts.length, "data conflict")}
      <ChevronDown className={cn("size-3.5 text-muted transition-transform", open && "rotate-180")} aria-hidden />
    </button>
  );
}

function ConflictRows({ conflicts }: { conflicts: Conflict[] }) {
  return (
    <ul className="space-y-2 rounded-md border border-border bg-surface/60 px-3.5 py-2.5 text-[13px] leading-5" data-testid="conflict-rows">
      {conflicts.map((c, i) => (
        <li key={i} className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <StatusGlyph status="suspect" size={13} />
          <span>{conflictSentence(c)}</span>
          <SourceChips sources={c.values.map((v) => v.source)} />
          {c.values.some((v) => v.trusted) && <span className="text-[12px] text-muted">Using the {c.values.find((v) => v.trusted)!.source.system === "BC" ? "Business Central" : "AR"} value.</span>}
        </li>
      ))}
    </ul>
  );
}

/**
 * The next step: the instruction as one line that names who, the drafted message as a mail sheet
 * with the card's actions when the proactive engine drafted one, else who to ask and their last
 * message. The record's own drafts sit under it, to edit and open in Outlook.
 */
function NextStep({
  obj,
  head,
  card,
  cardState,
  onDone,
  pending,
}: {
  obj: ObjectPage;
  head: RecordHead;
  card: ProactiveSuggestion | null;
  cardState?: ActionResult | null;
  onDone: (r: ActionResult) => void;
  pending: boolean;
}) {
  const [formOpen, setFormOpen] = useState(false);
  const next = trailNextAction(obj.trail);
  const proposals = obj.proposals ?? [];
  const contact = next?.contact?.replace(/\s*<[^>]+>/, "") ?? null;
  const who = card?.draft?.to.name ?? contact ?? head.counterpart?.label ?? null;
  const rule = card?.action?.rule ?? next?.rule;
  const text = card?.action?.text ?? next?.text;
  if (!text && !card?.draft && proposals.length === 0) return pending ? <Bars n={2} className="max-w-md" /> : null;
  const action = text ? stepWords(rule, text, head.counterpart?.label ?? who) : null;
  const drafts = <ProposalCards proposals={proposals} />;
  return (
    <section id="chase" className="scroll-mt-20" aria-label="Next step" data-testid="who-to-chase">
      <SectionTitle>Next step</SectionTitle>
      {action && <p className="max-w-[72ch] text-[16px] leading-[22px] font-medium tracking-[-0.01em]">{action}</p>}
      {!card?.draft && next && (
        <p className="mt-2 flex flex-wrap items-center gap-x-5 gap-y-1 text-[13px] leading-5">
          {who && (
            <span className="inline-flex items-center gap-1.5">
              {contact ? null : <OpenRing size={13} />}
              {contact ?? <span className="text-muted">No contact on record for {who}</span>}
            </span>
          )}
          {next.contact_source ? (
            <span className="min-w-0 max-w-full text-muted">
              <SourceLine source={next.contact_source} prefix="Last message from" />
            </span>
          ) : (
            who && <span className="text-muted">No message from {who} on record</span>
          )}
        </p>
      )}
      {card?.draft && (
        <div className="mt-4">
          <DraftSheet draft={card.draft} who={who} />
          <SuggestionActions card={card} state={cardState} onDone={onDone} />
        </div>
      )}
      <div className="mt-4"><WritePanel match={[obj.object_id ?? "", card?.id ?? ""]} /></div>
      {proposals.length > 0 &&
        (card?.draft ? (
          <div className="mt-4">
            <button type="button" onClick={() => setFormOpen((v) => !v)} aria-expanded={formOpen} className="inline-flex items-center gap-1 text-[12px] font-medium text-muted hover:text-fg cursor-pointer">
              Edit and open in Outlook
              <ChevronDown className={cn("size-3.5 transition-transform", formOpen && "rotate-180")} aria-hidden />
            </button>
            <div className={cn("mt-3", !formOpen && "hidden")}>{drafts}</div>
          </div>
        ) : (
          <div className={cn(action && "mt-4")}>{drafts}</div>
        ))}
    </section>
  );
}

/** An assembly's production steps on one line: done steps closed with a tick, missing ones left open. */
function AoSteps({ obj }: { obj: ObjectPage }) {
  const steps = productionSteps(obj);
  if (steps.length === 0) return null;
  return (
    <section data-testid="production-steps">
      <SectionTitle>Production steps</SectionTitle>
      <ol className="flex flex-col gap-3 sm:flex-row sm:flex-wrap sm:gap-0">
        {steps.map((s, i) => (
          <li key={s.label} className="flex items-center gap-3 sm:min-w-[132px]">
            <span className="flex items-start gap-2.5">
              {s.done ? <DoneRing size={16} className="mt-px" /> : <OpenRing size={16} className="mt-px" />}
              <span>
                <span className="block text-[13px] leading-5 font-medium">{s.label}</span>
                <span className="block text-[12px] leading-4 tabular-nums text-muted">{s.done ? (s.at ? formatDate(s.at, { short: true }) : "Done") : "Not on record"}</span>
              </span>
            </span>
            {i < steps.length - 1 && <span className="hidden h-px w-6 bg-border-strong sm:block" aria-hidden />}
          </li>
        ))}
      </ol>
    </section>
  );
}

/** The margin and its why: an order's own margin, verdict and why first (its line breakdown
 * below), or why it has none ("No valid cost in BC"); a customer's profitability; a customer
 * whose figures come from Sage says they are before credit notes, with no margin. */
/** Same-named Business Central customers no identity link joins: never added together,
 * each its own page (where its own margin shows). */
function MarginChoices({ choices }: { choices: ObjectRef[] }) {
  return (
    <div data-testid="margin-choices" className="space-y-2">
      <p className="text-[13px] leading-5">
        {choices.length} customers in Business Central have this exact name and nothing links them as one customer, so their margins are not added together. Pick one to see its margin:
      </p>
      <ul className="space-y-1">
        {choices.map((c) => (
          <li key={c.object_id}>
            <Link prefetch={false} className="text-[13px] underline underline-offset-2" href={safeHref(c.open_url) ?? objectHref(c.type, c.object_id)}>{c.label}</Link>
          </li>
        ))}
      </ul>
    </div>
  );
}

function MarginCard({ p, order, objectId, revenue, choices = [] }: { p: Profitability | null | undefined; order: boolean; objectId: string; revenue: CustomerAmount[]; choices?: ObjectRef[] }) {
  const own = order && p?.breakdown && p.breakdown.order.object_id === objectId ? p.breakdown : null;
  const ownRow = order && !own ? (p?.orders ?? []).find((o) => o.order.object_id === objectId && !o.margin) : undefined;
  if (!p && choices.length > 0) {
    return (
      <section data-testid="margin">
        <SectionTitle>{order ? "Margin" : "Profitability"}</SectionTitle>
        <MarginChoices choices={choices} />
      </section>
    );
  }
  if (!p && !revenue.some((r) => r.system === "Sage")) return null;
  return (
    <section data-testid="margin">
      <SectionTitle aside={p && <span className="text-[12px] text-muted">{p.margin_basis ?? "on item cost only"}</span>}>{order ? "Margin" : "Profitability"}</SectionTitle>
      <div className="space-y-6">
        {!p ? (
          <SageMargin amounts={revenue} />
        ) : own ? (
          <>
            <MarginHeadline b={own} />
            <CostBreakdown breakdown={own} />
            <p className="text-[12px] leading-4 text-muted">
              *Margins are {p.margin_basis ?? "on item cost only"}. {p.margin_note}
            </p>
          </>
        ) : ownRow ? (
          <NoMargin order={ownRow} />
        ) : (
          <ProfitabilityView p={p} />
        )}
      </div>
    </section>
  );
}

/** The record types whose page reads a formula section (the API's FORMULA_TYPES). */
const FORMULA_TYPES: readonly string[] = ["Product", "FgItem"];

const MESSAGE_RECORD_RE = /^(?:Email|MailMessage|EmailMessage)$/i;

const SECTION_WORDS: Record<SectionName, string> = { late: "late lines", people: "people", landed_cost: "landed cost", trail: "evidence", margin: "margin", knows: "what they work on", documents: "sheets and mail", formula: "formula" };

/** "lateness, people and how we know": the sections named in reading order. */
export function sectionWords(names: ReadonlySet<SectionName>, recordType?: string): string {
  const isMessage = Boolean(recordType && MESSAGE_RECORD_RE.test(recordType));
  const words = PAGE_SECTIONS.filter((n) => names.has(n) && !(isMessage && n === "late")).map((n) => SECTION_WORDS[n]);
  return words.length < 2 ? (words[0] ?? "") : `${words.slice(0, -1).join(", ")} and ${words[words.length - 1]}`;
}

/**
 * A section while it is read (its own call after the quick first read): a few quiet bars in
 * its place, named for screen readers, until it lands.
 */
function SectionSkeleton({ name, title, lines = 0 }: { name: SectionName; title: string; lines?: number }) {
  return (
    <div data-testid={`section-loading-${name}`}>
      <p className="sr-only">Checking {title.toLowerCase()}</p>
      {lines > 0 && (
        <>
          <SectionTitle>{title}</SectionTitle>
          <Bars n={lines} className="max-w-lg" />
        </>
      )}
    </div>
  );
}

/**
 * A part of the page the record's walk reads (its status, timeline, links, orders and
 * documents) while only the core read is in: quiet bars in its place, never "none".
 */
function WalkSkeleton({ part, title, lines }: { part: string; title: string; lines: number }) {
  return (
    <div data-testid={`walk-loading-${part}`}>
      <p className="sr-only">Reading {title.toLowerCase()}</p>
      <SectionTitle>{title}</SectionTitle>
      <Bars n={lines} className="max-w-lg" />
    </div>
  );
}

/** Every source the record's facts cite, once each. */
/** The system a record's facts come from, in words ("Sage"), else "the source". */
function sourceNameOf(sources: Source[]): string {
  const systems = [...new Set(sources.map((s) => s.system).filter(Boolean))];
  return systems.length === 1 ? String(systems[0]) : "the source";
}

/** Strip redundant double-prefixes like "SO OR1000154542" -> "OR1000154542" or "PO PO100597" -> "PO100597". */
export function cleanOrderTitle(raw: string): string {
  return raw
    .trim()
    .replace(/^SO\s+(?=(?:OR|SO)[- ]?\d)/i, "")
    .replace(/^PO\s+(?=PO[- ]?\d)/i, "");
}

/** Deduplicate repeated "Line N: Line N · ..." prefixes on order line facts and link labels. */
function cleanLineLabel(label: string, value?: string): string {
  if (value !== undefined) {
    const m = /^(Line\s+\d+)$/i.exec(label.trim());
    if (m) {
      const stripped = value.trim().replace(new RegExp(`^${m[1]}\\s*[:·\\-]?\\s*`, "i"), "").trim();
      return stripped || value;
    }
    return value;
  }
  return label.replace(/^(Line\s+\d+)\s*[:·-]\s*\1(?:\s*[:·-]\s*|\s+)/i, "$1 · ");
}

/** Normalize a source handle by stripping trailing snapshot revision suffixes ("@abc123-456"). */
function baseSourceHandle(handle: string | null | undefined): string {
  if (!handle) return "";
  return handle.replace(/@[^@/]+$/, "").trim().toLowerCase();
}

function factSources(obj: ObjectPage, recordTitle?: string | null): Source[] {
  const seenHandle = new Set<string>();
  const seenDisplay = new Set<string>();
  const seenRendered = new Set<string>();
  const out: Source[] = [];
  for (const s of (obj.facts ?? []).flatMap((f) => f.sources ?? [])) {
    const sys = (s.system ?? "").toLowerCase();
    const normHandle = baseSourceHandle(s.handle);
    const normLabel = fixBrokenSingular(s.label ?? "").trim().toLowerCase();
    const displayKey = `${sys}\0${normLabel}`;
    const handleKey = normHandle ? `${sys}\0${normHandle}` : (s.open_url ?? displayKey);
    const rendered = sourceName(s.label ? { ...s, label: fixBrokenSingular(s.label) } : s, recordTitle).trim().toLowerCase();
    const renderedKey = `${sys}\0${rendered}`;
    if (seenHandle.has(handleKey) || (normLabel && seenDisplay.has(displayKey)) || (rendered && seenRendered.has(renderedKey))) continue;
    seenHandle.add(handleKey);
    if (normLabel) seenDisplay.add(displayKey);
    if (rendered) seenRendered.add(renderedKey);
    out.push(s);
  }
  return out;
}

/** The system a record's id names ("Customer:portal.sage_ar_customer:…" -> Sage 300,
 *  "Customer:bc.customers:…" -> Business Central, "Customer:portal.app_customer:…" -> Customer Portal). */
export function systemOfId(id: string): string | null {
  const binding = (id.split(":")[1] ?? "").toLowerCase();
  if (binding.startsWith("sage.") || binding.startsWith("gen.sage.") || binding.includes(".sage_")) return "Sage 300";
  if (binding.startsWith("bc.")) return SYSTEM_LABEL.BC;
  if (binding.startsWith("fm.") || binding.includes(".fm_")) return SYSTEM_LABEL.FileMaker;
  if (binding.startsWith("portal.")) return SYSTEM_LABEL.Portal;
  return null;
}

/** Human-readable record type label for breadcrumbs & badges (replaces raw ERP jargon like "AP open document"). */
export function resolveRecordTypeLabel(type: string, rawTypeLabel?: string | null, invoiceDoor = false): string {
  const cleaned = rawTypeLabel ? fixBrokenSingular(rawTypeLabel).trim() : "";
  if (
    invoiceDoor ||
    /^(?:SupplierInvoice|PurchaseInvoice|RelSageApOpenDocument)$/i.test(type) ||
    /^ap\s+open\s+document$/i.test(cleaned)
  ) {
    return "Supplier invoice";
  }
  return cleaned || typeLabel(type);
}

/** "3 other records in Business Central and Portal look like the same customer. Nothing in the records confirms they are one, so their figures are not combined; this page shows the Portal record." with a link to each one. Never merged here: only a confirmed link combines records. */
function SameName({ obj }: { obj: ObjectPage }) {
  const others = obj.customer?.same_name ?? [];
  if (others.length === 0) return null;
  const systems = [...new Set(others.map((r) => systemOfId(r.object_id)).filter(Boolean))];
  const own = systemOfId(obj.object_id);
  return (
    <p className="mt-1.5 max-w-[72ch] text-[12px] leading-4 text-muted" data-testid="same-name">
      {plural(others.length, "other record")}
      {systems.length ? ` in ${systems.join(" and ")}` : ""} look{others.length === 1 ? "s" : ""} like the same customer. Nothing in the records confirms they are one, so their figures are not combined
      {own ? `; this page shows the ${own} record` : ""}.{" "}
      {others.map((r, i) => (
        <span key={r.object_id}>
          {i > 0 ? " · " : ""}
          <Link prefetch={false} href={refHref(r)} className="text-fg underline decoration-border-strong underline-offset-2 hover:decoration-fg">
            {r.label}
          </Link>
        </span>
      ))}
    </p>
  );
}

/** A sales order's own figures, read from its facts: total, ordered, requested. */
function salesFigures(obj: ObjectPage) {
  const f = factMap(obj.facts);
  const get = (...keys: string[]) => keys.map((k) => f.get(k)?.value).find((v) => typeof v === "string" && v.trim());
  const currency = get("currency", "currency_code");
  const total = moneyText(get("total_amount_including_tax", "total_amount_excluding_tax", "total_amount", "amount_including_vat", "amount", "total"), currency);
  // a header holding no total (Sage zeroes it once invoiced): the value the API derived
  // from the order's invoices or lines, labelled as derived and cited by them
  const derived = f.get("order_value");
  const amount = derived ? /^(-?[\d,]+(?:\.\d+)?\s*[A-Z]{3})\b/.exec(derived.value)?.[1] : undefined;
  const from = derived && /from its invoices/.test(derived.value) ? "Value from invoices" : "Value from lines";
  // the header's total contradicted by the order's own lines (the API's fact says both figures)
  const disputed = (obj.facts ?? []).some((x) => x.text.startsWith("No order value is given:"));
  return {
    total: total ?? moneyText(amount, currency),
    totalLabel: disputed && total ? "Total (lines disagree)" : total || !amount ? "Total" : from,
    totalSource: total ? undefined : derived?.source,
    ordered: dayOf(get("order_date", "document_date")),
    needed: dayOf(get("requested_delivery_date", "promised_delivery_date", "shipment_date", "requested_date")),
  };
}

/** Where to go from a record that isn't there: search for it, or back to My work. */
export function MissingActions({ className }: { className?: string }) {
  const { search } = useW();
  return (
    <div className={cn("mt-4 flex flex-wrap gap-2", className)}>
      <button
        type="button"
        onClick={search}
        className="inline-flex h-8 items-center rounded-md bg-accent px-3 text-[13px] font-medium text-accent-fg transition-[opacity,transform] duration-150 ease-[cubic-bezier(0.2,0,0,1)] hover:opacity-90 active:scale-[0.98] cursor-pointer"
      >
        Search for it
      </button>
      <Link prefetch={false} href="/" className="inline-flex h-8 items-center rounded-md border border-border bg-bg px-3 text-[13px] font-medium text-fg transition-[background-color,border-color,transform] duration-150 ease-[cubic-bezier(0.2,0,0,1)] hover:border-border-strong hover:bg-hover active:scale-[0.98]">
        Open Home
      </Link>
    </div>
  );
}

/** A record that isn't there (or isn't the reader's to see): retrying never helps, so offer search and the way home. */
function RecordMissing({ type }: { type: string }) {
  return (
    <div className="max-w-2xl" role="status" data-testid="record-missing">
      <p className="text-row text-fg">This {typeLabel(type).toLowerCase()} isn&apos;t here, or you don&apos;t have access to it.</p>
      <p className="mt-1 text-meta text-muted">The link may be old, or the record may have a different number. Search for it by number or name.</p>
      <MissingActions />
    </div>
  );
}

/** The records a number names when it is no one record (numbers repeat across systems and
 * counterparties): each by its number and counterparty, as the server read them for this
 * reader. One alone opens at once. */
export function RecordChoices({ type, refText, page }: { type: string; refText: string; page: ObjectPage }) {
  const router = useRouter();
  const choices = page.choices ?? [];
  const only = choices.length === 1 ? safeHref(choices[0].open_url) : null;
  useEffect(() => {
    if (only) router.replace(only);
  }, [only, router]);
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <Toolbar heading={false} title={<Crumb type={type} />} />
      <div className="max-w-[880px] space-y-6 px-5 pt-6 pb-12 sm:px-8 sm:pt-7" data-testid="record-choices">
        <header>
          <h1 className="text-[24px] leading-[30px] font-semibold tracking-[-0.025em] break-words">
            {recordLabel(type, refText)}: {plural(choices.length, "record")}
          </h1>
          {page.summary && <p className="mt-1 text-[13px] leading-5 text-muted">{page.summary}</p>}
        </header>
        <ul className="-mx-3">
          {choices.map((c) => (
            <li key={c.object_id}>
              <Link prefetch={false} href={safeHref(c.open_url) ?? "/"} className="flex items-center gap-3 rounded-[3px] px-3 py-2.5 hover:bg-hover">
                <span className="min-w-0 flex-1 truncate text-[13px] leading-[18px] font-semibold">{c.label}</span>
                <ArrowUpRight className="size-3.5 shrink-0 text-faint" aria-hidden />
              </Link>
            </li>
          ))}
        </ul>
      </div>
    </div>
  );
}

/**
 * A record's page. `missing`: shown instead of the not-found notice when the record
 * resolves to nothing for this reader (a friendly URL's chooser).
 */
/**
 * A record's head over its business tables' page, when it is read: the total/value, status,
 * counterparty link and headline metrics come from the unified business row, not one copy's
 * own header fields (a Portal copy holding "Total cost 0.00" and "Pending" for an order whose
 * lines sum to 875.84). Without a door fact the record's own stand, as they are.
 */
export function withDoor(head: RecordHead, door: BizPage | null | undefined): RecordHead {
  if (!door) return head;
  if (door.kind === "purchase_order" || door.kind === "sales_order") {
    const total = door.facts.find((f) => (f.label.startsWith("Total") || f.label === "Value") && f.value.money);
    const totalText = !total ? door.facts.find((f) => (f.label.startsWith("Total") || f.label === "Value") && f.value.text) : undefined;
    const status = door.facts.find((f) => f.label === "Status" && f.value.text)?.value.text;
    const partyFact = door.facts.find((f) => (f.label === "Supplier" || f.label === "Customer") && f.value.text);
    const stats = total
      ? [{ label: total.label, value: money(total.value.money).replace(/\s+[A-Z]{3}$/, ""), caption: total.value.money!.currency }, ...head.stats.filter((s) => !s.label.startsWith("Total") && s.label !== "Value")]
      : totalText
        ? [{ label: totalText.label, value: "Not recorded" }, ...head.stats.filter((s) => !s.label.startsWith("Total") && s.label !== "Value")]
        : head.stats;
    const keyFacts = status ? head.keyFacts.map((k) => (k.label === "Status" ? { ...k, value: statusWord(status), source: undefined } : k)) : head.keyFacts;
    // the order's own identity (its number staff quote, ``record_identity``), never one copy's
    const title = cleanOrderTitle(door.title || "") || head.title;
    const counterpart =
      head.counterpart && ("object_id" in head.counterpart && head.counterpart.object_id)
        ? head.counterpart
        : partyFact?.value.text
          ? { label: partyFact.value.text, open_url: partyFact.value.href ?? undefined }
          : head.counterpart;
    return { ...head, title, askLabel: title, stats, keyFacts, counterpart };
  }
  if (door.kind === "supplier_invoice") {
    const supplier = door.facts.find((f) => f.label === "Supplier" && f.value.text);
    const amount = door.facts.find((f) => f.label === "Amount" && f.value.money);
    const owed = door.facts.find((f) => f.label === "Still owed" && f.value.money);
    const paid = door.facts.find((f) => f.label === "Paid" && f.value.text)?.value.text;
    const stats = [...head.stats.filter((s) => s.label !== "Amount" && s.label !== "Still owed")];
    if (owed?.value.money) stats.unshift({ label: "Still owed", value: money(owed.value.money).replace(/\s+[A-Z]{3}$/, ""), caption: owed.value.money.currency });
    if (amount?.value.money) stats.unshift({ label: "Amount", value: money(amount.value.money).replace(/\s+[A-Z]{3}$/, ""), caption: amount.value.money.currency });
    const badges = paid === "Yes" ? [{ status: "ok" as const, label: "Paid" }] : paid === "No" ? [{ status: "neutral" as const, label: "Open" }] : head.badges;
    const counterpart =
      head.counterpart && ("object_id" in head.counterpart && head.counterpart.object_id)
        ? head.counterpart
        : supplier?.value.text
          ? { label: supplier.value.text, open_url: supplier.value.href ?? undefined }
          : head.counterpart;
    return { ...head, title: door.title || head.title, counterpart, stats: stats.slice(0, 4), badges };
  }
  if (door.kind === "customer") {
    const codesText = door.facts.find((f) => /^codes?$/i.test(f.label) && f.value.text)?.value.text ?? "";
    const firstCode = /^([A-Za-z0-9_-]+)/.exec(codesText.trim())?.[1] ?? null;
    const currency = door.facts.find((f) => /^currency$/i.test(f.label) && f.value.text)?.value.text?.trim() ?? null;
    const tag = [firstCode, currency].filter(Boolean).join(" · ") || null;
    return { ...head, title: door.title || head.title, subline: head.subline ?? tag };
  }
  if (door.kind === "product") {
    // the business row speaks for the header: on hand in the unit its source states, the
    // unit cost as money per that unit, never one copy's raw fields (a BC card's "EACH" beside
    // the item's kg, a zero price)
    const onHand = door.facts.find((f) => f.label === "On hand" && f.value.number);
    const code = door.facts.find((f) => f.label === "Item code" && f.value.text)?.value.text;
    const cost = door.facts.find((f) => f.label === "Unit cost" && f.value.money);
    const stockUnit = /\s(\S+)$/.exec(onHand?.value.number ?? "")?.[1];
    const itemUnit = door.facts.find((f) => f.label === "Unit" && f.value.text)?.value.text;
    // the figure as its source states it, grouped ("23,987.6 EACH"); when that unit is not the
    // item's own, said once beside it (no conversion is on record)
    const onHandText = onHand?.value.number?.replace(/^-?\d+(?:\.\d+)?/, (n) => Number(n).toLocaleString("en-CA", { maximumFractionDigits: 6 }));
    const unitNote = onHand?.value.why && stockUnit && itemUnit ? `BC's unit; the item is in ${itemUnit}` : undefined;
    const stats: RecordHead["stats"] = [];
    if (onHandText) stats.push({ label: "On hand", value: onHandText, ...(unitNote ? { caption: unitNote } : {}) });
    if (cost?.value.money && Number(cost.value.money.amount) !== 0) {
      stats.push({ label: "Unit cost", value: `${cost.value.money.currency} ${Number(cost.value.money.amount).toLocaleString("en-CA", { maximumFractionDigits: 4 })}`, caption: stockUnit ? `per ${stockUnit}` : undefined });
    }
    const merged = door.facts.length ? stats : head.stats;
    return { ...head, subline: head.subline ?? code ?? null, stats: merged.slice(0, 4) };
  }
  if (door.kind === "batch") {
    const prod = door.facts.find((f) => f.label === "Product" && f.value.text);
    const lot = door.facts.find((f) => f.label === "Lot" && f.value.text)?.value.text;
    const prodNote = door.facts.find((f) => f.label === "Production" && f.value.text)?.value.text;
    const holdNote = door.facts.find((f) => f.label === "Hold" && f.value.text)?.value.text;
    const status = door.facts.find((f) => f.label === "Status" && f.value.text)?.value.text;
    const badges: Shown[] = prodNote
      ? [{ status: "neutral", label: status || "Not made yet" }]
      : holdNote && /QC holds/i.test(holdNote)
        ? [{ status: "risk", label: "On hold" }]
        : head.badges;
    const counterpart =
      head.counterpart && ("object_id" in head.counterpart && head.counterpart.object_id)
        ? head.counterpart
        : prod?.value.text
          ? { label: prod.value.text, open_url: prod.value.href ?? undefined }
          : head.counterpart;
    return { ...head, counterpart, subline: head.subline ?? (lot ? `Lot ${lot}` : null), badges };
  }
  return head;
}

const PRIMARY_SECTIONS = new Set<SectionName>(["late", "trail"]);
const ORDER_TRAIL_TYPES = new Set(["PurchaseOrder", "SalesOrder", "AssemblyOrder", "ManufacturingOrder"]);
const LATE_PRIMARY_TYPES = new Set(["PurchaseOrder"]);

/** True when a section response is terminal `not_run` (not queued / not precomputed for this record kind). */
export function isSectionTerminalNotRun(sec: ObjectSection | null | undefined): boolean {
  const nr = sec?.not_run;
  if (!nr) return false;
  return nr.status === "not_run" && nr.requested === false;
}

// Module-level ref-counted in-flight deduplication PLUS a 15-second bounded LRU response memo
// cache (max 64 entries, keyed by viewer + key) so concurrent mounts, StrictMode cycles, and
// sequential remounts within 15s reuse the resolved payload in 0ms (bypassed on explicit Retry).
type InFlight<T> = {
  promise: Promise<T>;
  ctl: AbortController;
  refs: number;
};

type MemoEntry<T> = {
  value: T;
  at: number;
};

const MEMO_TTL_MS = 15_000;
const MEMO_MAX_ENTRIES = 64;

const inFlightQuick = new Map<string, InFlight<ObjectPage>>();
const inFlightCore = new Map<string, InFlight<ObjectPage>>();
const inFlightSection = new Map<string, InFlight<ObjectSection>>();
const inFlightDoor = new Map<string, InFlight<BizPage>>();

const memoQuick = new Map<string, MemoEntry<ObjectPage>>();
const memoCore = new Map<string, MemoEntry<ObjectPage>>();
const memoSection = new Map<string, MemoEntry<ObjectSection>>();
const memoDoor = new Map<string, MemoEntry<BizPage>>();

let lastFetchRef: unknown = null;

function syncFetchEpoch(): void {
  const cur = typeof globalThis !== "undefined" ? globalThis.fetch : null;
  if (cur !== lastFetchRef) {
    lastFetchRef = cur;
    memoQuick.clear();
    memoCore.clear();
    memoSection.clear();
    memoDoor.clear();
  }
}

export function clearObjectViewCache(): void {
  memoQuick.clear();
  memoCore.clear();
  memoSection.clear();
  memoDoor.clear();
}

function viewerCachePrefix(): string {
  return viewingAs()?.key ?? "self";
}

function readMemo<T>(memo: Map<string, MemoEntry<T>>, key: string): T | undefined {
  syncFetchEpoch();
  const hit = memo.get(key);
  if (!hit) return undefined;
  if (Date.now() - hit.at > MEMO_TTL_MS) {
    memo.delete(key);
    return undefined;
  }
  // LRU bump: re-insert as newest
  memo.delete(key);
  memo.set(key, hit);
  return hit.value;
}

function writeMemo<T>(memo: Map<string, MemoEntry<T>>, key: string, value: T): void {
  syncFetchEpoch();
  if (memo.has(key)) memo.delete(key);
  memo.set(key, { value, at: Date.now() });
  while (memo.size > MEMO_MAX_ENTRIES) {
    const oldest = memo.keys().next().value;
    if (oldest === undefined) break;
    memo.delete(oldest);
  }
}

function subscribeInFlight<T>(
  map: Map<string, InFlight<T>>,
  memo: Map<string, MemoEntry<T>>,
  key: string,
  start: (signal: AbortSignal) => Promise<T>,
  bypass = false,
): { promise: Promise<T>; release: () => void } {
  const fullKey = `${viewerCachePrefix()}\0${key}`;
  if (!bypass) {
    const cached = readMemo(memo, fullKey);
    if (cached !== undefined) {
      return { promise: Promise.resolve(cached), release: () => {} };
    }
  }
  if (bypass) {
    const ctl = new AbortController();
    const p = start(ctl.signal).then((res) => {
      writeMemo(memo, fullKey, res);
      return res;
    });
    return { promise: p, release: () => ctl.abort() };
  }
  let entry = map.get(fullKey);
  if (!entry || entry.ctl.signal.aborted) {
    const ctl = new AbortController();
    const created: InFlight<T> = {
      ctl,
      refs: 0,
      promise: start(ctl.signal)
        .then((res) => {
          writeMemo(memo, fullKey, res);
          return res;
        })
        .finally(() => {
          if (map.get(fullKey) === created) map.delete(fullKey);
        }),
    };
    map.set(fullKey, created);
    entry = created;
  }
  entry.refs += 1;
  let released = false;
  const held = entry;
  return {
    promise: held.promise,
    release: () => {
      if (released) return;
      released = true;
      held.refs = Math.max(0, held.refs - 1);
      if (held.refs === 0) {
        queueMicrotask(() => {
          if (held.refs === 0) {
            if (map.get(fullKey) === held) map.delete(fullKey);
            held.ctl.abort();
          }
        });
      }
    },
  };
}

/** Cleans truncated FileMaker debug fragments ("FileMaker items:.. Rule", dangling "; FileMaker") and broken singulars in evidence text. */
function cleanEvidenceText(text: string): string {
  if (!text) return text;
  return fixBrokenSingular(
    text
      .replace(/\s*\(the FileMaker import seeds 0\)/gi, "")
      .replace(/[,;]\s*FileMaker items:[\s\S]*$/i, "")
      .replace(/\bFileMaker items:\.+\s*/gi, "")
      .replace(/;\s*FileMaker\b[^.]*$/i, "")
      .replace(/\.\s*\.\s*/g, ". ")
      .replace(/\s{2,}/g, " ")
      .trim(),
  );
}

function sanitizeTrail(trail: ObjectPage["trail"]): ObjectPage["trail"] {
  if (!trail) return trail;
  return {
    ...trail,
    steps: trail.steps
      ? trail.steps.map((s) => ({
          ...s,
          title: s.title ? cleanEvidenceText(s.title) : s.title,
          detail: s.detail ? cleanEvidenceText(s.detail) : s.detail,
        }))
      : trail.steps,
    trails: (trail.trails ?? []).map((t) => ({
      ...t,
      verdict: t.verdict ? cleanEvidenceText(t.verdict) : t.verdict,
      steps: (t.steps ?? []).map((s) => ({
        ...s,
        title: s.title ? cleanEvidenceText(s.title) : s.title,
        detail: s.detail ? cleanEvidenceText(s.detail) : s.detail,
      })),
      not_found: (t.not_found ?? []).map((nf) => ({
        ...nf,
        what: nf.what ? cleanEvidenceText(nf.what) : nf.what,
        where_it_would_live: nf.where_it_would_live ? cleanEvidenceText(nf.where_it_would_live) : nf.where_it_would_live,
      })),
    })),
  };
}

function LazySectionGate({
  name,
  title,
  hint,
  onLoad,
  autoLoad = false,
}: {
  name: SectionName;
  title: string;
  hint: string;
  onLoad: (name: SectionName) => void;
  autoLoad?: boolean;
}) {
  const load = useRef(onLoad);
  load.current = onLoad;
  useEffect(() => {
    if (!autoLoad) return;
    const t = setTimeout(() => load.current(name), 800);
    return () => clearTimeout(t);
  }, [name, autoLoad]);
  return (
    <div className="flex flex-wrap items-center justify-between gap-2" data-testid={`lazy-section-${name}`}>
      <div>
        <h2 className="text-[13.5px] font-semibold text-fg">{title}</h2>
        <p className="text-[12px] text-muted">{hint}</p>
      </div>
      <button
        type="button"
        onClick={() => onLoad(name)}
        className="btn btn-sm btn-soft"
      >
        <span>Load {title.toLowerCase()}</span>
        <ChevronRight className="size-3.5" aria-hidden />
      </button>
    </div>
  );
}

export function ObjectView({
  type,
  id,
  missing,
  door: given,
  doorError,
  onRetryDoor,
  lazySections = false,
  filesFor,
}: {
  type: string;
  id: string;
  missing?: ReactNode;
  door?: BizPage | null;
  doorError?: string | null;
  onRetryDoor?: () => void;
  lazySections?: boolean;
  /** the business row's handle the record page was opened by: its files are those of every record the row was read from */
  filesFor?: string;
}) {
  const params = useSearchParams();
  const routeLabel = params?.get("label");
  const [obj, setObj] = useState<ObjectPage | null>(null);
  // a PO's steps its mail states (sent, acknowledged, the supplier's date, shipped, delivered,
  // invoiced) are drawn on the custody line and listed in the lifecycle card
  // only this order's: the server keys the read to the business row this record was read into
  // (a number alone is several suppliers' orders: Portal PO100380 is FileMaker PO5447 at
  // Ningbo, BC's PO100380 is Compagnie Parento's), and the row it was opened by when given
  // read from the first paint when the page opened on a PO's record id with its business page (the
  // record's own read lands later); the same PO's number and record, so the read is not repeated
  const poEarly = !obj && type === "PurchaseOrder" && id.startsWith("PurchaseOrder:") && given?.kind === "purchase_order";
  const lifecycle = usePoLifecycle(
    obj?.type === "PurchaseOrder" ? poNumberOf(obj.label) : poEarly ? poNumberOf(given?.title) : null,
    filesFor ? (po) => po.po_handle === filesFor : undefined,
    { record: obj?.type === "PurchaseOrder" ? obj.object_id : poEarly ? id : null },
  );
  const lifecycleRead = { loading: !lifecycle.data && !lifecycle.error, error: lifecycle.error, retry: lifecycle.retry };
  // an email record opens as the email itself (the mail page), from whichever link it was opened
  const emailHandle = obj?.type === "Email" ? ownMessageHandle((obj.facts ?? []).flatMap((x) => x.sources ?? [])) : null;
  const emailRecords = useSourceRecords(emailHandle ?? "");
  const [error, setError] = useState<string | null>(null);
  const [notFound, setNotFound] = useState(false);
  const [busy, setBusy] = useState(false);
  const [conflictsOpen, setConflictsOpen] = useState(false);
  // the page's tab: the record now, or its change history (a new record opens on now)
  const [tab, setTab] = useState<"overview" | "history">("overview");
  useEffect(() => setTab("overview"), [type, id]);
  // The sections still being read, and those that could not be read.
  const [pending, setPending] = useState<ReadonlySet<SectionName>>(new Set());
  const [sectionStale, setSectionStale] = useState<string | null>(null);
  const [failed, setFailed] = useState<ReadonlySet<SectionName>>(new Set());
  const [openedLazy, setOpenedLazy] = useState<ReadonlySet<SectionName>>(new Set());
  const [labelRevisionsOpen, setLabelRevisionsOpen] = useState(false);
  useEffect(() => setLabelRevisionsOpen(false), [type, id]);
  // the proactive engine's card for this record, when it drafted one, and its action's state
  const [card, setCard] = useState<ProactiveSuggestion | null>(null);
  const [cardState, setCardState] = useState<ActionResult | null>(null);
  const saved = useSaved();
  // Sections landed for this record, and which of them the server answered stale: a stale
  // refresh asks again for those sections only and merges them in; the page is never read again
  // for a section (W2).
  const landedRef = useRef(new Map<SectionName, ObjectSection>());
  const staleSecRef = useRef(new Set<SectionName>());
  const requestedSecRef = useRef(new Set<SectionName>());
  const objRef = useRef<ObjectPage | null>(null);
  objRef.current = obj;
  const mountCtlRef = useRef<AbortController | null>(null);
  useEffect(() => {
    const ctl = new AbortController();
    mountCtlRef.current = ctl;
    return () => {
      ctl.abort();
      if (mountCtlRef.current === ctl) mountCtlRef.current = null;
    };
  }, [type, id]);
  /**
   * Read the record. `quiet` is the follow-up read of a page served stale: the page stays on
   * screen and is replaced when the fresh read lands, and a failed quiet read leaves it be.
   */
  const hasDoorRef = useRef(!!given);
  hasDoorRef.current = !!given;
  const hasDoorPropRef = useRef(given !== undefined);
  hasDoorPropRef.current = given !== undefined;
  const load = useCallback((quiet = false, fresh = false) => {
    // The core read (the record's own details) shows first; the quick read (its status,
    // timeline, links and documents) replaces it when it lands, and each slow section
    // (lateness, people, landed cost, how we know, margin) is its own call, started as soon
    // as either read names the record, a skeleton in its place until it lands.
    let cancelled = false;
    const cleanups: (() => void)[] = [];
    const readKey = `${type}\0${id}`;
    if (!quiet) {
      setError(null);
      setNotFound(false);
      setObj(null);
      setPending(new Set());
      setFailed(new Set());
      setOpenedLazy(new Set());
      setSectionStale(null);
      landedRef.current.clear();
      staleSecRef.current.clear();
      requestedSecRef.current.clear();
    }
    // the sections landed so far, merged again into the quick read when it replaces the core
    // (a quiet read starts from every section the page already holds)
    const landed: ObjectSection[] = quiet ? [...landedRef.current.values()] : [];
    let quickIn = false;
    let started = false;
    const sectionCleanups: (() => void)[] = [];
    const sections = (first: ObjectPage) => {
      if (started) return;
      started = true;
      // the margin is a customer's or a sales order's only
      // what a person corresponds about is a person's only; the sheets-and-mail lists a customer's, supplier's or item's; a formula is a product's
      // email / mail records do not have purchase/sales late lines
      const isMessageRecord = MESSAGE_RECORD_RE.test(first.type);
      const applicable = PAGE_SECTIONS.filter((n) => (n !== "late" || !isMessageRecord) && (n !== "margin" || first.type === "Customer" || first.type === "SalesOrder") && (n !== "knows" || first.type === "Person") && (n !== "documents" || DOCUMENT_LIST_TYPES.includes(first.type)) && (n !== "formula" || FORMULA_TYPES.includes(first.type)));
      const names = lazySections
        ? applicable.filter((n) => {
            if (!PRIMARY_SECTIONS.has(n)) return false;
            if (n === "late") return LATE_PRIMARY_TYPES.has(first.type);
            if (n === "trail") return ORDER_TRAIL_TYPES.has(first.type);
            return true;
          })
        : applicable;
      if (!quiet) setPending(new Set(names));
      else setFailed(new Set());
      // a quiet read asks again only for the sections the server last answered stale
      const ask = quiet ? names.filter((n) => staleSecRef.current.has(n)) : names;
      // a quiet read states the sections' age once they have all landed, so the "refreshing"
      // note does not blink off between reads (that would restart the retry budget);
      // clear any leftover pending sections from a superseded first load so spinners never freeze.
      let waiting = ask.length;
      let oldest: string | null = null;
      if (quiet) {
        setPending(new Set(ask));
        if (waiting === 0) setSectionStale(null);
      }
      for (const name of ask) {
        requestedSecRef.current.add(name);
        const secKey = `${name}\0${first.type}\0${first.object_id}`;
        const sub = subscribeInFlight(inFlightSection, memoSection, secKey, (sig) => getObjectSection(name, first.type, first.object_id, sig), quiet || fresh);
        sectionCleanups.push(sub.release);
        sub.promise
          .then((sec) => {
            if (cancelled) return;
            const terminalNotRun = isSectionTerminalNotRun(sec) || sec.applies === false;
            if (sec.stale_since && !terminalNotRun) {
              oldest = !oldest || sec.stale_since < oldest ? sec.stale_since : oldest;
              if (!quiet) setSectionStale((t) => (!t || sec.stale_since! < t ? sec.stale_since! : t));
            }
            landed.push(sec);
            landedRef.current.set(name, sec);
            if (sec.stale_since && !terminalNotRun) staleSecRef.current.add(name);
            else staleSecRef.current.delete(name);
            if (!terminalNotRun) {
              setObj((o) => (o ? mergeSection(o, sec) : o));
            }
          })
          .catch(() => {
            if (!cancelled) setFailed((f) => new Set(f).add(name));
          })
          .finally(() => {
            if (cancelled) return;
            setPending((p) => {
              if (!p.has(name)) return p;
              const n = new Set(p);
              n.delete(name);
              return n;
            });
            if (quiet && --waiting === 0) setSectionStale(oldest);
          });
      }
    };
    // Whenever a fast business-table door is provided/in-flight (`given !== undefined`), skip
    // `?quick=1&core=1` so the ~20ms door paints immediately without 2x worker contention.
    // For record kinds without a door (`given === undefined`), keep fast `?core=1` (~360ms) so
    // the header and core facts paint immediately instead of waiting 1.4-4s for `?quick=1`'s timeline.
    const skipCore = quiet || hasDoorRef.current || hasDoorPropRef.current;
    if (!skipCore) {
      // a core read that fails says nothing: the quick read answers (or reports the problem)
      const coreSub = subscribeInFlight(inFlightCore, memoCore, readKey, (sig) => getObjectCore(type, id, sig), fresh);
      cleanups.push(coreSub.release);
      coreSub.promise
        .then((core) => {
          if (cancelled || quickIn) return;
          // the reader's whole page already kept: it is the answer, no section is asked for
          if (!core.core && core.complete !== false) {
            setObj(core);
            return;
          }
          setObj(landed.reduce(mergeSection, core));
          sections(core);
        })
        .catch(() => undefined);
    }
    const quickSub = subscribeInFlight(inFlightQuick, memoQuick, readKey, (sig) => getObject(type, id, sig, true, quiet || fresh), quiet || fresh);
    cleanups.push(quickSub.release);
    quickSub.promise
      .then((first) => {
        if (cancelled) return;
        quickIn = true;
        if (quiet) {
          setError(null);
          setNotFound(false);
        }
        // a page read whole (kept with every section) asks for nothing more; else each
        // section is asked for once a read names the record (the server started them beside
        // the quick read)
        if (first.complete !== false) {
          setObj(first);
          if (quiet) setSectionStale(null);
          else if (started) {
            // started on the core read: the whole page holds every section already
            for (const fn of sectionCleanups) fn();
            setPending(new Set());
            setFailed(new Set());
            setSectionStale(null);
          }
          return;
        }
        setObj(landed.reduce(mergeSection, first));
        sections(first);
      })
      .catch((e) => {
        if (cancelled || quiet) return;
        if (e instanceof ApiError && e.status === 404) setNotFound(true);
        setBusy(noticeKind(e) === "busy");
        const msg = plainError(e);
        setError(/took too long|^Timed out/.test(msg) ? `This ${typeLabel(type).toLowerCase()} timed out. Try again in a minute.` : msg);
      });
    return () => {
      cancelled = true;
      for (const fn of cleanups) fn();
      for (const fn of sectionCleanups) fn();
    };
  }, [type, id, lazySections]);

  const loadLazySection = useCallback((name: SectionName) => {
    const page = objRef.current;
    if (!page) return;
    setOpenedLazy((s) => (s.has(name) ? s : new Set(s).add(name)));
    if (requestedSecRef.current.has(name) || page.complete !== false) return;
    requestedSecRef.current.add(name);
    setPending((p) => new Set(p).add(name));
    setFailed((f) => {
      if (!f.has(name)) return f;
      const next = new Set(f);
      next.delete(name);
      return next;
    });
    const signal = mountCtlRef.current?.signal;
    getObjectSection(name, page.type, page.object_id, signal)
      .then((sec) => {
        if (signal?.aborted) return;
        const terminalNotRun = isSectionTerminalNotRun(sec) || sec.applies === false;
        landedRef.current.set(name, sec);
        if (sec.stale_since && !terminalNotRun) {
          staleSecRef.current.add(name);
          setSectionStale((t) => (!t || sec.stale_since! < t ? sec.stale_since! : t));
        } else {
          staleSecRef.current.delete(name);
        }
        if (!terminalNotRun) {
          setObj((o) => (o ? mergeSection(o, sec) : o));
        }
      })
      .catch(() => {
        if (signal?.aborted) return;
        requestedSecRef.current.delete(name);
        setFailed((f) => new Set(f).add(name));
      })
      .finally(() => {
        if (signal?.aborted) return;
        setPending((p) => {
          const next = new Set(p);
          next.delete(name);
          return next;
        });
      });
  }, []);
  // Every read, the first, a Retry and the stale follow-up, goes through this one effect, so
  // leaving the record (or asking again) aborts the read it replaces: an old record's answer
  // can never land on the new record's page.
  const [attempt, setAttempt] = useState(0);
  const quietNext = useRef(false);
  useEffect(() => {
    const quiet = quietNext.current;
    quietNext.current = false;
    return load(quiet, attempt > 0);
  }, [load, attempt]);
  const retry = useCallback(() => setAttempt((n) => n + 1), []);
  const refreshStale = useCallback(() => {
    const page = objRef.current;
    // the page itself is stale: read it again (its held sections are kept)
    if (!page || page.stale_since || staleSecRef.current.size === 0) {
      quietNext.current = true;
      setAttempt((n) => n + 1);
      return;
    }
    // only sections are stale: read those sections, merge each in, read nothing else
    const signal = mountCtlRef.current?.signal;
    for (const name of [...staleSecRef.current]) {
      getObjectSection(name, page.type, page.object_id, signal)
        .then((sec) => {
          if (signal?.aborted) return;
          const terminalNotRun = isSectionTerminalNotRun(sec) || sec.applies === false;
          landedRef.current.set(name, sec);
          if (sec.stale_since && !terminalNotRun) staleSecRef.current.add(name);
          else staleSecRef.current.delete(name);
          if (!terminalNotRun) {
            setObj((o) => (o ? mergeSection(o, sec) : o));
          }
          setSectionStale(() => {
            const left = [...staleSecRef.current].map((n) => landedRef.current.get(n)?.stale_since).filter((x): x is string => !!x).sort()[0];
            return left ?? null;
          });
        })
        .catch(() => undefined);
    }
  }, []);
  // the page is complete when its record and every section have answered, or it failed
  usePageReady((!!obj && pending.size === 0) || !!error);
  const staleSince = [obj?.stale_since, sectionStale].filter((t): t is string => !!t).sort()[0];
  useStaleRefreshOnReturn(staleSince, refreshStale);

  // the card for this record (an order or a customer), read beside the record
  const objectId = obj?.object_id;
  const objType = obj?.type;
  useEffect(() => {
    setCard(null);
    setCardState(null);
    if (!objectId || !/^(PurchaseOrder|SalesOrder|Customer)$/.test(objType ?? "")) return;
    const c = new AbortController();
    // the card is not the page's own content: read once the page is ready, when the browser is
    // idle, marked as a read-ahead (W3); its action states are read with it
    const cancel = afterReady(() => {
      const states = getActionStates(c.signal);
      states.catch(() => undefined);
      getSuggestions(c.signal, true)
        .then((s) => {
          if (c.signal.aborted || s?.status !== "read") return;
          const mine = (s.items ?? []).find((x) => x.subject?.object_id === objectId) ?? null;
          setCard(mine);
          if (mine)
            states
              .then((r) => !c.signal.aborted && setCardState(r.cards?.[mine.id] ?? null))
              .catch(() => undefined);
        })
        .catch(() => undefined);
    });
    return () => {
      cancel();
      c.abort();
    };
  }, [objectId, objType]);

  // One page per record: read the fast business-table door (~20 ms) immediately from `(type, id)`
  // when available (without waiting for slow `?quick=1` to finish first), falling back to `(objType, objectId)`.
  // A route that reads the door itself passes `door` (`given !== undefined`): no second read.
  const effectiveType = objType ?? type;
  const effectiveId = objectId ?? id;
  const itemDoorKind = effectiveType ? ({ Product: "product", Batch: "batch", SupplierInvoice: "supplier_invoice", PurchaseInvoice: "supplier_invoice", RelSageApOpenDocument: "supplier_invoice" } as const)[effectiveType] : undefined;
  const ownKey =
    given === undefined && effectiveId && effectiveType
      ? (doorKey(null, effectiveType, effectiveId) ?? (itemDoorKind && effectiveId.startsWith(`${effectiveType}:`) && effectiveId.length <= 700 ? { kind: itemDoorKind, record: effectiveId } : null))
      : null;
  const [ownDoor, setOwnDoor] = useState<BizPage | null>(() => (ownKey?.record ? peekPane?.<BizPage>(bizPagePath(ownKey.kind, { record: ownKey.record })) ?? null : null));
  useEffect(() => {
    const seed = ownKey?.record ? peekPane?.<BizPage>(bizPagePath(ownKey.kind, { record: ownKey.record })) ?? null : null;
    setOwnDoor(seed);
    if (!ownKey?.record || seed) return;
    let cancelled = false;
    // no business page for it (404) or a failed read: the record's own page stands, as on /object
    // a page of another kind, or not shaped as one, is no door for this record (fails closed)
    const kind = ownKey.kind;
    const doorCacheKey = `${kind}\0${ownKey.record}`;
    const sub = subscribeInFlight(inFlightDoor, memoDoor, doorCacheKey, (sig) => bizPage(kind, { record: ownKey.record }, sig, true));
    sub.promise.then(
      (p) => !cancelled && p?.kind === kind && Array.isArray(p.facts) && Array.isArray(p.sections) && setOwnDoor(p),
      () => undefined,
    );
    return () => {
      cancelled = true;
      sub.release();
    };
  }, [ownKey?.kind, ownKey?.record]);
  const door = given ?? ownDoor;

  // "Chase →" lands on the card
  useEffect(() => {
    if (obj && params?.get("focus") === "chase") document.getElementById("chase")?.scrollIntoView({ block: "start" });
  }, [obj, params]);

  const key = `o:${type}/${id}`;
  const isSaved = saved.some((s) => s.key === key);
  // a record opened goes to the top of Records' recently opened list (this browser, this person)
  const openedLabel = obj ? recordHead(obj).askLabel : null;
  useEffect(() => {
    if (openedLabel) rememberOpened({ type, label: openedLabel, href: objectHref(type, id) });
  }, [openedLabel, type, id]);

  // Render fast business-table door immediately when available instead of blocking behind ObjectSkeleton.
  if (!obj && door) {
    const doorTitle = cleanOrderTitle(door.title || "") || routeLabel || recordLabel(type, id);
    const doorAskLabel = doorTitle;
    const doorTypeName = typeLabel(type);
    const doorSub = (door.subtitle ?? "").trim();
    const showDoorSub = !!doorSub && doorSub.toLowerCase() !== doorTypeName.toLowerCase();
    const doorActions = (
      <>
        <ToolbarButton
          aria-pressed={isSaved}
          onClick={() => toggleSaved({ key, kind: "object", label: doorAskLabel, href: objectHref(type, id) })}
          className={cn(isSaved && "text-fg")}
          title={isSaved ? "Saved" : "Save"}
        >
          <Bookmark className={cn(isSaved && "fill-current")} strokeWidth={2} aria-hidden />
          <span className="max-sm:sr-only">{isSaved ? "Saved" : "Save"}</span>
        </ToolbarButton>
        <Link prefetch={false}
          href="/ask?port=1"
          onClick={() =>
            portToAsk(
              recordPortPayload({
                type,
                objectId: id,
                label: doorAskLabel,
                backHref: objectHref(type, id),
              }),
            )
          }
          data-testid="record-open-in-ask"
          className="liquid-glass-surface ml-1 inline-flex h-8 items-center gap-1 rounded-md border border-border/80 px-2.5 text-[12.5px] font-medium text-fg transition-[background-color,border-color,transform] duration-150 ease-[cubic-bezier(0.2,0,0,1)] hover:border-border-strong hover:bg-hover active:scale-[0.98] [&_svg]:size-[13px]"
          title={`Open ${doorAskLabel} in Ask`}
        >
          <span className="max-sm:sr-only">Open in Ask</span>
          <ArrowUpRight strokeWidth={2} aria-hidden />
        </Link>
      </>
    );
    const doorMeta = (door.facts ?? [])
      .slice(0, 8)
      .map((f) => ({ label: f.label, value: f.value.text ?? f.value.day ?? f.value.number ?? (f.value.money ? money(f.value.money) : "") }))
      .filter((x) => x.value);
    return (
      <Frame
        crumb={<Crumb type={type} title={doorTitle} />}
        actions={doorActions}
        pin={doorAskLabel}
        ask={
          <RecordAsk
            placeholder="Ask about this record"
            port={(q) => recordPortPayload({ type, objectId: id, label: doorAskLabel, backHref: objectHref(type, id), metadata: doorMeta, autoSubmit: true, matchQuery: q })}
            href={(q) => askAboutRecordHref(q, id)}
          />
        }
        main={
          <>
            {type === "PurchaseOrder" && door.kind === "purchase_order" ? (
              <div data-testid="door-instant-view">
                <h1 className="text-[24px] leading-[30px] font-semibold tracking-[-0.025em] text-fg" data-testid="object-title">
                  {doorTitle}
                </h1>
                {error && !notFound ? (
                  <p className="mt-2 text-[12px] text-muted" role="status" data-testid="door-enrichment-error">
                    The rest of this order&apos;s record could not load right now.{" "}
                    <button type="button" onClick={retry} className="font-medium text-fg underline decoration-border-strong underline-offset-2 cursor-pointer">
                      Try again
                    </button>
                  </p>
                ) : null}
                <PoDocument door={door} lifecycle={lifecycle.data?.items[0] ?? null} read={poEarly || !error ? lifecycleRead : { loading: false, error, retry }} custody={null} number={poNumberOf(doorTitle) ?? doorTitle} linesVsHeader={linesVsHeaderOf(door)} />
              </div>
            ) : (
            <div className="space-y-5 pb-5" data-testid="door-instant-view">
              <div className="space-y-1.5">
                <span className="inline-flex items-center rounded-md border border-border bg-bg-subtle px-2 py-0.5 text-[11px] font-medium text-muted" data-testid="record-kind-badge">
                  {doorTypeName}
                </span>
                <h1 className="text-[24px] leading-[30px] font-semibold tracking-[-0.025em] text-fg" data-testid="object-title">
                  {doorTitle}
                </h1>
                {showDoorSub && <p className="text-[13px] text-muted">{doorSub}</p>}
                {error && !notFound ? (
                  <p className="mt-2 text-[12px] text-muted" role="status" data-testid="door-enrichment-error">
                    Showing live business records. Additional linked messages and history could not load right now.{" "}
                    <button type="button" onClick={retry} className="font-medium text-fg underline decoration-border-strong underline-offset-2 cursor-pointer">
                      Try again
                    </button>
                  </p>
                ) : !error ? (
                  <p className="mt-2 inline-flex items-center gap-1.5 text-[12px] text-muted" role="status" data-testid="door-enriching">
                    <Loader2 className="size-3 shrink-0 animate-spin text-muted" aria-hidden />
                    Loading linked messages, timeline, and status checks...
                  </p>
                ) : null}
              </div>
              <div className="border-t border-border/60 pt-5">
                <BizArticle page={{ ...door, subtitle: null }} />
              </div>
            </div>
            )}
          </>
        }
        inspector={
          notFound ? (
            <AskNext
              type={type}
              objectId={id}
              label={doorTitle}
              party={door.facts.find((f) => /^(?:Customer|Supplier)$/i.test(f.label))?.value.text ?? null}
              backHref={objectHref(type, id)}
              metadata={doorMeta}
            />
          ) : (
            <div className="space-y-5" data-testid="door-inspector">
              {/* progressive (12-15 walk: this panel sat on one loading line for over 10 s): what the
                  business row already holds shows at once; only the linked mail, people and
                  activity wait for the record's read */}
              {(() => {
                const shown = door.facts.filter((f) => /^(Status|Supplier|Customer)$/.test(f.label) && !f.value.hidden && (f.value.text || f.value.money));
                return shown.length > 0 ? (
                  <section className="space-y-1.5">
                    <SectionTitle>Details</SectionTitle>
                    <dl className="grid grid-cols-[max-content_minmax(0,1fr)] gap-x-4 gap-y-1 text-[13px]">
                      {shown.map((f) => (
                        <div key={f.label} className="contents">
                          <dt className="text-muted">{f.label}</dt>
                          <dd className="min-w-0 break-words"><Cell c={f.value} /></dd>
                        </div>
                      ))}
                    </dl>
                  </section>
                ) : null;
              })()}
              <section className="space-y-1.5">
                <SectionTitle>Linked activity</SectionTitle>
                <p className="text-[12.5px] text-muted" role="status">
                  {error ? "Linked messages and activity could not be loaded right now." : "Reading linked mail, people and activity..."}
                </p>
              </section>
              {door.sources && <p className="text-[12px] text-muted">{door.sources}</p>}
            </div>
          )
        }
      />
    );
  }

  if (error && !obj && notFound)
    return (
      <div className="flex min-h-0 flex-1 flex-col">
        {/* a page's own "missing" view names itself (its h1); the toolbar is the heading only otherwise */}
        <Toolbar heading={!missing} title={<Crumb type={type} />} />
        <div className="px-5 pt-6 pb-12 sm:px-8 sm:pt-7">{missing ?? <RecordMissing type={type} />}</div>
      </div>
    );
  if (error && !obj)
    return (
      <div className="flex min-h-0 flex-1 flex-col">
        <Toolbar heading title={<Crumb type={type} title={routeLabel ?? (id.includes(":") ? null : recordLabel(type, id))} />} />
        <div className="max-w-2xl px-5 pt-6 pb-12 sm:px-8 sm:pt-7">
          <LoadProblem message={error} busy={busy} onRetry={retry} />
        </div>
      </div>
    );
  if (!obj)
    // a friendly path's reference ("106001", "DIVE11") names the record while it loads
    return <ObjectSkeleton type={type} label={routeLabel ?? (id.includes(":") ? null : recordLabel(type, id))} onRetry={retry} />;
  // a number several records hold (2 suppliers' orders share a PO number): pick one
  if (obj.choices?.length) return <RecordChoices type={type} refText={id} page={obj} />;

  // a supplier invoice's page over the business tables names the invoice (not the record's raw type)
  const invoiceDoor = door?.kind === "supplier_invoice" ? door : null;
  const doorHead = withDoor(invoiceDoor ? { ...recordHead(obj), title: invoiceDoor.title } : recordHead(obj), door);
  // a PO's status is its business row's (the door's, else the lifecycle's read of the same
  // row), one word everywhere; a copy's own header word ("Complete") never stands beside it
  const rowStatus = obj.type === "PurchaseOrder" && !door ? lifecycle.data?.items[0]?.status : undefined;
  const head = rowStatus ? { ...doorHead, keyFacts: doorHead.keyFacts.map((k) => (k.label === "Status" ? { ...k, value: statusWord(rowStatus), source: undefined } : k)) } : doorHead;
  // an order's life drawn as one line (PO, sales order, assembly); none for a customer or supplier
  const isPo = obj.type === "PurchaseOrder";
  const custody = /^(PurchaseOrder|SalesOrder|AssemblyOrder|ManufacturingOrder)$/.test(obj.type)
    ? custodyOf(obj, undefined, isPo ? { ...(lifecycle.data ? custodyExtra(lifecycle.data.items) : { events: [], promises: [] }), ordered: orderedOn(obj, door) } : undefined)
    : null;
  const isCustomer = obj.type === "Customer";
  const isSalesOrder = obj.type === "SalesOrder";
  const isSupplier = obj.type === "Supplier" || obj.type === "Vendor";
  const isAo = obj.type === "AssemblyOrder" || obj.type === "ManufacturingOrder";
  const isParty = isCustomer || isSupplier;
  // only the core read is in: the record's own details; its walk is still read
  const walking = obj.core === true;
  const conflicts = (obj.conflicts ?? []).filter(isRealConflict);
  const salesOrders = (obj.related ?? []).filter((r) => r.type === "SalesOrder");
  // an order's customer is its customer link's (wherever the hop came), else the related list's
  const customerRef = isSalesOrder ? ((obj.links ?? []).find((g) => g.role === "customer")?.records?.[0] ?? (obj.related ?? []).find((r) => r.type === "Customer") ?? null) : null;
  const counterpart = head.counterpart ?? customerRef;
  const otherRelated = (obj.related ?? []).filter(
    (r) => !(isCustomer && r.type === "SalesOrder") && !(isSupplier && r.type === "PurchaseOrder") && r.object_id !== (counterpart as ObjectRef | null)?.object_id,
  );
  const lines = isSupplier ? [] : (obj.late_lines ?? []).filter((l) => !/^PO number:/i.test(l.line));
  const sources = factSources(obj, head.title);
  const generic = !isPo && !isParty && !isAo && !isSalesOrder;
  // a minor record (an order line, a product) shows its numbers as figures, the rest as details
  const numeric = (v: string) => /^-?\$?[\d,]+(?:\.\d+)?(?:\s[A-Z]{3})?$/.test(v.trim());
  // a rate, a count or a number field is a detail, never the page's headline figure ("Exchange rate 1")
  const factFigures = generic && !obj.type_label ? head.keyFacts.filter((k) => k.value && numeric(k.value) && !/^0\d+$/.test(k.value.trim()) && !/\b(?:rate|count|number|no)\b/i.test(k.label) && !identifierLabel(k.label)).slice(0, 5) : [];
  // a purchase order's Details keep only what the header and figures do not already say: a
  // fact whose words are a status badge's, or the currency the total's unit already names
  const saidInHeader = (k: { label: string; value: string }) => {
    if (!isPo) return false;
    const v = k.value.trim().toLowerCase();
    if (k.label === "Currency") {
      // Never show a malformed non-ISO value (e.g. a cached line description) as Currency,
      // and hide Currency when the Total figure already displays the same ISO unit.
      if (!/^[a-z]{3}$/.test(v)) return true;
      const unit = head.stats.find((st) => st.label.startsWith("Total"))?.caption;
      return !!unit && v === unit.trim().toLowerCase();
    }
    return head.badges.some((b) => v.includes(b.label.trim().toLowerCase()));
  };
  const messageCard = extractMessageRecord(obj);
  const technicalFacts = technicalFactsOf(obj);
  const facts = head.keyFacts.filter(
    (k) =>
      k.value &&
      !emptyFactValue(k.value) &&
      !isRawGuid(k.value) &&
      !messageCard?.shownLabels.has(k.label.toLowerCase()) &&
      !factFigures.includes(k) &&
      !saidInHeader(k),
  );
  const trail = obj.trail?.trails?.[0];
  const trailPending = pending.has("trail");
  // the records one hop away by link kind (a server without them: the related list)
  const counterpartId = counterpart && "object_id" in counterpart ? (counterpart as ObjectRef).object_id : null;
  const links = linkSections(obj, counterpartId);
  const byLink = (obj.links ?? []).length > 0;

  // the header's status line: each status its shape and words in ink
  const badges: Shown[] = head.badges;   // every status: a late badge is never hidden
  // a record with one status and a sentence says the sentence beside the status's shape
  const merged = !isPo && !isParty && !isAo && !!head.lead && badges.length === 1 && !head.leadStatus ? { status: badges[0].status, label: head.lead } : null;
  const leadShown = !merged && head.lead && (head.leadStatus === "suspect" || (badges.length === 0 && head.stats.length === 0)) && !badges.some((b) => b.label.trim().toLowerCase() === head.lead!.trim().toLowerCase());

  // the figures: a purchase order's total and receipt over its order line; a sales order's
  // total and dates; every other record its head's figures
  const f = factMap(obj.facts);
  const doorLines = door?.sections.find((s) => s.key === "lines" && s.rows.length > 0) ?? null;
  const trailGot = isPo ? receivedOf(trail) : null;
  const got = isPo ? receivedAcrossLines(doorLines, trailGot) : null;
  const total = head.stats.find((s) => s.label.startsWith("Total"));
  const so = isSalesOrder ? salesFigures(obj) : null;
  // a PO's order day is the order's (the business row's: the earliest day any copy states, as
  // a migration or a posting is never earlier than the order it copies), else this copy's own
  // the order's lines and its header disagree (the door says "Lines total" only then): both shown
  const doorLinesTotal = isPo ? linesVsHeaderOf(door) : null;
  const doorOrdered = isPo ? orderedOn(obj, door)?.at : undefined;
  const ordered = isPo ? dayOf(doorOrdered ?? f.get("order_date")?.value ?? f.get("document_date")?.value) : (so?.ordered ?? null);
  const trailNeeded = isPo ? neededOf(obj) : null;
  const doorNeeded = isPo && !trailNeeded ? doorNeededOf(door) : null;
  const neededIso = trailNeeded ?? doorNeeded?.iso ?? null;
  const neededFromLines = !trailNeeded && !!doorNeeded?.fromLines;
  const needed = isPo ? dayOf(neededIso) : (so?.needed ?? null);
  const doorStatus = door?.facts.find((x) => /^status$/i.test(x.label.trim()))?.value.text ?? "";
  const isClosedOrder = isClosedOrderRecord(f.get("status")?.value ?? doorStatus, got, doorLines);
  // a supplier whose lateness was not established is not said to have none late
  const unknownLate = isSupplier && obj.status?.state === "not_established" && !(obj.late_lines ?? []).length;
  const statStem = (label: string) => label.trim().toLowerCase().replace(/\s+(?:quantity|qty|amount|value)$/, "");
  const factStems = new Set(factFigures.map((k) => statStem(k.label)));
  const rawOtherStats = isPo ? head.stats.filter((s) => !/^(Total\b.*|Received|Needed by|Ordered)$/.test(s.label)) : head.stats.filter((s) => !(unknownLate && s.label === "Late"));
  const otherStats = rawOtherStats.filter((s) => !factStems.has(statStem(s.label)));
  const revenue = isCustomer ? (obj.customer?.revenue ?? []) : [];

  // a customer is identified by its Sage account code + currency beside its name so CAD/USD twins
  // sharing a customer name (e.g. ALLS11 vs ALLS11USD) are never confused
  const customerAccountTag = (() => {
    if (!isCustomer) return null;
    const doorCodes = door?.facts.find((x) => /^codes?$/i.test(x.label) && x.value.text)?.value.text ?? "";
    const doorCode = /^([A-Za-z0-9_-]+)/.exec(doorCodes.trim())?.[1] ?? null;
    const factCode =
      f.get("customer_code")?.value?.trim() ||
      f.get("code")?.value?.trim() ||
      f.get("erp_code")?.value?.trim() ||
      f.get("idcust")?.value?.trim() ||
      null;
    const code = doorCode || factCode;
    if (!code) return null;
    const cur =
      door?.facts.find((x) => /^currency$/i.test(x.label) && x.value.text)?.value.text?.trim() ||
      f.get("currency")?.value?.trim() ||
      f.get("currency_code")?.value?.trim() ||
      null;
    return cur ? `${code} · ${cur}` : code;
  })();

  // a supplier is known by its code under its name; never repeat the title or account tag verbatim as its own subline
  const rawSubline = head.subline ?? (isSupplier ? (head.keyFacts.find((k) => k.label === "Code")?.value || null) : null);
  const subline =
    rawSubline &&
    rawSubline.trim().toLowerCase() !== head.title.trim().toLowerCase() &&
    (!customerAccountTag || rawSubline.trim().toLowerCase() !== customerAccountTag.trim().toLowerCase())
      ? rawSubline
      : null;
  const recordPortMeta = facts.slice(0, 8).map((k) => ({ label: k.label, value: k.value }));
  const recordPortSummary = [
    head.lead ? head.lead : null,
    facts.length > 0 ? facts.slice(0, 8).map((x) => `- ${x.label}: ${x.value}`).join("\n") : null,
  ]
    .filter(Boolean)
    .join("\n\n");
  const buildRecordPort = (extra?: { autoSubmit?: boolean; matchQuery?: string; suggestedPrompts?: string[] }) =>
    recordPortPayload({
      type: obj.type,
      objectId: obj.object_id,
      label: head.askLabel || head.title || recordLabel(obj.type, obj.label),
      party: counterpart?.label ?? null,
      subtitle: subline ?? (head.lead || null),
      backHref: objectHref(obj.type, obj.object_id),
      metadata: recordPortMeta,
      summaryMarkdown: recordPortSummary || undefined,
      linkedRecords: (obj.related ?? []).slice(0, 8).map((r) => ({ object_id: r.object_id, type: r.type, label: r.label })),
      ...extra,
    });
  const recordAsk = (
    <RecordAsk
      placeholder="Ask about this record"
      port={(q) => buildRecordPort({ autoSubmit: true, matchQuery: q })}
      href={(q) => askAboutRecordHref(q, obj.object_id)}
    />
  );
  const actions = (
    <>
      <ToolbarButton aria-pressed={isSaved} onClick={() => toggleSaved({ key, kind: "object", label: head.askLabel, href: objectHref(type, id) })} className={cn(isSaved && "text-fg")} title={isSaved ? "Saved" : "Save"}>
        <Bookmark className={cn(isSaved && "fill-current")} strokeWidth={2} aria-hidden />
        <span className="max-sm:sr-only">{isSaved ? "Saved" : "Save"}</span>
      </ToolbarButton>
      <FollowButton objectId={obj.object_id} />
      <Link prefetch={false}
        href="/ask?port=1"
        onClick={() => portToAsk(buildRecordPort())}
        data-testid="record-open-in-ask"
        className="liquid-glass-surface ml-1 inline-flex h-8 items-center gap-1 rounded-md border border-border/80 px-2.5 text-[12.5px] font-medium text-fg transition-[background-color,border-color,transform] duration-150 ease-[cubic-bezier(0.2,0,0,1)] hover:border-border-strong hover:bg-hover active:scale-[0.98] [&_svg]:size-[13px]"
        title={`Open ${head.askLabel} in Ask`}
      >
        <span className="max-sm:sr-only">Open in Ask</span>
        <ArrowUpRight strokeWidth={2} aria-hidden />
      </Link>
      {BRIEF_TYPES.includes(type) && (
        <Link prefetch={false}
          href={`/meetings/brief/${encodeURIComponent(type)}/${encodeURIComponent(obj.object_id)}${head.title ? `?name=${encodeURIComponent(head.title)}` : ""}`}
          className="ml-1 inline-flex h-8 items-center gap-1.5 rounded-md border border-border bg-bg px-2.5 text-[12.5px] font-medium text-fg transition-[background-color,border-color,transform] duration-150 ease-[cubic-bezier(0.2,0,0,1)] hover:border-border-strong hover:bg-hover active:scale-[0.98] [&_svg]:size-[14px]"
          title="Prepare a meeting brief"
          data-testid="prepare-brief"
        >
          <CalendarClock strokeWidth={2} aria-hidden />
          <span className="max-sm:sr-only">Prep</span>
        </Link>
      )}
      {(PACK_TYPES.includes(type) || isPo) && (
        // 12-01 walk: "Close this order" sat in the main toolbar and pushed it past a 390 px screen;
        // rarely used actions live in More, and closing still asks (its form is the confirm)
        <RecordMore>
          {PACK_TYPES.includes(type) && (
            <Link prefetch={false}
              href="#documents"
              className="flex h-8 items-center gap-2 rounded-md px-2.5 text-[13px] text-fg hover:bg-hover [&_svg]:size-[14px]"
              title="Gather the documents a customer or supplier asks for, with a drafted reply"
              data-testid="record-pack-jump"
            >
              <FolderOpen strokeWidth={2} aria-hidden />
              Documents
            </Link>
          )}
          {isPo && (
            <div className="px-1 py-1" data-testid="po-close-bar">
              <CloseControl order={{ object_id: obj.object_id }} />
            </div>
          )}
        </RecordMore>
      )}
    </>
  );

  const resolvedTypeLabel = resolveRecordTypeLabel(obj.type, obj.type_label, Boolean(invoiceDoor));
  const kindBadgeLabel = resolvedTypeLabel;
  const resolvedLinked: LinkedItem[] = (obj.linked ?? []).map((item) => {
    const at = resolveLinkedDate(item, obj.timeline);
    return at && at !== item.at ? { ...item, at } : item;
  });
  const cleanedTrail = sanitizeTrail(obj.trail);
  const counterpartHref =
    counterpart && "object_id" in counterpart && counterpart.object_id
      ? refHref(counterpart as ObjectRef)
      : counterpart && "open_url" in counterpart
        ? safeHref(counterpart.open_url)
        : null;

  const header = (
    <>
    <StaleNote since={staleSince} onReturn className="mb-3" />
    <header className="flex gap-4 sm:gap-5">
      <div className="min-w-0 flex-1">
        <span className="sr-only" data-testid="record-kind-badge">{kindBadgeLabel}</span>
        <h1 className="flex flex-wrap items-baseline gap-x-2.5 break-words" data-testid="object-title">
          <span className={cn("font-semibold tracking-[-0.025em] tabular-nums", isParty ? "text-[26px] leading-[32px]" : "text-[24px] leading-[30px]")}>{head.title}</span>
          {customerAccountTag && (
            <span
              data-testid="customer-account-tag"
              className="inline-flex items-center rounded border border-border bg-bg-subtle px-1.5 py-0.5 font-mono text-[12px] leading-4 font-medium tracking-normal text-muted tabular-nums"
            >
              {customerAccountTag}
            </span>
          )}
          {counterpart && (
            <span className="text-[17px] leading-[22px] font-normal tracking-[-0.01em] text-muted">
              <span className="sr-only">· </span>
              {counterpartHref ? (
                <Link prefetch={false} href={counterpartHref} className="hover:text-fg hover:underline">
                  {counterpart.label}
                </Link>
              ) : (
                counterpart.label
              )}
            </span>
          )}
        </h1>
        {subline && (
          <p className={cn("mt-0.5 leading-5 text-muted", isCustomer ? "text-[12px]" : "text-[13px]")} data-testid="object-subline">
            {subline}
          </p>
        )}
        {isCustomer && (obj.customer?.also_in ?? []).length > 0 && (
          <p className="mt-0.5 text-[12px] leading-5 text-muted" data-testid="also-in">
            The same customer is also recorded as{" "}
            {(obj.customer?.also_in ?? []).map((r, i) => (
              <span key={r.object_id}>
                {i > 0 ? " · " : ""}
                <Link prefetch={false} href={refHref(r)} className="text-fg underline decoration-border-strong underline-offset-2 hover:decoration-fg">
                  {r.label}
                </Link>
              </span>
            ))}
          </p>
        )}
        {merged ? (
          <p className="mt-2 flex max-w-[72ch] items-start gap-2 text-[13px] leading-5" data-testid="object-status">
            <Glyph status={merged.status} days={null} size={14} />
            <span className={cn("-mt-[3px] font-medium", STATUS_INK[merged.status])}>{merged.label}</span>
          </p>
        ) : (badges.length > 0 || (isCustomer && conflicts.length > 0)) && (
          <div className="mt-2 flex flex-wrap items-center gap-x-5 gap-y-1 text-[13px] leading-5" data-testid="object-status">
            {badges.map((b) => (
              <Fact key={b.label} shown={b} />
            ))}
            {isCustomer && <ConflictsToggle conflicts={conflicts} open={conflictsOpen} onToggle={() => setConflictsOpen((v) => !v)} />}
          </div>
        )}
        {leadShown && (
          <p className="mt-2 flex max-w-[72ch] items-start gap-2 text-[13px] leading-5" data-testid="object-lead">
            {head.leadStatus && <StatusGlyph status={head.leadStatus} size={14} className="mt-[3px]" />}
            <span className={cn(!head.leadStatus && "text-muted")}>{head.lead}</span>
          </p>
        )}
        {isCustomer && <SameName obj={obj} />}
        {(pending.size > 0 || walking) && (() => {
          const pendingText = sectionWords(pending, obj.type);
          return (
            <p className="mt-2 inline-flex items-center gap-1.5 text-[12px] leading-4 text-muted" role="status" data-testid="checking" data-pending="">
              <Loader2 className="size-3 shrink-0 animate-spin text-muted" aria-hidden />
              Loading {walking ? `its status, history and links${pendingText ? `; ${pendingText}` : ""}` : pendingText || "details"}...
            </p>
          );
        })()}
        {doorError && !door && (
          <p className="mt-2 text-[12px] leading-4 text-muted" role="status" data-testid="door-load-error">
            Business table details could not be loaded ({doorError}).{" "}
            {onRetryDoor && (
              <button type="button" onClick={onRetryDoor} className="font-medium text-fg underline decoration-border-strong underline-offset-2 cursor-pointer">
                Retry
              </button>
            )}
          </p>
        )}
        {pending.size === 0 && failed.size > 0 && (() => {
          const failedText = sectionWords(failed, obj.type);
          return (
            <p className="mt-2 text-[12px] leading-4 text-muted" role="status" data-testid="checks-failed">
              Couldn&apos;t load {failedText || "some sections"}.{" "}
              <button type="button" onClick={retry} className="font-medium text-fg underline decoration-border-strong underline-offset-2 cursor-pointer">
                Try again
              </button>
            </p>
          );
        })()}
      </div>
    </header>
    </>
  );

  const hasDoorValue = isSalesOrder && head.stats.some((s) => s.label === "Value" || s.label.startsWith("Total"));
  const showSoTotal = !!so?.total && !hasDoorValue;
  const hasFigures = factFigures.length > 0 || !!total || !!got || ordered != null || needed != null || showSoTotal || otherStats.length > 0 || revenue.length > 0;
  const figures = hasFigures && (
    <section className="space-y-4 rounded-[14px] border border-border/70 bg-surface/50 px-5 py-4" data-testid="detail-stats">
      <div className="flex flex-wrap gap-x-10 gap-y-4 empty:hidden">
        {(isPo ? total : null) && !doorLinesTotal && <Figure label={total!.label} value={total!.value} unit={total!.caption} />}
        {isPo && doorLinesTotal && (
          // the header and its lines disagree (freight, tax, a header not updated): both, said plainly
          <Figure label="Lines" value={money(doorLinesTotal.lines).replace(/\s+[A-Z]{3}$/, "")} unit={doorLinesTotal.lines.currency} testId="lines-vs-header">
            <span className="mt-1 block text-[12px] leading-4 text-muted">Order header says {money(doorLinesTotal.header)}</span>
          </Figure>
        )}
        {showSoTotal && <Figure label={so!.totalLabel} value={so!.total!.replace(/\s+[A-Z]{3}$/, "")} unit={/[A-Z]{3}$/.exec(so!.total!)?.[0]} source={so!.totalSource} />}
        {so && so.needed == null && so.ordered != null && <Figure label="Ordered" value={formatDate(new Date(so.ordered).toISOString().slice(0, 10))} />}
        {got && (
          <Figure
            label="Received"
            value={got.lines ? got.got : `${got.got} of ${got.of}`}
            unit={got.lines ? `${got.lines} lines short` : got.linesCaption ? [got.uom, got.linesCaption].filter(Boolean).join(" · ") : got.uom}
          >
            {got.pct != null && <Progress pct={got.pct} />}
          </Figure>
        )}
        {isPo && trailPending && !got && (
          <div className="space-y-2">
            <div className="skeleton h-3 w-14" />
            <div className="skeleton h-6 w-24" />
          </div>
        )}
        {factFigures.map((k) => {
          const isDaysLate = /^days?\s*late$/i.test(k.label.trim());
          const lateNum = isDaysLate ? Number(k.value.trim().replace(/[^\d.-]/g, "")) : NaN;
          const urgentLate = Number.isFinite(lateNum) && lateNum > 0;
          return (
            <Figure
              key={k.label}
              label={k.label}
              value={grouped(k.value.replace(/\s+[A-Z]{3}$/, ""))}
              unit={/\s([A-Z]{3})$/.exec(k.value)?.[1]}
              status={urgentLate ? "late" : undefined}
              days={urgentLate ? lateNum : null}
            />
          );
        })}
        {otherStats.map((s) => {
          const m = /^(.*?)\s+([A-Z]{3})$/.exec(s.value);
          const rawVal = m ? m[1] : s.value;
          const displayVal = !identifierLabel(s.label) && !/^0\d+$/.test(rawVal.trim()) && /^-?\$?\d+(?:\.\d+)?$/.test(rawVal.trim()) ? grouped(rawVal) : rawVal;
          const isDaysLate = /^days?\s*late$/i.test(s.label.trim());
          const lateNum = isDaysLate ? Number(rawVal.trim().replace(/[^\d.-]/g, "")) : NaN;
          const urgentLate = Number.isFinite(lateNum) && lateNum > 0;
          const status = s.status ?? (urgentLate ? "late" : undefined);
          const days = urgentLate ? lateNum : s.status === "late" ? 90 : null;
          return <Figure key={s.label} label={s.label} value={displayVal} unit={m ? m[2] : undefined} status={status} days={days} source={s.source}>{s.caption && <p className="mt-0.5 max-w-[220px] truncate text-[12px] leading-4 text-muted">{s.caption}</p>}</Figure>;
        })}
        {revenue.map((r, i) => (
          <div key={i} data-testid={i === 0 ? "revenue" : undefined}>
            <Figure label={r.label} value={money(r.money).replace(/\s+[A-Z]{3}$/, "")} unit={r.money?.currency}>
              <p className="mt-0.5 max-w-[280px] truncate text-[12px] leading-4 text-muted">{readable(r.period)}</p>
            </Figure>
          </div>
        ))}
      </div>
      {(isSalesOrder && needed != null) && (
        <div>
          <OrderLine
            ordered={ordered}
            needed={needed}
            neededLabel={neededFromLines ? "Needed by (from lines)" : undefined}
            daysLate={isPo && !isClosedOrder && trail?.state === "late" ? trail.days_late : null}
            saidAbove={isPo && badges.some((b) => b.status === "late")}
            closed={isClosedOrder}
            openState={f.get("open_state")?.value ?? obj.status?.state ?? trail?.state ?? null}
            receivedPct={got?.pct ?? null}
            stale={Boolean(custody?.historical)}
          />
        </div>
      )}
    </section>
  );

  const notOnRecord = (obj.not_found ?? []).map((n) => {
    const t = missingText(n, obj.label);
    return t ? t.charAt(0).toUpperCase() + t.slice(1) : t;
  });

  // an order's missing steps are said only once it is issued or released: a draft has none yet
  const orderState = f.get("status")?.value ?? "";
  const showNotOnRecord = !(isPo || isSalesOrder || isAo) || /^(issued|released)\b/i.test(orderState.trim());
  const orderLines = isPo || isSalesOrder;
  // the business tables' page of this record, when the door has one: its lines (an order)
  // or its invoices, what is owed and yearly figures (a customer or supplier), with each
  // number linking to its record. Its open orders stay the record page's own list.
  // an item's or a batch's page over the business tables (stock from the stock view, its
  // batches or QC readings) stands in for the record's raw field list
  const itemDoor = door && (door.kind === "product" || door.kind === "batch" || door.kind === "supplier_invoice") ? door : null;
  const doorAccount = (door?.sections ?? []).filter((s) => ["owed", "invoices", "years", "same_name"].includes(s.key) && s.rows.length > 0);

  const tabs = (
    <div
      role="tablist"
      aria-label="Record views"
      className="-mt-3 flex gap-1 border-b border-border text-[13px]"
      data-testid="record-tabs"
      onKeyDown={(e) => {
        if (e.key === "ArrowRight" || e.key === "ArrowLeft") {
          e.preventDefault();
          setTab((cur) => (cur === "overview" ? "history" : "overview"));
        }
      }}
    >
      {(["overview", "history"] as const).map((t) => (
        <button
          key={t}
          type="button"
          role="tab"
          aria-selected={tab === t}
          onClick={() => setTab(t)}
          {...hoverPrefetchProps(t === "history" && tab !== "history" ? `rec-hist:${obj.type}:${obj.object_id}` : null, () => prefetchRecordHistory?.(obj.type, obj.object_id))}
          className={cn("-mb-px cursor-pointer border-b-2 px-2.5 py-1.5 transition-colors focus-visible:outline-none focus-visible:text-fg", tab === t ? "border-accent font-medium text-fg" : "border-transparent text-muted hover:text-fg")}
          data-testid={`tab-${t}`}
        >
          {t === "overview" ? "Overview" : "History"}
        </button>
      ))}
    </div>
  );

  if (emailHandle)
    return (
      <div className="flex min-h-0 flex-1 flex-col" data-testid="record-page" data-solid-bar="">
        <Toolbar title={<Crumb type={obj.type} typeName={resolvedTypeLabel} title={head.title} />} actions={actions} pin={head.askLabel || head.title} />
        <SourceLoader key={emailHandle} handle={emailHandle} wide recordsGot={emailRecords} below={recordAsk} />
      </div>
    );

  if (tab === "history")
    return (
      <Frame
        crumb={<Crumb type={obj.type} typeName={resolvedTypeLabel} title={head.title} />}
        actions={actions}
        pin={head.askLabel || head.title}
        ask={recordAsk}
        main={
          <>
            <div className="space-y-4 pb-5">
              {header}
              {tabs}
            </div>
            <div className="border-t border-border/60 py-5">
              <RecordHistory type={obj.type} id={obj.object_id} />
            </div>
          </>
        }
      />
    );

  const mainCard = "border-t border-border/60 py-5 empty:hidden";
  const main = (
    <>
      <div className="space-y-4 pb-5">
        {header}
        {tabs}
        {isCustomer && conflictsOpen && <ConflictRows conflicts={conflicts} />}
        <Situation obj={obj} party={counterpart && "object_id" in counterpart && counterpart.object_id ? (counterpart as ObjectRef) : null} named={counterpart?.label ?? null} />
        {isPo && door ? null : figures}
      </div>
      {itemDoor && (
        <div className={mainCard}>
          <BizArticle page={itemDoor} skipLabels={counterpartHref ? new Set(["Supplier", "Product"]) : undefined} />
        </div>
      )}
      {/* an order's lines are its main content: right under the hero summary */}
      {isPo && door ? (
        <>
        <PoDocument door={door} lifecycle={lifecycle.data?.items[0] ?? null} read={lifecycleRead} custody={custody ?? null} number={poNumberOf(obj.label) ?? obj.label} linesVsHeader={doorLinesTotal ?? null} />
        {/* the lines the order's own read calls late stay listed, with how late */}
        {!pending.has("late") && <div className="pb-5"><LinesTable lines={lines.filter((l) => (l.days_late ?? 0) > 0)} title="Late lines" /></div>}
        </>
      ) : orderLines && doorLines ? (
        <div className="space-y-4 border-t border-border/60 py-5">
          <DoorSection s={doorLines} />
          {/* the lines the order's own read calls late stay listed, with how late */}
          {!pending.has("late") && <LinesTable lines={lines.filter((l) => (l.days_late ?? 0) > 0)} title="Late lines" />}
        </div>
      ) : (
        orderLines && (
          <div className={mainCard}>
            {pending.has("late") ? <SectionSkeleton name="late" title="Lines" lines={3} /> : <LinesTable lines={lines} />}
          </div>
        )
      )}
      {messageCard && (
        <div className={mainCard}>
          <MessageRecordCard msg={messageCard} />
        </div>
      )}
      <div className={mainCard}>
        <OnRecord obj={obj} />
      </div>
      {isParty && (
        <div className={mainCard}>
          <PartyPulse obj={obj} />
        </div>
      )}
      {isParty && doorAccount.map((s) => (
        <div key={s.key} className={mainCard}>
          <DoorSection s={s} />
        </div>
      ))}
      <div className={mainCard}>
        <KindSections obj={obj} />
      </div>
      {(isPo || isAo || isSalesOrder || isCustomer || (obj.proposals ?? []).length > 0) && (
        <div className={mainCard}>
          <NextStep obj={obj} head={head} card={card} cardState={cardState} onDone={setCardState} pending={trailPending && (isPo || isAo)} />
        </div>
      )}
      {!isCustomer && conflicts.length > 0 && (
        <div className="space-y-3">
          {conflicts.map((c, i) => (
            <ConflictCard key={i} conflict={c} />
          ))}
        </div>
      )}
      {isPo && (trailPending ? <SectionSkeleton name="trail" title="Supplier confirmation" lines={0} /> : <EtaCard eta={trail?.eta} />)}
      {isAo && (
        <div className={mainCard}>
          <AoSteps obj={obj} />
        </div>
      )}
      {walking && isParty ? (
        <div className={mainCard}>
          <WalkSkeleton part="orders" title="Orders" lines={3} />
        </div>
      ) : (
        <>
          {isSupplier && (
            <div className={mainCard}>
              <SupplierOrders obj={obj} />
            </div>
          )}
          {obj.customer && (
            <div className={mainCard}>
              <CustomerOrders c={obj.customer} fallbackOrders={salesOrders} />
            </div>
          )}
        </>
      )}
      {(isCustomer || isSalesOrder) && (
        <div className={mainCard}>
          {lazySections && obj.complete === false && !openedLazy.has("margin") && !obj.profitability ? (
            <LazySectionGate
              name="margin"
              title={isCustomer ? "Profitability" : "Margin"}
              hint="Calculate gross margin and cost breakdown on demand."
              onLoad={loadLazySection}
            />
          ) : pending.has("margin") ? (
            <SectionSkeleton name="margin" title={isCustomer ? "Profitability" : "Margin"} lines={3} />
          ) : (
            <MarginCard p={obj.profitability} order={isSalesOrder} objectId={obj.object_id} revenue={obj.customer?.revenue ?? []} choices={obj.profitability_choices ?? []} />
          )}
        </div>
      )}
      {!orderLines && (
        <div className={mainCard}>
          {isPo && pending.has("late") ? <SectionSkeleton name="late" title="Lines" lines={2} /> : <LinesTable lines={lines} />}
        </div>
      )}
      {(isPo || isSalesOrder || isCustomer) && trailPending ? (
        <div className={mainCard}>
          <SectionSkeleton name="trail" title={isPo ? "Evidence" : "Materials"} lines={3} />
        </div>
      ) : (
        <div className={mainCard}>
          <EvidenceTrailCard trail={cleanedTrail} inPage showNext={!(isPo || isAo)} showEta={!isPo} />
        </div>
      )}
      {custody && !(isPo && door) && (
        <div className={mainCard}>
          <CustodyRail custody={custody} />
        </div>
      )}
      {isPo && !door && (
        <div className={mainCard}>
          <PoLifecycleCard state={lifecycle} />
        </div>
      )}
      {lazySections && isPo && obj.complete === false && !openedLazy.has("landed_cost") && !obj.landed_cost ? (
        <div className={mainCard}>
          <LazySectionGate
            name="landed_cost"
            title="Landed cost"
            hint="Load freight, duty, and landed unit cost calculations."
            onLoad={loadLazySection}
          />
        </div>
      ) : pending.has("landed_cost") ? (
        isPo && <SectionSkeleton name="landed_cost" title="Landed cost" lines={0} />
      ) : (
        obj.landed_cost && obj.landed_cost.status !== "not_established" ? (
          <div className={mainCard}>
            <LandedCostCard lc={obj.landed_cost} />
          </div>
        ) : isPo && (openedLazy.has("landed_cost") || obj.landed_cost?.status === "not_established") ? (
          <div className={mainCard}>
            <section data-testid="landed-cost-empty">
              <SectionTitle>Landed cost</SectionTitle>
              <p className="text-[13px] text-muted">No landed cost entries recorded for this purchase order.</p>
            </section>
          </div>
        ) : null
      )}
      {FORMULA_TYPES.includes(obj.type) && (
        <div className={mainCard}>
          {lazySections && obj.complete === false && !openedLazy.has("formula") && !obj.formula ? (
            <LazySectionGate
              name="formula"
              title="Formula"
              hint="Read formula sheets, ingredient shares, and raw-material costs."
              onLoad={loadLazySection}
            />
          ) : pending.has("formula") ? (
            <SectionSkeleton name="formula" title="Formula" lines={3} />
          ) : (
            <FormulaCard f={obj.formula ?? null} />
          )}
        </div>
      )}
      {!walking && (
        <div className={mainCard}>
          <FulfilmentCard sections={links.fulfilment} />
        </div>
      )}
      {(() => {
        // a message the mail system or an app sent (a delivery report, an order confirmation
        // Sage mailed) is the record's document, never someone's conversation
        const isConversation = (l: LinkedItem) => (l.kind === "email" || l.kind === "teams") && !l.system_mail;
        const conversationLinked = resolvedLinked.filter(isConversation);
        const nonConversationLinked = resolvedLinked.filter((l) => !isConversation(l));
        const historyEvents =
          conversationLinked.length > 0
            ? (obj.timeline ?? []).filter((e) => e.system !== "Email" && e.system !== "Teams")
            : (obj.timeline ?? []);
        const hasHistorySection = isCustomer || isSalesOrder || isPo;
        const linkedForSection = hasHistorySection ? conversationLinked : resolvedLinked;
        const linkedTitle =
          linkedForSection.every((l) => l.kind === "email" || l.kind === "teams")
            ? "Conversations (Mail & Teams)"
            : "Conversations & documents";
        return (
          <>
            {hasHistorySection && (
              <div className={mainCard}>
                {walking ? (
                  <WalkSkeleton part="timeline" title="History" lines={4} />
                ) : isPo && !historyEvents.length && !resolvedLinked.length ? (
                  <LinkedActivity type={obj.type} id={obj.object_id} />
                ) : (
                  <History
                    events={historyEvents}
                    linked={nonConversationLinked}
                    partial={hiddenSome(obj)}
                    title="History"
                  />
                )}
              </div>
            )}
            {!walking && (
              <div className={mainCard}>
                <ImpactCard type={obj.type} id={obj.object_id} />
              </div>
            )}
            {DOCUMENT_LIST_TYPES.includes(obj.type) && (
              <div className={mainCard}>
                {lazySections && obj.complete === false && !openedLazy.has("documents") && !obj.documents ? (
                  <LazySectionGate
                    name="documents"
                    title="Sheets and mail"
                    hint="Load linked spreadsheets, PDFs, and email attachments."
                    onLoad={loadLazySection}
                  />
                ) : pending.has("documents") ? (
                  <SectionSkeleton name="documents" title="Sheets and mail" lines={3} />
                ) : (
                  <DocumentLists docs={obj.documents} />
                )}
              </div>
            )}
            {PACK_TYPES.includes(obj.type) && (
              <div className={mainCard}>
                <DocumentsSection type={obj.type} id={obj.object_id} />
              </div>
            )}
            {(given || FILE_TYPES.includes(obj.type)) && (
              <div className={mainCard}>
                <SafeBoundary label="Files">
                  <RecordFiles record={filesFor || obj.object_id} findName={given?.title ?? obj.label} />
                </SafeBoundary>
              </div>
            )}
            <div className={mainCard}>
              {walking ? (
                <WalkSkeleton part="linked" title="Conversations (Mail & Teams)" lines={3} />
              ) : (
                <Linked
                  items={linkedForSection}
                  withheld={obj.linked_withheld ?? 0}
                  unavailable={obj.linked_unavailable ?? 0}
                  countedAll={obj.linked_counted_all ?? true}
                  title={linkedTitle}
                />
              )}
            </div>
            {!walking && ((obj.possible ?? []).length > 0 || (obj.left_out ?? 0) > 0 || obj.older_unchecked) && (
              <div className={mainCard}>
                <PossiblyRelated items={obj.possible ?? []} leftOut={obj.left_out ?? 0} olderUnchecked={!!obj.older_unchecked} label={obj.label} />
              </div>
            )}
          </>
        );
      })()}
      {obj.type === "Product" && <LabelChangesSection objectId={obj.object_id} />}
      {["Product", "Customer", "SalesOrder", "AssemblyOrder"].includes(obj.type) && (
        lazySections && !labelRevisionsOpen ? (
          <div className={mainCard}>
            <div className="flex flex-wrap items-center justify-between gap-2" data-testid="lazy-section-label-revisions">
              <div>
                <h2 className="text-[13.5px] font-semibold text-fg">Label revisions</h2>
                <p className="text-[12px] text-muted">Check artwork and label file revisions on demand.</p>
              </div>
              <button
                type="button"
                onClick={() => setLabelRevisionsOpen(true)}
                className="btn btn-sm btn-soft"
              >
                <span>Load label revisions</span>
                <ChevronRight className="size-3.5" aria-hidden />
              </button>
            </div>
          </div>
        ) : (
          <LabelRevisionsSection objectId={obj.object_id} />
        )
      )}
      {showNotOnRecord && notOnRecord.length > 0 && (
        <details className="group" data-testid="not-found">
          <summary className="cursor-pointer list-none text-[13px] text-muted hover:text-fg" data-testid="not-found-summary">
            {notOnRecord.length === 1 ? "1 thing" : `${notOnRecord.length} things`} not on record yet
          </summary>
          <div className="mt-2">
            <Missing items={notOnRecord} />
          </div>
        </details>
      )}
      <HiddenNotice hidden={obj.hidden} />
    </>
  );

  /** Resolve a clickable href for a detail fact (Supplier, Customer, Product, Order, Batch, Lot, etc.). */
  const detailHrefOf = (label: string, value: string): string | null => {
    const l = label.toLowerCase();
    if ((l === "supplier" || l === "customer" || l === "product") && counterpartHref && counterpart?.label && value.toLowerCase().includes(counterpart.label.toLowerCase())) {
      return counterpartHref;
    }
    const wantTypes: Record<string, RegExp> = {
      supplier: /^(?:Supplier|Vendor)$/,
      customer: /^Customer$/,
      product: /^(?:Product|Item|FgItem)$/,
      "purchase order": /^PurchaseOrder$/,
      "customer order": /^SalesOrder$/,
      order: /^(?:SalesOrder|PurchaseOrder|AssemblyOrder|ManufacturingOrder)$/,
      batch: /^Batch$/,
      lot: /^(?:Lot|InventoryLot)$/,
      shipment: /^Shipment$/,
      receipt: /^Receipt$/,
    };
    const re = wantTypes[l];
    if (!re) return null;
    const pool: ObjectRef[] = [...(obj.related ?? []), ...(obj.links ?? []).flatMap((g) => g.records ?? [])];
    const hit = pool.find((r) => re.test(r.type) && (r.label.toLowerCase() === value.toLowerCase() || value.toLowerCase().includes(r.label.toLowerCase())));
    return hit ? refHref(hit) : null;
  };

  const railCard = "border-t border-border/60 pt-4 first:border-t-0 first:pt-0";
  const inspector = (
    <>
      {(facts.length > 0 || technicalFacts.length > 0) && !itemDoor && (
      <section className={railCard} data-testid="summary">
        {obj.type_label ? (
          // a raw source table (the schema gives it a business name): its fields are the source's own
          // column names, folded so they are never read as the record's described facts
          <details data-testid="source-fields">
            <summary className="cursor-pointer text-[12px] text-muted">Fields as {sourceNameOf(sources)} names them ({facts.length})</summary>
            <dl className="mt-2">
              {facts.map((k) => (
                <Property key={k.label} label={k.label} stacked={isLongDetailValue(k.label, k.value)}>
                  <SourcedValue source={k.source}>{k.value}</SourcedValue>
                </Property>
              ))}
            </dl>
          </details>
        ) : null}
        {!obj.type_label && facts.length > 0 && <SectionTitle>Details</SectionTitle>}
        {!obj.type_label && facts.length > 0 && (
          <dl>
            {facts.map((k) => {
              const displayValue = cleanLineLabel(k.label, k.value);
              const linkTo = detailHrefOf(k.label, displayValue);
              const isDaysLate = /^days?\s*late$/i.test(k.label.trim());
              const lateNum = isDaysLate ? Number(displayValue.trim().replace(/[^\d.-]/g, "")) : NaN;
              const urgentLate = Number.isFinite(lateNum) && lateNum > 0;
              return (
                <Property key={k.label} label={k.label} stacked={isLongDetailValue(k.label, displayValue)}>
                  {urgentLate ? (
                    <span
                      className={cn(
                        "inline-flex items-center rounded-md px-1.5 py-0.5 tabular-nums",
                        lateNum > 14 ? "bg-late/10 font-semibold text-late" : "bg-risk/12 font-medium text-risk",
                      )}
                      data-testid="days-late-urgent"
                    >
                      <SourcedValue source={k.source}>{displayValue}</SourcedValue>
                    </span>
                  ) : k.status && k.status !== "neutral" ? (
                    <span>
                      <StatusGlyph status={k.status} size={12} className="mr-1.5 inline-block align-[-1px]" />
                      {displayValue}
                    </span>
                  ) : linkTo ? (
                    <Link prefetch={false} href={linkTo} className="text-accent hover:underline">
                      {displayValue}
                    </Link>
                  ) : (
                    <SourcedValue source={k.source}>{displayValue}</SourcedValue>
                  )}
                </Property>
              );
            })}
          </dl>
        )}
        {technicalFacts.length > 0 && (
          <details className={facts.length > 0 || obj.type_label ? "mt-3 border-t border-border/60 pt-2.5" : undefined} data-testid="technical-details">
            <summary className="cursor-pointer text-[12px] text-muted hover:text-fg">Technical details ({technicalFacts.length})</summary>
            <dl className="mt-2">
              {technicalFacts.map((k) => (
                <Property key={k.label} label={k.label}>
                  <SourcedValue source={k.source}>{k.value}</SourcedValue>
                </Property>
              ))}
            </dl>
          </details>
        )}
      </section>
      )}
      {lazySections && obj.complete === false && !openedLazy.has("people") && (obj.people ?? []).length === 0 ? (
        <div className={railCard}>
          <LazySectionGate
            name="people"
            title="People"
            hint="Load contacts and owners."
            onLoad={loadLazySection}
            autoLoad={isPo}
          />
        </div>
      ) : (pending.has("people") || (obj.people ?? []).length > 0 || openedLazy.has("people")) && (
        <div className={railCard}>
          {pending.has("people") ? (
            <SectionSkeleton name="people" title="People" lines={2} />
          ) : (obj.people ?? []).length > 0 ? (
            <People people={obj.people ?? []} />
          ) : (
            <section data-testid="people-empty">
              <SectionTitle>People</SectionTitle>
              <p className="text-[13px] text-muted">No linked contacts on record.</p>
            </section>
          )}
        </div>
      )}
      {obj.type === "Person" && (
        lazySections && obj.complete === false && !openedLazy.has("knows") && !obj.knows ? (
          <div className={railCard}>
            <LazySectionGate
              name="knows"
              title="Works on"
              hint="Load top accounts and items."
              onLoad={loadLazySection}
            />
          </div>
        ) : (pending.has("knows") || obj.knows) && (
          <div className={railCard}>
            {pending.has("knows") ? <SectionSkeleton name="knows" title="Works on" lines={3} /> : <KnowsCard k={obj.knows ?? null} />}
          </div>
        )
      )}
      {(walking || byLink || otherRelated.length > 0) && (
        <div className={cn(railCard, "flex min-w-0 flex-col gap-3 empty:hidden")}>
          {walking ? <WalkSkeleton part="links" title="Linked records" lines={3} /> : byLink ? <LinkGroupsCard sections={links.linked} /> : <RelatedCard refs={otherRelated} />}
          <LinkExplorer type={obj.type} id={obj.object_id} label={head.title} compact />
        </div>
      )}
      {!(walking || byLink || otherRelated.length > 0) && (
        <div className={cn(railCard, "empty:hidden")}>
          <LinkExplorer type={obj.type} id={obj.object_id} label={head.title} />
        </div>
      )}
      {(sources.length > 0 || (!(isCustomer || isSalesOrder) && (walking || (obj.timeline ?? []).length > 0))) && (
        <div className={cn(railCard, "space-y-5")}>
          {sources.length > 0 && (
            <section>
              <SectionTitle>Sources</SectionTitle>
              <ul className="space-y-2">
                <ShowAll items={sources} first={5} as="li" noun="sources">{(src, i) => (
                  <li key={i} className="flex items-center gap-2.5 text-[13px]">
                    <SystemCode system={src.system} size={18} />
                    <span className="min-w-0 truncate">
                      <SourceChip source={src.label ? { ...src, label: fixBrokenSingular(src.label) } : src} record={head.title} />
                    </span>
                  </li>
                )}</ShowAll>
              </ul>
            </section>
          )}
          {!(isCustomer || isSalesOrder) && (walking ? <WalkSkeleton part="timeline" title="Activity" lines={3} /> : <Activity events={obj.timeline ?? []} />)}
        </div>
      )}
      {/* a record whose header holds every fact: the questions asked next about its kind, not the header again */}
      {!walking && facts.length === 0 && sources.length === 0 && (obj.people ?? []).length === 0 && !byLink && otherRelated.length === 0 && (
        <div className={railCard}>
          <AskNext
            type={obj.type}
            objectId={obj.object_id}
            label={head.title || recordLabel(obj.type, obj.label)}
            party={counterpart?.label ?? null}
            backHref={objectHref(obj.type, obj.object_id)}
            metadata={recordPortMeta}
            summaryMarkdown={recordPortSummary || undefined}
          />
        </div>
      )}
    </>
  );

  return <Frame crumb={<Crumb type={obj.type} typeName={resolvedTypeLabel} title={head.title} />} actions={actions} pin={head.askLabel || head.title} main={main} inspector={inspector} ask={recordAsk} />;
}

/** "2505" -> "2,505"; anything that is not a bare number as given. */
/** The page says some of what is linked is hidden from this reader (never how many). */
function hiddenSome(obj: ObjectPage): boolean {
  const h = obj.hidden;
  return !!h && (h.count === null || (typeof h.count === "number" && h.count > 0));
}

function grouped(v: string): string {
  // exact from the text: a value's real decimals are never rounded away (WEB-003)
  return groupDigits(v);
}

/** The needed-by date as the trail states it (its due-date step's, else its verdict's). */
function neededOf(obj: ObjectPage): string | null {
  const t = obj.trail?.trails?.[0];
  for (const s of t?.steps ?? []) {
    if (s.kind === "due_date") {
      const m = /(\d{4}-\d{2}-\d{2})/.exec(s.title);
      if (m) return m[1];
    }
  }
  const m = /needed-by date (\d{4}-\d{2}-\d{2})|requested-by date (\d{4}-\d{2}-\d{2})/.exec(t?.verdict ?? "");
  return m ? (m[1] ?? m[2]) : null;
}

/**
 * Aggregate received vs ordered across all PO lines from the business-table door when the PO has
 * multiple lines (so a partial receipt on Line 1 never silently omits Line 2 from the hero card).
 */
export function receivedAcrossLines(
  doorLines: BizTable | null | undefined,
  trailGot: ReturnType<typeof receivedOf>,
): (NonNullable<ReturnType<typeof receivedOf>> & { linesCaption?: string }) | null {
  if (!doorLines || doorLines.rows.length <= 1) return trailGot;
  const ordIdx = doorLines.columns.findIndex((c) => /^ordered$/i.test(c.trim()));
  const recIdx = doorLines.columns.findIndex((c) => /^received$/i.test(c.trim()));
  if (ordIdx < 0 || recIdx < 0) return trailGot;
  const unitIdx = doorLines.columns.findIndex((c) => /^(?:unit|uom)$/i.test(c.trim()));
  let totalOrd = 0;
  let totalRec = 0;
  let countedLines = 0;
  let shortLines = 0;
  const units = new Set<string>();
  for (const row of doorLines.rows) {
    const oRaw = row[ordIdx]?.number ?? row[ordIdx]?.text;
    const rRaw = row[recIdx]?.number ?? row[recIdx]?.text;
    const o = oRaw != null ? Number(String(oRaw).replace(/,/g, "")) : NaN;
    const r = rRaw != null ? Number(String(rRaw).replace(/,/g, "")) : 0;
    if (!Number.isFinite(o) || o <= 0) continue;
    const rec = Number.isFinite(r) ? r : 0;
    countedLines += 1;
    totalOrd += o;
    totalRec += rec;
    if (rec < o) shortLines += 1;
    if (unitIdx >= 0) {
      const u = (row[unitIdx]?.text ?? "").trim().toLowerCase();
      if (u) units.add(u);
    }
  }
  if (countedLines <= 1 || totalOrd <= 0) return trailGot;
  // Only replace or augment when we actually have receipt progress or trailGot was showing a single-line subset
  if (!trailGot && totalRec <= 0) return null;
  if (units.size > 1) {
    return { got: "Partly", of: "", uom: "", pct: null, lines: shortLines || countedLines };
  }
  const fmtQty = (n: number) => n.toLocaleString("en-CA", { maximumFractionDigits: 2 });
  const uom = units.size === 1 ? [...units][0] : (trailGot?.uom ?? "");
  return {
    got: fmtQty(totalRec),
    of: fmtQty(totalOrd),
    uom,
    pct: Math.round((totalRec / totalOrd) * 100),
    linesCaption: `${countedLines} lines`,
  };
}

/** Fallback needed-by date from the PO's business page: its header fact, its line-derived fact,
 * or the earliest expected receipt date across open lines (falling back to all lines). */
/** A PO's order day as its business row holds it (the door's "Ordered": the earliest day any copy
 * states, never a migration's load day) and the system that states it: the copy a date conflict
 * trusts, else the record's own order-date fact's; null without the door's day. */
export function orderedOn(obj: ObjectPage, door: BizPage | null | undefined): { at: string; system?: string | null } | null {
  // the date conflict's trusted side (the original record's day over a migrated copy's)
  const won = (obj.conflicts ?? []).filter((c) => /order date/i.test(c.field)).flatMap((c) => c.values).find((v) => v.trusted && dayOf(String(v.value)) !== null);
  const doorDay = door?.kind === "purchase_order" ? door.facts.find((x) => x.label === "Ordered" && x.value.day)?.value.day : undefined;
  const at = doorDay ?? (won ? new Date(dayOf(String(won.value))!).toISOString().slice(0, 10) : undefined);
  if (!at) return null;
  const own = factMap(obj.facts).get("order_date");
  const same = (v: string | undefined) => !!v && dayOf(v) !== null && dayOf(v) === dayOf(at);
  return { at, system: (won && same(String(won.value)) ? won.source.system : null) ?? (own && same(own.value) ? own.source?.system : null) };
}

export function doorNeededOf(door: BizPage | null | undefined): { iso: string; fromLines: boolean } | null {
  if (!door || door.kind !== "purchase_order") return null;
  const headerDay = door.facts.find((f) => f.label === "Needed by" && f.value.day)?.value.day;
  if (headerDay) return { iso: headerDay, fromLines: false };
  const lineFactDay = door.facts.find((f) => f.label === "Needed by (from lines)" && f.value.day)?.value.day;
  if (lineFactDay) return { iso: lineFactDay, fromLines: true };
  const lines = door.sections.find((s) => s.key === "lines" && s.rows.length > 0);
  if (!lines) return null;
  const expIdx = lines.columns.findIndex((c) => /^expected$/i.test(c.trim()));
  if (expIdx < 0) return null;
  const ordIdx = lines.columns.findIndex((c) => /^ordered$/i.test(c.trim()));
  const recIdx = lines.columns.findIndex((c) => /^received$/i.test(c.trim()));
  const openDates: string[] = [];
  const allDates: string[] = [];
  for (const row of lines.rows) {
    const cell = row[expIdx];
    const day = cell && !cell.hidden ? cell.day : null;
    if (!day) continue;
    const iso = day.slice(0, 10);
    allDates.push(iso);
    const ord = ordIdx >= 0 ? row[ordIdx]?.number : null;
    const rec = recIdx >= 0 ? row[recIdx]?.number : null;
    const isOpen = ord == null || rec == null || Number(rec) < Number(ord);
    if (isOpen) openDates.push(iso);
  }
  const chosen = openDates.length > 0 ? openDates : allDates;
  if (chosen.length === 0) return null;
  chosen.sort();
  return { iso: chosen[0], fromLines: true };
}

/** True when a purchase/sales order is closed, cancelled, or fully received across its lines
 * so the order timeline never displays an active red "N days late" banner. */
export function isClosedOrderRecord(
  statusText: string | null | undefined,
  received: ReturnType<typeof receivedAcrossLines>,
  doorLines: BizTable | null | undefined,
): boolean {
  if (/^(?:closed|complete|completed|cancelled|canceled|received|invoiced|void|done)\b/i.test((statusText ?? "").trim())) {
    return true;
  }
  if (received && received.pct != null && received.pct >= 100 && !received.lines) {
    return true;
  }
  if (doorLines && doorLines.rows.length > 0) {
    const ordIdx = doorLines.columns.findIndex((c) => /^ordered$/i.test(c.trim()));
    const recIdx = doorLines.columns.findIndex((c) => /^received$/i.test(c.trim()));
    if (ordIdx >= 0 && recIdx >= 0) {
      let counted = 0;
      let allReceived = true;
      for (const row of doorLines.rows) {
        const oRaw = row[ordIdx]?.number ?? row[ordIdx]?.text;
        const rRaw = row[recIdx]?.number ?? row[recIdx]?.text;
        const o = oRaw != null ? Number(String(oRaw).replace(/,/g, "")) : NaN;
        const r = rRaw != null ? Number(String(rRaw).replace(/,/g, "")) : NaN;
        if (!Number.isFinite(o) || o <= 0) continue;
        counted += 1;
        if (!Number.isFinite(r) || r < o) {
          allReceived = false;
          break;
        }
      }
      if (counted > 0 && allReceived) return true;
    }
  }
  return false;
}
