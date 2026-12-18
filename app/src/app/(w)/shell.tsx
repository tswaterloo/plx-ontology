"use client";

// The shell: a crystal-clear refractive Liquid Glass sidebar (@zakisheriff/liquid-glass Snell's-law
// squircle bevel + baked specular rim), calm work canvas, and unified Cmd+K search.
import { ChevronDown, ChevronRight, ChevronsLeft, ChevronsRight, Mail, MessageSquareText, MessageSquareWarning, PanelLeft, Pin, Search, Server, Workflow, X } from "@/lib/icons";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { createContext, memo, Suspense, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { RequireAuth, useAuth } from "@/components/auth";
import { FeedbackProvider, useFeedbackDialog } from "@/components/feedback-dialog";
import { fastLazy } from "@/lib/fast-lazy";
import { hasTeamGrant, isOpsReader } from "@/components/shell-access";
import { unpinPage, usePins } from "@/lib/pins";
import { useSaved } from "@/lib/saved";
import { unpinFromSidebar, useSidebarPins, type SidebarPinKind } from "@/lib/sidebar-pins";
import { onViewingAs, viewingAs, type ViewingAs } from "@/lib/view-as";
import { cancelPrefetchRecords, getAssistJobs, getAutopilotDrafts, getHomeNeeds, getSidebar, markShellHydrated, peekFresh, peekSessionFresh, prefetchRecord, prefetchRouteData, shouldSkipPrefetch, suggest, type AssistJobs, type DraftList } from "@/lib/api";
import { HOVER_PREFETCH_MS } from "@/lib/prefetch";
import { plainError } from "@/lib/errors";
import { resetReady, watchReady } from "@/lib/ready";
import type { HomeNeeds, SidebarResponse } from "@/lib/types";
import { useLoad } from "../(main)/live";
import { GLASS_PRESETS, LiquidGlidePill, useGlass } from "./glass";
import { prefersReducedMotion } from "@/lib/liquid-glass-optics";
import { formatPersonName } from "@/lib/format";
import { Backdrop } from "./backdrop";
import { ChartBar, ChatCircleText, FileText as FileGlyph, House, Pulse, Tray, UsersThree } from "@/lib/nav-icons";
import { useMe } from "../_core/data";

export { buildFreshnessNotice } from "./shell-admin-alarm";
export { isAllowedInViewAs } from "./shell-view-as-gate";

const SearchSheet = fastLazy(() => import("./search-sheet").then((m) => m.SearchSheet));
const RecordSheet = fastLazy(() => import("./record-sheet").then((m) => m.RecordSheet));
const loadSearchSheet = () => SearchSheet.preload();
const loadRecordSheet = () => RecordSheet.preload();
const LazyDesktopBridge = fastLazy(() => import("@/components/desktop-bridge").then((m) => m.DesktopBridge));
const LazyViewAsBar = fastLazy(() => import("@/components/view-as").then((m) => m.ViewAsBar));
const LazyShellAdminAlarm = fastLazy(() => import("./shell-admin-alarm").then((m) => m.ShellAdminAlarm));
const AccountMenuPopup = fastLazy(() => import("./shell-account-menu").then((m) => m.AccountMenuPopup));
const SidebarArtifacts = fastLazy(() => import("./sidebar-artifacts").then((m) => m.SidebarArtifacts));
/** Where the sidebar keeps whether the list of the person's artifacts under Artifacts is open. */
const ARTIFACTS_OPEN_KEY = "w.side.artifacts.open";
const ViewAsGateActive = fastLazy(() => import("./shell-view-as-gate").then((m) => m.ViewAsGateActive));

function DesktopBridgeGate() {
  const [active, setActive] = useState(false);
  useEffect(() => {
    const d = (window as unknown as { plxDesktop?: { app?: unknown; notify?: unknown; onMenu?: unknown } }).plxDesktop;
    if (d && d.app === true && typeof d.notify === "function" && typeof d.onMenu === "function") {
      setActive(true);
    }
  }, []);
  return active ? <LazyDesktopBridge /> : null;
}

function ViewAsBarGate() {
  const [hasVa, setHasVa] = useState(false);
  useEffect(() => {
    const sync = () => setHasVa(Boolean(viewingAs()));
    sync();
    return onViewingAs(sync);
  }, []);
  return hasVa ? <LazyViewAsBar /> : null;
}

export type Tell = { text: string; undo?: () => void | Promise<void>; action?: { label: string; href: string } };
type Ctx = { tell: (t: Tell) => void; openRecord: (h: string, page?: string | null) => void; search: () => void };
const C = createContext<Ctx>({ tell: () => {}, openRecord: () => {}, search: () => {} });
export const useW = () => useContext(C);

type Place = { href: string; label: string; icon: React.ComponentType<{ className?: string; weight?: "duotone" | "fill" | "regular"; strokeWidth?: number }>; tone: string; count?: "home" | "assist"; match?: (path: string, q: URLSearchParams) => boolean };
/** One flat list of the core destinations: Home, Ask, Assist, Insights, Artifacts (the library of
 *  everything made in Ask and shared), Team, Admin. Workspaces (/quotes, /quality, /meetings) stay
 *  reachable via Cmd+K, Home cards, and Ask Tools. */
const GROUPS: { label: string | null; collapsible?: boolean; items: Place[] }[] = [
  { label: null, items: [
    { href: "/", label: "Home", tone: "home", icon: House, count: "home", match: (p) => p === "/" },
    { href: "/ask", label: "Ask", tone: "ask", icon: ChatCircleText },
    { href: "/assist", label: "Assist", tone: "assist", icon: Tray, count: "assist" },
    { href: "/insights", label: "Insights", tone: "insights", icon: ChartBar },
    { href: "/artifacts", label: "Artifacts", tone: "docs", icon: FileGlyph, match: (p) => p === "/artifacts" || p.startsWith("/shared") },
    { href: "/team", label: "Team", tone: "team", icon: UsersThree },
    { href: "/ops", label: "Admin", tone: "ops", icon: Pulse, match: (p) => p === "/ops" || p === "/data-health" || p === "/feedback" || p === "/notes" },
  ] },
];
const NAV = GROUPS.flatMap((g) => g.items);
/** The sidebar's Ask while on Ask: a new chat (``/ask`` reads ``new=1``, starts one and drops the param). */
export const ASK_NEW_CHAT_HREF = "/ask?new=1";

function useVisibleGroups() {
  const { state: authState } = useAuth();
  const [hydrated, setHydrated] = useState(false);
  const [va, setVa] = useState<ViewingAs | null>(null);
  useEffect(() => {
    setHydrated(true);
    setVa(viewingAs());
    return onViewingAs(() => setVa(viewingAs()));
  }, []);
  const authMe = hydrated && authState.status === "signed-in" ? authState.me : null;
  const canTeam = !va && !!(authMe && (hasTeamGrant(authMe) || isOpsReader(authMe) || authMe.owner));
  const canOps = !va && isOpsReader(authMe);
  const canFeedbackAdmin = !va && !!authMe?.feedback_admin;
  const VIEW_AS_UNSUPPORTED_NAV = useMemo(() => new Set(["/ask", "/artifacts", "/quality", "/quotes"]), []);
  const visibleGroups = useMemo<{ label: string | null; collapsible?: boolean; items: Place[] }[]>(() => GROUPS.map((g) => ({
    ...g,
    items: g.items.flatMap((p): Place[] => {
      if (va && VIEW_AS_UNSUPPORTED_NAV.has(p.href)) return [];
      if (p.href === "/team") return canTeam ? [p] : [];
      if (p.href === "/ops") {
        if (canOps) return [p];
        if (canFeedbackAdmin) return [{ href: "/feedback", label: "Feedback triage", tone: "ops", icon: Pulse }];
        return [];
      }
      return [p];
    }),
  })).filter((g) => g.items.length > 0), [va, VIEW_AS_UNSUPPORTED_NAV, canTeam, canOps, canFeedbackAdmin]);
  return { visibleGroups, visibleNav: useMemo(() => visibleGroups.flatMap((g) => g.items), [visibleGroups]), hydrated, va, authMe };
}

/** Initials in a colour picked from the name, so a person looks the same everywhere. */
/** A person's initials: a small neutral-stone monogram, the same everywhere (no colour per person). */
export function Avatar({ name, size = 20 }: { name: string; size?: 20 | 24 | 32 }) {
  const stripped = name.replace(/\s*\([^)]*@[^)]*\)\s*/g, " ").replace(/\s*<[^>]*@[^>]*>\s*/g, " ").trim();
  const clean = formatPersonName(stripped || name) || "?";
  const parts = clean.replace(/[^A-Za-z0-9\s._-]+/g, " ").split(/[\s._-]+/).filter(Boolean);
  const initials = parts.length === 0 ? "?" : parts.length === 1 ? parts[0].slice(0, 2).toUpperCase() : `${parts[0][0]}${parts[parts.length - 1][0]}`.toUpperCase();
  return <span aria-hidden className={`avatar av-${size}`}>{initials}</span>;
}

