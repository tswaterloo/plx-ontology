"use client";

import {
  Calculator,
  Calendar,
  FileText,
  History,
  MessageSquareText,
  Search,
  Send,
  ShieldCheck,
  Sparkles,
  User,
  Workflow,
  Zap,
  type LucideIcon,
} from "@/lib/icons";
import dynamic from "next/dynamic";
import * as nextNavigation from "next/navigation";
import { useCallback, useEffect, useId, useMemo, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import {
  peekFresh,
  prefetchBizPage,
  prefetchRecordHref,
  prefetchRouteData,
  prefetchSource,
  searchFiles,
  suggest,
} from "@/lib/api";
import { plainError } from "@/lib/errors";
import { searchTermOf, typeLabel } from "@/lib/format";
import { useRecentRecords } from "@/lib/saved";
import { onViewingAs, viewingAs, type ViewingAs } from "@/lib/view-as";
import { hoverPrefetchProps } from "@/lib/prefetch";
import { stashPending } from "@/lib/pending";
import type { DecisionBotMode } from "@/components/companion/decision-bot";
import type { BizPage, FileHit, SuggestResponse } from "@/lib/types";
import { fastLazy } from "@/lib/fast-lazy";
import { useGlass } from "./glass";

const LazyVoiceMicButton = fastLazy(
  () => import("@/components/voice-mic-button").then((m) => m.VoiceMicButton),
);

function DeferredVoiceMic({
  onTranscript,
  onInterim,
}: {
  onTranscript: (text: string) => void;
  onInterim: (text: string) => void;
}) {
  const [loaded, setLoaded] = useState(false);
  if (loaded) {
    return (
      <LazyVoiceMicButton
        onTranscript={onTranscript}
        onInterim={onInterim}
        size="md"
        label="Speak a command or search"
        data-testid="cmdk-voice-mic"
      />
    );
  }
  return (
    <button
      type="button"
      onClick={() => setLoaded(true)}
      onMouseEnter={() => { void LazyVoiceMicButton.preload(); }}
      onPointerDown={() => { void LazyVoiceMicButton.preload(); }}
      aria-label="Speak a command or search"
      title="Speak a command or search"
      data-testid="cmdk-voice-mic"
      className="inline-flex size-8 shrink-0 cursor-pointer items-center justify-center rounded-lg text-[var(--w-ink-3)] transition-colors hover:bg-[var(--w-select)] hover:text-[var(--w-ink)]"
    >
      <svg viewBox="0 0 24 24" className="size-4" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z" />
        <path d="M19 10v2a7 7 0 0 1-14 0v-2" />
        <line x1="12" x2="12" y1="19" y2="22" />
      </svg>
    </button>
  );
}

type SearchHit = SuggestResponse["suggestions"][number];

function useRecordSearchLocal(q: string) {
  const [hits, setHits] = useState<SearchHit[] | null>(null);
  const [searching, setSearching] = useState(false);
  const [searchError, setSearchError] = useState<string | null>(null);
  const [retryState, setRetryState] = useState<{ q: string; n: number }>({ q: "", n: 0 });
  const retrySearch = useCallback(() => {
    setRetryState((prev) => ({ q, n: prev.q === q ? prev.n + 1 : 1 }));
  }, [q]);
  const attempt = retryState.q === q ? retryState.n : 0;
  useEffect(() => {
    setSearchError(null);
    const term = q.trim();
    if (term.length < 2) {
      setHits(null);
      setSearching(false);
      return;
    }
    if (attempt === 0) {
      const cached = peekFresh?.<SuggestResponse>(`/api/suggest?q=${encodeURIComponent(searchTermOf(term).slice(0, 100))}&limit=8`);
      if (cached) {
        setHits(cached.suggestions);
        setSearching(false);
        return;
      }
    }
    const ctl = new AbortController();
    const t = setTimeout(() => {
      setSearching(true);
      setSearchError(null);
      suggest(term, ctl.signal, 8)
        .then((r) => {
          if (ctl.signal.aborted) return;
          setHits(r.suggestions);
          setSearchError(null);
        })
        .catch((e) => {
          if (ctl.signal.aborted || (e instanceof DOMException && e.name === "AbortError")) return;
          setHits(null);
          setSearchError(plainError(e) || "Record search failed.");
        })
        .finally(() => {
          if (!ctl.signal.aborted) setSearching(false);
        });
    }, 120);
    return () => { clearTimeout(t); ctl.abort(); };
  }, [q, attempt]);
  return { hits, searching, searchError, retrySearch };
}

type DecisionBotPanelType = typeof import("@/components/companion/decision-bot-panel").DecisionBotPanel;
let SyncDecisionBotPanel: DecisionBotPanelType | null = null;
const LazyDecisionBotPanel = fastLazy(() =>
  import("@/components/companion/decision-bot-panel").then((m) => {
    SyncDecisionBotPanel = m.DecisionBotPanel;
    return m.DecisionBotPanel;
  }),
);
if (process.env.NODE_ENV === "test") {
  void import("@/components/companion/decision-bot-panel").then((m) => {
    SyncDecisionBotPanel = m.DecisionBotPanel;
  });
}

type Tell = { text: string; undo?: () => void | Promise<void> };
type NavItem = {
  href: string;
  label: string;
  icon: React.ComponentType<{ className?: string; weight?: "duotone" | "fill" | "regular"; strokeWidth?: number }>;
};
type FileHitWithContext = FileHit & { original?: string | null; can_open?: boolean | null };

function useSafePathname(): string {
  try {
    const fn = (nextNavigation as { usePathname?: () => string | null }).usePathname;
    if (typeof fn === "function") {
      const fromNext = fn();
      if (fromNext) return fromNext;
    }
  } catch {
    // mocked next/navigation without usePathname
  }
  if (typeof window !== "undefined" && window.location?.pathname) {
    return window.location.pathname;
  }
  return "/";
}

function isDecideShortcut(e: { metaKey?: boolean; ctrlKey?: boolean; shiftKey?: boolean; altKey?: boolean; key?: string }): boolean {
  return Boolean((e.metaKey || e.ctrlKey) && e.shiftKey && !e.altKey && (e.key === "d" || e.key === "D"));
}

function fileWhere(f: Pick<FileHit, "kind" | "folder">): string {
  if (f.kind === "sharepoint_file") return f.folder ? `SharePoint ${f.folder}` : "SharePoint";
  return "Email attachment";
}

function fileOpenHref(f: Pick<FileHitWithContext, "open_url" | "original" | "can_open">): string {
  const base = f.open_url;
  if (f.original !== "text_only" && f.can_open !== false) return base;
  if (/[?&]original=/.test(base)) return base;
  return `${base}${base.includes("?") ? "&" : "?"}original=text_only`;
}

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

const ONTOLOGY_OBJECT_RE = /^([A-Z][A-Za-z0-9]+):[a-z0-9_.-]+:/;

function ontologyBizFromHandle(handle: string): { id: string; bizKind: BizPage["kind"] | null } | null {
  const h = handle.trim();
  if (!h || /^[a-z][a-z0-9+.-]*:\/\//i.test(h)) return null;
  const m = ONTOLOGY_OBJECT_RE.exec(h);
  if (!m) return null;
  return { id: h, bizKind: ONTOLOGY_BIZ_KIND[m[1]] ?? null };
}

const SEARCH_ASK_MODES = [
  {
    id: "deep",
    label: "Deep Research",
    description: "Cross-system investigation across ERP, Mail, Teams, SharePoint, Meetings, and PDFs.",
    sources: null as readonly string[] | null,
  },
  {
    id: "action",
    label: "Action",
    description: "Stage supplier chases, customer notices, Teams notes, and switch proposals for approval.",
    sources: ["erp", "portal", "mail", "teams", "meetings"] as readonly string[] | null,
  },
] as const;

function buildModeAskHref(q: string | undefined, mode: string, sources: readonly string[] | null): string {
  const params = new URLSearchParams();
  if (q?.trim()) params.set("q", q.trim());
  if (mode && mode !== "auto") params.set("mode", mode);
  if (sources && sources.length > 0) params.set("sources", sources.join(","));
  const qs = params.toString();
  return qs ? `/ask?${qs}` : "/ask";
}

function rankRecordHits<T extends { object_id: string; label: string; type: string; match?: string }>(
  hits: T[] | null | undefined,
  rawQuery: string,
): T[] {
  if (!hits || hits.length === 0) return [];
  const q = rawQuery.trim().toLowerCase();
  if (!q) return hits;
  const tokens = q.split(/\s+/).filter(Boolean);
  const score = (h: T): number => {
    const label = (h.label || "").trim().toLowerCase();
    const clean = label.replace(/\s*\[[^\]]+\]\s*/g, " ").replace(/\s+/g, " ").trim();
    const words = clean.split(/[\s\-_/.,]+/).filter(Boolean);
    let s = 0;
    if (clean === q || label === q) s += 120;
    else if (clean.startsWith(q)) s += 80;
    else if (words.some((w) => w.startsWith(q))) s += 55;
    else if (tokens.length > 0 && tokens.every((t) => words.some((w) => w.startsWith(t)))) s += 45;
    else if (clean.includes(q)) s += 25;
    if (h.match === "exact") s += 15;
    if (h.type === "Person" && /^(invoice|po|so|order|batch|credit|debit)\b/i.test(clean)) s -= 90;
    if (h.type === "Person" && /\[[^\]]+\]/.test(label)) s -= 8;
    return s;
  };
  const sorted = [...hits]
    .map((h, idx) => ({ h, s: score(h), idx }))
    .filter(({ h, s }) => !(h.type === "Person" && s < 0))
    .sort((a, b) => b.s - a.s || a.idx - b.idx);
  const hasStrong = sorted.some((x) => x.s >= 45);
  const seenPersonNames = new Set<string>();
  const out: T[] = [];
  for (const { h, s } of sorted) {
    if (hasStrong && h.type === "Person" && s <= 15) continue;
    if (h.type === "Person") {
      const canon = (h.label || "").replace(/\s*\[[^\]]+\]\s*/g, " ").replace(/\s+/g, " ").trim().toLowerCase();
      if (canon && seenPersonNames.has(canon)) continue;
      if (canon) seenPersonNames.add(canon);
    }
    out.push(h);
  }
  return out;
}

