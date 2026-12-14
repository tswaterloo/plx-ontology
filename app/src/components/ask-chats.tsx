"use client";

import * as Menu from "@radix-ui/react-dropdown-menu";
import { Ellipsis, FileSpreadsheet, FileText, Layers, Loader2, MessageSquare, PanelLeftClose, Pin, Plus, Search, Users, X } from "@/lib/icons";
import Link from "next/link";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { fastLazy } from "@/lib/fast-lazy";
import { getAskChats, getSharedAskChats, getWorkThread, peekAskChats, prefetchWorkThread, updateAskChat, type AskSharedChatItem } from "@/lib/api";
import type { CanvasArtifact } from "@/components/ask-answer-helpers";
import { compactAge, sentenceChatTitle as cleanChatTitle } from "@/lib/chat-format";
import { cn } from "@/lib/cn";
import { plainError } from "@/lib/errors";
import { formatDateTime, safeHref } from "@/lib/format";
import { useShortcut } from "@/lib/platform";
import { hoverPrefetchProps } from "@/lib/prefetch";
import { onSessionReset } from "@/lib/session-cache";
import { useAskRunning } from "@/lib/thread";
import { openHref } from "@/lib/api-links";
import type { Answer, AskChat, AskChats } from "@/lib/types";

const AskShareDialog = fastLazy(() =>
  import("@/components/ask-share-dialog").then((m) => m.AskShareDialog),
);

export { cleanChatTitle, compactAge };

/** Rows drawn at first; more are drawn as the list is scrolled, so every chat is reachable and none is cut. */
const DRAW_STEP = 60;

type Entry = { head: AskChat; same: AskChat[] };
const said = (c: AskChat) => cleanChatTitle(c.title, c.named).toLowerCase();

/** One entry per distinct title, newest first; the older chats with the same title ride behind it, still reachable. A chat you named is its own entry. */
function collapse(chats: AskChat[]): Entry[] {
  const out: Entry[] = [];
  const seen = new Map<string, Entry>();
  for (const c of chats) {
    const key = c.named ? `n:${c.conversation_id}` : said(c);
    const hit = seen.get(key);
    if (hit) hit.same.push(c);
    else {
      const e = { head: c, same: [] };
      seen.set(key, e);
      out.push(e);
    }
  }
  return out;
}

export const GROUPS = ["Today", "Yesterday", "Previous 7 days", "Previous 30 days", "Older"] as const;
/** Which time heading a chat sits under, by the calendar days between now and its last question. */
export function groupOf(last: string, now: Date): (typeof GROUPS)[number] {
  const t = new Date(last);
  if (Number.isNaN(t.getTime())) return "Older";
  const day = (d: Date) => Date.UTC(d.getFullYear(), d.getMonth(), d.getDate());
  const days = Math.round((day(now) - day(t)) / 86_400_000);
  if (days <= 0) return "Today";
  if (days === 1) return "Yesterday";
  if (days <= 7) return "Previous 7 days";
  if (days <= 30) return "Previous 30 days";
  return "Older";
}

function newestFirst(a: AskChat, b: AskChat): number {
  const ta = new Date(a.last_at).getTime();
  const tb = new Date(b.last_at).getTime();
  const va = Number.isNaN(ta) ? 0 : ta;
  const vb = Number.isNaN(tb) ? 0 : tb;
  return vb - va;
}

