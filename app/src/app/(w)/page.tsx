"use client";

// Home, a desk each person arranges. It opens on their department's preset (Purchasing, Quality,
// Sales and service, Production, Finance, or company-wide for the owner) and every module can be
// added, removed, resized and moved, by dragging or with the arrow buttons; "Reset" goes back to
// the department's default. Modules pack into a 12-column grid by their measured height, so a
// short module never leaves a hole beside a tall one. The data is the same as before: what needs
// you (worked in place), today's meetings, metrics from the Insights list the server scopes to the
// reader, late purchase orders, Assist, and any Insights list. Full alerts and late views stay at
// /?show=alerts|late.
import { AlignLeft, ArrowDown, ArrowLeft, ArrowUp, ArrowUpRight, BarChart3, Bell, BookOpen, CalendarDays, Check, ChevronRight, Clock3, Copy, CornerDownLeft, ExternalLink, GripVertical, Hash, Inbox as InboxIcon, LayoutGrid, LineChart, Loader2, Mail, MessageSquareText, Minus, Pencil, Percent, Plus, RotateCcw, Search, Send, SlidersHorizontal, Sparkles, Table2, TrendingUp, Workflow, X } from "@/lib/icons";
import dynamic from "next/dynamic";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { Suspense, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Dialog } from "radix-ui";
import { plainError } from "@/lib/errors";
import { getAssistJobs, getAssistWorkflows, getAutopilotDrafts, invalidateAssistCaches, requestDraft, getInsight, getInsights, getLateList, getObjectCore, getSource, readPath, runAssistWorkflow, suggest } from "@/lib/api";
import { ApiError } from "@/lib/errors";
import { rateSourceCaption } from "@/components/ui/currency-audit-strip";
import { combinedFieldOf, combinedMonth, combinedParts, rateStatement, useCombinedAudit, type CombinedField, type CombinedMonth } from "@/lib/combined-money";
import { assistItemPortPayload, meetingPortPayload, portToAsk } from "@/lib/ask-port";
import { onViewingAs, viewingAs, type ViewingAs } from "@/lib/view-as";
import { MC_TASKS, readableFields } from "../_core/records";
import type { CurrencyAuditBucketModel, HomeNeedItem, HomeNeeds, InsightInfo, InsightList, InsightResult, MeasureInfo } from "@/lib/types";
import type { AssistJob, PreparedItem } from "@/lib/api";
import { cellText, colLabel } from "@/components/answer-format";
import { applyChartKindOverride, compatibleChartKinds, extractKpiSummary, isPercentageMetric, pickDefaultCanvasIds, rowsToDrawnChart, type TileChartKind } from "@/components/insights/bento-layout";
import type { CreateInsightChartChoice, CreateInsightLayout } from "@/components/insights/create-insight-modal";
import { SafeBoundary } from "@/components/ui/safe-boundary";
import { Sheet, useHostDrawer } from "@/components/ui/sheet";
import { cleanSenderName } from "@/components/comms/clean-message";

const CleanMessageBody = dynamic(() => import("@/components/source-view").then((m) => m.CleanMessageBody));
const SourceLoader = dynamic(() => import("@/components/source-view").then((m) => m.SourceLoader));
const Piece = dynamic(() => import("./parts").then((m) => m.Piece));
const CardEvidencePanel = dynamic(() => import("@/components/card-evidence").then((m) => m.CardEvidencePanel));

const AlertsView = dynamic(() => import("@/components/home/alerts-view").then((m) => m.AlertsView));
const LateView = dynamic(() => import("@/components/home/late-view").then((m) => m.LateView));
const ChartView = dynamic(() => import("@/components/charts/chart-view").then((m) => m.ChartView), {
  loading: () => <div className="h-[240px] rounded-[12px] bg-[var(--w-well)]" />,
});
const InsightNewsList = dynamic(() => import("@/components/insights/news").then((m) => m.InsightNewsList));
const CreateInsightModal = dynamic(() => import("@/components/insights/create-insight-modal").then((m) => m.CreateInsightModal));
const CreateTriggerModal = dynamic(() => import("@/components/insights/create-trigger-modal").then((m) => m.CreateTriggerModal));
import { ago, at, clock, money, useLoad } from "../(main)/live";
import { isEmptyPreparedShell, itemTitle, jobTitle, readyCount, stripPreparedLead, useHome, useMe } from "../_core/data";
import { nextStep, useItem, useNeedActions } from "../_core/run";
import { startJob } from "../_core/search";
import { useUrlState } from "../_core/url";
import { bucketParts } from "@/lib/late";
import { FILLING_MAX_RETRIES, HEAD_TITLE_CLASS, fillingRetryDelay, fitLayout, formatHomeMetric, insightRowHref, isNonScalarMeasure, kpiCompareText, kpiCompareTone, kpiDeltas, latePoBadgeState, MONEY_COL, shownOfTotal, totalsPerCurrency, monthFigure, orderInsightListRows, replyUnknownNote, pickInsightListColumns, pickKpiFallbackId, viewAsHomeMods, MODULES, NEEDS_ORDER, needsOrder, PRESET_LABEL, PRESETS, presetFor, SECTION_LABEL, SECTIONS, SIZE_LABEL, SPAN, useHomeLayout, type Mod, type ModType, type Preset, type KpiDelta, type Section, type Size } from "./home-modules";
import { cleanLeadingHandle, decodeEscapes, fieldLabel, fieldValue, formatPersonName, isInternalField, isUnsetDate, safeHref, typeLabel } from "@/lib/format";
import { externalOpenLabel, Inline, messageHeading, Rich, smooth } from "./parts-text";
import { Avatar, publishHomeDecisions, useW, Who } from "./shell";
import { GlassSelect, LiquidGlidePill, PageBar, SlideSeg, useGlass } from "./glass";
import { CalendarBlank as PhCalendar, ChartBar as PhChart, ChartLineUp as PhTrend, FlowArrow as PhFlow, ShoppingCart as PhCart, Tray as PhTray } from "@/lib/nav-icons";
import { leftOutLines, leftOutShort, type LeftOut } from "@/lib/left-out";

type HomeData = ReturnType<typeof useHome>;
type LayoutApi = ReturnType<typeof useHomeLayout>;

const dshort = (s: string) => s.replace(/,?\s*\d{4}$/, "");

function formatCurrencyMentions(text: string): string {
  const fmt = (whole: string, frac: string | undefined, cur: string) => {
    const num = Number(`${whole.replace(/,/g, "")}${frac ? `.${frac}` : ""}`);
    if (!Number.isFinite(num)) return null;
    const sym = cur === "EUR" ? "€" : cur === "GBP" ? "£" : "$";
    const formatted = new Intl.NumberFormat("en-US", {
      minimumFractionDigits: frac ? 2 : 0,
      maximumFractionDigits: frac ? 2 : 0,
    }).format(num);
    return `${sym}${formatted} ${cur}`;
  };
  return text
    .replace(
      /(^|[^\w$.,])(\d{1,3}(?:,\d{3})*|\d+)(?:\.(\d{1,2}))?\s+(USD|CAD|EUR|GBP)\b/g,
      (_m, prefix: string, whole: string, frac: string | undefined, cur: string) => {
        const f = fmt(whole, frac, cur);
        return f ? `${prefix}${f}` : _m;
      },
    )
    .replace(
      /(^|[^\w$.,])(USD|CAD|EUR|GBP)\s+(\d{1,3}(?:,\d{3})*|\d+)(?:\.(\d{1,2}))?\b/g,
      (_m, prefix: string, cur: string, whole: string, frac: string | undefined) => {
        const f = fmt(whole, frac, cur);
        return f ? `${prefix}${f}` : _m;
      },
    );
}

function escapeRe(s: string): string {
  return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function cleanNeedCopy(raw: string, title?: string | null): string {
  let out = decodeEscapes(raw)
    .replace(/\s*Only you can see this\.?\s*$/i, "")
    .replace(/\s*\(not rechecked since the rules changed[^)]*\)/gi, "")
    .replace(
      /This could not be re-checked\s*\(the reading of its message is gone\)\.?/gi,
      "Original message is no longer available for re-checking.",
    )
    .replace(
      /the reading of its message is gone/gi,
      "the original message is no longer available",
    )
    .trim();
  if (title && title.trim()) {
    const dupRe = new RegExp(`\\s*\\(${escapeRe(title.trim())}\\)\\s*$`, "i");
    out = out.replace(dupRe, "").trim();
  }
  return formatCurrencyMentions(out);
}

function customerImpactOf(i: HomeNeedItem): number {
  if (i.amount?.amount != null) {
    const n = Math.abs(Number(String(i.amount.amount).replace(/,/g, "")));
    if (Number.isFinite(n) && n > 0) return n;
  }
  const text = i.line ?? "";
  const rateMatch = /(?:run-rate\s+of|down\s+from\s+a\s+usual|against\s+a\s+usual)\s+(?:(?:CAD|USD)\s*)?\$?([\d,]+(?:\.\d{1,2})?)/i.exec(text);
  if (rateMatch) {
    const rate = Number(rateMatch[1].replace(/,/g, ""));
    if (Number.isFinite(rate)) {
      const recMatch = /(?:orders?\s+down\s+\d+%\s*:\s*|ordered\s+)(?:(?:CAD|USD)\s*)?\$?([\d,]+(?:\.\d{1,2})?)/i.exec(text);
      const recent = recMatch ? Number(recMatch[1].replace(/,/g, "")) : 0;
      return Math.max(0, rate - (Number.isFinite(recent) ? recent : 0));
    }
  }
  return 0;
}

const lineOf = (i: HomeNeedItem) =>
  cleanNeedCopy(i.line === "Only you can see this." ? i.quote ?? "" : i.line, i.title);

export function presentNeedItem(i: HomeNeedItem): { title: string; sub: string } {
  let sub = stripPreparedLead(lineOf(i));
  const rawTitle = stripPreparedLead(i.title);
  if (i.object_type === "Batch" && rawTitle) {
    const hold = /quality hold since it was made on ([A-Z][a-z]{2} \d{1,2}, \d{4})/.exec(sub);
    const product = /\((.+)\) is on quality hold/.exec(sub)?.[1];
    return { title: `Batch ${rawTitle}`, sub: [product, hold ? `on hold since ${dshort(hold[1])}` : null].filter(Boolean).join(", ") || sub };
  }
  if (rawTitle && sub.toLowerCase().startsWith(rawTitle.toLowerCase())) {
    sub = sub.slice(rawTitle.length).replace(/^[\s,:.-]+/, "");
  }
  let cleanTitle = stripPreparedLead(cleanLeadingHandle(rawTitle));
  let cleanSub = stripPreparedLead(cleanNeedCopy(cleanLeadingHandle(sub, i.kind !== "alert" ? i.person : null), cleanTitle));
  if (!cleanTitle) {
    const askLine = stripPreparedLead(cleanNeedCopy(i.ask ?? ""));
    const quoteLine = (cleanNeedCopy(i.quote ?? "") || "")
      .split("\n")
      .map((l) => stripPreparedLead(l))
      .find((l) => l && !/^(hi|hello|hey|thanks|thank you)\b/i.test(l)) ?? "";
    const firstFact = stripPreparedLead(cleanNeedCopy(i.facts?.[0] ?? ""));
    const synthesized =
      askLine ||
      cleanSub ||
      quoteLine ||
      firstFact ||
      (i.object_type && i.object_id ? `${typeLabel(i.object_type)} ${i.object_id}` : "") ||
      (i.person ? `Message from ${formatPersonName(i.person)}` : "Action item");
    cleanTitle = synthesized.length > 90 ? `${synthesized.slice(0, 88).trimEnd()}…` : synthesized;
    if (cleanSub && cleanSub.toLowerCase() === synthesized.toLowerCase()) {
      cleanSub = quoteLine && quoteLine.toLowerCase() !== synthesized.toLowerCase() ? quoteLine : "";
    }
  }
  if (/^\d{5,}$/.test(cleanTitle)) {
    const orderForMatch = /^Order\s+([A-Z0-9-]+)\s+for\s+(.+?)\s+(lost\b.+|billed\b.+|cost\b.+|is\b.+|has\b.+)$/i.exec(cleanSub);
    if (orderForMatch) {
      const [, orderNo, customer, rest] = orderForMatch;
      const invoiceId = cleanTitle;
      cleanTitle = `${customer.trim()} · Order ${orderNo}`;
      cleanSub = `Invoice ${invoiceId} ${rest.charAt(0).toLowerCase()}${rest.slice(1)}`;
    } else if (i.object_type) {
      cleanTitle = `${typeLabel(i.object_type)} ${cleanTitle}`;
    }
  }
  return { title: cleanTitle, sub: cleanSub };
}
const present = presentNeedItem;

/** Cap pie/donut charts at top 6 slices plus an "Other" bucket so dense lists stay readable. */
function capPieChart<T extends { kind: string; labels: string[]; series: { values: (number | null)[] }[] }>(
  chart: T | null,
  maxSlices = 6,
): T | null {
  if (!chart || (chart.kind !== "pie" && chart.kind !== "donut")) return chart;
  if (chart.labels.length <= maxSlices + 1 || !chart.series.length) return chart;
  const primary = chart.series[0];
  const entries = chart.labels
    .map((label, idx) => {
      const v = primary.values[idx];
      return { label, value: typeof v === "number" && Number.isFinite(v) && v > 0 ? v : 0 };
    })
    .filter((e) => e.value > 0)
    .sort((a, b) => b.value - a.value);
  if (entries.length <= maxSlices + 1) return chart;
  const top = entries.slice(0, maxSlices);
  const restSum = entries.slice(maxSlices).reduce((sum, e) => sum + e.value, 0);
  const nextLabels = restSum > 0 ? [...top.map((e) => e.label), "Other"] : top.map((e) => e.label);
  const nextValues = restSum > 0 ? [...top.map((e) => e.value), restSum] : top.map((e) => e.value);
  return {
    ...chart,
    labels: nextLabels,
    series: [{ ...primary, values: nextValues }],
  };
}
const curMonth = () => new Intl.DateTimeFormat("en-CA", { year: "numeric", month: "2-digit", timeZone: "America/Toronto" }).format(new Date()).slice(0, 7);
/** A period the measures return ("2026-11-01") as people say it: "November" (or "so far" while it runs). */
const monthName = (s: string) => {
  const m = /^(\d{4})-(\d{2})-01$/.exec(s.trim());
  if (!m) return { name: s, running: false };
  const name = new Intl.DateTimeFormat("en-CA", { month: "long", timeZone: "UTC" }).format(new Date(`${m[1]}-${m[2]}-01T00:00:00Z`));
  return { name, running: `${m[1]}-${m[2]}` === curMonth() };
};

function WHomeInner() {
  const [show] = useUrlState<"home" | "alerts" | "late">("show", "home", ["home", "alerts", "late"]);
  if (show === "alerts") return <Full title="Alerts"><AlertsView /></Full>;
  if (show === "late") return <Full title="Late purchase orders"><LateView /></Full>;
  return <Desk />;
}

export default function WHome() {
  return (
    <Suspense fallback={null}>
      <WHomeInner />
    </Suspense>
  );
}
function Full({ children }: { title?: string; children: React.ReactNode }) {
  return <div className="wn home-keep mx-auto min-h-[calc(100dvh-20px)] max-w-[1200px] px-4 pt-2 pb-16 sm:px-6">{children}</div>;
}

/* ---------- the desk ---------- */
function Desk() {
  const [va, setVa] = useState<ViewingAs | null>(null);
  useEffect(() => {
    setVa(viewingAs());
    return onViewingAs(() => setVa(viewingAs()));
  }, []);
  const h = useHome();
  const me = useMe();
  const homeDecisionsCount = h.groups.you.length;
  useEffect(() => {
    if (!h.needs.loading && !h.needs.error && h.needs.data) {
      publishHomeDecisions(va?.key ?? "", homeDecisionsCount);
    }
  }, [h.needs.loading, h.needs.error, h.needs.data, va?.key, homeDecisionsCount]);
  const start = presetFor(me.roles, me.owner, {
    accessLabel: me.accessLabel,
    teamLeader: me.teamLeader,
    canReadFinance: me.canReadFinance,
    fullRead: me.fullRead,
  });
  const insights = useLoad((s) => getInsights(s), [va?.key]);
  const catalog = useMemo(() => insights.data?.items ?? [], [insights.data]);
  const measures = useMemo(() => insights.data?.measures ?? [], [insights.data]);
  // the start learned from what the person (or the one viewed as) works on; their own saved
  // arrangement still wins (useHomeLayout)
  const homeFit = insights.data?.home ?? null;
  const fitted = useMemo(() => fitLayout(homeFit, start, measures), [homeFit, start, measures]);
  const lay = useHomeLayout(me.who, start, va ? null : fitted);
  const [editing, setEditing] = useState(false);
  const [gallery, setGallery] = useState(false);
  const [making, setMaking] = useState<{ mode: "measure" | "custom"; prompt: string; chartKind?: CreateInsightChartChoice } | null>(null);
  const [alertTarget, setAlertTarget] = useState<string | null>(null);
  const [drag, setDrag] = useState<string | null>(null);
  const [kpiFallbacks, setKpiFallbacks] = useState<Record<string, string>>({});
  const [hiddenKpiKeys, setHiddenKpiKeys] = useState<string[]>([]);
  useEffect(() => {
    setKpiFallbacks({});
    setHiddenKpiKeys([]);
  }, [va?.key]);
  const onKpiFallback = useCallback((key: string, id: string | undefined) => {
    setKpiFallbacks((prev) => {
      if (!id) {
        if (!(key in prev)) return prev;
        const next = { ...prev };
        delete next[key];
        return next;
      }
      return prev[key] === id ? prev : { ...prev, [key]: id };
    });
  }, []);
  const onDropRedactedKpi = useCallback((key: string, drop: boolean) => {
    setHiddenKpiKeys((prev) => {
      const has = prev.includes(key);
      if (drop && !has) return [...prev, key];
      if (!drop && has) return prev.filter((k) => k !== key);
      return prev;
    });
  }, []);
  const { tell } = useW();
  const visibleMods = useMemo(() => {
    const rawBase = va ? (fitted ? fitted.mods : viewAsHomeMods(catalog, lay.l.mods)) : lay.l.mods;
    if (editing) return rawBase;
    const base = hiddenKpiKeys.length > 0 ? rawBase.filter((m) => !(m.type === "kpi" && hiddenKpiKeys.includes(m.key))) : rawBase;
    // Balance compact View-As / small-card layouts (1-4 non-Ask cards, e.g. Connie's desk) so
    // rows always fill all 12 grid columns cleanly without a 2-column blank void.
    const nonAsk = base.filter((m) => m.type !== "ask");
    const hasManualGrid = nonAsk.some((m) => Boolean(m.cols || m.h));
    if (!hasManualGrid && nonAsk.length > 0 && nonAsk.length <= 4) {
      const needsMod = nonAsk.find((m) => m.type === "needs");
      const secOrder = needsOrder(needsMod?.sections);
      const needsGroups: Record<Section, HomeNeedItem[]> = {
        decisions: h.groups.you,
        holds: h.groups.quality,
        customers: h.groups.customers,
        waiting: h.groups.waiting,
        other: h.groups.other,
      };
      const needsEmpty = !h.needs.loading && !h.needs.error && secOrder.reduce((n, s) => n + needsGroups[s].length, 0) === 0;
      const balanced = nonAsk.map((m, idx): Mod => {
        if (nonAsk.length === 1) return { ...m, size: "xl", cols: 12 };
        if (nonAsk.length === 2) return { ...m, size: "m", cols: 6 };
        if (nonAsk.length === 3) {
          if (needsEmpty) return { ...m, size: "s", cols: 4 };
          if (m.type === "needs") return { ...m, size: "xl", cols: 12 };
          return { ...m, size: "m", cols: 6 };
        }
        // 4 cards: either two balanced 6+6 rows (when Needs is empty) or 8+4 over 6+6
        if (needsEmpty) return { ...m, size: "m", cols: 6 };
        if (m.type === "needs") return { ...m, size: "l", cols: 8 };
        if (idx === 1 && nonAsk[0]?.type === "needs") return { ...m, size: "s", cols: 4 };
        return { ...m, size: "m", cols: 6 };
      });
      let bi = 0;
      return base.map((m) => (m.type === "ask" ? m : balanced[bi++]));
    }
    if (h.needs.loading || h.needs.error) return base;
    const needsMod = base.find((m) => m.type === "needs");
    if (!needsMod || needsMod.cols || needsMod.h) return base;
    const secOrder = needsOrder(needsMod.sections);
    const needsGroups: Record<Section, HomeNeedItem[]> = {
      decisions: h.groups.you,
      holds: h.groups.quality,
      customers: h.groups.customers,
      waiting: h.groups.waiting,
      other: h.groups.other,
    };
    const openCount = secOrder.reduce((n, s) => n + needsGroups[s].length, 0);
    if (openCount > 0) return base;
    // When "Needs you" is empty, pair it cleanly in a balanced 3-up compact row with Today and Assist
    // (4 + 4 + 4 = 12 cols) so Assist never collapses into a floating island below Late POs.
    const compactRowTypes = new Set<ModType>(["needs", "today", "assist"]);
    const compactMods: Mod[] = [];
    for (const type of ["needs", "today", "assist"] as const) {
      const found = base.find((m) => m.type === type);
      if (found) {
        compactMods.push(
          type === "needs" ? { ...found, size: "s", cols: 4 } : found,
        );
      }
    }
    if (compactMods.length < 2) return base;
    const out: Mod[] = [];
    let inserted = false;
    for (const m of base) {
      if (compactRowTypes.has(m.type)) {
        if (!inserted) {
          out.push(...compactMods);
          inserted = true;
        }
        continue;
      }
      out.push(m);
    }
    // When moving Assist up leaves Late POs + Pulse as a 2-card narrow row (4+4=8 cols),
    // widen both to 6+6 so every lower-Home row fills all 12 columns cleanly without an orphan gap.
    const lateIdx = out.findIndex((m) => m.type === "late" && m.size === "s" && !m.cols && !m.h);
    const pulseIdx = out.findIndex((m) => m.type === "pulse" && m.size === "s" && !m.cols && !m.h);
    if (lateIdx >= 0 && pulseIdx >= 0 && Math.abs(lateIdx - pulseIdx) === 1) {
      out[lateIdx] = { ...out[lateIdx], size: "m", cols: 6 };
      out[pulseIdx] = { ...out[pulseIdx], size: "m", cols: 6 };
    }
    return out;
  }, [va, fitted, catalog, lay.l.mods, editing, hiddenKpiKeys, h.needs.loading, h.needs.error, h.groups.you, h.groups.quality, h.groups.customers, h.groups.waiting, h.groups.other]);
  const kpiSiblingsByKey = useMemo(() => {
    const kpiMods = visibleMods.filter((m) => m.type === "kpi");
    const map = new Map<string, string[]>();
    for (const m of kpiMods) {
      const others: string[] = [];
      for (const o of kpiMods) {
        if (o.key === m.key) continue;
        if (o.insight) others.push(o.insight);
        const fb = kpiFallbacks[o.key];
        if (fb) others.push(fb);
      }
      map.set(m.key, others);
    }
    return map;
  }, [visibleMods, kpiFallbacks]);
  const layoutSig = useMemo(
    () => visibleMods.map((m) => `${m.key}:${m.size}:${m.cols ?? ""}:${m.h ?? ""}`).join("|"),
    [visibleMods],
  );
  const grid = useMasonry([layoutSig, lay.l.density, editing]);
  const hour = Number(new Intl.DateTimeFormat("en-CA", { hour: "numeric", hour12: false, timeZone: "America/Toronto" }).format(new Date()));
  const displayFirst = va ? va.name.split(/\s+/)[0] : me.first;
  useEffect(() => {
    if (!editing) return;
    const k = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !e.defaultPrevented && !gallery && !making && alertTarget === null && !document.querySelector('[role="dialog"]')) {
        setEditing(false);
      }
    };
    window.addEventListener("keydown", k);
    return () => window.removeEventListener("keydown", k);
  }, [editing, gallery, making, alertTarget]);
  const addFromStudio = useCallback((id: string, title: string, layout?: CreateInsightLayout, defaultKind?: string) => {
    const pickedKind = layout?.chartKind;
    const isKpi = pickedKind === "kpi" || (!pickedKind && (defaultKind === "kpi" || /^measure_/.test(id)));
    const homeChart = pickedKind && HOME_CHART_KIND_SET.has(pickedKind) ? pickedKind : undefined;
    lay.add({
      type: isKpi ? "kpi" : "insight",
      size: homeSizeFromLayout(layout, isKpi ? "s" : "m"),
      insight: id,
      ...(homeChart ? { view: { chartKind: homeChart } } : {}),
    });
    tell({ text: `${title} added to Home` });
  }, [lay, tell]);
  return (
    <div className="wn home-keep mx-auto max-w-[1360px] px-4 pt-2 pb-28 sm:px-6 md:px-8">
      <PageBar title={va ? `Home, ${va.name}` : `Home, ${PRESET_LABEL[lay.l.preset]} view`}>
        {editing
          ? <button type="button" className="btn btn-primary" onClick={() => setEditing(false)}>Done</button>
          : null}
      </PageBar>
      <header className="mt-1 flex flex-wrap items-end justify-between gap-3">
        <div className="min-w-0">
          <p className="text-[14px] font-medium text-[var(--w-ink-3)]">{new Intl.DateTimeFormat("en-CA", { weekday: "long", month: "long", day: "numeric", timeZone: "America/Toronto" }).format(new Date())}<span className="mx-1.5 text-muted">/</span>{va ? `Viewing ${va.name}'s desk` : `${PRESET_LABEL[lay.l.preset]} view`}</p>
          <h1 className="hello mt-0.5 text-[30px] leading-[36px] font-semibold tracking-[-0.025em]">{hour < 12 ? "Good morning" : hour < 17 ? "Good afternoon" : "Good evening"}{displayFirst ? `, ${displayFirst}` : ""}</h1>
        </div>
        {!editing && (
          <div className="flex shrink-0 items-center gap-2">
            <Link
              href="/meetings?view=weekly"
              data-testid="home-weekly-review-link"
              className="btn shrink-0"
            >
              <BookOpen className="size-4 shrink-0 text-[var(--t-meetings)] max-sm:hidden" aria-hidden />
              <span>Weekly review</span>
            </Link>
            {!va && (
              <button type="button" className="btn shrink-0" onClick={() => setEditing(true)}>
                <LayoutGrid className="size-4 shrink-0 max-sm:hidden" />
                Customize
              </button>
            )}
          </div>
        )}
      </header>

      {!va && (
        <div className="mt-4">
          <SafeBoundary label="Scheduled findings">
            <InsightNewsList />
          </SafeBoundary>
        </div>
      )}

      {((!va && (lay.l.preset === "production" || me.roles.some((r) => /prod|sched|mfg|plant|warehouse/i.test(r)))) ||
        (Boolean(va) &&
          !visibleMods.some((m) => m.type === "kpi" && m.insight === "measure_revenue") &&
          visibleMods.some((m) => m.type === "kpi" && m.insight === "measure_batches_produced"))) && (
        <SafeBoundary label="Production schedule summary">
          <HomeScheduleBanner vaKey={va?.key ?? ""} />
        </SafeBoundary>
      )}

      {!editing && (hiddenKpiKeys.length > 0 || Object.keys(kpiFallbacks).length > 0) && (() => {
        // a card with nothing to show is replaced or hidden, and said so here, never silently
        const titleOf = (k: string) => { const id = lay.l.mods.find((x) => x.key === k)?.insight; const it = catalog.find((c) => c.id === id); return it ? short(it.title) : id ?? k; };
        const hidden = hiddenKpiKeys.length, swapped = Object.keys(kpiFallbacks).filter((k) => !hiddenKpiKeys.includes(k)).length;
        const words = [
          hidden ? `${hidden} ${hidden === 1 ? "card" : "cards"} hidden` : null,
          swapped ? `${swapped} ${swapped === 1 ? "card" : "cards"} replaced` : null,
        ].filter(Boolean).join(", ");
        const names = [...hiddenKpiKeys, ...Object.keys(kpiFallbacks).filter((k) => !hiddenKpiKeys.includes(k))].map(titleOf).join(", ");
        return <p className="mt-5 text-[12.5px] text-[var(--w-ink-3)]" data-testid="home-kpi-hidden-note" title={`No data to show for: ${names}`}>{`${words}: no data to show`}</p>;
      })()}
      <div ref={grid} className="desk mt-7" data-editing={editing ? "" : undefined}>
        {visibleMods.map((m, i) => (
          <Frame key={m.key} m={m} i={i} n={visibleMods.length} lay={lay} editing={editing} drag={drag} setDrag={setDrag}>
            <SafeBoundary label={m.title || MODULES.find((x) => x.type === m.type)?.title || "Module"} resetKey={m.key}>
              <Module m={m} h={h} lay={lay} editing={editing} catalog={catalog} measures={measures} onSetAlert={(name) => setAlertTarget(name)} va={va} siblingKpiIds={kpiSiblingsByKey.get(m.key)} onKpiFallback={onKpiFallback} onDropRedactedKpi={onDropRedactedKpi} />
            </SafeBoundary>
          </Frame>
        ))}
        {editing && (
          <button type="button" onClick={() => setGallery(true)} className="mod mod-s add-tile" aria-label="Add a module">
            <div className="mod-body grid h-[148px] place-items-center rounded-[18px] text-[15px] font-semibold text-[var(--w-accent)]"><span className="flex items-center gap-2"><Plus className="size-5" />Add a module</span></div>
          </button>
        )}
      </div>
      {lay.ready && lay.l.mods.length === 0 && !editing && <p className="t-read mt-6 text-[var(--w-ink-2)]">Home is empty. <button type="button" className="font-semibold text-[var(--w-accent)] hover:underline" onClick={() => setEditing(true)}>Add modules</button> or <button type="button" className="font-semibold text-[var(--w-accent)] hover:underline" onClick={lay.reset}>go back to your starting Home</button>.</p>}

      {editing && <EditBar lay={lay} start={start} learned={learnedWhy(homeFit)} onAdd={() => setGallery(true)} onDone={() => setEditing(false)} />}
      {gallery && (
        <Gallery
          open={gallery}
          onClose={() => setGallery(false)}
          lay={lay}
          catalog={catalog}
          onStartCreate={(spec) => { setGallery(false); setMaking(spec); }}
          onStartAlert={(seed) => { setGallery(false); setAlertTarget(seed); }}
        />
      )}
      {making && (
        <Suspense fallback={null}>
          <CreateInsightModal
            open={!!making}
            onClose={() => setMaking(null)}
            items={catalog}
            measures={measures}
            initialMode={making.mode}
            initialPrompt={making.prompt}
            initialChartKind={making.chartKind}
            destinationLabel="Home"
            canvasIdSet={new Set(lay.l.mods.map((m) => m.insight).filter((x): x is string => !!x))}
            onOpenTrigger={(seed) => { setMaking(null); setAlertTarget(seed ?? ""); }}
            onAddTile={(id, layout) => { addFromStudio(id, short(catalog.find((x) => x.id === id)?.title ?? "Your metric"), layout); setMaking(null); }}
            onCreated={(created, layout) => { insights.retry(); addFromStudio(created.id, short(created.title), layout, created.chart?.kind); setMaking(null); }}
          />
        </Suspense>
      )}
      {alertTarget !== null && (
        <Suspense fallback={null}>
          <CreateTriggerModal
            open={alertTarget !== null}
            onClose={() => setAlertTarget(null)}
            measures={measures}
            initialMeasureName={alertTarget || undefined}
            onCreated={() => {
              tell({ text: "Alert set. Assist watches it and tells you when it fires." });
              setAlertTarget(null);
            }}
          />
        </Suspense>
      )}
    </div>
  );
}

