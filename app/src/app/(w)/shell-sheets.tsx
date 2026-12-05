"use client";

import { Command as Cmdk } from "cmdk";
import {
  ArrowLeft,
  ArrowUpRight,
  BookOpen,
  Building2,
  Calculator,
  Calendar,
  Check,
  ClipboardList,
  Copy,
  Database,
  ExternalLink,
  FileText,
  FolderOpen,
  History,
  MessageSquareText,
  Package,
  Search,
  Send,
  ShieldCheck,
  Slash,
  Sparkles,
  Truck,
  User,
  Workflow,
  X,
  Zap,
  type LucideIcon,
} from "@/lib/icons";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { Dialog } from "radix-ui";
import { RecordSummaryBlock } from "@/components/record-summary";
import { bizPage, bizPagePath, getObjectCore, getSource, peekFresh, peekPane, prefetchBizPage, prefetchRecordHref, prefetchRouteData, prefetchSource, searchFiles, sourceReadPath, suggest } from "@/lib/api";
import { cleanAlsoNumbered, fieldLabel, fieldValue, isInternalField, isUnsetDate, safeHref, typeLabel } from "@/lib/format";
import { suggestionMatchesQuery } from "@/lib/record-match";
import { useRecentRecords } from "@/lib/saved";
import { onViewingAs, viewingAs, type ViewingAs } from "@/lib/view-as";
import { hoverPrefetchProps } from "@/lib/prefetch";
import { handleLabel } from "../(main)/live";
import {
  PICKABLE_ASK_MODES,
  DEPARTMENT_SKILLS,
  SLASH_COMMANDS,
  buildAskHref,
  expandCommandPrompt,
  parseSlashInput,
} from "@/lib/ask-commands";
import { stashPending } from "@/lib/pending";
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
import { VoiceMicButton } from "@/components/voice-mic-button";
import { DecisionBotPanel, useSafePathname } from "@/components/companion/decision-bot-panel";
import { isDecideShortcut, type DecisionBotMode } from "@/components/companion/decision-bot";
import type { BizPage, ObjectPage, SourceView } from "@/lib/types";
import { useGlass } from "./glass";
import { readableFields, refFromView, refText } from "../_core/records";
import { startJob, useRecordSearch } from "../_core/search";
import { fileOpenHref, fileWhere, type FileHitWithContext } from "@/components/files";

