"use client";

import {
  AlertCircle,
  ArrowUpRight,
  Bot,
  Check,
  CheckCircle2,
  ChevronDown,
  Clock,
  Copy,
  DollarSign,
  ExternalLink,
  History,
  Loader2,
  Mail,
  MessageSquare,
  Pencil,
  RotateCcw,
  Search,
  Send,
  ShieldCheck,
  Sparkles,
  Square,
  Users,
  Workflow,
  X,
  Zap,
} from "@/lib/icons";
import Link from "next/link";
import * as nextNavigation from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ask,
  getAssistJobs,
  getAutopilotColleagues,
  getCurrencyAudit,
  getTeam,
  prepareEmailDraft,
  requestAssistJob,
  type AssistJob,
} from "@/lib/api";
import { cn } from "@/lib/cn";
import { plainError } from "@/lib/errors";
import { safeHref } from "@/lib/format";
import type { Answer, AskEvent, AskRequest } from "@/lib/types";
import {
  LEASE_AGENT_PRESETS,
  appendDecisionTurn,
  buildAssistJobHref,
  buildBriefRelaySeed,
  buildDecidePrompt,
  buildFollowUpSuggestions,
  buildRelayDraft,
  buildRelayPrompt,
  extractStreamingVerdict,
  filterRelayTeammates,
  formatCurrencyAuditRelayLine,
  formatElapsedSeconds,
  isAssistJobTerminal,
  normalizeAssistJobStage,
  normalizeRelayTeammates,
  parseDecisionBrief,
  pushLiveTraceStep,
  resolveRouteDecisionContext,
  teammateInitials,
  type AssistJobStage,
  type DecisionBotMode,
  type DecisionBrief,
  type DecisionOptionId,
  type DecisionTurn,
  type LiveTraceStep,
  type RelayChannel,
  type RelayDraft,
  type RelaySourceLink,
  type RelayTeammate,
  type TrackedAssistJob,
} from "./decision-bot";
import { VoiceInputButton, isVoiceShortcut, useVoiceInput } from "./voice-input";

function resolveNextPathnameHook(): (() => string | null) | null {
  try {
    if ("usePathname" in nextNavigation) {
      const candidate = (nextNavigation as Record<string, unknown>).usePathname;
      if (typeof candidate === "function") {
        return candidate as () => string | null;
      }
    }
  } catch {
    // Partial next/navigation mocks (e.g. only useRouter) throw on missing export lookup
  }
  return null;
}

const useRawPathname: () => string | null = resolveNextPathnameHook() ?? (() => null);

/** Safe pathname hook that uses Next.js usePathname when available and falls back cleanly in partial test mocks. */
export function useSafePathname(): string {
  const fromNext = useRawPathname();
  if (fromNext) return fromNext;
  if (typeof window !== "undefined" && window.location?.pathname) {
    return window.location.pathname;
  }
  return "/";
}

export type AskStreamRunner = (req: AskRequest, signal?: AbortSignal) => AsyncGenerator<AskEvent>;
export type LeaseJobRunner = (
  task: string,
) => Promise<{ ok: boolean; message: string; jobId?: string; status?: string }>;
export type AssistJobPoller = (
  jobId: string,
  signal?: AbortSignal,
) => Promise<Partial<AssistJob> | null>;
export type SaveAssistDraftRunner = (
  draft: RelayDraft,
) => Promise<{ ok: boolean; message: string; draftId?: string }>;

export interface DecisionBotPanelProps {
  /** Initial active mode (defaults to "decide"). */
  initialMode?: DecisionBotMode;
  /** Controlled active mode when hosted inside Cmd+K. */
  mode?: DecisionBotMode;
  /** Callback when user switches mode pills. */
  onModeChange?: (mode: DecisionBotMode) => void;
  /** Hide the internal mode pill strip when the parent renders its own strip (e.g. Find | Decide | Lease | Relay). */
  hideModeStrip?: boolean;
  /** Optional initial query or metric/page context to seed the bot. */
  initialPrompt?: string;
  /** Auto-run initialPrompt on mount/change. */
  autoRunPrompt?: boolean;
  /** Contextual label (e.g. active chart title or record page). */
  pageContext?: string | null;
  /** Optional route override (defaults to current pathname via usePathname). */
  pathname?: string | null;
  /** Optional callback when user clicks an internal link so a parent dialog can close cleanly. */
  onNavigate?: () => void;
  /** Optional toast callback. */
  onNotify?: (message: string) => void;
  /** Optional injected runners for deterministic unit tests. */
  runAsk?: AskStreamRunner;
  onLeaseJob?: LeaseJobRunner;
  pollAssistJob?: AssistJobPoller;
  /** Polling interval in ms for active Assist jobs (default 2000). */
  jobPollIntervalMs?: number;
  onSaveAssistDraft?: SaveAssistDraftRunner;
  className?: string;
}

const MODE_META: readonly { id: DecisionBotMode; label: string; hint: string }[] = [
  { id: "decide", label: "Decide", hint: "Direct verdict + A/B/C/D options with Why & source proof" },
  { id: "lease", label: "Delegate", hint: "Delegate a task to Assist with live job status" },
  { id: "relay", label: "Draft message", hint: "Editable Outlook & Teams draft (never auto-sent)" },
];

function stageLabel(stage: AssistJobStage): string {
  switch (stage) {
    case "queued":
      return "Queued";
    case "running":
      return "Running";
    case "prepared":
      return "Prepared";
    case "completed":
      return "Completed";
    case "failed":
      return "Failed";
    case "stopped":
      return "Stopped";
  }
}

function stageBadgeClass(stage: AssistJobStage): string {
  switch (stage) {
    case "prepared":
    case "completed":
      return "border-ok/40 bg-bg text-ok";
    case "failed":
    case "stopped":
      return "border-late/40 bg-bg text-late";
    case "queued":
      return "border-border-strong bg-bg text-muted";
    case "running":
      return "border-accent/40 bg-accent-soft text-accent";
  }
}