/** Packs modules into the grid by their real measured height: each module spans as many 4px rows
 *  as its full natural height plus a 20px gap, re-measuring whenever any card mounts, loads async
 *  data, expands ("Show all"), resizes, or finishes webfont layout so cards never clip or overlap. */
function useMasonry(deps: unknown[]) {
  const ref = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    const g = ref.current; if (!g) return;
    let raf = 0;
    const fit = (el: HTMLElement) => {
      const body = el.querySelector<HTMLElement>(":scope > .mod-body"); if (!body) return;
      const want = Number(el.dataset.span || 4), gw = g.clientWidth;
      const span = gw < 620 ? 12 : gw < 940 ? (want <= 6 ? 6 : 12) : want;
      el.style.setProperty("--span", String(span));
      const fill = body.querySelector<HTMLElement>(":scope > .mod-fill");
      const content = fill?.firstElementChild as HTMLElement | null;
      const fixed = el.hasAttribute("data-fixed");
      const measured = fixed
        ? body.getBoundingClientRect().height
        : Math.max(
            body.getBoundingClientRect().height,
            body.scrollHeight,
            content ? content.getBoundingClientRect().height : 0,
          );
      if (measured <= 0) return;
      const next = `span ${Math.ceil((measured + 20) / 4)}`;
      if (el.style.gridRowEnd !== next) el.style.gridRowEnd = next;
    };
    const equalizableModules = () =>
      [...g.querySelectorAll<HTMLElement>(':scope > .mod:not([data-fixed])')].filter(
        (el) =>
          (el.dataset.type === "kpi" && !!el.querySelector(":scope > .mod-body > .mod-fill > .kpi")) ||
          ((el.dataset.type === "needs" || el.dataset.type === "today" || el.dataset.type === "assist") &&
            Number(el.dataset.span || 0) === 4),
      );
    const clearRowMinHeights = () => {
      for (const el of g.querySelectorAll<HTMLElement>(':scope > .mod:not([data-fixed])')) {
        const body = el.querySelector<HTMLElement>(":scope > .mod-body");
        if (body && body.style.minHeight) body.style.minHeight = "";
      }
    };
    const equalizeKpiRows = () => {
      const kpis = equalizableModules();
      if (kpis.length < 2) return;
      const byRow = new Map<number, HTMLElement[]>();
      for (const el of kpis) {
        const rowKey = Math.round(el.getBoundingClientRect().top / 10);
        const list = byRow.get(rowKey);
        if (list) list.push(el);
        else byRow.set(rowKey, [el]);
      }
      for (const row of byRow.values()) {
        if (row.length < 2) continue;
        // Only equalize rows whose cards share the same band (all KPI, or compact Needs/Today/Assist 4-col companions)
        const allKpi = row.every((el) => el.dataset.type === "kpi");
        const allCompanion = row.every((el) => el.dataset.type === "needs" || el.dataset.type === "today" || el.dataset.type === "assist");
        if (!allKpi && !allCompanion) continue;
        let maxH = 0;
        for (const el of row) {
          const body = el.querySelector<HTMLElement>(":scope > .mod-body");
          if (!body) continue;
          const card = body.querySelector<HTMLElement>(":scope > .mod-fill > *");
          const h = Math.ceil(
            Math.max(
              body.getBoundingClientRect().height,
              body.scrollHeight,
              card ? card.getBoundingClientRect().height : 0,
            ),
          );
          if (h > maxH) maxH = h;
        }
        if (maxH <= 0) continue;
        const rowSpan = `span ${Math.ceil((maxH + 20) / 4)}`;
        for (const el of row) {
          const body = el.querySelector<HTMLElement>(":scope > .mod-body");
          if (body) body.style.minHeight = `${maxH}px`;
          if (el.style.gridRowEnd !== rowSpan) el.style.gridRowEnd = rowSpan;
        }
      }
    };
    const alignSixColPairs = () => {
      const mods = [...g.querySelectorAll<HTMLElement>(":scope > .mod")];
      const desktop = g.clientWidth >= 940 && !g.hasAttribute("data-editing");
      for (const el of mods) {
        if (el.style.gridColumn) el.style.gridColumn = "";
      }
      if (!desktop) return;
      let col = 0;
      for (let i = 0; i < mods.length; i++) {
        const a = mods[i];
        const sa = Number(a.style.getPropertyValue("--span") || a.dataset.span || 0) || 4;
        const startsRow = col === 0 || col + sa > 12;
        if (startsRow && sa === 6 && i + 1 < mods.length) {
          const b = mods[i + 1];
          const sb = Number(b.style.getPropertyValue("--span") || b.dataset.span || 0) || 4;
          if (sb === 6) {
            a.style.gridColumn = "1 / span 6";
            b.style.gridColumn = "7 / span 6";
            i += 1;
            col = 0;
            continue;
          }
        }
        col = (col + sa > 12 ? sa : col + sa) % 12;
      }
    };
    const all = () => {
      clearRowMinHeights();
      g.querySelectorAll<HTMLElement>(":scope > .mod").forEach(fit);
      alignSixColPairs();
      equalizeKpiRows();
      if (g.getAttribute("data-masonry") !== "1") g.setAttribute("data-masonry", "1");
    };
    const scheduleAll = () => {
      if (raf) return;
      raf = requestAnimationFrame(() => { raf = 0; all(); });
    };
    const observed = new WeakSet<Element>();
    const ro = typeof ResizeObserver !== "undefined"
      ? new ResizeObserver((es) => {
          let sawKpi = false;
          for (const e of es) {
            const t = e.target as HTMLElement;
            if (t === g) { scheduleAll(); return; }
            const mod = t.closest(".mod") as HTMLElement | null;
            if (mod && mod.parentElement === g) {
              if (mod.dataset.type === "kpi") sawKpi = true;
              else fit(mod);
            }
          }
          if (sawKpi) scheduleAll();
        })
      : null;
    const observeMods = () => {
      g.querySelectorAll<HTMLElement>(":scope > .mod").forEach((el) => {
        fit(el);
        const b = el.querySelector(":scope > .mod-body");
        if (b && !observed.has(b)) { observed.add(b); ro?.observe(b); }
        const child = b?.querySelector(":scope > .mod-fill")?.firstElementChild;
        if (child && !observed.has(child)) { observed.add(child); ro?.observe(child); }
      });
      if (g.getAttribute("data-masonry") !== "1") g.setAttribute("data-masonry", "1");
    };
    ro?.observe(g);
    observeMods();
    const mo = typeof MutationObserver !== "undefined" ? new MutationObserver(() => { observeMods(); scheduleAll(); }) : null;
    mo?.observe(g, { childList: true, subtree: true });
    window.addEventListener("resize", scheduleAll);
    scheduleAll();
    let dead = false;
    document.fonts?.ready?.then(() => { if (!dead) scheduleAll(); }).catch(() => {});
    return () => {
      dead = true;
      if (raf) cancelAnimationFrame(raf);
      window.removeEventListener("resize", scheduleAll);
      mo?.disconnect();
      ro?.disconnect();
    };
  }, deps); // eslint-disable-line react-hooks/exhaustive-deps
  return ref;
}

