"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { usePathname, useRouter } from "next/navigation";
import { ask } from "@/lib/api";
import { cn } from "@/lib/cn";
import { typeLabel } from "@/lib/format";
import { ArrowUp, Maximize2, RotateCcw, Sparkles, Square, X } from "@/lib/icons";
import { pageContextQuery, scopedToPage } from "@/lib/page-context";
import { useShortcut } from "@/lib/platform";
import type { Answer, AskRequest, HistoryTurn } from "@/lib/types";
import { isSpeechSynthesisSupported, speakText, stopSpeaking } from "@/lib/voice";
import { colLabel, formatCellValue, isHiddenColumn } from "./answer-format";
import { RichText } from "./rich-text";
import { VoiceMicButton } from "./voice-mic-button";

export interface CompanionContextInfo {
  label: string;
  prompts: readonly [string, string, string];
  objectId?: string;
  objectType?: string;
  source?: string;
  itemId?: string;
  meetingId?: string;
  page?: string;
  queryTail: string;
}

function humanizeObjectIdentifier(rawId: string): string {
  const decoded = rawId.trim();
  const tail = decoded.includes(":") ? decoded.slice(decoded.lastIndexOf(":") + 1) : decoded;
  return tail.replace(/^[-_]+/, "") || decoded;
}