function ChatListSkeleton() {
  const widths = ["w-4/5", "w-3/5", "w-11/12", "w-2/3", "w-3/4"];
  return (
    <div className="space-y-[18px] pt-1" aria-busy="true" aria-label="Loading chats" data-testid="ask-chats-skeleton">
      <div>
        <div className="mx-2.5 mb-2 h-3 w-12 rounded bg-surface-2/90 skeleton-shimmer" />
        <div className="space-y-1">
          {widths.map((w, i) => (
            <div key={i} className="flex h-8 items-center rounded-lg px-2.5">
              <div className={cn("h-3.5 rounded bg-surface-2/80 skeleton-shimmer", w)} />
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}

/**
 * Your Ask conversations, styled as a calm desktop rail: full-width New chat and quiet borderless
 * search on top, then Pinned, Today, Yesterday, Previous 7 days, and Older groups with crisp
 * relative timestamps in the right column and a Liquid Glass hover action pill that fades cleanly
 * without ever colliding with title text.
 */
export interface AskDrawerFile {
  id: string;
  name: string;
  kind: string;   // the file's own kind (any file the Ask can build)
  size: number;
  downloadUrl: string;
  date: string;
  conversationId?: string | null;
}

const DELIVERABLE_CHAT_RE =
  /\b(?:xlsx|docx|pptx|pdf|excel|spreadsheet|workbook|word\s+doc(?:ument)?|powerpoint|slide\s*deck|deck|presentation|report|brief|memo|proposal|audit|export|sheet|template|summary\s+doc)\b/i;
const TEST_CHAT_RE = /\b(?:smoke\s*test|e2e\s*test|playwright|vitest|dummy\s*test)\b/i;

function isDeliverableChat(chat: AskChat): boolean {
  const raw = chat.title || "";
  if (TEST_CHAT_RE.test(raw)) return false;
  return DELIVERABLE_CHAT_RE.test(raw);
}

function fileExtKind(name: string): "xlsx" | "pdf" | "docx" {
  const lower = name.toLowerCase();
  if (lower.endsWith(".xlsx") || lower.endsWith(".csv") || /\b(?:xlsx|excel|spreadsheet|workbook|sheet)\b/i.test(lower)) {
    return "xlsx";
  }
  if (lower.endsWith(".pdf") || /\bpdf\b/i.test(lower)) return "pdf";
  return "docx";
}

function toDocumentArtifact(file: AskDrawerFile): CanvasArtifact {
  const sizeKb = file.size > 0 ? Math.max(1, Math.round(file.size / 1024)) : 0;
  return {
    id: `doc:${file.id}`,
    kind: "document",
    title: file.name,
    subtitle: sizeKb > 0 ? `${sizeKb} KB` : "Generated file",
    question: file.name,
    documents: [
      {
        name: file.name,
        kind: file.kind,
        size: file.size,
        download_url: file.downloadUrl,
      },
    ],
  };
}

/** Session-local fallback cache so a live chat that just finished streaming never vanishes from Today if the server index lags. */
const SESSION_CHATS = new Map<string, AskChat>();
/** Chats whose live stream completed locally in this session so stale server `running: true` flags never keep the spinner stuck. */
const SESSION_FINISHED = new Set<string>();
/** Generated files observed in this browser session (keyed by downloadUrl). */
const SESSION_FILES = new Map<string, AskDrawerFile>();

onSessionReset(() => {
  SESSION_CHATS.clear();
  SESSION_FINISHED.clear();
  SESSION_FILES.clear();
});

export function AskChatList({
  current,
  liveChats,
  sessionFiles,
  refreshKey,
  onNew,
  onOpenFile,
  onOpenChat,
  onCollapse,
  className,
}: {
  current?: string | null;
  liveChats?: AskChat[];
  sessionFiles?: AskDrawerFile[];
  refreshKey?: unknown;
  onNew: () => void;
  onOpenFile?: (artifact: CanvasArtifact) => void;
  onOpenChat?: (conversationId: string) => void;
  onCollapse?: () => void;
  className?: string;
}) {
  const [drawerTab, setDrawerTab] = useState<"chats" | "files">("chats");
  const [openingFileId, setOpeningFileId] = useState<string | null>(null);
  const [sessionFilesVersion, setSessionFilesVersion] = useState(0);
  const mountedRef = useRef(true);
  const openFileReqRef = useRef(0);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);
  const [q, setQ] = useState("");
  // Keep initial render identical between SSR and client hydration (skeleton); hydrate cached
  // chats immediately on mount in useEffect to prevent React #418 hydration mismatches.
  const [list, setList] = useState<AskChats | null>(null);
  useEffect(() => {
    const cached = peekAskChats?.();
    if (cached) setList((cur) => cur ?? cached);
  }, []);
  const [problem, setProblem] = useState<string | null>(null);
  const [renaming, setRenaming] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<string | null>(null);
  const [sharing, setSharing] = useState<AskChat | null>(null);
  const [sharedChats, setSharedChats] = useState<AskSharedChatItem[]>([]);
  const [drawn, setDrawn] = useState(DRAW_STEP);
  const [open, setOpen] = useState<Set<string>>(new Set());
  const more = useRef<HTMLDivElement>(null);
  const { mod } = useShortcut();
  const newChatShortcut = mod === "⌘" ? "⌘⇧O" : "Ctrl+Shift+O";

  const { runningIds, runningChats } = useAskRunning();

  // Remember live/running chats in this browser session so completing a stream never wipes them from the sidebar
  // and immediately clears `running: false` the instant streaming finishes.
  useEffect(() => {
    const activeIds = new Set<string>(runningIds);
    for (const rc of runningChats) {
      activeIds.add(rc.conversation_id);
      SESSION_FINISHED.delete(rc.conversation_id);
      const existing = SESSION_CHATS.get(rc.conversation_id);
      SESSION_CHATS.set(rc.conversation_id, {
        conversation_id: rc.conversation_id,
        title: rc.title || existing?.title || "New chat",
        named: existing?.named ?? false,
        pinned: existing?.pinned ?? false,
        questions: Math.max(1, existing?.questions ?? 1),
        last_at: rc.started_at || existing?.last_at || new Date().toISOString(),
        running: true,
      });
    }
    if (liveChats) {
      for (const lc of liveChats) {
        if (!lc.conversation_id) continue;
        const isRunning = Boolean(lc.running || activeIds.has(lc.conversation_id));
        if (isRunning) {
          activeIds.add(lc.conversation_id);
          SESSION_FINISHED.delete(lc.conversation_id);
        } else {
          SESSION_FINISHED.add(lc.conversation_id);
        }
        const existing = SESSION_CHATS.get(lc.conversation_id);
        SESSION_CHATS.set(lc.conversation_id, {
          ...existing,
          ...lc,
          pinned: existing?.pinned ?? lc.pinned,
          running: isRunning,
        });
      }
    }
    for (const [id, sc] of SESSION_CHATS.entries()) {
      if (sc.running && !activeIds.has(id)) {
        SESSION_FINISHED.add(id);
        SESSION_CHATS.set(id, { ...sc, running: false });
      }
    }
  }, [runningIds, runningChats, liveChats]);

  useEffect(() => {
    const c = new AbortController();
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    // a search waits for the typing to pause; the first read and a refresh go at once
    const t = setTimeout(
      () =>
        getAskChats(q, c.signal).then(
          (got) => {
            setList(got);
            setProblem(null);
            // If the server list has not indexed the just-finished current chat yet, re-check once gently.
            if (!q && current && got.available !== false && !got.chats.some((x) => x.conversation_id === current)) {
              retryTimer = setTimeout(() => {
                if (c.signal.aborted) return;
                getAskChats("", c.signal).then((again) => {
                  if (!c.signal.aborted) setList(again);
                }, () => undefined);
              }, 1500);
            }
          },
          (e) => {
            if (!c.signal.aborted) setProblem(plainError(e));
          },
        ),
      q ? 250 : 0,
    );
    return () => {
      clearTimeout(t);
      if (retryTimer) clearTimeout(retryTimer);
      c.abort();
    };
  }, [q, refreshKey, current]);

  useEffect(() => {
    const c = new AbortController();
    getSharedAskChats?.(c.signal)
      ?.then(
        (res) => {
          if (c.signal.aborted) return;
          if (res?.available === false) {
            setSharedChats([]);
          } else {
            setSharedChats(res?.chats ?? []);
          }
        },
        () => undefined,
      );
    return () => c.abort();
  }, [refreshKey]);

  const change = useCallback(
    (chat: AskChat, body: { name?: string; pinned?: boolean; deleted?: boolean }) => {
      if (body.deleted) {
        SESSION_CHATS.delete(chat.conversation_id);
      } else if (SESSION_CHATS.has(chat.conversation_id)) {
        const prev = SESSION_CHATS.get(chat.conversation_id)!;
        SESSION_CHATS.set(chat.conversation_id, {
          ...prev,
          ...(body.name !== undefined ? { title: body.name, named: true } : {}),
          ...(body.pinned !== undefined ? { pinned: body.pinned } : {}),
        });
      }
      updateAskChat(chat.conversation_id, body).then(
        (got) => {
          setProblem(null);
          // the server answers with the whole list; a search in progress reads its own again
          if (q) getAskChats(q).then(setList, () => undefined);
          else setList(got);
          if (body.deleted && chat.conversation_id === current) onNew();
        },
        (e) => setProblem(plainError(e)),
      );
    },
    [q, current, onNew],
  );

  const baseChats = list?.chats ?? [];
  const mergedChats: AskChat[] = (() => {
    const liveById = new Map<string, AskChat>();
    for (const lc of liveChats ?? []) {
      if (lc.conversation_id) liveById.set(lc.conversation_id, lc);
    }
    const out = baseChats.map((c) => {
      if (runningIds.has(c.conversation_id)) return { ...c, running: true };
      const live = liveById.get(c.conversation_id);
      if (live !== undefined) return { ...c, running: Boolean(live.running) };
      if (SESSION_FINISHED.has(c.conversation_id)) return { ...c, running: false };
      return c;
    });
    const seenIds = new Set(out.map((c) => c.conversation_id));
    const extras: AskChat[] = [];
    for (const rc of runningChats) {
      if (seenIds.has(rc.conversation_id)) continue;
      seenIds.add(rc.conversation_id);
      extras.push({
        conversation_id: rc.conversation_id,
        title: rc.title,
        named: false,
        pinned: false,
        questions: 1,
        last_at: rc.started_at,
        running: true,
      });
    }
    for (const lc of liveChats ?? []) {
      if (!lc.conversation_id || seenIds.has(lc.conversation_id)) continue;
      seenIds.add(lc.conversation_id);
      extras.push({ ...lc, running: Boolean(lc.running || runningIds.has(lc.conversation_id)) });
    }
    for (const sc of SESSION_CHATS.values()) {
      if (seenIds.has(sc.conversation_id)) continue;
      seenIds.add(sc.conversation_id);
      const isRunning = runningIds.has(sc.conversation_id) || Boolean(liveById.get(sc.conversation_id)?.running);
      extras.push({ ...sc, running: isRunning });
    }
    const combined = extras.length ? [...extras, ...out] : out;
    const needle = q.trim().toLowerCase();
    if (!needle) return combined;
    return combined.filter((c) => {
      const cleaned = cleanChatTitle(c.title, c.named).toLowerCase();
      return cleaned.includes(needle) || c.title.toLowerCase().includes(needle);
    });
  })();
  const chats = mergedChats;
  const pinned = chats.filter((c) => c.pinned).sort(newestFirst);
  const entries = collapse(chats.filter((c) => !c.pinned).sort(newestFirst));
  // the rows still to draw: as the foot of the list scrolls into view, the next batch is drawn
  const total = entries.reduce((n, e) => n + 1 + (open.has(e.head.conversation_id) ? e.same.length : 0), 0);
  useEffect(() => {
    const el = more.current;
    if (!el || drawn >= entries.length) return;
    if (typeof IntersectionObserver === "undefined") {
      setDrawn(entries.length);
      return;
    }
    const io = new IntersectionObserver((hit) => hit.some((h) => h.isIntersecting) && setDrawn((n) => n + DRAW_STEP), { rootMargin: "200px" });
    io.observe(el);
    return () => io.disconnect();
  }, [drawn, entries.length, total]);

  const now = new Date();
  const row = (chat: AskChat, extra?: { count?: number; open?: boolean; onToggle?: () => void; nested?: boolean }) => (
    <ChatRow
      key={chat.conversation_id}
      chat={chat}
      active={chat.conversation_id === current}
      renaming={renaming === chat.conversation_id}
      deleting={deleting === chat.conversation_id}
      count={extra?.count}
      expanded={extra?.open}
      onToggle={extra?.onToggle}
      nested={extra?.nested}
      onRename={(name) => {
        setRenaming(null);
        if (name !== null && name.trim() && name.trim() !== chat.title) change(chat, { name: name.trim() });
      }}
      onMenu={(what) => {
        if (what === "rename") setRenaming(chat.conversation_id);
        else if (what === "pin") change(chat, { pinned: !chat.pinned });
        else if (what === "share") setSharing(chat);
        else setDeleting(chat.conversation_id);
      }}
      onDelete={(sure) => {
        setDeleting(null);
        if (sure) change(chat, { deleted: true });
      }}
    />
  );
  const entry = (e: Entry) => {
    const id = e.head.conversation_id;
    const isOpen = open.has(id);
    return [
      row(e.head, {
        count: e.same.length ? e.same.length + 1 : undefined,
        open: isOpen,
        onToggle: () =>
          setOpen((cur) => {
            const next = new Set(cur);
            if (!next.delete(id)) next.add(id);
            return next;
          }),
      }),
      ...(isOpen ? e.same.map((c) => row(c, { nested: true })) : []),
    ];
  };

  const shown = entries.slice(0, drawn);
  const filteredShared = (() => {
    const needle = q.trim().toLowerCase();
    if (!needle) return sharedChats;
    return sharedChats.filter((s) => {
      const cleaned = cleanChatTitle(s.title, s.named).toLowerCase();
      return (
        cleaned.includes(needle) ||
        s.title.toLowerCase().includes(needle) ||
        s.owner_name.toLowerCase().includes(needle)
      );
    });
  })();
  useEffect(() => {
    let added = false;
    for (const sf of sessionFiles ?? []) {
      if (sf.downloadUrl) {
        const prev = SESSION_FILES.get(sf.downloadUrl);
        if (!prev || prev.name !== sf.name || prev.size !== sf.size) added = true;
        SESSION_FILES.set(sf.downloadUrl, sf);
      }
    }
    if (added) setSessionFilesVersion((v) => v + 1);
  }, [sessionFiles]);

  type FileRowEntry =
    | { source: "doc"; id: string; name: string; ext: "xlsx" | "pdf" | "docx"; date: string; file: AskDrawerFile }
    | { source: "chat"; id: string; name: string; ext: "xlsx" | "pdf" | "docx"; date: string; chat: AskChat };

  const fileEntries = useMemo<FileRowEntry[]>(() => {
    void sessionFilesVersion;
    const out: FileRowEntry[] = [];
    const seenUrls = new Set<string>();
    const seenChatIds = new Set<string>();

    const allSessionDocs: AskDrawerFile[] = [];
    for (const sf of sessionFiles ?? []) {
      if (sf.downloadUrl && !seenUrls.has(sf.downloadUrl)) {
        seenUrls.add(sf.downloadUrl);
        allSessionDocs.push(sf);
      }
    }
    for (const sf of SESSION_FILES.values()) {
      if (sf.downloadUrl && !seenUrls.has(sf.downloadUrl)) {
        seenUrls.add(sf.downloadUrl);
        allSessionDocs.push(sf);
      }
    }
    allSessionDocs.sort((a, b) => new Date(b.date).getTime() - new Date(a.date).getTime());
    for (const sf of allSessionDocs) {
      if (sf.conversationId) seenChatIds.add(sf.conversationId);
      out.push({
        source: "doc",
        id: sf.id || sf.downloadUrl,
        name: sf.name,
        ext: fileExtKind(sf.name),
        date: sf.date,
        file: sf,
      });
    }

    const deliverableChats = [...chats].filter(isDeliverableChat).sort(newestFirst);
    for (const chat of deliverableChats) {
      if (seenChatIds.has(chat.conversation_id)) continue;
      seenChatIds.add(chat.conversation_id);
      const label = cleanChatTitle(chat.title, chat.named);
      out.push({
        source: "chat",
        id: `chat:${chat.conversation_id}`,
        name: label,
        ext: fileExtKind(chat.title),
        date: chat.last_at,
        chat,
      });
    }

    const needle = q.trim().toLowerCase();
    if (!needle) return out;
    return out.filter((item) => item.name.toLowerCase().includes(needle));
  }, [chats, q, sessionFiles, sessionFilesVersion]);

  const handleOpenDrawerFile = useCallback(
    async (entry: FileRowEntry) => {
      const reqId = ++openFileReqRef.current;
      if (entry.source === "doc") {
        setOpeningFileId(null);
        if (onOpenFile) {
          onOpenFile(toDocumentArtifact(entry.file));
          return;
        }
        const href = safeHref(entry.file.downloadUrl);
        if (href && typeof window !== "undefined") {
          openHref(href);
        }
        return;
      }

      const convId = entry.chat.conversation_id;
      setOpeningFileId(entry.id);
      try {
        const thread = await getWorkThread(`ask:${convId}`);
        if (!mountedRef.current || openFileReqRef.current !== reqId) return;
        const turns = thread.resume?.turns ?? [];
        for (let i = turns.length - 1; i >= 0; i--) {
          const ans = turns[i]?.answer as unknown as Answer | null | undefined;
          const docs = ans?.documents ?? [];
          if (docs.length > 0) {
            const doc = docs[docs.length - 1];
            const found: AskDrawerFile = {
              id: doc.download_url,
              name: doc.name,
              kind: doc.kind,
              size: doc.size,
              downloadUrl: doc.download_url,
              date: entry.chat.last_at,
              conversationId: convId,
            };
            SESSION_FILES.set(found.downloadUrl, found);
            setSessionFilesVersion((v) => v + 1);
            if (onOpenFile) {
              onOpenFile(toDocumentArtifact(found));
            } else {
              const href = safeHref(found.downloadUrl);
              if (href && typeof window !== "undefined") openHref(href);
            }
            return;
          }
        }
        if (onOpenChat) {
          onOpenChat(convId);
        } else if (typeof window !== "undefined") {
          window.location.assign(`/ask?c=${encodeURIComponent(convId)}`);
        }
      } catch {
        if (!mountedRef.current || openFileReqRef.current !== reqId) return;
        if (onOpenChat) {
          onOpenChat(convId);
        } else if (typeof window !== "undefined") {
          window.location.assign(`/ask?c=${encodeURIComponent(convId)}`);
        }
      } finally {
        if (mountedRef.current && openFileReqRef.current === reqId) {
          setOpeningFileId((cur) => (cur === entry.id ? null : cur));
        }
      }
    },
    [onOpenChat, onOpenFile],
  );

  const heading = "px-2.5 pb-1 text-[11px] font-semibold tracking-[0.02em] text-faint";
  const loading = list === null && !problem;

  return (
    <nav className={cn("flex min-h-0 flex-col bg-sidebar", className)} aria-label="Chats" data-testid="ask-chats">
      <div className="flex shrink-0 items-center gap-1.5 px-2.5 pt-2.5 pb-2">
        <button
          type="button"
          onClick={onNew}
          aria-label="New chat"
          title={`New chat (${newChatShortcut})`}
          className="flex h-8 min-w-0 flex-1 items-center justify-between gap-2 rounded-lg border border-border bg-surface px-2.5 text-[13px] font-medium text-fg shadow-sm transition-colors duration-150 hover:border-border-strong hover:bg-surface-2 cursor-pointer"
          data-testid="new-chat"
        >
          <span className="flex min-w-0 items-center gap-1.5">
            <Plus className="size-3.5 shrink-0 text-muted" strokeWidth={2.2} aria-hidden />
            <span className="truncate">New chat</span>
          </span>
          <kbd className="shrink-0 font-sans text-[10.5px] font-normal tracking-tight text-faint">{newChatShortcut}</kbd>
        </button>
        {onCollapse && (
          <button
            type="button"
            onClick={onCollapse}
            aria-label="Hide chats"
            title="Hide chats"
            data-testid="collapse-ask-chats"
            className="inline-flex size-8 shrink-0 items-center justify-center rounded-lg text-muted transition-colors duration-150 hover:bg-surface-2 hover:text-fg cursor-pointer"
          >
            <PanelLeftClose className="size-4" strokeWidth={1.85} aria-hidden />
          </button>
        )}
      </div>

      {/* Whisper-quiet 2-tab hairline toggle: Chats | Files */}
      <div
        role="tablist"
        aria-label="Ask drawer view"
        className="mx-2.5 mb-2 flex shrink-0 items-center gap-4 border-b border-border/55"
      >
        <button
          type="button"
          role="tab"
          aria-selected={drawerTab === "chats"}
          data-testid="ask-drawer-tab-chats"
          onClick={() => setDrawerTab("chats")}
          className={cn(
            "-mb-px border-b-[1.5px] pb-1.5 text-[12px] transition-colors cursor-pointer",
            drawerTab === "chats"
              ? "border-fg font-medium text-fg"
              : "border-transparent text-muted hover:text-fg",
          )}
        >
          Chats
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={drawerTab === "files"}
          data-testid="ask-drawer-tab-files"
          onClick={() => setDrawerTab("files")}
          className={cn(
            "-mb-px inline-flex items-baseline gap-1 border-b-[1.5px] pb-1.5 text-[12px] transition-colors cursor-pointer",
            drawerTab === "files"
              ? "border-fg font-medium text-fg"
              : "border-transparent text-muted hover:text-fg",
          )}
        >
          <span>Files</span>
          {fileEntries.length > 0 && (
            <span className="num text-[10.5px] text-faint tabular-nums">{fileEntries.length}</span>
          )}
        </button>
      </div>

      <div className="shrink-0 px-2.5 pb-2.5">
        <label className="flex h-8 items-center gap-2 rounded-lg border border-border bg-surface/80 px-2.5 text-[12.5px] text-fg transition-colors duration-150 focus-within:border-border-strong focus-within:bg-surface focus-within:ring-2 focus-within:ring-fg/10">
          <Search className="size-3.5 shrink-0 text-faint" strokeWidth={2} aria-hidden />
          <input
            value={q}
            onChange={(e) => setQ(e.target.value.slice(0, 200))}
            placeholder={drawerTab === "files" ? "Search files" : "Search chats"}
            aria-label={drawerTab === "files" ? "Search files" : "Search chats"}
            className="min-w-0 flex-1 bg-transparent text-[12.5px] text-fg outline-none focus-visible:outline-none placeholder:text-faint"
          />
          {q && (
            <button
              type="button"
              onClick={() => setQ("")}
              aria-label="Clear search"
              className="inline-flex size-5 shrink-0 items-center justify-center rounded text-faint hover:text-fg cursor-pointer"
            >
              <X className="size-3" strokeWidth={2.2} aria-hidden />
            </button>
          )}
        </label>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto px-2 pb-4">
        {problem && (
          <p className="px-2.5 py-2 text-[12px] text-late" role="alert">
            {problem}
          </p>
        )}
        {loading && <ChatListSkeleton />}
        {drawerTab === "files" ? (
          !loading && (
            fileEntries.length === 0 ? (
              <div className="flex flex-col items-center gap-1.5 px-4 py-10 text-center" data-testid="ask-files-empty">
                <FileText className="size-4 text-faint" strokeWidth={1.8} aria-hidden />
                <p className="text-[12.5px] leading-5 text-muted">
                  {q ? "No file matches that." : "Workbooks and documents you create in Ask appear here."}
                </p>
              </div>
            ) : (
              <ul className="space-y-0.5" data-testid="ask-files-list">
                {fileEntries.map((item) => {
                  const age = compactAge(item.date);
                  const opening = openingFileId === item.id;
                  const Icon = item.ext === "xlsx" ? FileSpreadsheet : FileText;
                  return (
                    <li key={item.id}>
                      <button
                        type="button"
                        onClick={() => void handleOpenDrawerFile(item)}
                        disabled={opening}
                        data-testid={`ask-file-row-${item.id}`}
                        title={item.name}
                        className="flex h-8 w-full items-center gap-2 rounded-lg px-2.5 text-left text-[13px] leading-5 text-muted transition-colors duration-150 hover:bg-hover hover:text-fg disabled:opacity-60 cursor-pointer"
                      >
                        {opening ? (
                          <Loader2 className="size-3.5 shrink-0 animate-spin text-accent" strokeWidth={2} aria-hidden />
                        ) : (
                          <Icon className="size-3.5 shrink-0 text-faint" strokeWidth={1.9} aria-hidden />
                        )}
                        <span className="min-w-0 flex-1 truncate">{item.name}</span>
                        {age && (
                          <span className="shrink-0 text-[11px] font-normal text-faint tabular-nums">
                            {age}
                          </span>
                        )}
                      </button>
                    </li>
                  );
                })}
              </ul>
            )
          )
        ) : (
          <>
        {list && list.available === false && (
          <p className="px-2.5 py-2 text-[12px] text-muted">Your chats can&apos;t be listed just now.</p>
        )}
        {list && list.available !== false && chats.length === 0 && filteredShared.length === 0 && (
          <div className="flex flex-col items-center gap-1.5 px-4 py-10 text-center" data-testid="ask-chats-empty">
            <MessageSquare className="size-4 text-faint" strokeWidth={1.8} aria-hidden />
            <p className="text-[12.5px] leading-5 text-muted">
              {q ? "No chat matches that." : "Your questions will be listed here."}
            </p>
          </div>
        )}
        <div className="space-y-4">
          {filteredShared.length > 0 && (
            <section aria-label="Shared with me" data-testid="ask-shared-section">
              <h3 className={heading}>Shared with me</h3>
              <ul className="space-y-0.5">
                {filteredShared.map((sc) => {
                  const active = sc.conversation_id === current;
                  const displayTitle = cleanChatTitle(sc.title, sc.named);
                  const age = compactAge(sc.shared_at || sc.last_at);
                  const tip = [
                    displayTitle,
                    `Shared by ${sc.owner_name}`,
                    ...(sc.note ? [sc.note] : []),
                  ].join("\n");
                  return (
                    <li
                      key={sc.id}
                      className={cn(
                        "group relative flex items-center overflow-hidden rounded-lg transition-colors duration-150",
                        active ? "bg-row-on font-medium text-fg" : "text-muted hover:bg-hover hover:text-fg",
                      )}
                    >
                      <Link
                        prefetch={false}
                        href={`/ask?c=${encodeURIComponent(sc.conversation_id)}`}
                        className="flex min-w-0 flex-1 items-center gap-2 px-2.5 py-1.5 text-[13px] leading-4"
                        aria-current={active ? "page" : undefined}
                        title={tip}
                      >
                        <Users className="size-3.5 shrink-0 text-faint" strokeWidth={2} aria-hidden />
                        <span className="min-w-0 flex-1">
                          <span className="block truncate">{displayTitle}</span>
                          <span className="block truncate text-[11px] font-normal text-faint">
                            From {sc.owner_name}
                          </span>
                        </span>
                        {age && (
                          <span className="shrink-0 text-[11px] font-normal text-faint tabular-nums">
                            {age}
                          </span>
                        )}
                      </Link>
                    </li>
                  );
                })}
              </ul>
            </section>
          )}
          {pinned.length > 0 && (
            <section aria-label="Pinned">
              <h3 className={heading}>Pinned</h3>
              <ul className="space-y-0.5">{pinned.map((c) => row(c))}</ul>
            </section>
          )}
          {GROUPS.map((g) => {
            const mine = shown.filter((e) => groupOf(e.head.last_at, now) === g);
            if (mine.length === 0) return null;
            return (
              <section key={g} aria-label={g}>
                <h3 className={heading}>{g}</h3>
                <ul className="space-y-0.5">{mine.flatMap(entry)}</ul>
              </section>
            );
          })}
        </div>
        {entries.length > drawn && <div ref={more} className="h-4" data-testid="more-chats" aria-hidden />}
          </>
        )}
      </div>
      {sharing && (
        <AskShareDialog
          conversationId={sharing.conversation_id}
          title={cleanChatTitle(sharing.title, sharing.named)}
          onClose={() => setSharing(null)}
        />
      )}
    </nav>
  );
}

function ChatRow({
  chat,
  active,
  renaming,
  deleting,
  onRename,
  onMenu,
  onDelete,
  count,
  expanded,
  onToggle,
  nested,
}: {
  count?: number;
  expanded?: boolean;
  onToggle?: () => void;
  /** An older chat shown under a collapsed row: it carries its own time, since the heading is the newest's. */
  nested?: boolean;
  chat: AskChat;
  active: boolean;
  renaming: boolean;
  deleting: boolean;
  onRename: (name: string | null) => void;
  onMenu: (what: "rename" | "pin" | "share" | "delete") => void;
  onDelete: (sure: boolean) => void;
}) {
  const input = useRef<HTMLInputElement>(null);
  const displayTitle = cleanChatTitle(chat.title, chat.named);
  const age = compactAge(chat.last_at);
  useEffect(() => {
    if (renaming) input.current?.select();
  }, [renaming]);

  if (renaming) {
    return (
      <li className="px-1">
        <input
          ref={input}
          defaultValue={displayTitle}
          maxLength={120}
          aria-label="Chat name"
          className="h-8 w-full rounded-lg border border-border-strong bg-bg px-2.5 text-[13px] text-fg outline-none"
          onKeyDown={(e) => {
            if (e.key === "Enter") onRename(e.currentTarget.value);
            if (e.key === "Escape") onRename(null);
          }}
          onBlur={(e) => onRename(e.currentTarget.value)}
        />
      </li>
    );
  }
  if (deleting) {
    return (
      <li className="rounded-lg bg-surface-2/90 px-2.5 py-2 text-[12px]" role="group" aria-label="Delete this chat">
        <p className="truncate font-medium text-fg">{displayTitle}</p>
        <p className="mt-0.5 text-muted">Delete it from your chats? Your work log keeps the record.</p>
        <div className="mt-1.5 flex gap-3">
          <button type="button" className="font-medium text-late hover:underline cursor-pointer" onClick={() => onDelete(true)}>
            Delete
          </button>
          <button type="button" className="text-muted hover:text-fg cursor-pointer" onClick={() => onDelete(false)}>
            Cancel
          </button>
        </div>
      </li>
    );
  }

  const tooltipLines = [
    displayTitle,
    `${chat.questions === 1 ? "1 question" : `${chat.questions} questions`}, last ${formatDateTime(chat.last_at)}`,
    ...(count && count > 1 ? [`Asked ${count} times`] : []),
  ];

  return (
    <li
      className={cn(
        "group relative flex h-[32px] items-center overflow-hidden rounded-lg transition-colors duration-150",
        nested && "ml-3 border-l border-border pl-1",
        active ? "bg-row-on font-medium text-fg" : "text-muted hover:bg-hover hover:text-fg",
      )}
    >
      <Link
        prefetch={false}
        href={`/ask?c=${encodeURIComponent(chat.conversation_id)}`}
        {...(!active && !chat.running
          ? hoverPrefetchProps(`ask-chat:${chat.conversation_id}`, () =>
              prefetchWorkThread?.(`ask:${chat.conversation_id}`),
            )
          : {})}
        className="flex h-full min-w-0 flex-1 items-center gap-2 px-2.5 text-[13px] leading-5"
        aria-current={active ? "page" : undefined}
        title={tooltipLines.join("\n")}
      >
        {chat.running && (
          <Loader2
            className="size-3.5 shrink-0 animate-spin text-accent"
            strokeWidth={2}
            role="status"
            aria-label="Working on an answer"
            data-testid="chat-running-indicator"
          />
        )}
        {chat.pinned && !chat.running && (
          <Pin className="size-3 shrink-0 text-faint" strokeWidth={2} aria-label="Pinned" />
        )}
        <span className="min-w-0 flex-1 truncate">{displayTitle}</span>
        {chat.interrupted && !chat.running && (
          <span className="shrink-0 text-[11px] font-normal text-faint" data-testid="chat-interrupted" title="Its last answer was cut off by a restart. Open it to ask again.">
            interrupted
          </span>
        )}
        {age && (
          <span
            className="shrink-0 text-[11px] font-normal text-faint tabular-nums group-hover:hidden group-focus-within:hidden group-has-[[data-state=open]]:hidden"
            data-testid="chat-row-age"
          >
            {age}
          </span>
        )}
      </Link>

      {/* Dedicated flex action slot on hover/focus so action icons never overlap chat title text */}
      <div
        className="hidden shrink-0 items-center gap-0.5 pr-1 group-hover:flex group-focus-within:flex group-has-[[data-state=open]]:flex"
        data-testid="chat-row-actions"
      >
        <div className="flex items-center gap-0.5 rounded-md">
          {count && count > 1 && onToggle ? (
            <button
              type="button"
              onClick={onToggle}
              aria-expanded={expanded}
              aria-label={expanded ? `Hide the ${count - 1} earlier times this was asked` : `Asked ${count} times: show the earlier ones`}
              title={expanded ? "Hide earlier threads" : `Show ${count - 1} earlier threads`}
              className="inline-flex h-5 items-center gap-0.5 rounded px-1 text-[10.5px] font-medium text-muted hover:bg-surface-2 hover:text-fg cursor-pointer"
            >
              <Layers className="size-3 shrink-0" strokeWidth={2} aria-hidden />
              <span className="num">{count}</span>
            </button>
          ) : null}
          <Menu.Root>
            <Menu.Trigger
              className="inline-flex size-5 items-center justify-center rounded text-faint hover:bg-surface-2 hover:text-fg cursor-pointer"
              aria-label={`More for ${displayTitle}`}
            >
              <Ellipsis className="size-3.5" strokeWidth={2} aria-hidden />
            </Menu.Trigger>
            <Menu.Portal>
              <Menu.Content align="end" sideOffset={4} className="z-50 min-w-32 rounded-lg border border-border-strong bg-raised p-1 shadow-pop">
                <Menu.Item onSelect={() => onMenu("rename")} className="flex cursor-pointer items-center rounded-md px-2 py-1.5 text-row outline-none data-[highlighted]:bg-hover">
                  Rename
                </Menu.Item>
                <Menu.Item onSelect={() => onMenu("pin")} className="flex cursor-pointer items-center rounded-md px-2 py-1.5 text-row outline-none data-[highlighted]:bg-hover">
                  {chat.pinned ? "Unpin" : "Pin"}
                </Menu.Item>
                <Menu.Item onSelect={() => onMenu("share")} className="flex cursor-pointer items-center rounded-md px-2 py-1.5 text-row outline-none data-[highlighted]:bg-hover">
                  Share with colleague
                </Menu.Item>
                <Menu.Item onSelect={() => onMenu("delete")} className="flex cursor-pointer items-center rounded-md px-2 py-1.5 text-row text-late outline-none data-[highlighted]:bg-hover">
                  Delete
                </Menu.Item>
              </Menu.Content>
            </Menu.Portal>
          </Menu.Root>
        </div>
      </div>
    </li>
  );
}