function Frame({ m, i, n, lay, editing, drag, setDrag, children }: { m: Mod; i: number; n: number; lay: LayoutApi; editing: boolean; drag: string | null; setDrag: (k: string | null) => void; children: React.ReactNode }) {
  const def = MODULES.find((x) => x.type === m.type);
  const sizes: Size[] = def?.sizes ?? ["s", "m", "l", "xl"];
  const defaultName = def?.title ?? (m.type === "kpi" ? "Metric" : m.type === "workflow" ? "Custom switch" : m.type === "assist-view" ? "Assist view" : "Saved view");
  const name = m.title?.trim() || defaultName;
  const cols = m.cols ?? SPAN[m.size];
  const ref = useRef<HTMLDivElement | null>(null);
  const [renaming, setRenaming] = useState(false);
  const [draftTitle, setDraftTitle] = useState(name);
  useEffect(() => {
    if (!editing) setRenaming(false);
  }, [editing]);
  const commitRename = () => {
    const cleaned = draftTitle.trim().slice(0, 120);
    lay.update(m.key, { title: cleaned && cleaned !== defaultName ? cleaned : undefined });
    setRenaming(false);
  };
  // width and height go on through the CSS object model (the page allows no inline style attributes)
  useLayoutEffect(() => {
    const el = ref.current; if (!el) return;
    el.dataset.span = String(cols);
    el.style.setProperty("--span", String(cols));
    const body = el.querySelector<HTMLElement>(":scope > .mod-body");
    if (body) body.style.height = m.h ? `${m.h}px` : "";
  }, [cols, m.h]);
  /** Drag the right edge for width (snaps to columns), the bottom edge for height (snaps to 8px), the corner for both. */
  const resize = (axis: "e" | "s" | "se") => (e: React.PointerEvent) => {
    e.preventDefault(); e.stopPropagation();
    const el = ref.current; const body = el?.querySelector<HTMLElement>(":scope > .mod-body"); const grid = el?.parentElement;
    if (!el || !body || !grid) return;
    const gap = 20, colW = (grid.clientWidth - gap * 11) / 12;
    const x0 = e.clientX, y0 = e.clientY, w0 = el.getBoundingClientRect().width, h0 = body.getBoundingClientRect().height;
    let nc = cols, nh = m.h ?? Math.round(h0);
    el.setAttribute("data-resizing", "");
    const move = (ev: PointerEvent) => {
      if (axis !== "s") { nc = Math.max(2, Math.min(12, Math.round((w0 + ev.clientX - x0 + gap) / (colW + gap)))); el.dataset.span = String(nc); el.style.setProperty("--span", String(nc)); }
      if (axis !== "e") { nh = Math.max(96, Math.min(1600, Math.round((h0 + ev.clientY - y0) / 8) * 8)); body.style.height = `${nh}px`; }
      el.dataset.size = `${nc} of 12 columns${axis !== "e" ? `, ${nh}px` : ""}`;
    };
    const up = () => {
      window.removeEventListener("pointermove", move); window.removeEventListener("pointerup", up);
      el.removeAttribute("data-resizing"); delete el.dataset.size;
      lay.shape(m.key, nc, axis === "e" ? m.h : nh);
    };
    window.addEventListener("pointermove", move); window.addEventListener("pointerup", up);
  };
  return (
    <div ref={ref} className={`mod mod-${m.size}`} data-type={m.type} data-fixed={m.h ? "" : undefined} data-dragging={drag === m.key ? "" : undefined}
      draggable={editing && !renaming} onDragStart={(e) => { if ((e.target as HTMLElement).closest(".rz, input")) { e.preventDefault(); return; } e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", m.key); setDrag(m.key); }}
      onDragEnter={() => { if (drag && drag !== m.key) lay.place(drag, m.key); }} onDragOver={(e) => { if (drag) e.preventDefault(); }} onDragEnd={() => setDrag(null)}>
      <div className="mod-body">
        {editing && (
          <div className="mod-chrome glass" role="toolbar" aria-label={`${name} module`}>
            <span className="mod-grip" title="Drag to move" aria-hidden><GripVertical className="size-4" /></span>
            {renaming ? (
              <input
                autoFocus
                value={draftTitle}
                onChange={(e) => setDraftTitle(e.target.value)}
                onBlur={commitRename}
                onKeyDown={(e) => {
                  if (e.key === "Enter") { e.preventDefault(); commitRename(); }
                  if (e.key === "Escape") { e.preventDefault(); setDraftTitle(name); setRenaming(false); }
                }}
                aria-label={`Rename ${name}`}
                data-testid={`mod-rename-input-${m.key}`}
                className="h-7 min-w-[110px] max-w-[180px] rounded-md border border-[var(--w-line-2)] bg-[var(--w-canvas)] px-2 text-[13px] font-medium text-[var(--w-ink)] outline-none"
              />
            ) : (
              <>
                <span className="mod-name" title={name}>{name}</span>
                <button
                  type="button"
                  aria-label={`Rename ${name}`}
                  title="Rename module"
                  data-testid={`mod-rename-${m.key}`}
                  onClick={() => { setDraftTitle(name); setRenaming(true); }}
                >
                  <Pencil className="size-3.5" />
                </button>
              </>
            )}
            {sizes.length > 1 && (
              <div role="radiogroup" aria-label="Width" className="mod-sizes">
                {sizes.map((sz) => (
                  <button
                    key={sz}
                    type="button"
                    role="radio"
                    aria-checked={!m.cols && m.size === sz}
                    aria-label={SIZE_LABEL[sz]}
                    title={SIZE_LABEL[sz]}
                    onClick={() => lay.resize(m.key, sz)}
                  >
                    {cols <= 4 ? sz.toUpperCase() : SIZE_LABEL[sz]}
                  </button>
                ))}
              </div>
            )}
            {m.h && <button type="button" title="Fit the height to the content" onClick={() => lay.shape(m.key, cols, undefined)}>Fit</button>}
            <button type="button" aria-label={`Move ${name} earlier`} title="Earlier" disabled={i === 0} onClick={() => lay.move(m.key, -1)}><ArrowUp className="size-4" /></button>
            <button type="button" aria-label={`Move ${name} later`} title="Later" disabled={i === n - 1} onClick={() => lay.move(m.key, 1)}><ArrowDown className="size-4" /></button>
            <button type="button" aria-label={`Remove ${name}`} title="Remove" className="mod-remove" onClick={() => lay.remove(m.key)}><Minus className="size-4" /></button>
          </div>
        )}
        <div className="mod-fill">{children}</div>
        {editing && (
          <>
            <span className="rz rz-e" aria-hidden onPointerDown={resize("e")} />
            <span className="rz rz-s" aria-hidden onPointerDown={resize("s")} />
            <button type="button" className="rz rz-se" aria-label={`Resize ${name}: drag, or use the width buttons`} title="Drag to resize" onPointerDown={resize("se")} />
          </>
        )}
      </div>
    </div>
  );
}

function Module({ m, h, lay, editing, catalog, measures, onSetAlert, va, siblingKpiIds, onKpiFallback, onDropRedactedKpi }: { m: Mod; h: HomeData; lay: LayoutApi; editing: boolean; catalog: InsightInfo[]; measures: MeasureInfo[]; onSetAlert: (name: string) => void; va: ViewingAs | null; siblingKpiIds?: readonly string[]; onKpiFallback?: (key: string, id: string | undefined) => void; onDropRedactedKpi?: (key: string, drop: boolean) => void }) {
  switch (m.type) {
    case "ask": return <Composer va={va} />;
    case "needs": return <Inbox h={h} m={m} lay={lay} editing={editing} compact={lay.l.density === "compact"} va={va} />;
    case "today": return <Card><Today h={h} wide={m.size !== "s"} title={m.title} va={va} /></Card>;
    case "pulse": return <Card><Pulse m={m} lay={lay} catalog={catalog} measures={measures} onSetAlert={onSetAlert} /></Card>;
    case "kpi": return <Kpi m={m} lay={lay} editing={editing} catalog={catalog} measures={measures} onSetAlert={onSetAlert} siblingKpiIds={siblingKpiIds} onKpiFallback={onKpiFallback} onDropRedactedKpi={onDropRedactedKpi} />;
    case "late": return <Card><Late wide={m.size !== "s"} title={m.title} onSetAlert={onSetAlert} /></Card>;
    case "assist": return <Card><AssistMod h={h} title={m.title} va={va} /></Card>;
    case "insight": return <Card><InsightList m={m} lay={lay} editing={editing} catalog={catalog} onSetAlert={onSetAlert} /></Card>;
    case "assist-view": return <Card><AssistViewMod m={m} /></Card>;
    case "workflow": return <Card><WorkflowMod m={m} /></Card>;
  }
}
const Card = ({ children }: { children: React.ReactNode }) => <section className="card group/card px-4 pt-3.5 pb-3.5">{children}</section>;
/** A module's title in words only (12-05 owner: no icon on every card title). ``icon`` is kept in
 *  the signature for the callers; the title is not led by it. */
function Head({ title, tone, children }: { title: string; tone?: string; icon?: React.ComponentType<{ className?: string; weight?: "duotone" }>; children?: React.ReactNode }) {
  return <div className="mb-2.5 flex items-center justify-between gap-2"><h2 className="t-sec flex min-w-0 items-center gap-2" data-tone={tone ?? "home"}><span className={HEAD_TITLE_CLASS} title={title}>{title}</span></h2>{children && <div className="flex shrink-0 items-center gap-1.5">{children}</div>}</div>;
}

type HomeChartKind = "table" | "bar" | "horizontal_bar" | "line" | "area" | "pie" | "kpi";
const HOME_CHART_OPTIONS: readonly { kind: HomeChartKind; label: string; icon: typeof BarChart3 }[] = [
  { kind: "table", label: "Table", icon: Table2 },
  { kind: "bar", label: "Bar", icon: BarChart3 },
  { kind: "horizontal_bar", label: "H-Bar", icon: AlignLeft },
  { kind: "line", label: "Line", icon: LineChart },
  { kind: "area", label: "Area", icon: TrendingUp },
  { kind: "pie", label: "Pie", icon: Percent },
  { kind: "kpi", label: "KPI", icon: Hash },
];
const HOME_CHART_KIND_SET = new Set<string>(HOME_CHART_OPTIONS.map((o) => o.kind));

function readHomeChartKind(m: Mod): HomeChartKind | undefined {
  const raw = m.view?.chartKind;
  return typeof raw === "string" && HOME_CHART_KIND_SET.has(raw) ? (raw as HomeChartKind) : undefined;
}

/** One small "View" menu on a Home metric or list tile (12-02 walk: eight view buttons on every
 *  card read as clutter): the current view shows, the others are one click away. */
function HomeChartPicker({
  modKey,
  value,
  options,
  onChange,
}: {
  modKey: string;
  value: HomeChartKind;
  options: readonly { kind: HomeChartKind; label: string; icon: typeof BarChart3 }[];
  compact?: boolean;
  onChange: (next: HomeChartKind) => void;
}) {
  if (options.length <= 1) return null;
  return (
    <label className="inline-flex items-center gap-1 text-[11.5px] font-medium text-[var(--w-ink-3)]">
      <span>View</span>
      <select
        aria-label="Switch view"
        data-testid={`home-chart-select-${modKey}`}
        value={value}
        onChange={(e) => onChange(e.target.value as HomeChartKind)}
        className="h-6 rounded-md border border-[var(--w-line)] bg-[var(--w-well)] px-1.5 text-[11.5px] font-medium text-[var(--w-ink-2)] outline-none transition-colors hover:border-[var(--w-line-2)] hover:text-[var(--w-ink)]"
      >
        {options.map((opt) => (
          <option key={opt.kind} value={opt.kind}>{opt.label}</option>
        ))}
      </select>
    </label>
  );
}

/** Quiet one-click Refine with AI, Set live alert, and Custom AI switch controls for any Home tile. */
function ModuleQuickActions({ title, alertTitle, onSetAlert }: { title: string; alertTitle?: string; onSetAlert: (name: string) => void }) {
  const askHref = `/ask?q=${encodeURIComponent(`Explain or refine "${title}" on my desk`)}`;
  const targetAlert = alertTitle || title;
  return (
    <div className="hidden sm:inline-flex items-center gap-0.5 opacity-0 transition-opacity duration-150 group-hover/card:opacity-100 group-hover/kpi:opacity-100 focus-within:opacity-100 [@media(hover:none)]:opacity-100">
      <Link
        href={askHref}
        title="Open in Ask or refine with AI"
        aria-label={`Refine ${title} with AI`}
        className="inline-grid size-6 place-items-center rounded-md text-[var(--w-ink-3)] transition-colors hover:bg-[var(--w-hover)] hover:text-[var(--w-accent)]"
      >
        <Sparkles className="size-3.5" aria-hidden />
      </Link>
      <button
        type="button"
        onClick={() => onSetAlert(targetAlert)}
        title="Set live alert"
        aria-label={`Set live alert on ${targetAlert}`}
        className="inline-grid size-6 place-items-center rounded-md text-[var(--w-ink-3)] transition-colors hover:bg-[var(--w-hover)] hover:text-[var(--w-accent)] cursor-pointer"
      >
        <Bell className="size-3.5" aria-hidden />
      </button>
      <Link
        href="/assist?tab=workflows"
        title="Make a routine in Assist"
        aria-label={`Make a routine in Assist for ${title}`}
        className="inline-grid size-6 place-items-center rounded-md text-[var(--w-ink-3)] transition-colors hover:bg-[var(--w-hover)] hover:text-[var(--w-accent)]"
      >
        <SlidersHorizontal className="size-3.5" aria-hidden />
      </Link>
    </div>
  );
}
/** The part of the company an Insights group belongs to, for its hue. */
const toneOf = (group?: string | null) => { const g = (group ?? "").toLowerCase(); return /financ|receiv|payab|revenue|margin/.test(g) ? "finance" : /purchas|supplier/.test(g) ? "purchasing" : /qa|qc|quality/.test(g) ? "quality" : /sales|customer/.test(g) ? "sales" : /operation|production|stock|batch/.test(g) ? "production" : /team|people|org|leader/.test(g) ? "team" : "insights"; };
const More = ({ href, children }: { href: string; children: React.ReactNode }) => <Link href={href} className="more-link shrink-0">{children}</Link>;

/* ---------- ask or give Assist a job ---------- */
function Composer({ va }: { va: ViewingAs | null }) {
  const router = useRouter();
  const { tell } = useW();
  const [mode, setMode] = useState<"ask" | "assist">("ask");
  const [q, setQ] = useState("");
  const [busy, setBusy] = useState(false);
  const field = useRef<HTMLInputElement | null>(null);
  // picking a tab is picking what to type: the box takes the keys at once (12-01 walk: typed text was lost)
  const pick = (next: "ask" | "assist") => {
    setMode(next);
    requestAnimationFrame(() => field.current?.focus());
  };
  const readOnlyAssist = Boolean(va) && mode === "assist";
  const go = async () => {
    const t = q.trim(); if (!t || readOnlyAssist) return;
    if (mode === "ask") { router.push(`/ask?q=${encodeURIComponent(t)}`); return; }
    setBusy(true); const r = await startJob(t); setBusy(false); tell({ text: r.message });
    if (r.ok) { setQ(""); router.push("/assist?tab=working"); }
  };
  return (
    <form onSubmit={(e) => { e.preventDefault(); void go(); }} className="card composer flex flex-wrap items-center gap-2 p-2 sm:flex-nowrap sm:gap-3">
      <SlideSeg label="What to do" value={mode} onChange={pick} options={[["ask", "Ask"], ["assist", "Give Assist a job"]] as const} />
      <div className="flex w-full min-w-0 items-center gap-2 sm:w-auto sm:flex-1">
        <label htmlFor="whome-q" className="sr-only">{mode === "ask" ? "Ask a question" : "Give Assist a job"}</label>
        <input ref={field} id="whome-q" name="q" autoComplete="off" value={q} onChange={(e) => setQ(e.target.value)}
          disabled={readOnlyAssist}
          placeholder={readOnlyAssist ? "Read-only while viewing as someone else" : mode === "ask" ? "Ask about an order, a customer, a supplier or a number" : "Describe the job, for example: chase every PO that is late"} className="h-11 min-w-0 flex-1 bg-transparent px-1.5 text-[16px] outline-none placeholder:text-[var(--w-ink-3)] disabled:opacity-60 sm:px-0" />
        <button type="submit" disabled={!q.trim() || busy || readOnlyAssist} title={readOnlyAssist ? "Read-only while viewing as someone else" : undefined} className="btn btn-primary shrink-0">{busy ? "Starting..." : mode === "ask" ? "Ask" : "Start"}<CornerDownLeft className="size-4" /></button>
      </div>
    </form>
  );
}

/* ---------- needs you: sections, rows worked in place ---------- */
/** The groups folded under the list: kept, never dropped, one click to close or snooze each.
 *  "Older, maybe done": quiet longer than the person usually takes to act, a thread that went on
 *  without asking them, or a plan that found it handled (each says which). "Recurring and notices":
 *  a task repeating on different dates, an ask sent by an app or as bulk mail. Waits and tasks not
 *  due yet are counted. */
function FoldedNeeds({ data, hide, readOnly, readOnlyTip, act, onOpen, onDone }: {
  data: HomeNeeds; hide: Set<string>; readOnly: boolean; readOnlyTip: string;
  act: ReturnType<typeof useNeedActions>; onOpen: (i: HomeNeedItem) => void; onDone: (i: HomeNeedItem) => void;
}) {
  const [open, setOpen] = useState<Record<string, boolean>>({});
  const later = data.later_total ?? 0;
  const horizonDays = data.horizon_days ? Math.max(1, Math.round(data.horizon_days)) : 0;
  const horizonPhrase = horizonDays === 1 ? "1 day" : `the ${horizonDays} days`;
  const groups: { key: string; label: string; items: HomeNeedItem[]; note: string }[] = [
    { key: "older", label: "Older, maybe done", items: (data.older_items ?? []).filter((i) => !hide.has(i.id)),
      note: horizonDays ? `Quiet for longer than ${horizonPhrase} within which ${data.horizon_basis === "own" ? "you" : "most people here"} usually reply, or looks handled.` : "Quiet for a long time, or looks handled." },
    { key: "recurring", label: "Recurring and notices", items: (data.recurring_items ?? []).filter((i) => !hide.has(i.id)),
      note: "Tasks that repeat on a schedule, and asks sent by an app or as bulk mail." },
  ];
  if (!groups.some((g) => g.items.length) && !later) return null;
  return (
    <div className="mt-3 border-t border-[var(--w-line)] pt-1" data-testid="needs-folded">
      {groups.map((g) => g.items.length ? (
        <div key={g.key} className="px-2">
          <button type="button" aria-expanded={!!open[g.key]} onClick={() => setOpen((o) => ({ ...o, [g.key]: !o[g.key] }))}
            className="flex w-full items-center justify-between px-3 pt-2 pb-1 text-left">
            <span className="text-[14px] font-semibold text-[var(--w-ink-2)]">{g.label} <span className="num ml-1 font-medium text-[var(--w-ink-3)]">{g.items.length}</span></span>
            <span className="text-[13px] font-semibold text-[var(--w-accent)]">{open[g.key] ? "Hide" : "Show"}</span>
          </button>
          {open[g.key] && <p className="px-3 pb-1 text-[13px] text-[var(--w-ink-3)]">{g.note}</p>}
          {open[g.key] && (
            <ul>
              {g.items.map((i) => (
                <li key={i.id} data-need={i.id} className="row need group flex items-center gap-3 px-3 py-1.5">
                  <button type="button" onClick={() => onOpen(i)} className="min-w-0 flex-1 text-left">
                    <span className="row-title">{present(i).title}</span>
                    <span className="row-sub">{i.person ? <span className="font-medium text-[var(--w-ink)]">{formatPersonName(i.person)}: </span> : null}{i.rank_reasons?.[0] ?? present(i).sub}</span>
                  </button>
                  <span className="age t-meta num shrink-0">{ago(i.basis_at)}</span>
                  <button type="button" aria-label={`Done: ${present(i).title}`} title={readOnly ? readOnlyTip : "Done"} className="btn btn-quiet btn-sm !px-2" onClick={() => onDone(i)} disabled={readOnly || !!act.busy}><Check className="size-4" /></button>
                  <button type="button" aria-label={`Tomorrow: ${present(i).title}`} title={readOnly ? readOnlyTip : "Tomorrow"} className="btn btn-quiet btn-sm !px-2" onClick={() => void act.snooze(i)} disabled={readOnly || !!act.busy}><Clock3 className="size-4" /></button>
                </li>
              ))}
            </ul>
          )}
        </div>
      ) : null)}
      {later > 0 && <p className="px-5 pt-2 pb-1 text-[13px] text-[var(--w-ink-3)]" data-testid="needs-later">{later === 1 ? "1 more is not due yet" : `${later} more are not due yet`}: waits before a nudge is due and tasks due later. They are in Assist.</p>}
    </div>
  );
}

function Ring({ i, done, onDone, disabled }: { i: HomeNeedItem; done: boolean; onDone: () => void; disabled: boolean }) {
  const kind = i.object_type === "Batch" ? "hold" : i.object_type === "Customer" ? "customer" : i.kind === "waiting" ? "waiting" : "decision";
  const color = kind === "hold" ? "var(--w-amber)" : kind === "customer" ? "var(--w-blue)" : kind === "waiting" ? "var(--w-ink-3)" : "var(--w-ink-2)";
  return (
    <button type="button" onClick={onDone} disabled={disabled} aria-label={`Mark done: ${i.title}`} title="Mark done" className="ring-btn group/ring grid size-[22px] shrink-0 place-items-center rounded-[999px]">
      <svg viewBox="0 0 22 22" className="size-[22px]" aria-hidden>
        <circle cx="11" cy="11" r="9" fill={done ? "var(--w-green)" : "none"} stroke={done ? "var(--w-green)" : color} strokeWidth="1.8" strokeDasharray={kind === "waiting" && !done ? "2.6 2.6" : undefined} />
        {!done && kind === "hold" && <path d="M11 2 a9 9 0 0 1 0 18 z" fill={color} />}
        {!done && kind === "customer" && <path d="M4.5 14 A8 8 0 0 0 17.5 14 Z" fill={color} />}
        <path d="M7 11.2 l2.6 2.6 l5.4 -5.6" fill="none" stroke={done ? "var(--w-on-accent)" : "var(--w-green)"} strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" className={done ? "" : "opacity-0 transition-opacity duration-150 group-hover/ring:opacity-100"} />
      </svg>
    </button>
  );
}

function Inbox({ h, m, lay, editing, compact, va }: { h: HomeData; m: Mod; lay: LayoutApi; editing: boolean; compact: boolean; va: ViewingAs | null }) {
  const readOnly = Boolean(va);
  const readOnlyTip = "Read-only while viewing as someone else";
  const { tell, openRecord } = useW();
  const act = useNeedActions(h.hide, h.unhide, tell, () => h.jobs.retry());
  const [open, setOpen] = useState<HomeNeedItem | null>(null);
  const [all, setAll] = useState<Record<string, boolean>>({});
  const [done, setDone] = useState<Set<string>>(new Set());
  const [partialDismissed, setPartialDismissed] = useState(false);
  // the keyboard shortcuts are one "?" away (12-05: a permanent strip of keys was clutter)
  const [keysOpen, setKeysOpen] = useState(false);
  const [redraft, setRedraft] = useState<Record<string, "asking" | "asked" | string>>({});
  const draftAgain = (i: HomeNeedItem) => {
    if (readOnly || !i.matter_id || redraft[i.id] === "asking") return;
    setRedraft((r) => ({ ...r, [i.id]: "asking" }));
    requestDraft(i.matter_id)
      .then(() => { setRedraft((r) => ({ ...r, [i.id]: "asked" })); invalidateAssistCaches(); h.needs.retry(); })
      .catch((e) => setRedraft((r) => ({ ...r, [i.id]: plainError(e) })));
  };
  useEffect(() => {
    try {
      if (sessionStorage.getItem("workbench.home.partial_dismissed") === "1") setPartialDismissed(true);
    } catch { /* ignore */ }
  }, []);
  const dismissPartial = () => {
    setPartialDismissed(true);
    try { sessionStorage.setItem("workbench.home.partial_dismissed", "1"); } catch { /* ignore */ }
  };
  const picked = m.sections ?? SECTIONS;
  const order = needsOrder(m.sections);
  const customersSorted = useMemo(
    () => [...h.groups.customers].sort((a, b) => customerImpactOf(b) - customerImpactOf(a)),
    [h.groups.customers],
  );
  // the server's order: what this person acts on first, learned from what they actually reply to
  // (operating/needs_rank.py); what has gone quiet sits under "Older, maybe done" below, never dropped
  const decisionsSorted = h.groups.you;
  const groups: Record<Section, HomeNeedItem[]> = { decisions: decisionsSorted, holds: h.groups.quality, customers: customersSorted, waiting: h.groups.waiting, other: h.groups.other };
  const finish = (i: HomeNeedItem) => { if (readOnly) return; setDone((s) => new Set(s).add(i.id)); setTimeout(() => void act.close(i), 420); };
  // distinct items: a task on a batch sits in two groups but is one open item
  const total = new Set(order.flatMap((s) => groups[s].map((i) => i.id))).size;
  const byId = useMemo(() => new Map(order.flatMap((s) => groups[s]).map((i) => [i.id, i])), [order, groups]); // eslint-disable-line react-hooks/exhaustive-deps
  const openNeedInAsk = (i: HomeNeedItem) => {
    const p = present(i);
    const bodyText = [lineOf(i), i.quote && i.quote !== lineOf(i) ? i.quote : "", i.ask ? `Ask: ${i.ask}` : ""].filter(Boolean).join("\n\n");
    const factLines = (i.facts ?? []).slice(0, 10).map((f) => `- ${f}`).join("\n");
    portToAsk(
      assistItemPortPayload(
        {
          id: i.matter_id || i.id,
          title: p.title,
          kind: i.source_label || i.kind,
          status: i.action_label || i.state,
          when: i.basis_at ? at(i.basis_at) : undefined,
          who: i.person ? formatPersonName(i.person) : undefined,
          summary: [bodyText, factLines].filter(Boolean).join("\n\n"),
          draft: i.body || undefined,
        },
        {
          isJob: false,
          backHref: "/",
          objectId: i.object_id || undefined,
        },
      ),
    );
  };
  /** Keys on a focused row: J and K move, E marks it done, H moves it to tomorrow, A hands it to Assist, Return opens it. */
  const keys = (e: React.KeyboardEvent) => {
    const li = (e.target as HTMLElement).closest<HTMLElement>("li[data-need]");
    if (!li || e.metaKey || e.ctrlKey || e.altKey || (e.target as HTMLElement).closest("input,textarea")) return;
    if (e.key === "?") { e.preventDefault(); setKeysOpen((o) => !o); return; }
    const it = byId.get(li.dataset.need ?? ""); if (!it) return;
    const rows = [...(li.closest("section")?.querySelectorAll<HTMLElement>("li[data-need]") ?? [])];
    const at = rows.indexOf(li);
    const k = e.key.toLowerCase();
    if (k === "j" || e.key === "ArrowDown") { e.preventDefault(); rows[Math.min(rows.length - 1, at + 1)]?.focus(); }
    else if (k === "k" || e.key === "ArrowUp") { e.preventDefault(); rows[Math.max(0, at - 1)]?.focus(); }
    else if (k === "e" && !readOnly) { e.preventDefault(); rows[at + 1]?.focus(); finish(it); }
    else if (k === "h" && !readOnly) { e.preventDefault(); rows[at + 1]?.focus(); void act.snooze(it); }
    else if (k === "a" && !readOnly) { e.preventDefault(); void act.hand(it); }
    else if (e.key === "Enter" && (e.target as HTMLElement).tagName === "LI") { e.preventDefault(); setOpen(it); }
  };
  const needsBodyRef = useRef<HTMLDivElement | null>(null);
  const vaFirst = va ? va.name.trim().split(/\s+/)[0] : "";
  const needsHeading = vaFirst ? `Needs ${vaFirst}` : "Needs you";
  return (
    <section data-home-needs="true" aria-label={m.title?.trim() || (order.length === 1 ? SECTION_LABEL[order[0]] : needsHeading)} className="card pb-2 overflow-hidden" onKeyDown={keys}>
      <div className="sticky top-0 z-10 flex items-center justify-between bg-[var(--w-canvas)] px-5 pt-4 pb-1.5">
        <h2 className="t-sec">{m.title?.trim() || (order.length === 1 ? SECTION_LABEL[order[0]] : needsHeading)}</h2>
        <span className="flex items-center gap-2">
          <span className="t-meta num">{h.needs.loading ? "" : `${total} open`}</span>
          {total > 0 && !readOnly && (
            <button type="button" className="keys-toggle" aria-expanded={keysOpen} aria-controls="needs-keys" title="Keyboard shortcuts (?)" aria-label="Keyboard shortcuts" data-testid="needs-keys-toggle" onClick={() => setKeysOpen((o) => !o)}>?</button>
          )}
        </span>
      </div>
      {editing && (
        <div className="flex flex-wrap items-center gap-2 px-6 pt-2 pb-1">
          {SECTIONS.map((s) => {
            const onS = picked.includes(s);
            return (
              <button
                key={s}
                type="button"
                aria-pressed={onS}
                className={`pick ${onS ? "on" : ""}`}
                onClick={() => {
                  const nextSet = new Set(onS ? picked.filter((x) => x !== s) : [...picked, s]);
                  lay.update(m.key, { sections: SECTIONS.filter((x) => nextSet.has(x)) });
                }}
              >
                {onS && <Check className="size-3.5" />}
                {SECTION_LABEL[s]}
              </button>
            );
          })}
          <span className="mx-1 h-5 w-px bg-[var(--w-line)]" />
          <SlideSeg small label="Density" value={lay.l.density} onChange={lay.density} options={[["comfortable", "Comfortable"], ["compact", "Compact"]] as const} />
        </div>
      )}
      {!h.needs.loading && !h.needs.error && h.needs.data && !partialDismissed && (() => {
        // the server's own words: still reading, or why part of the list is behind or missing
        const d = h.needs.data;
        const why = d.reading ? "Your list is still being read; it will update shortly." : d.status === "ok" ? "" : (d.why ?? "").trim();
        if (!why) return null;
        return (
          <div role="status" data-testid="needs-partial-note" className="mx-5 mt-2 flex items-center justify-between gap-2 rounded-[10px] bg-[var(--w-well)] px-3 py-2 text-[13px] leading-[18px] text-[var(--w-ink-2)]">
            <span className="min-w-0 flex-1">{why}</span>
            <button
              type="button"
              onClick={dismissPartial}
              aria-label="Dismiss notice"
              className="inline-flex size-6 shrink-0 cursor-pointer items-center justify-center rounded-md text-[var(--w-ink-3)] transition-colors hover:bg-[var(--w-hover)] hover:text-[var(--w-ink)]"
            >
              <X className="size-3.5" aria-hidden />
            </button>
          </div>
        );
      })()}
      {h.needs.loading && <div className="space-y-2 p-6">{[0, 1, 2, 3, 4].map((k) => <div key={k} className="h-12 rounded-[10px] bg-[var(--w-well)]" />)}</div>}
      {h.needs.error && <p className="px-6 py-5 text-[15px] text-[var(--w-red)]">{vaFirst ? `What needs ${vaFirst}` : "What needs you"} could not be read. <button className="underline" onClick={h.needs.retry}>Try again</button></p>}
      <div ref={needsBodyRef} data-lg-glide-host="" className="relative">
        <LiquidGlidePill
          containerRef={needsBodyRef}
          itemSelector="li[data-need]"
          axis="vertical"
          variant="row"
          hoverFollow
          fadeWhenIdle
          stiffness={520}
          damping={38}
          activeKey={`${total}|${compact ? "1" : "0"}|${order.join(",")}|${Object.keys(all).filter((k) => all[k as Section]).join(",")}`}
        />
      {!h.needs.loading && !h.needs.error && order.map((s) => {
        const rows = groups[s]; if (!rows.length) return null;
        const cap = compact ? 10 : s === "customers" ? 4 : 6;
        const shown = all[s] ? rows : rows.slice(0, cap);
        return (
          <div key={s} className="mt-3">
            <div className="flex items-center justify-between px-5 pt-2 pb-1">
              <h3 className="text-[14px] font-semibold text-[var(--w-ink-2)]">{SECTION_LABEL[s]} <span className="num ml-1 font-medium text-[var(--w-ink-3)]">{rows.length}</span></h3>
              {(s === "holds" || s === "customers") && <More href="/?show=alerts">All alerts</More>}
            </div>
            <ul className="px-2">
              {shown.map((i) => {
                const p = present(i);
                const gone = done.has(i.id);
                return (
                  <li
                    key={i.id}
                    data-need={i.id}
                    tabIndex={0}
                    aria-label={`${p.title}. J and K move, E done, H tomorrow, A hand to Assist, Return opens`}
                    onClick={(e) => {
                      if ((e.target as HTMLElement).closest("a,button,input,select")) return;
                      setOpen(i);
                    }}
                    className={`row need group flex cursor-pointer items-center gap-3.5 px-3 ${compact ? "py-1.5" : "py-2"} transition-[opacity,transform] duration-300 ${gone ? "translate-x-2 opacity-0" : ""}`}
                  >
                    <Ring i={i} done={gone} onDone={() => finish(i)} disabled={readOnly || !!act.busy || gone} />
                    <button type="button" onClick={() => setOpen(i)} className="min-w-0 flex-1 text-left">
                      <span title={p.title.length > 90 ? p.title : undefined} className="row-title">
                        {p.title}
                        {i.draft_ready && <span className="ml-2 inline-flex align-middle rounded-md bg-[var(--w-green-tint,rgba(22,163,74,0.12))] px-1.5 py-0.5 text-[11px] font-semibold text-[var(--w-green)]">Draft ready</span>}
                      </span>
                      {!compact && <span title={p.sub.length > 130 ? p.sub : undefined} className="row-sub">{i.person && i.kind !== "alert" ? <span className="needs-person font-medium text-[var(--w-ink)]">{formatPersonName(i.person)}{p.sub ? ": " : ""}</span> : null}{p.sub}</span>}
                    </button>
                    {i.plan_status === "failed" && i.matter_id && (
                      <span className="need-failed t-meta shrink-0" data-testid="need-draft-failed" role="status">
                        {redraft[i.id] === "asked" ? "Drafting again" : redraft[i.id] && redraft[i.id] !== "asking" ? redraft[i.id] : "No draft yet"}
                        {!readOnly && redraft[i.id] !== "asked" && (
                          <button type="button" className="ml-1.5 font-semibold text-[var(--w-accent)] hover:underline disabled:opacity-60" disabled={redraft[i.id] === "asking"} onClick={() => draftAgain(i)} data-testid="need-draft-again">{redraft[i.id] === "asking" ? "Asking..." : "Try again"}</button>
                        )}
                      </span>
                    )}
                    <span className="age needs-age t-meta num shrink-0 transition-opacity duration-150 group-hover:hidden group-focus-within:hidden">{ago(i.basis_at)}</span>
                    <span className="need-actions !static !z-auto !hidden shrink-0 items-center gap-1 rounded-[10px] !bg-none !p-0 !opacity-100 !pointer-events-auto group-hover:!inline-flex group-focus-within:!inline-flex">
                      <Link href="/ask?port=1" onClick={() => openNeedInAsk(i)} className="btn btn-quiet btn-sm !px-2" title="Open in Ask" aria-label={`Open in Ask: ${p.title}`}>Ask<ArrowUpRight className="size-3.5" /></Link>
                      <button type="button" className="btn btn-sm" onClick={() => void act.hand(i)} disabled={readOnly || !!act.busy} title={readOnly ? readOnlyTip : "Hand to Assist (A)"}><Workflow className="size-4" />{act.busy === i.id + "assist" ? "Starting..." : nextStep(i)}</button>
                      <button type="button" aria-label={`Done: ${p.title}`} title={readOnly ? readOnlyTip : "Done (E)"} className="btn btn-quiet btn-sm !px-2" onClick={() => finish(i)} disabled={readOnly || !!act.busy || gone}><Check className="size-4" /></button>
                      <button type="button" aria-label={`Tomorrow: ${p.title}`} title={readOnly ? readOnlyTip : "Tomorrow (H)"} className="btn btn-quiet btn-sm !px-2" onClick={() => void act.snooze(i)} disabled={readOnly || !!act.busy}><Clock3 className="size-4" /></button>
                    </span>
                  </li>
                );
              })}
            </ul>
            {rows.length > cap && <button type="button" onClick={() => setAll((a) => ({ ...a, [s]: !a[s] }))} className="mx-6 mb-1 text-[14px] font-semibold text-[var(--w-accent)] hover:underline">{all[s] ? "Show fewer" : `Show all ${rows.length}`}</button>}
          </div>
        );
      })}
      {!h.needs.loading && !h.needs.error && total === 0 && <p className="px-6 py-8 text-[15px] text-[var(--w-ink-2)]">{vaFirst ? `Nothing needs ${vaFirst} right now.` : "Nothing needs you right now."}</p>}
      {!h.needs.loading && !h.needs.error && h.needs.data && (
        <FoldedNeeds data={h.needs.data} hide={done} readOnly={readOnly} readOnlyTip={readOnlyTip} act={act} onOpen={setOpen} onDone={finish} />
      )}
      </div>
      {total > 0 && !readOnly && keysOpen && <p id="needs-keys" className="keys-hint px-5 pt-2 pb-3" data-testid="needs-keys"><kbd>J</kbd><kbd>K</kbd> move <kbd>E</kbd> done <kbd>H</kbd> tomorrow <kbd>A</kbd> hand to Assist <kbd>Return</kbd> open</p>}
      <NeedSheet item={open} onClose={() => setOpen(null)} act={act} openRecord={openRecord} h={h} readOnly={readOnly} />
    </section>
  );
}

/* ---------- today ---------- */
function Today({ h, wide, title, va }: { h: HomeData; wide: boolean; title?: string; va: ViewingAs | null }) {
  const [fullWeekOpen, setFullWeekOpen] = useState(false);
  const [showBeyondWeek, setShowBeyondWeek] = useState(false);
  // the next time each meeting happens (a weekly one rolls forward past today's), soonest first;
  // meetings already over are left out
  const now = Date.now();
  const list = (h.meetings.data ?? []).map((m) => {
    let t = new Date(m.start).getTime();
    if (m.repeats) while (t < now - 30 * 60e3) t += 7 * 864e5;
    return { ...m, at: t };
  }).filter((m) => m.at >= now - 30 * 60e3).sort((a, b) => a.at - b.at);
  const next = list[0];
  const tz = "America/Toronto";
  const ymdFmt = new Intl.DateTimeFormat("en-CA", { year: "numeric", month: "2-digit", day: "2-digit", timeZone: tz });
  const todayKey = ymdFmt.format(new Date(now));
  const tomorrowKey = ymdFmt.format(new Date(now + 864e5));
  const dayOf = (t: number) => {
    const d = ymdFmt.format(new Date(t));
    return d === todayKey ? "Today" : d === tomorrowKey ? "Tomorrow" : new Intl.DateTimeFormat("en-CA", { weekday: "long", timeZone: tz }).format(new Date(t));
  };
  const dayHeadingOf = (t: number) => {
    const d = ymdFmt.format(new Date(t));
    const dateLabel = new Intl.DateTimeFormat("en-CA", { month: "short", day: "numeric", timeZone: tz }).format(new Date(t));
    if (d === todayKey) return `Today · ${dateLabel}`;
    if (d === tomorrowKey) return `Tomorrow · ${dateLabel}`;
    const wk = new Intl.DateTimeFormat("en-CA", { weekday: "long", timeZone: tz }).format(new Date(t));
    return `${wk} · ${dateLabel}`;
  };
  const iso = (t: number) => new Date(t).toISOString();
  const openMeetingInAsk = (m: (typeof list)[number]) => {
    const raw = m.raw;
    const whenText = `${dayOf(m.at)} ${clock(iso(m.at))}`;
    portToAsk(
      meetingPortPayload(
        {
          object: raw?.object ?? { type: "CalendarEvent", object_id: m.key, label: m.title },
          when: whenText,
          organizer: raw?.organizer ?? (m.organizer ? { name: m.organizer } : null),
          attendees: raw?.attendees ?? [],
          agenda: raw?.agenda ?? null,
          open_items: raw?.open_items ?? [],
        },
        null,
        {
          // the chip's "Meeting" link opens this meeting (12-01 walk: it went to Home)
          backHref: raw?.object
            ? `/meetings/brief/${encodeURIComponent(raw.object.type)}/${encodeURIComponent(raw.object.object_id)}`
            : undefined,
          prefillPrompt: `Prepare a meeting brief for "${m.title}" (${whenText}) with key context, open items, and risks. Keep it structured so we can add sections in chat.`,
          autoSubmit: true,
        },
      ),
    );
  };
  const weekCutoff = now + 7 * 864e5;
  const weekMeetings = list.filter((m) => m.at <= weekCutoff);
  const beyondWeekCount = Math.max(0, list.length - weekMeetings.length);
  const sheetMeetings = showBeyondWeek || weekMeetings.length === 0 ? list : weekMeetings;
  const groupedSheetDays = useMemo(() => {
    const groups: { key: string; heading: string; items: typeof list }[] = [];
    const byKey = new Map<string, { key: string; heading: string; items: typeof list }>();
    for (const m of sheetMeetings) {
      const k = ymdFmt.format(new Date(m.at));
      let g = byKey.get(k);
      if (!g) {
        g = { key: k, heading: dayHeadingOf(m.at), items: [] };
        byKey.set(k, g);
        groups.push(g);
      }
      g.items.push(m);
    }
    return groups;
  }, [sheetMeetings]); // eslint-disable-line react-hooks/exhaustive-deps

  const calBlocked = h.calendarStatus === "blocked" || h.calendarStatus === "not_synced";
  const nextDayLabel = next ? dayOf(next.at) : null;
  const cardHeading = title?.trim() || (nextDayLabel && nextDayLabel !== "Today" ? "Upcoming" : "Today");
  return (
    <div aria-label={cardHeading}>
      <Head title={cardHeading} tone="meetings" icon={PhCalendar}>
        <button
          type="button"
          onClick={() => setFullWeekOpen(true)}
          data-testid="today-full-week-btn"
          className="more-link inline-flex shrink-0 cursor-pointer items-center gap-1"
        >
          <span>Full week</span>
        </button>
      </Head>
      {h.meetings.loading && <div className="h-20 rounded-[12px] bg-[var(--w-well)]" />}
      {h.meetings.error && <p className="text-[15px] text-[var(--w-red)]">Meetings could not be read. <button className="underline" onClick={h.meetings.retry}>Try again</button></p>}
      {!h.meetings.loading && !next && (
        <p className="text-[15px] text-[var(--w-ink-2)]">
          {va
            ? "Calendar stays private while viewing as someone else."
            : calBlocked
              ? "Your calendar isn't connected yet."
              : h.calendarStatus === "no_calendar"
                ? "No calendar found for your account."
                : "No meetings in the next two weeks."}
        </p>
      )}
      {!va && !h.meetings.loading && next && calBlocked && (
        <p className="mb-2.5 rounded-[10px] border border-[var(--w-line)] bg-[var(--w-well)]/70 px-2.5 py-1.5 text-[12.5px] leading-[17px] text-[var(--w-ink-2)]" data-testid="home-calendar-notice">
          Some calendars not connected yet —{" "}
          <button type="button" onClick={() => setFullWeekOpen(true)} className="cursor-pointer font-medium text-[var(--w-accent)] hover:underline">
            view full week
          </button>
        </p>
      )}
      {next && (() => {
        const nextDay = dayOf(next.at);
        const isSoon = nextDay === "Today" || (next.at - Date.now() <= 24 * 3600_000);
        return (
        <div className={isSoon ? "next-up" : "next-up next-up-calm"} data-urgent={isSoon ? "true" : "false"}>
          <p className={`text-[13px] font-semibold ${isSoon ? "text-[var(--w-red)]" : "text-[var(--w-ink-2)]"}`}>Up next, {nextDay}</p>
          <p className="num mt-0.5 text-[24px] leading-8 font-bold tracking-[-0.02em]">{clock(iso(next.at))}</p>
          <p className="text-[15px] font-semibold">{next.title}</p>
          <p className="text-[14px] text-[var(--w-ink-2)]">{next.repeats ? `Every ${new Intl.DateTimeFormat("en-CA", { weekday: "long", timeZone: tz }).format(new Date(next.at))}` : `${next.people} people`}{next.where ? `, ${next.where.replace("Microsoft Teams Meeting", "Teams")}` : ""}</p>
          <Link
            href="/ask?port=1"
            onClick={() => openMeetingInAsk(next)}
            data-testid="today-open-in-ask"
            className="btn btn-primary btn-sm mt-3 inline-flex items-center gap-1.5"
          >
            <span>Open in Ask</span>
            <ArrowUpRight className="size-3.5" aria-hidden />
          </Link>
        </div>
        );
      })()}
      {list.length > 1 && (
        <ul className="mt-3 divide-y divide-[var(--w-line)]">
          {list.slice(1, wide ? 7 : 4).map((m) => (
            <li key={`${m.key}-${m.at}`}>
              <Link
                href="/ask?port=1"
                onClick={() => openMeetingInAsk(m)}
                className="row -mx-2 grid grid-cols-[112px_minmax(0,1fr)_auto] items-end gap-3 px-2 py-2 text-[15px]"
                title={`Open "${m.title}" in Ask`}
              >
                <span className="num">
                  <span className="block text-[13px] text-[var(--w-ink-3)]">{dayOf(m.at)}</span>
                  <span className="font-semibold">{clock(iso(m.at))}</span>
                </span>
                <span className="min-w-0 truncate">{m.title}</span>
                <ArrowUpRight className="mb-0.5 size-3.5 shrink-0 text-[var(--w-ink-3)]" aria-hidden />
              </Link>
            </li>
          ))}
        </ul>
      )}
      <div className="mt-3 flex items-center justify-between gap-2 border-t border-[var(--w-line)] pt-2.5">
        <Link
          href="/meetings?view=weekly"
          data-testid="today-weekly-review-link"
          className="inline-flex items-center gap-1.5 text-[13px] font-semibold text-[var(--w-accent)] hover:underline"
        >
          <BookOpen className="size-3.5 shrink-0" aria-hidden />
          <span>Weekly review</span>
        </Link>
        <button
          type="button"
          onClick={() => setFullWeekOpen(true)}
          className="inline-flex cursor-pointer items-center gap-1 text-[12.5px] font-medium text-[var(--w-ink-3)] transition-colors hover:text-[var(--w-ink)]"
        >
          <span>{weekMeetings.length > 0 ? `${weekMeetings.length} in the next 7 days` : "7-day schedule"}</span>
          <ChevronRight className="size-3.5" aria-hidden />
        </button>
      </div>
      <Sheet
        open={fullWeekOpen}
        onOpenChange={setFullWeekOpen}
        title="Full week schedule"
        description="Your upcoming 7-day calendar with one-click Ask meeting prep."
        icon={<CalendarDays className="size-4 shrink-0 text-[var(--t-meetings)]" aria-hidden />}
        footer={
          <div className="flex flex-wrap items-center justify-between gap-2">
            <Link
              href="/meetings?view=weekly"
              onClick={() => setFullWeekOpen(false)}
              data-testid="full-week-weekly-review"
              className="btn btn-primary btn-sm inline-flex items-center gap-1.5"
            >
              <BookOpen className="size-3.5" aria-hidden />
              <span>Open Weekly review</span>
            </Link>
            <Link
              href="/meetings"
              onClick={() => setFullWeekOpen(false)}
              className="btn btn-quiet btn-sm inline-flex items-center gap-1"
            >
              <span>Full meetings &amp; follow-ups</span>
              <ArrowUpRight className="size-3.5" aria-hidden />
            </Link>
          </div>
        }
      >
        <div className="space-y-4" data-testid="full-week-sheet-body">
          {va && (
            <p className="rounded-[12px] border border-[var(--w-line)] bg-[var(--w-well)] px-3.5 py-2.5 text-[13.5px] text-[var(--w-ink-2)]">
              Calendar stays private while viewing as someone else.
            </p>
          )}
          {!va && calBlocked && (
            <div
              role="status"
              data-testid="full-week-calendar-banner"
              className="rounded-[12px] border border-[var(--w-line)] bg-[var(--w-amber-tint)]/70 px-3.5 py-2.5 text-[13px] leading-5 text-[var(--w-ink)]"
            >
              {h.calendarNote ?? "Your own calendar isn't connected yet."} Only meetings from connected calendars are shown.
            </div>
          )}
          {h.meetings.loading && (
            <div className="space-y-2.5">
              {[0, 1, 2, 3].map((k) => (
                <div key={k} className="h-14 rounded-[12px] bg-[var(--w-well)]" />
              ))}
            </div>
          )}
          {h.meetings.error && (
            <p className="text-[14px] text-[var(--w-red)]">
              Meetings could not be read.{" "}
              <button type="button" className="underline" onClick={h.meetings.retry}>
                Try again
              </button>
            </p>
          )}
          {!va && !h.meetings.loading && !h.meetings.error && groupedSheetDays.length === 0 && (
            <p className="py-4 text-[14px] text-[var(--w-ink-2)]">
              {calBlocked
                ? "Connect your calendar to see upcoming meetings here."
                : h.calendarStatus === "no_calendar"
                  ? "No calendar found for your account."
                  : "No upcoming meetings in the next 7 days."}
            </p>
          )}
          {groupedSheetDays.map((group) => (
            <section key={group.key} className="space-y-2">
              <h3 className="text-[12px] font-semibold tracking-[0.03em] text-[var(--w-ink-3)] uppercase">
                {group.heading}
              </h3>
              <ul className="divide-y divide-[var(--w-line)] rounded-[12px] border border-[var(--w-line)] bg-[var(--w-canvas)]">
                {group.items.map((m) => (
                  <li key={`${m.key}-${m.at}`} className="flex items-start justify-between gap-3 px-3.5 py-2.5">
                    <div className="min-w-0 flex-1">
                      <div className="flex items-baseline gap-2">
                        <span className="num shrink-0 text-[13px] font-semibold text-[var(--w-ink)]">
                          {clock(iso(m.at))}
                        </span>
                        <span className="min-w-0 truncate text-[14px] font-semibold text-[var(--w-ink)]" title={m.title}>
                          {m.title}
                        </span>
                      </div>
                      <p className="mt-0.5 truncate text-[12.5px] text-[var(--w-ink-3)]">
                        {m.repeats
                          ? `Every ${new Intl.DateTimeFormat("en-CA", { weekday: "long", timeZone: tz }).format(new Date(m.at))}`
                          : `${m.people} ${m.people === 1 ? "person" : "people"}`}
                        {m.where ? ` · ${m.where.replace("Microsoft Teams Meeting", "Teams")}` : ""}
                      </p>
                    </div>
                    <Link
                      href="/ask?port=1"
                      onClick={() => {
                        openMeetingInAsk(m);
                        setFullWeekOpen(false);
                      }}
                      data-testid="full-week-open-ask"
                      className="btn btn-sm shrink-0 inline-flex items-center gap-1"
                      title={`Prep "${m.title}" in Ask`}
                    >
                      <span>Open in Ask</span>
                      <ArrowUpRight className="size-3.5" aria-hidden />
                    </Link>
                  </li>
                ))}
              </ul>
            </section>
          ))}
          {!va && beyondWeekCount > 0 && (
            <button
              type="button"
              onClick={() => setShowBeyondWeek((v) => !v)}
              className="text-[13px] font-semibold text-[var(--w-accent)] hover:underline cursor-pointer"
            >
              {showBeyondWeek ? "Show next 7 days only" : `Show ${beyondWeekCount} more in days 8–14`}
            </button>
          )}
        </div>
      </Sheet>
    </div>
  );
}

/* ---------- metrics ---------- */
type Fig = {
  value: number;
  currency: string | null;
  isPercent?: boolean;
  period: string;
  running: boolean;
  prev: { period: string; value: number } | null;
  delta: number | null;
  series: number[];
  others: { currency: string; value: number; prev?: { period: string; value: number } | null }[];
  /** the running month, said beside a finished month's figure ("December so far: …") */
  sofar?: { period: string; month?: string; parts: { currency: string | null; value: number }[] } | null;
  /** the month shown and the one before it ("2026-11-01"), as the card chose them */
  month?: string;
  prevMonth?: string;
  /** a measure kept per currency, stated as one total in CAD at each invoice's own rate (lib/combined-money) */
  combined?: CombinedMonth | null;
  /** why the combined total is not shown, when it cannot be */
  combinedNote?: string | null;
  /** records the figure counts that hold no value, so add nothing to it (the read's own unread_cells) */
  unread?: { n: number; of: number } | null;
};
const NUM = (v: unknown) => (typeof v === "number" ? v : typeof v === "string" && /^-?\d+(\.\d+)?$/.test(v.trim()) ? Number(v) : null);
function measureIsPercent(item: InsightInfo, currency: string | null, measures?: readonly MeasureInfo[]): boolean {
  if (currency) return false;
  const bareId = item.measure?.id ?? (item.id.startsWith("measure_") ? item.id.slice("measure_".length) : null);
  if (bareId && measures?.length) {
    const info = measures.find((m) => m.id === bareId);
    if (info) return info.unit.toLowerCase() === "percent";
  }
  return isPercentageMetric(item, null, currency);
}
/** A catalogue measure that counts records (unit "count", or a count(...) value): the only kind an
 *  empty read makes 0. A tile with no catalogue measure behind it is never one. */
function isCountMeasure(item: InsightInfo, measures?: readonly MeasureInfo[]): boolean {
  const bareId = item.measure?.id ?? (item.id.startsWith("measure_") ? item.id.slice("measure_".length) : null);
  const info = bareId ? (measures ?? []).find((m) => m.id === bareId) as { unit?: string | null; value?: string | null } | undefined : undefined;
  if (!info) return false;
  return String(info.unit ?? "").toLowerCase() === "count" || /^\s*count\(/i.test(String(info.value ?? ""));
}
/** How many of the records a figure counts hold no value (the read's ``unread_cells`` beside its
 *  ``row_count``), for the month shown: a sum says so beside itself, never only in a column the card hides. */
function unreadOf(cols: readonly string[], rows: readonly (readonly unknown[])[], month: string | null, mi: number): { n: number; of: number } | null {
  const ui = cols.indexOf("unread_cells"), ri = cols.indexOf("row_count");
  if (ui < 0 || ri < 0) return null;
  let n = 0, of = 0;
  for (const row of rows) {
    if (month != null && mi >= 0 && String(row[mi]) !== month) continue;
    n += NUM(row[ui]) ?? 0;
    of += NUM(row[ri]) ?? 0;
  }
  return n > 0 ? { n, of } : null;
}
/** One figure from an Insights result, honestly: a running month is never set against a finished
 *  one as a percentage, and a measure kept in two currencies shows both, never a sum of them. */
function figure(item: InsightInfo, r: InsightResult, measures?: readonly MeasureInfo[]): Fig | null {
  const cols = r.columns ?? [];
  const vi = cols.indexOf("value"), mi = cols.indexOf("month"), ci = cols.findIndex((c) => /(^|_)currency$/.test(c));
  // a by-month count read in full with no row has none in any month of it (rows are sums by month):
  // 0 for the last finished month and 0 so far in this one (12-05: "Batches rejected by QC" read
  // "–" beside Pulse's 0% reject rate). Only a count: an average (lead time) or sum with no row has
  // no value at all, and money and rates stay unread too; those cards are replaced or hidden, said.
  if (vi >= 0 && mi >= 0 && ci < 0 && (r.rows ?? []).length === 0 && isCountMeasure(item, measures) && !(r as { withheld?: unknown }).withheld) {
    const running = `${curMonth()}-01`;
    const d = new Date(`${running}T00:00:00Z`);
    const last = new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth() - 1, 1)).toISOString().slice(0, 10);
    return { value: 0, currency: null, isPercent: false, period: monthName(last).name, running: false, prev: null, delta: null, series: [], others: [], month: last,
      sofar: { period: monthName(running).name, month: running, parts: [{ currency: null, value: 0 }] } };
  }
  if (vi >= 0 && (mi >= 0 || ci >= 0)) {
    const by = new Map<string, { month: string; value: number }[]>();
    for (const row of r.rows ?? []) { const v = NUM(row[vi]); if (v == null) continue; const cur = ci >= 0 ? String(row[ci] ?? "") : ""; if (ci >= 0 && !cur) continue; by.set(cur, [...(by.get(cur) ?? []), { month: mi >= 0 ? String(row[mi]) : "", value: v }]); }
    if (by.size === 0) return null;
    const mf = monthFigure([...by.entries()].flatMap(([cur, pts]) => pts.map((x) => ({ currency: cur, month: x.month, value: x.value }))), `${curMonth()}-01`);
    if (!mf) return null;
    const p = monthName(mf.month);
    const currency = mf.currency || null;
    return {
      value: mf.value, currency, isPercent: measureIsPercent(item, currency, measures), period: mi >= 0 ? p.name : "", running: mi >= 0 && mf.running,
      prev: mf.prev ? { period: monthName(mf.prev.month).name, value: mf.prev.value } : null,
      delta: mf.prev && !mf.running && mf.prev.value ? ((mf.value - mf.prev.value) / Math.abs(mf.prev.value)) * 100 : null,
      series: mf.series,
      others: mf.others.map((o) => ({ currency: o.currency, value: o.value, prev: o.prev ? { period: monthName(o.prev.month).name, value: o.prev.value } : null })),
      month: mi >= 0 ? mf.month : undefined, prevMonth: mf.prev?.month, unread: unreadOf(cols, r.rows ?? [], mi >= 0 ? mf.month : null, mi),
      sofar: mf.sofar && mi >= 0 ? { period: monthName(mf.sofar.month).name, month: mf.sofar.month, parts: mf.sofar.parts.map((x) => ({ currency: x.currency || null, value: x.value })) } : null,
    };
  }
  if (vi >= 0 && mi < 0 && ci < 0) {
    const firstVal = (r.rows ?? []).map((row) => NUM(row[vi])).find((v) => v != null);
    if (firstVal != null) {
      return { value: firstVal, currency: null, isPercent: measureIsPercent(item, null, measures), period: "", running: false, prev: null, delta: null, series: [], others: [] };
    }
  }
  const k = extractKpiSummary(item, r);
  if (!k) return null;
  const p = monthName(k.label);
  const prevLabel = k.sparkLabels?.at(-2), prevVal = k.sparkline.at(-2);
  return { value: k.rawValue, currency: k.currency, isPercent: measureIsPercent(item, k.currency, measures), period: /^\d{4}-\d{2}-01$/.test(k.label) ? p.name : "", running: p.running, prev: prevLabel && prevVal != null ? { period: monthName(prevLabel).name, value: prevVal } : null, delta: p.running ? null : k.deltaPct, series: k.sparkline, others: [] };
}
const fmt = (v: number, cur: string | null, explicitCad = false, isPercent = false) =>
  formatHomeMetric(v, cur, explicitCad, isPercent, money);
const short = (t: string) => t.replace(/^Measures?:\s*/i, "").replace(/,? last \d+ days?$/i, "");

function sleepAbortable(ms: number, signal: AbortSignal): Promise<boolean> {
  if (signal.aborted) return Promise.resolve(false);
  return new Promise((resolve) => {
    const onAbort = () => {
      clearTimeout(timer);
      resolve(false);
    };
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", onAbort);
      resolve(!signal.aborted);
    }, ms);
    signal.addEventListener("abort", onAbort, { once: true });
  });
}