export function DecisionBotPanel({
  initialMode = "decide",
  mode: controlledMode,
  onModeChange,
  hideModeStrip = false,
  initialPrompt = "",
  autoRunPrompt = false,
  pageContext = null,
  pathname: pathnameProp = null,
  onNavigate,
  onNotify,
  runAsk,
  onLeaseJob,
  pollAssistJob,
  jobPollIntervalMs = 2000,
  onSaveAssistDraft,
  className,
}: DecisionBotPanelProps) {
  const safePathname = useSafePathname();
  const activePathname = pathnameProp ?? safePathname;
  const routeCtx = useMemo(
    () => resolveRouteDecisionContext(activePathname, pageContext),
    [activePathname, pageContext],
  );
  const effectivePageContext = useMemo(() => {
    const clean = pageContext?.trim();
    if (clean) return clean;
    return `${routeCtx.label} (${activePathname})`;
  }, [pageContext, routeCtx.label, activePathname]);

  const origin = typeof window !== "undefined" && window.location?.origin ? window.location.origin : "";

  const [localMode, setLocalMode] = useState<DecisionBotMode>(initialMode);
  const mode = controlledMode ?? localMode;
  const setMode = useCallback(
    (next: DecisionBotMode) => {
      if (onModeChange) onModeChange(next);
      else setLocalMode(next);
    },
    [onModeChange],
  );

  // Shared voice + input state
  const [input, setInput] = useState(initialPrompt);
  const [voiceInterim, setVoiceInterim] = useState("");
  const [autoSendVoice, setAutoSendVoice] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  // Decide mode state
  const [busy, setBusy] = useState(false);
  const [statusLine, setStatusLine] = useState<string>("");
  const [liveSteps, setLiveSteps] = useState<LiveTraceStep[]>([]);
  const [liveVerdict, setLiveVerdict] = useState<string>("");
  const [streamPreview, setStreamPreview] = useState<string>("");
  const [brief, setBrief] = useState<DecisionBrief | null>(null);
  const [selectedOption, setSelectedOption] = useState<DecisionOptionId | "OTHER" | null>(null);
  const [customOptionOpen, setCustomOptionOpen] = useState(false);
  const [customOptionText, setCustomOptionText] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [traceOpen, setTraceOpen] = useState(false);
  const [lastQuestion, setLastQuestion] = useState<string>("");
  const [turnHistory, setTurnHistory] = useState<DecisionTurn[]>([]);
  const [historyOpen, setHistoryOpen] = useState(false);

  // Inline editable brief relay composer (right inside the Decide turn card)
  const [inlineDraftOpen, setInlineDraftOpen] = useState(false);
  const [inlineTo, setInlineTo] = useState("");
  const [inlineSubject, setInlineSubject] = useState("");
  const [inlineBody, setInlineBody] = useState("");
  const [inlineCopied, setInlineCopied] = useState<"brief" | "teams" | null>(null);

  const abortRef = useRef<AbortController | null>(null);
  const briefRef = useRef<DecisionBrief | null>(null);
  const lastQuestionRef = useRef<string>("");
  const turnHistoryRef = useRef<DecisionTurn[]>([]);

  // Assist Agent job launcher + live status polling state
  const [leasing, setLeasing] = useState(false);
  const [trackedJobs, setTrackedJobs] = useState<TrackedAssistJob[]>([]);
  const [turnJobIds, setTurnJobIds] = useState<string[]>([]);
  const [nowMs, setNowMs] = useState<number>(() => Date.now());
  const pollAssistJobRef = useRef(pollAssistJob);
  pollAssistJobRef.current = pollAssistJob;

  // Relay mode state (strictly preview & confirm, NEVER auto-sends)
  const [relayChannel, setRelayChannel] = useState<RelayChannel>("outlook");
  const [relayRecipient, setRelayRecipient] = useState<string>("");
  const [relayEmail, setRelayEmail] = useState<string>("");
  const [selectedTeammate, setSelectedTeammate] = useState<RelayTeammate | null>(null);
  const [teammates, setTeammates] = useState<RelayTeammate[]>([]);
  const [teammatesLoading, setTeammatesLoading] = useState(false);
  const [teammateQuery, setTeammateQuery] = useState("");
  const [teammateMenuOpen, setTeammateMenuOpen] = useState(false);
  const [teammateHighlightIdx, setTeammateHighlightIdx] = useState(0);
  const teammatesFetchedRef = useRef(false);
  const teammatePickerRef = useRef<HTMLDivElement>(null);
  const [currencyAuditLoading, setCurrencyAuditLoading] = useState(false);
  const [currencyAuditIncluded, setCurrencyAuditIncluded] = useState(false);
  const [relaySubject, setRelaySubject] = useState<string>("");
  const [relayLine1, setRelayLine1] = useState<string>("");
  const [relayLine2, setRelayLine2] = useState<string>("");
  const [relaySources, setRelaySources] = useState<RelaySourceLink[]>([]);
  const [relayWhy, setRelayWhy] = useState<string>("");
  const [relayOptionLabel, setRelayOptionLabel] = useState<string>("");
  const [relayBusy, setRelayBusy] = useState(false);
  const [relayCopied, setRelayCopied] = useState<"brief" | "teams" | null>(null);
  const [relaySavedMsg, setRelaySavedMsg] = useState<string | null>(null);

  const copyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  // Lazily fetch real colleagues when Relay mode opens (fail-soft to manual input if restricted/empty)
  useEffect(() => {
    if (mode !== "relay" || teammatesFetchedRef.current) return;
    let cancelled = false;
    const ctl = new AbortController();
    setTeammatesLoading(true);
    Promise.allSettled([getTeam(ctl.signal), getAutopilotColleagues(ctl.signal)])
      .then(([teamRes, colRes]) => {
        if (cancelled) return;
        teammatesFetchedRef.current = true;
        const teamPeople =
          teamRes.status === "fulfilled" && Array.isArray(teamRes.value?.people)
            ? teamRes.value.people
            : [];
        const colleagues =
          colRes.status === "fulfilled" && Array.isArray(colRes.value?.people)
            ? colRes.value.people
            : [];
        setTeammates(normalizeRelayTeammates(colleagues, teamPeople));
      })
      .catch(() => {
        // Fail soft to manual email input
      })
      .finally(() => {
        if (!cancelled) setTeammatesLoading(false);
      });
    return () => {
      cancelled = true;
      ctl.abort();
    };
  }, [mode]);

  // Close searchable teammate picker menu on outside click
  useEffect(() => {
    if (!teammateMenuOpen) return;
    const onPointerDown = (e: MouseEvent) => {
      if (teammatePickerRef.current && !teammatePickerRef.current.contains(e.target as Node)) {
        setTeammateMenuOpen(false);
      }
    };
    document.addEventListener("mousedown", onPointerDown);
    return () => document.removeEventListener("mousedown", onPointerDown);
  }, [teammateMenuOpen]);

  const filteredTeammates = useMemo(
    () => filterRelayTeammates(teammates, teammateQuery),
    [teammates, teammateQuery],
  );

  const quickTeammates = useMemo(
    () => teammates.filter((t) => Boolean(t.email)).slice(0, 4),
    [teammates],
  );

  const selectRelayTeammate = useCallback((tm: RelayTeammate) => {
    setSelectedTeammate(tm);
    setRelayRecipient(tm.name);
    setRelayEmail(tm.email);
    setTeammateQuery("");
    setTeammateMenuOpen(false);
    setTeammateHighlightIdx(0);
  }, []);

  const clearRelayTeammate = useCallback(() => {
    setSelectedTeammate(null);
    setRelayRecipient("");
    setRelayEmail("");
    setTeammateQuery("");
    setTeammateHighlightIdx(0);
  }, []);

  const includeCurrencyAuditInRelay = useCallback(async () => {
    if (currencyAuditLoading) return;
    setCurrencyAuditLoading(true);
    try {
      const audit = await getCurrencyAudit();
      const line = formatCurrencyAuditRelayLine(audit);
      if (!relayLine1.trim()) {
        setRelayLine1(line);
      } else if (!relayLine2.trim()) {
        setRelayLine2(line);
      } else {
        setRelayLine2((prev) => (prev.includes("Functional CAD") ? line : `${prev} ${line}`));
      }
      if (!relaySubject.trim()) {
        setRelaySubject(`${audit.year} YTD Dual-Currency Revenue Audit`);
      }
      setCurrencyAuditIncluded(true);
      onNotify?.("Added live YTD USD / CAD / Functional CAD totals to relay draft.");
    } catch {
      onNotify?.("Currency audit is unavailable right now.");
    } finally {
      setCurrencyAuditLoading(false);
    }
  }, [currencyAuditLoading, relayLine1, relayLine2, relaySubject, onNotify]);

  useEffect(() => {
    return () => {
      abortRef.current?.abort();
      if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
    };
  }, []);

  // Poll active (non-terminal) Assist jobs for live queued -> running -> prepared/completed transitions
  const activeJobIdsKey = useMemo(
    () =>
      trackedJobs
        .filter((j) => !isAssistJobTerminal(j.stage))
        .map((j) => j.id)
        .sort()
        .join(","),
    [trackedJobs],
  );

  useEffect(() => {
    if (!activeJobIdsKey) return;
    const tickId = window.setInterval(() => {
      setNowMs(Date.now());
    }, 1000);
    return () => window.clearInterval(tickId);
  }, [activeJobIdsKey]);

  useEffect(() => {
    if (!activeJobIdsKey) return;
    const ids = activeJobIdsKey.split(",").filter(Boolean);
    let cancelled = false;
    const ctl = new AbortController();

    const pollOnce = async () => {
      try {
        const customPoller = pollAssistJobRef.current;
        if (customPoller) {
          const updates = await Promise.all(
            ids.map(async (id) => {
              try {
                const job = await customPoller(id, ctl.signal);
                return job ? ([id, job] as const) : null;
              } catch {
                return null;
              }
            }),
          );
          if (cancelled) return;
          const byId = new Map<string, Partial<AssistJob>>();
          for (const item of updates) {
            if (item) byId.set(item[0], item[1]);
          }
          if (byId.size > 0) {
            const stamp = Date.now();
            setNowMs(stamp);
            setTrackedJobs((prev) =>
              prev.map((entry) => {
                const fresh = byId.get(entry.id);
                if (!fresh) return entry;
                const nextStage = normalizeAssistJobStage(fresh);
                const piecesPrepared = Array.isArray(fresh.pieces)
                  ? fresh.pieces.filter((p) => p.status === "prepared").length
                  : entry.piecesPrepared;
                const terminal = isAssistJobTerminal(nextStage);
                return {
                  ...entry,
                  stage: nextStage,
                  progress: fresh.progress ?? entry.progress,
                  summary: fresh.summary ?? entry.summary,
                  message: fresh.message || fresh.progress || fresh.summary || entry.message,
                  piecesPrepared,
                  finishedAtMs: terminal ? (entry.finishedAtMs ?? stamp) : undefined,
                  assistHref: buildAssistJobHref(entry.id, nextStage),
                };
              }),
            );
          }
          return;
        }

        const list = await getAssistJobs(ctl.signal, true);
        if (cancelled) return;
        const byId = new Map<string, AssistJob>();
        for (const job of list.jobs ?? []) {
          if (job?.job_id) byId.set(job.job_id, job);
        }
        if (byId.size === 0) return;

        const stamp = Date.now();
        setNowMs(stamp);
        setTrackedJobs((prev) =>
          prev.map((entry) => {
            const fresh = byId.get(entry.id);
            if (!fresh) return entry;
            const nextStage = normalizeAssistJobStage(fresh);
            const piecesPrepared = Array.isArray(fresh.pieces)
              ? fresh.pieces.filter((p) => p.status === "prepared").length
              : entry.piecesPrepared;
            const terminal = isAssistJobTerminal(nextStage);
            return {
              ...entry,
              stage: nextStage,
              progress: fresh.progress || entry.progress,
              summary: fresh.summary || entry.summary,
              message: fresh.message || fresh.progress || fresh.summary || entry.message,
              piecesPrepared,
              finishedAtMs: terminal ? (entry.finishedAtMs ?? stamp) : undefined,
              assistHref: buildAssistJobHref(entry.id, nextStage),
            };
          }),
        );
      } catch {
        // Keep polling quietly on transient network hiccups
      }
    };

    const intervalId = window.setInterval(() => {
      void pollOnce();
    }, Math.max(50, jobPollIntervalMs));

    return () => {
      cancelled = true;
      ctl.abort();
      window.clearInterval(intervalId);
    };
  }, [activeJobIdsKey, jobPollIntervalMs]);

  const stopActive = useCallback(() => {
    abortRef.current?.abort();
    abortRef.current = null;
    setBusy(false);
    setRelayBusy(false);
    setStatusLine("Stopped.");
  }, []);

  const syncInlineDraftFromBrief = useCallback(
    (
      targetBrief: DecisionBrief,
      questionText: string,
      optId?: DecisionOptionId | "OTHER",
      customVal?: string,
    ) => {
      const seed = buildBriefRelaySeed({
        brief: targetBrief,
        question: questionText,
        selectedOptionId: optId,
        customText: customVal,
        origin,
      });
      setInlineSubject(seed.subject);
      setInlineBody(seed.body);
    },
    [origin],
  );

  const resetDecideThread = useCallback(() => {
    abortRef.current?.abort();
    abortRef.current = null;
    briefRef.current = null;
    lastQuestionRef.current = "";
    turnHistoryRef.current = [];
    setBusy(false);
    setBrief(null);
    setSelectedOption(null);
    setCustomOptionOpen(false);
    setCustomOptionText("");
    setInlineDraftOpen(false);
    setInlineSubject("");
    setInlineBody("");
    setTurnJobIds([]);
    setLastQuestion("");
    setTurnHistory([]);
    setHistoryOpen(false);
    setLiveSteps([]);
    setLiveVerdict("");
    setStreamPreview("");
    setStatusLine("");
    setError(null);
    setInput("");
    inputRef.current?.focus();
  }, []);

  const executeDecide = useCallback(
    async (rawQuestion: string, opts?: { fresh?: boolean }) => {
      const q = rawQuestion.trim();
      if (!q) return;
      abortRef.current?.abort();
      const ctl = new AbortController();
      abortRef.current = ctl;

      let priorTurns: DecisionTurn[] = opts?.fresh ? [] : turnHistoryRef.current;
      if (opts?.fresh) {
        turnHistoryRef.current = [];
        setTurnHistory([]);
      } else if (briefRef.current && lastQuestionRef.current) {
        const prevBrief = briefRef.current;
        const recOpt = prevBrief.options.find((o) => o.id === prevBrief.recommendedId);
        const archivedTurn: DecisionTurn = {
          id: `turn-${Date.now()}-${priorTurns.length}`,
          question: lastQuestionRef.current,
          verdict: prevBrief.verdict,
          recommendedId: prevBrief.recommendedId,
          recommendedTitle: recOpt?.title ?? prevBrief.verdict,
          conversationId: prevBrief.conversationId,
          at: new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }),
        };
        priorTurns = appendDecisionTurn(priorTurns, archivedTurn);
        turnHistoryRef.current = priorTurns;
        setTurnHistory(priorTurns);
      }

      setBusy(true);
      setError(null);
      setSelectedOption(null);
      setCustomOptionOpen(false);
      setCustomOptionText("");
      setInlineDraftOpen(false);
      setTurnJobIds([]);
      const initialStatus = "Checking records...";
      setStatusLine(initialStatus);
      setLiveSteps(pushLiveTraceStep([], { label: initialStatus, kind: "status" }));
      setLiveVerdict("");
      setStreamPreview("");
      setLastQuestion(q);
      lastQuestionRef.current = q;

      const runner: AskStreamRunner = runAsk ?? ask;
      let finalAnswer: Answer | null = null;
      let latestText = "";

      try {
        const framed = buildDecidePrompt(q, effectivePageContext, priorTurns);
        const latestConvId =
          [...priorTurns]
            .reverse()
            .find((t) => t.conversationId && !t.conversationId.startsWith("local-"))
            ?.conversationId ?? null;
        const req: AskRequest = latestConvId
          ? { question: framed, mode: "auto", conversation_id: latestConvId }
          : { question: framed, mode: "auto" };

        for await (const ev of runner(req, ctl.signal)) {
          if (ctl.signal.aborted) return;
          const rawEv = ev as unknown as { event?: string; data?: Record<string, unknown> };

          if (ev.event === "status" && ev.data?.message) {
            const msg = String(ev.data.message);
            setStatusLine(msg);
            setLiveSteps((prev) =>
              pushLiveTraceStep(prev, {
                label: msg,
                kind: "status",
                elapsedMs: typeof ev.data?.elapsed_ms === "number" ? ev.data.elapsed_ms : undefined,
              }),
            );
          } else if (ev.event === "sources" && Array.isArray(ev.data?.sources)) {
            const count = ev.data.sources.length;
            if (count > 0) {
              const label = `Checked ${count} ${count === 1 ? "source" : "sources"}`;
              setLiveSteps((prev) =>
                pushLiveTraceStep(prev, { label, kind: "sources", status: "done" }),
              );
            }
          } else if (ev.event === "verdict" && typeof ev.data?.text === "string") {
            const extracted = extractStreamingVerdict(ev.data.text);
            const nextVerdict = extracted.verdict || ev.data.text.trim();
            if (nextVerdict) {
              setLiveVerdict(nextVerdict);
              setLiveSteps((prev) =>
                prev.map((s) => (s.status === "active" ? { ...s, status: "done" } : s)),
              );
            }
            if (extracted.rest) setStreamPreview(extracted.rest);
          } else if (ev.event === "token" && typeof ev.data?.text === "string") {
            latestText = ev.data.whole ? ev.data.text : latestText + ev.data.text;
            const extracted = extractStreamingVerdict(latestText);
            if (extracted.verdict) {
              setLiveVerdict(extracted.verdict);
            }
            setStreamPreview(extracted.rest || (extracted.verdict ? "" : latestText));
          } else if (rawEv.event === "tool_call" || rawEv.event === "step") {
            const msg = String(
              rawEv.data?.message ?? rawEv.data?.label ?? rawEv.data?.tool ?? rawEv.data?.step ?? "",
            ).trim();
            if (msg) {
              setStatusLine(msg);
              setLiveSteps((prev) => pushLiveTraceStep(prev, { label: msg, kind: "tool" }));
            }
          } else if (rawEv.event === "delta") {
            const chunk =
              typeof rawEv.data?.text === "string"
                ? rawEv.data.text
                : typeof rawEv.data?.delta === "string"
                  ? rawEv.data.delta
                  : "";
            if (chunk) {
              latestText += chunk;
              const extracted = extractStreamingVerdict(latestText);
              if (extracted.verdict) setLiveVerdict(extracted.verdict);
              setStreamPreview(extracted.rest || (extracted.verdict ? "" : latestText));
            }
          } else if (ev.event === "answer") {
            finalAnswer = ev.data;
          } else if (ev.event === "error") {
            setError(plainError(ev.data));
          }
        }

        if (ctl.signal.aborted) return;
        if (finalAnswer) {
          const parsed = parseDecisionBrief(finalAnswer, q);
          briefRef.current = parsed;
          setBrief(parsed);
          setSelectedOption(parsed.recommendedId);
          syncInlineDraftFromBrief(parsed, q, parsed.recommendedId);
          setLiveSteps((prev) => prev.map((s) => ({ ...s, status: "done" })));
          setLiveVerdict("");
          setStreamPreview("");
          setStatusLine("");
        } else if (latestText.trim()) {
          const fallbackAnswer = {
            answer_id: `local-${Date.now()}`,
            conversation_id: `local-${Date.now()}`,
            question: q,
            direct_answer: latestText.trim(),
            outcome: "answered",
            latency_ms: 0,
            access_label: null,
            freshness: { as_of: "", stale: false, label: "" },
            hidden: { count: 0, by_owner: [] },
          } as unknown as Answer;
          const parsed = parseDecisionBrief(fallbackAnswer, q);
          briefRef.current = parsed;
          setBrief(parsed);
          setSelectedOption(parsed.recommendedId);
          syncInlineDraftFromBrief(parsed, q, parsed.recommendedId);
          setLiveSteps((prev) => prev.map((s) => ({ ...s, status: "done" })));
          setLiveVerdict("");
          setStreamPreview("");
          setStatusLine("");
        }
      } catch (e) {
        if (!ctl.signal.aborted) {
          setError(plainError(e));
        }
      } finally {
        if (!ctl.signal.aborted) {
          setBusy(false);
        }
      }
    },
    [effectivePageContext, runAsk, syncInlineDraftFromBrief],
  );

  const launchAgentJob = useCallback(
    async (
      rawTask: string,
      opts?: { optionId?: DecisionOptionId | "OTHER"; attachToTurn?: boolean; clearInput?: boolean },
    ) => {
      const task = rawTask.trim();
      if (!task || leasing) return;
      setLeasing(true);
      setError(null);
      try {
        let jobId = "";
        let initialStage: AssistJobStage = "queued";
        let message = "Agent launched in Assist. Waiting for worker.";
        let progress = "";
        let summary = "";
        let piecesPrepared = 0;

        if (onLeaseJob) {
          const res = await onLeaseJob(task);
          if (!res.ok) {
            setError(res.message);
            return;
          }
          jobId = res.jobId || `job-${Date.now()}`;
          initialStage = normalizeAssistJobStage({ status: res.status || "queued" });
          message = res.message;
        } else {
          const job = await requestAssistJob(task);
          jobId = job.job_id || `job-${Date.now()}`;
          initialStage = normalizeAssistJobStage(job);
          progress = job.progress || "";
          summary = job.summary || "";
          message = job.message || job.progress || "Agent launched in Assist. Prepares drafts for your review.";
          piecesPrepared = Array.isArray(job.pieces)
            ? job.pieces.filter((p) => p.status === "prepared").length
            : 0;
        }

        const startedAtMs = Date.now();
        setNowMs(startedAtMs);
        const entry: TrackedAssistJob = {
          id: jobId,
          task,
          optionId: opts?.optionId,
          stage: initialStage,
          message,
          progress,
          summary,
          startedAtMs,
          finishedAtMs: isAssistJobTerminal(initialStage) ? startedAtMs : undefined,
          at: new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }),
          assistHref: buildAssistJobHref(jobId, initialStage),
          piecesPrepared,
        };

        setTrackedJobs((prev) => [entry, ...prev.filter((j) => j.id !== entry.id)].slice(0, 6));
        if (opts?.attachToTurn) {
          setTurnJobIds((prev) => [entry.id, ...prev.filter((id) => id !== entry.id)].slice(0, 4));
        }
        if (opts?.clearInput) {
          setInput("");
        }
        onNotify?.(message);
      } catch (e) {
        setError(plainError(e));
      } finally {
        setLeasing(false);
      }
    },
    [leasing, onLeaseJob, onNotify],
  );

  const executeRelayDraft = useCallback(
    async (rawTopic: string) => {
      const topic = rawTopic.trim();
      if (!topic) return;
      abortRef.current?.abort();
      const ctl = new AbortController();
      abortRef.current = ctl;

      setRelayBusy(true);
      setRelaySavedMsg(null);
      setError(null);

      const runner: AskStreamRunner = runAsk ?? ask;
      let rawText = "";
      try {
        const prompt = buildRelayPrompt(topic, relayRecipient, relayChannel);
        for await (const ev of runner({ question: prompt, mode: "auto" }, ctl.signal)) {
          if (ctl.signal.aborted) return;
          if (ev.event === "token" && typeof ev.data?.text === "string") {
            rawText = ev.data.whole ? ev.data.text : rawText + ev.data.text;
          } else if (ev.event === "answer" && ev.data?.direct_answer) {
            rawText = ev.data.direct_answer;
          }
        }
        if (ctl.signal.aborted) return;
        const draft = buildRelayDraft({
          recipient: relayRecipient,
          recipientEmail: relayEmail,
          channel: relayChannel,
          rawText: rawText || topic,
          sources: relaySources,
          fallbackTopic: topic,
        });
        setRelaySubject(draft.subject);
        setRelayLine1(draft.lines[0]);
        setRelayLine2(draft.lines[1]);
      } catch (e) {
        if (!ctl.signal.aborted) {
          const fallback = buildRelayDraft({
            recipient: relayRecipient,
            recipientEmail: relayEmail,
            channel: relayChannel,
            rawText: topic,
            sources: relaySources,
            fallbackTopic: topic,
          });
          setRelaySubject(fallback.subject);
          setRelayLine1(fallback.lines[0]);
          setRelayLine2(fallback.lines[1]);
          setError(`Drafted locally (${plainError(e)}). Edit before copying or opening.`);
        }
      } finally {
        if (!ctl.signal.aborted) {
          setRelayBusy(false);
        }
      }
    },
    [relayChannel, relayEmail, relayRecipient, relaySources, runAsk],
  );

  // Sync initialPrompt when caller updates it
  const lastAutoRef = useRef<string>("");
  useEffect(() => {
    if (!initialPrompt) return;
    setInput(initialPrompt);
    if (autoRunPrompt && initialPrompt !== lastAutoRef.current) {
      lastAutoRef.current = initialPrompt;
      if (mode === "decide") void executeDecide(initialPrompt);
      else if (mode === "relay") void executeRelayDraft(initialPrompt);
    }
  }, [initialPrompt, autoRunPrompt, mode, executeDecide, executeRelayDraft]);

  const handleSubmit = useCallback(
    (overrideText?: string) => {
      const text = (overrideText ?? input).trim();
      if (!text) return;
      if (mode === "decide") {
        setInput("");
        void executeDecide(text);
      } else if (mode === "lease") {
        void launchAgentJob(text, { clearInput: true });
      } else {
        void executeRelayDraft(text);
      }
    },
    [input, mode, executeDecide, launchAgentJob, executeRelayDraft],
  );

  const handleVoiceFinal = useCallback(
    (spoken: string) => {
      const clean = spoken.trim();
      setVoiceInterim("");
      if (!clean) return;
      if (autoSendVoice) {
        setInput(clean);
        handleSubmit(clean);
      } else {
        setInput((prev) => {
          const base = prev.trimEnd();
          return base ? `${base} ${clean}` : clean;
        });
        inputRef.current?.focus();
      }
    },
    [autoSendVoice, handleSubmit],
  );

  const voice = useVoiceInput({
    onFinal: handleVoiceFinal,
    onInterim: setVoiceInterim,
    disabled: busy || relayBusy,
  });

  // Alt+V voice dictation toggle anywhere inside the active panel
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (isVoiceShortcut(e)) {
        e.preventDefault();
        voice.toggle();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [voice]);

  // Inline editable draft computed URLs for the current Decide turn
  const inlineRelayDraft = useMemo<RelayDraft | null>(() => {
    if (!brief) return null;
    const seed = buildBriefRelaySeed({
      brief,
      question: lastQuestion,
      selectedOptionId: selectedOption ?? brief.recommendedId,
      customText: customOptionText,
      origin,
    });
    const activeSubject = inlineSubject.trim() || seed.subject;
    const activeBody = inlineBody.trim() || seed.body;
    return buildRelayDraft({
      recipient: inlineTo.trim() || relayRecipient,
      recipientEmail: inlineTo.includes("@") ? inlineTo.trim() : "",
      channel: "outlook",
      subject: activeSubject,
      rawText: `${seed.line1}\n${seed.line2}`,
      bodyOverride: activeBody,
      why: seed.why,
      optionLabel: seed.optionLabel,
      sources: seed.sources,
      fallbackTopic: brief.verdict,
    });
  }, [brief, lastQuestion, selectedOption, customOptionText, origin, inlineSubject, inlineBody, inlineTo, relayRecipient]);

  const activeRelayDraft = useMemo<RelayDraft>(() => {
    const combined = [relayLine1, relayLine2].filter((l) => l.trim()).join("\n");
    return buildRelayDraft({
      recipient: relayRecipient,
      recipientEmail: relayEmail,
      channel: relayChannel,
      subject: relaySubject,
      rawText: combined || input,
      why: relayWhy,
      optionLabel: relayOptionLabel,
      sources: relaySources,
      fallbackTopic: input,
    });
  }, [relayLine1, relayLine2, relayRecipient, relayEmail, relayChannel, relaySubject, relayWhy, relayOptionLabel, relaySources, input]);

  const copyTextWithBadge = async (
    text: string,
    target: "inline" | "relay",
    kind: "brief" | "teams",
    notice: string,
  ) => {
    try {
      await navigator.clipboard.writeText(text);
      if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
      if (target === "inline") {
        setInlineCopied(kind);
        copyTimerRef.current = setTimeout(() => setInlineCopied(null), 1800);
      } else {
        setRelayCopied(kind);
        copyTimerRef.current = setTimeout(() => setRelayCopied(null), 1800);
      }
      onNotify?.(notice);
    } catch {
      // clipboard unavailable
    }
  };

  const saveRelayToAssist = async () => {
    setRelaySavedMsg(null);
    try {
      if (onSaveAssistDraft) {
        const r = await onSaveAssistDraft(activeRelayDraft);
        setRelaySavedMsg(r.message);
      } else {
        await prepareEmailDraft({
          title: activeRelayDraft.subject,
          summary: `To: ${activeRelayDraft.recipient}${activeRelayDraft.recipientEmail ? ` <${activeRelayDraft.recipientEmail}>` : ""}\nChannel: ${activeRelayDraft.channel === "teams" ? "Teams" : "Outlook"}\n\n${activeRelayDraft.body}`,
          attach_file: false,
          format: "docx",
        });
        setRelaySavedMsg("Saved to Assist drafts for your confirmation (not sent).");
      }
    } catch (e) {
      setRelaySavedMsg(`Could not save draft: ${plainError(e)}`);
    }
  };

  const handleSelectOption = (optId: DecisionOptionId) => {
    setSelectedOption(optId);
    setCustomOptionOpen(false);
    if (brief) {
      syncInlineDraftFromBrief(brief, lastQuestion, optId);
    }
  };

  const handleLaunchOption = (optId: DecisionOptionId) => {
    if (!brief) return;
    const opt = brief.options.find((o) => o.id === optId);
    setSelectedOption(optId);
    const sourceRefs = brief.evidence
      .slice(0, 3)
      .map((e) => `${e.system}:${e.title}`)
      .join(", ");
    const task = opt
      ? `Option ${opt.id}: ${opt.title}. Why: ${opt.why}. Context: ${brief.verdict}${sourceRefs ? ` (Sources: ${sourceRefs})` : ""}`
      : brief.verdict;
    void launchAgentJob(task, { optionId: optId, attachToTurn: true });
  };

  const handleDraftOption = (optId: DecisionOptionId) => {
    if (!brief) return;
    setSelectedOption(optId);
    syncInlineDraftFromBrief(brief, lastQuestion, optId);
    setInlineDraftOpen(true);
  };

  const handleLaunchCustomOption = () => {
    const clean = customOptionText.trim();
    if (!clean || !brief) return;
    setSelectedOption("OTHER");
    const task = `Custom direction: ${clean}. Context: ${brief.verdict}`;
    void launchAgentJob(task, { optionId: "OTHER", attachToTurn: true });
  };

  const handleDraftCustomOption = () => {
    const clean = customOptionText.trim();
    if (!clean || !brief) return;
    setSelectedOption("OTHER");
    syncInlineDraftFromBrief(brief, lastQuestion, "OTHER", clean);
    setInlineDraftOpen(true);
  };

  const handoffBriefToRelay = () => {
    if (!brief) return;
    const seed = buildBriefRelaySeed({
      brief,
      question: lastQuestion,
      selectedOptionId: selectedOption ?? brief.recommendedId,
      customText: customOptionText,
      origin,
    });
    setRelaySubject(inlineSubject.trim() || seed.subject);
    setRelayLine1(seed.line1);
    setRelayLine2(seed.line2);
    setRelaySources(seed.sources);
    setRelayWhy(seed.why);
    setRelayOptionLabel(seed.optionLabel);
    if (inlineTo.includes("@")) setRelayEmail(inlineTo.trim());
    setMode("relay");
  };

  const turnJobs = useMemo(() => {
    const byId = new Map(trackedJobs.map((j) => [j.id, j]));
    return turnJobIds.map((id) => byId.get(id)).filter((j): j is TrackedAssistJob => Boolean(j));
  }, [trackedJobs, turnJobIds]);

  const evidenceById = useMemo(() => {
    const map = new Map<string, DecisionBrief["evidence"][number]>();
    for (const ev of brief?.evidence ?? []) {
      map.set(ev.id, ev);
    }
    return map;
  }, [brief]);

  const followUpSuggestions = useMemo(
    () => (brief ? buildFollowUpSuggestions(brief, routeCtx.area) : []),
    [brief, routeCtx.area],
  );

  const placeholder =
    voiceInterim
      ? `Hearing: "${voiceInterim}"`
      : voice.listening
        ? "Listening... speak your question (Alt+V to stop)"
        : mode === "decide"
          ? brief
            ? "Ask a follow-up (e.g. What if we split the shipment?)..."
            : "Ask for a decision brief (verdict + A/B/C/D options + source proof)..."
          : mode === "lease"
            ? "Describe a task to launch an Assist agent..."
            : "Topic or facts to draft into an Outlook or Teams relay...";

  return (
    <div
      data-testid="decision-bot-panel"
      data-mode={mode}
      className={cn("flex flex-col gap-3 text-[13px] text-fg", className)}
    >
      {/* Mode Pills + Hands-Free Voice Toggle */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        {!hideModeStrip ? (
          <div
            role="tablist"
            aria-label="Decision Bot modes"
            className="inline-flex items-center gap-0.5 rounded-lg border border-border bg-surface p-0.5"
          >
            {MODE_META.map((m) => {
              const active = mode === m.id;
              return (
                <button
                  key={m.id}
                  type="button"
                  role="tab"
                  aria-selected={active}
                  onClick={() => setMode(m.id)}
                  data-testid={`bot-mode-${m.id}`}
                  title={m.hint}
                  className={cn(
                    "inline-flex h-7 items-center gap-1.5 rounded-md px-2.5 text-[12px] font-medium transition-colors cursor-pointer",
                    active ? "bg-fg text-bg" : "text-muted hover:text-fg",
                  )}
                >
                  {m.id === "decide" && <Zap className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />}
                  {m.id === "lease" && <Workflow className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />}
                  {m.id === "relay" && <Send className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />}
                  <span>{m.label}</span>
                </button>
              );
            })}
          </div>
        ) : (
          <span className="text-[11.5px] text-muted">
            {mode === "decide"
              ? "Press Alt+V to speak · A/B/C/D + Other choices with source links"
              : mode === "lease"
                ? "Launch real Assist agents with live status polling"
                : "Draft Outlook & Teams updates (never auto-sent)"}
          </span>
        )}

        <button
          type="button"
          aria-pressed={autoSendVoice}
          onClick={() => setAutoSendVoice((v) => !v)}
          data-testid="bot-voice-autosend"
          title="Automatically submit when you finish speaking"
          className={cn(
            "inline-flex h-7 items-center gap-1.5 rounded-md border px-2 text-[11.5px] font-medium transition-colors cursor-pointer",
            autoSendVoice
              ? "border-accent bg-accent-soft text-accent"
              : "border-border bg-bg text-muted hover:border-border-strong hover:text-fg",
          )}
        >
          <Bot className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
          <span>{autoSendVoice ? "Voice auto-send: On" : "Voice auto-send: Off"}</span>
        </button>
      </div>

      {/* Voice-First Instant Command Bar */}
      <form
        onSubmit={(e) => {
          e.preventDefault();
          handleSubmit();
        }}
        className="flex items-center gap-2 rounded-xl border border-border-strong bg-bg px-3 py-1.5 focus-within:border-accent"
      >
        <Sparkles className="size-4 shrink-0 text-accent" strokeWidth={2} aria-hidden />
        <input
          ref={inputRef}
          type="text"
          value={input}
          onChange={(e) => setInput(e.target.value)}
          placeholder={placeholder}
          aria-label="Decision Bot input"
          data-testid="bot-input"
          className="h-9 min-w-0 flex-1 bg-transparent text-[14px] text-fg outline-none placeholder:text-faint"
        />
        <VoiceInputButton
          voice={voice}
          size="sm"
          variant="pill"
          label="Speak to Decision Bot"
          shortcutHint="Alt+V"
          data-testid="bot-voice-mic"
        />
        {busy || relayBusy ? (
          <button
            type="button"
            onClick={stopActive}
            data-testid="bot-stop-btn"
            className="inline-flex h-8 shrink-0 items-center gap-1 rounded-lg border border-border bg-surface px-2.5 text-[12px] font-medium text-fg hover:bg-hover cursor-pointer"
          >
            <Square className="size-3 shrink-0" aria-hidden />
            Stop
          </button>
        ) : (
          <button
            type="submit"
            disabled={!input.trim() || leasing}
            data-testid="bot-submit-btn"
            className="inline-flex h-8 shrink-0 items-center gap-1 rounded-lg bg-fg px-3 text-[12px] font-medium text-bg transition-opacity hover:opacity-90 disabled:cursor-default disabled:opacity-45 cursor-pointer"
          >
            {leasing ? (
              <Loader2 className="size-3.5 animate-spin" aria-hidden />
            ) : (
              <ArrowUpRight className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
            )}
            <span>{mode === "decide" ? "Decide" : mode === "lease" ? "Delegate" : "Draft message"}</span>
          </button>
        )}
      </form>

      {/* Live Interim Voice Preview */}
      {(voiceInterim || voice.listening) && (
        <div
          role="status"
          data-testid="bot-voice-interim"
          className="flex items-center justify-between gap-2 rounded-lg border border-border bg-surface px-3 py-1.5 text-[12px] text-muted"
        >
          <span className="inline-flex min-w-0 items-center gap-2">
            <span className="size-2 shrink-0 rounded-full bg-late" aria-hidden />
            <span className="truncate">
              {voiceInterim ? `Hearing: "${voiceInterim}"` : "Listening... speak naturally (Alt+V to stop)"}
            </span>
          </span>
          <span className="shrink-0 text-[11px] text-faint">
            {autoSendVoice ? "Auto-sends on pause" : "Appends to prompt"}
          </span>
        </div>
      )}

      {/* Inline Error Banner */}
      {error && (
        <p
          role="alert"
          data-testid="bot-error"
          className="rounded-lg border border-late/35 bg-surface px-3 py-2 text-[12px] text-late"
        >
          {error}
        </p>
      )}

      {/* ================= MODE 1: DECIDE (GROK-STYLE BRIEF + A/B/C/D/OTHER + LIVE AGENT + RELAY) ================= */}
      {mode === "decide" && (
        <div className="space-y-3" data-testid="bot-decide-pane">
          {/* Compact Collapsible Prior-Turn Breadcrumb */}
          {turnHistory.length > 0 && (
            <div
              data-testid="bot-turn-history"
              className="space-y-1.5 rounded-lg border border-border bg-surface px-2.5 py-1.5 text-[11.5px]"
            >
              <div className="flex items-center justify-between gap-2">
                <button
                  type="button"
                  aria-expanded={historyOpen}
                  onClick={() => setHistoryOpen((v) => !v)}
                  data-testid="bot-history-toggle"
                  className="inline-flex min-w-0 flex-1 items-center gap-1.5 text-left text-muted hover:text-fg cursor-pointer"
                >
                  <History className="size-3.5 shrink-0 text-accent" strokeWidth={2} aria-hidden />
                  <span className="shrink-0 font-medium text-fg">
                    Prior {turnHistory.length === 1 ? "turn" : "turns"} ({turnHistory.length})
                  </span>
                  <span className="min-w-0 truncate text-faint">
                    · {turnHistory[turnHistory.length - 1].question}
                  </span>
                  <ChevronDown
                    className={cn("ml-auto size-3.5 shrink-0 transition-transform", historyOpen && "rotate-180")}
                    strokeWidth={2}
                    aria-hidden
                  />
                </button>
                <button
                  type="button"
                  onClick={resetDecideThread}
                  data-testid="bot-clear-history"
                  className="inline-flex h-5 shrink-0 items-center gap-1 rounded-md border border-border bg-bg px-1.5 text-[10.5px] font-medium text-muted hover:border-border-strong hover:text-fg cursor-pointer"
                >
                  <RotateCcw className="size-2.5 shrink-0" strokeWidth={2} aria-hidden />
                  New topic
                </button>
              </div>
              {historyOpen && (
                <ol
                  data-testid="bot-history-list"
                  className="space-y-1 border-t border-border pt-1.5"
                >
                  {turnHistory.map((turn, idx) => (
                    <li
                      key={turn.id}
                      data-testid="bot-history-item"
                      className="flex items-start justify-between gap-2 rounded-md border border-border bg-bg px-2 py-1.5"
                    >
                      <div className="min-w-0 flex-1 space-y-0.5">
                        <div className="flex items-center gap-1.5 text-[11px] text-faint">
                          <span className="font-mono font-medium text-muted">T{idx + 1}</span>
                          <span className="truncate font-medium text-fg">{turn.question}</span>
                        </div>
                        <p className="line-clamp-2 text-[11.5px] leading-4 text-muted">
                          {turn.verdict}
                        </p>
                      </div>
                      <span className="shrink-0 rounded-md border border-border bg-surface px-1.5 py-0.5 font-mono text-[10px] font-medium text-muted">
                        Rec {turn.recommendedId}
                      </span>
                    </li>
                  ))}
                </ol>
              )}
            </div>
          )}

          {/* Route-Aware Quick Decision Chips */}
          {!brief && !busy && (
            <div className="space-y-1.5">
              <div className="flex items-center justify-between gap-2">
                <span
                  data-testid="bot-route-context"
                  data-route-area={routeCtx.area}
                  className="inline-flex items-center gap-1 rounded-md border border-border bg-bg px-1.5 py-0.5 text-[10.5px] font-medium text-muted"
                >
                  <Sparkles className="size-3 shrink-0 text-accent" strokeWidth={2} aria-hidden />
                  <span>{routeCtx.label} quick prompts</span>
                </span>
              </div>
              <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Quick decision prompts">
                {routeCtx.chips.map((prompt, idx) => (
                  <button
                    key={prompt}
                    type="button"
                    data-testid={`bot-quick-chip-${idx}`}
                    onClick={() => {
                      setInput("");
                      void executeDecide(prompt);
                    }}
                    className="inline-flex h-7 items-center rounded-md border border-border bg-surface px-2.5 text-[11.5px] text-muted hover:border-border-strong hover:bg-hover hover:text-fg cursor-pointer"
                  >
                    {prompt}
                  </button>
                ))}
              </div>
            </div>
          )}

          {/* Live Streaming Tool-Activity Pills + Instant First-Line Verdict */}
          {busy && (
            <div
              role="status"
              data-testid="bot-thinking"
              className="space-y-2.5 rounded-xl border border-border bg-surface px-3.5 py-3"
            >
              {liveVerdict && (
                <div
                  data-testid="bot-live-verdict"
                  className="space-y-1 rounded-lg border border-accent/40 bg-bg px-3 py-2"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="inline-flex items-center gap-1 text-[10.5px] font-semibold uppercase tracking-[0.04em] text-accent">
                      <Zap className="size-3 shrink-0" strokeWidth={2.2} aria-hidden />
                      Direct Verdict
                    </span>
                    <span className="inline-flex items-center gap-1 text-[10.5px] text-faint">
                      <Loader2 className="size-2.5 shrink-0 animate-spin text-accent" aria-hidden />
                      Streaming options...
                    </span>
                  </div>
                  <p className="text-[14px] font-semibold leading-5 text-fg">{liveVerdict}</p>
                  {streamPreview && (
                    <p
                      data-testid="bot-stream-preview"
                      className="line-clamp-2 text-[11.5px] leading-4 text-muted"
                    >
                      {streamPreview}
                    </p>
                  )}
                </div>
              )}

              {liveSteps.length > 0 ? (
                <div
                  data-testid="bot-live-steps"
                  className="flex flex-wrap items-center gap-1.5"
                  aria-label="Live research activity"
                >
                  {liveSteps.map((step) => (
                    <span
                      key={step.id}
                      data-testid="bot-live-step"
                      data-step-status={step.status}
                      className={cn(
                        "inline-flex items-center gap-1 rounded-md border px-2 py-0.5 text-[11px] font-medium",
                        step.status === "done"
                          ? "border-border bg-bg text-muted"
                          : "border-accent/40 bg-accent-soft text-accent",
                      )}
                    >
                      {step.status === "done" ? (
                        <Check className="size-3 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
                      ) : (
                        <Loader2 className="size-3 shrink-0 animate-spin" aria-hidden />
                      )}
                      <span>{step.label}</span>
                    </span>
                  ))}
                </div>
              ) : (
                <div className="flex items-center gap-2 text-[12px] text-muted">
                  <Loader2 className="size-3.5 shrink-0 animate-spin text-accent" aria-hidden />
                  <span>{statusLine || "Synthesizing decision brief..."}</span>
                </div>
              )}

              {!liveVerdict && streamPreview && (
                <p
                  data-testid="bot-stream-preview"
                  className="line-clamp-3 text-[12.5px] leading-5 text-fg"
                >
                  {streamPreview}
                </p>
              )}
            </div>
          )}

          {brief && !busy && (
            <div
              data-testid="bot-decision-brief"
              className="space-y-3 rounded-xl border border-border bg-surface p-3.5"
            >
              {/* 1-Line Direct Verdict */}
              <div className="space-y-1 border-b border-border pb-2.5">
                <div className="flex items-center justify-between gap-2">
                  <span className="inline-flex items-center gap-1 text-[11px] font-semibold uppercase tracking-[0.04em] text-accent">
                    <Zap className="size-3 shrink-0" strokeWidth={2.2} aria-hidden />
                    Direct Verdict
                  </span>
                  <div className="flex items-center gap-2">
                    {brief.latencyMs !== null && brief.latencyMs > 0 && (
                      <span className="text-[11px] text-faint tabular-nums">
                        {(brief.latencyMs / 1000).toFixed(1)}s
                      </span>
                    )}
                    {turnHistory.length === 0 && (
                      <button
                        type="button"
                        onClick={resetDecideThread}
                        data-testid="bot-reset-brief"
                        className="inline-flex h-5 items-center gap-1 rounded-md border border-border bg-bg px-1.5 text-[10.5px] font-medium text-muted hover:border-border-strong hover:text-fg cursor-pointer"
                      >
                        <RotateCcw className="size-2.5 shrink-0" strokeWidth={2} aria-hidden />
                        New
                      </button>
                    )}
                  </div>
                </div>
                <p className="text-[14px] font-semibold leading-5 text-fg" data-testid="bot-verdict">
                  {brief.verdict}
                </p>
              </div>

              {/* Structured Options A / B / C / D Clickable Choice Cards */}
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2" data-testid="bot-options-grid">
                {brief.options.map((opt) => {
                  const isSelected = selectedOption === opt.id;
                  const optEvidence = opt.evidenceIds
                    .map((id) => evidenceById.get(id))
                    .filter((ev): ev is DecisionBrief["evidence"][number] => Boolean(ev));
                  return (
                    <div
                      key={opt.id}
                      data-testid={`bot-option-${opt.id}`}
                      data-recommended={opt.recommended ? "true" : "false"}
                      data-selected={isSelected ? "true" : "false"}
                      onClick={() => handleSelectOption(opt.id)}
                      className={cn(
                        "flex flex-col justify-between gap-2 rounded-lg border p-2.5 text-[12px] transition-colors cursor-pointer",
                        isSelected
                          ? "border-accent bg-bg ring-1 ring-accent/30"
                          : opt.recommended
                            ? "border-border-strong bg-bg hover:border-accent"
                            : "border-border bg-bg hover:border-border-strong",
                      )}
                    >
                      <div className="space-y-1">
                        <div className="flex items-center justify-between gap-1.5">
                          <span className="inline-flex items-center gap-1.5 font-mono text-[11px] font-semibold text-fg">
                            <span>Option {opt.id}</span>
                            {isSelected && <Check className="size-3 text-accent" strokeWidth={2.4} aria-hidden />}
                          </span>
                          {opt.recommended && (
                            <span className="rounded border border-accent/40 bg-accent-soft px-1.5 py-0.5 text-[10px] font-semibold text-accent">
                              Recommended
                            </span>
                          )}
                        </div>
                        <p className="font-medium leading-4 text-fg">{opt.title}</p>
                        <p
                          data-testid={`bot-option-why-${opt.id}`}
                          className="text-[11.5px] leading-4 text-fg/85"
                        >
                          <span className="font-semibold text-fg">Why: </span>
                          {opt.why}
                        </p>
                        <p
                          data-testid={`bot-option-risk-${opt.id}`}
                          className="text-[11.5px] leading-4 text-muted"
                        >
                          <span className="font-medium text-fg/80">Risk: </span>
                          {opt.tradeoff}
                        </p>
                        {optEvidence.length > 0 && (
                          <div className="flex flex-wrap items-center gap-1 pt-0.5">
                            {optEvidence.map((ev) => {
                              const extHref = safeHref(ev.externalUrl);
                              const openHref = safeHref(ev.openUrl);
                              const href = extHref || openHref;
                              if (!href) {
                                return (
                                  <span
                                    key={ev.id}
                                    className="inline-flex max-w-[180px] items-center gap-1 rounded border border-border bg-surface px-1.5 py-0.5 text-[10.5px] text-muted"
                                  >
                                    <span className="font-mono">{ev.system}</span>
                                    <span className="truncate">{ev.title}</span>
                                  </span>
                                );
                              }
                              const isExt = Boolean(extHref);
                              return isExt ? (
                                <a
                                  key={ev.id}
                                  href={href}
                                  target="_blank"
                                  rel="noopener noreferrer"
                                  onClick={(e) => e.stopPropagation()}
                                  className="inline-flex max-w-[180px] items-center gap-1 rounded border border-border bg-surface px-1.5 py-0.5 text-[10.5px] text-muted hover:border-accent hover:text-accent"
                                >
                                  <span className="font-mono">{ev.system}</span>
                                  <span className="truncate">{ev.title}</span>
                                  <ExternalLink className="size-2.5 shrink-0" aria-hidden />
                                </a>
                              ) : (
                                <Link
                                  key={ev.id}
                                  prefetch={false}
                                  href={href}
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    onNavigate?.();
                                  }}
                                  className="inline-flex max-w-[180px] items-center gap-1 rounded border border-border bg-surface px-1.5 py-0.5 text-[10.5px] text-muted hover:border-accent hover:text-accent"
                                >
                                  <span className="font-mono">{ev.system}</span>
                                  <span className="truncate">{ev.title}</span>
                                  <ArrowUpRight className="size-2.5 shrink-0" aria-hidden />
                                </Link>
                              );
                            })}
                          </div>
                        )}
                      </div>

                      <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
                        <button
                          type="button"
                          disabled={leasing}
                          onClick={(e) => {
                            e.stopPropagation();
                            handleLaunchOption(opt.id);
                          }}
                          data-testid={`bot-launch-option-${opt.id}`}
                          className="inline-flex h-6 flex-1 items-center justify-center gap-1 rounded-md bg-fg px-2 text-[11px] font-medium text-bg hover:opacity-90 disabled:opacity-45 cursor-pointer"
                        >
                          <Workflow className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                          <span>Choose {opt.id} &amp; Launch</span>
                        </button>
                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation();
                            handleDraftOption(opt.id);
                          }}
                          data-testid={`bot-draft-option-${opt.id}`}
                          className="inline-flex h-6 items-center justify-center gap-1 rounded-md border border-border bg-surface px-2 text-[11px] font-medium text-fg hover:border-border-strong hover:bg-hover cursor-pointer"
                        >
                          <Mail className="size-3 shrink-0 text-muted" strokeWidth={2} aria-hidden />
                          <span>Draft</span>
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>

              {/* Other / Custom Option Card */}
              <div
                data-testid="bot-option-other"
                data-selected={selectedOption === "OTHER" ? "true" : "false"}
                className={cn(
                  "rounded-lg border bg-bg p-2.5 text-[12px]",
                  selectedOption === "OTHER" || customOptionOpen
                    ? "border-accent"
                    : "border-border",
                )}
              >
                {!customOptionOpen ? (
                  <button
                    type="button"
                    onClick={() => {
                      setCustomOptionOpen(true);
                      setSelectedOption("OTHER");
                    }}
                    data-testid="bot-option-other-toggle"
                    className="flex w-full items-center justify-between gap-2 text-left text-[12px] font-medium text-muted hover:text-fg cursor-pointer"
                  >
                    <span className="inline-flex items-center gap-1.5">
                      <Pencil className="size-3.5 shrink-0 text-accent" strokeWidth={2} aria-hidden />
                      <span>Other / Custom: type or dictate your own choice</span>
                    </span>
                    <span className="inline-flex items-center gap-0.5 text-[11px] text-faint">
                      <span>Custom</span>
                      <ArrowUpRight className="size-3 shrink-0" aria-hidden />
                    </span>
                  </button>
                ) : (
                  <div className="space-y-2">
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-mono text-[11px] font-semibold text-fg">Option Other (Custom)</span>
                      <button
                        type="button"
                        onClick={() => setCustomOptionOpen(false)}
                        className="text-[11px] text-muted hover:text-fg cursor-pointer"
                      >
                        Collapse
                      </button>
                    </div>
                    <input
                      type="text"
                      value={customOptionText}
                      onChange={(e) => setCustomOptionText(e.target.value)}
                      placeholder="e.g. Request partial release of 200 units by Friday and confirm revised freight"
                      aria-label="Custom option direction"
                      data-testid="bot-custom-option-input"
                      className="h-8 w-full rounded-md border border-border bg-surface px-2.5 text-[12.5px] text-fg outline-none focus:border-accent"
                    />
                    <div className="flex flex-wrap items-center gap-1.5">
                      <button
                        type="button"
                        disabled={!customOptionText.trim() || leasing}
                        onClick={handleLaunchCustomOption}
                        data-testid="bot-launch-option-other"
                        className="inline-flex h-6 items-center gap-1 rounded-md bg-fg px-2.5 text-[11px] font-medium text-bg hover:opacity-90 disabled:opacity-45 cursor-pointer"
                      >
                        <Workflow className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                        Launch Agent
                      </button>
                      <button
                        type="button"
                        disabled={!customOptionText.trim()}
                        onClick={handleDraftCustomOption}
                        data-testid="bot-draft-option-other"
                        className="inline-flex h-6 items-center gap-1 rounded-md border border-border bg-surface px-2.5 text-[11px] font-medium text-fg hover:border-border-strong hover:bg-hover disabled:opacity-45 cursor-pointer"
                      >
                        <Mail className="size-3 shrink-0 text-muted" strokeWidth={2} aria-hidden />
                        Draft Relay
                      </button>
                      <button
                        type="button"
                        disabled={!customOptionText.trim()}
                        onClick={() => {
                          const q = customOptionText.trim();
                          if (!q) return;
                          void executeDecide(q);
                        }}
                        data-testid="bot-ask-option-other"
                        className="inline-flex h-6 items-center gap-1 rounded-md border border-border bg-surface px-2.5 text-[11px] font-medium text-muted hover:border-border-strong hover:text-fg disabled:opacity-45 cursor-pointer"
                      >
                        <Zap className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                        Evaluate as follow-up
                      </button>
                    </div>
                  </div>
                )}
              </div>

              {/* Why I recommend X */}
              <div
                data-testid="bot-why-recommended"
                className="rounded-lg border border-border bg-bg px-3 py-2 text-[12px]"
              >
                <span className="font-semibold text-fg">
                  Why I recommend {brief.recommendedId}:{" "}
                </span>
                <span className="text-muted">{brief.whyRecommended}</span>
              </div>

              {/* Clickable Chain-of-Custody Evidence Pills */}
              {brief.evidence.length > 0 && (
                <div className="space-y-1.5" data-testid="bot-evidence-list">
                  <span className="inline-flex items-center gap-1 text-[11px] font-medium text-faint">
                    <ShieldCheck className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                    Source Evidence ({brief.evidence.length} {brief.evidence.length === 1 ? "record" : "records"})
                  </span>
                  <div className="flex flex-wrap items-center gap-1.5">
                    {brief.evidence.map((ev) => {
                      const extHref = safeHref(ev.externalUrl);
                      const openHref = safeHref(ev.openUrl);
                      const href = extHref || openHref;
                      const isExternal = Boolean(extHref);
                      const label = `${ev.system} · ${ev.title}`;
                      if (!href) {
                        return (
                          <span
                            key={ev.id}
                            className="inline-flex items-center gap-1 rounded-md border border-border bg-bg px-2 py-0.5 text-[11.5px] text-muted"
                          >
                            {label}
                          </span>
                        );
                      }
                      return (
                        <span key={ev.id} className="inline-flex items-center gap-1">
                          {isExternal ? (
                            <a
                              href={href}
                              target="_blank"
                              rel="noopener noreferrer"
                              title={ev.externalLabel || ev.excerpt || label}
                              data-testid="bot-evidence-link"
                              className="inline-flex max-w-[260px] items-center gap-1 rounded-md border border-border bg-bg px-2 py-0.5 text-[11.5px] text-fg transition-colors hover:border-accent hover:text-accent"
                            >
                              <span className="shrink-0 font-mono text-[10.5px] text-muted">{ev.system}</span>
                              <span className="truncate font-medium">{ev.title}</span>
                              <ExternalLink className="size-3 shrink-0 text-faint" aria-hidden />
                            </a>
                          ) : (
                            <Link
                              prefetch={false}
                              href={href}
                              onClick={onNavigate}
                              title={ev.excerpt || label}
                              data-testid="bot-evidence-link"
                              className="inline-flex max-w-[260px] items-center gap-1 rounded-md border border-border bg-bg px-2 py-0.5 text-[11.5px] text-fg transition-colors hover:border-accent hover:text-accent"
                            >
                              <span className="shrink-0 font-mono text-[10.5px] text-muted">{ev.system}</span>
                              <span className="truncate font-medium">{ev.title}</span>
                              <ArrowUpRight className="size-3 shrink-0 text-faint" aria-hidden />
                            </Link>
                          )}
                          {isExternal && openHref && (
                            <Link
                              prefetch={false}
                              href={openHref}
                              onClick={onNavigate}
                              title={`Open ${ev.title} in Workbench`}
                              data-testid="bot-evidence-record-link"
                              className="inline-flex items-center rounded border border-border bg-bg px-1.5 py-0.5 text-[10.5px] text-muted hover:border-accent hover:text-accent"
                            >
                              Record
                            </Link>
                          )}
                        </span>
                      );
                    })}
                  </div>
                </div>
              )}

              {/* Live Assist Agent Job Status Tracker (Right Inside This Chat Turn!) */}
              {turnJobs.length > 0 && (
                <div className="space-y-1.5" data-testid="bot-turn-jobs">
                  <span className="inline-flex items-center gap-1 text-[11px] font-medium text-faint">
                    <Workflow className="size-3 shrink-0 text-accent" strokeWidth={2} aria-hidden />
                    Live Assist Agents ({turnJobs.length})
                  </span>
                  {turnJobs.map((job) => {
                    const active = !isAssistJobTerminal(job.stage);
                    const elapsed = formatElapsedSeconds(job.startedAtMs, job.finishedAtMs ?? nowMs);
                    const isReady = job.stage === "prepared" || job.stage === "completed";
                    return (
                      <div
                        key={job.id}
                        data-testid="bot-turn-job"
                        data-job-id={job.id}
                        data-job-stage={job.stage}
                        className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border bg-bg px-3 py-2 text-[12px]"
                      >
                        <div className="min-w-0 flex-1 space-y-0.5">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span
                              data-testid={`bot-job-stage-${job.id}`}
                              className={cn(
                                "inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[10.5px] font-semibold",
                                stageBadgeClass(job.stage),
                              )}
                            >
                              {active ? (
                                <Loader2 className="size-2.5 animate-spin" aria-hidden />
                              ) : job.stage === "failed" || job.stage === "stopped" ? (
                                <AlertCircle className="size-2.5" aria-hidden />
                              ) : (
                                <CheckCircle2 className="size-2.5" aria-hidden />
                              )}
                              <span>{stageLabel(job.stage)}</span>
                            </span>
                            {job.optionId && (
                              <span className="rounded border border-border bg-surface px-1.5 py-0.5 font-mono text-[10px] text-muted">
                                {job.optionId === "OTHER" ? "Custom" : `Option ${job.optionId}`}
                              </span>
                            )}
                            <span className="font-mono text-[11px] text-faint">{job.id}</span>
                            <span
                              data-testid={`bot-job-elapsed-${job.id}`}
                              className="inline-flex items-center gap-0.5 text-[11px] text-faint tabular-nums"
                            >
                              <Clock className="size-2.5" aria-hidden />
                              {elapsed}
                            </span>
                          </div>
                          <p className="truncate font-medium text-fg">{job.task}</p>
                          <p className="text-[11.5px] text-muted">
                            {job.summary || job.progress || job.message}
                          </p>
                        </div>
                        <Link
                          prefetch={false}
                          href={job.assistHref}
                          onClick={onNavigate}
                          data-testid={`bot-job-assist-link-${job.id}`}
                          className={cn(
                            "inline-flex h-7 shrink-0 items-center gap-1 rounded-md px-2.5 text-[11.5px] font-medium transition-opacity hover:opacity-90",
                            isReady
                              ? "bg-fg text-bg"
                              : "border border-border bg-surface text-fg hover:border-border-strong",
                          )}
                        >
                          <span>{isReady ? "Open Prepared Draft in Assist" : "Track in Assist"}</span>
                          <ArrowUpRight className="size-3 shrink-0" aria-hidden />
                        </Link>
                      </div>
                    );
                  })}
                </div>
              )}

              {/* Organic Outlook & Teams Instant Relay Bar (Zero Auto-Send!) */}
              {inlineRelayDraft && (
                <div
                  data-testid="bot-instant-relay"
                  className="space-y-2 rounded-lg border border-border bg-bg p-2.5"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-[11px] font-medium text-muted">
                      Instant Relay (opens draft for your review, never auto-sent)
                    </span>
                    <button
                      type="button"
                      onClick={() => setInlineDraftOpen((v) => !v)}
                      data-testid="bot-brief-edit-toggle"
                      className="inline-flex h-5 items-center gap-1 rounded border border-border bg-surface px-1.5 text-[10.5px] font-medium text-muted hover:text-fg cursor-pointer"
                    >
                      <Pencil className="size-2.5 shrink-0" aria-hidden />
                      {inlineDraftOpen ? "Hide editor" : "Edit draft inline"}
                    </button>
                  </div>

                  {inlineDraftOpen && (
                    <div className="space-y-2 border-t border-border pt-2" data-testid="bot-inline-draft-editor">
                      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                        <input
                          type="text"
                          value={inlineTo}
                          onChange={(e) => setInlineTo(e.target.value)}
                          placeholder="To email (optional, e.g. ops@company.com)"
                          aria-label="Inline relay recipient email"
                          data-testid="bot-inline-to"
                          className="h-7 rounded-md border border-border bg-surface px-2 text-[12px] text-fg outline-none focus:border-accent"
                        />
                        <input
                          type="text"
                          value={inlineSubject}
                          onChange={(e) => setInlineSubject(e.target.value)}
                          placeholder="Outlook draft subject"
                          aria-label="Inline relay subject"
                          data-testid="bot-inline-subject"
                          className="h-7 rounded-md border border-border bg-surface px-2 text-[12px] text-fg outline-none focus:border-accent"
                        />
                      </div>
                      <textarea
                        rows={4}
                        value={inlineBody}
                        onChange={(e) => setInlineBody(e.target.value)}
                        aria-label="Inline relay draft body"
                        data-testid="bot-inline-body"
                        className="w-full rounded-md border border-border bg-surface p-2 text-[12px] leading-4 text-fg outline-none focus:border-accent"
                      />
                    </div>
                  )}

                  <div className="flex flex-wrap items-center gap-1.5">
                    <a
                      href={inlineRelayDraft.outlookHref}
                      target="_blank"
                      rel="noopener noreferrer"
                      data-testid="bot-brief-outlook"
                      className="inline-flex h-7 items-center gap-1 rounded-md bg-fg px-2.5 text-[11.5px] font-medium text-bg hover:opacity-90"
                    >
                      <Mail className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                      <span>Open Draft in Outlook</span>
                      <ArrowUpRight className="size-3 shrink-0" aria-hidden />
                    </a>

                    <button
                      type="button"
                      onClick={() =>
                        void copyTextWithBadge(
                          inlineRelayDraft.teamsCardMarkdown,
                          "inline",
                          "teams",
                          "Teams card copied. Paste in Teams or click Teams Chat.",
                        )
                      }
                      data-testid="bot-brief-teams-copy"
                      className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-surface px-2.5 text-[11.5px] font-medium text-fg hover:border-border-strong hover:bg-hover cursor-pointer"
                    >
                      {inlineCopied === "teams" ? (
                        <>
                          <Check className="size-3 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
                          <span>Copied for Teams</span>
                        </>
                      ) : (
                        <>
                          <MessageSquare className="size-3 shrink-0 text-muted" strokeWidth={2} aria-hidden />
                          <span>Relay to Teams</span>
                        </>
                      )}
                    </button>

                    <a
                      href={inlineRelayDraft.teamsHref}
                      target="_blank"
                      rel="noopener noreferrer"
                      data-testid="bot-brief-teams-link"
                      title="Open prefilled Microsoft Teams chat compose box"
                      className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-surface px-2 text-[11.5px] font-medium text-muted hover:border-border-strong hover:text-fg"
                    >
                      <span>Teams Chat</span>
                      <ExternalLink className="size-3 shrink-0" aria-hidden />
                    </a>

                    <button
                      type="button"
                      onClick={() =>
                        void copyTextWithBadge(
                          inlineRelayDraft.body,
                          "inline",
                          "brief",
                          "Brief copied to clipboard.",
                        )
                      }
                      data-testid="bot-brief-copy"
                      className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-surface px-2 text-[11.5px] font-medium text-muted hover:border-border-strong hover:text-fg cursor-pointer"
                    >
                      {inlineCopied === "brief" ? (
                        <>
                          <Check className="size-3 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
                          <span>Copied</span>
                        </>
                      ) : (
                        <>
                          <Copy className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                          <span>Copy Brief</span>
                        </>
                      )}
                    </button>

                    <button
                      type="button"
                      disabled={leasing}
                      onClick={() =>
                        void launchAgentJob(
                          `${inlineRelayDraft.subject}: ${inlineRelayDraft.body}`,
                          {
                            optionId: selectedOption ?? brief.recommendedId,
                            attachToTurn: true,
                          },
                        )
                      }
                      data-testid="bot-brief-launch"
                      className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-surface px-2 text-[11.5px] font-medium text-accent hover:border-accent cursor-pointer disabled:opacity-45"
                    >
                      <Workflow className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                      <span>Launch Agent</span>
                    </button>
                  </div>
                </div>
              )}

              {/* Snappy 1-Click Follow-Up Chips */}
              {followUpSuggestions.length > 0 && (
                <div
                  data-testid="bot-followup-chips"
                  role="group"
                  aria-label="Follow-up questions"
                  className="flex flex-wrap items-center gap-1.5 pt-0.5"
                >
                  <span className="text-[11px] font-medium text-faint">Follow up:</span>
                  {followUpSuggestions.map((followUp, idx) => (
                    <button
                      key={followUp}
                      type="button"
                      data-testid={`bot-followup-chip-${idx}`}
                      onClick={() => {
                        setInput("");
                        void executeDecide(followUp);
                      }}
                      className="inline-flex h-6 items-center rounded-md border border-border bg-bg px-2 text-[11px] font-medium text-muted hover:border-accent hover:text-fg cursor-pointer"
                    >
                      {followUp}
                    </button>
                  ))}
                </div>
              )}

              {/* Handoff Bar + Collapsible Trace / Sources Checked Drawer */}
              <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border pt-2">
                <button
                  type="button"
                  aria-expanded={traceOpen}
                  onClick={() => setTraceOpen((v) => !v)}
                  data-testid="bot-trace-toggle"
                  className="inline-flex items-center gap-1 text-[11.5px] font-medium text-muted hover:text-fg cursor-pointer"
                >
                  <ChevronDown
                    className={cn("size-3.5 transition-transform", traceOpen && "rotate-180")}
                    strokeWidth={2}
                    aria-hidden
                  />
                  <span>
                    Trace / Sources checked ({brief.sourcesChecked.length || brief.evidence.length})
                  </span>
                </button>

                <div className="flex flex-wrap items-center gap-1.5">
                  <button
                    type="button"
                    onClick={handoffBriefToRelay}
                    data-testid="bot-handoff-relay"
                    className="inline-flex h-6 items-center gap-1 rounded-md border border-border bg-bg px-2 text-[11.5px] font-medium text-fg hover:border-border-strong hover:bg-hover cursor-pointer"
                  >
                    <Send className="size-3 shrink-0 text-muted" strokeWidth={2} aria-hidden />
                    Open in Relay
                  </button>
                  <Link
                    prefetch={false}
                    href={`/ask?q=${encodeURIComponent(lastQuestion || brief.verdict)}`}
                    onClick={onNavigate}
                    className="inline-flex h-6 items-center gap-1 rounded-md border border-border bg-bg px-2 text-[11.5px] font-medium text-accent hover:border-border-strong hover:bg-hover"
                  >
                    <span>Open in Ask</span>
                    <ArrowUpRight className="size-3 shrink-0" aria-hidden />
                  </Link>
                </div>
              </div>

              {traceOpen && (
                <div
                  data-testid="bot-trace-body"
                  className="space-y-1.5 rounded-lg border border-border bg-bg p-2.5 text-[11.5px] text-muted"
                >
                  <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                    <span>Outcome: <strong className="font-medium text-fg">{brief.outcome}</strong></span>
                    {brief.latencyMs !== null && (
                      <span className="tabular-nums">Latency: {brief.latencyMs}ms</span>
                    )}
                  </div>
                  {liveSteps.length > 0 && (
                    <div className="flex flex-wrap items-center gap-1 pt-0.5">
                      {liveSteps.map((step) => (
                        <span
                          key={step.id}
                          className="inline-flex items-center gap-1 rounded-md border border-border bg-surface px-1.5 py-0.5 text-[10.5px] text-muted"
                        >
                          <Check className="size-2.5 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
                          <span>{step.label}</span>
                        </span>
                      ))}
                    </div>
                  )}
                  {brief.sourcesChecked.length > 0 ? (
                    <ul className="list-disc space-y-0.5 pl-4">
                      {brief.sourcesChecked.map((src, i) => (
                        <li key={i}>{src}</li>
                      ))}
                    </ul>
                  ) : (
                    <p>No additional table trace metadata returned for this response.</p>
                  )}
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {/* ================= MODE 2: LAUNCH AGENT (REAL ASSIST JOB + LIVE POLLING) ================= */}
      {mode === "lease" && (
        <div className="space-y-3" data-testid="bot-lease-pane">
          <div className="space-y-1.5">
            <p className="text-[12px] text-muted">
              Launch an Assist agent directly from chat. Track live status here and review prepared drafts before anything is sent or written.
            </p>
            <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2" role="group" aria-label="Agent task presets">
              {LEASE_AGENT_PRESETS.map((preset) => (
                <button
                  key={preset.id}
                  type="button"
                  disabled={leasing}
                  onClick={() => void launchAgentJob(preset.task)}
                  data-testid={`bot-lease-preset-${preset.id}`}
                  className="flex flex-col items-start gap-0.5 rounded-lg border border-border bg-surface px-3 py-2 text-left transition-colors hover:border-border-strong hover:bg-hover disabled:opacity-50 cursor-pointer"
                >
                  <span className="flex w-full items-center justify-between gap-2 text-[12px] font-medium text-fg">
                    <span>{preset.label}</span>
                    <span className="text-[10.5px] font-normal text-faint">{preset.category}</span>
                  </span>
                  <span className="line-clamp-2 text-[11.5px] text-muted">{preset.task}</span>
                </button>
              ))}
            </div>
          </div>

          {trackedJobs.length > 0 && (
            <div className="space-y-1.5" data-testid="bot-lease-list">
              <span className="text-[11px] font-medium text-faint">Launched Assist agents</span>
              {trackedJobs.map((job) => {
                const active = !isAssistJobTerminal(job.stage);
                const elapsed = formatElapsedSeconds(job.startedAtMs, job.finishedAtMs ?? nowMs);
                const isReady = job.stage === "prepared" || job.stage === "completed";
                return (
                  <div
                    key={job.id}
                    data-testid="bot-lease-result"
                    data-job-stage={job.stage}
                    className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border bg-bg px-3 py-2 text-[12px]"
                  >
                    <div className="min-w-0 flex-1 space-y-0.5">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span
                          className={cn(
                            "inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[10.5px] font-medium",
                            stageBadgeClass(job.stage),
                          )}
                        >
                          {active ? (
                            <Loader2 className="size-2.5 animate-spin" aria-hidden />
                          ) : (
                            <CheckCircle2 className="size-2.5" aria-hidden />
                          )}
                          <span>{stageLabel(job.stage)}</span>
                        </span>
                        <span className="font-mono text-[11px] text-faint">{job.id}</span>
                        <span className="text-[11px] text-faint tabular-nums">{elapsed}</span>
                        <span className="text-[11px] text-faint">{job.at}</span>
                      </div>
                      <p className="truncate font-medium text-fg">{job.task}</p>
                      <p className="text-[11.5px] text-muted">{job.summary || job.progress || job.message}</p>
                    </div>
                    <Link
                      prefetch={false}
                      href={job.assistHref}
                      onClick={onNavigate}
                      data-testid="bot-lease-assist-link"
                      className="inline-flex h-7 shrink-0 items-center gap-1 rounded-md bg-fg px-2.5 text-[11.5px] font-medium text-bg hover:opacity-90"
                    >
                      <span>{isReady ? "Open Prepared Draft in Assist" : "Track in Assist"}</span>
                      <ArrowUpRight className="size-3 shrink-0" aria-hidden />
                    </Link>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}

      {/* ================= MODE 3: RELAY (OUTLOOK WEB DEEPLINK / TEAMS CARD, ZERO AUTO-SEND) ================= */}
      {mode === "relay" && (
        <div className="space-y-3" data-testid="bot-relay-pane">
          {/* Channel + Recipient Controls */}
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div
              role="radiogroup"
              aria-label="Relay channel"
              className="inline-flex items-center gap-0.5 rounded-lg border border-border bg-surface p-0.5"
            >
              <button
                type="button"
                role="radio"
                aria-checked={relayChannel === "outlook"}
                onClick={() => setRelayChannel("outlook")}
                data-testid="bot-relay-channel-outlook"
                className={cn(
                  "inline-flex h-6 items-center gap-1 rounded-md px-2 text-[11.5px] font-medium cursor-pointer",
                  relayChannel === "outlook" ? "bg-fg text-bg" : "text-muted hover:text-fg",
                )}
              >
                <Mail className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                Outlook
              </button>
              <button
                type="button"
                role="radio"
                aria-checked={relayChannel === "teams"}
                onClick={() => setRelayChannel("teams")}
                data-testid="bot-relay-channel-teams"
                className={cn(
                  "inline-flex h-6 items-center gap-1 rounded-md px-2 text-[11.5px] font-medium cursor-pointer",
                  relayChannel === "teams" ? "bg-fg text-bg" : "text-muted hover:text-fg",
                )}
              >
                <MessageSquare className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                Teams
              </button>
            </div>

            {quickTeammates.length > 0 ? (
              <div className="flex flex-wrap items-center gap-1" role="group" aria-label="Quick teammate recipients">
                {quickTeammates.map((tm, idx) => {
                  const active =
                    selectedTeammate?.email === tm.email && Boolean(tm.email);
                  return (
                    <button
                      key={tm.id}
                      type="button"
                      data-testid={`bot-relay-quick-teammate-${idx}`}
                      onClick={() => selectRelayTeammate(tm)}
                      title={`${tm.name} <${tm.email}>`}
                      className={cn(
                        "inline-flex h-6 items-center gap-1.5 rounded-md border px-2 text-[11px] font-medium cursor-pointer",
                        active
                          ? "border-accent bg-accent-soft text-accent"
                          : "border-border bg-bg text-muted hover:border-border-strong hover:text-fg",
                      )}
                    >
                      <span className="inline-flex size-4 shrink-0 items-center justify-center rounded-full bg-surface text-[9.5px] font-semibold text-fg">
                        {teammateInitials(tm.name)}
                      </span>
                      <span className="max-w-[110px] truncate">{tm.name}</span>
                    </button>
                  );
                })}
              </div>
            ) : (
              <span className="inline-flex items-center gap-1 text-[11px] text-faint">
                <Users className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                <span>
                  {teammatesLoading ? "Loading teammates..." : "Type any email address for Outlook & Teams"}
                </span>
              </span>
            )}
          </div>

          {/* Recipient (Searchable Teammate Picker + Manual Email) & Subject Row */}
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
            <div ref={teammatePickerRef} className="relative space-y-1 text-[11.5px]">
              <div className="flex items-center justify-between gap-2">
                <label htmlFor="bot-relay-recipient-input" className="text-muted">
                  To (teammate or email)
                </label>
                {teammates.length > 0 && (
                  <button
                    type="button"
                    data-testid="bot-relay-picker-toggle"
                    onClick={() => {
                      setTeammateMenuOpen((o) => !o);
                      setTeammateHighlightIdx(0);
                    }}
                    className="inline-flex items-center gap-1 text-[10.5px] font-medium text-accent hover:underline cursor-pointer"
                  >
                    <Users className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                    <span>{teammateMenuOpen ? "Hide directory" : `Directory (${teammates.length})`}</span>
                  </button>
                )}
              </div>

              <div className="flex min-h-8 w-full flex-wrap items-center gap-1.5 rounded-md border border-border bg-bg px-2 py-1 focus-within:border-accent">
                {selectedTeammate && (
                  <span
                    data-testid="bot-relay-recipient-pill"
                    className="inline-flex max-w-full items-center gap-1.5 rounded-md border border-accent/40 bg-accent-soft px-2 py-0.5 text-[11.5px] text-fg"
                  >
                    <span className="inline-flex size-4 shrink-0 items-center justify-center rounded-full bg-surface text-[9.5px] font-semibold text-fg">
                      {teammateInitials(selectedTeammate.name)}
                    </span>
                    <span className="truncate font-medium">{selectedTeammate.name}</span>
                    {selectedTeammate.email && (
                      <span className="truncate font-mono text-[10.5px] text-muted">
                        {selectedTeammate.email}
                      </span>
                    )}
                    <button
                      type="button"
                      onClick={clearRelayTeammate}
                      aria-label={`Remove ${selectedTeammate.name}`}
                      data-testid="bot-relay-recipient-clear"
                      className="inline-flex size-4 shrink-0 items-center justify-center rounded text-muted hover:text-fg cursor-pointer"
                    >
                      <X className="size-3" strokeWidth={2.2} aria-hidden />
                    </button>
                  </span>
                )}
                <div className="flex min-w-[140px] flex-1 items-center gap-1.5">
                  <Search className="size-3 shrink-0 text-faint" strokeWidth={2} aria-hidden />
                  <input
                    id="bot-relay-recipient-input"
                    type="text"
                    role="combobox"
                    aria-expanded={teammateMenuOpen && filteredTeammates.length > 0}
                    aria-controls="bot-relay-teammate-listbox"
                    aria-autocomplete="list"
                    value={selectedTeammate ? teammateQuery : teammateQuery || relayEmail || relayRecipient}
                    onFocus={() => {
                      if (teammates.length > 0) setTeammateMenuOpen(true);
                    }}
                    onChange={(e) => {
                      const val = e.target.value;
                      if (selectedTeammate) {
                        setSelectedTeammate(null);
                      }
                      setTeammateQuery(val);
                      setTeammateHighlightIdx(0);
                      if (teammates.length > 0) setTeammateMenuOpen(true);
                      if (val.includes("@")) {
                        setRelayEmail(val.trim());
                        setRelayRecipient(val.trim());
                      } else {
                        setRelayEmail("");
                        setRelayRecipient(val);
                      }
                    }}
                    onKeyDown={(e) => {
                      if (e.key === "ArrowDown") {
                        if (!teammateMenuOpen && teammates.length > 0) {
                          e.preventDefault();
                          setTeammateMenuOpen(true);
                          setTeammateHighlightIdx(0);
                          return;
                        }
                        if (filteredTeammates.length > 0) {
                          e.preventDefault();
                          setTeammateHighlightIdx((i) => (i + 1) % filteredTeammates.length);
                        }
                      } else if (e.key === "ArrowUp") {
                        if (teammateMenuOpen && filteredTeammates.length > 0) {
                          e.preventDefault();
                          setTeammateHighlightIdx(
                            (i) => (i - 1 + filteredTeammates.length) % filteredTeammates.length,
                          );
                        }
                      } else if (e.key === "Enter" && teammateMenuOpen && filteredTeammates.length > 0) {
                        e.preventDefault();
                        const pick = filteredTeammates[teammateHighlightIdx] ?? filteredTeammates[0];
                        if (pick) selectRelayTeammate(pick);
                      } else if (e.key === "Escape" && teammateMenuOpen) {
                        e.preventDefault();
                        setTeammateMenuOpen(false);
                      }
                    }}
                    placeholder={
                      selectedTeammate
                        ? "Switch teammate or type email..."
                        : teammates.length > 0
                          ? "Search teammate or type email..."
                          : "teammate@company.com"
                    }
                    data-testid="bot-relay-recipient"
                    className="h-6 min-w-0 flex-1 bg-transparent text-[12.5px] text-fg outline-none placeholder:text-faint"
                  />
                </div>
              </div>

              {teammateMenuOpen && teammates.length > 0 && (
                <div
                  id="bot-relay-teammate-listbox"
                  role="listbox"
                  aria-label="Teammates"
                  data-testid="bot-relay-teammate-menu"
                  className="absolute left-0 right-0 top-[calc(100%+4px)] z-40 max-h-56 overflow-y-auto rounded-lg border border-border-strong bg-surface p-1 shadow-lg"
                >
                  {filteredTeammates.length > 0 ? (
                    filteredTeammates.slice(0, 12).map((tm, idx) => {
                      const highlighted = idx === teammateHighlightIdx;
                      const isSelected =
                        selectedTeammate?.id === tm.id ||
                        (Boolean(tm.email) && relayEmail.toLowerCase() === tm.email.toLowerCase());
                      const meta = [tm.role, tm.department].filter(Boolean).join(" · ");
                      return (
                        <button
                          key={tm.id}
                          type="button"
                          role="option"
                          aria-selected={isSelected}
                          data-testid={`bot-relay-teammate-option-${idx}`}
                          onMouseEnter={() => setTeammateHighlightIdx(idx)}
                          onMouseDown={(e) => {
                            e.preventDefault();
                            selectRelayTeammate(tm);
                          }}
                          className={cn(
                            "flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left transition-colors cursor-pointer",
                            highlighted ? "bg-hover" : "bg-surface hover:bg-hover",
                          )}
                        >
                          <span className="inline-flex size-6 shrink-0 items-center justify-center rounded-full border border-border bg-bg text-[10.5px] font-semibold text-fg">
                            {teammateInitials(tm.name)}
                          </span>
                          <span className="min-w-0 flex-1">
                            <span className="flex items-center gap-1.5">
                              <span className="truncate text-[12px] font-medium text-fg">{tm.name}</span>
                              {meta && (
                                <span className="truncate text-[10.5px] text-faint">{meta}</span>
                              )}
                            </span>
                            {tm.email ? (
                              <span className="block truncate font-mono text-[11px] text-muted">
                                {tm.email}
                              </span>
                            ) : (
                              <span className="block truncate text-[10.5px] text-faint">
                                No email on file; type email manually
                              </span>
                            )}
                          </span>
                          {isSelected && (
                            <Check className="size-3.5 shrink-0 text-accent" strokeWidth={2.2} aria-hidden />
                          )}
                        </button>
                      );
                    })
                  ) : (
                    <div className="px-2.5 py-2 text-[11.5px] text-muted">
                      No matching teammate. Keep typing any email address to use it directly.
                    </div>
                  )}
                </div>
              )}
            </div>

            <label className="space-y-1 text-[11.5px]">
              <span className="text-muted">Subject (Outlook)</span>
              <input
                type="text"
                value={relaySubject}
                onChange={(e) => setRelaySubject(e.target.value)}
                placeholder="Quick update"
                data-testid="bot-relay-subject"
                className="h-8 w-full rounded-md border border-border bg-bg px-2.5 text-[12.5px] text-fg outline-none focus:border-accent"
              />
            </label>
          </div>

          {/* Editable Draft Preview */}
          <div className="space-y-2 rounded-lg border border-border bg-surface p-3" data-testid="bot-relay-preview">
            <div className="flex items-center justify-between gap-2 text-[11.5px]">
              <span className="font-medium text-fg">Editable relay draft</span>
              <span className="text-faint">Draft preview only; never auto-sent</span>
            </div>
            <input
              type="text"
              value={relayLine1}
              onChange={(e) => setRelayLine1(e.target.value)}
              placeholder="Line 1: Current status, numbers, and currency"
              aria-label="Relay line 1"
              data-testid="bot-relay-line-1"
              className="h-8 w-full rounded-md border border-border bg-bg px-2.5 text-[12.5px] text-fg outline-none focus:border-accent"
            />
            <input
              type="text"
              value={relayLine2}
              onChange={(e) => setRelayLine2(e.target.value)}
              placeholder="Line 2: Exact ask or next step"
              aria-label="Relay line 2"
              data-testid="bot-relay-line-2"
              className="h-8 w-full rounded-md border border-border bg-bg px-2.5 text-[12.5px] text-fg outline-none focus:border-accent"
            />
            {relaySources.length > 0 && (
              <div className="flex flex-wrap items-center gap-1 pt-0.5 text-[11px] text-muted">
                <span className="text-faint">Attached source links:</span>
                {relaySources.map((s) => {
                  const href = safeHref(s.url);
                  if (!href) {
                    return (
                      <span
                        key={`${s.label}-${s.url}`}
                        className="inline-flex items-center gap-1 rounded border border-border bg-bg px-1.5 py-0.5 text-muted"
                      >
                        <span>{s.label}</span>
                      </span>
                    );
                  }
                  return (
                    <a
                      key={s.url}
                      href={href}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex items-center gap-1 rounded border border-border bg-bg px-1.5 py-0.5 text-fg hover:border-accent hover:text-accent"
                    >
                      <span>{s.label}</span>
                      <ExternalLink className="size-2.5" aria-hidden />
                    </a>
                  );
                })}
              </div>
            )}

            {/* Confirmation-Gated Handoff Actions */}
            <div className="flex flex-wrap items-center gap-1.5 pt-1">
              <a
                href={activeRelayDraft.outlookHref}
                target="_blank"
                rel="noopener noreferrer"
                data-testid="bot-relay-outlook"
                className="inline-flex h-7 items-center gap-1 rounded-md bg-fg px-2.5 text-[11.5px] font-medium text-bg hover:opacity-90"
              >
                <Mail className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                <span>Open Draft in Outlook</span>
                <ArrowUpRight className="size-3 shrink-0" aria-hidden />
              </a>

              <button
                type="button"
                onClick={() =>
                  void copyTextWithBadge(
                    activeRelayDraft.teamsCardMarkdown,
                    "relay",
                    "teams",
                    "Teams card copied to clipboard.",
                  )
                }
                data-testid="bot-relay-teams-copy"
                className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-bg px-2.5 text-[11.5px] font-medium text-fg hover:border-border-strong hover:bg-hover cursor-pointer"
              >
                {relayCopied === "teams" ? (
                  <>
                    <Check className="size-3 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
                    <span>Copied for Teams</span>
                  </>
                ) : (
                  <>
                    <MessageSquare className="size-3 shrink-0 text-muted" strokeWidth={2} aria-hidden />
                    <span>Relay to Teams</span>
                  </>
                )}
              </button>

              <a
                href={activeRelayDraft.teamsHref}
                target="_blank"
                rel="noopener noreferrer"
                data-testid="bot-relay-teams"
                className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-bg px-2.5 text-[11.5px] font-medium text-fg hover:border-border-strong hover:bg-hover"
              >
                <span>Open Teams</span>
                <ExternalLink className="size-3 shrink-0 text-faint" aria-hidden />
              </a>

              <button
                type="button"
                onClick={() =>
                  void copyTextWithBadge(
                    activeRelayDraft.body,
                    "relay",
                    "brief",
                    "Brief copied to clipboard.",
                  )
                }
                data-testid="bot-relay-copy"
                className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-bg px-2.5 text-[11.5px] font-medium text-fg hover:border-border-strong hover:bg-hover cursor-pointer"
              >
                {relayCopied === "brief" ? (
                  <>
                    <Check className="size-3 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
                    <span>Copied</span>
                  </>
                ) : (
                  <>
                    <Copy className="size-3 shrink-0 text-muted" strokeWidth={2} aria-hidden />
                    <span>Copy Brief</span>
                  </>
                )}
              </button>

              <button
                type="button"
                onClick={() => void saveRelayToAssist()}
                data-testid="bot-relay-assist"
                className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-bg px-2.5 text-[11.5px] font-medium text-muted hover:border-border-strong hover:bg-hover hover:text-fg cursor-pointer"
              >
                <Workflow className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                <span>Save Assist draft</span>
              </button>

              <button
                type="button"
                disabled={currencyAuditLoading}
                onClick={() => void includeCurrencyAuditInRelay()}
                data-testid="bot-relay-currency-audit"
                title="Pull live YTD USD, CAD, and Functional CAD totals into this draft"
                className={cn(
                  "inline-flex h-7 items-center gap-1 rounded-md border px-2.5 text-[11.5px] font-medium cursor-pointer disabled:opacity-50",
                  currencyAuditIncluded
                    ? "border-accent bg-accent-soft text-accent"
                    : "border-border bg-bg text-muted hover:border-border-strong hover:bg-hover hover:text-fg",
                )}
              >
                {currencyAuditLoading ? (
                  <Loader2 className="size-3 shrink-0 animate-spin" aria-hidden />
                ) : (
                  <DollarSign className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                )}
                <span>{currencyAuditIncluded ? "Currency Audit Added" : "Include Currency Audit"}</span>
              </button>
            </div>
            {relaySavedMsg && (
              <p role="status" data-testid="bot-relay-saved" className="text-[11.5px] text-ok">
                {relaySavedMsg}
              </p>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
