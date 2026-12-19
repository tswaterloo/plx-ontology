"use client";

import { Check, SlidersHorizontal, X } from "@/lib/icons";
import { usePathname, useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useRef, useState } from "react";
import { fastLazy } from "@/lib/fast-lazy";
import { useAuth } from "@/components/auth";
import type { TileEntry } from "@/components/insights/dashboard";
import { predictedCanvasIds } from "@/components/insights/canvas-predict";
import { ChartSkeleton } from "@/components/charts/chart-skeleton";
import { LoadProblem } from "@/components/ui/notice";
import { PageIntro } from "@/components/ui/page-intro";
import { Pending } from "@/components/ui/skeleton";
import { SidebarPinButton } from "@/components/ui/sidebar-pin-button";
import { Toolbar } from "@/components/ui/toolbar";
import { useMe } from "../../_core/data";
import { cn } from "@/lib/cn";
import { ApiError } from "@/lib/errors";
import { getInsights, keepInsights, keptInsights, saveInsightLayout, streamInsights } from "@/lib/api";
import { noticeKind, plainError } from "@/lib/errors";
import { onViewingAs, viewingAs } from "@/lib/view-as";
import type { InsightList, InsightResult } from "@/lib/types";

const InsightsDashboard = fastLazy(() => import("@/components/insights/dashboard").then((m) => m.InsightsDashboard));
const loadInsightsDashboard = () => InsightsDashboard.preload();

function InsightsSidebarPin({ label }: { label: string }) {
  const { state } = useAuth();
  const authMe = state.status === "signed-in" ? state.me : null;
  const pathname = usePathname() || "/insights";
  const searchParams = useSearchParams();
  const qs = searchParams.toString();
  const href = qs ? `${pathname}?${qs}` : pathname;
  if (!authMe || !href) return null;
  return (
    <SidebarPinButton
      id={`insight-view:${href}`}
      label={label}
      href={href}
      kind="insight"
      iconOnly
      testId="pin-page"
      className="!h-[34px] !w-[34px] max-lg:hidden"
    />
  );
}