/** True when a sender is a company, a shared mailbox or a system rather than a person (it then
 *  gets the mark of where it came from, never a person's monogram). */
export function isOrgName(raw: string): boolean {
  const n = raw.replace(/@.*/, "").trim();
  if (!n) return true;
  if (/^[a-z]+(\.[a-z]+)?$/.test(n)) return false; // maria, john.smith
  if (n.length >= 4 && n === n.toUpperCase() && /[A-Z]/.test(n)) return true; // FURGENICS
  if (/[&/]|\b(llc|inc|ltd|limited|corp|co|company|gmbh|plc|group|services|logistics|packaging|chemicals?|international|industries|trading|accounting|support|team|warehouse|sales|billing|orders|info|noreply|no-reply|resorts?|hotel|spa|club|textiles?|soaps?|labs?|workflows?|notifications?|alerts?|bot|system|automation|mission control|planner|portal)\b/i.test(n)) return true;
  if (/^[a-z0-9]+(-[a-z0-9]+)+$/.test(n)) return true; // dsm-firmenich
  return false;
}

/** Who sent something: a person's monogram, or for a company or system the mark of its channel. */
export function Who({ name, channel }: { name: string | null | undefined; channel?: "mail" | "teams" | "system" | "assist" }) {
  if (name && !isOrgName(name)) return <Avatar name={name} />;
  const I = channel === "teams" ? MessageSquareText : channel === "system" ? Server : channel === "assist" ? Workflow : Mail;
  return <span aria-hidden className="who-glyph"><I className="size-[15px]" strokeWidth={1.9} /></span>;
}

const HOME_DECISIONS_KEY = "workbench.home.decisions.v1";
const HOME_COUNTS_EVENT = "workbench:home-counts";
const ASSIST_READY_KEY = "workbench.assist.ready.v1";
const ASSIST_COUNTS_EVENT = "workbench:assist-counts";
export const ASSIST_FOCUS_NEEDS_EVENT = "workbench:assist-focus-needs";

/** Publish the exact Home Decisions count (replies + tasks, matching the Decisions header on Home)
 *  so the sidebar badge stays consistent across reloads and route switches without oscillating. */
export function publishHomeDecisions(vaKey: string, count: number): void {
  if (typeof window === "undefined") return;
  try {
    sessionStorage.setItem(`${HOME_DECISIONS_KEY}:${vaKey}`, JSON.stringify({ n: count, at: Date.now() }));
  } catch { /* ignore private window */ }
  window.dispatchEvent(new CustomEvent(HOME_COUNTS_EVENT, { detail: { va: vaKey, home: count } }));
}

function readStoredHomeDecisions(vaKey: string): number | undefined {
  if (typeof window === "undefined") return undefined;
  try {
    const raw = sessionStorage.getItem(`${HOME_DECISIONS_KEY}:${vaKey}`);
    if (!raw) return undefined;
    const parsed = JSON.parse(raw) as { n?: unknown; at?: unknown };
    if (typeof parsed.n === "number" && typeof parsed.at === "number" && Date.now() - parsed.at < 2 * 60_000) {
      return parsed.n;
    }
  } catch { /* ignore */ }
  return undefined;
}

/** Publish the exact Assist "Needs you" count so the sidebar badge updates in 0ms on load,
 *  dismiss, snooze, approve, undo, and View-As switches instead of staying stuck on stale /api/sidebar counts. */
export function publishAssistReady(vaKey: string, count: number): void {
  if (typeof window === "undefined") return;
  try {
    sessionStorage.setItem(`${ASSIST_READY_KEY}:${vaKey}`, JSON.stringify({ n: count, at: Date.now() }));
  } catch { /* ignore private window */ }
  window.dispatchEvent(new CustomEvent(ASSIST_COUNTS_EVENT, { detail: { va: vaKey, assist: count } }));
}

function readStoredAssistReady(vaKey: string): number | undefined {
  if (typeof window === "undefined") return undefined;
  try {
    const raw = sessionStorage.getItem(`${ASSIST_READY_KEY}:${vaKey}`);
    if (!raw) return undefined;
    const parsed = JSON.parse(raw) as { n?: unknown; at?: unknown };
    if (typeof parsed.n === "number" && typeof parsed.at === "number" && Date.now() - parsed.at < 2 * 60_000) {
      return parsed.n;
    }
  } catch { /* ignore */ }
  return undefined;
}

const ADMIN_ALARM_PATHS = ["/ops", "/data-health", "/feedback", "/notes", "/trust"];

function ShellAdminAlarm() {
  const path = usePathname() ?? "/";
  const isAdmin = ADMIN_ALARM_PATHS.some((p) => path === p || path.startsWith(`${p}/`));
  return isAdmin ? <LazyShellAdminAlarm /> : null;
}

const ViewAsPicker = fastLazy(() => import("@/components/view-as-picker").then((m) => m.default));

/** The sidebar: every place in the company one click away, in four groups, with plain counts that
 *  use the same rules as the pages they lead to. It folds to a rail of icons (remembered). */