type Tell = { text: string; undo?: () => void | Promise<void> };
type NavItem = { href: string; label: string; icon: React.ComponentType<{ className?: string; weight?: "duotone" | "fill" | "regular"; strokeWidth?: number }> };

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
    // Penalize noisy non-person labels filed under Person (e.g. "Invoice PS/PS-1")
    if (h.type === "Person" && /^(invoice|po|so|order|batch|credit|debit)\b/i.test(clean)) s -= 90;
    // Slight preference for canonical person names without bracket tags like "[1HR]"
    if (h.type === "Person" && /\[[^\]]+\]/.test(label)) s -= 8;
    return s;
  };
  const sorted = [...hits]
    .map((h, idx) => ({ h, s: score(h), idx }))
    .filter(({ h, s }) => !(h.type === "Person" && s < 0))
    .sort((a, b) => b.s - a.s || a.idx - b.idx);
  // If we have strong label matches (score >= 45), drop unrelated Person hits that don't even contain the query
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
  const router = useRouter();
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
  const { hits, searching, searchError, retrySearch } = useRecordSearch(q);
  const recent = useRecentRecords();
  // files by name or folder, beside the records: slower than the record search, so they join the list when they arrive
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
  const parsedSlash = useMemo(() => parseSlashInput(q), [q]);
  const rankedHits = useMemo(() => (parsedSlash.hasSlash ? [] : rankRecordHits(hits, q)), [hits, parsedSlash.hasSlash, q]);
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
  // owner 12-02: no slash commands or playbooks in search (prompt prefixes over the same Ask)
  const slashCommands = useMemo(() => [] as typeof SLASH_COMMANDS[number][], []);
  const askModes = useMemo(() => {
    const low = q.trim().toLowerCase();
    const list = PICKABLE_ASK_MODES.filter((m) => m.id !== "auto");
    if (!low) return list;
    if (parsedSlash.hasSlash) return list;
    return list.filter((m) => wordPrefixMatch(m.label, low));
  }, [parsedSlash.hasSlash, q]);
  const playbooks = useMemo(() => [] as typeof DEPARTMENT_SKILLS[number][], []);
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
    if (parsedSlash.hasSlash) return [];
    const low = trimmed.toLowerCase();
    return visible.filter(
      (b) => wordPrefixMatch(b.label, trimmed) || wordPrefixMatch(b.words, trimmed) || b.label.toLowerCase().includes(low),
    );
  }, [va, parsedSlash.hasSlash, q]);
  const filteredNav = useMemo(() => {
    const trimmed = q.trim();
    if (!trimmed) return nav;
    if (parsedSlash.hasSlash) return [];
    const low = trimmed.toLowerCase();
    return nav.filter((n) => wordPrefixMatch(n.label, trimmed) || n.label.toLowerCase().includes(low));
  }, [nav, parsedSlash.hasSlash, q]);
  const matchingPages = useMemo(() => {
    const trimmed = q.trim();
    if (!trimmed || parsedSlash.hasSlash) return [];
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
  }, [filteredBrowse, filteredNav, parsedSlash.hasSlash, q]);
  const [selected, setSelected] = useState("");
  const userPicked = useRef(false);
  const defaultSelection = useMemo(() => {
    const trimmed = q.trim();
    if (parsedSlash.hasSlash) {
      if (slashCommands.length > 0) return `cmd ${slashCommands[0].command} ${slashCommands[0].label}`;
      if (playbooks.length > 0) return `skill ${playbooks[0].title} ${playbooks[0].command}`;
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
    if (slashCommands.length > 0) return `cmd ${slashCommands[0].command} ${slashCommands[0].label}`;
    if (filteredNav.length > 0) return `go ${filteredNav[0].label}`;
    return "";
  }, [q, parsedSlash.hasSlash, matchingPages, recordHits, personHits, filteredBrowse, slashCommands, playbooks, filteredNav]);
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
  const go = (href: string) => { onOpen(false); router.push(href); };
  const row = "flex h-11 cursor-pointer items-center gap-3 rounded-[10px] px-3 text-[15px] data-[selected=true]:bg-[var(--w-select)]";
  const head = "[&_[cmdk-group-heading]]:px-3 [&_[cmdk-group-heading]]:pt-3 [&_[cmdk-group-heading]]:pb-1 [&_[cmdk-group-heading]]:text-[13px] [&_[cmdk-group-heading]]:font-semibold [&_[cmdk-group-heading]]:text-[var(--w-ink-3)]";
  return (
    <Dialog.Root
      open={open}
      onOpenChange={(o) => {
        onOpen(o);
        if (!o) {
          setQ("");
          setVoiceInterim("");
          setSheetMode("find");
          setAutoRunBot(false);
          userPicked.current = false;
        }
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className="w-scrim fixed inset-0 z-50 bg-[rgb(15_23_42/0.34)] backdrop-blur-[3px]" />
        <Dialog.Content
          ref={glass}
          data-dir="w"
          className="wn glass fixed top-[10vh] left-1/2 z-50 w-[720px] max-w-[calc(100%-32px)] -translate-x-1/2 overflow-clip rounded-[var(--r-sheet)] border border-[var(--w-line-2)] !bg-[var(--w-canvas)]/95 shadow-[var(--w-shadow-2)]"
          onOpenAutoFocus={(e) => {
            if (sheetMode !== "find") return;
            e.preventDefault();
            const el = inputRef.current;
            if (!el) return;
            el.focus();
            const len = el.value.length;
            try {
              el.setSelectionRange(len, len);
            } catch {
              /* ignore */
            }
          }}
        >
          <Dialog.Title className="sr-only">Search or ask</Dialog.Title>
          <Dialog.Description className="sr-only">Search records, get a fast Decision Brief, delegate a task to Assist, or draft a quick Outlook or Teams message.</Dialog.Description>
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
              <DecisionBotPanel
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
            </div>
          ) : (
          <Cmdk
            loop
            shouldFilter={false}
            label="Search or ask"
            value={selected}
            onValueChange={setSelected}
            onKeyDown={(e) => {
              if (e.key === "ArrowDown" || e.key === "ArrowUp" || e.key === "Home" || e.key === "End") {
                userPicked.current = true;
              }
            }}
          >
            <div className="palette-field flex items-center gap-3 px-4">
              <Search className="size-5 text-[var(--w-ink-3)]" strokeWidth={2} />
              <Cmdk.Input
                ref={inputRef}
                autoFocus
                aria-label="Search or ask"
                value={q}
                onValueChange={(next) => {
                  userPicked.current = false;
                  setQ(next);
                }}
                placeholder={voiceInterim ? `Listening: “${voiceInterim}”` : "Search orders, suppliers, files, or ask..."}
                className="h-16 flex-1 bg-transparent text-[18px] outline-none placeholder:text-[var(--w-ink-3)]"
              />
              {searching && <span className="t-meta">Searching...</span>}
              <VoiceMicButton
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
                size="md"
                label="Speak a command or search"
                data-testid="cmdk-voice-mic"
              />
            </div>
            <Cmdk.List
              className="max-h-[440px] overflow-y-auto p-2"
              onPointerMove={() => {
                userPicked.current = true;
              }}
            >
              <Cmdk.Empty className="px-3 py-5 text-[15px] text-[var(--w-ink-2)]">Nothing matches yet. Press Return to ask it.</Cmdk.Empty>
              {searchError && q.trim().length >= 2 && !parsedSlash.hasSlash && (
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
              {matchingPages.length > 0 && (
                <Cmdk.Group key="group-pages" heading="Pages & Workspaces" className={head} data-testid="cmdk-pages-group">
                  {matchingPages.map((p) => {
                    const Icon = p.icon;
                    return (
                      <Cmdk.Item
                        key={p.key}
                        value={p.value}
                        onSelect={() => go(p.href)}
                        {...hoverPrefetchProps(`search-page:${p.href}`, () => prefetchRouteData?.(p.href))}
                        className={row}
                      >
                        <Icon className="size-[18px] shrink-0 text-[var(--w-ink-2)]" strokeWidth={2} />
                        <span className="shrink-0 font-medium">{p.label}</span>
                        {p.hint && <span className="min-w-0 flex-1 truncate text-[13px] text-[var(--w-ink-3)]">{p.hint}</span>}
                      </Cmdk.Item>
                    );
                  })}
                </Cmdk.Group>
              )}
              {recordHits.length > 0 && (
                <Cmdk.Group key="group-records" heading="Records" className={head}>
                  {recordHits.map((h, idx) => {
                    const sub = formatHitSublabel(h, duplicateLabels);
                    const ont = ontologyObjectFromHandle(h.object_id);
                    return (
                      <Cmdk.Item
                        key={`${h.object_id}-${idx}`}
                        value={`rec-${idx}`}
                        onSelect={() => { onOpen(false); onRecord(h.object_id, h.open_url); }}
                        {...hoverPrefetchProps(`search-rec:${h.object_id}`, () => {
                          if (ont?.bizKind) prefetchBizPage?.(ont.bizKind, { record: ont.id });
                          else if (h.open_url) prefetchRecordHref?.(h.open_url);
                          else prefetchSource?.(h.object_id);
                        })}
                        className={row}
                      >
                        <FileText className="size-[18px] shrink-0 text-[var(--w-ink-2)]" strokeWidth={2} />
                        <span className="min-w-0 flex-1 truncate font-medium">{h.label}</span>
                        {sub && <span title={sub} className="max-w-[44%] shrink-0 truncate text-[13px] text-[var(--w-ink-3)]">{sub}</span>}
                        <span className="t-meta shrink-0">{typeLabel(h.type)}</span>
                      </Cmdk.Item>
                    );
                  })}
                </Cmdk.Group>
              )}
              {fileHits.for === q.trim() && fileHits.items.length > 0 && !parsedSlash.hasSlash && (
                <Cmdk.Group key="group-files" heading="Files" className={head}>
                  {fileHits.items.map((f, idx) => (
                    <Cmdk.Item key={`${f.handle}-${idx}`} value={`file-${idx} ${f.name}`} onSelect={() => go(fileOpenHref(f))} className={row}>
                      <FileText className="size-[18px] shrink-0 text-[var(--w-ink-2)]" strokeWidth={2} />
                      <span className="min-w-0 flex-1 truncate font-medium">{f.name}</span>
                      <span className="max-w-[44%] shrink-0 truncate text-[13px] text-[var(--w-ink-3)]">{fileWhere(f)}</span>
                    </Cmdk.Item>
                  ))}
                                  </Cmdk.Group>
              )}
              {personHits.length > 0 && (
                <Cmdk.Group key="group-people" heading="People" className={head}>
                  {personHits.map((h, idx) => {
                    const sub = formatHitSublabel(h, duplicateLabels);
                    return (
                      <Cmdk.Item
                        key={`${h.object_id}-${idx}`}
                        value={`person-${idx}`}
                        onSelect={() => { onOpen(false); onRecord(h.object_id, h.open_url); }}
                        {...hoverPrefetchProps(`search-rec:${h.object_id}`, () => {
                          if (h.open_url) prefetchRecordHref?.(h.open_url);
                          else prefetchSource?.(h.object_id);
                        })}
                        className={row}
                      >
                        <User className="size-[18px] shrink-0 text-[var(--w-ink-2)]" strokeWidth={2} />
                        <span className="min-w-0 flex-1 truncate font-medium">{h.label}</span>
                        {sub && <span title={sub} className="max-w-[44%] shrink-0 truncate text-[13px] text-[var(--w-ink-3)]">{sub}</span>}
                        <span className="t-meta shrink-0">{typeLabel(h.type)}</span>
                      </Cmdk.Item>
                    );
                  })}
                </Cmdk.Group>
              )}
              {q.trim() && (
                <Cmdk.Group key="group-do" heading="Actions" className={head}>
                  <Cmdk.Item value={`ask ${q}`} onSelect={() => go(`/ask?q=${encodeURIComponent(q.trim())}`)} className={row}><MessageSquareText className="size-[18px] text-[var(--w-teal)]" strokeWidth={2} />Ask “{q.trim()}”</Cmdk.Item>
                  <Cmdk.Item
                    value={`decide ${q}`}
                    onSelect={() => {
                      setAutoRunBot(true);
                      setSheetMode("decide");
                    }}
                    className={row}
                  >
                    <Zap className="size-[18px] text-[var(--w-accent)]" strokeWidth={2} />
                    Quick Decision Brief (A/B/C) for “{q.trim()}”
                  </Cmdk.Item>
                  <Cmdk.Item value={`job ${q}`} onSelect={async () => { onOpen(false); const r = await startJob(q); tell({ text: r.message }); if (r.ok) router.push("/assist?tab=working"); }} className={row}><Workflow className="size-[18px] text-[var(--w-amber)]" strokeWidth={2} />Give Assist the job “{q.trim()}”</Cmdk.Item>
                </Cmdk.Group>
              )}
              {!q.trim() && recent.length > 0 && (
                // 12-01 walk: the search opened with no recent items though Records keeps them
                <Cmdk.Group key="group-recent" heading="Recent" className={head}>
                  {recent.slice(0, 6).map((r) => (
                    <Cmdk.Item key={`recent-${r.href}`} value={`recent ${r.href}`} onSelect={() => go(r.href)} className={row} data-testid="search-recent">
                      <History className="size-[18px] shrink-0 text-[var(--w-ink-2)]" strokeWidth={2} />
                      <span className="min-w-0 flex-1 truncate font-medium">{r.label}</span>
                      <span className="shrink-0 text-[13px] text-[var(--w-ink-3)]">{typeLabel(r.type)}</span>
                    </Cmdk.Item>
                  ))}
                </Cmdk.Group>
              )}
              {!q.trim() && filteredBrowse.length > 0 && (
                <Cmdk.Group key="group-browse" heading="Workspaces" className={head}>
                  {filteredBrowse.map((b) => (
                    <Cmdk.Item
                      key={b.id}
                      value={`browse ${b.id}`}
                      onSelect={() => go(b.href)}
                      {...hoverPrefetchProps(`search-browse:${b.href}`, () => prefetchRouteData?.(b.href))}
                      className={row}
                    >
                      <b.icon className={`size-[18px] shrink-0 ${b.id === "all" ? "text-[var(--w-accent)]" : "text-[var(--w-ink-2)]"}`} strokeWidth={2} />
                      <span className={`shrink-0 ${b.id === "all" ? "font-semibold" : "font-medium"}`}>{b.label}</span>
                      <span className="min-w-0 flex-1 truncate text-[13px] text-[var(--w-ink-3)]">{b.hint}</span>
                    </Cmdk.Item>
                  ))}
                </Cmdk.Group>
              )}
              {slashCommands.length > 0 && (
                <Cmdk.Group key="group-commands" heading="Commands" className={head}>
                  {slashCommands.map((cmd) => (
                    <Cmdk.Item
                      key={cmd.id}
                      value={`cmd ${cmd.command} ${cmd.label}`}
                      onSelect={() => {
                        const prompt = expandCommandPrompt(cmd, parsedSlash.args);
                        stashPending(prompt, []);
                        go(
                          buildAskHref({
                            q: prompt,
                            mode: cmd.mode,
                            format: cmd.defaultFormat,
                            sources: [...cmd.recommendedSources],
                          }),
                        );
                      }}
                      className={row}
                    >
                      <Slash className="size-[18px] shrink-0 text-[var(--w-teal)]" strokeWidth={2} />
                      <span className="font-mono text-[13px] font-semibold text-[var(--w-teal)]">{cmd.command}</span>
                      <span className="shrink-0 font-medium">{cmd.label}</span>
                      <span className="min-w-0 flex-1 truncate text-[13px] text-[var(--w-ink-3)]">{cmd.description}</span>
                    </Cmdk.Item>
                  ))}
                </Cmdk.Group>
              )}
              {askModes.length > 0 && (
                <Cmdk.Group key="group-modes" heading="Modes" className={head}>
                  {askModes.map((mode) => (
                    <Cmdk.Item
                      key={mode.id}
                      value={`mode ${mode.label}`}
                      onSelect={() => {
                        const seed = q.trim().startsWith("/") ? "" : q.trim();
                        if (seed) stashPending(seed, []);
                        go(
                          buildAskHref({
                            q: seed || undefined,
                            mode: mode.id,
                            sources: [...mode.defaultSources],
                          }),
                        );
                      }}
                      className={row}
                    >
                      <Sparkles className="size-[18px] shrink-0 text-[var(--w-ink-2)]" strokeWidth={2} />
                      <span className="shrink-0 font-medium">{mode.label}</span>
                      <span className="min-w-0 flex-1 truncate text-[13px] text-[var(--w-ink-3)]">{mode.description}</span>
                    </Cmdk.Item>
                  ))}
                </Cmdk.Group>
              )}
              {playbooks.length > 0 && (
                <Cmdk.Group key="group-playbooks" heading="Playbooks" className={head}>
                  {playbooks.map((skill) => (
                    <Cmdk.Item
                      key={skill.id}
                      value={`skill ${skill.title} ${skill.command}`}
                      onSelect={() => {
                        stashPending(skill.prompt, []);
                        go(
                          buildAskHref({
                            q: skill.prompt,
                            mode: skill.mode,
                            format: skill.defaultFormat,
                            sources: [...skill.sources],
                            skill: skill.id,
                          }),
                        );
                      }}
                      className={row}
                    >
                      <BookOpen className="size-[18px] shrink-0 text-[var(--w-ink-2)]" strokeWidth={2} />
                      <span className="shrink-0 font-medium">{skill.title}</span>
                      <span className="min-w-0 flex-1 truncate text-[13px] capitalize text-[var(--w-ink-3)]">{skill.department}</span>
                    </Cmdk.Item>
                  ))}
                </Cmdk.Group>
              )}
              {!q.trim() && filteredNav.length > 0 && (
                <Cmdk.Group key="group-goto" heading="Go to" className={head}>
                  {filteredNav.map((n) => (
                    <Cmdk.Item
                      key={n.href}
                      value={`go ${n.label}`}
                      onSelect={() => go(n.href)}
                      {...hoverPrefetchProps(`search-nav:${n.href}`, () => prefetchRouteData?.(n.href))}
                      className={row}
                    >
                      <n.icon className="size-[18px] text-[var(--w-ink-2)]" strokeWidth={2} />{n.label}
                    </Cmdk.Item>
                  ))}
                </Cmdk.Group>
              )}
            </Cmdk.List>
          </Cmdk>
          )}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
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
  // Deduplicate exact repeated space-separated sequences (e.g. "OR1000153737 OR1000153737" -> "OR1000153737")
  const parts = out.split(/\s+/);
  if (parts.length >= 2 && parts.length % 2 === 0) {
    const half = parts.length / 2;
    const left = parts.slice(0, half).join(" ");
    const right = parts.slice(half).join(" ");
    if (left.toLowerCase() === right.toLowerCase()) {
      out = left;
    }
  }
  // Deduplicate adjacent identical tokens (e.g. "PO100090 PO100090" or "A, A") without splitting formatted numbers ($64,103.36)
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

/** Map synonymous ID labels to a single canonical group so equal values are never shown twice. */
function idCanonicalGroup(lowLabel: string): string | null {
  if (/^(?:batch code|batch number|batch no|lot number|lot no|lot code|lot)$/.test(lowLabel)) return "batch_id";
  if (/^(?:code|erp code|number|no|customer code|customer number|vendor code|vendor number|supplier code|item code|item number|sku)$/.test(lowLabel)) return "erp_code";
  if (/^(?:order number|order no|sales order number|purchase order number|document number|document no)$/.test(lowLabel)) return "doc_number";
  return null;
}

const RAW_ERP_KEY_HINT_RE =
  /^(?:row\.)?(?:amt|audt|cnt|sw|idinvc|docnbr|invnumber|idcust|namcust|idvend|vendname|dateinvc|datedoc|datedue|codecurn|currcode|exchrate|textdesc|pk|version_?id|batch_?id)/i;

/**
 * Clean, merge, and deduplicate raw peek field pairs:
 * - Maps Sage 300 / ERP columns to plain-English labels, collapses equal HC/TC totals, suppresses zero/audit noise
 * - Strips internal namespace prefixes (`bc:`, `filemaker:`, `portal:`, `sage:`)
 * - Deduplicates repeated space-separated values (`OR1000153737 OR1000153737`)
 * - Combines `quantity` + `quantity unit` / `uom` into one crisp row (`135 ea`)
 * - Merges `* currency` companion rows into formatted amounts
 * - Deduplicates redundant ID rows (`Batch code` / `Lot number` / `Batch number`, `Code` / `ERP code`)
 */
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
    // Skip standalone "* currency" companion rows when the corresponding figure row exists
    const curMatch = /^(.+?)\s+currency$/i.exec(low);
    if (curMatch && decoded.some(([other]) => other.toLowerCase() === curMatch[1].trim())) {
      continue;
    }
    // Skip standalone "* unit" / "unit" / "uom" companion rows when combined into the quantity row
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

/** Render peek field values with clickable `mailto:` links and interactive record-number chips. */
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

/** Extract clean display fields from an ObjectCore payload for ontology types without a BizPage door (e.g. SalesInvoice, AssemblyOrder). */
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
export function RecordSheet({ handle, page, onClose }: { handle: string | null; page?: string | null; onClose: () => void }) {
  const router = useRouter();
  const glass = useGlass<HTMLDivElement>({ bezel: 14, depth: 26, blur: 6, saturate: 1.8, legible: 0, bright: 1.02, dispersion: 0.06 });

  // Internal navigation stack so clicking record chips inside RecordSheet pushes cleanly with ← Back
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

  // Ontology IDs with neither a BizPage nor an ObjectCore peek navigate directly to their full page.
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

  const canGoBack = navStack.length > 0 || returnLabel !== null;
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
    window.setTimeout(() => setCopiedRef(false), 1800);
  };

  const isEmailView = Boolean(loadedView && loadedView.system === "Email");
  const isTeamsView = Boolean(loadedView && loadedView.system === "Teams");

  return (
    <Dialog.Root open={!!activeHandle} onOpenChange={(o) => !o && handleCloseAll()}>
      <Dialog.Portal>
        <Dialog.Overlay className="w-scrim fixed inset-0 z-50 bg-[var(--w-scrim)] backdrop-blur-[2px]" />
        <Dialog.Content
          ref={glass}
          data-dir="w"
          data-testid="record-sheet"
          className={`wn glass sheet fixed inset-0 z-50 flex h-[100dvh] max-h-[100dvh] flex-col overflow-clip sm:inset-y-auto sm:top-3 sm:right-3 sm:left-auto sm:h-auto sm:min-h-[300px] sm:max-h-[calc(100dvh-24px)] ${wide ? "sm:w-[min(560px,calc(100vw-24px))]" : "sm:w-[min(480px,calc(100vw-24px))]"} sm:rounded-[var(--r-sheet)] shadow-[var(--w-shadow-sheet)]`}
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
                  <span>{navStack.length > 0 ? "Back" : returnLabel ? `Back to ${returnLabel}` : "Back"}</span>
                </button>
              )}
              <p className="t-meta" data-testid="record-sheet-system">{sheetLabel}</p>
              <Dialog.Title className="t-page mt-0.5" data-testid="record-sheet-title">{sheetTitle}</Dialog.Title>
            </div>
            <Dialog.Close aria-label="Close" className="btn btn-quiet btn-sm !px-2"><X className="size-5" /></Dialog.Close>
          </div>
          <Dialog.Description className="sr-only">The record&apos;s fields as read from the system that holds it, with a link to open it there when one exists.</Dialog.Description>
          {(extUrl || resolvedPage || copyRefValue || identity.onPremSystem) && (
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
              {!extUrl && identity.onPremSystem && (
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
      const label = humanizePeekLabel(f.label);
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