/** A chart whose first read is still being stored answers 425 `insight_filling`: said as "updating", never an error. */
const isFilling = (e: unknown) => e instanceof ApiError && (e.code === "insight_filling" || e.status === 425);

/** One currency amount as the combined card says it: CAD as CA$ (the card shows two currencies). */
const sayMoney = (v: number, cur: string) => fmt(v, cur, true);

/** A per-currency month figure as one CAD total at the invoices' own rates, or itself with the reason it is not. */
function withCombined(f: Fig, field: CombinedField, months: readonly CurrencyAuditBucketModel[] | null): Fig {
  const none = (why: string): Fig => ({ ...f, combinedNote: why });
  if (!months) return none("The combined total in CAD is not available now; each currency is shown on its own.");
  if (!f.month) return f;
  const c = combinedMonth(field, months, f.month, f.prevMonth ?? null, sayMoney);
  if (!c) return none("The combined total in CAD is not available for this month; each currency is shown on its own.");
  const sofar = f.sofar?.month
    ? (() => { const s = combinedMonth(field, months, f.sofar!.month!, null, sayMoney); return s ? { ...f.sofar!, parts: s.parts.map((x) => ({ currency: x.currency, value: x.value })) } : f.sofar; })()
    : f.sofar;
  return {
    ...f, value: c.total, currency: "CAD", combined: c, others: [], series: c.series.length > 1 ? c.series : f.series, sofar,
    prev: f.prev && c.prevTotal != null ? { period: f.prev.period, value: c.prevTotal } : null,
    delta: f.running ? null : c.pct,
  };
}

function useFigure(id: string | undefined, catalog: InsightInfo[], measures?: readonly MeasureInfo[]) {
  const item = catalog.find((x) => x.id === id) ?? null;
  const vaKey = viewingAs()?.key ?? "";
  const [filling, setFilling] = useState(0);   // times in a row it was still being prepared
  useEffect(() => { setFilling(0); }, [id, vaKey]);
  const r = useLoad(async (s) => {
    if (!id) return null;
    const onStored = Object.assign(() => undefined, {
      onFilling: () => { if (!s.aborted) setFilling((n) => Math.max(n, 1)); },
    });
    const read = async () => {
      try {
        const got = await getInsight(id, s, false, onStored);
        if (!s.aborted) setFilling(0);
        return got;
      } catch (e) {
        if (isFilling(e) && !s.aborted) { setFilling((n) => n + 1); return null; }
        throw e;
      }
    };
    try {
      return await read();
    } catch (e) {
      if (isFilling(e)) throw e;
      const ok = await sleepAbortable(2500, s);
      if (!ok || s.aborted) return null;
      return read();
    }
  }, [id, vaKey]);
  const retry = r.retry;
  const asking = filling > 0 && filling <= FILLING_MAX_RETRIES && !r.data;
  useEffect(() => {
    if (!asking || r.loading) return;
    const t = setTimeout(retry, fillingRetryDelay(filling - 1));
    return () => clearTimeout(t);
  }, [asking, r.loading, retry, filling]);
  const updating = filling > 0 && !r.data && !r.error;
  const field = combinedFieldOf(item?.measure?.id);
  const audit = useCombinedAudit(field != null);
  const base = item && r.data ? figure(item, r.data, measures) : null;
  const waiting = field != null && base != null && audit.loading && !audit.data;   // never the CAD-only figure first
  const f = base && field && !waiting ? withCombined(base, field, audit.data?.months ?? null) : waiting ? null : base;
  return { item, r, f, updating, stuck: updating && !asking, waiting };
}

function isAllRedacted(r: InsightResult | null | undefined): boolean {
  if (!r || !r.rows?.length) return false;
  const cols = r.columns ?? [];
  const vi = cols.indexOf("value");
  if (vi < 0) return false;
  return r.rows.every((row) => row[vi] == null);
}

const LIST_READABLE_FALLBACK = ["stock_vs_open_orders", "supplier_lead_time", "approvals_waiting", "planner_open"] as const;
const PULSE_READABLE_FALLBACK = ["measure_open_orders", "measure_late_orders", "measure_invoices_issued", "measure_late_purchase_orders"] as const;

function Spark({ vals, h = 28, w = 80, fill = false }: { vals: number[]; h?: number; w?: number; fill?: boolean }) {
  const gid = `g${useId().replace(/[^a-zA-Z0-9]/g, "")}`;
  const clean = vals.filter((v) => Number.isFinite(v));
  if (clean.length < 2) return null;
  const max = Math.max(...clean);
  const minVal = Math.min(...clean);
  const span = max - minVal;
  // Tight non-zero series (e.g. 295..335 monthly orders) use a gentle baseline so the real curve is visible
  const min = minVal > 0 && span > 0 && span / max < 0.38 ? Math.max(0, minVal - span * 0.28) : Math.min(minVal, 0);
  const pts = clean.map((v, i) => [(i / (clean.length - 1)) * w, h - 3 - ((v - min) / (max - min || 1)) * (h - 6)] as [number, number]);
  const lastPt = pts.at(-1);
  if (!lastPt) return null;
  const d = smooth(pts);
  return (
    <svg viewBox={`0 0 ${w} ${h}`} preserveAspectRatio="none" className="spark" data-draw="in" aria-hidden>
      {fill && <defs><linearGradient id={gid} x1="0" y1="0" x2="0" y2="1"><stop offset="0" stopColor="currentColor" stopOpacity="0.3" /><stop offset="1" stopColor="currentColor" stopOpacity="0" /></linearGradient></defs>}
      {fill && <path d={`${d} L ${w} ${h} L 0 ${h} Z`} fill={`url(#${gid})`} className="chart-area" />}
      <path d={d} pathLength={1} className="spark-line chart-spark-line" />
      <circle cx={lastPt[0]} cy={lastPt[1]} r="2.6" className="spark-dot chart-value" />
    </svg>
  );
}

/** A metric tile. Every tile in a row has the same geometry: a two-line name, the figure (other
 *  currencies beside it, never wrapped under it), a trend band (or a quiet note when the measure
 *  keeps no history) and one period line. "@late" reads the live late-PO list, the same read as
 *  the Late module, so the two never show different counts. */
function Kpi({ m, lay, editing, catalog, measures, onSetAlert, siblingKpiIds, onKpiFallback, onDropRedactedKpi }: { m: Mod; lay: LayoutApi; editing: boolean; catalog: InsightInfo[]; measures: MeasureInfo[]; onSetAlert: (name: string) => void; siblingKpiIds?: readonly string[]; onKpiFallback?: (key: string, id: string | undefined) => void; onDropRedactedKpi?: (key: string, drop: boolean) => void }) {
  if (m.insight === "@late") return <LateKpi m={m} lay={lay} editing={editing} catalog={catalog} onSetAlert={onSetAlert} />;
  return <MeasureKpi m={m} lay={lay} editing={editing} catalog={catalog} measures={measures} onSetAlert={onSetAlert} siblingKpiIds={siblingKpiIds} onKpiFallback={onKpiFallback} onDropRedactedKpi={onDropRedactedKpi} />;
}
/** Preserve #wmain vertical scroll position across local Home card view switches (Table -> Bar, + Metrics). */
function preserveMainScroll(action: () => void) {
  const main = typeof document !== "undefined" ? document.getElementById("wmain") : null;
  const savedTop = main ? main.scrollTop : 0;
  action();
  if (!main || savedTop <= 0) return;
  const restore = () => {
    if (Math.abs(main.scrollTop - savedTop) > 2) main.scrollTop = savedTop;
  };
  requestAnimationFrame(() => {
    restore();
    requestAnimationFrame(restore);
  });
}

const HOME_PIE_PALETTE = [
  "#2B6CB0", "#2F855A", "#C05621", "#B7791F", "#C53030", "#2C7A7B", "#6B8E23",
  "#4A5568", "#2B4C7E", "#8B5E3C",
];

