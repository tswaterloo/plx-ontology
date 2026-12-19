"use client";

// Home, a desk each person arranges. It opens on their department's preset (Purchasing, Quality,
// Sales and service, Production, Finance, or company-wide for the owner) and every module can be
// added, removed, resized and moved, by dragging or with the arrow buttons; "Reset" goes back to
// the department's default. Modules pack into a 12-column grid by their measured height, so a
// short module never leaves a hole beside a tall one. The data is the same as before: what needs
// you (worked in place), today's meetings, metrics from the Insights list the server scopes to the
// reader, late purchase orders, Assist, and any Insights list. Full alerts and late views stay at
// /?show=alerts|late.
import { ArrowUpRight, Bell, BookOpen, Check, ChevronRight, Clock3, CornerDownLeft, LayoutGrid, Plus, SlidersHorizontal, Sparkles, Workflow, X } from "@/lib/icons";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { Suspense, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { fastLazy } from "@/lib/fast-lazy";
import { plainError, ApiError } from "@/lib/errors";
import { askPanel, getInsight, getInsights, getLateList, invalidateAssistCaches, prefetchMeetingsTab, requestDraft } from "@/lib/api";
import { combinedFieldOf, combinedMonth, combinedParts, rateStatement, useCombinedAudit, type CombinedField, type CombinedMonth } from "@/lib/combined-money";
import { onViewingAs, viewingAs, type ViewingAs } from "@/lib/view-as";
import type { CurrencyAuditBucketModel, HomeNeedItem, HomeNeeds, InsightInfo, InsightResult, MeasureInfo, PanelAnswer } from "@/lib/types";
import type { CreateInsightChartChoice, CreateInsightLayout } from "@/components/insights/create-insight-modal";
import { SafeBoundary } from "@/components/ui/safe-boundary";
import { HomeScheduleBanner } from "./home-schedule-banner";

const LateView = fastLazy(() => import("@/components/home/late-view").then((m) => m.LateView));
const AlertsView = fastLazy(() => import("@/components/home/alerts-view").then((m) => m.AlertsView));
const InsightNewsList = fastLazy(() => import("@/components/insights/news").then((m) => m.InsightNewsList));
const CreateInsightModal = fastLazy(() => import("@/components/insights/create-insight-modal").then((m) => m.CreateInsightModal));
const CreateTriggerModal = fastLazy(() => import("@/components/insights/create-trigger-modal").then((m) => m.CreateTriggerModal));
const TodayFullWeekSheet = fastLazy(() => import("./home-week-sheet").then((m) => m.TodayFullWeekSheet));
const PulseMetricsDrawer = fastLazy(() => import("./home-pulse-drawer").then((m) => m.PulseMetricsDrawer));
const JobPeek = fastLazy(() => import("./home-job-peek").then((m) => m.JobPeek));
const EditBar = fastLazy(() => import("./home-customize").then((m) => m.EditBar));
const Gallery = fastLazy(() => import("./home-customize").then((m) => m.Gallery));
const NeedSheet = fastLazy(() => import("./home-need-sheet").then((m) => m.NeedSheet));
const HomeChartPicker = fastLazy(() => import("./home-chart-view").then((m) => m.HomeChartPicker));
const HomeChartBody = fastLazy(() => import("./home-chart-view").then((m) => m.HomeChartBody));
const AssistViewMod = fastLazy(() => import("./home-chart-view").then((m) => m.AssistViewMod));
const WorkflowMod = fastLazy(() => import("./home-chart-view").then((m) => m.WorkflowMod));
const FrameEditChrome = fastLazy(() => import("./home-edit-chrome").then((m) => m.FrameEditChrome));
const MetricPick = fastLazy(() => import("./home-edit-chrome").then((m) => m.MetricPick));

const preloadCustomize = () => {
  void EditBar.preload();
  void FrameEditChrome.preload();
  void Gallery.preload();
};
const preloadFullWeek = () => {
  void TodayFullWeekSheet.preload();
};

import { ago, at, clock, money, useLoad } from "../(main)/live";
import { jobTitle, readyCount, useHome, useMe } from "../_core/data";
import { nextStep, useNeedActions } from "../_core/run";
import { askedFigureWords, keptFigureWords } from "@/lib/kept-figure";
import { useUrlState } from "../_core/url";
import { bucketParts } from "@/lib/late";
import {
  cleanNeedCopy,
  extractHomeKpiFallback,
  FILLING_MAX_RETRIES,
  fillingRetryDelay,
  fitLayout,
  formatHomeMetric,
  HEAD_TITLE_CLASS,
  HOME_CHART_KIND_SET,
  homeCellText as cellText,
  homeColLabel as colLabel,
  insightRowHref,
  isHomePercentMetric,
  isNonScalarMeasure,
  kpiCompareText,
  kpiCompareTone,
  kpiDeltas,
  latePoBadgeState,
  lineOfNeed as lineOf,
  MODULES,
  MONEY_COL,
  monthFigure,
  needsOrder,
  orderInsightListRows,
  pickDefaultPulseIds,
  pickInsightListColumns,
  pickKpiFallbackId,
  presentNeedItem,
  PRESET_LABEL,
  presetFor,
  rateSourceCaption,
  readHomeChartKind,
  replyUnknownNote,
  SECTION_LABEL,
  SECTIONS,
  servedIds,
  servedMods,
  shortInsightTitle as short,
  shownOfTotal,
  SPAN,
  totalsPerCurrency,
  useHomeLayout,
  viewAsHomeMods,
  type HomeChartKind,
  type KpiDelta,
  type Mod,
  type ModType,
  type Section,
  type Size,
} from "./home-modules";
import { formatPersonName, safeHref } from "@/lib/format";
import { smooth } from "./parts-text";
import { publishHomeDecisions, useW } from "./shell";
import { LiquidGlidePill, PageBar, SlideSeg } from "./glass";
import { leftOutLines, leftOutShort, type LeftOut } from "@/lib/left-out";

export { presentNeedItem };
const present = presentNeedItem;

type HomeData = ReturnType<typeof useHome>;
type LayoutApi = ReturnType<typeof useHomeLayout>;

function learnedWhy(fit: { basis: string; work?: { name: string; records: number }[]; window_days: number } | null): string | null {
  if (!fit || fit.basis !== "work" || !fit.work?.length) return null;
  const weeks = Math.round(fit.window_days / 7);
  return `Your starting cards come from the records you worked on in the last ${weeks} weeks: ${fit.work.map((w) => `${w.name} ${w.records}`).join(", ")}.`;
}

function homeSizeFromLayout(layout?: CreateInsightLayout, fallback: Size = "m"): Size {
  if (!layout?.size) return fallback;
  return layout.size === "full" ? "xl" : layout.size;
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
  // the Home badge is the Needs you list's own count (its "N open"), one meaning (12-15: the badge
  // counted Decisions only, 5, beside "22 open")
  const homeDecisionsCount = h.needs.data?.items?.length ?? 0;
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
  const panels = useMemo(() => insights.data?.panels ?? [], [insights.data]);
  // the ids the server still serves: the person's tiles and the model panels; a saved layout
  // naming any other (a removed measure or fixed list) leaves that card off, never reads it
  const served = useMemo(() => (insights.data ? servedIds(catalog, panels) : null), [insights.data, catalog, panels]);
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
    const rawBase = servedMods(va ? (fitted ? fitted.mods : viewAsHomeMods(catalog, lay.l.mods)) : lay.l.mods, served, !!insights.error);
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
  }, [va, fitted, catalog, served, insights.error, lay.l.mods, editing, hiddenKpiKeys, h.needs.loading, h.needs.error, h.groups.you, h.groups.quality, h.groups.customers, h.groups.waiting, h.groups.other]);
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
            <Link prefetch={false}
              href="/meetings?view=weekly"
              data-testid="home-weekly-review-link"
              onMouseEnter={() => { prefetchMeetingsTab?.("weekly"); }}
              onPointerDown={() => { prefetchMeetingsTab?.("weekly"); }}
              onFocus={() => { prefetchMeetingsTab?.("weekly"); }}
              className="btn shrink-0"
            >
              <BookOpen className="size-4 shrink-0 text-[var(--t-meetings)] max-sm:hidden" aria-hidden />
              <span>Weekly review</span>
            </Link>
            {!va && (
              <button
                type="button"
                className="btn shrink-0"
                onClick={() => setEditing(true)}
                onMouseEnter={preloadCustomize}
                onPointerDown={preloadCustomize}
                onFocus={preloadCustomize}
              >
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
              <Module m={m} h={h} lay={lay} editing={editing} catalog={catalog} panels={panels} measures={measures} onSetAlert={(name) => setAlertTarget(name)} va={va} siblingKpiIds={kpiSiblingsByKey.get(m.key)} onKpiFallback={onKpiFallback} onDropRedactedKpi={onDropRedactedKpi} />
            </SafeBoundary>
          </Frame>
        ))}
        {editing && (
          <button
            type="button"
            onClick={() => setGallery(true)}
            onMouseEnter={() => { void Gallery.preload(); void CreateInsightModal.preload(); }}
            onPointerDown={() => { void Gallery.preload(); }}
            className="mod mod-s add-tile"
            aria-label="Add a module"
          >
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
  const cols = m.cols ?? SPAN[m.size];
  const ref = useRef<HTMLDivElement | null>(null);
  const [renaming, setRenaming] = useState(false);
  useEffect(() => {
    if (!editing) setRenaming(false);
  }, [editing]);
  // width and height go on through the CSS object model (the page allows no inline style attributes)
  useLayoutEffect(() => {
    const el = ref.current; if (!el) return;
    el.dataset.span = String(cols);
    el.style.setProperty("--span", String(cols));
    const body = el.querySelector<HTMLElement>(":scope > .mod-body");
    if (body) body.style.height = m.h ? `${m.h}px` : "";
  }, [cols, m.h]);
  return (
    <div ref={ref} className={`mod mod-${m.size}`} data-type={m.type} data-fixed={m.h ? "" : undefined} data-dragging={drag === m.key ? "" : undefined}
      draggable={editing && !renaming} onDragStart={editing ? (e) => { if ((e.target as HTMLElement).closest(".rz, input")) { e.preventDefault(); return; } e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", m.key); setDrag(m.key); } : undefined}
      onDragEnter={editing ? () => { if (drag && drag !== m.key) lay.place(drag, m.key); } : undefined} onDragOver={editing ? (e) => { if (drag) e.preventDefault(); } : undefined} onDragEnd={editing ? () => setDrag(null) : undefined}>
      <div className="mod-body">
        <div className="mod-fill">{children}</div>
        {editing && <FrameEditChrome m={m} i={i} n={n} lay={lay} frameRef={ref} renaming={renaming} setRenaming={setRenaming} />}
      </div>
    </div>
  );
}

function Module({ m, h, lay, editing, catalog, panels, measures, onSetAlert, va, siblingKpiIds, onKpiFallback, onDropRedactedKpi }: { m: Mod; h: HomeData; lay: LayoutApi; editing: boolean; catalog: InsightInfo[]; panels: PanelAnswer[]; measures: MeasureInfo[]; onSetAlert: (name: string) => void; va: ViewingAs | null; siblingKpiIds?: readonly string[]; onKpiFallback?: (key: string, id: string | undefined) => void; onDropRedactedKpi?: (key: string, drop: boolean) => void }) {
  switch (m.type) {
    case "ask": return <Composer va={va} />;
    case "needs": return <Inbox h={h} m={m} lay={lay} editing={editing} compact={lay.l.density === "compact"} va={va} />;
    case "today": return <Card><Today h={h} wide={m.size !== "s"} title={m.title} va={va} /></Card>;
    case "pulse": return <Card><Pulse m={m} lay={lay} catalog={catalog} measures={measures} onSetAlert={onSetAlert} /></Card>;
    case "kpi": return <Kpi m={m} lay={lay} editing={editing} catalog={catalog} measures={measures} onSetAlert={onSetAlert} siblingKpiIds={siblingKpiIds} onKpiFallback={onKpiFallback} onDropRedactedKpi={onDropRedactedKpi} />;
    case "late": return <Card><Late wide={m.size !== "s"} title={m.title} onSetAlert={onSetAlert} /></Card>;
    case "assist": return <Card><AssistMod h={h} title={m.title} va={va} /></Card>;
    case "insight": return <Card><InsightList m={m} lay={lay} editing={editing} catalog={catalog} panels={panels} onSetAlert={onSetAlert} /></Card>;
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

/** Quiet one-click Refine with AI, Set live alert, and Custom AI switch controls for any Home tile. */
function ModuleQuickActions({ title, alertTitle, onSetAlert }: { title: string; alertTitle?: string; onSetAlert: (name: string) => void }) {
  const askHref = `/ask?q=${encodeURIComponent(`Explain or refine "${title}" on my desk`)}`;
  const targetAlert = alertTitle || title;
  return (
    <div className="hidden sm:inline-flex items-center gap-0.5 opacity-0 transition-opacity duration-150 group-hover/card:opacity-100 group-hover/kpi:opacity-100 focus-within:opacity-100 [@media(hover:none)]:opacity-100">
      <Link prefetch={false}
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
      <Link prefetch={false}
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
const More = ({ href, children }: { href: string; children: React.ReactNode }) => <Link prefetch={false} href={href} className="more-link shrink-0">{children}</Link>;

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
    setBusy(true); const { startJob } = await import("../_core/search"); const r = await startJob(t); setBusy(false); tell({ text: r.message });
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
  const router = useRouter();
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
  const openNeedInAsk = async (i: HomeNeedItem) => {
    const { assistItemPortPayload, portToAsk } = await import("@/lib/ask-port");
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
                      <Link prefetch={false} href="/ask?port=1" onClick={(e) => { e.preventDefault(); void openNeedInAsk(i).then(() => router.push("/ask?port=1")); }} className="btn btn-quiet btn-sm !px-2" title="Open in Ask" aria-label={`Open in Ask: ${p.title}`}>Ask<ArrowUpRight className="size-3.5" /></Link>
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
      {open && <NeedSheet item={open} onClose={() => setOpen(null)} act={act} openRecord={openRecord} h={h} readOnly={readOnly} />}
    </section>
  );
}

/* ---------- today ---------- */
function Today({ h, wide, title, va }: { h: HomeData; wide: boolean; title?: string; va: ViewingAs | null }) {
  const router = useRouter();
  const [fullWeekOpen, setFullWeekOpen] = useState(false);
  const [showBeyondWeek, setShowBeyondWeek] = useState(false);
  const askPortRef = useRef<typeof import("@/lib/ask-port") | null>(null);
  useEffect(() => {
    if (!fullWeekOpen || askPortRef.current) return;
    void import("@/lib/ask-port").then((m) => { askPortRef.current = m; });
  }, [fullWeekOpen]);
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
  const writeMeetingPort = (mod: typeof import("@/lib/ask-port"), m: (typeof list)[number]) => {
    const raw = m.raw;
    const whenText = `${dayOf(m.at)} ${clock(iso(m.at))}`;
    mod.portToAsk(
      mod.meetingPortPayload(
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
  const openMeetingInAsk = (m: (typeof list)[number]) => {
    if (askPortRef.current) {
      writeMeetingPort(askPortRef.current, m);
      return;
    }
    void import("@/lib/ask-port").then((mod) => {
      askPortRef.current = mod;
      writeMeetingPort(mod, m);
    });
  };
  const goMeetingInAsk = (e: React.MouseEvent, m: (typeof list)[number]) => {
    e.preventDefault();
    if (askPortRef.current) {
      writeMeetingPort(askPortRef.current, m);
      router.push("/ask?port=1");
      return;
    }
    void import("@/lib/ask-port").then((mod) => {
      askPortRef.current = mod;
      writeMeetingPort(mod, m);
      router.push("/ask?port=1");
    });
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
      <Head title={cardHeading} tone="meetings">
        <button
          type="button"
          onClick={() => setFullWeekOpen(true)}
          onMouseEnter={preloadFullWeek}
          onPointerDown={preloadFullWeek}
          onFocus={preloadFullWeek}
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
          <Link prefetch={false}
            href="/ask?port=1"
            onClick={(e) => goMeetingInAsk(e, next)}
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
              <Link prefetch={false}
                href="/ask?port=1"
                onClick={(e) => goMeetingInAsk(e, m)}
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
        <Link prefetch={false}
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
          onMouseEnter={preloadFullWeek}
          onPointerDown={preloadFullWeek}
          onFocus={preloadFullWeek}
          className="inline-flex cursor-pointer items-center gap-1 text-[12.5px] font-medium text-[var(--w-ink-3)] transition-colors hover:text-[var(--w-ink)]"
        >
          <span>{weekMeetings.length > 0 ? `${weekMeetings.length} in the next 7 days` : "7-day schedule"}</span>
          <ChevronRight className="size-3.5" aria-hidden />
        </button>
      </div>
      {fullWeekOpen && (
        <TodayFullWeekSheet
          open={fullWeekOpen}
          onOpenChange={setFullWeekOpen}
          h={h}
          va={va}
          calBlocked={calBlocked}
          groupedSheetDays={groupedSheetDays}
          beyondWeekCount={beyondWeekCount}
          showBeyondWeek={showBeyondWeek}
          setShowBeyondWeek={setShowBeyondWeek}
          tz={tz}
          openMeetingInAsk={openMeetingInAsk}
        />
      )}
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
  return isHomePercentMetric(item, currency);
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
  const k = extractHomeKpiFallback(item, r);
  if (!k) return null;
  const p = monthName(k.label);
  const prevLabel = k.sparkLabels?.at(-2), prevVal = k.sparkline.at(-2);
  return { value: k.rawValue, currency: k.currency, isPercent: measureIsPercent(item, k.currency, measures), period: /^\d{4}-\d{2}-01$/.test(k.label) ? p.name : "", running: p.running, prev: prevLabel && prevVal != null ? { period: monthName(prevLabel).name, value: prevVal } : null, delta: p.running ? null : k.deltaPct, series: k.sparkline, others: [] };
}
const fmt = (v: number, cur: string | null, explicitCad = false, isPercent = false) =>
  formatHomeMetric(v, cur, explicitCad, isPercent, money);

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
  const setKind = (next: HomeChartKind) => preserveMainScroll(() => lay.update(m.key, { view: { ...(m.view ?? {}), chartKind: next } }));

  if (chartKind !== "kpi" && item && r.data) {
    return (
      <section className="card px-4 pt-3.5 pb-3.5">
        {editing && <div className="-mx-5 -mt-1 mb-2"><MetricPick value={effectiveFallbackId ?? m.insight} catalog={catalog} onPick={(id) => lay.update(m.key, { insight: id })} /></div>}
        <Head title={displayTitle} tone={tone}>
          <ModuleQuickActions title={displayTitle} onSetAlert={onSetAlert} />
          <More href={`/insights?i=${encodeURIComponent(item.id)}`}>Open</More>
        </Head>
        <div className="mb-2.5 flex flex-wrap items-center justify-between gap-2">
          {editing ? <HomeChartPicker modKey={m.key} item={item} data={r.data} mode="kpi" value={chartKind} onChange={setKind} /> : <span />}
          {f && <span className="num text-[13px] font-semibold text-[var(--w-ink-2)]">{fmt(f.value, f.currency, f.others.length > 0 || !!f.combined, !!f.isPercent)}</span>}
        </div>
        <HomeChartBody item={item} data={r.data} chartKind={chartKind} />
      </section>
    );
  }

  const hasDualCur = (f?.others.length ?? 0) > 0 || !!f?.combined;
  const leftOutTotal = f?.combined?.leftOut ?? [];
  // a figure kept from one of the person's own answers (not a measure with history) says so:
  // why it has no comparison and no trend, and the dates it holds (12-15 walk: "Gross margin,
  // November" read only "As of Dec 9, 12:14 p.m." beside tiles that compare and trend)
  const asOfSaid = r.data?.as_of ? asOfWords(r.data.as_of) : null;
  const keptWords = f?.period ? null
    : item?.saved ? keptFigureWords(item.fixed_dates, asOfSaid)
    : item?.asked ? askedFigureWords(r.data?.as_of, (r.data as { period?: string | null } | null)?.period)
    : null;
  const period = f ? (f.period ? (f.running ? `So far in ${f.period}` : f.period) : keptWords ?? asOfWords(r.data?.as_of)) : missing ? "Pick another metric" : stuck ? "Not available now: still being prepared" : updating ? "Updating, it fills in shortly" : r.error ? "Not available now" : "";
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
          {editing && item && r.data && <HomeChartPicker modKey={m.key} item={item} data={r.data} mode="kpi" value={chartKind} onChange={setKind} />}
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
      title={displayTitle} loading={late.loading || late.reading} figure={late.answer && late.answer.status !== "ready" && late.rows.length === 0 ? "–" : String(late.total)} deltas={[]} series={[]}
      period={late.answer?.status === "ready" && late.answer.asked_at ? `Worked out ${at(late.answer.asked_at) || "earlier"}` : "Right now"} detail={null} note={late.answer && late.answer.status !== "ready" ? late.answer.note ?? null : late.rows[0] ? `First: ${late.rows[0].label}` : null} />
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
        <Link prefetch={false} href={href} className="kpi-body chart-kpi-enter">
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

function Pulse({ m, lay, catalog, measures, onSetAlert }: { m: Mod; lay: LayoutApi; catalog: InsightInfo[]; measures: MeasureInfo[]; onSetAlert: (name: string) => void }) {
  const [library, setLibrary] = useState(false);
  const scalarCatalog = useMemo(() => catalog.filter((c) => !isNonScalarMeasure(c.id, measures)), [catalog, measures]);
  const baseIds = (m.metrics ?? pickDefaultPulseIds(scalarCatalog, 4)).filter((id) => !isNonScalarMeasure(id, measures));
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
      <Head title={displayTitle} tone="insights">
        <ModuleQuickActions title={displayTitle} alertTitle={alertMetricTitle} onSetAlert={onSetAlert} />
        <button
          type="button"
          onClick={() => preserveMainScroll(() => setLibrary(true))}
          onMouseEnter={() => { void PulseMetricsDrawer.preload(); }}
          onPointerDown={() => { void PulseMetricsDrawer.preload(); }}
          onFocus={() => { void PulseMetricsDrawer.preload(); }}
          className="inline-flex cursor-pointer items-center gap-1 text-[14px] font-semibold text-[var(--w-accent)] hover:underline"
        ><Plus className="size-4" />Metrics</button>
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
          onReset={() => lay.update(m.key, { metrics: pickDefaultPulseIds(scalarCatalog, 3) })}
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
      <Link prefetch={false} href={`/insights?i=${encodeURIComponent(item.id)}`} className={`row -mx-2 grid items-center gap-x-3 px-2 py-2.5 ${tile ? "grid-cols-[minmax(0,1fr)_auto]" : "grid-cols-[minmax(0,1fr)_auto]"}`}>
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
function InsightList({ m, lay, editing, catalog, panels, onSetAlert }: { m: Mod; lay: LayoutApi; editing: boolean; catalog: InsightInfo[]; panels: PanelAnswer[]; onSetAlert: (name: string) => void }) {
  const router = useRouter();
  // the module's own id: one of the person's tiles or a model panel (Home's layout shim drops
  // ids that are neither); never swapped for another list
  const resolvedId = m.insight;
  const item = catalog.find((x) => x.id === resolvedId) ?? null;
  const panel = panels.find((p) => p.panel === resolvedId) ?? null;
  const vaKey = viewingAs()?.key ?? "";
  const [filling, setFilling] = useState(0);
  // a panel the person has not asked, or whose run gave nothing: said with Ask, never "loading"
  const [refused, setRefused] = useState<string | null>(null);
  useEffect(() => { setFilling(0); setRefused(null); }, [resolvedId, vaKey]);
  // a panel the person has not asked is said from the list's own state: nothing is read for it
  const [askedHere, setAskedHere] = useState(false);
  const unasked = panel?.status === "not_asked" && !askedHere;
  const r = useLoad(async (s) => {
    if (!resolvedId || unasked) return null;
    const onStored = Object.assign(() => undefined, {
      onFilling: () => { if (!s.aborted) setFilling((n) => Math.max(n, 1)); },
    });
    try {
      const got = await getInsight(resolvedId, s, false, onStored);
      if (!s.aborted) { setFilling(0); setRefused(null); }
      return got;
    } catch (e) {
      if (isFilling(e) && !s.aborted) {
        setFilling((n) => n + 1);
        return null;
      }
      if (e instanceof ApiError && (e.code === "panel_not_asked" || e.code === "panel_not_answered" || e.code === "insight_retired") && !s.aborted) {
        setRefused(e.detail ?? e.code);
        return null;
      }
      throw e;
    }
  }, [resolvedId, vaKey, unasked]);
  const shownRefusal = refused ?? (unasked ? panel?.note ?? "Not asked yet." : null);
  const onAskedList = () => { setAskedHere(true); setRefused(null); setFilling(1); r.retry(); };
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
  const displayTitle = (resolvedId === m.insight && m.title?.trim()) || (item ? short(item.title).replace(/:.*$/, "") : panel?.title ?? "Saved view");
  const chartKind = readHomeChartKind(m) ?? "table";
  const setKind = (next: HomeChartKind) => preserveMainScroll(() => lay.update(m.key, { view: { ...(m.view ?? {}), chartKind: next } }));
  const kpiFig = useMemo(() => (chartKind === "kpi" && item && r.data ? figure(item, r.data) : null), [chartKind, item, r.data]);
  const isCustomChart = Boolean(item && r.data && chartKind !== "table" && chartKind !== "kpi");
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
      <Head title={displayTitle} tone={toneOf((item as (InsightInfo & { group?: string }) | null)?.group)}>
        <ModuleQuickActions title={displayTitle} onSetAlert={onSetAlert} />
        {item && <More href={`/insights?i=${encodeURIComponent(item.id)}`}>{rows.length > listCap ? `All ${rows.length}` : "Open"}</More>}
      </Head>
      {item && /:/.test(item.title) && !m.title && (() => {
        const sub = item.title.replace(/^[^:]*:\s*/, "");
        return <p className="-mt-2 mb-2 text-[14px] text-[var(--w-ink-3)]">{sub ? sub.charAt(0).toUpperCase() + sub.slice(1) : ""}</p>;
      })()}
      {editing && !r.loading && !r.error && rows.length > 0 && item && r.data && (
        <div className="mb-2.5 flex items-center justify-between gap-2">
          <HomeChartPicker modKey={m.key} item={item} data={r.data} mode="list" resolvedId={resolvedId} value={chartKind} onChange={setKind} />
        </div>
      )}
      {(r.loading || (listUpdating && askingList)) && <div className="space-y-2">{[0, 1, 2, 3].map((k) => <div key={k} className="h-9 rounded-[10px] bg-[var(--w-well)]" />)}</div>}
      {listUpdating && !askingList && <p className="text-[15px] text-[var(--w-ink-2)]">Updating, it fills in shortly. <button className="font-semibold text-[var(--w-accent)] hover:underline" onClick={r.retry}>Try again</button></p>}
      {r.error && <p className="text-[15px] text-[var(--w-ink-2)]">This list is still loading on the server. <button className="font-semibold text-[var(--w-accent)] hover:underline" onClick={r.retry}>Try again</button></p>}
      {shownRefusal && !r.loading && (panel
        ? <PanelAsk answer={{ ...panel, status: unasked && !refused ? "not_asked" : panel.status, note: shownRefusal }} onAsked={onAskedList} />
        : <p className="text-[15px] text-[var(--w-ink-2)]">{shownRefusal}</p>)}
      {!shownRefusal && !r.loading && !listUpdating && !r.error && rows.length === 0 && <p className="text-[15px] text-[var(--w-ink-2)]">Nothing in this list right now.</p>}
      {!shownRefusal && panel && r.data && <PanelAsk answer={panel} onAsked={onAskedList} />}
      {unknownNote && (
        <p className="mb-2 text-[13px] text-[var(--w-ink-3)]" data-testid="reply-unknown-note">
          <Link prefetch={false} href={`/insights?i=${unknownId}`} className="font-semibold hover:underline">{unknownNote.text}</Link>
        </p>
      )}
      {!r.loading && !r.error && rows.length > 0 && (
        <div key={chartKind} className={`chart-view-swap ${isCustomChart ? "min-h-[220px]" : ""}`}>
          {isCustomChart && item && r.data ? (
            <HomeChartBody item={item} data={r.data} chartKind={chartKind} fallbackTable={false} />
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
                          <Link prefetch={false} href={rowHref} className="block truncate hover:underline" data-testid={`home-list-row-${m.key}-${i}`}>{cellText(String(raw))}</Link>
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
function useLate(limit = 8) {
  const late = useLoad(async (s) => {
    try {
      return await getLateList(0, s, limit);
    } catch (e) {
      if (s.aborted) throw e;
      await new Promise<void>((ok) => {
        const timer = setTimeout(ok, 2500);
        s.addEventListener("abort", () => { clearTimeout(timer); ok(); }, { once: true });
      });
      if (s.aborted) throw e;
      return getLateList(0, s, limit, true);
    }
  }, [limit]);
  // the model's answer this list is (operator_api/panel_answers.py): asked only when the person asks
  const answer = late.data?.answer ?? null;
  const asking = answer?.status === "asking";
  const reading = (!!late.data?.reading && (late.data?.items ?? []).length === 0);
  useEffect(() => { if (!asking) return; const t = setTimeout(late.retry, 4000); return () => clearTimeout(t); }, [asking, late.data, late.retry]);
  return { ...late, reading, answer, rows: late.data?.items ?? [], total: late.data?.total ?? 0, dating: late.data?.dating ?? null, buckets: late.data?.buckets ?? [] };
}

/** What a model panel says under its rows: not asked (Ask), being worked out, or when its pinned
 *  answer was worked out (Ask again). Asking is the person's click only; a page load asks nothing. */
function PanelAsk({ answer, onAsked, openHref }: { answer: PanelAnswer | null; onAsked: () => void; openHref?: string }) {
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState<string | null>(null);
  if (!answer) return null;
  const ask = async () => {
    setBusy(true);
    setFailed(null);
    try { await askPanel(answer.panel); onAsked(); } catch (e) { setFailed(e instanceof Error ? e.message : "Could not ask just now."); } finally { setBusy(false); }
  };
  const label = answer.status === "not_asked" ? "Ask" : "Ask again";
  const said = answer.status === "ready" ? (answer.asked_at ? `Worked out ${at(answer.asked_at) || "earlier"}` : null) : answer.note;
  if (answer.status === "not_asked") {
    // Nothing is worked out ahead (cost). Said as a choice, one compact row with its
    // button, never as a sentence that reads like a failure (12-15 walk: "Not asked yet. Press Ask...")
    return (
      <div className="mt-1 flex items-center justify-between gap-3" data-testid={`panel-ask-${answer.panel}`} title={answer.question}>
        <span className="min-w-0 text-[13px] leading-[18px] text-[var(--w-ink-3)]">Worked out from the data when you ask.</span>
        <button type="button" disabled={busy} className="btn btn-sm shrink-0 disabled:opacity-60" data-testid={`panel-ask-btn-${answer.panel}`} onClick={() => void ask()}>{busy ? "Asking…" : label}</button>
        {failed && <span className="block text-[13px] text-[var(--w-bad,#b42318)]">{failed}</span>}
      </div>
    );
  }
  return (
    <p className="mt-2 text-[13px] leading-[18px] text-[var(--w-ink-3)]" data-testid={`panel-ask-${answer.panel}`} title={answer.question}>
      {said && <span>{said} </span>}
      {answer.status === "unlisted" && openHref && <Link prefetch={false} href={openHref} className="font-semibold text-[var(--w-accent)] hover:underline">Open the answer</Link>}
      {answer.status !== "asking" && <>{answer.status === "unlisted" && openHref ? " · " : ""}<button type="button" disabled={busy} className="font-semibold text-[var(--w-accent)] hover:underline disabled:opacity-60" onClick={() => void ask()}>{busy ? "Asking…" : label}</button></>}
      {failed && <span className="block text-[var(--w-bad,#b42318)]">{failed}</span>}
    </p>
  );
}
function Late({ wide, all = false, title, onSetAlert }: { wide: boolean; all?: boolean; title?: string; onSetAlert: (name: string) => void }) {
  const late = useLate(all ? 100 : 8);
  const rows = late.rows;
  const displayTitle = title?.trim() || "Late purchase orders";
  const shownRows = all ? rows : rows.slice(0, wide ? 8 : 5);
  const answered = late.answer?.status === "ready" || (late.answer?.status === "asking" && rows.length > 0);
  const total = Math.max(late.total, rows.length);
  return (
    <div aria-label={displayTitle}>
      <Head title={displayTitle} tone="purchasing">
        <ModuleQuickActions title={displayTitle} onSetAlert={onSetAlert} />
        {answered && <More href="/?show=late">{shownOfTotal(shownRows.length, total) ? `${shownOfTotal(shownRows.length, total)}, see all` : "All"}</More>}
      </Head>
      {(late.loading || late.reading) && <div className="space-y-2" aria-label="Reading late purchase orders">{[0, 1, 2].map((k) => <div key={k} className="h-10 rounded-[10px] bg-[var(--w-well)]" />)}</div>}
      {late.error && <p className="text-[15px] text-[var(--w-ink-2)]">Late orders are still loading on the server. <button className="font-semibold text-[var(--w-accent)] hover:underline" onClick={late.retry}>Try again</button></p>}
      {!late.loading && !late.reading && !late.error && rows.length === 0 && late.answer?.status === "ready" && <p className="text-[15px] text-[var(--w-ink-2)]">The answer lists no purchase orders worth chasing.</p>}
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
              <Link prefetch={false} href={poHref} className="row -mx-2 flex items-center gap-3 px-2 py-2.5">
                <span className="min-w-0 flex-1">
                  <span className="row-title">{cleanPoLabel}</span>
                  <span className="row-sub">{[p.supplier, p.reason].filter(Boolean).join(" · ")}</span>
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
      {!late.loading && !late.error && <PanelAsk answer={late.answer} onAsked={late.retry} openHref={late.answer ? `/insights?i=${encodeURIComponent(late.answer.panel)}` : undefined} />}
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
      <Head title={displayTitle} tone="assist"><More href="/assist">{h.ready.length > 3 ? `All ${h.ready.length} jobs` : "Open"}</More></Head>
      {!h.jobs.loading && h.ready.length === 0 && working.length === 0 && <p className="text-[15px] text-[var(--w-ink-2)]">Nothing waiting for {vaPossessive} approval.</p>}
      <ul className="divide-y divide-[var(--w-line)]">
        {h.ready.slice(0, 3).map((j) => (
          <li key={j.job_id}>
            {/* a short title (the one piece's own title, else the job's on one line, whole on hover)
                and one action; how many wait only when more than one does (12-05 owner walk) */}
            <button
              type="button"
              onClick={() => setPeek(j.job_id)}
              onMouseEnter={() => { void JobPeek.preload(); }}
              onPointerDown={() => { void JobPeek.preload(); }}
              onFocus={() => { void JobPeek.preload(); }}
              className="row -mx-2 flex w-[calc(100%+16px)] items-center gap-3 px-2 py-2 text-left"
              title={jobTitle(j.text)}
              data-testid="assist-mod-row"
            >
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
        <Link prefetch={false}
          href="/assist?tab=working"
          className="row -mx-2 mt-3 flex items-center justify-between gap-2 border-t border-[var(--w-line)] px-2 pt-3 pb-1 text-[14px] text-[var(--w-ink-2)]"
        >
          <span className="flex items-center gap-2"><span className="pulse-dot" aria-hidden />{working.length} jobs running</span>
          <span className="more-link shrink-0">View all</span>
        </Link>
      )}
      {job && <JobPeek job={job} onClose={() => setPeek(null)} onJob={() => h.jobs.retry()} />}
    </div>
  );
}