function deriveSystemTag(objectId: string, openUrl?: string | null): string | null {
  const s = `${objectId} ${openUrl ?? ""}`.toLowerCase();
  if (/(?:^|:|\/\/)bc(?:[:/.]|$)/.test(s)) return "BC";
  if (/(?:^|:|\/\/)portal(?:[:/.]|$)|public\.app_/.test(s)) return "Portal";
  if (/(?:^|:|\/\/)sage(?:[:/.]|$)/.test(s)) return "Sage";
  if (/(?:^|:|\/\/)sharepoint(?:[:/.]|$)/.test(s)) return "SharePoint";
  return null;
}

function formatHitSublabel(
  h: { object_id: string; label: string; type: string; sublabel?: string | null; open_url?: string | null },
  duplicateLabels: Set<string>,
): string | null {
  const kindLow = typeLabel(h.type).trim().toLowerCase();
  const labelLow = (h.label || "").trim().toLowerCase();
  const parts = (h.sublabel ?? "")
    .split("·")
    .map((p) => p.trim())
    .filter((p) => {
      if (!p) return false;
      const low = p.toLowerCase();
      return low !== kindLow && low !== labelLow;
    });
  if (parts.length > 0) return parts.join(" · ");
  if (duplicateLabels.has(labelLow)) {
    return deriveSystemTag(h.object_id, h.open_url);
  }
  return null;
}