/** Derive a friendly page-context pill, AskRequest context fields, and 3 smart prompts for any route. */
export function describePageContext(pathname: string, search = ""): CompanionContextInfo {
  const path = pathname || "/";
  const params = new URLSearchParams(search);
  const queryTail = pageContextQuery(path, search);

  const objMatch = /^\/object\/([^/]+)\/(.+)$/.exec(path);
  if (objMatch) {
    const rawType = decodeURIComponent(objMatch[1]);
    const objectId = decodeURIComponent(objMatch[2]);
    const prettyType = typeLabel(rawType);
    const shortId = humanizeObjectIdentifier(objectId);
    const label = shortId ? `Looking at ${prettyType} ${shortId}` : `Looking at ${prettyType}`;
    const low = rawType.toLowerCase();
    const prompts: [string, string, string] = low.includes("purchase")
      ? [
          "Summarize this purchase order and ETA",
          "Is anything overdue or blocked on this PO?",
          "Draft a supplier follow-up for this PO",
        ]
      : low.includes("sales")
        ? [
            "Summarize this sales order status",
            "Are there any shortages or QC holds on it?",
            "Draft a customer update for this order",
          ]
        : low.includes("customer")
          ? [
              "Give me a quick account brief for this customer",
              "Show open orders and AR balance here",
              "Any recent emails or issues with this account?",
            ]
          : low.includes("supplier") || low.includes("vendor")
            ? [
                "Summarize open POs with this supplier",
                "Which shipments from this supplier are late?",
                "Draft a chase email for overdue items",
              ]
            : [
                `Summarize this ${prettyType.toLowerCase()}`,
                "What open issues or blockers link to this?",
                "Show recent activity and related records",
              ];
    return {
      label,
      prompts,
      objectId,
      objectType: rawType,
      queryTail,
    };
  }

  if (path === "/order" || path === "/account") {
    const kind = params.get("kind") || (path === "/order" ? "order" : "account");
    const rec = params.get("record") || params.get("h") || "";
    const prettyType = typeLabel(kind);
    const shortId = rec ? humanizeObjectIdentifier(rec) : "";
    return {
      label: shortId ? `Looking at ${prettyType} ${shortId}` : `Looking at ${prettyType}`,
      prompts: [
        `Summarize this ${prettyType.toLowerCase()}`,
        "Are there any late lines or holds on this?",
        "Show related emails and documents",
      ],
      ...(rec && !rec.includes("://") ? { objectId: rec, objectType: kind } : {}),
      ...(rec && rec.includes("://") ? { source: rec } : {}),
      page: path,
      queryTail,
    };
  }

  if (path === "/source" && params.get("handle")) {
    return {
      label: "Looking at Document",
      prompts: [
        "Summarize this document in 3 bullets",
        "Which orders or accounts does this mention?",
        "Draft a concise reply to this",
      ],
      source: params.get("handle") ?? undefined,
      page: path,
      queryTail,
    };
  }

  if (/^\/(assist|autopilot|my-work)\b/.test(path)) {
    const itemId = params.get("item") ?? undefined;
    return {
      label: itemId ? "Looking at Assist item" : "Looking at Assist",
      prompts: [
        "What needs my approval first?",
        "Summarize active tasks and blockers",
        "Which drafts are ready to send?",
      ],
      itemId,
      page: path,
      queryTail,
    };
  }

  if (path.startsWith("/meetings")) {
    const meetingId = params.get("meeting") ?? undefined;
    return {
      label: meetingId ? "Looking at Meeting" : "Looking at Meetings",
      prompts: [
        "Summarize key decisions and action items",
        "Who owns follow-ups from this meeting?",
        "Draft a recap email for attendees",
      ],
      meetingId,
      page: path,
      queryTail,
    };
  }

  if (path.startsWith("/late") || path.startsWith("/purchasing")) {
    return {
      label: "Looking at Purchasing",
      prompts: [
        "Which purchase orders are most overdue?",
        "Group late POs by supplier with ETAs",
        "Draft follow-ups for suppliers with no ETA",
      ],
      page: path,
      queryTail,
    };
  }

  if (path.startsWith("/sales")) {
    return {
      label: "Looking at Sales",
      prompts: [
        "Show open sales orders at risk this week",
        "Top customers by revenue this month",
        "Which orders are waiting on stock?",
      ],
      page: path,
      queryTail,
    };
  }

  if (path.startsWith("/production") || path.startsWith("/quality")) {
    return {
      label: path.startsWith("/quality") ? "Looking at Quality" : "Looking at Production",
      prompts: [
        "List all open QC holds and affected batches",
        "Which customer orders are impacted by holds?",
        "Show assembly orders scheduled this week",
      ],
      page: path,
      queryTail,
    };
  }

  if (path.startsWith("/finance")) {
    return {
      label: "Looking at Finance",
      prompts: [
        "Summarize overdue AR balances by customer",
        "Flag orders with low or negative margin",
        "Explain monthly revenue change this quarter",
      ],
      page: path,
      queryTail,
    };
  }

  if (path.startsWith("/insights")) {
    return {
      label: "Looking at Charts",
      prompts: [
        "Explain the biggest KPI trend this month",
        "Compare this month's revenue to last month",
        "Which SKUs drove the most growth?",
      ],
      page: path,
      queryTail,
    };
  }

  if (path.startsWith("/records")) {
    return {
      label: "Looking at Records",
      prompts: [
        "Show recently updated purchase orders",
        "Find customers with open backorders",
        "List batches currently on quality hold",
      ],
      page: path,
      queryTail,
    };
  }

  if (path === "/") {
    return {
      label: "Looking at Home",
      prompts: [
        "What needs my attention today?",
        "Any late purchase orders right now?",
        "Summarize open quality holds",
      ],
      page: "/",
      queryTail,
    };
  }

  const seg = path.split("/").filter(Boolean)[0] ?? "Workspace";
  const pretty = seg.charAt(0).toUpperCase() + seg.slice(1).replace(/[-_]+/g, " ");
  return {
    label: `Looking at ${pretty}`,
    prompts: [
      "What needs my attention here?",
      "Show overdue purchase orders",
      "Summarize open blockers across teams",
    ],
    page: path,
    queryTail,
  };
}

interface CompanionTurn {
  id: string;
  question: string;
  phase: "thinking" | "streaming" | "done" | "error";
  statusText?: string;
  streamed: string;
  answer?: Answer;
  error?: string;
}

function SpeakerIcon({ className }: { className?: string }) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={2}
      strokeLinecap="round"
      strokeLinejoin="round"
      className={className}
      aria-hidden="true"
    >
      <polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5" />
      <path d="M15.54 8.46a5 5 0 0 1 0 7.07" />
      <path d="M19.07 4.93a10 10 0 0 1 0 14.14" />
    </svg>
  );
}

function SpeakerOffIcon({ className }: { className?: string }) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={2}
      strokeLinecap="round"
      strokeLinejoin="round"
      className={className}
      aria-hidden="true"
    >
      <polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5" />
      <line x1="22" x2="16" y1="9" y2="15" />
      <line x1="16" x2="22" y1="9" y2="15" />
    </svg>
  );
}