/** Insights: executive curated canvas, interactive ontology lineage map, and monitors & quality telemetry. */
function InsightsPageInner() {
  const me = useMe();
  const params = useSearchParams();
  const initialFocusId = params.get("i");
  const [vaKey, setVaKey] = useState<string>(() => viewingAs()?.key ?? "");
  useEffect(() => onViewingAs(() => setVaKey(viewingAs()?.key ?? "")), []);
  // what the last visit showed is drawn at once; the one request below then replaces it
  const [data, setData] = useState<InsightList | null>(() => keptInsights()?.list ?? null);
  const [feed, setFeed] = useState<Record<string, TileEntry> | undefined>(() => {
    const k = keptInsights();
    return k ? Object.fromEntries(Object.entries(k.tiles).map(([id, result]) => [id, { result }])) : undefined;
  });
  const [streaming, setStreaming] = useState(true);
  const [error, setError] = useState<unknown>(null);
  const [round, setRound] = useState(0);
  const [editing, setEditing] = useState(false);
  useEffect(() => {
    if (vaKey || (data && !data.saving)) setEditing(false);
  }, [vaKey, data]);
  const retry = useCallback(() => setRound((n) => n + 1), []);
  // what the stream has read so far, so an arrangement is kept with the tiles already drawn
  const latest = useRef<{ list: InsightList | null; tiles: Record<string, InsightResult> }>({ list: null, tiles: {} });
  const [problem, setProblem] = useState<string | null>(null);
  /** Keep the person's own order and the charts they took off: shown at once, then as the server kept it. */
  const arrange = useCallback(async (order: string[], hidden: string[]) => {
    setProblem(null);
    const before = latest.current.list;
    try {
      const got = await saveInsightLayout(order, hidden);
      latest.current.list = got;
      setData(got);
      // a chart added back has nothing in this page's feed: it reads its own stored value
      setFeed((f) => (f ? { ...f, ...Object.fromEntries(got.items.filter((i) => !f[i.id]).map((i) => [i.id, { later: true } as TileEntry])) } : f));
      keepInsights(got, latest.current.tiles);
    } catch (e) {
      latest.current.list = before;
      setProblem(plainError(e));
    }
  }, []);
  useEffect(() => {
    const ctl = new AbortController();
    const kept = keptInsights();
    if (vaKey) {
      setData(kept?.list ?? null);
      setFeed(kept ? Object.fromEntries(Object.entries(kept.tiles).map(([id, result]) => [id, { result }])) : undefined);
    }
    setError(null);
    setStreaming(true);
    let list: InsightList | null = null;
    const tiles: Record<string, InsightResult> = {};
    latest.current.tiles = tiles;
    const fresh = new Set<string>();
    const shown = kept !== undefined;
    const done = (ok: boolean) => {
      const now = latest.current.list ?? list;
      if (ok && now) keepInsights(now, tiles);
      setStreaming(false);
      // a chart the stream never delivered says so instead of reading for ever
      setFeed((f) => {
        if (!f) return f;
        const out = { ...f };
        for (const it of (latest.current.list ?? (list as InsightList | null))?.items ?? []) if (!fresh.has(it.id) && !out[it.id]?.result) out[it.id] = { error: { code: "read_timeout", status: 504 } };
        return out;
      });
    };
    const priorityIds = vaKey ? undefined : predictedCanvasIds(me.roles);
    streamInsights((line) => {
      if ("list" in line) {
        void loadInsightsDashboard();
        list = line.list;
        latest.current.list = line.list;
        setData(line.list);
        setFeed((f) => f ?? {});
      } else if (line.result) {
        tiles[line.id] = line.result;
        fresh.add(line.id);
        setFeed((f) => ({ ...f, [line.id]: { result: line.result } }));
      } else if (line.later) {
        fresh.add(line.id);
        setFeed((f) => ({ ...f, [line.id]: { later: true, ...(line.waiting ? { waiting: true } : {}) } }));
      } else if (line.error) {
        fresh.add(line.id);
        if (line.error.status === 425 || line.error.code === "insight_filling") {
          setFeed((f) => ({ ...f, [line.id]: { later: true, waiting: true } }));
        } else {
          setFeed((f) => ({ ...f, [line.id]: { error: line.error } }));
        }
      }
    }, ctl.signal, priorityIds, round > 0).then(
      () => { if (!ctl.signal.aborted) done(true); },
      (e) => {
        if (ctl.signal.aborted) return;
        if (e instanceof ApiError && e.status === 404) {
          // a server without the one-request dashboard: the list, each chart reads itself
          setFeed(undefined);
          getInsights(ctl.signal).then(setData, (err) => !ctl.signal.aborted && setError(err));
          return;
        }
        if (!list && !shown) setError(e);
        done(false);
      },
    );
    return () => ctl.abort();
  }, [round, vaKey]);

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <Toolbar
        heading
        title="Insights"
        pin={false}
        actions={
          <>
            {data && !vaKey && data.saving ? (
              <button
                title={editing ? "Keep this arrangement" : "Move, resize, add or take off charts on My charts"}
                ref={(el) => {
                  if (!el) return;
                  if (editing) {
                    el.style.setProperty("background", "var(--w-accent)", "important");
                    el.style.setProperty("color", "var(--w-on-accent, #ffffff)", "important");
                  } else {
                    el.style.removeProperty("background");
                    el.style.removeProperty("color");
                  }
                }}
                type="button"
                aria-pressed={editing}
                onClick={() => setEditing((e) => !e)}
                data-testid="customize-layout-toggle"
                className={cn(
                  "inline-flex h-7 items-center gap-1.5 rounded-md px-2.5 text-[12.5px] font-medium transition-colors cursor-pointer",
                  editing
                    ? "btn-primary !bg-[var(--w-accent)] !text-white hover:opacity-90"
                    : "border border-border bg-surface text-muted hover:border-border-strong hover:bg-hover hover:text-fg",
                )}
              >
                {editing ? (
                  <>
                    <Check className="size-3.5 shrink-0" strokeWidth={2.2} aria-hidden />
                    Done
                  </>
                ) : (
                  <>
                    <SlidersHorizontal className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                    {/* on a phone the icon alone (its title says it): the header's search stays on screen */}
                    <span className="max-sm:sr-only">Customize layout</span>
                  </>
                )}
              </button>
            ) : null}
            <InsightsSidebarPin label="Insights" />
          </>
        }
      />
      <PageIntro path="/insights" />
      <div className="w-full px-4 py-4 lg:px-6">
        {error ? (
          <LoadProblem message={plainError(error)} busy={noticeKind(error) === "busy"} onRetry={retry} />
        ) : data ? (
          <>
            {problem && (
              <div
                role="alert"
                data-testid="insights-problem-banner"
                className="mb-3 flex items-center justify-between gap-3 rounded-lg border border-late/30 bg-late/10 px-3 py-2 text-[13px] text-late"
              >
                <span className="min-w-0 flex-1">{problem}</span>
                <button
                  type="button"
                  onClick={() => setProblem(null)}
                  aria-label="Dismiss error"
                  data-testid="dismiss-insights-problem"
                  className="inline-flex size-6 shrink-0 items-center justify-center rounded-md text-late/80 transition-colors hover:bg-late/15 hover:text-late cursor-pointer"
                >
                  <X className="size-3.5" strokeWidth={2} aria-hidden />
                </button>
              </div>
            )}
            <InsightsDashboard
              roles={vaKey ? undefined : me.roles}
              list={data}
              onChanged={retry}
              feed={feed}
              streaming={streaming}
              onArrange={!vaKey && data.saving ? arrange : undefined}
              editing={!vaKey && editing}
              onEditingChange={setEditing}
              initialFocusId={initialFocusId}
              portRequest={params.get("port") === "1"}
            />
          </>
        ) : (
          <div aria-busy data-testid="insights-skeleton" className="space-y-4">
            {/* Workspace tabs + Genie One Command Strip shimmer (matches final dimensions for zero layout shift) */}
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="skeleton h-8 w-80 rounded-lg" />
              <div className="flex items-center gap-1.5">
                <div className="skeleton h-7 w-16 rounded-md" />
                <div className="skeleton h-7 w-20 rounded-md" />
                <div className="skeleton h-7 w-24 rounded-md" />
              </div>
            </div>
            <div className="rounded-xl border border-border bg-surface/75 px-3.5 py-3 space-y-2.5">
              <div className="flex flex-wrap items-center gap-2">
                <div className="skeleton h-8 w-52 rounded-lg" />
                <div className="skeleton h-8 min-w-[220px] flex-1 rounded-lg" />
                <div className="skeleton h-8 w-24 rounded-lg" />
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                <div className="skeleton h-6 w-20 rounded-md" />
                <div className="skeleton h-6 w-40 rounded-md" />
                <div className="skeleton h-6 w-44 rounded-md" />
                <div className="skeleton h-6 w-36 rounded-md" />
              </div>
            </div>
            <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
              {[
                { span: 4, h: "min-h-[268px]" },
                { span: 4, h: "min-h-[268px]" },
                { span: 4, h: "min-h-[268px]" },
                { span: 6, h: "min-h-[312px]" },
                { span: 6, h: "min-h-[312px]" },
                { span: 12, h: "min-h-[328px]" },
              ].map(({ span, h }, i) => (
                <div
                  key={i}
                  className={cn(
                    "flex flex-col justify-between rounded-xl border border-border bg-surface p-4",
                    h,
                    span === 4 ? "lg:col-span-4" : span === 6 ? "lg:col-span-6" : "lg:col-span-12",
                  )}
                >
                  <div className="space-y-2">
                    <div className="flex items-center justify-between gap-2">
                      <div className="skeleton h-3.5 w-2/5 rounded" />
                      <div className="skeleton h-5 w-16 rounded-md" />
                    </div>
                    <div className="skeleton h-6 w-1/3 rounded" />
                  </div>
                  <div className="my-3 flex-1">
                    <ChartSkeleton />
                  </div>
                  <div className="flex items-center justify-between gap-2 border-t border-border/60 pt-2.5">
                    <div className="skeleton h-6 w-28 rounded-md" />
                    <div className="skeleton h-6 w-36 rounded-md" />
                  </div>
                </div>
              ))}
            </div>
            <Pending label="Reading your charts" />
          </div>
        )}
      </div>
    </div>
  );
}

export default function InsightsPage() {
  return (
    <Suspense fallback={null}>
      <InsightsPageInner />
    </Suspense>
  );
}