type BrowseRecordItem = {
  id: string;
  label: string;
  href: string;
  hint: string;
  words: string;
  icon: LucideIcon;
};

const BROWSE_RECORDS: readonly BrowseRecordItem[] = [
  {
    id: "quotes",
    label: "Quotes & Pricing",
    href: "/quotes",
    hint: "Draft customer quotes, adjust costs and margin, and prepare PDFs",
    words: "quotes quoting pricing margin cost bom pdf customer quote draft",
    icon: Calculator,
  },
  {
    id: "quality",
    label: "Quality Holds & Batches",
    href: "/quality",
    hint: "Batches on quality hold waiting for a release decision",
    words: "quality qc holds batches lots release production lab testing",
    icon: ShieldCheck,
  },
  {
    id: "deliverables",
    label: "Deliverables & Form Fill",
    href: "/artifacts",
    hint: "Generate workbooks, briefs, decks, or fill a form",
    words: "artifacts deliverables studio templates brand kit documents form fill excel word powerpoint slides pdf",
    icon: FileText,
  },
  {
    id: "meetings",
    label: "Meetings & Briefs",
    href: "/meetings",
    hint: "Upcoming meetings, agendas, and pre-meeting briefs",
    words: "meetings calendar briefs agenda notes transcript action items",
    icon: Calendar,
  },
];