/** Compact editorial pie chart for Home list cards with explicit middle-dot legend separator (e.g. "11.0% · 18"). */
function HomePieChart({ chart }: { chart: { labels: string[]; series: { values: (number | null)[] }[] } }) {
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const values = (chart.series[0]?.values ?? []).map((v) => (typeof v === "number" && Number.isFinite(v) && v > 0 ? v : 0));
  const total = values.reduce((a, b) => a + b, 0);
  if (total <= 0 || chart.labels.length === 0) return null;
  const hasFractional = values.some((v) => Math.round((v / total) * 1000) % 10 !== 0);
  const fmtPct = (v: number) => `${((v / total) * 100).toFixed(hasFractional ? 1 : 0)}%`;
  const fmtVal = (v: number) => new Intl.NumberFormat("en-CA", { maximumFractionDigits: 1 }).format(v);
  const cx = 104;
  const cy = 104;
  const r = 92;
  let angle = -Math.PI / 2;
  const slices = chart.labels.map((label, i) => {
    const val = values[i] ?? 0;
    const sweep = (val / total) * Math.PI * 2;
    const start = angle;
    const end = angle + sweep;
    angle = end;
    const x1 = cx + r * Math.cos(start);
    const y1 = cy + r * Math.sin(start);
    const x2 = cx + r * Math.cos(end);
    const y2 = cy + r * Math.sin(end);
    const large = sweep > Math.PI ? 1 : 0;
    const d = sweep >= Math.PI * 1.999
      ? `M ${cx} ${cy - r} A ${r} ${r} 0 1 1 ${cx - 0.01} ${cy - r} Z`
      : `M ${cx} ${cy} L ${x1.toFixed(2)} ${y1.toFixed(2)} A ${r} ${r} 0 ${large} 1 ${x2.toFixed(2)} ${y2.toFixed(2)} Z`;
    return { label, val, d, color: HOME_PIE_PALETTE[i % HOME_PIE_PALETTE.length] };
  });
  return (
    <div className="flex flex-col items-center gap-4 py-2 sm:flex-row sm:items-center sm:gap-6" data-testid="home-pie-chart">
      <svg viewBox="0 0 208 208" className="size-[196px] shrink-0" role="img" aria-label="Pie chart">
        {slices.map((s, i) => (
          <path
            key={`${s.label}-${i}`}
            d={s.d}
            fill={s.color}
            stroke="#ffffff"
            strokeWidth={1.75}
            opacity={hoverIdx !== null && hoverIdx !== i ? 0.45 : 1}
            className="transition-opacity duration-150"
            onMouseEnter={() => setHoverIdx(i)}
            onMouseLeave={() => setHoverIdx(null)}
          >
            <title>{`${s.label}: ${fmtPct(s.val)} · ${fmtVal(s.val)}`}</title>
          </path>
        ))}
      </svg>
      <ul className="w-full min-w-0 flex-1 space-y-1.5 text-[13px]">
        {slices.map((s, i) => (
          <li
            key={`${s.label}-${i}`}
            onMouseEnter={() => setHoverIdx(i)}
            onMouseLeave={() => setHoverIdx(null)}
            className={`flex items-center justify-between gap-3 rounded-md px-1.5 py-0.5 transition-opacity duration-150 ${hoverIdx !== null && hoverIdx !== i ? "opacity-50" : ""}`}
          >
            <span className="flex min-w-0 items-center gap-2">
              <span className="size-2.5 shrink-0 rounded-[3px]" style={{ backgroundColor: s.color }} aria-hidden />
              <span className="truncate text-[var(--w-ink)]" title={s.label}>{s.label}</span>
            </span>
            <span className="num shrink-0 whitespace-nowrap text-[var(--w-ink-2)]">
              {fmtPct(s.val)} · {fmtVal(s.val)}
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}

function MeasureKpi({ m, lay, editing, catalog, measures, onSetAlert, siblingKpiIds, onKpiFallback, onDropRedactedKpi }: { m: Mod; lay: LayoutApi; editing: boolean; catalog: InsightInfo[]; measures: MeasureInfo[]; onSetAlert: (name: string) => void; siblingKpiIds?: readonly string[]; onKpiFallback?: (key: string, id: string | undefined) => void; onDropRedactedKpi?: (key: string, drop: boolean) => void }) {
  const nonScalar = isNonScalarMeasure(m.insight, measures);
  const primary = useFigure(nonScalar ? undefined : m.insight, catalog, measures);
  const saysNothing = (x: ReturnType<typeof useFigure>) => !x.r.loading && !x.r.error && x.r.data != null && !x.f && !x.waiting && !x.updating;
  const redacted = nonScalar || (!primary.r.loading && (isAllRedacted(primary.r.data) || (catalog.length > 0 && !primary.item) || saysNothing(primary)));
  const fallbackId = useMemo(() => {
    if (!redacted) return undefined;
    return pickKpiFallbackId(m.key, m.insight, siblingKpiIds ?? [], catalog, measures);
  }, [redacted, m.key, m.insight, siblingKpiIds, catalog, measures]);
  const fallback = useFigure(fallbackId, catalog, measures);
  const fallbackRedacted = Boolean(fallbackId && !fallback.r.loading && (isAllRedacted(fallback.r.data) || saysNothing(fallback)));
  const secondFallbackId = useMemo(() => {
    if (!fallbackRedacted || !fallbackId) return undefined;
    return pickKpiFallbackId(m.key, m.insight, [...(siblingKpiIds ?? []), fallbackId], catalog, measures);
  }, [fallbackRedacted, fallbackId, m.key, m.insight, siblingKpiIds, catalog, measures]);
  const secondFallback = useFigure(secondFallbackId, catalog, measures);
  const effectiveFallbackId = fallbackRedacted ? secondFallbackId : fallbackId;
  useEffect(() => {
    onKpiFallback?.(m.key, effectiveFallbackId);
  }, [m.key, effectiveFallbackId, onKpiFallback]);
  const dropUnreadable = Boolean(
    !editing &&
    catalog.length > 0 &&
    redacted &&
    (!effectiveFallbackId || (secondFallbackId && !secondFallback.r.loading && (isAllRedacted(secondFallback.r.data) || saysNothing(secondFallback)))),
  );
  useEffect(() => {
    onDropRedactedKpi?.(m.key, dropUnreadable);
  }, [m.key, dropUnreadable, onDropRedactedKpi]);
  const active = fallbackRedacted ? (secondFallbackId ? secondFallback : primary) : (fallbackId ? fallback : primary);
  const { item, r, f, updating, stuck, waiting } = active;
  const missing = catalog.length > 0 && !item;
  const displayTitle = (!effectiveFallbackId && m.title?.trim()) || (item ? short(item.title) : missing ? "Not in your metrics" : "Reading...");
  const tone = toneOf((item as (InsightInfo & { group?: string }) | null)?.group);
  const chartKind = readHomeChartKind(m) ?? "kpi";
  const drawn = useMemo(() => (item && r.data ? rowsToDrawnChart(item, r.data) : null), [item, r.data]);
  const chartOptions = useMemo(() => {
    if (!drawn && !r.data?.rows?.length) return HOME_CHART_OPTIONS.filter((o) => o.kind === "kpi");
    const compat = new Set(compatibleChartKinds(drawn, r.data).map((c) => c.kind));
    compat.add("kpi");
    compat.add("table");
    return HOME_CHART_OPTIONS.filter((o) => compat.has(o.kind));
  }, [drawn, r.data]);
  const setKind = (next: HomeChartKind) => preserveMainScroll(() => lay.update(m.key, { view: { ...(m.view ?? {}), chartKind: next } }));

  if (chartKind !== "kpi" && item && r.data) {
    const cols = r.data.columns ?? [];
    const rows = r.data.rows ?? [];
    const shownChart = drawn && chartKind !== "table" ? capPieChart(applyChartKindOverride(drawn, chartKind as TileChartKind)) : null;
    return (
      <section className="card px-4 pt-3.5 pb-3.5">
        {editing && <div className="-mx-5 -mt-1 mb-2"><MetricPick value={effectiveFallbackId ?? m.insight} catalog={catalog} onPick={(id) => lay.update(m.key, { insight: id })} /></div>}
        <Head title={displayTitle} tone={tone} icon={PhChart}>
          <ModuleQuickActions title={displayTitle} onSetAlert={onSetAlert} />
          <More href={`/insights?i=${encodeURIComponent(item.id)}`}>Open</More>
        </Head>
        <div className="mb-2.5 flex flex-wrap items-center justify-between gap-2">
          {editing ? <HomeChartPicker modKey={m.key} value={chartKind} options={chartOptions} compact={m.size === "s"} onChange={setKind} /> : <span />}
          {f && <span className="num text-[13px] font-semibold text-[var(--w-ink-2)]">{fmt(f.value, f.currency, f.others.length > 0 || !!f.combined, !!f.isPercent)}</span>}
        </div>
        <div key={chartKind} className="chart-view-swap">
          {shownChart ? (
            shownChart.kind === "pie" || shownChart.kind === "donut" ? (
              <HomePieChart chart={shownChart} />
            ) : (
              <Suspense fallback={<div className="h-[240px] rounded-[12px] bg-[var(--w-well)]" />}>
                <ChartView chart={shownChart} />
              </Suspense>
            )
          ) : rows.length > 0 ? (
            <div className="chart-table-enter max-h-[240px] overflow-auto">
              <table className="w-full text-[13.5px]">
                <thead>
                  <tr className="border-b border-[var(--w-line)] text-left">
                    {cols.slice(0, 4).map((c, j) => <th key={c} className={`pb-1.5 text-[12px] font-medium text-[var(--w-ink-3)] ${j ? "pl-3 text-right" : ""}`}>{colLabel(c)}</th>)}
                  </tr>
                </thead>
                <tbody>
                  {rows.slice(0, 7).map((row, ri) => (
                    <tr key={ri} className="border-b border-[var(--w-line)] transition-colors hover:bg-[var(--w-hover)] last:border-0">
                      {cols.slice(0, 4).map((c, j) => <td key={c} className={`py-1.5 ${j ? "num pl-3 text-right whitespace-nowrap" : "max-w-0 truncate font-medium"}`}>{row[j] == null ? "–" : cellText(String(row[j]))}</td>)}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <p className="text-[14px] text-[var(--w-ink-2)]">No data available for this view.</p>
          )}
        </div>
      </section>
    );
  }

  const hasDualCur = (f?.others.length ?? 0) > 0 || !!f?.combined;
  const leftOutTotal = f?.combined?.leftOut ?? [];
  const period = f ? (f.period ? (f.running ? `So far in ${f.period}` : f.period) : asOfWords(r.data?.as_of)) : missing ? "Pick another metric" : stuck ? "Not available now: still being prepared" : updating ? "Updating, it fills in shortly" : r.error ? "Not available now" : "";
  const deltas = f ? kpiDeltas(f) : [];
  // the small second line: what the total is made of (each currency), the month before while this
  // one runs, the month under way while a finished one is shown; the full sum with each currency's
  // change and the rate it was converted at is the line's hover text
  const split = f?.combined ? f.combined.parts.map((x) => sayMoney(x.value, x.currency)).join(" + ") : f && f.others.length ? `Also ${f.others.map((o) => fmt(o.value, o.currency, true)).join(" · ")}` : null;
  const rateLine = f?.combined ? rateStatement(f.combined, rateSourceCaption) : null;   // visible, not only on hover
  const before = f?.prev && f.running ? `${f.prev.period} ${[fmt(f.prev.value, f.currency, hasDualCur, !!f.isPercent), ...f.others.filter((o) => o.prev != null).map((o) => fmt(o.prev!.value, o.currency, true))].join(" · ")}` : null;
  const sofar = f?.sofar && !before ? `${f.sofar.period} so far ${f.sofar.parts.map((x) => fmt(x.value, x.currency, hasDualCur, !!f.isPercent)).join(" · ")}` : null;
  // what the measure leaves out of this figure, in its own words and counts (as the Schedule says it)
  const excluded = (r.data as { excluded?: LeftOut[] } | null)?.excluded;
  const leftOut = leftOutLines(excluded);
  // what the figure leaves out: one quiet line ("15 not counted"), its words on hover (12-05 walk:
  // a three-line footnote under "Batches on quality hold"); a total that could not be made stays said
  const unreadNote = f?.unread ? `${f.unread.n} of ${f.unread.of} have no value, so add nothing to this figure` : null;
  const scope = [...leftOut, ...leftOutTotal, ...(unreadNote ? [unreadNote] : []), ...(f?.combinedNote ? [f.combinedNote] : [])].join(" · ") || null;
  const scopeShort = [leftOutShort(excluded), ...leftOutTotal, ...(unreadNote ? [unreadNote] : []), ...(f?.combinedNote ? [f.combinedNote] : [])].filter(Boolean).join(" · ") || null;
  const detailTitle = [f?.combined ? combinedParts(f.combined, sayMoney, rateSourceCaption) : null, before, sofar, scope].filter(Boolean).join("\n") || undefined;
  return (
    <KpiFrame tone={tone} href={item ? `/insights?i=${encodeURIComponent(item.id)}` : "/insights"}
      pick={editing ? <MetricPick value={effectiveFallbackId ?? m.insight} catalog={catalog} onPick={(id) => lay.update(m.key, { insight: id })} /> : null}
      controls={
        <div className="flex items-center gap-1">
          {editing && chartOptions.length > 1 && <HomeChartPicker modKey={m.key} value={chartKind} options={chartOptions} compact onChange={setKind} />}
          {item && <ModuleQuickActions title={displayTitle} onSetAlert={onSetAlert} />}
        </div>
      }
      title={displayTitle} loading={((r.loading || updating) && !f && !stuck) || waiting}
      figure={f ? fmt(f.value, f.currency, hasDualCur, !!f.isPercent) : "–"}
      deltas={deltas} series={f?.series ?? []} period={period}
      detail={[split, rateLine, before ?? sofar].filter(Boolean).join(" · ") || null} detailTitle={detailTitle} note={scopeShort} noteTitle={scope ?? undefined} />
  );
}
/** "As of 12:24 a.m." (today) or "As of Dec 4, 11:02 p.m.": when a figure that stands now was
 *  read, so two surfaces read at different moments can be told apart (12-05: Pulse 397 at 12:24
 *  a.m. beside an answer's 403 read at 12:07 a.m., before the orders view was rebuilt). */
function asOfWords(iso?: string | null): string {
  if (!iso) return "Right now";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "Right now";
  const today = new Date().toDateString() === d.toDateString();
  const when = today ? clock(iso) : at(iso);
  return when ? `As of ${when}` : "Right now";
}
function LateKpi({ m, lay, editing, catalog, onSetAlert }: { m: Mod; lay: LayoutApi; editing: boolean; catalog: InsightInfo[]; onSetAlert: (name: string) => void }) {
  const late = useLate();
  const displayTitle = m.title?.trim() || "Late purchase orders";
  return (
    <KpiFrame tone="purchasing" href="/?show=late" pick={editing ? <MetricPick value={m.insight} catalog={catalog} onPick={(id) => lay.update(m.key, { insight: id })} /> : null}
      controls={<ModuleQuickActions title={displayTitle} onSetAlert={onSetAlert} />}
      title={displayTitle} loading={late.loading || late.reading} figure={String(late.total)} deltas={[]} series={[]}
      period="Right now" detail={late.dating ? late.dating.words : null} note={late.rows[0] ? `Latest: ${late.rows[0].label}${late.rows[0].days_late != null ? `, ${late.rows[0].days_late} days` : ""}` : null} />
  );
}
/** One figure, read at a glance: the title, the number, one plain comparison ("Down 4% on
 *  October"), the trend, and one small line with what the figure is made of (its full working on
 *  hover). No kicker, no chip beside the number. */
function KpiFrame({ tone, href, pick, controls, title, loading, figure, deltas, series, period, detail, detailTitle, note, noteTitle }: { tone: string; href: string; pick: React.ReactNode; controls?: React.ReactNode; title: string; loading: boolean; figure: string; deltas: KpiDelta[]; series: number[]; period: string; detail: string | null; detailTitle?: string; note: string | null; noteTitle?: string }) {
  const compare = kpiCompareText(deltas);
  const dir = kpiCompareTone(deltas);
  return (
    <div className={`card kpi group/kpi relative t-${tone}`}>
      {pick}
      <div className="kpi-wrap relative">
        {controls && (
          <div className="kpi-controls absolute z-[2] opacity-0 transition-opacity duration-150 group-hover/kpi:opacity-100 focus-within:opacity-100">
            {controls}
          </div>
        )}
        <Link href={href} className="kpi-body chart-kpi-enter">
          <p className="kpi-title" title={title}>{title}</p>
          <div className="kpi-fig">
            {loading ? <span className="inline-block h-7 w-24 rounded-[6px] bg-[var(--w-well)] align-middle" /> : <span className="num kpi-num">{figure}</span>}
          </div>
          <p className="kpi-sub" data-testid="kpi-compare">
            <span>{period}</span>
            {compare && <span className={`kpi-change ${dir}`} data-testid="kpi-delta"> · {compare}</span>}
          </p>
          {(loading || series.length > 1 || note) && (
            <div className={`kpi-trend${!loading && series.length <= 1 && note ? " kpi-trend-note" : ""}`}>{loading ? <span className="inline-block h-[36px] w-full rounded-[6px] bg-[var(--w-well)] opacity-60" aria-hidden /> : series.length > 1 ? <Spark vals={series} h={36} w={240} fill /> : <span className="kpi-note" title={noteTitle} data-testid="kpi-note">{note}</span>}</div>
          )}
          {detail && !loading && <p className="kpi-parts num" data-testid="kpi-parts" title={detailTitle}>{detail}</p>}
        </Link>
      </div>
    </div>
  );
}

function MetricPick({ value, catalog, onPick }: { value?: string; catalog: InsightInfo[]; onPick: (id: string) => void }) {
  const groups = useMemo(() => { const g = new Map<string, InsightInfo[]>(); for (const it of catalog) { const k = (it as InsightInfo & { group?: string }).group ?? "Other"; g.set(k, [...(g.get(k) ?? []), it]); } return [...g.entries()]; }, [catalog]);
  return (
    <label className="block px-5 pt-3">
      <span className="sr-only">Metric</span>
      <select className="pick-select" value={value ?? ""} onChange={(e) => onPick(e.target.value)}>
        {!value && <option value="">Pick a metric</option>}
        {groups.map(([g, its]) => <optgroup key={g} label={short(g)}>{its.map((it) => <option key={it.id} value={it.id}>{short(it.title)}</option>)}</optgroup>)}
      </select>
    </label>
  );
}

const PULSE_DOMAIN_ORDER = ["Finance", "Sales", "Purchasing", "Operations", "Quality", "Customers", "Team"];

function pulseDomainOf(item: InsightInfo): string {
  const base = ((item as InsightInfo & { group?: string }).group || "").replace(/^Measures:\s*/i, "").trim();
  if (!base) return "Other";
  if (/^(?:qa\/qc|qa|qc|quality)$/i.test(base)) return "Quality";
  if (/^(?:customer\s+service|customers|service)$/i.test(base)) return "Customers";
  if (/^(?:operations|production|manufacturing|warehouse|plant)$/i.test(base)) return "Operations";
  if (/^(?:team|org|waiting|decisions|people|leadership|company)$/i.test(base)) return "Team";
  return base;
}

/** Home-specific metric picker for the Pulse module: zero dynamic suspension, zero scroll jump,
 *  and Home-specific wording ("N shown on Home" / "Reset Pulse defaults"). */
function PulseMetricsDrawer({
  open,
  onClose,
  allItems,
  selectedIds,
  onToggle,
  onReset,
}: {
  open: boolean;
  onClose: () => void;
  allItems: InsightInfo[];
  selectedIds: Set<string>;
  onToggle: (item: InsightInfo) => void;
  onReset: () => void;
}) {
  const glass = useGlass<HTMLDivElement>({ bezel: 18, depth: 26, blur: 14 });
  const [query, setQuery] = useState("");
  const [domain, setDomain] = useState("All");
  const domains = useMemo(() => {
    const counts = new Map<string, number>();
    for (const it of allItems) {
      const d = pulseDomainOf(it);
      counts.set(d, (counts.get(d) ?? 0) + 1);
    }
    const sorted = [...counts.keys()].sort((a, b) => {
      const ia = PULSE_DOMAIN_ORDER.indexOf(a);
      const ib = PULSE_DOMAIN_ORDER.indexOf(b);
      if (ia >= 0 && ib >= 0) return ia - ib;
      if (ia >= 0) return -1;
      if (ib >= 0) return 1;
      return a.localeCompare(b);
    });
    return [{ name: "All", count: allItems.length }, ...sorted.map((name) => ({ name, count: counts.get(name) ?? 0 }))];
  }, [allItems]);
  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return allItems.filter((it) => {
      if (domain !== "All" && pulseDomainOf(it) !== domain) return false;
      if (!q) return true;
      return `${it.title} ${it.about ?? ""} ${(it as InsightInfo & { group?: string }).group ?? ""}`.toLowerCase().includes(q);
    });
  }, [allItems, domain, query]);
  return (
    <Dialog.Root open={open} onOpenChange={(o) => !o && onClose()}>
      <Dialog.Portal>
        <Dialog.Overlay className="w-scrim fixed inset-0 z-50 bg-[var(--w-scrim)] backdrop-blur-[2px]" />
        <Dialog.Content
          ref={glass}
          data-dir="w"
          data-testid="pulse-metrics-drawer"
          onOpenAutoFocus={(e) => e.preventDefault()}
          className="wn glass sheet fixed inset-y-3 right-3 z-50 flex w-[480px] max-w-[calc(100%-24px)] flex-col overflow-clip rounded-[var(--r-sheet)]"
        >
          <div className="flex items-start justify-between gap-3 border-b border-[var(--w-line)] px-5 py-4">
            <div className="min-w-0">
              <Dialog.Title className="t-page">Pulse metrics</Dialog.Title>
              <Dialog.Description className="mt-0.5 text-[12.5px] text-[var(--w-ink-3)] tabular-nums">
                {selectedIds.size} shown on Home · {allItems.length} available
              </Dialog.Description>
            </div>
            <Dialog.Close aria-label="Close Pulse metrics" className="btn btn-quiet btn-sm !px-2"><X className="size-5" /></Dialog.Close>
          </div>
          <div className="space-y-2.5 border-b border-[var(--w-line)] px-5 py-3">
            <label className="flex h-9 items-center gap-2 rounded-[10px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-3 text-[13.5px]">
              <Search className="size-3.5 shrink-0 text-[var(--w-ink-3)]" aria-hidden />
              <input
                type="search"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="Search measures and metrics"
                aria-label="Search Pulse metrics"
                className="min-w-0 flex-1 bg-transparent outline-none placeholder:text-[var(--w-ink-3)]"
              />
            </label>
            <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Filter metrics by area">
              {domains.map((d) => (
                <button
                  key={d.name}
                  type="button"
                  aria-pressed={domain === d.name}
                  onClick={() => setDomain(d.name)}
                  className={`inline-flex h-6 shrink-0 cursor-pointer items-center gap-1 rounded-md px-2 text-[11.5px] font-medium whitespace-nowrap transition-colors ${
                    domain === d.name
                      ? "bg-[var(--w-accent)] text-[var(--w-on-accent)]"
                      : "bg-[var(--w-well)] text-[var(--w-ink-2)] hover:text-[var(--w-ink)]"
                  }`}
                >
                  <span>{d.name}</span>
                  <span className="num opacity-75">{d.count}</span>
                </button>
              ))}
            </div>
          </div>
          <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-5 py-3">
            <ul className="card overflow-hidden">
              {filtered.slice(0, 60).map((it, idx) => {
                const active = selectedIds.has(it.id);
                return (
                  <li key={it.id} className={`flex items-center gap-3 px-4 py-2.5 ${idx ? "border-t border-[var(--w-line)]" : ""}`}>
                    <span className="min-w-0 flex-1">
                      <span className="line-clamp-2 block text-[14px] leading-5 font-medium">{short(it.title)}</span>
                      <span className="block text-[12px] text-[var(--w-ink-3)]">{pulseDomainOf(it)}</span>
                    </span>
                    <button
                      type="button"
                      onClick={() => onToggle(it)}
                      className={`btn btn-sm shrink-0 ${active ? "btn-soft" : ""}`}
                    >
                      {active ? <Check className="size-3.5" aria-hidden /> : <Plus className="size-3.5" aria-hidden />}
                      <span>{active ? "Shown" : "Add"}</span>
                    </button>
                  </li>
                );
              })}
              {filtered.length === 0 && (
                <li className="px-4 py-4 text-[14px] text-[var(--w-ink-2)]">No metrics match that filter.</li>
              )}
            </ul>
          </div>
          <div className="flex items-center justify-between gap-3 border-t border-[var(--w-line)] bg-[var(--w-canvas)] px-5 py-3">
            <button type="button" onClick={onReset} className="btn btn-quiet btn-sm">
              <RotateCcw className="size-3.5" aria-hidden />
              <span>Reset Pulse defaults</span>
            </button>
            <button type="button" onClick={onClose} className="btn btn-primary btn-sm">Done</button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

function Pulse({ m, lay, catalog, measures, onSetAlert }: { m: Mod; lay: LayoutApi; catalog: InsightInfo[]; measures: MeasureInfo[]; onSetAlert: (name: string) => void }) {
  const [library, setLibrary] = useState(false);
  const scalarCatalog = useMemo(() => catalog.filter((c) => !isNonScalarMeasure(c.id, measures)), [catalog, measures]);
  const baseIds = (m.metrics ?? pickDefaultCanvasIds(scalarCatalog, 4)).filter((id) => !isNonScalarMeasure(id, measures));
  const ids = useMemo(() => {
    const out = [...baseIds];
    if (out.length < 3 && scalarCatalog.length > 0) {
      for (const fb of PULSE_READABLE_FALLBACK) {
        if (out.length >= 3) break;
        if (!out.includes(fb) && scalarCatalog.some((c) => c.id === fb)) out.push(fb);
      }
    }
    return out;
  }, [baseIds, scalarCatalog]);
  const picked = ids.map((id) => scalarCatalog.find((x) => x.id === id)).filter((x): x is InsightInfo => !!x);
  const tiles = m.size !== "s";
  const displayTitle = m.title?.trim() || "Pulse";
  const alertMetricTitle = picked[0] ? short(picked[0].title) : displayTitle;
  return (
    <div aria-label={displayTitle}>
      <Head title={displayTitle} tone="insights" icon={PhChart}>
        <ModuleQuickActions title={displayTitle} alertTitle={alertMetricTitle} onSetAlert={onSetAlert} />
        <button type="button" onClick={() => preserveMainScroll(() => setLibrary(true))} className="inline-flex cursor-pointer items-center gap-1 text-[14px] font-semibold text-[var(--w-accent)] hover:underline"><Plus className="size-4" />Metrics</button>
      </Head>
      {catalog.length === 0 && <div className="space-y-2">{[0, 1, 2].map((k) => <div key={k} className="h-12 rounded-[10px] bg-[var(--w-well)]" />)}</div>}
      {catalog.length > 0 && picked.length === 0 && <p className="text-[15px] text-[var(--w-ink-2)]">Pick the measures you want to watch.</p>}
      <ul className={tiles ? "pulse-tiles" : "divide-y divide-[var(--w-line)]"}>{picked.map((it) => <MetricRow key={it.id} item={it} catalog={catalog} measures={measures} tile={tiles} allowHideRedacted={picked.length > 1} />)}</ul>
      {library && (
        <PulseMetricsDrawer
          open={library}
          onClose={() => preserveMainScroll(() => setLibrary(false))}
          allItems={scalarCatalog}
          selectedIds={new Set(picked.map((p) => p.id))}
          onToggle={(it) => lay.update(m.key, { metrics: ids.includes(it.id) ? ids.filter((x) => x !== it.id) : [...ids, it.id] })}
          onReset={() => lay.update(m.key, { metrics: pickDefaultCanvasIds(scalarCatalog, 3) })}
        />
      )}
    </div>
  );
}
function MetricRow({ item, catalog, measures, tile, allowHideRedacted = false }: { item: InsightInfo; catalog: InsightInfo[]; measures: MeasureInfo[]; tile: boolean; allowHideRedacted?: boolean }) {
  const { r, f, updating, stuck, waiting } = useFigure(item.id, catalog, measures);
  if (allowHideRedacted && !r.loading && !f && !waiting && isAllRedacted(r.data)) return null;
  const hasDualCur = (f?.others.length ?? 0) > 0 || !!f?.combined;
  const prevSummary = f?.prev && f.running
    ? [
        `${f.prev.period}: ${fmt(f.prev.value, f.currency, hasDualCur, !!f.isPercent)}`,
        ...f.others.filter((o) => o.prev != null).map((o) => fmt(o.prev!.value, o.currency, true)),
      ].join(" · ")
    : f?.sofar ? `${f.sofar.period} so far: ${f.sofar.parts.map((x) => fmt(x.value, x.currency, hasDualCur, !!f.isPercent)).join(" · ")}` : null;
  const excluded = (r.data as { excluded?: LeftOut[] } | null)?.excluded;
  const leftOutNote = f ? leftOutShort(excluded) : null;
  const sub = f ? [f.period ? (f.running ? `So far in ${f.period}` : f.period) : null, prevSummary].filter(Boolean).join(" · ") || asOfWords(r.data?.as_of) : stuck ? "Not available now: still being prepared" : updating ? "Updating, it fills in shortly" : r.loading ? "Reading..." : r.error ? "Not available now" : "Open metric";
  return (
    <li>
      <Link href={`/insights?i=${encodeURIComponent(item.id)}`} className={`row -mx-2 grid items-center gap-x-3 px-2 py-2.5 ${tile ? "grid-cols-[minmax(0,1fr)_auto]" : "grid-cols-[minmax(0,1fr)_auto]"}`}>
        <span className="min-w-0"><span className="line-clamp-2 text-[15px] leading-5 font-semibold">{short(item.title)}</span><span className="mt-0.5 block text-[13px] leading-[18px] text-[var(--w-ink-3)]">{sub}</span>{leftOutNote && <span className="block text-[12px] leading-[16px] text-[var(--w-ink-3)]" data-testid="pulse-left-out" title={leftOutLines(excluded).join("\n")}>{leftOutNote}</span>}</span>
        <span className="flex flex-col items-end gap-0.5">
          <span className="num text-[16px] font-bold">{f ? fmt(f.value, f.currency, hasDualCur, !!f.isPercent) : "–"}</span>
          {f && f.others.map((o) => (
            <span key={o.currency} className="num text-[13px] font-semibold text-[var(--w-ink-2)]">{fmt(o.value, o.currency, true)}</span>
          ))}
          {f && f.series.length > 1 && <span className="mt-0.5 block h-5 w-16"><Spark vals={f.series} h={20} w={64} /></span>}
        </span>
      </Link>
    </li>
  );
}

/* ---------- a list or custom chart on Home ---------- */
function InsightList({ m, lay, editing, catalog, onSetAlert }: { m: Mod; lay: LayoutApi; editing: boolean; catalog: InsightInfo[]; onSetAlert: (name: string) => void }) {
  const router = useRouter();
  const resolvedId = useMemo(() => {
    if (!m.insight) return undefined;
    if (catalog.length === 0 || catalog.some((x) => x.id === m.insight)) return m.insight;
    return LIST_READABLE_FALLBACK.find((id) => catalog.some((x) => x.id === id)) ?? m.insight;
  }, [m.insight, catalog]);
  const item = catalog.find((x) => x.id === resolvedId) ?? null;
  const vaKey = viewingAs()?.key ?? "";
  const [filling, setFilling] = useState(0);
  useEffect(() => { setFilling(0); }, [resolvedId, vaKey]);
  const r = useLoad(async (s) => {
    if (!resolvedId || (catalog.length > 0 && !item)) return null;
    const onStored = Object.assign(() => undefined, {
      onFilling: () => { if (!s.aborted) setFilling((n) => Math.max(n, 1)); },
    });
    try {
      const got = await getInsight(resolvedId, s, false, onStored);
      if (!s.aborted) setFilling(0);
      return got;
    } catch (e) {
      if (isFilling(e) && !s.aborted) {
        setFilling((n) => n + 1);
        return null;
      }
      throw e;
    }
  }, [resolvedId, vaKey, catalog.length > 0 && !item]);
  const unknownId = resolvedId === "customers_waiting" && catalog.some((x) => x.id === "customers_reply_unknown") ? "customers_reply_unknown" : null;
  const unknownRead = useLoad(async (s) => (unknownId ? getInsight(unknownId, s) : null), [unknownId, vaKey]);
  const unknownNote = unknownId && unknownRead.data ? replyUnknownNote(unknownRead.data.columns ?? [], unknownRead.data.rows ?? []) : null;
  const retryList = r.retry;
  const askingList = filling > 0 && filling <= FILLING_MAX_RETRIES && !r.data;
  useEffect(() => {
    if (!askingList || r.loading) return;
    const t = setTimeout(retryList, fillingRetryDelay(filling - 1));
    return () => clearTimeout(t);
  }, [askingList, r.loading, retryList, filling]);
  const listUpdating = filling > 0 && !r.data && !r.error;
  const cols = r.data?.columns ?? [];
  const rawRows = r.data?.rows ?? [];
  const rows = useMemo(() => orderInsightListRows(resolvedId, cols, rawRows), [resolvedId, cols, rawRows]);
  const displayTitle = (resolvedId === m.insight && m.title?.trim()) || (item ? short(item.title).replace(/:.*$/, "") : "Saved view");
  const drawn = useMemo(() => (item && r.data ? rowsToDrawnChart(item, r.data) : null), [item, r.data]);
  const chartOptions = useMemo(() => {
    if (!drawn) return HOME_CHART_OPTIONS.filter((o) => o.kind === "table");
    const compat = new Set(compatibleChartKinds(drawn, r.data).map((c) => c.kind));
    compat.add("table");
    const xName = (drawn.x ?? "").trim();
    const isTimeAxis =
      /(^|_)(date|day|week|month|quarter|year|period)s?$/i.test(xName) ||
      (drawn.labels.length >= 2 && drawn.labels.every((l) => /^\d{4}-\d{2}|^(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\b/i.test(l.trim())));
    if (!isTimeAxis) {
      // Discrete entity lists (e.g. Customers waiting on us, Supplier lead time) are not continuous series.
      compat.delete("line");
      compat.delete("area");
      const firstSeries = (drawn.series[0]?.name ?? "").toLowerCase();
      const nonAdditiveMetric = /(?:days?|late|waiting|overdue|lead_time|age|hours?|rate|pct|percent|avg|median)/i.test(firstSeries);
      if (nonAdditiveMetric || drawn.labels.length > 8 || resolvedId === "customers_waiting") {
        compat.delete("pie");
      }
    }
    return HOME_CHART_OPTIONS.filter((o) => compat.has(o.kind));
  }, [drawn, r.data, resolvedId]);
  const requestedKind = readHomeChartKind(m) ?? "table";
  const chartKind = chartOptions.some((o) => o.kind === requestedKind) ? requestedKind : "table";
  const setKind = (next: HomeChartKind) => preserveMainScroll(() => lay.update(m.key, { view: { ...(m.view ?? {}), chartKind: next } }));
  const kpiFig = useMemo(() => (item && r.data ? figure(item, r.data) : null), [item, r.data]);
  const activeDrawn = useMemo(
    () => (drawn && chartKind !== "table" && chartKind !== "kpi" ? capPieChart(applyChartKindOverride(drawn, chartKind as TileChartKind)) : null),
    [drawn, chartKind],
  );
  // the first column names the row; then primary chart-y figures before secondary figures and dates
  const pick = useMemo(
    () => pickInsightListColumns(cols, rows, item?.chart?.y, m.size === "xl" ? 4 : 2),
    [cols, rows, item?.chart?.y, m.size],
  );
  const curCol = cols.findIndex((c) => /(^|_)currency$/.test(c));
  const listCap = m.size === "s" ? 5 : 7;
  // rows in more than one currency: a total per currency for each money column, over every row of
  // the list (not only those shown), in whole cents so no float drift reaches the figure
  const currencyTotals = useMemo(() => totalsPerCurrency(rows, pick.slice(1).map(({ c, j }) => ({ c, j })), curCol), [rows, pick, curCol]);
  return (
    <div>
      {editing && <div className="-mx-5 -mt-1 mb-2"><MetricPick value={m.insight} catalog={catalog} onPick={(id) => lay.update(m.key, { insight: id })} /></div>}
      <Head title={displayTitle} tone={toneOf((item as (InsightInfo & { group?: string }) | null)?.group)} icon={PhChart}>
        <ModuleQuickActions title={displayTitle} onSetAlert={onSetAlert} />
        {item && <More href={`/insights?i=${encodeURIComponent(item.id)}`}>{rows.length > listCap ? `All ${rows.length}` : "Open"}</More>}
      </Head>
      {item && /:/.test(item.title) && !m.title && (() => {
        const sub = item.title.replace(/^[^:]*:\s*/, "");
        return <p className="-mt-2 mb-2 text-[14px] text-[var(--w-ink-3)]">{sub ? sub.charAt(0).toUpperCase() + sub.slice(1) : ""}</p>;
      })()}
      {editing && !r.loading && !r.error && rows.length > 0 && chartOptions.length > 1 && (
        <div className="mb-2.5 flex items-center justify-between gap-2">
          <HomeChartPicker modKey={m.key} value={chartKind} options={chartOptions} compact={m.size === "s"} onChange={setKind} />
        </div>
      )}
      {(r.loading || (listUpdating && askingList)) && <div className="space-y-2">{[0, 1, 2, 3].map((k) => <div key={k} className="h-9 rounded-[10px] bg-[var(--w-well)]" />)}</div>}
      {listUpdating && !askingList && <p className="text-[15px] text-[var(--w-ink-2)]">Updating, it fills in shortly. <button className="font-semibold text-[var(--w-accent)] hover:underline" onClick={r.retry}>Try again</button></p>}
      {r.error && <p className="text-[15px] text-[var(--w-ink-2)]">This list is still loading on the server. <button className="font-semibold text-[var(--w-accent)] hover:underline" onClick={r.retry}>Try again</button></p>}
      {!r.loading && !listUpdating && !r.error && rows.length === 0 && <p className="text-[15px] text-[var(--w-ink-2)]">Nothing in this list right now.</p>}
      {unknownNote && (
        <p className="mb-2 text-[13px] text-[var(--w-ink-3)]" data-testid="reply-unknown-note">
          <Link href={`/insights?i=${unknownId}`} className="font-semibold hover:underline">{unknownNote.text}</Link>
        </p>
      )}
      {!r.loading && !r.error && rows.length > 0 && (
        <div key={chartKind} className={`chart-view-swap ${activeDrawn ? "min-h-[220px]" : ""}`}>
          {activeDrawn ? (
            activeDrawn.kind === "pie" || activeDrawn.kind === "donut" ? (
              <HomePieChart chart={activeDrawn} />
            ) : (
              <Suspense fallback={<div className="h-[240px] rounded-[12px] bg-[var(--w-well)]" />}>
                <ChartView chart={activeDrawn} />
              </Suspense>
            )
          ) : chartKind === "kpi" && kpiFig ? (
            <div className="chart-kpi-enter space-y-2 py-2" data-testid={`home-list-kpi-${m.key}`}>
              <div className="flex items-baseline gap-2.5">
                <span className="num text-[30px] leading-9 font-bold tracking-[-0.025em]">{fmt(kpiFig.value, kpiFig.currency)}</span>
                {kpiDeltas(kpiFig).map((d, i) => {
                  const rounded = Math.round(d.pct);
                  const tone = rounded === 0 ? "bg-[var(--w-well)] text-[var(--w-ink-3)]" : rounded > 0 ? "up" : "down";
                  return (
                    <span key={`${d.cur}-${i}`} title={d.vs} data-testid="kpi-delta" className={`num delta ${tone}`}>
                      {d.cur ? `${d.cur} ` : ""}{rounded > 0 ? "+" : rounded < 0 ? "−" : ""}{Math.abs(rounded)}%
                    </span>
                  );
                })}
              </div>
              {kpiFig.series.length > 1 && (
                <div className="h-12 w-full text-[var(--w-accent)]">
                  <Spark vals={kpiFig.series} h={46} w={320} fill />
                </div>
              )}
              <p className="text-[13px] text-[var(--w-ink-3)]">
                {kpiFig.period ? (kpiFig.running ? `So far in ${kpiFig.period}` : kpiFig.period) : "Latest figure"}
                {kpiDeltas(kpiFig)[0] ? ` · ${kpiDeltas(kpiFig)[0].vs}` : ""}
              </p>
            </div>
          ) : pick.length > 0 ? (
            <table className="chart-table-enter w-full text-[14.5px] [overflow-wrap:normal]">
              <thead><tr className="border-b border-[var(--w-line)] text-left">{pick.map(({ c }, x) => <th key={c} className={`pb-2 text-[13px] font-medium text-[var(--w-ink-3)] ${x ? "pl-4 text-right" : ""}`}>{colLabel(c)}</th>)}</tr></thead>
              <tbody>
                {(() => {
                  const shownRows = rows.slice(0, listCap);
                  const hasMixedCurrencies =
                    curCol >= 0 &&
                    new Set(shownRows.map((r) => String(r[curCol] ?? "").trim().toUpperCase()).filter(Boolean)).size > 1;
                  return shownRows.map((row, i) => {
                    const head = pick[0];
                    const rowHref = head && row[head.j] != null ? insightRowHref(cols, row, head.c, row[head.j], displayTitle) : null;
                    return (
                      <tr
                        key={i}
                        onClick={rowHref ? (e) => {
                          if ((e.target as HTMLElement | null)?.closest("a, button")) return;
                          router.push(rowHref);
                        } : undefined}
                        className={`border-b border-[var(--w-line)] transition-colors hover:bg-[var(--w-hover)] last:border-0 ${rowHref ? "cursor-pointer" : ""}`}
                      >
                        {pick.map(({ c, j }, x) => { const raw = row[j]; const n = NUM(raw); const cur = curCol >= 0 ? String(row[curCol] ?? "") : ""; const isDaysCol = /(?:^|_)days?$/i.test(c); return <td key={c} className={`py-2 ${x ? "num pl-4 text-right whitespace-nowrap" : "w-[56%] max-w-0 truncate font-medium"}`} title={x ? undefined : String(raw ?? "")}>{raw == null ? "–" : !x && rowHref ? (
                          <Link href={rowHref} className="block truncate hover:underline" data-testid={`home-list-row-${m.key}-${i}`}>{cellText(String(raw))}</Link>
                        ) : x && n != null ? (MONEY_COL.test(c) && cur ? fmt(n, cur, hasMixedCurrencies) : isDaysCol ? `${Math.round(n)}d` : new Intl.NumberFormat("en-CA", { maximumFractionDigits: 1 }).format(n)) : cellText(String(raw))}</td>; })}
                      </tr>
                    );
                  });
                })()}
              </tbody>
              {currencyTotals.length > 0 && (
                <tfoot data-testid={`home-list-totals-${m.key}`}>
                  {currencyTotals.map((t, ti) => (
                    <tr key={t.currency} className={ti === 0 ? "border-t border-[var(--w-line-2)]" : ""}>
                      <td className="pt-2 text-[13px] font-semibold text-[var(--w-ink-2)]" title={`The ${t.rows} ${t.rows === 1 ? "row" : "rows"} in ${t.currency} of this list added up; what is not on the list (a customer in credit, say) is not in it`}>{`Total ${t.currency}, ${t.rows} ${(colLabel(pick[0]?.c ?? "") || "row").toLowerCase()}${t.rows === 1 ? "" : "s"}`}</td>
                      {pick.slice(1).map(({ c }) => <td key={c} className="num pt-2 pl-4 text-right text-[13px] font-semibold whitespace-nowrap">{t.sums[c] == null ? "" : fmt(t.sums[c]!, t.currency, true)}</td>)}
                    </tr>
                  ))}
                </tfoot>
              )}
            </table>
          ) : null}
        </div>
      )}
    </div>
  );
}

/* ---------- late purchase orders ---------- */
/** The live late-PO list, read once for everything on Home that shows it (the module and the tile),
 *  so the two never disagree. While the server is still reading it says so and reads again. */
function useLate() {
  const late = useLoad(async (s) => {
    try {
      return await getLateList(0, s, 8);
    } catch (e) {
      if (s.aborted) throw e;
      await new Promise<void>((ok) => {
        const timer = setTimeout(ok, 2500);
        s.addEventListener("abort", () => { clearTimeout(timer); ok(); }, { once: true });
      });
      if (s.aborted) throw e;
      return getLateList(0, s, 8, true);
    }
  });
  const reading = !!late.data?.reading && (late.data?.items ?? []).length === 0;
  useEffect(() => { if (!reading) return; const t = setTimeout(late.retry, 4000); return () => clearTimeout(t); }, [reading, late.retry]);
  return { ...late, reading, rows: late.data?.items ?? [], total: late.data?.total ?? 0, dating: late.data?.dating ?? null, buckets: late.data?.buckets ?? [] };
}
function Late({ wide, title, onSetAlert }: { wide: boolean; title?: string; onSetAlert: (name: string) => void }) {
  const late = useLate();
  const rows = late.rows;
  const displayTitle = title?.trim() || "Late purchase orders";
  const shownRows = rows.slice(0, wide ? 8 : 5);
  const total = Math.max(late.total, rows.length);
  return (
    <div aria-label={displayTitle}>
      <Head title={displayTitle} tone="purchasing" icon={PhCart}>
        <ModuleQuickActions title={displayTitle} onSetAlert={onSetAlert} />
        <More href="/?show=late">{shownOfTotal(shownRows.length, total) ? `${shownOfTotal(shownRows.length, total)}, see all` : "All"}</More>
      </Head>
      {(late.loading || late.reading) && <div className="space-y-2" aria-label="Reading late purchase orders">{[0, 1, 2].map((k) => <div key={k} className="h-10 rounded-[10px] bg-[var(--w-well)]" />)}</div>}
      {late.error && <p className="text-[15px] text-[var(--w-ink-2)]">Late orders are still loading on the server. <button className="font-semibold text-[var(--w-accent)] hover:underline" onClick={late.retry}>Try again</button></p>}
      {!late.loading && !late.reading && !late.error && rows.length === 0 && <p className="text-[15px] text-[var(--w-ink-2)]">{(late.dating?.undated ?? 0) > 0 ? "None of the dated purchase orders are late." : "No purchase orders are late."}</p>}
      <ul className="divide-y divide-[var(--w-line)]">
        {shownRows.map((p) => {
          const cleanPoLabel = p.label.replace(/^PO(?=\d)/i, "PO ");
          const amtCur = (p.amount?.currency || "CAD").toUpperCase();
          const amtText = p.amount?.amount != null && Number.isFinite(Number(p.amount.amount))
            ? `${money(Number(p.amount.amount), "CAD")} ${amtCur}`
            : null;
          const poHref = safeHref(p.open_url) ?? "/?show=late";
          return (
            <li key={p.object_id}>
              <Link href={poHref} className="row -mx-2 flex items-center gap-3 px-2 py-2.5">
                <span className="min-w-0 flex-1">
                  <span className="row-title">{cleanPoLabel}</span>
                  <span className="row-sub">{p.supplier ?? p.reason}</span>
                </span>
                <span className="flex shrink-0 flex-col items-end gap-0.5 text-right">
                  {amtText && <span className="num text-[13px] font-semibold text-[var(--w-ink)]" data-testid="late-po-amount" title={p.amount_suspect ?? (p.open_lines ? `Still to receive on ${p.open_lines} unreceived ${p.open_lines === 1 ? "line" : "lines"}` : undefined)}>{p.amount_suspect ? `${amtText} (whole order)` : amtText}</span>}
                  {(() => {
                    const badge = latePoBadgeState(p);
                    if (!badge) return null;
                    return (
                      <span
                        className={`num late-days ${badge.tone}`}
                        title={badge.title}
                        data-testid="late-po-days"
                      >
                        {badge.label}
                      </span>
                    );
                  })()}
                </span>
              </Link>
            </li>
          );
        })}
      </ul>
      {!late.loading && !late.reading && !late.error && bucketParts(late.buckets).length > 0 && (
        <ul className="mt-2 flex flex-wrap gap-x-3 gap-y-0.5 text-[12.5px] leading-[17px] text-[var(--w-ink-3)]" data-testid="late-po-buckets" aria-label="Late orders by group">
          {bucketParts(late.buckets).map((b) => <li key={b.id} title={b.title}>{b.text}</li>)}
        </ul>
      )}
      {late.dating && late.dating.open > 0 && late.dating.undated > 0 && (
        <p className="mt-2 text-[13px] leading-[18px] text-[var(--w-ink-3)]" data-testid="late-po-dating" title={late.dating.words}>
          {`Only POs with an expected date can be late: ${Math.max(0, late.dating.open - late.dating.undated)} of ${late.dating.open} open POs have one.`}
        </p>
      )}
    </div>
  );
}

/* ---------- assist ---------- */
function AssistMod({ h, title, va }: { h: HomeData; title?: string; va: ViewingAs | null }) {
  const working = h.jobs.data?.jobs?.filter((j) => j.status === "running" || j.status === "queued") ?? [];
  const [peek, setPeek] = useState<string | null>(null);
  const job = peek ? h.jobs.data?.jobs?.find((j) => j.job_id === peek) ?? null : null;
  const displayTitle = title?.trim() || "Assist";
  const vaFirst = va ? va.name.trim().split(/\s+/)[0] : "";
  const vaPossessive = vaFirst ? (/s$/i.test(vaFirst) ? `${vaFirst}'` : `${vaFirst}'s`) : "your";
  return (
    <div aria-label={displayTitle}>
      <Head title={displayTitle} tone="assist" icon={PhTray}><More href="/assist">{h.ready.length > 3 ? `All ${h.ready.length} jobs` : "Open"}</More></Head>
      {!h.jobs.loading && h.ready.length === 0 && working.length === 0 && <p className="text-[15px] text-[var(--w-ink-2)]">Nothing waiting for {vaPossessive} approval.</p>}
      <ul className="divide-y divide-[var(--w-line)]">
        {h.ready.slice(0, 3).map((j) => (
          <li key={j.job_id}>
            {/* a short title (the one piece's own title, else the job's on one line, whole on hover)
                and one action; how many wait only when more than one does (12-05 owner walk) */}
            <button type="button" onClick={() => setPeek(j.job_id)} className="row -mx-2 flex w-[calc(100%+16px)] items-center gap-3 px-2 py-2 text-left" title={jobTitle(j.text)} data-testid="assist-mod-row">
              <span className="row-title min-w-0 flex-1 truncate">{j.pieces.length === 1 && j.pieces[0].title?.trim() ? j.pieces[0].title : jobTitle(j.text)}</span>
              {readyCount(j) > 1 && <span className="num shrink-0 text-[13px] text-[var(--w-ink-3)]">{readyCount(j)} pieces to approve</span>}
              <span className="more-link shrink-0">Review</span>
            </button>
          </li>
        ))}
      </ul>
      {working.length === 1 && (
        <button
          type="button"
          onClick={() => setPeek(working[0].job_id)}
          className="row -mx-2 mt-3 flex w-[calc(100%+16px)] items-center justify-between gap-2 border-t border-[var(--w-line)] px-2 pt-3 pb-1 text-left text-[14px] text-[var(--w-ink-2)]"
        >
          <span className="flex min-w-0 items-center gap-2"><span className="pulse-dot shrink-0" aria-hidden /><span className="truncate">1 job running: {jobTitle(working[0].text)}</span></span>
          <span className="more-link shrink-0">View</span>
        </button>
      )}
      {working.length > 1 && (
        <Link
          href="/assist?tab=working"
          className="row -mx-2 mt-3 flex items-center justify-between gap-2 border-t border-[var(--w-line)] px-2 pt-3 pb-1 text-[14px] text-[var(--w-ink-2)]"
        >
          <span className="flex items-center gap-2"><span className="pulse-dot" aria-hidden />{working.length} jobs running</span>
          <span className="more-link shrink-0">View all</span>
        </Link>
      )}
      <JobPeek job={job} onClose={() => setPeek(null)} onJob={() => h.jobs.retry()} />
    </div>
  );
}

/** One Assist job, opened over Home: what it read, the checklist, and each prepared change with
 *  its real approve and confirm, without leaving the page or losing your place. */
function JobPeek({ job, onClose, onJob }: { job: AssistJob | null; onClose: () => void; onJob: () => void }) {
  const glass = useGlass<HTMLDivElement>({ bezel: 18, depth: 26, blur: 14 });
  const bodyRef = useRef<HTMLDivElement | null>(null);
  const pendingPieces = job ? job.pieces.filter((pc) => pc.status === "prepared" && !pc.decision) : [];
  const triggerFooterApprove = () => {
    const root = bodyRef.current;
    if (!root) return;
    const primaryBtn = root.querySelector<HTMLButtonElement>("article footer button.btn-primary:not(:disabled)");
    if (primaryBtn) {
      primaryBtn.scrollIntoView({ behavior: "smooth", block: "center" });
      primaryBtn.focus();
      primaryBtn.click();
    } else {
      root.scrollTo({ top: root.scrollHeight, behavior: "smooth" });
    }
  };
  const openJobInAsk = (j: AssistJob) => {
    const piecesSummary = j.pieces
      .slice(0, 4)
      .map((pc) => `- **${pc.title}**: ${pc.summary || pc.reply || pc.status}`)
      .join("\n");
    portToAsk(
      assistItemPortPayload(
        {
          id: j.job_id,
          title: jobTitle(j.text),
          kind: "Assist job",
          status: j.status,
          when: j.requested_at ? at(j.requested_at) : undefined,
          summary: [j.summary || j.message, piecesSummary].filter(Boolean).join("\n\n"),
        },
        { isJob: true, backHref: `/assist?job=${encodeURIComponent(j.job_id)}` },
      ),
    );
  };
  return (
    <Dialog.Root open={!!job} onOpenChange={(o) => !o && onClose()}>
      <Dialog.Portal>
        <Dialog.Overlay className="w-scrim fixed inset-0 z-50 bg-[var(--w-scrim)] backdrop-blur-[2px]" />
        <Dialog.Content ref={glass} data-dir="w" className="wn glass sheet fixed inset-y-3 right-3 z-50 flex w-[620px] max-w-[calc(100%-24px)] flex-col overflow-clip rounded-[var(--r-sheet)]">
          {job && (
            <>
              <div className="px-6 pt-5 pb-3">
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0 flex-1">
                    <p className="t-meta">Assist, asked {ago(job.requested_at)}</p>
                    <Dialog.Title className="t-page mt-0.5">{jobTitle(job.text)}</Dialog.Title>
                  </div>
                  <Dialog.Close aria-label="Close" className="btn btn-quiet btn-sm shrink-0 !px-2"><X className="size-5" /></Dialog.Close>
                </div>
                <div className="mt-3 flex flex-wrap items-center gap-2">
                  <Link href="/ask?port=1" onClick={() => openJobInAsk(job)} data-testid="job-peek-open-ask" className="btn btn-sm inline-flex items-center gap-1">Open in Ask<ArrowUpRight className="size-3.5" aria-hidden /></Link>
                  <Link href={`/assist?job=${encodeURIComponent(job.job_id)}`} className="btn btn-sm">Open in Assist</Link>
                </div>
              </div>
              <Dialog.Description className="sr-only">The job's checklist and each prepared change, with approve and confirm.</Dialog.Description>
              <div ref={bodyRef} className="min-h-0 flex-1 space-y-5 overflow-y-auto overscroll-contain px-6 pb-6">
                {(job.status === "running" || job.status === "queued") && (
                  <p className="flex items-center gap-2 rounded-[12px] bg-[var(--w-well)] px-4 py-3 text-[14px] text-[var(--w-ink-2)]">
                    <Loader2 className="size-4 shrink-0 animate-spin" aria-hidden />
                    <span>{job.progress || "Working on this draft..."}</span>
                  </p>
                )}
                {job.summary && <Rich text={job.summary} />}
                {job.checklist.length > 0 && (
                  <section className="well px-5 py-4">
                    <h3 className="t-sec">Check before you approve</h3>
                    <ul className="mt-3 space-y-2.5">{job.checklist.map((c, k) => <li key={k}><label className="grid cursor-pointer grid-cols-[22px_1fr] gap-3 text-[15px] leading-[23px]"><input type="checkbox" className="check" /><span><Rich text={c.text} className="!text-[15px] !leading-[23px]" /></span></label></li>)}</ul>
                  </section>
                )}
                {job.pieces.filter((pc) => pc.status === "prepared" || pc.status === "outdated").map((pc) => <Piece key={pc.n} job={job} piece={pc} onJob={onJob} onStep={() => {}} />)}
              </div>
              {pendingPieces.length > 0 && (
                <div data-testid="job-peek-footer" className="flex items-center justify-between gap-3 border-t border-[var(--w-line)] bg-[var(--w-canvas)] px-6 py-3.5">
                  <span className="text-[13.5px] font-medium text-[var(--w-ink-2)]">
                    <span className="num font-semibold text-[var(--w-green)]">{pendingPieces.length}</span> ready to approve
                  </span>
                  <div className="flex items-center gap-2">
                    <button type="button" onClick={onClose} className="btn btn-quiet btn-sm">Close</button>
                    <button type="button" onClick={triggerFooterApprove} className="btn btn-primary btn-sm">
                      <Check className="size-4" aria-hidden />
                      Approve
                    </button>
                  </div>
                </div>
              )}
            </>
          )}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

/* ---------- pinned from Assist: a saved view of the queues, and a workflow ---------- */
function AssistViewMod({ m }: { m: Mod }) {
  const items = useLoad((s) => (viewingAs() ? (Promise.resolve({ items: [] }) as ReturnType<typeof getAutopilotDrafts>) : getAutopilotDrafts(s)));
  const v = (m.view ?? {}) as { q?: string; sources?: string[]; ages?: string[] };
  const age = (iso: string | null | undefined) => { const hh = iso ? (Date.now() - new Date(iso).getTime()) / 36e5 : 1e9; return hh < 24 ? "Today" : hh < 168 ? "This week" : "Older"; };
  const rows = (items.data?.items ?? []).filter((i) => {
    if (isEmptyPreparedShell(i)) return false;
    const src = i.channel === "teams" ? "teams" : i.channel === "system" ? "system" : "mail";
    const text = `${itemTitle(i)} ${i.subject} ${i.summary ?? ""} ${i.sender}`.toLowerCase();
    return (!v.q || text.includes(String(v.q).toLowerCase())) && (!v.sources?.length || v.sources.includes(src)) && (!v.ages?.length || v.ages.includes(age(i.created_at)));
  });
  return (
    <div>
      <Head title={m.title || "Assist view"} tone="assist" icon={PhFlow}><More href="/assist?tab=tasks">Open in Assist</More></Head>
      {items.loading && <div className="space-y-2">{[0, 1, 2].map((k) => <div key={k} className="h-9 rounded-[10px] bg-[var(--w-well)]" />)}</div>}
      {!items.loading && rows.length === 0 && <p className="text-[14px] text-[var(--w-ink-2)]">Nothing in this view right now.</p>}
      <ul className="divide-y divide-[var(--w-line)]">
        {rows.slice(0, m.size === "s" ? 5 : 8).map((i) => (
          <li key={i.item_id}><Link href={`/assist?item=${encodeURIComponent(i.item_id)}`} className="row -mx-2 flex items-center gap-3 px-2 py-2"><Who name={i.sender} channel={i.channel === "teams" ? "teams" : i.channel === "system" ? "system" : "mail"} /><span className="min-w-0 flex-1"><span className="row-title">{cleanLeadingHandle(itemTitle(i)) || itemTitle(i)}</span><span className="row-sub">{formatPersonName(i.sender)}</span></span><span className="t-meta num shrink-0">{ago(i.created_at)}</span></Link></li>
        ))}
      </ul>
      {rows.length > 0 && <p className="mt-2 text-[13px] text-[var(--w-ink-3)]">{rows.length} in this view</p>}
    </div>
  );
}
function WorkflowMod({ m }: { m: Mod }) {
  const { tell } = useW();
  const wf = useLoad((s) => (viewingAs() ? (Promise.resolve({ status: "ok", reason: "", workflows: [], templates: [], routines: [] }) as ReturnType<typeof getAssistWorkflows>) : getAssistWorkflows(s)));
  const w = wf.data?.workflows?.find((x) => x.workflow_id === m.workflow) ?? null;
  const [busy, setBusy] = useState(false);
  // Auto is not offered (nothing runs without a confirm): a switch saved as auto reads as Confirm, like the builder
  const modeLabel = w ? (w.status === "paused" || w.autonomy_mode === "off" ? "Off" : "Confirm") : "";
  return (
    <div>
      <Head title={w?.name || m.title || "Custom switch"} tone="assist" icon={PhFlow}><More href="/assist?tab=switches">Manage switches</More></Head>
      {wf.loading && <div className="h-16 rounded-[10px] bg-[var(--w-well)]" />}
      {!wf.loading && !w && (
        <div className="space-y-2 text-[14px] text-[var(--w-ink-2)]">
          <p>No routine picked yet. Pick one of your routines with Add to Home, or make one in Assist.</p>
          <Link href="/assist?tab=workflows" className="more-link inline-block">Make a routine in Assist</Link>
        </div>
      )}
      {w && (
        <>
          <div className="flex flex-wrap items-center gap-2 text-[13px] text-[var(--w-ink-2)]">
            <span className="rounded-md border border-[var(--w-line)] bg-[var(--w-well)] px-2 py-0.5 text-[11.5px] font-medium text-[var(--w-ink)]">{modeLabel}</span>
            <span>{w.status === "active" ? (w.next_run_at ? `Next run ${at(w.next_run_at)}` : w.trigger_summary) : w.status === "paused" ? "Paused" : "Stopped"}</span>
          </div>
          <ul className="mt-2 divide-y divide-[var(--w-line)]">
            {(w.runs ?? []).slice(0, 3).map((r) => <li key={r.job_id} className="flex items-center justify-between gap-3 py-2 text-[14px]"><span className="row-title">{r.kind === "run_now" ? "Run by hand" : r.trigger_note || "Fired on its trigger"}</span><Link href={`/assist?job=${r.job_id}`} className="more-link shrink-0">{at(r.triggered_at)}</Link></li>)}
            {(w.runs ?? []).length === 0 && <li className="py-2 text-[14px] text-[var(--w-ink-3)]">No runs yet.</li>}
          </ul>
          <button type="button" className="btn btn-sm mt-3" disabled={busy} onClick={async () => { setBusy(true); try { await runAssistWorkflow(w.workflow_id); tell({ text: "Running now. Its work lands in Assist for you to approve; nothing is sent." }); wf.retry(); } catch { tell({ text: "It could not start just now." }); } finally { setBusy(false); } }}>Run now</button>
        </>
      )}
    </div>
  );
}

/* ---------- customize: the bar and the gallery ---------- */
/** Why the starting cards are these: the kinds of record the person worked on, with counts. */
function learnedWhy(fit: { basis: string; work?: { name: string; records: number }[]; window_days: number } | null): string | null {
  if (!fit || fit.basis !== "work" || !fit.work?.length) return null;
  const weeks = Math.round(fit.window_days / 7);
  return `Your starting cards come from the records you worked on in the last ${weeks} weeks: ${fit.work.map((w) => `${w.name} ${w.records}`).join(", ")}.`;
}
function EditBar({ lay, start, learned, onAdd, onDone }: { lay: LayoutApi; start: Preset; learned: string | null; onAdd: () => void; onDone: () => void }) {
  const glass = useGlass<HTMLDivElement>({ bezel: 14, depth: 28, blur: 8, dispersion: 0.12 });
  const bar = (
    <div ref={glass} className="edit-bar glass" role="toolbar" aria-label="Customize Home">
      <span className="pl-2 text-[15px] font-semibold" title={learned ?? undefined}>Customizing</span>
      <div className="flex items-center gap-2 text-[14px] text-[var(--w-ink-2)]">
        <span>Start from</span>
        <GlassSelect
          label="Start from"
          dropUp
          value={lay.l.preset}
          onChange={(v) => lay.usePreset(v as Preset)}
          options={PRESETS.map((p) => [p, `${PRESET_LABEL[p]}${!learned && p === start ? " (your role)" : ""}`] as const)}
        />
      </div>
      <button type="button" className="btn btn-sm" onClick={onAdd}><Plus className="size-4" />Add</button>
      <button type="button" className="btn btn-quiet btn-sm" onClick={lay.reset} title="Go back to your starting Home"><RotateCcw className="size-4" />Reset</button>
      <button type="button" className="btn btn-primary btn-sm" onClick={onDone}>Done</button>
    </div>
  );
  return typeof document !== "undefined" ? createPortal(<div data-dir="w">{bar}</div>, document.body) : bar;
}

const HOME_AI_IDEAS = [
  "Open PO value by supplier",
  "Overdue AR by customer",
  "Late POs by supplier",
  "Monthly revenue in USD",
] as const;

type HomeBuilderShape = "auto" | "bar" | "table" | "kpi" | "alert" | "switch";
const HOME_BUILDER_SHAPES: readonly { id: HomeBuilderShape; label: string }[] = [
  { id: "auto", label: "Auto" },
  { id: "bar", label: "Chart" },
  { id: "table", label: "Table" },
  { id: "kpi", label: "KPI" },
  { id: "alert", label: "Live Alert" },
  { id: "switch", label: "Custom AI Switch" },
];

function homeSizeFromLayout(layout?: CreateInsightLayout, fallback: Size = "m"): Size {
  if (!layout?.size) return fallback;
  return layout.size === "full" ? "xl" : layout.size;
}

function Gallery({
  open,
  onClose,
  lay,
  catalog,
  onStartCreate,
  onStartAlert,
}: {
  open: boolean;
  onClose: () => void;
  lay: LayoutApi;
  catalog: InsightInfo[];
  onStartCreate: (spec: { mode: "measure" | "custom"; prompt: string; chartKind?: CreateInsightChartChoice }) => void;
  onStartAlert: (seed: string) => void;
}) {
  const router = useRouter();
  const [q, setQ] = useState("");
  const [aiAsk, setAiAsk] = useState("");
  const [shape, setShape] = useState<HomeBuilderShape>("auto");
  const [tab, setTab] = useState<"metrics" | "workflows" | "basics">("metrics");
  const customSwitches = useLoad(
    (s) => (open && !viewingAs() ? getAssistWorkflows(s) : (Promise.resolve({ status: "ok", reason: "", workflows: [], templates: [], routines: [] }) as ReturnType<typeof getAssistWorkflows>)),
    [open],
  );
  const mySwitches = useMemo(() => (customSwitches.data?.workflows ?? []).filter((w) => w.status !== "stopped"), [customSwitches.data]);
  const { tell } = useW();
  const has = (t: ModType) => lay.l.mods.some((m) => m.type === t);
  const found = useMemo(() => { const w = q.trim().toLowerCase(); return (w ? catalog.filter((it) => `${it.title} ${(it as InsightInfo & { group?: string }).group ?? ""}`.toLowerCase().includes(w)) : catalog).slice(0, 60); }, [q, catalog]);
  const add = useCallback((m: Omit<Mod, "key">, what: string) => { lay.add(m); tell({ text: `${what} added to Home` }); }, [lay, tell]);
  const glass = useGlass<HTMLDivElement>({ bezel: 18, depth: 26, blur: 14 });
  const openBuilder = (prompt: string, mode: "measure" | "custom" = "custom", chosenShape: HomeBuilderShape = shape) => {
    if (chosenShape === "alert") {
      onStartAlert(prompt);
      return;
    }
    if (chosenShape === "switch") {
      onClose();
      router.push("/assist?tab=workflows");
      return;
    }
    onStartCreate({ mode, prompt, chartKind: chosenShape });
  };
  return (
    <Dialog.Root open={open} onOpenChange={(o) => !o && onClose()}>
      <Dialog.Portal>
        <Dialog.Overlay className="w-scrim fixed inset-0 z-50 bg-[var(--w-scrim)] backdrop-blur-[2px]" />
        <Dialog.Content ref={glass} data-dir="w" className="wn glass sheet fixed inset-y-3 right-3 z-50 flex w-[520px] max-w-[calc(100%-24px)] flex-col overflow-clip rounded-[var(--r-sheet)]">
          <div className="flex items-center justify-between px-6 pt-5 pb-3"><Dialog.Title className="t-page">Add to Home</Dialog.Title><Dialog.Close aria-label="Close" className="btn btn-quiet btn-sm !px-2"><X className="size-5" /></Dialog.Close></div>
          <Dialog.Description className="sr-only">Describe any custom metric, chart, table, or alert to build for Home, or pick from live metrics, workflows, and desk modules.</Dialog.Description>
          <div className="min-h-0 flex-1 space-y-5 overflow-y-auto px-6 pb-6">
            {/* Hero: Ask AI to build anything custom for Home */}
            <section className="card space-y-3 p-4">
              <div className="flex items-start gap-2.5">
                <Sparkles className="mt-0.5 size-4 shrink-0 text-[var(--w-accent)]" aria-hidden />
                <div className="min-w-0 flex-1">
                  <h3 className="text-[15px] font-semibold">Build anything for your Home</h3>
                  <p className="mt-0.5 text-[13px] leading-[18px] text-[var(--w-ink-2)]">Pick an output shape or type anything in plain English; it runs live on your real data.</p>
                </div>
              </div>
              <div className="flex flex-wrap items-center gap-1" role="group" aria-label="Preferred output shape" data-testid="home-builder-shapes">
                {HOME_BUILDER_SHAPES.map((opt) => {
                  const active = shape === opt.id;
                  return (
                    <button
                      key={opt.id}
                      type="button"
                      aria-pressed={active}
                      data-testid={`home-builder-shape-${opt.id}`}
                      onClick={() => setShape(opt.id)}
                      className={`h-7 rounded-md border px-2 text-[12px] font-medium transition-colors cursor-pointer ${
                        active
                          ? "border-[var(--w-accent)] bg-[var(--w-accent-tint)] text-[var(--w-accent)]"
                          : "border-[var(--w-line)] bg-[var(--w-canvas)] text-[var(--w-ink-2)] hover:border-[var(--w-line-2)] hover:text-[var(--w-ink)]"
                      }`}
                    >
                      {opt.label}
                    </button>
                  );
                })}
              </div>
              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  openBuilder(aiAsk.trim(), "custom", shape);
                }}
                className="flex items-center gap-2 rounded-[10px] border border-[var(--w-line)] bg-[var(--w-canvas)] p-1.5 pl-3"
              >
                <input
                  value={aiAsk}
                  onChange={(e) => setAiAsk(e.target.value)}
                  placeholder={
                    shape === "alert"
                      ? "e.g. Alert me when overdue AR crosses 50,000..."
                      : shape === "switch"
                        ? "e.g. Chase any PO more than 10 days late..."
                        : "e.g. Late POs by supplier, USD revenue, overdue AR..."
                  }
                  aria-label="Describe what to add to Home"
                  className="min-w-0 flex-1 bg-transparent text-[14px] outline-none placeholder:text-[var(--w-ink-3)]"
                />
                <button type="submit" className="btn btn-primary btn-sm shrink-0">
                  {shape === "alert" ? "Set alert" : shape === "switch" ? "Create switch" : "Create"}
                </button>
              </form>
              <div className="flex flex-wrap items-center gap-1.5">
                {HOME_AI_IDEAS.map((idea) => (
                  <button
                    key={idea}
                    type="button"
                    onClick={() => openBuilder(idea, "custom", shape === "alert" || shape === "switch" ? "auto" : shape)}
                    className="rounded-md border border-[var(--w-line)] bg-[var(--w-canvas)] px-2 py-1 text-[12px] text-[var(--w-ink-2)] transition-colors hover:border-[var(--w-line-2)] hover:text-[var(--w-ink)] cursor-pointer"
                  >
                    {idea}
                  </button>
                ))}
              </div>
            </section>

            {/* Tabbed catalog: Metrics & lists | Workflows & queues | Desk basics */}
            <SlideSeg
              small
              label="Catalog section"
              value={tab}
              onChange={setTab}
              options={[["metrics", `Metrics & lists (${catalog.length})`], ["workflows", "Workflows & queues"], ["basics", "Desk basics"]] as const}
            />

            {tab === "metrics" && (
              <section className="space-y-3">
                <label className="flex h-10 items-center gap-2 rounded-[10px] bg-[var(--w-canvas)] px-3 shadow-[var(--w-shadow-1)]"><Search className="size-4 text-[var(--w-ink-3)]" /><span className="sr-only">Find a metric</span><input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Filter 76+ metrics, charts, and lists..." className="min-w-0 flex-1 bg-transparent text-[14px] outline-none" /></label>
                <ul className="card overflow-hidden">
                  {found.map((it, i) => (
                    <li key={it.id} className={`flex items-center gap-3 px-4 py-2.5 ${i ? "border-t border-[var(--w-line)]" : ""}`}>
                      <span className="min-w-0 flex-1"><span className="line-clamp-2 block text-[14px] leading-5 font-medium">{short(it.title)}</span><span className="block text-[12.5px] text-[var(--w-ink-3)]">{short((it as InsightInfo & { group?: string }).group ?? "Metrics")}</span></span>
                      <button type="button" className="btn btn-quiet btn-sm shrink-0 !px-2" aria-label={`Set an alert on ${short(it.title)}`} title="Set an alert" onClick={() => onStartAlert(it.title)}><Bell className="size-4" /></button>
                      {/^measure_/.test(it.id) ? <button type="button" className="btn btn-sm shrink-0" onClick={() => add({ type: "kpi", size: "s", insight: it.id }, short(it.title))}>Add tile</button> : <button type="button" className="btn btn-sm shrink-0" onClick={() => add({ type: "insight", size: "m", insight: it.id }, short(it.title).replace(/:.*$/, ""))}>Add list</button>}
                    </li>
                  ))}
                  {found.length === 0 && (
                    <li className="flex items-center justify-between gap-3 px-4 py-3 text-[14px] text-[var(--w-ink-2)]">
                      <span>{catalog.length ? "Not in the standard catalog yet." : "Reading your metrics..."}</span>
                      {q.trim() && (
                        <button type="button" className="btn btn-primary btn-sm shrink-0" onClick={() => openBuilder(q.trim(), "custom")}>Build with AI</button>
                      )}
                    </li>
                  )}
                </ul>
              </section>
            )}

            {tab === "workflows" && (
              <section className="space-y-4">
                <div>
                  <div className="flex items-center justify-between gap-2">
                    <h3 className="t-sec">Your routines</h3>
                    <Link href="/assist?tab=workflows" onClick={onClose} className="btn btn-primary btn-sm">
                      <Sparkles className="size-3.5" aria-hidden />
                      Make a routine
                    </Link>
                  </div>
                  <p className="mt-1 text-[13px] text-[var(--w-ink-2)]">Put one of your Assist routines on Home to see when it runs and what it did.</p>
                  {mySwitches.length > 0 ? (
                    <ul className="card mt-2.5 overflow-hidden">
                      {mySwitches.map((sw, i) => (
                        <li key={sw.workflow_id} className={`flex items-center gap-3 px-4 py-2.5 ${i ? "border-t border-[var(--w-line)]" : ""}`}>
                          <span className="min-w-0 flex-1">
                            <span className="block truncate text-[14px] font-medium">{sw.name}</span>
                            <span className="block truncate text-[12.5px] text-[var(--w-ink-3)]">{sw.trigger_summary}</span>
                          </span>
                          <button
                            type="button"
                            className="btn btn-sm shrink-0"
                            onClick={() => add({ type: "workflow", size: "m", workflow: sw.workflow_id, title: sw.name }, sw.name)}
                          >
                            Pin to Home
                          </button>
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="mt-2 text-[13px] text-[var(--w-ink-3)]">No custom switches yet. Create one from plain English in Assist.</p>
                  )}
                </div>
                <div>
                  <h3 className="t-sec">Focused queues</h3>
                  <p className="mt-0.5 text-[13px] text-[var(--w-ink-2)]">Pin any single queue directly onto Home so you can work it in place.</p>
                  <div className="mt-2.5 flex flex-wrap gap-2">
                    {SECTIONS.map((sec) => <button key={sec} type="button" className="btn btn-sm" onClick={() => add({ type: "needs", size: "m", sections: [sec] }, SECTION_LABEL[sec])}><Plus className="size-4" />{SECTION_LABEL[sec]}</button>)}
                  </div>
                </div>
                <div>
                  <h3 className="t-sec">Assist &amp; live workflows</h3>
                  <p className="mt-0.5 text-[13px] text-[var(--w-ink-2)]">Pin a live filtered inbox or open the full Workflow Studio.</p>
                  <div className="mt-2.5 flex flex-wrap gap-2">
                    <button type="button" className="btn btn-sm" onClick={() => add({ type: "assist-view", size: "m", title: "Assist inbox" }, "Assist inbox")}><InboxIcon className="size-4" />Assist view</button>
                    <Link href="/assist?tab=workflows" onClick={onClose} className="btn btn-quiet btn-sm">Open Workflow Studio</Link>
                  </div>
                </div>
              </section>
            )}

            {tab === "basics" && (
              <section>
                <div className="grid grid-cols-2 gap-2.5">
                  {MODULES.map((d) => {
                    const already = has(d.type);
                    return (
                      <div key={d.type} className="card flex flex-col justify-between gap-3 p-3.5">
                        <div>
                          <div className="flex items-center justify-between gap-2">
                            <span className="text-[14px] font-semibold">{d.title}</span>
                            {already && <span className="text-[11px] font-medium text-[var(--w-green)]">On Home</span>}
                          </div>
                          <p className="mt-1 text-[12.5px] leading-[17px] text-[var(--w-ink-2)]">{d.about}</p>
                        </div>
                        <button type="button" className="btn btn-sm self-start" onClick={() => add({ type: d.type, size: d.size, ...(d.type === "needs" ? { sections: NEEDS_ORDER[lay.l.preset] } : {}) }, d.title)}>{already ? "Add another" : "Add"}</button>
                      </div>
                    );
                  })}
                </div>
              </section>
            )}
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

/* ---------- one item, opened ---------- */
/** The few facts that matter for an item, in a fixed order, instead of burying everything
 *  behind a collapsed "All fields" toggle: covers Batch, Customer, Orders/Invoices, Mail/Teams,
 *  and falls back to the top clean fields so key context is always visible inline by default. */
function curatedFacts(item: HomeNeedItem, all: [string, string][]): [string, string][] {
  const title = item.title.trim().toLowerCase();
  const isBodyField = (k: string) => /^(?:body|body preview|message|text|content|html|excerpt|snippet)$/i.test(k.trim());
  const cleanAll = all.filter(([k, v]) => !isBodyField(k) && v.trim() && v.trim().toLowerCase() !== title);
  const pick = (re: RegExp, not?: RegExp) =>
    cleanAll.find(([k]) => re.test(k) && !(not && not.test(k)))?.[1];
  const day = (v?: string) => {
    if (!v) return v;
    const d = new Date(v);
    return /^\d{4}-\d{2}-\d{2}/.test(v) && !Number.isNaN(d.getTime())
      ? d.toLocaleDateString("en-CA", { month: "short", day: "numeric", year: "numeric" })
      : v;
  };
  const qty = (v?: string) => {
    if (!v) return v;
    const n = Number(v.replace(/,/g, ""));
    return Number.isFinite(n) ? n.toLocaleString("en-US", { maximumFractionDigits: 2 }) : v;
  };
  const out: [string, string][] = [];
  const seenLabels = new Set<string>();
  const add = (label: string, val: string | undefined | null) => {
    const v = (val ?? "").trim();
    if (!v || v.toLowerCase() === title) return;
    const key = label.toLowerCase();
    if (seenLabels.has(key)) return;
    seenLabels.add(key);
    out.push([label, v]);
  };

  if (item.object_type === "Batch") {
    const product = pick(/product|description|item name|article/i, /code|id$/i);
    const code = pick(/item (code|no|number)|sku|product code/i);
    if (product) add("Product", code && !product.includes(code) ? `${product} (${code})` : product);
    else if (code) add("Item", code);
    const status = pick(/^(status|state)$|batch status/i);
    const made = pick(/realiz/i, /qty|quantity/i) ?? pick(/manufactur|produced on|made/i, /qty|quantity/i);
    const since = made ?? item.basis_at ?? undefined;
    const days = since ? Math.max(0, Math.floor((Date.now() - new Date(since).getTime()) / 86400000)) : null;
    add("Hold", days !== null && Number.isFinite(days) ? `On hold ${days} ${days === 1 ? "day" : "days"}, since ${day(since)}` : "On hold");
    if (status && !/hold/i.test(status)) add("Status", status);
    const actual = pick(/(actual|produced|realized) (qty|quantity)/i);
    const planned = pick(/planned (qty|quantity)/i);
    if (actual || planned) add("Made / planned", `${qty(actual) ?? "not recorded"} of ${qty(planned) ?? "not planned"}`);
    if (made) add("Made on", day(made));
    const tested = pick(/tested/i);
    if (tested) add("Tested on", day(tested));
    const orders = pick(/oe ?list|customer order|order list|work ?order/i, /date|qty|quantity/i);
    if (orders) add("Orders waiting", [...new Set(orders.split(/[\r\n,]+/).map((x) => x.trim()).filter(Boolean))].join(", "));
  } else if (item.object_type === "Customer") {
    const dropMatch = /(?:orders?\s+down\s+\d+%[^.;]*|down\s+\d+%[^.;]*)/i.exec(item.line ?? "");
    if (dropMatch) add("90-day trend", cleanNeedCopy(dropMatch[0], item.title));
    add("Balance due", pick(/balance due|open balance|balance/i, /currency/i));
    add("Overdue AR", pick(/overdue|past due|ar overdue/i, /currency/i));
    add("Credit limit", pick(/credit limit/i, /currency/i));
    add("Last order", day(pick(/last order|order date|latest order/i)));
    add("Payment terms", pick(/payment terms|terms/i));
    add("Status", pick(/^(?:status|blocked|bc blocked)$/i));
    add("Contact", pick(/email|bc email|contact|phone/i));
    add("ERP code", pick(/erp code|customer (?:code|no|number)|^code$/i));
  } else if (item.source === "mail" || item.source === "teams" || item.object_type === "Email" || item.object_type === "Message") {
    const from = pick(/^(?:from|sender|author)$/i) ?? (item.person ? formatPersonName(item.person) : undefined);
    add("From", from ? cleanSenderName(from) || from : undefined);
    add("Subject", pick(/^subject$/i));
    add("Channel", pick(/channel|chat topic|chat name|team name/i));
    add("To", pick(/^(?:to|to addresses|recipients?)$/i));
    add("Date", day(pick(/sent at|received at|created at|date/i) ?? item.basis_at ?? undefined));
  } else {
    // Orders, Suppliers, Invoices, Products, and general records
    add("Status", pick(/^(?:status|state|blocked)$/i));
    add("Supplier", pick(/supplier|vendor name|buy from vendor/i, /code|number|id$/i));
    add("Customer", pick(/customer name|sell to customer/i, /code|number|id$/i));
    add("Total", pick(/total|amount|balance/i, /currency|qty|quantity/i));
    add("Order date", day(pick(/order date|document date|posting date/i)));
    add("Due / needed by", day(pick(/due date|needed by|expected receipt|promised|requested receipt/i)));
    add("Currency", pick(/^currency(?: code)?$/i));
    add("Reference", pick(/reference|po number|order number|erp code/i));
  }

  // Fallback: guarantee key fields surface inline rather than hiding everything under "All fields"
  if (out.length < 4) {
    for (const [k, v] of cleanAll) {
      if (out.length >= 6) break;
      if (seenLabels.has(k.toLowerCase())) continue;
      if (out.some(([, ev]) => ev.toLowerCase() === v.trim().toLowerCase())) continue;
      add(k, v);
    }
  }

  return out;
}
const RECORD_SHEET_TYPES = new Set([
  "Batch", "PurchaseOrder", "SalesOrder", "Customer", "Supplier", "Product",
  "SalesInvoice", "SupplierInvoice", "PurchaseInvoice", "Shipment", "Receipt",
  "Item", "FgItem", "Lot", "Chain", "AssemblyOrder",
]);

function parseNeedObjectRef(item: HomeNeedItem): { type: string | null; id: string | null; sourceHandle: string | null; appHref: string | null } {
  const rawHref = safeHref(item.href) ?? null;
  let sourceHandle: string | null = null;
  let type: string | null = item.object_type ?? null;
  let id: string | null = item.object_id ?? null;

  const tryExtractFromHref = (href: string | null) => {
    if (!href) return;
    try {
      const u = new URL(href, "http://x");
      const h = u.searchParams.get("h");
      if (h && !sourceHandle) sourceHandle = h;
      const m = /^\/object\/([^/?#]+)\/([^/?#]+)/.exec(u.pathname);
      if (m) {
        const t = decodeURIComponent(m[1]);
        const oid = decodeURIComponent(m[2]);
        if (!type) type = t;
        if (!id) id = oid;
      }
    } catch { /* ignore malformed href */ }
  };

  tryExtractFromHref(rawHref);
  for (const lk of item.links ?? []) {
    tryExtractFromHref(safeHref(lk.href) ?? null);
  }
  if (!type && id && id.includes(":") && !id.includes("://")) {
    type = id.split(":", 1)[0] || null;
  }
  const appHref =
    rawHref ||
    (type && id ? `/object/${encodeURIComponent(type)}/${encodeURIComponent(id)}` : null) ||
    (item.matter_id ? `/assist?item=${encodeURIComponent(item.matter_id)}` : null);
  return { type, id, sourceHandle, appHref };
}

/**
 * Renders the prepared Assist content + ONE unified bottom action bar using `useItem`,
 * so `Mark done` / `Tomorrow` / `Not mine` or `Approve and send` are NEVER duplicated
 * between a middle card and a bottom footer.
 */
function PreparedNeedLayout({
  prepared,
  item,
  assistItemHref,
  readOnly,
  onClose,
  onGone,
  bodyBefore,
  bodyAfter,
}: {
  prepared: PreparedItem;
  item: HomeNeedItem;
  assistItemHref: string;
  readOnly: boolean;
  onClose: () => void;
  onGone: (id: string, what: string) => void;
  bodyBefore: React.ReactNode;
  bodyAfter: React.ReactNode;
}) {
  const r = useItem(prepared, () => {}, onGone);
  const readOnlyTip = readOnly ? "Read-only while viewing as someone else" : undefined;
  const isMail = item.source === "mail" || item.object_type === "Email";
  const isTeams = item.source === "teams";

  return (
    <>
      <div className="min-h-0 flex-1 space-y-4 overflow-y-auto overscroll-contain px-6 pb-6">
        {bodyBefore}
        <section className="space-y-3 rounded-[14px] border border-[var(--w-line)] bg-[var(--w-canvas)] p-4" data-testid="need-prepared-assist">
          <div className="flex items-center justify-between gap-2">
            <span className="flex items-center gap-2 text-[14px] font-semibold">
              {isTeams ? (
                <MessageSquareText className="size-4 text-[var(--w-accent)]" aria-hidden />
              ) : (
                <Mail className="size-4 text-[var(--w-accent)]" aria-hidden />
              )}
              Prepared in Assist
            </span>
            <Link href={assistItemHref} onClick={onClose} className="more-link inline-flex items-center gap-1 text-[13px]">
              Open in Assist
              <ArrowUpRight className="size-3.5" aria-hidden />
            </Link>
          </div>
          {(prepared.message || prepared.summary) && (
            <div className="well px-4 py-3">
              <p className="t-meta mb-1">{messageHeading(prepared)}</p>
              <CleanMessageBody
                text={prepared.message || prepared.summary || ""}
                isEmail={isMail}
                isTeams={isTeams}
              />
            </div>
          )}
          {prepared.facts?.length > 0 && (
            <ul className="space-y-1.5 text-[14px] text-[var(--w-ink-2)]">
              {prepared.facts.map((f, idx) => (
                <li key={idx} className="flex gap-2">
                  <span className="text-[var(--w-ink-3)]">•</span>
                  <span className="min-w-0 flex-1 break-words"><Inline text={cleanNeedCopy(f, item.title)} /></span>
                </li>
              ))}
            </ul>
          )}
          {r.isReply && (
            <div className="card overflow-clip">
              <p className="flex flex-wrap items-center gap-2 px-4 pt-3.5 text-[14px]">
                <span className="text-[var(--w-ink-3)]">Reply to</span>
                {(prepared.to.length ? prepared.to : [prepared.sender]).filter(Boolean).map((a) => (
                  <span key={a} className="inline-flex items-center gap-1.5 font-medium">
                    <Avatar name={cleanSenderName(a) || a} size={20} />
                    {cleanSenderName(a) || a}
                  </span>
                ))}
              </p>
              {(prepared.options ?? []).length > 0 && (
                <div className="space-y-1.5 px-4 pt-2.5">
                  {(prepared.options ?? []).length > 1 && <p className="t-meta">Swap option</p>}
                  <div role="radiogroup" aria-label="Choose a reply" className="seg">
                    {(prepared.options ?? []).map((o) => (
                      <button
                        key={o.label}
                        type="button"
                        role="radio"
                        aria-checked={r.text === o.reply}
                        aria-selected={r.text === o.reply}
                        onClick={() => r.edit(o.reply)}
                      >
                        {o.label}
                      </button>
                    ))}
                  </div>
                </div>
              )}
              <label htmlFor={`wr-need-${prepared.item_id}`} className="sr-only">Reply</label>
              <textarea
                id={`wr-need-${prepared.item_id}`}
                name="reply"
                value={r.text}
                onChange={(e) => r.edit(e.target.value)}
                rows={5}
                placeholder={prepared.plan_status === "stale" ? "Writing the reply from everything they shared. It shows here when it is ready." : "Write the reply..."}
                className="t-read block w-full resize-y bg-transparent px-4 py-3 outline-none placeholder:text-[var(--w-ink-3)]"
              />
            </div>
          )}
          {r.error && (
            <p role="alert" className="rounded-[10px] bg-[var(--w-red-tint)] px-3 py-2 text-[14px] font-medium text-[var(--w-red)]">
              {r.error}
            </p>
          )}
        </section>
        {bodyAfter}
      </div>
      <div
        className="flex shrink-0 items-center justify-between gap-2 border-t border-[var(--w-line)] bg-[var(--w-canvas)] px-6 py-3.5 max-sm:flex-wrap"
        data-testid="need-sheet-footer"
      >
        {r.isReply ? (
          <>
            <button
              type="button"
              className="btn btn-primary min-w-0 shrink"
              disabled={readOnly || !r.text.trim() || !!r.busy}
              title={readOnlyTip}
              onClick={r.send}
            >
              <Send className="size-4 shrink-0" />
              <span className="truncate">{r.busy ? "Working..." : r.token ? "Confirm and send" : "Approve and send"}</span>
            </button>
            <span className="flex shrink-0 items-center gap-1.5">
              <button type="button" className="btn btn-quiet-line" disabled={readOnly || !!r.busy} title={readOnlyTip} onClick={r.later}>
                <Clock3 className="size-4" />
                Tomorrow
              </button>
              <button type="button" className="btn btn-quiet" disabled={readOnly || !!r.busy} title={readOnlyTip} onClick={r.drop}>
                Not needed
              </button>
            </span>
          </>
        ) : (
          <>
            <button
              type="button"
              className="btn btn-primary min-w-0 shrink"
              disabled={readOnly || !!r.busy}
              title={readOnlyTip}
              onClick={r.done}
            >
              <Check className="size-4 shrink-0" />
              <span className="truncate">{r.busy ? "Working..." : "Mark done"}</span>
            </button>
            <span className="flex shrink-0 items-center gap-1.5">
              <button type="button" className="btn btn-quiet-line" disabled={readOnly || !!r.busy} title={readOnlyTip} onClick={r.later}>
                <Clock3 className="size-4" />
                Tomorrow
              </button>
              <button type="button" className="btn btn-quiet" disabled={readOnly || !!r.busy} title={readOnlyTip} onClick={r.drop}>
                Not mine
              </button>
            </span>
          </>
        )}
      </div>
    </>
  );
}

function NeedSheet({
  item,
  onClose,
  act,
  openRecord,
  h,
  readOnly = false,
}: {
  item: HomeNeedItem | null;
  onClose: () => void;
  act: ReturnType<typeof useNeedActions>;
  openRecord: (h: string, page?: string | null) => void;
  h: HomeData;
  readOnly?: boolean;
}) {
  const router = useRouter();
  const { tell } = useW();
  const [finding, setFinding] = useState(false);
  const [copiedDraft, setCopiedDraft] = useState(false);
  const [liveJobId, setLiveJobId] = useState<string | null>(null);
  const [fallbackJob, setFallbackJob] = useState<AssistJob | null>(null);
  const [preparedMatch, setPreparedMatch] = useState<PreparedItem | null>(null);
  const [fullMessage, setFullMessage] = useState<string | null>(null);
  const [resolvedHandle, setResolvedHandle] = useState<string | null>(null);
  const [threadPreview, setThreadPreview] = useState(false);
  const glass = useGlass<HTMLDivElement>({ bezel: 18, depth: 26, blur: 14 });

  const ref = useMemo(() => (item ? parseNeedObjectRef(item) : null), [item]);
  const liveJob = useMemo(() => {
    if (!liveJobId) return null;
    return h.jobs.data?.jobs?.find((j) => j.job_id === liveJobId) ?? fallbackJob;
  }, [liveJobId, h.jobs.data, fallbackJob]);

  const p = item ? present(item) : null;
  const { suspended } = useHostDrawer(Boolean(item), p?.title ?? "Item", onClose);

  // Reset per-item local state when switching items
  useEffect(() => {
    setLiveJobId(null);
    setFallbackJob(null);
    setPreparedMatch(null);
    setFullMessage(null);
    setResolvedHandle(null);
    setThreadPreview(false);
    setCopiedDraft(false);
  }, [item?.id]);

  // Poll live Assist job inside NeedSheet while it is running so the user sees what Assist did immediately
  useEffect(() => {
    if (!liveJob || (liveJob.status !== "queued" && liveJob.status !== "running")) return;
    const ctl = new AbortController();
    const t = setInterval(() => {
      if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
      getAssistJobs(ctl.signal, true).then((d) => {
        if (ctl.signal.aborted) return;
        h.jobs.set(d);
        const found = d.jobs.find((j) => j.job_id === liveJob.job_id);
        if (found) setFallbackJob(found);
      }, () => {});
    }, 3000);
    return () => {
      clearInterval(t);
      ctl.abort();
    };
  }, [liveJob?.job_id, liveJob?.status]); // eslint-disable-line react-hooks/exhaustive-deps

  // Look up matching PreparedItem in Assist drafts (gives full uncut email + editable approve/send!)
  useEffect(() => {
    if (!item || viewingAs()) return;
    if (!item.matter_id && !item.draft_ready && item.source !== "mail" && item.source !== "teams") return;
    const c = new AbortController();
    getAutopilotDrafts(c.signal)
      .then((res) => {
        if (c.signal.aborted) return;
        const rows = res.items ?? [];
        const match =
          (item.matter_id ? rows.find((x) => x.item_id === item.matter_id) : null) ??
          rows.find((x) => item.id === `matter:${x.item_id}`) ??
          null;
        if (match) setPreparedMatch(match);
        // a draft the server withheld as stale (written without what the sender shared first) is
        // written again now that the item is opened, then read again; the old draft is never shown
        if (match?.plan_status === "stale") {
          requestDraft(match.item_id)
            .then(() => { invalidateAssistCaches(); return getAutopilotDrafts(c.signal, true); })
            .then((again) => {
              if (c.signal.aborted) return;
              const fresh = (again.items ?? []).find((x) => x.item_id === match.item_id);
              if (fresh) setPreparedMatch(fresh);
            })
            .catch((e) => {
              if (c.signal.aborted) return;
              // the server says why no reply was written; the box goes back to the person's own
              setPreparedMatch({ ...match, plan_status: null, note: plainError(e) });
            });
        }
      })
      .catch(() => {});
    return () => c.abort();
  }, [item?.id, item?.matter_id, item?.draft_ready, item?.source]);

  const isCommsItem = Boolean(
    item && (item.source === "mail" || item.source === "teams" || item.object_type === "Email" || item.object_type === "Message"),
  );
  const previewHandle = resolvedHandle || ref?.sourceHandle || null;

  const record = async (i: HomeNeedItem) => {
    // For Mail / Teams items, open the actual thread preview cleanly inline inside this drawer (with ← Back)!
    if (isCommsItem && (previewHandle || uncutMessage)) {
      setThreadPreview(true);
      return;
    }
    const info = parseNeedObjectRef(i);
    if (info.sourceHandle) {
      // Do NOT close NeedSheet — RecordSheet claims the slot and shows ← Back to return here!
      openRecord(info.sourceHandle, info.appHref);
      return;
    }
    if (info.id && info.type && RECORD_SHEET_TYPES.has(info.type)) {
      openRecord(info.id, info.appHref);
      return;
    }
    if (info.appHref) {
      onClose();
      router.push(info.appHref);
      return;
    }
    setFinding(true);
    try {
      const r = await suggest(i.title, undefined, 3);
      const hit = r.suggestions.find((s) => s.match === "exact") ?? r.suggestions[0];
      if (hit) {
        openRecord(hit.object_id, hit.open_url);
      } else {
        tell({ text: "No linked record found for this item. Try Open in Ask." });
      }
    } catch {
      tell({ text: "Could not open the record right now." });
    } finally {
      setFinding(false);
    }
  };

  // Read record facts + uncut email/message body from either getSource (capture handles) or getObjectCore (Email/Batch/PO/etc.)
  const [facts, setFacts] = useState<[string, string][] | null>(null);
  useEffect(() => {
    setFacts(null);
    if (!item) return;
    const c = new AbortController();
    (async () => {
      const info = parseNeedObjectRef(item);
      if (info.sourceHandle) {
        setResolvedHandle(info.sourceHandle);
        try {
          const v = await getSource(info.sourceHandle, 0, c.signal);
          if (!c.signal.aborted) {
            const fields = readableFields(v).map(([k, v2]) => [String(k), String(v2)] as [string, string]);
            setFacts(fields);
            if (v.text && v.text.trim().length > (item.quote?.length ?? 0)) {
              setFullMessage(v.text.trim());
            } else {
              const bodyField = fields.find(([k]) => /^(body|message|text|content|body preview)$/i.test(k.trim()));
              if (bodyField && bodyField[1].trim().length > (item.quote?.length ?? 0)) {
                setFullMessage(bodyField[1].trim());
              }
            }
          }
          return;
        } catch { /* fall through */ }
      }
      if (info.type && info.id) {
        try {
          const obj = await getObjectCore(info.type, info.id, c.signal);
          if (!c.signal.aborted) {
            const fields: [string, string][] = [];
            const seenLabels = new Set<string>();
            const pushField = (rawKey: string, rawVal: string) => {
              const v = rawVal.trim();
              if (!v || isInternalField(rawKey) || isUnsetDate(v)) return;
              if (/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(v.replace(/^\{|\}$/g, ""))) return;
              if (/^c[a-z0-9]{20,}$/.test(v) || /^[\[{][\s\S]*[\]}]$/.test(v)) return;
              const label = fieldLabel(rawKey);
              const val = fieldValue(rawKey, v);
              if (!label || !val) return;
              const dedupeKey = `${label.toLowerCase()}::${val.toLowerCase()}`;
              if (seenLabels.has(dedupeKey)) return;
              seenLabels.add(dedupeKey);
              fields.push([label, val]);
            };
            let firstHandle: string | null = null;
            for (const f of obj.facts ?? []) {
              const colon = f.text.indexOf(":");
              if (colon > 0 && colon < 48) {
                pushField(f.text.slice(0, colon).trim(), f.text.slice(colon + 1).trim());
              } else if (f.text.trim()) {
                pushField("Fact", f.text.trim());
              }
              for (const s of f.sources ?? []) {
                if (!firstHandle && s.handle) firstHandle = s.handle;
                if (s.quote && s.quote.trim().length > (item.quote?.length ?? 0)) {
                  setFullMessage(s.quote.trim());
                }
                for (const [fk, fv] of Object.entries(s.fields ?? {})) {
                  if (fv && String(fv).trim()) {
                    if (/^(body|message|text|content|body preview|excerpt)$/i.test(fk.trim()) && String(fv).trim().length > (item.quote?.length ?? 0)) {
                      setFullMessage(String(fv).trim());
                    }
                    pushField(fk, String(fv));
                  }
                }
              }
            }
            if (firstHandle && !c.signal.aborted) {
              setResolvedHandle(firstHandle);
              try {
                const v = await getSource(firstHandle, 0, c.signal);
                if (!c.signal.aborted) {
                  const srcFields = readableFields(v).map(([k, v2]) => [String(k), String(v2)] as [string, string]);
                  if (v.text && v.text.trim().length > (item.quote?.length ?? 0)) {
                    setFullMessage(v.text.trim());
                  } else {
                    const bodyField = srcFields.find(([k]) => /^(body|message|text|content|body preview)$/i.test(k.trim()));
                    if (bodyField && bodyField[1].trim().length > (item.quote?.length ?? 0)) {
                      setFullMessage(bodyField[1].trim());
                    }
                  }
                  setFacts(srcFields.length > 0 ? srcFields : fields);
                  return;
                }
              } catch { /* keep object facts */ }
            }
            setFacts(fields);
          }
          return;
        } catch { /* fall through */ }
      }
      // Fallback suggest only for non-conversation records
      if (item.source !== "mail" && item.source !== "teams") {
        try {
          const r = await suggest(item.title, c.signal, 3);
          const hd = (r.suggestions.find((x) => x.match === "exact") ?? r.suggestions[0])?.object_id ?? null;
          if (hd && !c.signal.aborted) {
            setResolvedHandle(hd);
            const v = await getSource(hd, 0, c.signal);
            if (!c.signal.aborted) {
              setFacts(readableFields(v).map(([k, v2]) => [String(k), String(v2)]));
              return;
            }
          }
        } catch { /* fall through */ }
      }
      if (!c.signal.aborted) setFacts([]);
    })();
    return () => c.abort();
  }, [item]);

  const uncutMessage = useMemo(() => {
    const candidates = [fullMessage, preparedMatch?.message, item?.quote]
      .map((s) => (s ? cleanNeedCopy(s, item?.title) : ""))
      .filter(Boolean)
      .sort((a, b) => b.length - a.length);
    return candidates[0] ?? null;
  }, [fullMessage, preparedMatch?.message, item?.quote, item?.title]);

  const draftText = (preparedMatch?.body || item?.body || "").trim();
  const assistItemHref = preparedMatch?.item_id
    ? `/assist?item=${encodeURIComponent(preparedMatch.item_id)}`
    : item?.matter_id
      ? `/assist?item=${encodeURIComponent(item.matter_id)}`
      : "/assist";
  const hasOpenInAssistAbove = Boolean(preparedMatch || draftText);

  const openInAsk = () => {
    if (!item || !p) return;
    const summaryParts = [
      lineOf(item),
      uncutMessage && uncutMessage !== lineOf(item) ? uncutMessage : "",
      item.ask ? `Ask: ${item.ask}` : "",
      ...(item.facts ?? []).slice(0, 10).map((f) => `- ${f}`),
    ].filter(Boolean);
    const liveDraft = liveJob?.pieces?.find((pc) => pc.reply)?.reply || draftText || undefined;
    portToAsk(
      assistItemPortPayload(
        {
          id: item.matter_id || item.id,
          title: p.title,
          kind: item.source_label || item.kind,
          status: item.action_label || item.state,
          when: item.basis_at ? at(item.basis_at) : undefined,
          who: item.person ? formatPersonName(item.person) : undefined,
          summary: summaryParts.join("\n\n"),
          draft: liveDraft,
        },
        {
          isJob: false,
          backHref: "/",
          objectId: ref?.id ?? undefined,
        },
      ),
    );
  };

  const handleAssist = async () => {
    if (!item) return;
    const started = await act.hand(item);
    if (started) {
      setLiveJobId(started.job_id);
      setFallbackJob(started);
    }
  };

  const openActionLabel = isCommsItem
    ? previewHandle || uncutMessage
      ? "Preview thread"
      : item?.source === "teams"
        ? "Open Teams"
        : "Open email"
    : ref?.appHref?.startsWith("/assist")
      ? "Open in Assist"
      : "Open the record";

  const dedupedLinks = useMemo(() => {
    const raw = item?.links ?? [];
    const seen = new Set<string>();
    const out: { label: string; href: string; external: boolean }[] = [];
    for (const lk of raw) {
      const dest = safeHref(lk.href);
      if (!dest || seen.has(dest)) continue;
      if (ref?.appHref && dest === ref.appHref) continue;
      if (hasOpenInAssistAbove && dest === assistItemHref) continue;
      seen.add(dest);
      const external = /^https?:\/\//i.test(dest);
      out.push({ label: external ? externalOpenLabel(dest, lk.label) : lk.label, href: dest, external });
    }
    return out;
  }, [item?.links, ref?.appHref, hasOpenInAssistAbove, assistItemHref]);

  const needExternalAction = useMemo(() => {
    if (!item) return null;
    const extMc = dedupedLinks.find((l) => l.external && l.href.toLowerCase().includes("mc.plxcustomer.io"));
    if (extMc) return { label: extMc.label, href: extMc.href };
    const blob = `${item.title ?? ""} ${item.line ?? ""} ${item.ask ?? ""}`;
    const taskMatch = /\b(TASK-\d{2,7})\b/i.exec(blob);
    if (item.source === "mc" || taskMatch) {
      return {
        label: "Open in Mission Control",
        href: taskMatch ? `${MC_TASKS}${taskMatch[1].toUpperCase()}` : MC_TASKS.replace(/\/+$/, ""),
      };
    }
    return null;
  }, [item, dedupedLinks]);
  const curated = useMemo(() => (item && facts ? curatedFacts(item, facts) : []), [item, facts]);
  const extraFacts = useMemo(() => {
    if (!facts) return [];
    const shownKeys = new Set(curated.map(([k]) => k.toLowerCase()));
    const shownVals = new Set(curated.map(([, v]) => v.toLowerCase()));
    return facts.filter(([k, v]) => {
      if (/^(?:body|body preview|message|text|content|html|excerpt|snippet)$/i.test(k.trim())) return false;
      if (shownKeys.has(k.toLowerCase())) return false;
      if (shownVals.has(v.trim().toLowerCase())) return false;
      return true;
    });
  }, [facts, curated]);

  const factsCard = item ? (
    <div className="card overflow-hidden" data-testid="need-facts">
      <div
        role="button"
        tabIndex={0}
        onClick={() => void record(item)}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            void record(item);
          }
        }}
        data-testid="need-record-card-header"
        className="flex cursor-pointer items-center justify-between gap-3 px-4 py-3 transition-colors hover:bg-[var(--w-hover)]"
      >
        <span className="min-w-0">
          <span className="block text-[15px] font-semibold">
            {item.object_type ? typeLabel(item.object_type) : item.source_label} record
          </span>
          <span className="t-meta">Noticed {at(item.basis_at)}</span>
        </span>
        {!(hasOpenInAssistAbove && openActionLabel === "Open in Assist") && (
          <span className="inline-flex shrink-0 items-center gap-1 text-[13px] font-medium text-[var(--w-accent)]">
            {finding ? "Finding..." : openActionLabel}
            <ChevronRight className="size-4" aria-hidden />
          </span>
        )}
      </div>
      {facts === null ? (
        <div className="space-y-1.5 border-t border-[var(--w-line)] px-4 py-3">
          {[0, 1, 2].map((k) => <div key={k} className="h-5 rounded-[6px] bg-[var(--w-well)]" />)}
        </div>
      ) : (curated.length > 0 || extraFacts.length > 0) && (
        <>
          {curated.length > 0 && (
            <dl className="border-t border-[var(--w-line)]" data-testid="need-curated-facts">
              {curated.map(([k, v], i) => (
                <div
                  key={`${k}-${i}`}
                  className={`grid grid-cols-[minmax(112px,144px)_minmax(0,1fr)] gap-3 px-4 py-2.5 text-[14px] ${i ? "border-t border-[var(--w-line)]" : ""}`}
                >
                  <dt className="text-[var(--w-ink-3)]">{k}</dt>
                  <dd className="min-w-0 break-words [overflow-wrap:anywhere] font-medium tabular-nums">{v}</dd>
                </div>
              ))}
            </dl>
          )}
          {extraFacts.length > 0 && (
            <details className="need-all border-t border-[var(--w-line)]">
              <summary className="cursor-pointer px-4 py-2.5 text-[13.5px] font-medium text-[var(--w-ink-2)]">
                More fields <span className="font-normal text-[var(--w-ink-3)]">{extraFacts.length}</span>
              </summary>
              <dl>
                {extraFacts.map(([k, v], i) => (
                  <div
                    key={`${k}-${i}`}
                    className="grid grid-cols-[minmax(112px,144px)_minmax(0,1fr)] gap-3 border-t border-[var(--w-line)] px-4 py-2 text-[13.5px]"
                  >
                    <dt className="text-[var(--w-ink-3)]">{k}</dt>
                    <dd className="min-w-0 break-words [overflow-wrap:anywhere] whitespace-pre-wrap">{v}</dd>
                  </div>
                ))}
              </dl>
            </details>
          )}
        </>
      )}
    </div>
  ) : null;

  const askerName = item?.person ? cleanSenderName(item.person) || formatPersonName(item.person) : "";
  const sourceBlock = item && (dedupedLinks.length > 0 || needExternalAction || item.matter_id || (isCommsItem && previewHandle && !uncutMessage)) ? (
    <section className="space-y-2" data-testid="need-source">
      {isCommsItem && previewHandle && !uncutMessage && (
        <button type="button" className="btn btn-sm" onClick={() => void record(item)} data-testid="need-read-thread">
          {finding ? "Finding..." : "Read the message"}
        </button>
      )}
      {item.matter_id && <CardEvidencePanel itemId={item.matter_id} open />}
      {(dedupedLinks.length > 0 || safeHref(needExternalAction?.href)) && (
        <div className="flex flex-wrap items-center gap-2" data-testid="need-source-links">
          {needExternalAction && safeHref(needExternalAction.href) && !dedupedLinks.some((l) => l.href === needExternalAction.href) && (
            <a
              href={safeHref(needExternalAction.href)!}
              target="_blank"
              rel="noopener noreferrer"
              className="btn btn-sm inline-flex items-center gap-1"
              data-testid="need-open-external"
            >
              <span>{needExternalAction.label}</span>
              <ExternalLink className="size-3.5" aria-hidden />
            </a>
          )}
          {dedupedLinks.map((lk, idx) => {
            const linkHref = safeHref(lk.href);
            if (!linkHref) return null;
            return lk.external ? (
              <a
                key={`${lk.href}-${idx}`}
                href={linkHref}
                target="_blank"
                rel="noopener noreferrer"
                className="btn btn-sm inline-flex items-center gap-1"
              >
                <span>{lk.label}</span>
                <ExternalLink className="size-3.5" aria-hidden />
              </a>
            ) : (
              <Link key={`${lk.href}-${idx}`} href={linkHref} onClick={onClose} className="btn btn-sm inline-flex items-center gap-1">
                <span>{lk.label}</span>
                <ArrowUpRight className="size-3.5" aria-hidden />
              </Link>
            );
          })}
        </div>
      )}
    </section>
  ) : null;

  const summaryBlock = item ? (
    <>
      {isCommsItem && (askerName || item.basis_at) && (
        <p className="t-meta" data-testid="need-from">
          {askerName ? <span className="font-semibold text-[var(--w-ink-2)]">{askerName}</span> : null}
          {askerName && item.basis_at ? " · " : ""}
          {item.basis_at ? at(item.basis_at) : null}
        </p>
      )}
      {item.line && item.line !== "Only you can see this." && (
        <p className="t-read whitespace-pre-wrap"><Inline text={lineOf(item)} /></p>
      )}
      {item.ask && item.ask !== lineOf(item) && (
        <div className="rounded-[12px] border border-[var(--w-line)] bg-[var(--w-well)] px-4 py-3 text-[14px] leading-[21px]">
          <span className="font-semibold text-[var(--w-ink)]">What is asked: </span>
          <span className="text-[var(--w-ink-2)]">{cleanNeedCopy(item.ask, item.title)}</span>
        </div>
      )}
      {(item.facts ?? []).length > 0 && !preparedMatch && (
        <ul className="space-y-1.5 rounded-[12px] bg-[var(--w-well)] px-4 py-3 text-[14px] leading-[20px] text-[var(--w-ink-2)]">
          {(item.facts ?? []).map((f, idx) => (
            <li key={idx} className="flex gap-2">
              <span className="text-[var(--w-ink-3)]">•</span>
              <span className="min-w-0 flex-1 break-words"><Inline text={cleanNeedCopy(f, item.title)} /></span>
            </li>
          ))}
        </ul>
      )}
    </>
  ) : null;

  const afterBlock = (
    <>
      {liveJob && (
        <section className="space-y-3 rounded-[14px] border border-[var(--w-accent)]/30 bg-[var(--w-canvas)] p-4" data-testid="need-live-assist-job">
          <div className="flex items-center justify-between gap-2">
            <span className="flex items-center gap-2 text-[14px] font-semibold">
              {liveJob.status === "queued" || liveJob.status === "running" ? (
                <Loader2 className="size-4 animate-spin text-[var(--w-accent)]" aria-hidden />
              ) : (
                <Check className="size-4 text-[var(--w-green)]" aria-hidden />
              )}
              {liveJob.status === "queued" || liveJob.status === "running"
                ? "Assist is working on this"
                : liveJob.status === "failed"
                  ? "Assist could not finish"
                  : "Prepared by Assist"}
            </span>
            <Link
              href={`/assist?job=${encodeURIComponent(liveJob.job_id)}`}
              onClick={onClose}
              className="more-link inline-flex items-center gap-1 text-[13px]"
            >
              Open in Assist
              <ArrowUpRight className="size-3.5" aria-hidden />
            </Link>
          </div>
          {(liveJob.status === "queued" || liveJob.status === "running") && (
            <p className="text-[14px] text-[var(--w-ink-2)]">{liveJob.progress || "Reading context and preparing the draft..."}</p>
          )}
          {liveJob.summary && <Rich text={liveJob.summary} />}
          {liveJob.pieces.filter((pc) => pc.status === "prepared" || pc.status === "outdated").map((pc) => (
            <Piece
              key={pc.n}
              job={liveJob}
              piece={pc}
              onJob={(updated) => {
                setFallbackJob(updated);
                h.jobs.retry();
              }}
              onStep={() => {}}
            />
          ))}
        </section>
      )}
      {sourceBlock}
      {!isCommsItem && factsCard}
    </>
  );

  return (
    <Dialog.Root open={Boolean(item) && !suspended} onOpenChange={(o) => !o && onClose()}>
      <Dialog.Portal>
        <Dialog.Overlay className="w-scrim fixed inset-0 z-50 bg-[var(--w-scrim)] backdrop-blur-[2px]" />
        <Dialog.Content
          ref={glass}
          data-dir="w"
          data-testid="need-sheet"
          className="wn glass sheet fixed inset-0 z-50 flex h-[100dvh] max-h-[100dvh] flex-col overflow-clip sm:inset-y-auto sm:top-3 sm:right-3 sm:left-auto sm:h-auto sm:min-h-[300px] sm:max-h-[calc(100dvh-24px)] sm:w-[min(600px,calc(100vw-24px))] sm:rounded-[var(--r-sheet)]"
        >
          {item && p && (
            <>
              <div className="flex items-start gap-2.5 border-b border-[var(--w-line)] px-6 pt-5 pb-4">
                <div className="min-w-0 flex-1">
                  {threadPreview ? (
                    <button
                      type="button"
                      onClick={() => setThreadPreview(false)}
                      data-testid="need-sheet-back"
                      className="-ml-1.5 mb-1 inline-flex h-7 cursor-pointer items-center gap-1 rounded-md px-1.5 text-[12.5px] font-medium text-[var(--w-ink-2)] transition-colors hover:bg-[var(--w-hover)] hover:text-[var(--w-ink)]"
                    >
                      <ArrowLeft className="size-3.5" aria-hidden />
                      <span>Back</span>
                    </button>
                  ) : null}
                  <p className="t-meta">{threadPreview ? (item.source === "teams" ? "Teams thread" : "Email thread") : `${item.source_label}, ${ago(item.basis_at)}`}</p>
                  <Dialog.Title className="t-page mt-0.5">{p.title}</Dialog.Title>
                </div>
                {!threadPreview && (
                  <Link
                    href="/ask?port=1"
                    onClick={openInAsk}
                    data-testid="need-sheet-open-ask"
                    className="btn btn-sm inline-flex shrink-0 items-center gap-1"
                  >
                    <span>Open in Ask</span>
                    <ArrowUpRight className="size-3.5" aria-hidden />
                  </Link>
                )}
                <Dialog.Close aria-label="Close" className="btn btn-quiet btn-sm !px-2"><X className="size-5" /></Dialog.Close>
              </div>
              <Dialog.Description className="sr-only">What this item is, where it comes from, what Assist prepared, and what you can do next.</Dialog.Description>

              {threadPreview ? (
                <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-6 py-4" data-testid="need-thread-preview">
                  {previewHandle ? (
                    <SourceLoader handle={previewHandle} headingLevel={2} />
                  ) : uncutMessage ? (
                    <CleanMessageBody
                      text={uncutMessage}
                      isEmail={item.source === "mail" || item.object_type === "Email"}
                      isTeams={item.source === "teams"}
                    />
                  ) : (
                    <p className="text-[13.5px] text-[var(--w-ink-2)]">No thread body available to preview.</p>
                  )}
                </div>
              ) : preparedMatch ? (
                <PreparedNeedLayout
                  prepared={preparedMatch}
                  item={item}
                  assistItemHref={assistItemHref}
                  readOnly={readOnly}
                  onClose={onClose}
                  onGone={(_id, what) => {
                    h.hide(item.id);
                    tell({ text: `${what}.` });
                    onClose();
                  }}
                  bodyBefore={summaryBlock}
                  bodyAfter={afterBlock}
                />
              ) : (
                <>
                  <div className="min-h-0 flex-1 space-y-4 overflow-y-auto overscroll-contain px-6 py-4">
                    {summaryBlock}
                    {uncutMessage && (
                      <blockquote className="well px-5 py-4" data-testid="need-full-message">
                        <CleanMessageBody
                          text={uncutMessage}
                          isEmail={item.source === "mail" || item.object_type === "Email"}
                          isTeams={item.source === "teams"}
                        />
                      </blockquote>
                    )}
                    {draftText && (
                      <section className="space-y-3 rounded-[14px] border border-[var(--w-line)] bg-[var(--w-canvas)] p-4" data-testid="need-prepared-draft">
                        <div className="flex items-center justify-between gap-2">
                          <span className="flex items-center gap-2 text-[14px] font-semibold">
                            <Mail className="size-4 text-[var(--w-accent)]" aria-hidden />
                            Prepared reply in Assist
                          </span>
                          <Link href={assistItemHref} onClick={onClose} className="more-link inline-flex items-center gap-1 text-[13px]">
                            Open in Assist
                            <ArrowUpRight className="size-3.5" aria-hidden />
                          </Link>
                        </div>
                        {(item.to ?? []).length > 0 && (
                          <p className="text-[13px] text-[var(--w-ink-3)]">
                            To: <span className="font-medium text-[var(--w-ink-2)]">{(item.to ?? []).join(", ")}</span>
                          </p>
                        )}
                        <div className="rounded-[10px] bg-[var(--w-well)] px-4 py-3 text-[14.5px] leading-[22px] whitespace-pre-wrap break-words">
                          <Rich text={draftText} />
                        </div>
                        <div className="flex flex-wrap items-center gap-2">
                          <Link href={assistItemHref} onClick={onClose} className="btn btn-primary btn-sm">Review &amp; send in Assist</Link>
                          <button
                            type="button"
                            className="btn btn-quiet btn-sm"
                            onClick={() => {
                              void navigator.clipboard?.writeText(draftText);
                              setCopiedDraft(true);
                              setTimeout(() => setCopiedDraft(false), 1500);
                            }}
                          >
                            {copiedDraft ? <Check className="size-3.5" /> : <Copy className="size-3.5" />}
                            {copiedDraft ? "Copied" : "Copy draft"}
                          </button>
                        </div>
                      </section>
                    )}
                    {afterBlock}
                  </div>
                  <div
                    className="flex shrink-0 items-center justify-between gap-2 border-t border-[var(--w-line)] bg-[var(--w-canvas)] px-6 py-3.5 max-sm:flex-wrap"
                    data-testid="need-sheet-footer"
                  >
                    {needExternalAction && safeHref(needExternalAction.href) && item.action === "approve" ? (
                      <a
                        href={safeHref(needExternalAction.href)!}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="btn btn-primary inline-flex min-w-0 shrink items-center gap-1.5"
                        data-testid="need-footer-open-external"
                      >
                        <span className="truncate">{needExternalAction.label}</span>
                        <ExternalLink className="size-3.5 shrink-0" aria-hidden />
                      </a>
                    ) : (
                      <button
                        type="button"
                        className="btn btn-primary min-w-0 shrink"
                        onClick={() => void handleAssist()}
                        disabled={readOnly || !!act.busy}
                        title={readOnly ? "Read-only while viewing as someone else" : undefined}
                      >
                        <Workflow className="size-4 shrink-0" />
                        <span className="truncate">{act.busy === item.id + "assist" ? "Starting..." : liveJob ? "Run Assist again" : nextStep(item)}</span>
                      </button>
                    )}
                    <span className="flex shrink-0 items-center gap-1.5">
                      <button
                        type="button"
                        className="btn btn-quiet-line"
                        onClick={() => { if (readOnly) return; void act.close(item); onClose(); }}
                        disabled={readOnly || !!act.busy}
                        title={readOnly ? "Read-only while viewing as someone else" : undefined}
                      >
                        <Check className="size-4" />
                        Mark done
                      </button>
                      <button
                        type="button"
                        className="btn btn-quiet-line"
                        onClick={() => { if (readOnly) return; void act.snooze(item); onClose(); }}
                        disabled={readOnly || !!act.busy}
                        title={readOnly ? "Read-only while viewing as someone else" : undefined}
                      >
                        <Clock3 className="size-4" />
                        Tomorrow
                      </button>
                    </span>
                  </div>
                </>
              )}
            </>
          )}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

type HomeScheduleQuick = {
  throughput?: {
    production?: { open_batches?: number | null; active_holds?: number | null };
  };
  open_backlog?: {
    /** the governed late_orders measure, read through the reader's door (null: not read) */
    late_active_count?: number | null;
    open_orders_count?: number | null;
  };
  blocker_summary?: { total_blockers?: number | null };
};

function HomeScheduleBanner({ vaKey }: { vaKey: string }) {
  const sched = useLoad((signal) => readPath<HomeScheduleQuick>("/api/schedule/overview?limit=1", signal), [vaKey]);
  const prod = sched.data?.throughput?.production;
  const backlog = sched.data?.open_backlog;
  const blockers = sched.data?.blocker_summary?.total_blockers;
  return (
    <div
      className="mt-4 flex flex-wrap items-center justify-between gap-3 rounded-[10px] border border-[var(--w-line)] bg-surface px-4 py-3 text-[13px]"
      data-testid="home-schedule-banner"
    >
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
        <span className="font-semibold text-[var(--w-ink)]">Schedule &amp; Production</span>
        {sched.data ? (
          <span className="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[12.5px] text-[var(--w-ink-2)] tabular-nums">
            {prod?.open_batches != null && <span><strong className="font-semibold text-[var(--w-ink)]">{prod.open_batches.toLocaleString("en-US")}</strong> open batches</span>}
            {prod?.active_holds != null && <span><strong className="font-semibold text-[var(--w-ink)]">{prod.active_holds.toLocaleString("en-US")}</strong> on hold</span>}
            {/* the one late figure (measure late_orders), the same as Pulse and Insights: 12-05 the
                strip counted its own "past due" (73, with stale orders and copies) beside Pulse's 48 */}
            {backlog?.late_active_count != null && (
              <span><strong className="font-semibold text-late">{backlog.late_active_count.toLocaleString("en-US")}</strong> late sales orders</span>
            )}
            {blockers != null && <span><strong className="font-semibold text-[var(--w-ink)]">{blockers.toLocaleString("en-US")}</strong> active blockers</span>}
          </span>
        ) : sched.error ? (
          <span className="text-[12.5px] text-[var(--w-ink-2)]" role="status">Not available now. <button type="button" className="font-semibold text-[var(--w-accent)] hover:underline" onClick={sched.retry}>Try again</button></span>
        ) : (
          <span className="text-[12.5px] text-[var(--w-ink-3)]">Reading...</span>
        )}
      </div>
      <Link
        href="/assist"
        data-testid="home-open-schedule-hub"
        className="inline-flex shrink-0 items-center gap-1 font-medium text-[var(--w-accent)] hover:underline"
      >
        <span>Open Schedule Hub</span>
        <ArrowUpRight className="size-3.5" aria-hidden />
      </Link>
    </div>
  );
}