function CompactCitedTable({ answer }: { answer: Answer }) {
  const firstTable = (answer.cited ?? []).find(
    (c) => Array.isArray(c.columns) && c.columns.length > 0 && Array.isArray(c.rows) && c.rows.length > 0,
  );
  if (!firstTable || !firstTable.columns || !firstTable.rows) return null;

  const visibleIndices = firstTable.columns
    .map((col, idx) => ({ col, idx }))
    .filter(({ col, idx }) => !isHiddenColumn(col, firstTable.rows, idx))
    .slice(0, 4);

  if (visibleIndices.length === 0) return null;
  const rows = firstTable.rows.slice(0, 5);

  return (
    <div className="mt-2.5 overflow-x-auto rounded-xl border border-[var(--w-line-2)] bg-[var(--w-canvas)]/75">
      <table className="w-full border-collapse text-left text-[11.5px]">
        <thead>
          <tr className="border-b border-[var(--w-line)] bg-[var(--w-well)]/70 text-[var(--w-ink-3)]">
            {visibleIndices.map(({ col, idx }) => (
              <th key={idx} className="px-2 py-1.5 font-semibold whitespace-nowrap">
                {colLabel(col)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, rIdx) => (
            <tr key={rIdx} className="border-b border-[var(--w-line)] last:border-b-0">
              {visibleIndices.map(({ col, idx }) => (
                <td key={idx} className="max-w-[130px] truncate px-2 py-1.5 text-[var(--w-ink)]">
                  {formatCellValue(row[idx], col) || "—"}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
      {firstTable.rows.length > 5 && (
        <div className="border-t border-[var(--w-line)] px-2 py-1 text-[11px] text-[var(--w-ink-3)]">
          Showing 5 of {firstTable.rows.length} rows · expand in Ask for full table
        </div>
      )}
    </div>
  );
}

export function CompanionBot() {
  const pathname = usePathname() || "/";
  const router = useRouter();
  const { shortcut } = useShortcut();

  const [open, setOpen] = useState(false);
  const [searchStr, setSearchStr] = useState("");
  const [input, setInput] = useState("");
  const [voiceInterim, setVoiceInterim] = useState("");
  const [turns, setTurns] = useState<CompanionTurn[]>([]);
  const [conversationId, setConversationId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [ttsSupported, setTtsSupported] = useState(false);
  const [autoSpeak, setAutoSpeak] = useState(false);
  const [speakingTurnId, setSpeakingTurnId] = useState<string | null>(null);

  const ctrlRef = useRef<AbortController | null>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const autoSpeakRef = useRef(autoSpeak);
  autoSpeakRef.current = autoSpeak;

  const isAskRoute = pathname === "/ask" || pathname.startsWith("/ask/");

  useEffect(() => {
    setTtsSupported(isSpeechSynthesisSupported());
    return () => {
      ctrlRef.current?.abort();
      stopSpeaking();
    };
  }, []);

  // Track window.location.search on route changes without needing useSearchParams() Suspense boundary.
  useEffect(() => {
    if (typeof window !== "undefined") {
      setSearchStr(window.location.search || "");
    }
  }, [pathname, open]);

  // Global Cmd+J / Ctrl+J toggle and Esc to close.
  useEffect(() => {
    if (isAskRoute) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && !e.shiftKey && !e.altKey && e.key.toLowerCase() === "j") {
        e.preventDefault();
        setOpen((prev) => !prev);
        return;
      }
      if (e.key === "Escape" && open) {
        e.preventDefault();
        setOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [isAskRoute, open]);

  // Focus composer when opened.
  useEffect(() => {
    if (open) {
      const id = requestAnimationFrame(() => inputRef.current?.focus());
      return () => cancelAnimationFrame(id);
    }
  }, [open]);

  // Scroll to bottom as messages stream.
  useEffect(() => {
    if (!open || !scrollRef.current) return;
    scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
  }, [open, turns]);

  const ctx = useMemo(() => describePageContext(pathname, searchStr), [pathname, searchStr]);

  const stopRun = useCallback(() => {
    ctrlRef.current?.abort();
    ctrlRef.current = null;
    setBusy(false);
  }, []);

  const handleSpeakTurn = useCallback((turnId: string, text: string) => {
    if (speakingTurnId === turnId) {
      stopSpeaking();
      setSpeakingTurnId(null);
      return;
    }
    const ok = speakText(text, {
      onStart: () => setSpeakingTurnId(turnId),
      onEnd: () => setSpeakingTurnId((cur) => (cur === turnId ? null : cur)),
      onError: () => setSpeakingTurnId((cur) => (cur === turnId ? null : cur)),
    });
    if (ok) setSpeakingTurnId(turnId);
  }, [speakingTurnId]);

  const sendQuestion = useCallback(
    async (rawQuestion: string) => {
      const q = rawQuestion.trim();
      if (!q || busy) return;

      ctrlRef.current?.abort();
      const controller = new AbortController();
      ctrlRef.current = controller;

      const turnId = `cmp-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
      const history: HistoryTurn[] = turns
        .filter((t) => t.phase === "done")
        .flatMap((t) => {
          const reply = (t.answer?.direct_answer || t.streamed || "").trim();
          if (!reply) return [];
          return [
            { role: "user" as const, text: t.question },
            { role: "assistant" as const, text: reply },
          ];
        });

      setTurns((prev) => [
        ...prev,
        {
          id: turnId,
          question: q,
          phase: "thinking",
          statusText: "Thinking...",
          streamed: "",
        },
      ]);
      setInput("");
      setVoiceInterim("");
      setBusy(true);

      const attachRecordContext = Boolean(ctx.objectId) || scopedToPage(q);
      const req: AskRequest = {
        question: q,
        ...(conversationId ? { conversation_id: conversationId } : {}),
        ...(history.length > 0 ? { history } : {}),
        ...(attachRecordContext && ctx.objectId ? { object_id: ctx.objectId } : {}),
        ...(attachRecordContext && ctx.source ? { source: ctx.source } : {}),
        ...(attachRecordContext && !ctx.objectId && !ctx.source && ctx.page
          ? { context: { kind: "page", page: ctx.page } }
          : {}),
      };

      try {
        let gotFinal = false;
        let finalText = "";
        for await (const ev of ask(req, controller.signal)) {
          if (controller.signal.aborted) break;
          if (ev.event === "status") {
            setTurns((prev) =>
              prev.map((t) =>
                t.id === turnId ? { ...t, statusText: ev.data.message || "Working..." } : t,
              ),
            );
          } else if (ev.event === "token") {
            const chunk = ev.data.text ?? "";
            const isWhole = Boolean(ev.data.whole);
            setTurns((prev) =>
              prev.map((t) => {
                if (t.id !== turnId) return t;
                const nextStreamed = isWhole ? chunk : t.streamed + chunk;
                return { ...t, phase: "streaming", streamed: nextStreamed };
              }),
            );
          } else if (ev.event === "answer") {
            gotFinal = true;
            const ans = ev.data;
            if (ans.conversation_id) {
              setConversationId(ans.conversation_id);
            }
            finalText = (ans.direct_answer || "").trim();
            setTurns((prev) =>
              prev.map((t) =>
                t.id === turnId
                  ? {
                      ...t,
                      phase: "done",
                      answer: ans,
                      streamed: finalText || t.streamed,
                      statusText: undefined,
                    }
                  : t,
              ),
            );
          } else if (ev.event === "error") {
            gotFinal = true;
            const msg = ev.data.message || "Couldn't complete that answer. Please try again.";
            setTurns((prev) =>
              prev.map((t) =>
                t.id === turnId ? { ...t, phase: "error", error: msg, statusText: undefined } : t,
              ),
            );
          }
        }

        if (!gotFinal && !controller.signal.aborted) {
          setTurns((prev) =>
            prev.map((t) =>
              t.id === turnId
                ? t.streamed.trim()
                  ? { ...t, phase: "done", statusText: undefined }
                  : { ...t, phase: "error", error: "The connection ended before an answer arrived." }
                : t,
            ),
          );
        } else if (gotFinal && finalText && autoSpeakRef.current && !controller.signal.aborted) {
          const ok = speakText(finalText, {
            onStart: () => setSpeakingTurnId(turnId),
            onEnd: () => setSpeakingTurnId((cur) => (cur === turnId ? null : cur)),
            onError: () => setSpeakingTurnId((cur) => (cur === turnId ? null : cur)),
          });
          if (ok) setSpeakingTurnId(turnId);
        }
      } catch (err) {
        if (controller.signal.aborted) {
          setTurns((prev) =>
            prev.map((t) =>
              t.id === turnId
                ? t.streamed.trim()
                  ? { ...t, phase: "done", statusText: undefined }
                  : { ...t, phase: "error", error: "Stopped." }
                : t,
            ),
          );
        } else {
          const msg = err instanceof Error && err.message ? err.message : "Couldn't reach Petra right now";
          setTurns((prev) =>
            prev.map((t) =>
              t.id === turnId ? { ...t, phase: "error", error: msg, statusText: undefined } : t,
            ),
          );
        }
      } finally {
        if (ctrlRef.current === controller) {
          ctrlRef.current = null;
        }
        setBusy(false);
      }
    },
    [busy, conversationId, ctx.objectId, ctx.page, ctx.source, turns],
  );

  const handleNewChat = useCallback(() => {
    stopRun();
    stopSpeaking();
    setSpeakingTurnId(null);
    setTurns([]);
    setConversationId(null);
    setInput("");
    setVoiceInterim("");
    requestAnimationFrame(() => inputRef.current?.focus());
  }, [stopRun]);

  const handleExpandInAsk = useCallback(() => {
    stopRun();
    stopSpeaking();
    setOpen(false);
    if (conversationId) {
      router.push(`/ask?c=${encodeURIComponent(conversationId)}`);
      return;
    }
    const lastQ = input.trim() || turns[turns.length - 1]?.question || "";
    if (lastQ) {
      router.push(`/ask?q=${encodeURIComponent(lastQ)}${ctx.queryTail}`);
      return;
    }
    router.push("/ask");
  }, [conversationId, ctx.queryTail, input, router, stopRun, turns]);

  const appendVoice = useCallback((chunk: string) => {
    const clean = chunk.trim();
    if (!clean) return;
    setInput((prev) => {
      const trimmed = prev.trimEnd();
      return trimmed ? `${trimmed} ${clean}` : clean;
    });
    setVoiceInterim("");
    requestAnimationFrame(() => inputRef.current?.focus());
  }, []);

  if (isAskRoute) return null;

  return (
    <div
      data-testid="companion-bot-root"
      className="pointer-events-none fixed right-5 bottom-5 z-40 flex flex-col items-end gap-3 max-sm:right-3 max-sm:bottom-3"
    >
      {/* Floating Companion Panel */}
      <section
        role="dialog"
        aria-label="Petra Companion"
        aria-hidden={!open}
        data-testid="companion-panel"
        data-open={open ? "true" : "false"}
        className={cn(
          "flex h-[min(560px,calc(100dvh-96px))] w-[min(400px,calc(100vw-24px))] flex-col overflow-hidden rounded-[22px] border border-[var(--w-line-2)] bg-[var(--w-glass)] text-[var(--w-ink)] shadow-[var(--w-shadow-2)] backdrop-blur-2xl transition-all duration-200 ease-[cubic-bezier(0.22,1,0.36,1)] motion-reduce:transition-none",
          open
            ? "pointer-events-auto translate-y-0 scale-100 opacity-100"
            : "pointer-events-none translate-y-4 scale-[0.96] opacity-0",
        )}
      >
        {/* Header */}
        <header className="flex items-center justify-between gap-2 border-b border-[var(--w-line)] bg-[var(--w-canvas)]/70 px-3.5 py-2.5">
          <div className="flex min-w-0 items-center gap-2">
            <span className="inline-flex size-7 shrink-0 items-center justify-center rounded-full bg-[var(--w-accent)]/14 text-[var(--w-accent)] ring-1 ring-[var(--w-accent)]/25">
              <Sparkles className="size-3.5" aria-hidden />
            </span>
            <div className="min-w-0">
              <div className="flex items-center gap-1.5">
                <h2 className="truncate text-[13.5px] font-semibold leading-tight text-[var(--w-ink)]">
                  Petra Companion
                </h2>
                <span className="rounded-md border border-[var(--w-line-2)] bg-[var(--w-well)] px-1 py-0.5 font-mono text-[10px] leading-none text-[var(--w-ink-3)]">
                  {shortcut("J")}
                </span>
              </div>
            </div>
          </div>

          <div className="flex shrink-0 items-center gap-1">
            {ttsSupported && (
              <button
                type="button"
                onClick={() => {
                  setAutoSpeak((v) => {
                    if (v) {
                      stopSpeaking();
                      setSpeakingTurnId(null);
                    }
                    return !v;
                  });
                }}
                aria-pressed={autoSpeak}
                aria-label={autoSpeak ? "Disable spoken answers" : "Speak answers aloud"}
                title={autoSpeak ? "Auto-speak answers: ON" : "Auto-speak answers: OFF"}
                data-testid="companion-tts-toggle"
                className={cn(
                  "inline-flex size-7 items-center justify-center rounded-lg border transition-colors cursor-pointer",
                  autoSpeak
                    ? "border-[var(--w-accent)]/35 bg-[var(--w-accent)]/12 text-[var(--w-accent)]"
                    : "border-transparent text-[var(--w-ink-3)] hover:border-[var(--w-line-2)] hover:bg-[var(--w-hover)] hover:text-[var(--w-ink)]",
                )}
              >
                {autoSpeak ? <SpeakerIcon className="size-3.5" /> : <SpeakerOffIcon className="size-3.5" />}
              </button>
            )}
            <button
              type="button"
              onClick={handleExpandInAsk}
              aria-label="Expand in Ask"
              title="Expand in Ask"
              data-testid="companion-expand-ask"
              className="inline-flex size-7 items-center justify-center rounded-lg border border-transparent text-[var(--w-ink-3)] transition-colors hover:border-[var(--w-line-2)] hover:bg-[var(--w-hover)] hover:text-[var(--w-ink)] cursor-pointer"
            >
              <Maximize2 className="size-3.5" aria-hidden />
            </button>
            <button
              type="button"
              onClick={handleNewChat}
              aria-label="New chat"
              title="New chat"
              data-testid="companion-new-chat"
              className="inline-flex size-7 items-center justify-center rounded-lg border border-transparent text-[var(--w-ink-3)] transition-colors hover:border-[var(--w-line-2)] hover:bg-[var(--w-hover)] hover:text-[var(--w-ink)] cursor-pointer"
            >
              <RotateCcw className="size-3.5" aria-hidden />
            </button>
            <button
              type="button"
              onClick={() => setOpen(false)}
              aria-label="Close companion"
              title="Close (Esc)"
              data-testid="companion-close"
              className="inline-flex size-7 items-center justify-center rounded-lg border border-transparent text-[var(--w-ink-3)] transition-colors hover:border-[var(--w-line-2)] hover:bg-[var(--w-hover)] hover:text-[var(--w-ink)] cursor-pointer"
            >
              <X className="size-3.5" aria-hidden />
            </button>
          </div>
        </header>

        {/* Page Context Pill */}
        <div className="flex items-center justify-between gap-2 border-b border-[var(--w-line)] bg-[var(--w-well)]/55 px-3.5 py-1.5">
          <span
            data-testid="companion-context-pill"
            className="inline-flex min-w-0 items-center gap-1.5 text-[11.5px] font-medium text-[var(--w-ink-2)]"
          >
            <span className="size-1.5 shrink-0 rounded-full bg-[var(--w-accent)]" aria-hidden />
            <span className="truncate">{ctx.label}</span>
          </span>
        </div>

        {/* Messages / Empty State */}
        <div
          ref={scrollRef}
          className="flex-1 space-y-3 overflow-y-auto px-3.5 py-3"
          data-testid="companion-messages"
        >
          {turns.length === 0 ? (
            <div className="flex h-full flex-col justify-between gap-4 py-2">
              <div className="space-y-1.5">
                <p className="text-[14px] font-medium text-[var(--w-ink)]">
                  Ask anything about Petra or what&apos;s on your screen.
                </p>
                <p className="text-[12.5px] leading-relaxed text-[var(--w-ink-3)]">
                  Speak with the mic or pick a quick prompt below. Answers stream live with clickable record links.
                </p>
              </div>
              <div className="space-y-1.5" data-testid="companion-quick-prompts">
                <p className="text-[11px] font-semibold tracking-wide text-[var(--w-ink-3)] uppercase">
                  Suggested for this page
                </p>
                <div className="flex flex-col gap-1.5">
                  {ctx.prompts.map((prompt) => (
                    <button
                      key={prompt}
                      type="button"
                      onClick={() => void sendQuestion(prompt)}
                      className="flex w-full items-center justify-between gap-2 rounded-xl border border-[var(--w-line-2)] bg-[var(--w-canvas)]/80 px-3 py-2 text-left text-[12.5px] font-medium text-[var(--w-ink)] transition-all duration-150 hover:border-[var(--w-accent)]/40 hover:bg-[var(--w-hover)] active:scale-[0.99] cursor-pointer"
                    >
                      <span className="line-clamp-2">{prompt}</span>
                      <ArrowUp className="size-3.5 shrink-0 rotate-45 text-[var(--w-ink-3)]" aria-hidden />
                    </button>
                  ))}
                </div>
              </div>
            </div>
          ) : (
            turns.map((turn) => {
              const bodyText = (turn.answer?.direct_answer || turn.streamed || "").trim();
              const isSpeakingThis = speakingTurnId === turn.id;
              return (
                <div key={turn.id} className="space-y-2" data-testid="companion-turn">
                  {/* User bubble */}
                  <div className="flex justify-end">
                    <div className="max-w-[85%] rounded-2xl rounded-br-md bg-[var(--w-accent)] px-3 py-2 text-[13px] leading-snug text-[var(--w-on-accent)] shadow-xs">
                      {turn.question}
                    </div>
                  </div>

                  {/* Assistant bubble */}
                  <div className="rounded-2xl rounded-bl-md border border-[var(--w-line)] bg-[var(--w-canvas)]/85 px-3 py-2.5 text-[13px] leading-relaxed text-[var(--w-ink)] shadow-xs">
                    {turn.phase === "thinking" && !bodyText ? (
                      <div className="space-y-2" data-testid="companion-thinking">
                        <div className="flex items-center gap-2 text-[12px] font-medium text-[var(--w-ink-3)]">
                          <span
                            className="size-3 rounded-full border-[1.5px] border-[var(--w-accent)] border-t-transparent animate-spin"
                            aria-hidden
                          />
                          <span>{turn.statusText || "Thinking..."}</span>
                        </div>
                        <div className="space-y-1.5">
                          <div className="h-2.5 w-4/5 rounded-md bg-[var(--w-well)] opacity-80" />
                          <div className="h-2.5 w-3/5 rounded-md bg-[var(--w-well)] opacity-60" />
                        </div>
                      </div>
                    ) : turn.phase === "error" ? (
                      <p className="text-[12.5px] text-[var(--w-red)]" role="alert">
                        {turn.error}
                      </p>
                    ) : (
                      <>
                        <RichText
                          rawText={bodyText}
                          linkRecords
                          className="text-[13px] leading-relaxed text-[var(--w-ink)] [overflow-wrap:anywhere]"
                        />
                        {turn.answer && <CompactCitedTable answer={turn.answer} />}
                        {turn.phase === "done" && ttsSupported && bodyText && (
                          <div className="mt-2 flex items-center justify-end gap-1 border-t border-[var(--w-line)] pt-1.5">
                            <button
                              type="button"
                              onClick={() => handleSpeakTurn(turn.id, bodyText)}
                              aria-pressed={isSpeakingThis}
                              data-testid="companion-turn-speak"
                              className="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-[11px] font-medium text-[var(--w-ink-3)] transition-colors hover:bg-[var(--w-hover)] hover:text-[var(--w-ink)] cursor-pointer"
                            >
                              {isSpeakingThis ? (
                                <>
                                  <Square className="size-2.5 fill-current text-[var(--w-accent)]" aria-hidden />
                                  <span>Stop speaking</span>
                                </>
                              ) : (
                                <>
                                  <SpeakerIcon className="size-3" />
                                  <span>Read aloud</span>
                                </>
                              )}
                            </button>
                          </div>
                        )}
                      </>
                    )}
                  </div>
                </div>
              );
            })
          )}
        </div>

        {/* Composer */}
        <form
          onSubmit={(e) => {
            e.preventDefault();
            void sendQuestion(input);
          }}
          className="border-t border-[var(--w-line)] bg-[var(--w-canvas)]/80 p-2.5"
        >
          {voiceInterim && (
            <p
              role="status"
              aria-live="polite"
              data-testid="companion-voice-interim"
              className="mb-1.5 truncate px-1 text-[11.5px] italic text-[var(--w-ink-3)]"
            >
              Listening: “{voiceInterim}”
            </p>
          )}
          <div className="flex items-end gap-1.5 rounded-2xl border border-[var(--w-line-2)] bg-[var(--w-canvas)] px-2.5 py-1.5 focus-within:border-[var(--w-accent)]/50 focus-within:ring-2 focus-within:ring-[var(--w-accent)]/15">
            <textarea
              ref={inputRef}
              rows={1}
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                  e.preventDefault();
                  void sendQuestion(input);
                }
              }}
              placeholder="Ask Petra anything..."
              aria-label="Ask Petra Companion"
              data-testid="companion-input"
              className="max-h-24 min-h-[30px] flex-1 resize-none bg-transparent py-1 text-[13.5px] leading-5 text-[var(--w-ink)] placeholder:text-[var(--w-ink-3)] outline-none"
            />
            <VoiceMicButton
              onTranscript={appendVoice}
              onInterim={setVoiceInterim}
              disabled={busy}
              size="sm"
              label="Speak to Petra Companion"
              data-testid="companion-voice-mic"
            />
            {busy ? (
              <button
                type="button"
                onClick={stopRun}
                aria-label="Stop response"
                title="Stop response"
                data-testid="companion-stop-btn"
                className="inline-flex size-[30px] shrink-0 items-center justify-center rounded-xl bg-[var(--w-ink)] text-[var(--w-canvas)] transition-opacity hover:opacity-90 cursor-pointer"
              >
                <Square className="size-3 fill-current" aria-hidden />
              </button>
            ) : (
              <button
                type="submit"
                disabled={!input.trim()}
                aria-label="Send message"
                title="Send (Enter)"
                data-testid="companion-send-btn"
                className="inline-flex size-[30px] shrink-0 items-center justify-center rounded-xl bg-[var(--w-ink)] text-[var(--w-canvas)] transition-all duration-150 hover:opacity-90 active:scale-[0.96] disabled:bg-[var(--w-well)] disabled:text-[var(--w-ink-3)] cursor-pointer disabled:cursor-default"
              >
                <ArrowUp className="size-3.5" strokeWidth={2.4} aria-hidden />
              </button>
            )}
          </div>
        </form>
      </section>

      {/* Floating Bottom-Right Glass Orb Trigger */}
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        aria-label={open ? "Close Petra Companion" : `Open Petra Companion (${shortcut("J")})`}
        title={open ? "Close Petra Companion (Esc)" : `Ask Petra (${shortcut("J")})`}
        data-testid="companion-orb-btn"
        className={cn(
          "pointer-events-auto group relative inline-flex size-12 items-center justify-center rounded-full border bg-[var(--w-glass)] text-[var(--w-ink)] shadow-[0_8px_28px_rgb(15_23_42/0.16),0_0_0_1px_rgb(10_98_201/0.25)] backdrop-blur-xl transition-all duration-200 ease-[cubic-bezier(0.22,1,0.36,1)] hover:scale-[1.05] hover:ring-1 hover:ring-[var(--w-accent)]/45 active:scale-[0.96] cursor-pointer",
          open
            ? "border-[var(--w-accent)]/50 bg-[var(--w-accent)] text-[var(--w-on-accent)]"
            : "border-[var(--w-line-2)]",
        )}
      >
        <span className="relative z-10 inline-flex items-center justify-center">
          {open ? (
            <X className="size-5" strokeWidth={2.2} aria-hidden />
          ) : (
            <Sparkles className="size-5 text-[var(--w-accent)]" aria-hidden />
          )}
        </span>
      </button>
    </div>
  );
}