function Sidebar({ rail, onFold, mobileOpen, onCloseMobile }: { rail: boolean; onFold: () => void; mobileOpen: boolean; onCloseMobile: () => void }) {
  const path = usePathname();
  const q = useSearchParams();
  // the rail over the sculpted wallpaper: crystal Snell's-law refraction + prismatic RGB edge dispersion
  const glass = useGlass<HTMLElement>({
    ...GLASS_PRESETS.sidebar,
    bezel: 22,
    thickness: 28,
    ior: 1.54,
    dispersion: 0.28,
    strength: 1.0,
  });
  const sideScrollRef = useRef<HTMLDivElement | null>(null);
  const accountBtnRef = useRef<HTMLButtonElement | null>(null);
  const [accountOpen, setAccountOpen] = useState(false);
  const closeAccount = useCallback((restoreFocus = false) => {
    setAccountOpen(false);
    if (restoreFocus) accountBtnRef.current?.focus();
  }, []);
  const { search } = useW();
  const me = useMe();
  const { signOut } = useAuth();
  const { visibleGroups, hydrated, va, authMe } = useVisibleGroups();
  const feedback = useFeedbackDialog();
  const router = useRouter();
  const [viewAsOpen, setViewAsOpen] = useState(false);
  // Use lightweight /api/sidebar (already prefetched by EARLY_READS_SCRIPT, ~3KB) for badge counts
  // instead of downloading 810KB /api/autopilot/drafts + 137KB /api/home/needs on every route.
  const sidebar = useLoad(
    (s) => (va ? Promise.resolve(null) : getSidebar(s).catch(() => null)),
    [va?.key],
  );
  const sbCounts = sidebar.data as (SidebarResponse & { home_decisions?: number | null; assist_ready?: number | null }) | null;
  const hasServerCounts = !va && sbCounts?.home_decisions != null && sbCounts?.assist_ready != null;
  const needFallback = Boolean(va) || (!sidebar.loading && !hasServerCounts);
  const onHome = path === "/";
  const onHomeOrQuality = onHome || path.startsWith("/quality");
  const onAssist = path.startsWith("/assist");
  // Keep fallback loads sticky across route changes so navigating off / never clears sidebar counts.
  const [seenHome, setSeenHome] = useState(onHomeOrQuality);
  const [seenAssist, setSeenAssist] = useState(onAssist);
  useEffect(() => {
    if (onHomeOrQuality) setSeenHome(true);
    if (onAssist) setSeenAssist(true);
  }, [onHomeOrQuality, onAssist]);
  // While on `/`, Home itself fetches `/api/home/needs` and publishes the exact count via
  // `publishHomeDecisions`, so Sidebar never fires a competing `/api/home/needs` fetch.
  const needsFallbackKey = needFallback ? (onHome ? "on-home" : seenHome || !!va ? "hq" : "other") : "srv";
  const jobsFallbackKey = needFallback ? (seenHome || seenAssist ? "hqa" : "other") : "srv";
  const draftsFallbackKey = needFallback ? (seenAssist ? "a" : "other") : "srv";
  const needs = useLoad(
    (s) => {
      if (hasServerCounts) return Promise.resolve(null as HomeNeeds | null);
      const cached = peekFresh<HomeNeeds>("/api/home/needs") ?? peekSessionFresh<HomeNeeds>("/api/home/needs", 300_000);
      if (cached) return Promise.resolve(cached);
      if (onHome) return Promise.resolve(null as HomeNeeds | null);
      if (needFallback && (va || seenHome)) return getHomeNeeds(s);
      return Promise.resolve(null as HomeNeeds | null);
    },
    [va?.key, needsFallbackKey],
  );
  const jobs = useLoad(
    (s) => {
      if (viewingAs() || hasServerCounts) return Promise.resolve(null as AssistJobs | null);
      const cached = peekFresh<AssistJobs>("/api/assist/jobs") ?? peekSessionFresh<AssistJobs>("/api/assist/jobs", 300_000);
      if (cached) return Promise.resolve(cached);
      if (needFallback && (seenHome || seenAssist)) return getAssistJobs(s);
      return Promise.resolve(null as AssistJobs | null);
    },
    [va?.key, jobsFallbackKey],
  );
  const drafts = useLoad(
    (s) => {
      if (viewingAs() || hasServerCounts) return Promise.resolve(null as DraftList | null);
      const cached = peekFresh<DraftList>("/api/autopilot/drafts");
      if (cached) return Promise.resolve(cached);
      if (needFallback && seenAssist) return getAutopilotDrafts(s);
      return Promise.resolve(null as DraftList | null);
    },
    [va?.key, draftsFallbackKey],
  );
  // Persist last known non-null counts per viewer key so badge counts stay consistent across all routes
  // and never oscillate between Decisions (replies + tasks) and Batch holds across reloads.
  const vaScope = va?.key ?? "";
  const [publishedHome, setPublishedHome] = useState<{ va: string; n?: number }>(() => ({
    va: vaScope,
    n: readStoredHomeDecisions(vaScope),
  }));
  const [publishedAssist, setPublishedAssist] = useState<{ va: string; n?: number }>(() => ({
    va: vaScope,
    n: readStoredAssistReady(vaScope),
  }));
  useEffect(() => {
    setPublishedHome({ va: vaScope, n: readStoredHomeDecisions(vaScope) });
    setPublishedAssist({ va: vaScope, n: readStoredAssistReady(vaScope) });
    const onHomeCounts = (e: Event) => {
      const detail = (e as CustomEvent<{ va?: string; home?: number }>).detail;
      if (detail && detail.va === vaScope && typeof detail.home === "number") {
        setPublishedHome({ va: vaScope, n: detail.home });
      }
    };
    const onAssistCounts = (e: Event) => {
      const detail = (e as CustomEvent<{ va?: string; assist?: number }>).detail;
      if (detail && detail.va === vaScope && typeof detail.assist === "number") {
        setPublishedAssist({ va: vaScope, n: detail.assist });
      }
    };
    window.addEventListener(HOME_COUNTS_EVENT, onHomeCounts);
    window.addEventListener(ASSIST_COUNTS_EVENT, onAssistCounts);
    return () => {
      window.removeEventListener(HOME_COUNTS_EVENT, onHomeCounts);
      window.removeEventListener(ASSIST_COUNTS_EVENT, onAssistCounts);
    };
  }, [vaScope]);
  const [keptCounts, setKeptCounts] = useState<{ va: string; home?: number; assist?: number }>({ va: "" });
  const needsDecisions = needs.data?.items
    ? needs.data.items.length
    : undefined;
  const exactHome = publishedHome.va === vaScope && publishedHome.n !== undefined
    ? publishedHome.n
    : needsDecisions;
  const exactAssist = publishedAssist.va === vaScope && publishedAssist.n !== undefined
    ? publishedAssist.n
    : undefined;
  const liveHome = exactHome !== undefined ? exactHome : sbCounts?.home_decisions ?? undefined;
  const liveAssist =
    exactAssist !== undefined
      ? exactAssist
      : sbCounts?.assist_ready ??
        (jobs.data?.jobs || drafts.data?.items
          ? (jobs.data?.jobs?.filter((j) => j.pieces.some((p) => p.status === "prepared" && !p.decision)).length ?? 0) +
            (drafts.data?.items?.filter((i) => i.kind === "reply" || i.kind === "your_call").length ?? 0)
          : undefined);
  useEffect(() => {
    setKeptCounts((prev) => {
      if (prev.va !== vaScope) {
        return { va: vaScope, home: liveHome, assist: liveAssist };
      }
      const nextHome = liveHome !== undefined ? liveHome : prev.home;
      const nextAssist = liveAssist !== undefined ? liveAssist : prev.assist;
      if (nextHome === prev.home && nextAssist === prev.assist) return prev;
      return { va: vaScope, home: nextHome, assist: nextAssist };
    });
  }, [vaScope, liveHome, liveAssist]);
  const hoverTimers = useRef<Map<string, ReturnType<typeof setTimeout>>>(new Map());
  const prefetchedRoutes = useRef<Set<string>>(new Set());
  useEffect(() => {
    prefetchedRoutes.current.clear();
  }, [vaScope]);
  useEffect(() => {
    const timers = hoverTimers.current;
    return () => {
      for (const t of timers.values()) clearTimeout(t);
      timers.clear();
    };
  }, []);
  const prefetchOnce = useCallback((href: string) => {
    const route = href.split(/[?#]/)[0] || "/";
    if (prefetchedRoutes.current.has(route)) return;
    prefetchedRoutes.current.add(route);
    try {
      router.prefetch(href);
    } catch {
      // ignore prefetch errors in tests/offline
    }
  }, [router]);
  const warmLink = useCallback((href: string, immediateData: boolean) => {
    if (shouldSkipPrefetch()) return;
    if (href.split(/[?#]/)[0] === path) return;
    const timers = hoverTimers.current;
    const prev = timers.get(href);
    if (prev !== undefined) {
      clearTimeout(prev);
      timers.delete(href);
    }
    if (immediateData) {
      prefetchOnce(href);
      prefetchRouteData(href);
      return;
    }
    // Debounce route/RSC prefetch while sweeping the cursor along the sidebar so quick pass-overs send 0 wire bytes
    timers.set(
      href,
      setTimeout(() => {
        timers.delete(href);
        prefetchOnce(href);
        prefetchRouteData(href);
      }, HOVER_PREFETCH_MS),
    );
  }, [path, prefetchOnce]);
  const stopWarmLink = useCallback((href: string) => {
    const t = hoverTimers.current.get(href);
    if (t !== undefined) {
      clearTimeout(t);
      hoverTimers.current.delete(href);
    }
  }, []);
  const resolvedHome = liveHome !== undefined ? liveHome : keptCounts.va === vaScope ? keptCounts.home : undefined;
  const resolvedAssist = liveAssist !== undefined ? liveAssist : keptCounts.va === vaScope ? keptCounts.assist : undefined;
  const count = {
    home: hydrated && resolvedHome ? resolvedHome : undefined,
    assist: hydrated && resolvedAssist ? resolvedAssist : undefined,
  };
  const savedItems = useSaved();
  const { pins: rawPins, defaults: pinsAreDefaults } = usePins(authMe);
  const pinReaderKey = authMe?.principal ?? null;
  const { pins: sidebarPins } = useSidebarPins(pinReaderKey);
  const fixedHrefs = useMemo(() => new Set(NAV.map((n) => n.href.split("?")[0])), []);
  const shownPins = useMemo(() => {
    if (!hydrated || va) return [] as { id: string; href: string; label: string; kind: SidebarPinKind }[];
    const merged: { id: string; href: string; label: string; kind: SidebarPinKind }[] = [];
    const seen = new Set<string>();
    for (const p of sidebarPins) {
      if (seen.has(p.href)) continue;
      seen.add(p.href);
      merged.push({ id: p.id, href: p.href, label: p.label, kind: p.kind });
    }
    const legacy = pinsAreDefaults ? rawPins.filter((p) => !fixedHrefs.has(p.href.split("?")[0])) : rawPins;
    for (const p of legacy) {
      if (seen.has(p.href)) continue;
      seen.add(p.href);
      const kind: SidebarPinKind = p.href.startsWith("/insights")
        ? "insight"
        : p.href.startsWith("/ask")
          ? "ask"
          : p.href.startsWith("/assist")
            ? "workflow"
            : "view";
      merged.push({ id: `legacy:${p.href}`, href: p.href, label: p.label, kind });
    }
    return merged.slice(0, 10);
  }, [hydrated, va, sidebarPins, rawPins, pinsAreDefaults, fixedHrefs]);
  const currentHref = q.toString() ? `${path}?${q.toString()}` : path;
  const on = (p: Place) => (p.match ? p.match(path, q) : path === p.href || path.startsWith(p.href + "/"));
  const effectiveRail = rail && !mobileOpen;
  // the artifacts list: expanded, signed in, not viewing as someone (Artifacts is not served then)
  const [artifactsShape, setArtifactsShape] = useState("");
  // the list of the person's artifacts under Artifacts (SidebarArtifacts): open unless they closed it
  const [artifactsOpen, setArtifactsOpen] = useState(true);
  useEffect(() => {
    try {
      if (window.localStorage.getItem(ARTIFACTS_OPEN_KEY) === "0") setArtifactsOpen(false);
    } catch {
      // storage refused (a private window): the list stays open
    }
  }, []);
  const toggleArtifacts = useCallback(() => {
    setArtifactsOpen((v) => {
      try {
        window.localStorage.setItem(ARTIFACTS_OPEN_KEY, v ? "0" : "1");
      } catch {
        // not kept: this session only
      }
      return !v;
    });
  }, []);
  const artifactsListed = !effectiveRail && hydrated && !va && !!authMe && visibleGroups.some((g) => g.items.some((p) => p.href === "/artifacts"));
  const [collapsedGroups, setCollapsedGroups] = useState<Record<string, boolean>>({});
  const toggleGroup = useCallback((key: string) => {
    setCollapsedGroups((prev) => ({ ...prev, [key]: !prev[key] }));
  }, []);
  const collapsedKey = Object.entries(collapsedGroups)
    .filter(([, v]) => v)
    .map(([k]) => k)
    .sort()
    .join(",");
  const [railTip, setRailTip] = useState<{ label: string; y: number } | null>(null);
  useEffect(() => {
    if (!effectiveRail) setRailTip(null);
  }, [effectiveRail]);
  const showTip = useCallback((label: string, target: HTMLElement) => {
    if (!effectiveRail) return;
    const r = target.getBoundingClientRect();
    setRailTip({ label, y: Math.round(r.top + r.height / 2) });
  }, [effectiveRail]);
  const hideTip = useCallback(() => setRailTip(null), []);
  return (
    <>
    {mobileOpen && (
      <div
        aria-hidden
        onClick={onCloseMobile}
        className="w-scrim fixed inset-0 z-[55] bg-[var(--w-scrim)] backdrop-blur-[2px] md:hidden"
      />
    )}
    <nav
      ref={glass}
      aria-label="Workbench"
      data-liquid-glass=""
      data-mobile-open={mobileOpen ? "true" : undefined}
      onMouseLeave={hideTip}
      className={`wn side lg-glass lg-glass--host pt-3.5 pb-3 ${effectiveRail ? "w-[60px] px-2" : "w-[236px] px-3"}`}
    >
      <div className={`flex h-9 items-center ${effectiveRail ? "justify-center" : "justify-between px-2.5"}`}>
        {!effectiveRail && <Link href="/" prefetch={false} onClick={onCloseMobile} className="text-[16px] font-semibold tracking-[-0.02em] text-[var(--w-ink)]">Workbench</Link>}
        <button type="button" onClick={onFold} aria-label={rail ? "Expand the sidebar" : "Fold the sidebar to icons"} title={rail ? "Expand the sidebar" : "Fold the sidebar"} className="side-fold-btn btn btn-quiet btn-sm hidden !h-8 !w-8 justify-center !px-0 md:inline-flex">{rail ? <ChevronsRight className="size-4" /> : <ChevronsLeft className="size-4" />}</button>
        <button type="button" onClick={onCloseMobile} aria-label="Close navigation" title="Close navigation" className="side-close-mobile-btn btn btn-quiet btn-sm inline-flex !h-8 !w-8 justify-center !px-0 md:hidden"><X className="size-4" /></button>
      </div>
      <button
        type="button"
        onClick={() => { onCloseMobile(); search(); }}
        onPointerDown={() => { void loadSearchSheet(); }}
        onFocus={() => { void loadSearchSheet(); }}
        onMouseEnter={(e) => { void loadSearchSheet(); showTip("Search orders, suppliers, files... (⌘K)", e.currentTarget); }}
        onMouseLeave={hideTip}
        aria-label="Search orders, suppliers, files..."
        title="Search orders, suppliers, files... (⌘K)"
        data-testid="sidebar-search-trigger"
        className={`side-search mt-3 ${effectiveRail ? "justify-center" : "px-2.5"}`}
      >
        <Search className="size-4 shrink-0" strokeWidth={2} />
        {!effectiveRail && (
          <>
            <span className="min-w-0 flex-1 truncate text-left text-[13px]">Search orders, suppliers, files...</span>
            <kbd className="shrink-0 text-[12px] font-medium">⌘K</kbd>
          </>
        )}
      </button>
      <div ref={sideScrollRef} data-lg-glide-host="" className="side-scroll relative mt-2 min-h-0 flex-1 space-y-4 overflow-y-auto pt-2 pb-2">
        <LiquidGlidePill
          containerRef={sideScrollRef}
          itemSelector=".nav-a"
          activeSelector='.nav-a[aria-current="page"]'
          axis="vertical"
          variant="sidebar"
          stiffness={520}
          damping={38}
          activeKey={`${currentHref}|${effectiveRail ? "1" : "0"}|${artifactsListed ? `a${artifactsShape}${artifactsOpen ? 1 : 0}` : ""}|${visibleGroups.map((g) => g.items.length).join(",")}|${shownPins.length}|${collapsedKey}`}
        />
        {visibleGroups.map((g) => {
          const groupKey = (g.label ?? "main").toLowerCase();
          const hasActive = g.items.some((p) => on(p));
          const isCollapsed = Boolean(g.collapsible && !effectiveRail && collapsedGroups[groupKey] && !hasActive);
          return (
          <div key={g.label ?? "main"} data-group={groupKey}>
            {g.label && !effectiveRail && (
              g.collapsible ? (
                <button
                  type="button"
                  onClick={() => toggleGroup(groupKey)}
                  aria-expanded={!isCollapsed}
                  data-testid={`nav-group-toggle-${groupKey}`}
                  className="flex w-full cursor-pointer items-center justify-between px-2.5 pb-1 text-[13px] font-semibold text-[var(--w-ink-3)] transition-colors hover:text-[var(--w-ink-2)]"
                >
                  <span>{g.label}</span>
                  {isCollapsed ? <ChevronRight className="size-3.5" aria-hidden /> : <ChevronDown className="size-3.5" aria-hidden />}
                </button>
              ) : (
                <p className="px-2.5 pb-1 text-[13px] font-semibold text-[var(--w-ink-3)]">{g.label}</p>
              )
            )}
            {g.label && effectiveRail && <div aria-hidden className="mx-3 mb-2 h-px bg-[var(--w-line)]" />}
            {!isCollapsed && (
            <ul className="space-y-0.5">
              {g.items.map((p) => {
                const active = on(p);
                const n = p.count ? count[p.count] : undefined;
                const tipText = `${p.label}${n ? ` (${n})` : ""}`;
                return (
                  <li key={p.href} className={p.href === "/artifacts" && artifactsListed ? "relative" : undefined}>
                    <Link
                      // Ask clicked while on Ask starts a new chat, as a chat app's "New chat"
                      // does (owner 12-09); from any other page it opens Ask as it was left
                      href={p.href === "/ask" && path.startsWith("/ask") ? ASK_NEW_CHAT_HREF : p.href}
                      prefetch={false}
                      onClick={() => {
                        hideTip();
                        onCloseMobile();
                        if (p.href === "/assist" && path.startsWith("/assist")) {
                          window.dispatchEvent(new CustomEvent(ASSIST_FOCUS_NEEDS_EVENT));
                        } else if (p.href === "/" && path === "/") {
                          const target = document.querySelector<HTMLElement>('[data-home-needs="true"]');
                          if (target && typeof target.scrollIntoView === "function") {
                            target.scrollIntoView({ behavior: "smooth", block: "start" });
                          }
                        }
                      }}
                      onPointerDown={() => warmLink(p.href, true)}
                      onPointerEnter={(e) => { warmLink(p.href, false); showTip(tipText, e.currentTarget); }}
                      onPointerLeave={() => { stopWarmLink(p.href); hideTip(); }}
                      onFocus={(e) => { warmLink(p.href, true); showTip(tipText, e.currentTarget); }}
                      onBlur={hideTip}
                      aria-current={active ? "page" : undefined}
                      title={effectiveRail ? tipText : undefined}
                      className={`nav-a t-${p.tone} ${effectiveRail ? "justify-center" : "px-2.5"}`}
                    >
                      <p.icon className="nav-ico" weight={active ? "fill" : "duotone"} />
                      {!effectiveRail && <span className="flex-1 truncate">{p.label}</span>}
                      {n ? (effectiveRail ? <span className="nav-dot absolute top-1.5 right-1.5" aria-hidden /> : <span className="nav-n" data-testid={`nav-count-${p.count}`} title={p.count === "home" ? `${n} open in Needs you on Home` : `${n} ready for you to review in Assist`}><span className="nav-dot" aria-hidden />{n}</span>) : null}
                    </Link>
                    {p.href === "/artifacts" && artifactsListed && (
                      <>
                        <button
                          type="button"
                          onClick={toggleArtifacts}
                          aria-expanded={artifactsOpen}
                          aria-label={artifactsOpen ? "Hide your artifacts" : "Show your artifacts"}
                          title={artifactsOpen ? "Hide your artifacts" : "Show your artifacts"}
                          data-testid="sidebar-artifacts-toggle"
                          className="absolute top-[5px] right-1.5 inline-flex size-6 cursor-pointer items-center justify-center rounded-md text-[var(--w-ink-3)] hover:bg-[var(--w-glass-hover)] hover:text-[var(--w-ink)]"
                        >
                          {artifactsOpen ? <ChevronDown className="size-3.5" aria-hidden /> : <ChevronRight className="size-3.5" aria-hidden />}
                        </button>
                        <SidebarArtifacts path={path} open={artifactsOpen} onNavigate={() => { hideTip(); onCloseMobile(); }} onLayout={setArtifactsShape} />
                      </>
                    )}
                  </li>
                );
              })}
            </ul>
            )}
          </div>
          );
        })}
        {shownPins.length > 0 && (
          <div data-group="pinned" data-testid="nav-pinned">
            {!effectiveRail ? <p className="px-2.5 pb-1 text-[13px] font-semibold text-[var(--w-ink-3)]">Pinned</p> : <div aria-hidden className="mx-3 mb-2 h-px bg-[var(--w-line)]" />}
            <ul className="space-y-0.5">
              {shownPins.map((p) => {
                const active = currentHref === p.href;
                const tone =
                  p.kind === "insight"
                    ? "insights"
                    : p.kind === "ask"
                      ? "ask"
                      : p.kind === "workflow"
                        ? "assist"
                        : "home";
                return (
                  <li key={p.href} className="group/pin relative flex items-center">
                    <Link
                      href={p.href}
                      prefetch={false}
                      onClick={onCloseMobile}
                      onPointerEnter={(e) => showTip(p.label, e.currentTarget)}
                      onPointerLeave={hideTip}
                      aria-current={active ? "page" : undefined}
                      title={p.label}
                      data-pin-kind={p.kind}
                      className={`nav-a t-${tone} min-w-0 flex-1 ${effectiveRail ? "justify-center" : "!h-auto min-h-[34px] py-1.5 pr-7 pl-2.5"}`}
                    >
                      {p.kind === "insight" ? (
                        <ChartBar className="nav-ico size-4 shrink-0" weight={active ? "fill" : "duotone"} />
                      ) : p.kind === "ask" ? (
                        <ChatCircleText className="nav-ico size-4 shrink-0" weight={active ? "fill" : "duotone"} />
                      ) : p.kind === "workflow" ? (
                        <Workflow className="nav-ico size-4 shrink-0" strokeWidth={2} />
                      ) : (
                        <Pin className="nav-ico size-4 shrink-0" strokeWidth={2} />
                      )}
                      {!effectiveRail && <span className="min-w-0 flex-1 truncate text-[13.5px] leading-snug">{p.label}</span>}
                    </Link>
                    {!effectiveRail && (
                      <button
                        type="button"
                        onClick={() => {
                          unpinFromSidebar(p.id, pinReaderKey);
                          unpinFromSidebar(p.href, pinReaderKey);
                          unpinPage(p.href, savedItems, authMe);
                        }}
                        aria-label={`Unpin ${p.label}`}
                        title="Remove pin"
                        data-testid="unpin-page"
                        className="absolute right-1.5 inline-flex size-6 shrink-0 cursor-pointer items-center justify-center rounded-md text-[var(--w-ink-3)] opacity-0 transition-opacity duration-150 hover:bg-[var(--w-glass-hover)] hover:text-[var(--w-ink)] focus-visible:opacity-100 group-hover/pin:opacity-100 group-focus-within/pin:opacity-100 [@media(hover:none)]:opacity-100"
                      >
                        <X className="size-3.5" strokeWidth={2} aria-hidden />
                      </button>
                    )}
                  </li>
                );
              })}
            </ul>
          </div>
        )}
      </div>
      <button
        type="button"
        onClick={() => { onCloseMobile(); feedback.open(); }}
        onPointerDown={() => feedback.preload?.()}
        onFocus={() => feedback.preload?.()}
        onMouseEnter={(e) => { feedback.preload?.(); showTip("Give feedback (F)", e.currentTarget); }}
        onMouseLeave={hideTip}
        aria-label="Give feedback"
        title="Give feedback (F)"
        data-testid="sidebar-feedback"
        className={`side-item mt-1.5 flex h-9 items-center gap-2.5 rounded-[11px] text-[13.5px] font-medium text-[var(--w-ink-2)] transition-colors duration-150 hover:bg-[var(--w-glass-hover)] hover:text-[var(--w-ink)] cursor-pointer ${effectiveRail ? "justify-center px-0" : "px-2.5"}`}
      >
        <MessageSquareWarning className="size-4 shrink-0" strokeWidth={1.8} aria-hidden />
        {!effectiveRail && (
          <>
            <span className="flex-1 truncate text-left">Give feedback</span>
            <kbd className="rounded border border-[var(--w-line)] px-1 font-sans text-[10.5px] leading-4 text-[var(--w-ink-3)]" aria-hidden>
              F
            </kbd>
          </>
        )}
      </button>
      <button
        ref={accountBtnRef}
        type="button"
        aria-label="Account and settings"
        aria-haspopup="menu"
        aria-expanded={accountOpen}
        onClick={() => setAccountOpen((o) => !o)}
        onMouseEnter={() => { void AccountMenuPopup.preload(); }}
        onPointerDown={() => { void AccountMenuPopup.preload(); }}
        onFocus={() => { void AccountMenuPopup.preload(); }}
        className={`side-account mt-2 flex items-center gap-3 rounded-[14px] py-2 text-left transition-colors duration-150 hover:bg-[rgb(255_255_255/0.6)] ${effectiveRail ? "justify-center" : "px-2"}`}
      >
        {me.name ? <Avatar name={me.name} size={24} /> : <span className="avatar av-24" />}
        {!effectiveRail && <span className="min-w-0 leading-[18px]"><span className="block truncate text-[14px] font-semibold text-[var(--w-ink)]">{me.name || "Signed in"}</span><span className="side-account-sub block truncate text-[13px]">Account and settings</span></span>}
      </button>
      {accountOpen && (
        <AccountMenuPopup
          anchorRef={accountBtnRef}
          va={va}
          isOwner={Boolean(me.owner)}
          onClose={closeAccount}
          onNavigate={(href) => { setAccountOpen(false); onCloseMobile(); router.push(href); }}
          onViewAs={() => { setAccountOpen(false); onCloseMobile(); setViewAsOpen(true); }}
          onFeedback={() => { setAccountOpen(false); onCloseMobile(); feedback.open(); }}
          onSignOut={() => { setAccountOpen(false); void signOut().then((ok) => ok && router.replace("/signin")); }}
        />
      )}
    </nav>
    {effectiveRail && railTip && (
      <div
        role="tooltip"
        style={{ top: railTip.y }}
        className="pointer-events-none fixed left-[76px] z-[65] -translate-y-1/2 rounded-lg bg-[var(--w-ink)] px-2.5 py-1 text-[12.5px] font-medium whitespace-nowrap text-[var(--w-canvas)] shadow-[var(--w-shadow-2)]"
      >
        {railTip.label}
      </div>
    )}
    {viewAsOpen && <Suspense fallback={null}><ViewAsPicker open={viewAsOpen} onOpenChange={setViewAsOpen} /></Suspense>}
    </>
  );
}

function ViewAsMainGate({ children }: { children: React.ReactNode }) {
  const [va, setVa] = useState<ViewingAs | null>(null);
  useEffect(() => {
    const sync = () => setVa(viewingAs());
    sync();
    return onViewingAs(sync);
  }, []);
  if (!va) return <>{children}</>;
  return (
    <Suspense fallback={null}>
      <ViewAsGateActive va={va}>{children}</ViewAsGateActive>
    </Suspense>
  );
}

const MemoBackdrop = memo(Backdrop);

/** Leaf wrapper giving route transitions a crisp 120Hz GPU entrance (`opacity` + `translate3d`)
 *  without re-rendering WShell or leaving a lingering `transform` containing block on `#wmain`. */
function RouteStage({ children }: { children: React.ReactNode }) {
  const path = usePathname() ?? "/";
  const stageRef = useRef<HTMLDivElement | null>(null);
  const prevPathRef = useRef(path);

  const useIsoLayoutEffect = typeof window !== "undefined" ? useLayoutEffect : useEffect;
  useIsoLayoutEffect(() => {
    if (prevPathRef.current === path) return;
    prevPathRef.current = path;
    const el = stageRef.current;
    if (!el || prefersReducedMotion()) return;
    el.classList.remove("w-route-enter");
    // Restart GPU entrance synchronously before paint (zero 1-frame blank/flash)
    void el.offsetWidth;
    el.classList.add("w-route-enter");
    const clear = () => el.classList.remove("w-route-enter");
    const timer = setTimeout(clear, 160);
    el.addEventListener("animationend", clear, { once: true });
    return () => {
      clearTimeout(timer);
      el.removeEventListener("animationend", clear);
    };
  }, [path]);

  return (
    <div ref={stageRef} className="w-route-stage">
      {children}
    </div>
  );
}

/** Leaf component owning pathname-driven document attributes so WShell never re-renders the whole
 * shell tree (Backdrop, Sidebar, ViewAsBar, AdminAlarm) on every route switch. */
function RouteEffects({ onPathChange }: { onPathChange?: () => void }) {
  const path = usePathname();
  const params = useSearchParams();
  const focusInsight = path === "/insights" ? params?.get("i") ?? "" : "";
  useEffect(() => {
    onPathChange?.();
    const p = path || "/";
    const area = p === "/" || p.startsWith("/assist") ? "home" : p.startsWith("/ask") ? "ask" : p.startsWith("/insights") ? "insights" : p.startsWith("/object") || p.startsWith("/order") ? "data" : p.startsWith("/meetings") ? "meetings" : "other";
    if (document.documentElement.getAttribute("data-area") !== area) {
      document.documentElement.setAttribute("data-area", area);
    }
    // Keep outer viewport anchored at top; scroll lives inside #wmain.
    if (window.scrollY !== 0) window.scrollTo(0, 0);
    const main = document.getElementById("wmain");
    if (main && !window.location.hash && !focusInsight) {
      main.scrollTop = 0;
    }
  }, [path, focusInsight, onPathChange]);
  // Ensure /insights?i=<id> lands cleanly on the target card's header inside #wmain without overshooting past it.
  useEffect(() => {
    if (!focusInsight) return;
    let dead = false;
    let attempts = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const align = () => {
      if (dead) return;
      const main = document.getElementById("wmain");
      const target = document.getElementById(`insight-${focusInsight}`);
      if (main && target) {
        const mainRect = main.getBoundingClientRect();
        const targetRect = target.getBoundingClientRect();
        const desiredTop = Math.max(0, targetRect.top - mainRect.top + main.scrollTop - 88);
        if (Math.abs(main.scrollTop - desiredTop) > 4) {
          main.scrollTop = desiredTop;
        }
        if (window.scrollY !== 0) window.scrollTo(0, 0);
      }
      attempts += 1;
      if (attempts < 10) {
        timer = setTimeout(align, attempts < 4 ? 80 : 180);
      }
    };
    const raf = requestAnimationFrame(align);
    return () => {
      dead = true;
      cancelAnimationFrame(raf);
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [focusInsight]);
  useEffect(() => {
    const main = document.getElementById("wmain");
    let last: boolean | null = null;
    const on = () => {
      const next = Math.max(window.scrollY, main?.scrollTop ?? 0) > 24;
      if (next !== last) {
        last = next;
        document.documentElement.toggleAttribute("data-scrolled", next);
      }
    };
    on();
    window.addEventListener("scroll", on, { passive: true });
    main?.addEventListener("scroll", on, { passive: true });
    return () => {
      window.removeEventListener("scroll", on);
      main?.removeEventListener("scroll", on);
    };
  }, [path]);
  useEffect(() => {
    resetReady();
    cancelPrefetchRecords();
  }, [path]);
  return null;
}

const RECORD_KIND_TO_TYPE: Record<string, string> = {
  "po": "PurchaseOrder",
  "purchase order": "PurchaseOrder",
  "so": "SalesOrder",
  "sales order": "SalesOrder",
  "customer order": "SalesOrder",
  "ao": "AssemblyOrder",
  "assembly order": "AssemblyOrder",
  "mo": "AssemblyOrder",
  "manufacturing order": "AssemblyOrder",
  "invoice": "SalesInvoice",
  "sales invoice": "SalesInvoice",
  "customer invoice": "SalesInvoice",
  "supplier invoice": "SupplierInvoice",
  "vendor invoice": "SupplierInvoice",
  "purchase invoice": "SupplierInvoice",
  "ap invoice": "SupplierInvoice",
  "batch": "Batch",
  "lot": "Batch",
  "customer": "Customer",
  "supplier": "Supplier",
  "vendor": "Supplier",
  "item": "Product",
  "product": "Product",
  "sku": "Product",
  "quote": "Quote",
  "shipment": "Shipment",
  "receipt": "Receipt",
};

/** Normalize column labels like "PO number", "PO #", "Order number", "Invoice number", "Batch code", "Customer", or "Supplier" to ontology types. */
export function normalizeRecordKindToType(kind?: string | null, code?: string | null): string | undefined {
  const raw = (kind ?? "").trim().toLowerCase();
  if (!raw) return undefined;
  const cleaned = raw
    .replace(/[_-]+/g, " ")
    .replace(/\s*(?:#|no\.?|number|code|id|name)$/i, "")
    .replace(/\s+/g, " ")
    .trim();
  if (cleaned === "order") {
    const q = (code ?? "").trim().toUpperCase();
    if (/^PO[- ]?\d/.test(q)) return "PurchaseOrder";
    if (/^AO[- ]?\d/.test(q)) return "AssemblyOrder";
    return "SalesOrder";
  }
  return RECORD_KIND_TO_TYPE[cleaned] ?? RECORD_KIND_TO_TYPE[raw];
}

export function WShell({ children, fontClass }: { children: React.ReactNode; fontClass?: string }) {
  const { visibleNav } = useVisibleGroups();
  const [toast, setToast] = useState<Tell | null>(null);
  const [srch, setSrch] = useState(false);
  const [rec, setRec] = useState<string | null>(null);
  // the record's own page in the Workbench (its lines, mail and documents), when search knows it
  const [recPage, setRecPage] = useState<string | null>(null);
  const openRecord = useCallback((h: string, page?: string | null) => { setRecPage(page && page.startsWith("/") ? page : null); setRec(h); }, []);
  const [rail, setRail] = useState(false);
  const [mobileNav, setMobileNav] = useState(false);
  const closeMobileNav = useCallback(() => setMobileNav(false), []);
  useEffect(() => {
    if (!mobileNav) return;
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") setMobileNav(false); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [mobileNav]);
  // dialogs, sheets and menus render at the end of the page, outside the app's wrapper: the page's
  // root carries the face and the tokens so they look like the rest of the app
  useEffect(() => {
    markShellHydrated();
    const root = document.documentElement;
    if (fontClass) root.classList.add(fontClass);
    root.setAttribute("data-w", "");
    return () => { if (fontClass) root.classList.remove(fontClass); root.removeAttribute("data-w"); };
  }, [fontClass]);
  useEffect(() => { try { setRail(localStorage.getItem("workbench.sidebar.rail") === "1"); } catch { /* private window */ } }, []);
  const fold = useCallback(() => setRail((r) => { try { localStorage.setItem("workbench.sidebar.rail", r ? "0" : "1"); } catch { /* ignore */ } return !r; }), []);
  // the old list addresses (/records, /projects, /files, /po, /schedule) land on Ask with ?find= and
  // open search (with the text, when the old address carried a search); the param is then dropped
  const pathNow = usePathname() ?? "/";
  const [findText, setFindText] = useState("");
  useEffect(() => {
    if (typeof window === "undefined") return;
    const u = new URL(window.location.href);
    const f = u.searchParams.get("find");
    if (f === null) return;
    setFindText(f === "1" ? "" : f);
    setSrch(true);
    u.searchParams.delete("find");
    window.history.replaceState(null, "", `${u.pathname}${u.search}${u.hash}`);
  }, [pathNow]);
  useEffect(() => {
    const k = (e: KeyboardEvent) => {
      if ((e.key === "Meta" || e.key === "Control") && !e.repeat) {
        void loadSearchSheet();
        return;
      }
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        void loadSearchSheet();
        setSrch((o) => !o);
      }
    };
    window.addEventListener("keydown", k); return () => window.removeEventListener("keydown", k);
  }, []);
  // kept from the previous shell: hovering a record link reads its page ahead after brief hover intent
  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    let lastHref = "";
    const clearTimer = () => {
      if (timer !== undefined) {
        clearTimeout(timer);
        timer = undefined;
      }
      lastHref = "";
    };
    const matchObject = (e: Event) => {
      const href = (e.target as Element | null)?.closest?.("a[href^='/object/']")?.getAttribute("href");
      const m = href ? /^\/object\/([^/]+)\/([^?#]+)/.exec(href) : null;
      return m ? { href: href!, type: decodeURIComponent(m[1]), id: decodeURIComponent(m[2]) } : null;
    };
    const over = (e: Event) => {
      const hit = matchObject(e);
      if (!hit) return;
      if (hit.href === lastHref && timer !== undefined) return;
      clearTimer();
      lastHref = hit.href;
      timer = setTimeout(() => {
        timer = undefined;
        void loadRecordSheet();
        prefetchRecord(hit.type, hit.id);
      }, 120);
    };
    const out = (e: Event) => {
      const link = (e.target as Element | null)?.closest?.("a[href^='/object/']");
      if (!link) return;
      const rel = (e as PointerEvent).relatedTarget as Element | null;
      if (rel && link.contains(rel)) return;
      clearTimer();
    };
    const focus = (e: Event) => {
      clearTimer();
      const hit = matchObject(e);
      if (hit) {
        void loadRecordSheet();
        prefetchRecord(hit.type, hit.id);
      }
    };
    document.addEventListener("pointerover", over, { passive: true });
    document.addEventListener("pointerout", out, { passive: true });
    document.addEventListener("focusin", focus, { passive: true });
    return () => {
      clearTimer();
      document.removeEventListener("pointerover", over);
      document.removeEventListener("pointerout", out);
      document.removeEventListener("focusin", focus);
    };
  }, []);
  useEffect(() => watchReady(), []);
  useEffect(() => { if (!toast) return; const t = setTimeout(() => setToast(null), 6000); return () => clearTimeout(t); }, [toast]);
  // a record number clicked anywhere in a page (an answer's table, a read row) opens that record here
  useEffect(() => {
    const open = async (e: Event) => {
      const detail = (e as CustomEvent<{ q?: string; kind?: string }>).detail;
      const q = String(detail?.q ?? "").trim();
      const wantType = normalizeRecordKindToType(detail?.kind, q);
      if (!q) return;
      try {
        const [r, { suggestionMatchesQuery }] = await Promise.all([suggest(q, undefined, 8), import("@/lib/record-match")]);
        const matching = r.suggestions.filter((x) => suggestionMatchesQuery(x, q, wantType));
        const exactMatch =
          matching.find((x) => x.match === "exact" && (!wantType || x.type === wantType)) ??
          matching.find((x) => !wantType || x.type === wantType) ??
          matching.find((x) => x.match === "exact") ??
          matching[0];
        if (exactMatch) {
          openRecord(exactMatch.object_id, exactMatch.open_url);
        } else {
          // the number stays as plain text from now on: never a link that leads nowhere
          void import("@/components/answer-format").then((m) => m.markUnmatched(q));
          setToast({ text: `${q} isn't a record in the Workbench.` });
        }
      } catch { setToast({ text: `Couldn't open ${q} just now` }); }
    };
    window.addEventListener("workbench:open-record", open);
    return () => window.removeEventListener("workbench:open-record", open);
  }, [openRecord]);
  const tell = useCallback((t: Tell) => setToast(t), []);
  const ctx = useMemo<Ctx>(() => ({ tell, openRecord, search: () => setSrch(true) }), [tell, openRecord]);
  // pages make room while a record is open beside them (Ask folds its chat list)
  useEffect(() => { document.documentElement.toggleAttribute("data-record-open", !!rec); }, [rec]);
  // the studio shell: the wallpaper frame and the workspace sheet (w.css keys on data-shell)
  useEffect(() => { document.documentElement.setAttribute("data-shell", "studio"); return () => document.documentElement.removeAttribute("data-shell"); }, []);
  // the workspace sheet follows the sidebar when it folds to icons
  useEffect(() => { document.documentElement.toggleAttribute("data-rail", rail); }, [rail]);
  return (
    <C.Provider value={ctx}>
      <FeedbackProvider>
        <Suspense fallback={null}>
          <RouteEffects onPathChange={closeMobileNav} />
        </Suspense>
        <DesktopBridgeGate />
        <a href="#wmain" className="skip btn btn-primary">Skip to content</a>
        <MemoBackdrop />
        <button
          type="button"
          onClick={() => setMobileNav((o) => !o)}
          aria-label={mobileNav ? "Close navigation" : "Open navigation"}
          aria-expanded={mobileNav}
          data-testid="mobile-nav-toggle"
          className="mobile-nav-btn glass-clear fixed top-3 left-3 z-[45] inline-flex size-10 items-center justify-center rounded-full text-[var(--w-ink)] md:hidden"
        >
          <PanelLeft className="size-5" strokeWidth={2} aria-hidden />
        </button>
        <Suspense fallback={null}>
          <Sidebar rail={rail} onFold={fold} mobileOpen={mobileNav} onCloseMobile={closeMobileNav} />
        </Suspense>
        <main id="wmain" tabIndex={-1} className={`relative h-dvh min-h-0 outline-none pl-0 ${rail ? "md:pl-[78px]" : "md:pl-[254px]"}`}>
          <ViewAsBarGate />
          <ShellAdminAlarm />
          <RequireAuth fallback={<div className="p-10"><div className="h-8 w-64 rounded-[9px] bg-[var(--w-well)]" /></div>}>
            <RouteStage>
              <ViewAsMainGate>{children}</ViewAsMainGate>
            </RouteStage>
          </RequireAuth>
        </main>
        {srch && <SearchSheet open={srch} onOpen={(o) => { setSrch(o); if (!o) setFindText(""); }} initialQuery={findText} onRecord={openRecord} tell={tell} nav={visibleNav} />}
        {rec && <RecordSheet fromAsk={pathNow === "/ask"} handle={rec} page={recPage} onClose={() => setRec(null)} />}
        <div role="status" aria-live="polite" data-testid="shell-toast-host" className="toast-host wn pointer-events-none fixed top-4 right-5 z-[70] max-w-[min(460px,calc(100vw-32px))]">
          {toast && (
            <div className="toast pointer-events-auto flex items-center gap-4 rounded-[14px] bg-[var(--w-ink)] px-5 py-3 text-[15px] text-[var(--w-canvas)] shadow-[var(--w-shadow-2)]">
              <span>{toast.text}</span>
              {toast.action && (
                <Link
                  href={toast.action.href}
                  prefetch={false}
                  onClick={() => setToast(null)}
                  className="shrink-0 font-semibold text-[var(--w-accent-tint)] hover:underline"
                >
                  {toast.action.label}
                </Link>
              )}
              {toast.undo && (
                <button
                  type="button"
                  onClick={() => {
                    const fn = toast.undo;
                    setToast(null);
                    if (fn) {
                      void Promise.resolve()
                        .then(() => fn())
                        .catch((e) => tell({ text: plainError(e) }));
                    }
                  }}
                  className="shrink-0 font-semibold text-[var(--w-accent-tint)]"
                >
                  Undo
                </button>
              )}
            </div>
          )}
        </div>
      </FeedbackProvider>
    </C.Provider>
  );
}