export function SearchSheet({
  open,
  onOpen,
  onRecord,
  tell,
  nav,
  initialMode = "find",
  initialQuery = "",
}: {
  open: boolean;
  onOpen: (o: boolean) => void;
  onRecord: (h: string, page?: string | null) => void;
  tell: (t: Tell) => void;
  nav: readonly NavItem[];
  initialMode?: "find" | DecisionBotMode;
  /** text to search for when the sheet opens (an old list address that carried one) */
  initialQuery?: string;
}) {
  const glass = useGlass<HTMLDivElement>({ bezel: 18, depth: 28, blur: 12 });
  const router = nextNavigation.useRouter();
  const activePathname = useSafePathname();
  const [sheetMode, setSheetMode] = useState<"find" | DecisionBotMode>(initialMode);
  const [autoRunBot, setAutoRunBot] = useState(false);

  // Keyboard-first 1-keystroke Decide shortcut: Cmd+Shift+D / Ctrl+Shift+D jumps directly into Decide mode
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (isDecideShortcut(e)) {
        e.preventDefault();
        setSheetMode("decide");
        setAutoRunBot(false);
        onOpen(true);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [onOpen]);
  const [q, setQ] = useState(initialQuery);
  const [voiceInterim, setVoiceInterim] = useState("");
  const inputRef = useRef<HTMLInputElement | null>(null);
  useEffect(() => {
    if (open && initialQuery) {
      setQ(initialQuery);
    }
  }, [open, initialQuery]);
  useEffect(() => {
    if (!open || sheetMode !== "find") return;
    const focusInput = () => {
      const el = inputRef.current;
      if (!el) return;
      el.focus();
      const len = el.value.length;
      try {
        el.setSelectionRange(len, len);
      } catch {
        /* ignore non-selectable inputs */
      }
    };
    focusInput();
    const raf = window.requestAnimationFrame(focusInput);
    return () => window.cancelAnimationFrame(raf);
  }, [open, sheetMode, initialQuery]);
  const { hits, searching, searchError, retrySearch } = useRecordSearchLocal(q);
  const recent = useRecentRecords();
  const [fileHits, setFileHits] = useState<{ for: string; items: FileHitWithContext[]; more: boolean }>({ for: "", items: [], more: false });
  useEffect(() => {
    const t = q.trim();
    if (!open || t.length < 2 || t.startsWith("/")) return;
    const ctl = new AbortController();
    const timer = window.setTimeout(() => {
      searchFiles(t, "", 5, ctl.signal).then(
        (r) => { if (r && Array.isArray(r.items)) setFileHits({ for: t, items: r.items as FileHitWithContext[], more: !!r.more }); },
        () => {},
      );
    }, 300);
    return () => { window.clearTimeout(timer); ctl.abort(); };
  }, [q, open]);
  const hasSlash = /^\s*\//.test(q);
  const rankedHits = useMemo(() => (hasSlash ? [] : rankRecordHits(hits, q)), [hits, hasSlash, q]);
  const personHits = useMemo(() => rankedHits.filter((h) => h.type === "Person"), [rankedHits]);
  const recordHits = useMemo(() => rankedHits.filter((h) => h.type !== "Person"), [rankedHits]);
  const duplicateLabels = useMemo(() => {
    const counts = new Map<string, number>();
    for (const h of rankedHits) {
      const k = (h.label || "").trim().toLowerCase();
      if (k) counts.set(k, (counts.get(k) ?? 0) + 1);
    }
    const dups = new Set<string>();
    for (const [k, n] of counts) {
      if (n > 1) dups.add(k);
    }
    return dups;
  }, [rankedHits]);
  const wordPrefixMatch = (text: string, query: string): boolean => {
    const low = query.toLowerCase();
    const words = text.toLowerCase().split(/[\s/._-]+/).filter(Boolean);
    return words.some((w) => w.startsWith(low));
  };
  const askModes = useMemo(() => {
    const low = q.trim().toLowerCase();
    if (!low || hasSlash) return SEARCH_ASK_MODES;
    return SEARCH_ASK_MODES.filter((m) => wordPrefixMatch(m.label, low));
  }, [hasSlash, q]);
  const [va, setVa] = useState<ViewingAs | null>(() => viewingAs());
  useEffect(() => {
    setVa(viewingAs());
    return onViewingAs(() => setVa(viewingAs()));
  }, []);
  const filteredBrowse = useMemo(() => {
    const visible = va
      ? BROWSE_RECORDS.filter((b) => b.href !== "/quality" && b.href !== "/artifacts" && b.href !== "/quotes")
      : BROWSE_RECORDS;
    const trimmed = q.trim();
    if (!trimmed) return visible;
    if (hasSlash) return [];
    const low = trimmed.toLowerCase();
    return visible.filter(
      (b) => wordPrefixMatch(b.label, trimmed) || wordPrefixMatch(b.words, trimmed) || b.label.toLowerCase().includes(low),
    );
  }, [va, hasSlash, q]);
  const filteredNav = useMemo(() => {
    const trimmed = q.trim();
    if (!trimmed) return nav;
    if (hasSlash) return [];
    const low = trimmed.toLowerCase();
    return nav.filter((n) => wordPrefixMatch(n.label, trimmed) || n.label.toLowerCase().includes(low));
  }, [nav, hasSlash, q]);
  const matchingPages = useMemo(() => {
    const trimmed = q.trim();
    if (!trimmed || hasSlash) return [];
    const low = trimmed.toLowerCase();
    const browseByHref = new Map(BROWSE_RECORDS.map((b) => [b.href, b]));
    const seen = new Set<string>();
    const out: {
      key: string;
      value: string;
      href: string;
      label: string;
      hint?: string;
      icon: NavItem["icon"] | LucideIcon;
      exact: boolean;
    }[] = [];
    for (const n of filteredNav) {
      if (seen.has(n.href)) continue;
      seen.add(n.href);
      const b = browseByHref.get(n.href);
      const lblLow = n.label.toLowerCase();
      out.push({
        key: `page-nav-${n.href}`,
        value: `page ${n.href}`,
        href: n.href,
        label: n.label,
        hint: b?.hint,
        icon: n.icon,
        exact: lblLow === low || lblLow.startsWith(low),
      });
    }
    for (const b of filteredBrowse) {
      if (seen.has(b.href)) continue;
      seen.add(b.href);
      const lblLow = b.label.toLowerCase();
      const words = b.words.toLowerCase().split(/\s+/);
      out.push({
        key: `page-browse-${b.id}`,
        value: `page ${b.href}`,
        href: b.href,
        label: b.label,
        hint: b.hint,
        icon: b.icon,
        exact: lblLow === low || lblLow.startsWith(low) || words.some((w) => w === low),
      });
    }
    return out.sort((a, b) => Number(b.exact) - Number(a.exact));
  }, [filteredBrowse, filteredNav, hasSlash, q]);
  const [selected, setSelected] = useState("");
  const userPicked = useRef(false);
  const listRef = useRef<HTMLDivElement | null>(null);
  const titleId = useId();
  const descId = useId();
  const listId = useId();
  const prevFocusRef = useRef<HTMLElement | null>(null);

  const closeSheet = useCallback(() => {
    onOpen(false);
    setQ("");
    setVoiceInterim("");
    setSheetMode("find");
    setAutoRunBot(false);
    userPicked.current = false;
  }, [onOpen]);

  useEffect(() => {
    if (!open) return;
    prevFocusRef.current = document.activeElement as HTMLElement | null;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !e.defaultPrevented) {
        e.preventDefault();
        closeSheet();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
      prevFocusRef.current?.focus?.();
      prevFocusRef.current = null;
    };
  }, [open, closeSheet]);

  const defaultSelection = useMemo(() => {
    const trimmed = q.trim();
    if (hasSlash) {
      return trimmed ? `ask ${q}` : "";
    }
    const isQuestion = /\?$/.test(trimmed) || /^(?:who|what|where|when|why|how|show me|tell me|list|compare|summarize|explain)\b/i.test(trimmed);
    if (!isQuestion) {
      if (matchingPages.length > 0 && (matchingPages[0].exact || (recordHits.length === 0 && personHits.length === 0))) {
        return matchingPages[0].value;
      }
      if (recordHits.length > 0) return "rec-0";
      if (personHits.length > 0) return "person-0";
    }
    if (trimmed) return `ask ${q}`;
    if (filteredBrowse.length > 0) return `browse ${filteredBrowse[0].id}`;
    if (filteredNav.length > 0) return `go ${filteredNav[0].label}`;
    return "";
  }, [q, hasSlash, matchingPages, recordHits, personHits, filteredBrowse, filteredNav]);

  useEffect(() => {
    if (!open) {
      userPicked.current = false;
      setSelected("");
      return;
    }
    if (!userPicked.current && defaultSelection) {
      setSelected(defaultSelection);
    }
  }, [open, defaultSelection]);

  const go = useCallback((href: string) => { onOpen(false); router.push(href); }, [onOpen, router]);

  type PaletteItem = {
    key: string;
    value: string;
    onSelect: () => void;
    testId?: string;
    hoverProps?: Record<string, unknown>;
    content: ReactNode;
  };
  type PaletteGroup = {
    key: string;
    heading: string;
    testId?: string;
    items: PaletteItem[];
  };

  const groups: PaletteGroup[] = [];
  const trimmedQ = q.trim();

  if (matchingPages.length > 0) {
    groups.push({
      key: "group-pages",
      heading: "Pages & Workspaces",
      testId: "cmdk-pages-group",
      items: matchingPages.map((p) => {
        const Icon = p.icon;
        return {
          key: p.key,
          value: p.value,
          onSelect: () => go(p.href),
          hoverProps: hoverPrefetchProps(`search-page:${p.href}`, () => prefetchRouteData?.(p.href)),
          content: (
            <>
              <Icon className="size-[18px] shrink-0 text-[var(--w-ink-2)]" strokeWidth={2} />
              <span className="shrink-0 font-medium">{p.label}</span>
              {p.hint && <span className="min-w-0 flex-1 truncate text-[13px] text-[var(--w-ink-3)]">{p.hint}</span>}
            </>
          ),
        };
      }),
    });
  }

  if (recordHits.length > 0) {
    groups.push({
      key: "group-records",
      heading: "Records",
      items: recordHits.map((h, idx) => {
        const sub = formatHitSublabel(h, duplicateLabels);
        const ont = ontologyBizFromHandle(h.object_id);
        return {
          key: `${h.object_id}-${idx}`,
          value: `rec-${idx}`,
          onSelect: () => { onOpen(false); onRecord(h.object_id, h.open_url); },
          hoverProps: hoverPrefetchProps(`search-rec:${h.object_id}`, () => {
            if (ont?.bizKind) prefetchBizPage?.(ont.bizKind, { record: ont.id });
            else if (h.open_url) prefetchRecordHref?.(h.open_url);
            else prefetchSource?.(h.object_id);
          }),
          content: (
            <>
              <FileText className="size-[18px] shrink-0 text-[var(--w-ink-2)]" strokeWidth={2} />
              <span className="min-w-0 flex-1 truncate font-medium">{h.label}</span>
              {sub && <span title={sub} className="max-w-[44%] shrink-0 truncate text-[13px] text-[var(--w-ink-3)]">{sub}</span>}
              <span className="t-meta shrink-0">{typeLabel(h.type)}</span>
            </>
          ),
        };
      }),
    });
  }

  if (fileHits.for === trimmedQ && fileHits.items.length > 0 && !hasSlash) {
    groups.push({
      key: "group-files",
      heading: "Files",
      items: fileHits.items.map((f, idx) => ({
        key: `${f.handle}-${idx}`,
        value: `file-${idx} ${f.name}`,
        onSelect: () => go(fileOpenHref(f)),
        content: (
          <>
            <FileText className="size-[18px] shrink-0 text-[var(--w-ink-2)]" strokeWidth={2} />
            <span className="min-w-0 flex-1 truncate font-medium">{f.name}</span>
            <span className="max-w-[44%] shrink-0 truncate text-[13px] text-[var(--w-ink-3)]">{fileWhere(f)}</span>
          </>
        ),
      })),
    });
  }

  if (personHits.length > 0) {
    groups.push({
      key: "group-people",
      heading: "People",
      items: personHits.map((h, idx) => {
        const sub = formatHitSublabel(h, duplicateLabels);
        return {
          key: `${h.object_id}-${idx}`,
          value: `person-${idx}`,
          onSelect: () => { onOpen(false); onRecord(h.object_id, h.open_url); },
          hoverProps: hoverPrefetchProps(`search-rec:${h.object_id}`, () => {
            if (h.open_url) prefetchRecordHref?.(h.open_url);
            else prefetchSource?.(h.object_id);
          }),
          content: (
            <>
              <User className="size-[18px] shrink-0 text-[var(--w-ink-2)]" strokeWidth={2} />
              <span className="min-w-0 flex-1 truncate font-medium">{h.label}</span>
              {sub && <span title={sub} className="max-w-[44%] shrink-0 truncate text-[13px] text-[var(--w-ink-3)]">{sub}</span>}
              <span className="t-meta shrink-0">{typeLabel(h.type)}</span>
            </>
          ),
        };
      }),
    });
  }

  if (trimmedQ) {
    groups.push({
      key: "group-do",
      heading: "Actions",
      items: [
        {
          key: "do-ask",
          value: `ask ${q}`,
          onSelect: () => go(`/ask?q=${encodeURIComponent(trimmedQ)}`),
          content: (
            <>
              <MessageSquareText className="size-[18px] text-[var(--w-teal)]" strokeWidth={2} />
              Ask “{trimmedQ}”
            </>
          ),
        },
        {
          key: "do-decide",
          value: `decide ${q}`,
          onSelect: () => {
            setAutoRunBot(true);
            setSheetMode("decide");
          },
          content: (
            <>
              <Zap className="size-[18px] text-[var(--w-accent)]" strokeWidth={2} />
              Quick Decision Brief (A/B/C) for “{trimmedQ}”
            </>
          ),
        },
        {
          key: "do-job",
          value: `job ${q}`,
          onSelect: () => {
            onOpen(false);
            void import("../_core/search").then(({ startJob }) =>
              startJob(q).then((r) => {
                tell({ text: r.message });
                if (r.ok) router.push("/assist?tab=working");
              }),
            );
          },
          content: (
            <>
              <Workflow className="size-[18px] text-[var(--w-amber)]" strokeWidth={2} />
              Give Assist the job “{trimmedQ}”
            </>
          ),
        },
      ],
    });
  }

  if (!trimmedQ && recent.length > 0) {
    groups.push({
      key: "group-recent",
      heading: "Recent",
      items: recent.slice(0, 6).map((r) => ({
        key: `recent-${r.href}`,
        value: `recent ${r.href}`,
        testId: "search-recent",
        onSelect: () => go(r.href),
        content: (
          <>
            <History className="size-[18px] shrink-0 text-[var(--w-ink-2)]" strokeWidth={2} />
            <span className="min-w-0 flex-1 truncate font-medium">{r.label}</span>
            <span className="shrink-0 text-[13px] text-[var(--w-ink-3)]">{typeLabel(r.type)}</span>
          </>
        ),
      })),
    });
  }

  if (!trimmedQ && filteredBrowse.length > 0) {
    groups.push({
      key: "group-browse",
      heading: "Workspaces",
      items: filteredBrowse.map((b) => ({
        key: b.id,
        value: `browse ${b.id}`,
        onSelect: () => go(b.href),
        hoverProps: hoverPrefetchProps(`search-browse:${b.href}`, () => prefetchRouteData?.(b.href)),
        content: (
          <>
            <b.icon className={`size-[18px] shrink-0 ${b.id === "all" ? "text-[var(--w-accent)]" : "text-[var(--w-ink-2)]"}`} strokeWidth={2} />
            <span className={`shrink-0 ${b.id === "all" ? "font-semibold" : "font-medium"}`}>{b.label}</span>
            <span className="min-w-0 flex-1 truncate text-[13px] text-[var(--w-ink-3)]">{b.hint}</span>
          </>
        ),
      })),
    });
  }

  if (askModes.length > 0) {
    groups.push({
      key: "group-modes",
      heading: "Modes",
      items: askModes.map((mode) => ({
        key: mode.id,
        value: `mode ${mode.label}`,
        onSelect: () => {
          const seed = trimmedQ.startsWith("/") ? "" : trimmedQ;
          if (seed) stashPending(seed, []);
          go(buildModeAskHref(seed || undefined, mode.id, mode.sources));
        },
        content: (
          <>
            <Sparkles className="size-[18px] shrink-0 text-[var(--w-ink-2)]" strokeWidth={2} />
            <span className="shrink-0 font-medium">{mode.label}</span>
            <span className="min-w-0 flex-1 truncate text-[13px] text-[var(--w-ink-3)]">{mode.description}</span>
          </>
        ),
      })),
    });
  }

  if (!trimmedQ && filteredNav.length > 0) {
    groups.push({
      key: "group-goto",
      heading: "Go to",
      items: filteredNav.map((n) => ({
        key: n.href,
        value: `go ${n.label}`,
        onSelect: () => go(n.href),
        hoverProps: hoverPrefetchProps(`search-nav:${n.href}`, () => prefetchRouteData?.(n.href)),
        content: (
          <>
            <n.icon className="size-[18px] text-[var(--w-ink-2)]" strokeWidth={2} />
            {n.label}
          </>
        ),
      })),
    });
  }

  const flatItems = groups.flatMap((g) => g.items);
  const activeValue =
    userPicked.current && flatItems.some((it) => it.value === selected)
      ? selected
      : flatItems.some((it) => it.value === defaultSelection)
        ? defaultSelection
        : flatItems[0]?.value ?? "";
  const activeIdx = flatItems.findIndex((it) => it.value === activeValue);
  const activeOptionId = activeIdx >= 0 ? `${listId}-opt-${activeIdx}` : undefined;

  const scrollOptionIntoView = (idx: number) => {
    const el = listRef.current?.querySelector<HTMLElement>(`[data-opt-idx="${idx}"]`);
    el?.scrollIntoView?.({ block: "nearest" });
  };

  const handleFindKeyDown = (e: React.KeyboardEvent) => {
    if (!flatItems.length) return;
    if (e.key === "ArrowDown") {
      e.preventDefault();
      userPicked.current = true;
      const next = (activeIdx + 1) % flatItems.length;
      setSelected(flatItems[next].value);
      scrollOptionIntoView(next);
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      userPicked.current = true;
      const next = (activeIdx - 1 + flatItems.length) % flatItems.length;
      setSelected(flatItems[next].value);
      scrollOptionIntoView(next);
    } else if (e.key === "Home") {
      e.preventDefault();
      userPicked.current = true;
      setSelected(flatItems[0].value);
      scrollOptionIntoView(0);
    } else if (e.key === "End") {
      e.preventDefault();
      userPicked.current = true;
      const last = flatItems.length - 1;
      setSelected(flatItems[last].value);
      scrollOptionIntoView(last);
    } else if (e.key === "Enter") {
      e.preventDefault();
      const hit = flatItems[activeIdx >= 0 ? activeIdx : 0];
      hit?.onSelect();
    }
  };

  if (!open) return null;

  const row = "flex h-11 cursor-pointer items-center gap-3 rounded-[10px] px-3 text-[15px] data-[selected=true]:bg-[var(--w-select)]";
  let runningIdx = 0;

  const dialog = (
    <>
      <div
        className="w-scrim fixed inset-0 z-50 bg-[rgb(15_23_42/0.34)] backdrop-blur-[3px]"
        onClick={closeSheet}
        aria-hidden="true"
      />
      <div
        ref={glass}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        aria-describedby={descId}
        data-dir="w"
        className="wn glass fixed top-[10vh] left-1/2 z-50 w-[720px] max-w-[calc(100%-32px)] -translate-x-1/2 overflow-clip rounded-[var(--r-sheet)] border border-[var(--w-line-2)] !bg-[var(--w-canvas)]/95 shadow-[var(--w-shadow-2)]"
      >
        <h2 id={titleId} className="sr-only">Search or ask</h2>
        <p id={descId} className="sr-only">Search records, get a fast Decision Brief, delegate a task to Assist, or draft a quick Outlook or Teams message.</p>
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--w-line)] px-4 py-2" role="tablist" aria-label="Command bar modes" data-testid="cmdk-mode-strip">
          <div className="inline-flex items-center gap-1">
            {(
              [
                { id: "find", label: "Find", icon: Search },
                { id: "decide", label: "Decide", icon: Zap },
                { id: "lease", label: "Delegate", icon: Workflow },
                { id: "relay", label: "Draft message", icon: Send },
              ] as const
            ).map((tab) => {
              const active = sheetMode === tab.id;
              const Icon = tab.icon;
              return (
                <button
                  key={tab.id}
                  type="button"
                  role="tab"
                  aria-selected={active}
                  onClick={() => {
                    setSheetMode(tab.id);
                    setAutoRunBot(false);
                  }}
                  data-testid={`cmdk-mode-${tab.id}`}
                  className={`inline-flex h-7 items-center gap-1.5 rounded-md px-2.5 text-[12px] font-medium transition-colors cursor-pointer ${
                    active
                      ? "bg-[var(--w-ink)] text-[var(--w-canvas)]"
                      : "text-[var(--w-ink-2)] hover:bg-[var(--w-select)] hover:text-[var(--w-ink)]"
                  }`}
                >
                  <Icon className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                  <span>{tab.label}</span>
                </button>
              );
            })}
          </div>
          <span className="hidden text-[11.5px] text-[var(--w-ink-3)] sm:inline">
            {sheetMode === "find"
              ? "Records & navigation · ⌘⇧D Decide"
              : sheetMode === "decide"
                ? "1-line verdict + A/B/C tradeoffs"
                : sheetMode === "lease"
                  ? "1-click Assist delegation"
                  : "2-line Outlook / Teams draft"}
          </span>
        </div>
        {sheetMode !== "find" ? (
          <div className="max-h-[540px] overflow-y-auto p-4">
            {(() => {
              const Panel = SyncDecisionBotPanel ?? LazyDecisionBotPanel;
              return (
                <Panel
                  mode={sheetMode}
                  onModeChange={(next) => {
                    setSheetMode(next);
                    setAutoRunBot(false);
                  }}
                  hideModeStrip
                  initialPrompt={q}
                  autoRunPrompt={autoRunBot}
                  pathname={activePathname}
                  onNavigate={() => onOpen(false)}
                  onNotify={(text) => tell({ text })}
                />
              );
            })()}
          </div>
        ) : (
          <div onKeyDown={handleFindKeyDown}>
            <div className="palette-field flex items-center gap-3 px-4">
              <Search className="size-5 text-[var(--w-ink-3)]" strokeWidth={2} />
              <input
                ref={inputRef}
                type="text"
                autoFocus
                role="combobox"
                aria-expanded="true"
                aria-autocomplete="list"
                aria-controls={listId}
                aria-activedescendant={activeOptionId}
                aria-label="Search or ask"
                value={q}
                onChange={(e) => {
                  userPicked.current = false;
                  setQ(e.target.value);
                }}
                placeholder={voiceInterim ? `Listening: “${voiceInterim}”` : "Search orders, suppliers, files, or ask..."}
                className="h-16 flex-1 bg-transparent text-[18px] outline-none placeholder:text-[var(--w-ink-3)]"
              />
              {searching && <span className="t-meta">Searching...</span>}
              <DeferredVoiceMic
                onTranscript={(text) => {
                  const clean = text.trim();
                  if (!clean) return;
                  userPicked.current = false;
                  setQ((prev) => {
                    const trimmed = prev.trimEnd();
                    return trimmed ? `${trimmed} ${clean}` : clean;
                  });
                  setVoiceInterim("");
                }}
                onInterim={setVoiceInterim}
              />
            </div>
            <div
              ref={listRef}
              id={listId}
              role="listbox"
              aria-label="Search results"
              className="max-h-[440px] overflow-y-auto p-2"
            >
              {flatItems.length === 0 && (
                <div className="px-3 py-5 text-[15px] text-[var(--w-ink-2)]">Nothing matches yet. Press Return to ask it.</div>
              )}
              {searchError && trimmedQ.length >= 2 && !hasSlash && (
                <div
                  role="alert"
                  data-testid="search-error-notice"
                  className="mx-2 mb-2 flex items-center justify-between gap-3 rounded-[10px] border border-[var(--w-line-2)] bg-[var(--w-well)] px-3 py-2 text-[13px] text-[var(--w-ink-2)]"
                >
                  <span className="min-w-0 truncate">Record search unavailable: {searchError}</span>
                  <button
                    type="button"
                    onClick={retrySearch}
                    className="shrink-0 cursor-pointer rounded-md border border-[var(--w-line-2)] bg-[var(--w-canvas)] px-2.5 py-1 text-[12px] font-medium text-[var(--w-ink)] hover:bg-[var(--w-select)]"
                  >
                    Retry
                  </button>
                </div>
              )}
              {groups.map((g) => (
                <div key={g.key} role="group" aria-label={g.heading} data-testid={g.testId}>
                  <div className="px-3 pt-3 pb-1 text-[13px] font-semibold text-[var(--w-ink-3)]">{g.heading}</div>
                  {g.items.map((item) => {
                    const optIdx = runningIdx++;
                    const isSel = item.value === activeValue;
                    return (
                      <div
                        key={item.key}
                        id={`${listId}-opt-${optIdx}`}
                        role="option"
                        aria-selected={isSel}
                        data-selected={isSel ? "true" : "false"}
                        data-opt-idx={optIdx}
                        data-testid={item.testId}
                        onClick={item.onSelect}
                        onPointerMove={() => {
                          userPicked.current = true;
                          if (selected !== item.value) setSelected(item.value);
                        }}
                        {...item.hoverProps}
                        className={row}
                      >
                        {item.content}
                      </div>
                    );
                  })}
                </div>
              ))}
            </div>
          </div>
        )}
      </div>
    </>
  );

  return typeof document !== "undefined" ? createPortal(dialog, document.body) : dialog;
}
