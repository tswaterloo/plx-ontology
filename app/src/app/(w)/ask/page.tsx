"use client";

import dynamic from "next/dynamic";
import { stripFocusPrefix } from "@/components/answer-format";
import { ArrowUp, Clock, MessagesSquare, PanelLeftOpen, PanelRightClose, PanelRightOpen, SquarePen, X } from "@/lib/icons";
import { useRouter, useSearchParams } from "next/navigation";
import { memo, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AskBox, type Pin as AskPin } from "@/components/ask-box";
import type { AskDrawerFile } from "@/components/ask-chats";
import { type AskOptionalityState } from "@/components/ask-command-bar";
import { ASK_SPACES, AskStart, spaceById, type AskSpaceId } from "@/components/ask-start";
import {
  ALL_MCP_SOURCE_IDS,
  DEPARTMENT_SKILLS,
  DISPLAY_FORMATS,
  expandCommandPrompt,
  normalizeAskMode,
  parseSlashInput,
  resolveAskExecution,
  type AskDisplayFormatId,
  type AskModeId,
  type AskSkillSpec,
  type McpSourceId,
} from "@/lib/ask-commands";
import { isAttachmentOnlyFallback, type Attachment } from "@/lib/attachments";
import { AttachmentTiles, fromAttachments } from "@/components/attachment-tiles";
import {
  askPortKindLabel,
  clearAskPort,
  consumeAskPort,
  formatPortedContextForAsk,
  readAskPort,
  stripPortedContextPrefix,
  type AskPortPayload,
} from "@/lib/ask-port";
import { artifactsFromAnswer, isSimple, knownAnswerRecords, type CanvasArtifact } from "@/components/ask-answer-helpers";

const loadAnswerCard = () => import("@/components/answer-card");
const AnswerCard = dynamic(() => loadAnswerCard().then((m) => m.AnswerCard));
const AskSidePanelContent = dynamic(() => import("@/components/ask-side-panel").then((m) => m.AskSidePanelContent));
const AskNote = dynamic(() => import("@/components/ask-note").then((m) => m.AskNote));
const ClarifyPart = dynamic(() => import("@/components/clarify-part").then((m) => m.ClarifyPart));
const AskPersonCard = dynamic(() => import("@/components/ask-person-card").then((m) => m.AskPersonCard));
const AskPortCard = dynamic(() => import("@/components/ask-port-card").then((m) => m.AskPortCard));
const AskChatList = dynamic(() => import("@/components/ask-chats").then((m) => m.AskChatList), {
  loading: () => <div className="h-full w-full p-3" data-testid="ask-chats-skeleton" />,
});
import { PageIntro } from "@/components/ui/page-intro";
import { ErrorNotice } from "@/components/ui/notice";
import { SafeBoundary } from "@/components/ui/safe-boundary";
import { Sheet } from "@/components/ui/sheet";
import { SidebarPinButton } from "@/components/ui/sidebar-pin-button";
import { Toolbar, ToolbarButton } from "@/components/ui/toolbar";
import { cn } from "@/lib/cn";
import { useShortcut } from "@/lib/platform";
import { takePending } from "@/lib/pending";
import { askUrlKey, conversationOf, lastActiveAskId, useThread, type AskRunExtra } from "@/lib/thread";
import { askOptionality, getWorkThread } from "@/lib/api";
import { FINAL_ERRORS, plainError } from "@/lib/errors";
import type { Pick as AnswerPick, Turn } from "@/components/answer-card";
import type { ClarifyReply } from "@/components/clarify-part";
import type { InstructAsk } from "@/components/instruction-part";
import type { RunSpaceOptions } from "@/lib/thread";
import type { Answer, AskChat } from "@/lib/types";

/** One column for the whole thread: the question, the answer's prose, its tables, the sources
 * panel and the follow-up box all share this frame's left edge and width (12-05 owner: a centred
 * column whose parts each had their own width looked off-centre). Full-rail cards keep their
 * wider frame with the rail inside it. */
const READING_FRAME = "ask-frame ask-column mx-auto w-full max-w-[848px] px-4 sm:px-6";
const FULL_FRAME = "ask-column mx-auto w-full max-w-[1048px] px-4 sm:px-8";
const FULL_COLUMN = "xl:pr-[296px]";

const FORMAT_ID_SET = new Set<string>(DISPLAY_FORMATS.map((f) => f.id));
const SOURCE_ID_SET = new Set<string>(ALL_MCP_SOURCE_IDS);

function parseOptionalityParams(params: { get(k: string): string | null }): AskOptionalityState {
  const modeRaw = params.get("mode")?.trim() ?? "";
  const formatRaw = params.get("format")?.trim() ?? "";
  const sourcesRaw = params.get("sources")?.trim() ?? "";
  const skillRaw = params.get("skill")?.trim() ?? "";
  const mode: AskModeId = normalizeAskMode(modeRaw);
  const format = (FORMAT_ID_SET.has(formatRaw) ? formatRaw : "brief") as AskDisplayFormatId;
  const parsedSources = sourcesRaw
    ? sourcesRaw
        .split(",")
        .map((s) => s.trim())
        .filter((s): s is McpSourceId => SOURCE_ID_SET.has(s))
    : [];
  return {
    mode,
    format,
    sources: parsedSources.length > 0 ? parsedSources : [...ALL_MCP_SOURCE_IDS],
    skillId: skillRaw || null,
  };
}

interface MemoTurnAnswerProps {
  turn: Turn;
  busy: boolean;
  onRetry: (t: Turn) => void;
  onRun: (
    question: string,
    objectId?: string,
    source?: string,
    files?: Attachment[],
    extra?: AskRunExtra,
    spaceOpts?: RunSpaceOptions,
  ) => Promise<void> | void;
  onFollowUp: (next: string, from: Turn) => Promise<void> | void;
  onDeeper: (t: Turn) => Promise<void> | void;
  spaceOpts?: RunSpaceOptions;
  onOpenArtifact: (artifact: CanvasArtifact) => void;
  activeArtifactId: string | null;
  noteRecord?: string;
  hideClarify: boolean;
  priorEvidence?: NonNullable<Turn["answer"]>["evidence"];
  priorRecords?: ReadonlySet<string>;
}

const MemoTurnAnswer = memo(
  function MemoTurnAnswer({
    turn,
    busy,
    onRetry,
    onRun,
    onFollowUp,
    onDeeper,
    spaceOpts,
    onOpenArtifact,
    activeArtifactId,
    noteRecord,
    hideClarify,
    priorEvidence,
    priorRecords,
  }: MemoTurnAnswerProps) {
    const handleRetry = useCallback(() => onRetry(turn), [onRetry, turn]);
    const handlePick = useCallback(
      (c: AnswerPick) => onRun(`I mean ${c.label}`, c.object_id, undefined, [], {}, spaceOpts),
      [onRun, spaceOpts],
    );
    const handleAsk = useCallback((next: string) => onFollowUp(next, turn), [onFollowUp, turn]);
    const handleInstruct = useCallback(
      (next: string, extra: InstructAsk) =>
        onRun(
          next,
          extra.object_id ?? undefined,
          extra.source ?? undefined,
          [],
          { context: extra.context, mode: extra.mode, instruction: extra.instruction },
          spaceOpts,
        ),
      [onRun, spaceOpts],
    );
    const handleClarify = useCallback(
      (words: string, reply: ClarifyReply) => onRun(words, undefined, undefined, [], { clarified: reply }, spaceOpts),
      [onRun, spaceOpts],
    );
    const handleDeeper = useCallback(() => onDeeper(turn), [onDeeper, turn]);

    return (
      <AnswerCard
        turn={turn}
        onRetry={handleRetry}
        onPick={busy ? undefined : handlePick}
        onAsk={busy ? undefined : handleAsk}
        onInstruct={busy ? undefined : handleInstruct}
        onClarify={busy ? undefined : handleClarify}
        onDeeper={busy ? undefined : handleDeeper}
        onOpenArtifact={onOpenArtifact}
        activeArtifactId={activeArtifactId}
        noteRecord={noteRecord}
        showNote
        hideClarify={hideClarify}
        priorEvidence={priorEvidence}
        priorRecords={priorRecords}
      />
    );
  },
  (prev, next) =>
    prev.turn === next.turn &&
    prev.busy === next.busy &&
    prev.activeArtifactId === next.activeArtifactId &&
    prev.noteRecord === next.noteRecord &&
    prev.hideClarify === next.hideClarify &&
    prev.priorEvidence === next.priorEvidence &&
    prev.priorRecords === next.priorRecords &&
    prev.spaceOpts?.promptPrefix === next.spaceOpts?.promptPrefix &&
    prev.spaceOpts?.focus === next.spaceOpts?.focus &&
    prev.spaceOpts?.spaceLabel === next.spaceOpts?.spaceLabel,
);

function normalizeCatalogSkills(raw: unknown): AskSkillSpec[] {
  if (!Array.isArray(raw) || raw.length === 0) return [...DEPARTMENT_SKILLS];
  const validDept = new Set<string>(["purchasing", "sales", "quality", "operations", "finance", "executive"]);
  const out: AskSkillSpec[] = [];
  for (const item of raw) {
    if (!item || typeof item !== "object") continue;
    const row = item as Record<string, unknown>;
    const id = typeof row.id === "string" ? row.id.trim() : "";
    const title = typeof row.title === "string" ? row.title : typeof row.label === "string" ? row.label : id;
    const rawCmd = typeof row.command === "string" ? row.command.trim() : "";
    const command: `/${string}` = rawCmd.startsWith("/") ? (rawCmd as `/${string}`) : "/playbook";
    const department = typeof row.department === "string" && validDept.has(row.department)
      ? (row.department as AskSkillSpec["department"])
      : "operations";
    const mode: AskModeId = typeof row.mode === "string" ? normalizeAskMode(row.mode) : "auto";
    const defaultFormat =
      typeof row.default_format === "string" && FORMAT_ID_SET.has(row.default_format)
        ? (row.default_format as AskDisplayFormatId)
        : typeof row.defaultFormat === "string" && FORMAT_ID_SET.has(row.defaultFormat)
          ? (row.defaultFormat as AskDisplayFormatId)
          : "brief";
    const rawSources = Array.isArray(row.recommended_sources)
      ? row.recommended_sources
      : Array.isArray(row.sources)
        ? row.sources
        : [];
    const sources = rawSources.filter((s): s is McpSourceId => typeof s === "string" && SOURCE_ID_SET.has(s));
    const description = typeof row.description === "string" ? row.description : "";
    const prompt =
      typeof row.prompt_prefix === "string"
        ? row.prompt_prefix
        : typeof row.prompt === "string"
          ? row.prompt
          : title;
    const kindRaw = typeof row.kind === "string" ? row.kind : "";
    const kind: AskSkillSpec["kind"] =
      kindRaw === "case_playbook" || kindRaw === "alert_playbook" ? kindRaw : "department_skill";
    const readOnly = typeof row.read_only === "boolean" ? row.read_only : typeof row.readOnly === "boolean" ? row.readOnly : true;
    const requiresFinance = typeof row.requires_finance === "boolean" ? row.requires_finance : typeof row.requiresFinance === "boolean" ? row.requiresFinance : undefined;
    if (!id || !prompt) continue;
    out.push({
      id,
      department,
      title,
      command,
      mode,
      defaultFormat,
      sources: sources.length > 0 ? sources : [...ALL_MCP_SOURCE_IDS],
      description,
      prompt,
      kind,
      readOnly,
      ...(requiresFinance !== undefined ? { requiresFinance } : {}),
    });
  }
  return out.length > 0 ? out : [...DEPARTMENT_SKILLS];
}

function resolveAskSubmission(
  rawQuestion: string,
  state: AskOptionalityState,
  skills: readonly AskSkillSpec[],
  forceDeep = false,
): {
  wireQuestion: string;
  displayQuestion: string;
  extra: AskRunExtra;
} {
  const resolved = resolveAskExecution(rawQuestion, state, skills);
  const parsed = parseSlashInput(rawQuestion);
  const activeSkill = resolved.skillId ? skills.find((s) => s.id === resolved.skillId) ?? null : null;
  const cmd = parsed.exactCommand;
  const expanded = cmd
    ? expandCommandPrompt(cmd, parsed.args, activeSkill)
    : rawQuestion.trim() || resolved.cleanPrompt;
  const displayQuestion = cmd ? expanded : rawQuestion.trim() || expanded;
  const narrowedSources =
    resolved.sources.length > 0 && (resolved.sources.length < ALL_MCP_SOURCE_IDS.length || !!cmd)
      ? resolved.sources
      : undefined;
  const deepFlag = Boolean(forceDeep || resolved.deep);
  const resolvedSkill = resolved.skillId ?? state.skillId ?? undefined;
  const extra: AskRunExtra = {
    ...(resolved.mode !== "auto" ? { mode: resolved.mode } : {}),
    ...(resolved.format !== "brief" ? { display_format: resolved.format } : {}),
    ...(resolvedSkill ? { skill: resolvedSkill } : {}),
    ...(narrowedSources ? { sources: narrowedSources } : {}),
    ...(deepFlag ? { deep: true } : {}),
  };
  return { wireQuestion: expanded, displayQuestion, extra };
}

function Ask() {
  const params = useSearchParams();
  const router = useRouter();
  const {
    turns,
    queued = [],
    run,
    queue,
    steer,
    removeQueued,
    sendQueuedNow,
    retry,
    deeper,
    followUp,
    stop,
    reset,
    busy,
    seed,
    select,
    claimUrlKey,
    conversationId,
  } = useThread();
  const started = useRef<string | null>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const lastTurn = useRef<HTMLElement>(null);
  const lastQueued = useRef<HTMLDivElement>(null);
  const [spaceId, setSpaceId] = useState<AskSpaceId>("all");
  const [draftQuery, setDraftQuery] = useState("");
  const [activeArtifact, setActiveArtifact] = useState<CanvasArtifact | null>(null);
  const [panelWidth, setPanelWidth] = useState(560);
  const resizing = useRef(false);
  const [ported, setPorted] = useState<AskPortPayload | null>(null);
  const [portPrefill, setPortPrefill] = useState<{ key: string; text: string } | null>(null);
  const handledPortRef = useRef<string | null>(null);
  const activeSpace = spaceById(spaceId);
  const portedPrefix = ported ? formatPortedContextForAsk(ported) : "";
  // the department focus is an instruction (`focus`); only the page's context goes as data (`ported`)
  const spaceFocus = activeSpace.promptPrefix || undefined;
  const combinedPrefix = portedPrefix;
  const combinedLabel =
    activeSpace.id !== "all"
      ? activeSpace.label
      : ported
        ? `${askPortKindLabel(ported.kind)}: ${ported.title}`
        : undefined;
  const spaceOpts =
    combinedPrefix || combinedLabel || spaceFocus
      ? { promptPrefix: combinedPrefix || undefined, spaceLabel: combinedLabel, ...(spaceFocus ? { focus: spaceFocus } : {}) }
      : undefined;

  const q = params.get("q");
  const modeParam = params.get("mode");
  const formatParam = params.get("format");
  const sourcesParam = params.get("sources");
  const skillParam = params.get("skill");
  const [optionality, setOptionality] = useState<AskOptionalityState>(() => parseOptionalityParams(params));
  const [optionalitySkills, setOptionalitySkills] = useState<readonly AskSkillSpec[]>(DEPARTMENT_SKILLS);
  const portParam = params.get("port");
  const scope = params.get("object");
  // the document the question is about ("Ask about this" on a source page)
  const source = params.get("source") ?? undefined;
  // the meeting, autopilot item or page the box was opened on: its context goes with the line
  const meetingId = params.get("meeting");
  const itemId = params.get("item");
  const pagePath = params.get("page");
  // asked from a brief: the brief (its record's type, the record in ``object``) goes with the line
  const briefType = params.get("brief");
  const page = briefType && scope
    ? { context: { kind: "brief" as const, object_type: briefType, object_id: scope } }
    : meetingId
      ? { context: { kind: "meeting" as const, meeting_id: meetingId } }
      : itemId
        ? { context: { kind: "autopilot" as const, item_id: itemId } }
        : pagePath
          ? { context: { kind: "page" as const, page: pagePath.slice(0, 300) } }
          : ported?.context
            ? { context: ported.context }
            : {};

  useEffect(() => {
    if (!portParam) return;
    const loaded = readAskPort(portParam);
    const portKey = loaded ? `port:${loaded.id}` : `port:${portParam}`;
    if (handledPortRef.current === portKey) return;
    handledPortRef.current = portKey;
    if (!loaded) return;
    setPorted(loaded);
    if (!q && turns.length > 0) reset();
    if (!q && loaded.prefillPrompt) {
      if (loaded.autoSubmit) {
        const submitted = resolveAskSubmission(loaded.prefillPrompt, optionality, optionalitySkills);
        const portPrefix = formatPortedContextForAsk(loaded);
        const portLabel = activeSpace.id !== "all" ? activeSpace.label : `${askPortKindLabel(loaded.kind)}: ${loaded.title}`;
        void run(
          submitted.wireQuestion,
          scope ?? loaded.objectId,
          source ?? loaded.source,
          [],
          {
            ...(loaded.context ? { context: loaded.context } : {}),
            ...submitted.extra,
          },
          {
            promptPrefix: portPrefix || undefined,
            spaceLabel: portLabel,
            ...(activeSpace.promptPrefix ? { focus: activeSpace.promptPrefix } : {}),
            ...(submitted.displayQuestion !== submitted.wireQuestion ? { displayQuestion: submitted.displayQuestion } : {}),
          },
        );
      } else {
        setPortPrefill({ key: loaded.id, text: loaded.prefillPrompt });
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [portParam, q, reset, turns.length]);

  useEffect(() => {
    const c = new AbortController();
    askOptionality(undefined, c.signal)
      .then((catalog) => {
        if (!c.signal.aborted && catalog?.skills) {
          setOptionalitySkills(normalizeCatalogSkills(catalog.skills));
        }
      })
      .catch(() => {
        // Optionality falls back cleanly to built-in DEPARTMENT_SKILLS if unavailable.
      });
    return () => c.abort();
  }, []);

  useEffect(() => {
    if (!modeParam && !formatParam && !sourcesParam && !skillParam) return;
    setOptionality(parseOptionalityParams(params));
  }, [modeParam, formatParam, sourcesParam, skillParam, params]);

  useEffect(() => {
    // the whole of what the URL asks: the question and every scope or page it carries
    const key = askUrlKey({ q, object: scope, source, meeting: meetingId, item: itemId, page: pagePath, brief: briefType });
    const claimed = typeof claimUrlKey === "function" ? claimUrlKey(key) : started.current !== key;
    if (q && started.current !== key && claimed) {
      void loadAnswerCard();
      started.current = key;
      if (turns.length > 0) reset();
      const loadedPort = portParam === "1"
        ? consumeAskPort(portParam, { query: q, objectId: scope })
        : portParam
          ? readAskPort(portParam)
          : null;
      if (loadedPort) {
        setPorted(loadedPort);
      } else if (!portParam) {
        setPorted(null);
      }
      const activePort = loadedPort ?? (portParam ? ported : null);
      const urlOptionality = parseOptionalityParams(params);
      const submitted = resolveAskSubmission(q, urlOptionality, optionalitySkills);
      const initialPrefix = activePort ? formatPortedContextForAsk(activePort) : "";
      const initialLabel =
        activeSpace.id !== "all"
          ? activeSpace.label
          : activePort
            ? `${askPortKindLabel(activePort.kind)}: ${activePort.title}`
            : undefined;
      const initialOpts =
        initialPrefix || initialLabel || activeSpace.promptPrefix || submitted.displayQuestion !== submitted.wireQuestion
          ? {
              promptPrefix: initialPrefix || undefined,
              spaceLabel: initialLabel,
              ...(activeSpace.promptPrefix ? { focus: activeSpace.promptPrefix } : {}),
              ...(submitted.displayQuestion !== submitted.wireQuestion
                ? { displayQuestion: submitted.displayQuestion }
                : {}),
            }
          : undefined;
      const urlExtra: AskRunExtra = {
        ...(Object.keys(page).length > 0
          ? page
          : activePort?.context
            ? { context: activePort.context }
            : {}),
        ...submitted.extra,
      };
      void run(
        submitted.wireQuestion,
        scope ?? activePort?.objectId ?? takePending(q)[0]?.object_id,
        source ?? activePort?.source,
        [],
        urlExtra,
        initialOpts,
      );
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- page follows the same URL params
  }, [q, portParam, scope, source, meetingId, itemId, pagePath, briefType, run, reset, claimUrlKey, turns.length]);

  // "Continue" from the work log or sidebar: URL ?c=<id> decides which chat is open when
  // switching chats. When the conversation is already loaded (with turns) in the client store,
  // switch to it instantaneously without refetching or interrupting a live stream; otherwise abort
  // any in-flight thread read, show an immediate loading state, and fetch from the work log.
  const rawResumeId = params.get("c");
  // When user clicks "New chat" while viewing ?c=<id>, router.replace("/ask") settles asynchronously;
  // ignore the outgoing ?c=<id> for that frame so we never flash the resuming skeleton or re-fetch it.
  const [leavingFromResumeId, setLeavingFromResumeId] = useState<string | null>(null);
  const resumeId = rawResumeId && rawResumeId !== leavingFromResumeId ? rawResumeId : null;
  useEffect(() => {
    if (leavingFromResumeId && rawResumeId !== leavingFromResumeId) {
      setLeavingFromResumeId(null);
    }
  }, [rawResumeId, leavingFromResumeId]);
  const [loadingChatId, setLoadingChatId] = useState<string | null>(null);
  // a conversation that could not be opened says so, with a way to try again (never a blank page or stale chat)
  const [resumeFailed, setResumeFailed] = useState<string | null>(null);
  const [resumeTry, setResumeTry] = useState(0);
  const selectRef = useRef(select);
  selectRef.current = select;
  const reloadedRef = useRef(false);
  const syncedLiveIdRef = useRef<string | null>(null);
  const prevLiveIdRef = useRef<string | null>(null);

  // Clear any lingering ported context / prefill when switching to an existing conversation.
  useEffect(() => {
    if (!resumeId || portParam) return;
    setPorted(null);
    setPortPrefill(null);
    handledPortRef.current = null;
  }, [resumeId, portParam]);

  useEffect(() => {
    if (!resumeId || q) {
      setLoadingChatId(null);
      setResumeFailed(null);
      return;
    }
    void loadAnswerCard();
    reloadedRef.current = true;
    setResumeFailed(null);
    if (typeof selectRef.current === "function" && selectRef.current(resumeId)) {
      setLoadingChatId(null);
      return;
    }
    setLoadingChatId(resumeId);
    const c = new AbortController();
    getWorkThread(`ask:${resumeId}`, c.signal)
      .then((t) => {
        if (c.signal.aborted) return;
        seed(
          (t.resume?.turns ?? []).map((x) => ({
            question: x.question,
            answer: (x.answer ?? null) as unknown as Answer | null,
            withheld: x.withheld,
            rechecked: x.rechecked,
          })),
          { conversationId: resumeId, activeRun: t.resume?.active_run ?? null, interruptedRun: t.resume?.interrupted_run ?? null },
        );
        setLoadingChatId((cur) => (cur === resumeId ? null : cur));
      })
      .catch((err) => {
        if (c.signal.aborted) return;
        setLoadingChatId((cur) => (cur === resumeId ? null : cur));
        setResumeFailed(plainError(err));
      });
    return () => {
      c.abort();
    };
  }, [resumeId, resumeTry, q, seed]);

  // After a full browser reload on /ask (no ?c= or ?q=), reattach to the last active
  // conversation if the server still has it running or already saved its finished answer.
  useEffect(() => {
    if (reloadedRef.current || resumeId || q || params.get("port") === "1" || turns.length > 0) return;
    reloadedRef.current = true;
    const savedId = typeof lastActiveAskId === "function" ? lastActiveAskId() : null;
    if (!savedId) return;
    if (typeof selectRef.current === "function" && selectRef.current(savedId)) return;
    const c = new AbortController();
    getWorkThread(`ask:${savedId}`, c.signal)
      .then((t) => {
        if (c.signal.aborted) return;
        const prior = (t.resume?.turns ?? []).map((x) => ({
          question: x.question,
          answer: (x.answer ?? null) as unknown as Answer | null,
          withheld: x.withheld,
          rechecked: x.rechecked,
        }));
        if (prior.length > 0 || t.resume?.active_run || t.resume?.interrupted_run) {
          seed(prior, { conversationId: savedId, activeRun: t.resume?.active_run ?? null, interruptedRun: t.resume?.interrupted_run ?? null });
        }
      })
      .catch(() => undefined);
    return () => c.abort();
  }, [resumeId, q, turns.length, seed]);

  const { shortcut, mod } = useShortcut();
  const newChatShortcut = mod === "⌘" ? "⌘⇧O" : "Ctrl+Shift+O";

  // the chat open now: explicit ?c= URL target wins while switching, else the live store's conversation
  const liveConversationId = conversationId ?? conversationOf(turns);
  const current = resumeId ?? liveConversationId;

  // Sync a newly started conversation's ?c=<id> into the URL once it receives an ID so reloading
  // preserves it, while NEVER overwriting a user-initiated navigation to a different ?c=<otherId>.
  useEffect(() => {
    const prevLive = prevLiveIdRef.current;
    prevLiveIdRef.current = liveConversationId ?? null;
    if (resumeId && syncedLiveIdRef.current && syncedLiveIdRef.current !== resumeId) {
      syncedLiveIdRef.current = null;
    }
    if (!liveConversationId || turns.length === 0 || typeof window === "undefined") return;
    if (resumeId) {
      // Only rewrite ?c=<resumeId> -> ?c=<liveConversationId> when liveConversationId actually
      // transitioned away from this synced URL id (never when resumeId just changed while
      // liveConversationId still holds the previous chat!).
      if (
        syncedLiveIdRef.current === resumeId &&
        prevLive === resumeId &&
        liveConversationId !== resumeId
      ) {
        syncedLiveIdRef.current = liveConversationId;
        const curParams = new URLSearchParams(window.location.search);
        if (curParams.get("c") === resumeId) {
          window.history.replaceState(window.history.state, "", `/ask?c=${encodeURIComponent(liveConversationId)}`);
        }
      }
      return;
    }
    const curParams = new URLSearchParams(window.location.search);
    if (curParams.has("c")) return;
    syncedLiveIdRef.current = liveConversationId;
    window.history.replaceState(window.history.state, "", `/ask?c=${encodeURIComponent(liveConversationId)}`);
  }, [liveConversationId, turns.length, resumeId]);

  const empty = turns.length === 0;
  const switchingChat = Boolean(resumeId && !q && (loadingChatId === resumeId || liveConversationId !== resumeId));
  const resuming = Boolean(switchingChat && !resumeFailed);
  const resumeErrorOnly = Boolean(switchingChat && resumeFailed);

  // Auto-scroll to the bottom (latest turn/answer) once when opening an existing Ask chat;
  // auto-scroll smoothly to latest turn on follow-ups and stay gently pinned while streaming
  // unless the user manually scrolls up.
  const prevChatIdRef = useRef<string | null>(current ?? null);
  const prevTurnsLenRef = useRef<number>(turns.length);
  const autoScrolledChatRef = useRef<string | null>(null);
  const stickToBottomRef = useRef<boolean>(true);
  const streamScrollRafRef = useRef<number>(0);

  useEffect(() => {
    const prevId = prevChatIdRef.current;
    const prevLen = prevTurnsLenRef.current;
    const chatKey = liveConversationId ?? current ?? null;
    prevChatIdRef.current = current ?? null;
    if (prevId !== (current ?? null)) {
      prevTurnsLenRef.current = 0;
      stickToBottomRef.current = true;
      autoScrolledChatRef.current = null;
      setActiveArtifact(null);
      return;
    }
    if (resuming) {
      prevTurnsLenRef.current = 0;
      return;
    }
    prevTurnsLenRef.current = turns.length;
    if (queued.length > 0) {
      lastQueued.current?.scrollIntoView({ block: "nearest", behavior: "smooth" });
    } else if (prevLen > 0 && turns.length > prevLen && autoScrolledChatRef.current === chatKey) {
      stickToBottomRef.current = true;
      lastTurn.current?.scrollIntoView({ block: "start", behavior: "smooth" });
    }
  }, [current, liveConversationId, resuming, turns.length, queued.length]);

  useEffect(() => {
    const chatKey = liveConversationId ?? current ?? null;
    if (!chatKey || resuming || turns.length === 0) return;
    if (autoScrolledChatRef.current === chatKey) return;
    autoScrolledChatRef.current = chatKey;
    stickToBottomRef.current = true;
    const scrollToBottom = () => {
      const el = scroller.current;
      if (!el) return;
      el.scrollTop = el.scrollHeight;
    };
    scrollToBottom();
    const raf = requestAnimationFrame(scrollToBottom);
    return () => cancelAnimationFrame(raf);
  }, [liveConversationId, current, resuming, turns.length]);

  const latestTurnForScroll = turns[turns.length - 1];
  const latestStreamLen = latestTurnForScroll?.streamed?.length ?? 0;
  const latestStepsLen = latestTurnForScroll?.steps?.length ?? 0;
  useEffect(() => {
    if (!busy || !stickToBottomRef.current) return;
    const el = scroller.current;
    if (!el || typeof el.scrollTo !== "function") return;
    if (streamScrollRafRef.current) cancelAnimationFrame(streamScrollRafRef.current);
    streamScrollRafRef.current = requestAnimationFrame(() => {
      streamScrollRafRef.current = 0;
      const dist = el.scrollHeight - el.scrollTop - el.clientHeight;
      if (dist > 12 && dist < 480) {
        el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
      }
    });
    return () => {
      if (streamScrollRafRef.current) {
        cancelAnimationFrame(streamScrollRafRef.current);
        streamScrollRafRef.current = 0;
      }
    };
  }, [busy, latestStreamLen, latestStepsLen, latestTurnForScroll?.phase]);

  const { priorEvidenceByTurn, priorRecordsByTurn } = useMemo(() => {
    const evOut: (NonNullable<Turn["answer"]>["evidence"] | undefined)[] = [];
    const recOut: (ReadonlySet<string> | undefined)[] = [];
    const accEv: NonNullable<NonNullable<Turn["answer"]>["evidence"]> = [];
    const accRec = new Set<string>();
    for (let i = 0; i < turns.length; i++) {
      evOut.push(accEv.length > 0 ? [...accEv] : undefined);
      recOut.push(accRec.size > 0 ? new Set(accRec) : undefined);
      const ans = turns[i]?.answer;
      if (ans?.evidence && ans.evidence.length > 0) accEv.push(...ans.evidence);
      const turnKeys = knownAnswerRecords(ans);
      if (turnKeys) {
        for (const k of turnKeys) accRec.add(k);
      }
    }
    return { priorEvidenceByTurn: evOut, priorRecordsByTurn: recOut };
  }, [turns]);
  const [chatsOpen, setChatsOpen] = useState(false);
  useEffect(() => {
    setChatsOpen(false);
  }, [resumeId]);
  const [isCompactViewport, setIsCompactViewport] = useState(false);
  const [railOpen, setRailOpen] = useState(false);
  // the chat list steps aside while a side panel is open (the thread keeps its width) and comes back after,
  // but never auto-re-expands below 1280px (Tailwind xl:) so compact viewports keep full reading room
  const railBefore = useRef<boolean | null>(null);
  useEffect(() => {
    if (activeArtifact && railBefore.current === null) {
      railBefore.current = railOpen;
      setRailOpen(false);
    }
    if (!activeArtifact && railBefore.current !== null) {
      const shouldRestore = railBefore.current && !isCompactViewport && (typeof window === "undefined" || window.innerWidth >= 1280);
      if (shouldRestore) setRailOpen(true);
      railBefore.current = null;
    }
  }, [activeArtifact, isCompactViewport]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return;
    const mq = window.matchMedia("(max-width: 1279px)");
    const sync = () => {
      setIsCompactViewport(mq.matches);
      if (mq.matches) {
        railBefore.current = null;
        setRailOpen(false);
      }
    };
    sync();
    mq.addEventListener?.("change", sync);
    return () => mq.removeEventListener?.("change", sync);
  }, []);

  // Never render the Ask Side Panel simultaneously with the shell's Record Drawer (prevents 4th-column chat crush).
  useEffect(() => {
    if (typeof document === "undefined" || typeof window === "undefined") return;
    const closePanel = () => setActiveArtifact(null);
    const onRecordEvent = () => closePanel();
    window.addEventListener("workbench:open-record", onRecordEvent);
    const obs = new MutationObserver(() => {
      if (document.documentElement.hasAttribute("data-record-open")) {
        closePanel();
      }
    });
    obs.observe(document.documentElement, { attributes: true, attributeFilter: ["data-record-open"] });
    return () => {
      window.removeEventListener("workbench:open-record", onRecordEvent);
      obs.disconnect();
    };
  }, []);

  const latestArtifact = useMemo(() => {
    for (let i = turns.length - 1; i >= 0; i--) {
      const t = turns[i];
      if (!isSimple(t)) continue;
      const list = artifactsFromAnswer(t.answer, t.charts, t.question, t.id);
      if (list.length > 0) return list[0];
    }
    return null;
  }, [turns]);

  const sessionFiles = useMemo<AskDrawerFile[]>(() => {
    const out: AskDrawerFile[] = [];
    const seen = new Set<string>();
    const nowIso = new Date().toISOString();
    for (let i = turns.length - 1; i >= 0; i--) {
      const docs = turns[i]?.answer?.documents ?? [];
      for (const doc of docs) {
        if (!doc.download_url || seen.has(doc.download_url)) continue;
        seen.add(doc.download_url);
        out.push({
          id: doc.download_url,
          name: doc.name,
          kind: doc.kind,
          size: doc.size,
          downloadUrl: doc.download_url,
          date: nowIso,
          conversationId: liveConversationId ?? null,
        });
      }
    }
    return out;
  }, [turns, liveConversationId]);

  const handleOpenDrawerFile = useCallback((artifact: CanvasArtifact) => {
    setActiveArtifact(artifact);
    setChatsOpen(false);
  }, []);

  const handleOpenDrawerChat = useCallback(
    (id: string) => {
      setChatsOpen(false);
      router.push(`/ask?c=${encodeURIComponent(id)}`);
    },
    [router],
  );

  // Drag resize for the desktop Split Canvas Panel.
  useEffect(() => {
    const onMove = (e: PointerEvent) => {
      if (!resizing.current) return;
      const maxWidth = Math.min(760, Math.floor(window.innerWidth * 0.5));
      const next = Math.min(maxWidth, Math.max(380, window.innerWidth - e.clientX));
      setPanelWidth(next);
    };
    const stopResize = () => {
      resizing.current = false;
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", stopResize);
    window.addEventListener("pointercancel", stopResize);
    window.addEventListener("blur", stopResize);
    return () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", stopResize);
      window.removeEventListener("pointercancel", stopResize);
      window.removeEventListener("blur", stopResize);
    };
  }, []);

  const handleDetachPort = useCallback(() => {
    if (ported) clearAskPort(ported.id);
    setPorted(null);
    setPortPrefill(null);
    handledPortRef.current = null;
    if (portParam && turns.length === 0 && !q) {
      router.replace("/ask");
    }
  }, [ported, portParam, q, router, turns.length]);

  const handlePickPortPrompt = useCallback(
    (prompt: string) => {
      const targetObj = scope ?? ported?.objectId;
      const targetSource = source ?? ported?.source;
      const extraCtx = Object.keys(page).length > 0 ? page : ported?.context ? { context: ported.context } : {};
      void run(prompt, targetObj, targetSource, [], extraCtx, spaceOpts);
    },
    [page, ported, run, scope, source, spaceOpts],
  );

  const newChat = useCallback(() => {
    if (rawResumeId) setLeavingFromResumeId(rawResumeId);
    reset();
    started.current = null;
    handledPortRef.current = null;
    reloadedRef.current = true;
    syncedLiveIdRef.current = null;
    prevLiveIdRef.current = null;
    setLoadingChatId(null);
    setResumeFailed(null);
    if (ported) clearAskPort(ported.id);
    setPorted(null);
    setPortPrefill(null);
    setChatsOpen(false);
    setActiveArtifact(null);
    router.replace("/ask");
  }, [ported, rawResumeId, reset, router]);

  // Cmd/Ctrl+Shift+O starts a fresh chat cleanly from anywhere on /ask.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.shiftKey && !e.altKey && e.key.toLowerCase() === "o") {
        e.preventDefault();
        newChat();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [newChat]);

  const firstTurnQuestion = turns[0]?.question ?? "";
  const turnsCount = turns.length;
  const liveChatStampRef = useRef<{ key: string; ts: string }>({ key: "", ts: "" });
  const liveChats = useMemo<AskChat[]>(() => {
    if (!liveConversationId || turnsCount === 0) return [];
    const firstRaw = stripPortedContextPrefix(firstTurnQuestion).cleanQuestion;
    const firstTitle = stripFocusPrefix(firstRaw).text || firstRaw || "New chat";
    const stampKey = `${liveConversationId}:${turnsCount}:${busy ? 1 : 0}`;
    if (liveChatStampRef.current.key !== stampKey) {
      liveChatStampRef.current = { key: stampKey, ts: new Date().toISOString() };
    }
    return [
      {
        conversation_id: liveConversationId,
        title: firstTitle,
        named: false,
        pinned: false,
        questions: turnsCount,
        last_at: liveChatStampRef.current.ts,
        running: busy,
      },
    ];
  }, [liveConversationId, firstTurnQuestion, turnsCount, busy]);

  // the list is read again as each answer starts or lands (a new chat appears, its time moves)
  const answered = turns.filter((t) => t.phase === "done").length;
  // Only expand to the 2-column full-card frame when an answered non-simple card actually renders an aside rail (prevents mid-stream width jump).
  const hasFullCard = turns.some((t) => t.phase === "done" && !isSimple(t) && !!t.answer && !t.answer.clarify);
  const streamFrame = hasFullCard ? FULL_FRAME : READING_FRAME;
  const streamColumn = hasFullCard ? FULL_COLUMN : "";
  // when the latest turn asks a clarifying question, render its quick-pick choices directly
  // above the ONE unified composer so there are never two competing input boxes
  const latestTurn = turns[turns.length - 1];
  const activeClarify = !busy && latestTurn?.phase === "done" && latestTurn.answer?.clarify ? latestTurn.answer : null;
  // the questions the running answer asked and waits on (plx.ask_person): answered here, the run goes on
  const waitingAsks = busy && latestTurn ? (latestTurn.asks ?? []).filter((a) => a.state === "pending") : [];

  const dispatchAsk = (
    action: "submit" | "queue" | "steer",
    question: string,
    pins: AskPin[],
    files: Attachment[],
    opts?: { deep?: boolean },
  ) => {
    void loadAnswerCard();
    if (action === "submit" && activeClarify && pins.length === 0 && files.length === 0 && !opts?.deep) {
      void run(question, undefined, undefined, [], { clarified: { answer_id: activeClarify.answer_id, text: question } }, spaceOpts);
      return;
    }
    const submitted = resolveAskSubmission(question, optionality, optionalitySkills, Boolean(opts?.deep));
    const mergedSpaceOpts =
      submitted.displayQuestion !== submitted.wireQuestion
        ? { ...(spaceOpts ?? {}), displayQuestion: submitted.displayQuestion }
        : spaceOpts;
    const objId = pins[0]?.object_id ?? scope ?? ported?.objectId;
    const docSrc = pins.length ? undefined : (source ?? ported?.source);
    const mergedExtra: AskRunExtra = {
      ...(pins.length ? {} : page),
      ...submitted.extra,
    };
    if (action === "queue") {
      queue(submitted.wireQuestion, objId, docSrc, files, mergedExtra, mergedSpaceOpts);
    } else if (action === "steer") {
      void steer(submitted.wireQuestion, objId, docSrc, files, mergedExtra, mergedSpaceOpts);
    } else {
      void run(submitted.wireQuestion, objId, docSrc, files, mergedExtra, mergedSpaceOpts);
    }
  };

  const composer = (
    <AskBox
      size={empty ? "lg" : "md"}
      dropUp={!empty}
      prefill={portPrefill}
      optionality={optionality}
      onOptionalityChange={setOptionality}
      optionalitySkills={optionalitySkills}
      scopes={ASK_SPACES}
      scopeId={spaceId}
      onScopeChange={(id) => setSpaceId(id as AskSpaceId)}
      onDraftChange={empty ? setDraftQuery : undefined}
      onSubmit={(question, pins, files, opts) => dispatchAsk("submit", question, pins, files, opts)}
      onQueue={(question, pins, files, opts) => dispatchAsk("queue", question, pins, files, opts)}
      onSteer={(question, pins, files, opts) => dispatchAsk("steer", question, pins, files, opts)}
      attachable
      deepable
      draftKey="plx.ask.draft"
      busy={busy}
      onStop={stop}
      autoFocus={!q}
      placeholder={
        activeClarify
          ? "Pick an option above, or type your answer"
          : busy
            ? `Type a follow-up to queue (Enter) or steer now (${shortcut("↵")})`
            : ported
              ? `Ask about ${ported.title}, @ for customers, POs, or orders...`
              : turns.length
                ? `Ask a follow-up${activeSpace.id !== "all" ? ` in ${activeSpace.label}` : ""}`
                : activeSpace.id !== "all"
                  ? `Ask ${activeSpace.label}, @ for customers, POs, or orders...`
                  : "Ask a question, @ for customers, POs, or orders..."
      }
    />
  );

  return (
    <div className="flex h-[calc(100dvh-20px)] max-h-[calc(100dvh-20px)] min-h-0 flex-1 flex-col overflow-hidden bg-bg" data-own-scroll>
      <Sheet open={chatsOpen} onOpenChange={setChatsOpen} title="Chats" bodyClassName="p-0">
        <AskChatList
          current={current}
          liveChats={liveChats}
          sessionFiles={sessionFiles}
          refreshKey={`${current}#${answered}#${busy ? 1 : 0}`}
          onNew={newChat}
          onOpenFile={handleOpenDrawerFile}
          onOpenChat={handleOpenDrawerChat}
          className="h-full"
        />
      </Sheet>
      {activeArtifact && isCompactViewport && (
        <Sheet open={!!activeArtifact} onOpenChange={(v) => { if (!v) setActiveArtifact(null); }} title={activeArtifact.title} bodyClassName="p-0">
          <AskSidePanelContent artifact={activeArtifact} />
        </Sheet>
      )}
      <div className="flex min-h-0 flex-1 overflow-hidden">
        {railOpen && (
          <aside className="ask-rail hidden w-[264px] shrink-0 md:flex" data-testid="ask-chats-rail">
            <AskChatList
              current={current}
              liveChats={liveChats}
              sessionFiles={sessionFiles}
              refreshKey={`${current}#${answered}#${busy ? 1 : 0}`}
              onNew={newChat}
              onOpenFile={handleOpenDrawerFile}
              onOpenChat={handleOpenDrawerChat}
              onCollapse={() => setRailOpen(false)}
              className="w-full"
            />
          </aside>
        )}
        <div className="ask-main relative flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
          <Toolbar
            className="ask-bar"
            title="Ask"
            pin={false}
            actions={
              <>
                {current && !empty && (
                  <SidebarPinButton
                    id={`ask:${current}`}
                    label={(stripFocusPrefix(stripPortedContextPrefix(turns[0]?.question || "").cleanQuestion).text || stripPortedContextPrefix(turns[0]?.question || "").cleanQuestion || "Ask thread").slice(0, 72)}
                    href={`/ask?c=${encodeURIComponent(current)}`}
                    kind="ask"
                    compact
                    testId="pin-ask-thread"
                  />
                )}
                {!empty && latestArtifact && (
                  <ToolbarButton
                    onClick={() => setActiveArtifact((cur) => (cur ? null : latestArtifact))}
                    title={activeArtifact ? "Hide side panel" : "Open side panel"}
                    aria-label={activeArtifact ? "Hide side panel" : "Open side panel"}
                    data-testid="toggle-side-panel"
                    className="shrink-0"
                  >
                    {activeArtifact ? <PanelRightClose strokeWidth={2} aria-hidden /> : <PanelRightOpen strokeWidth={2} aria-hidden />}
                    <span className="text-[12.5px]">Panel</span>
                  </ToolbarButton>
                )}
                {!railOpen && (
                  <ToolbarButton
                    onClick={() => setRailOpen(true)}
                    title="Show chats"
                    aria-label="Show chats"
                    data-testid="expand-ask-chats"
                    className="hidden shrink-0 md:inline-flex"
                  >
                    <PanelLeftOpen strokeWidth={2} aria-hidden />
                    <span className="text-[12.5px]">Chats</span>
                  </ToolbarButton>
                )}
                <ToolbarButton onClick={() => setChatsOpen(true)} title="Chats" aria-label="Chats" className="md:hidden">
                  <MessagesSquare strokeWidth={2} aria-hidden />
                </ToolbarButton>
                {/* an open chat always offers a new one: the rail's button when it shows, else this
                    (12-05 walk: with the rail folded a desktop had no visible New chat) */}
                {!empty && (
                  <ToolbarButton onClick={newChat} title={`New chat (${newChatShortcut})`} aria-label="New chat" data-testid="ask-header-new-chat" className={railOpen ? "md:hidden" : undefined}>
                    <SquarePen strokeWidth={2} aria-hidden />
                    <span className="hidden text-[12.5px] md:inline">New chat</span>
                  </ToolbarButton>
                )}
              </>
            }
          />
          {/* relative: the thread's screen-reader lines (absolute) belong to this scroller, so they
              never stretch the page under it and make it scroll as a whole on a phone */}
          <div
            ref={scroller}
            className="relative min-h-0 flex-1 overflow-y-auto scroll-pb-44"
            onScroll={(e) => {
              const el = e.currentTarget;
              (el.closest(".ask-main") as HTMLElement | null)?.toggleAttribute("data-scrolled", el.scrollTop > 24);
              stickToBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 140;
            }}
          >
            {resuming ? (
              <div className={cn(READING_FRAME, "space-y-4 pt-8 pb-8")} aria-busy="true" aria-label="Opening conversation" data-testid="ask-resuming">
                <div className="h-11 w-full rounded-2xl bg-surface-2/80 skeleton-shimmer" />
                <div className="space-y-2.5 pt-2">
                  <div className="h-4 w-5/6 rounded bg-surface-2/80 skeleton-shimmer" />
                  <div className="h-4 w-3/4 rounded bg-surface-2/70 skeleton-shimmer" />
                  <div className="h-4 w-2/3 rounded bg-surface-2/60 skeleton-shimmer" />
                </div>
              </div>
            ) : resumeErrorOnly && resumeFailed ? (
              <div className={cn(READING_FRAME, "space-y-4 pt-8 pb-8")} data-testid="ask-resume-error">
                <ErrorNotice
                  message={`This conversation couldn't be opened. ${resumeFailed}`}
                  onRetry={FINAL_ERRORS.has(resumeFailed) ? undefined : () => setResumeTry((n) => n + 1)}
                />
              </div>
            ) : empty ? (
              <div className="mx-auto flex min-h-full w-full max-w-[740px] flex-col justify-center px-4 py-6 sm:px-6 sm:py-8">
                {resumeFailed && resumeId && !q && (
                  <ErrorNotice className="mb-6" message={`This conversation couldn't be opened. ${resumeFailed}`} onRetry={FINAL_ERRORS.has(resumeFailed) ? undefined : () => setResumeTry((n) => n + 1)} />
                )}
                <AskStart
                  spaceId={spaceId}
                  onSpaceChange={setSpaceId}
                  draftQuery={draftQuery}
                  onPrefill={(prompt) => setPortPrefill({ key: `quick:${Date.now()}:${prompt}`, text: prompt })}
                  onAsk={(question, objectId) => {
                    const submitted = resolveAskSubmission(question, optionality, optionalitySkills);
                    void run(
                      submitted.wireQuestion,
                      objectId ?? scope ?? ported?.objectId,
                      source ?? ported?.source,
                      [],
                      {
                        ...(Object.keys(page).length > 0 ? page : ported?.context ? { context: ported.context } : {}),
                        ...submitted.extra,
                      },
                      submitted.displayQuestion !== submitted.wireQuestion
                        ? { ...(spaceOpts ?? {}), displayQuestion: submitted.displayQuestion }
                        : spaceOpts,
                    );
                  }}
                  subtitle={<PageIntro path="/ask" className="mx-auto mt-1.5 max-w-[54ch] px-0 pt-0 text-center lg:px-0" />}
                >
                  {ported && (
                    <div className="mb-3">
                      <AskPortCard
                        payload={ported}
                        onDetach={handleDetachPort}
                        onPickPrompt={handlePickPortPrompt}
                      />
                    </div>
                  )}
                  {composer}
                </AskStart>
              </div>
            ) : (
              <div
                className={cn(
                  streamFrame,
                  "min-w-0 space-y-8 pt-6 pb-44",
                )}
                aria-live="off"
              >
                <h1 className="sr-only">Ask</h1>
                {turns.map((t, i) => {
                  const portStripped = stripPortedContextPrefix(t.question);
                  const stripped = stripFocusPrefix(portStripped.cleanQuestion);
                  const displayQ = stripped.text || portStripped.cleanQuestion || t.question;
                  const spaceBadge = t.spaceLabel || portStripped.portedBadge || stripped.space;
                  const turnFiles = t.request?.files?.length ? fromAttachments(t.request.files) : [];
                  const showQuestionHeading = !(turnFiles.length > 0 && isAttachmentOnlyFallback(displayQ));
                  return (
                  <section
                    key={t.id}
                    ref={i === turns.length - 1 ? lastTurn : undefined}
                    className={cn(
                      "ask-turn-enter min-w-0 scroll-mt-24 space-y-6",
                      i > 0 && "border-t border-border/60 pt-8",
                      i === turns.length - 1 && turns.length > 1 && queued.length === 0 && "min-h-[calc(100dvh-320px)]",
                    )}
                  >
                    <div className={cn("flex flex-col items-stretch", streamColumn)}>
                      {spaceBadge && (
                        <span
                          className="mb-1.5 inline-flex self-start items-center rounded-md border border-border bg-surface px-2 py-0.5 text-[11px] font-medium text-muted"
                          data-testid="turn-space-label"
                        >
                          {spaceBadge}
                        </span>
                      )}
                      {turnFiles.length > 0 && (
                        <AttachmentTiles
                          items={turnFiles}
                          align="start"
                          testId="turn-attachments"
                          className={showQuestionHeading ? "mb-2" : undefined}
                        />
                      )}
                      {showQuestionHeading && (
                        <h2
                          className="ask-q break-words"
                          data-testid="user-question"
                        >
                          {displayQ}
                        </h2>
                      )}
                    </div>
                    <SafeBoundary label="Answer" resetKey={t.id}>
                      <MemoTurnAnswer
                        turn={t}
                        busy={busy}
                        onRetry={retry}
                        onRun={run}
                        onFollowUp={followUp}
                        onDeeper={deeper}
                        spaceOpts={spaceOpts}
                        onOpenArtifact={setActiveArtifact}
                        activeArtifactId={activeArtifact?.id ?? null}
                        noteRecord={t.request?.objectId ?? scope ?? undefined}
                        hideClarify={activeClarify?.answer_id === t.answer?.answer_id && i === turns.length - 1}
                        priorEvidence={priorEvidenceByTurn[i]}
                        priorRecords={priorRecordsByTurn[i]}
                      />
                    </SafeBoundary>
                    {t.phase === "done" && !isSimple(t) && <AskNote record={t.request?.objectId ?? scope ?? undefined} />}
                  </section>
                  );
                })}

                {queued.length > 0 && (
                  <div className={cn("space-y-3", streamColumn)} aria-label="Queued follow-ups" data-testid="queued-followups">
                    {queued.map((item, idx) => (
                      <div
                        key={item.id}
                        ref={idx === queued.length - 1 ? lastQueued : undefined}
                        data-testid="queued-followup-card"
                        className="rounded-2xl border border-border-strong bg-surface/85 px-4 py-3 shadow-sm"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <span className="inline-flex items-center gap-1.5 text-[11.5px] font-medium text-muted">
                            <Clock className="size-3.5 text-muted" strokeWidth={2} aria-hidden />
                            <span>{idx === 0 ? "Queued: will run next" : `Queued #${idx + 1}`}</span>
                            {item.spaceLabel && <span className="text-faint">· {item.spaceLabel}</span>}
                          </span>
                          <div className="flex items-center gap-1.5">
                            <button
                              type="button"
                              onClick={() => void sendQueuedNow(item.id)}
                              data-testid="queued-send-now"
                              className="inline-flex h-7 items-center gap-1 rounded-lg bg-fg px-2.5 text-[12px] font-medium text-bg transition-all duration-150 hover:opacity-90 active:scale-[0.97] cursor-pointer"
                            >
                              <ArrowUp className="size-3" strokeWidth={2.4} aria-hidden />
                              <span>Send now</span>
                            </button>
                            <button
                              type="button"
                              onClick={() => removeQueued(item.id)}
                              data-testid="queued-remove"
                              aria-label="Remove queued follow-up"
                              className="inline-flex h-7 items-center gap-1 rounded-lg border border-transparent px-2 text-[12px] text-muted transition-all duration-150 hover:border-border hover:bg-surface-2 hover:text-fg active:scale-[0.98] cursor-pointer"
                            >
                              <X className="size-3" strokeWidth={2} aria-hidden />
                              <span>Remove</span>
                            </button>
                          </div>
                        </div>
                        <p className="mt-2 text-[14px] leading-5 font-medium text-fg break-words">
                          {item.question}
                        </p>
                      </div>
                    ))}
                  </div>
                )}

                {turns[turns.length - 1]?.phase === "done" && (
                  <p className="sr-only" role="status">
                    {turns[turns.length - 1]?.answer?.assistant_unavailable ? "The assistant could not answer." : "Answer ready."}
                  </p>
                )}
              </div>
            )}
          </div>
          {!empty && !resuming && !resumeErrorOnly && (
            <div
              className="ask-dock relative z-20 shrink-0 pt-3 pb-[max(14px,env(safe-area-inset-bottom))]"
              data-testid="composer-dock"
            >
              <div className={streamFrame}>
                <div className={cn("space-y-2.5", streamColumn)}>
                  {busy && latestTurn && (latestTurn.phase === "thinking" || latestTurn.phase === "streaming") && (
                    <div className="flex justify-start">
                      <div
                        role="status"
                        aria-live="polite"
                        data-testid="ask-streaming-status"
                        className="ask-stream-pill ask-pop-enter inline-flex max-w-full items-center gap-2 rounded-[999px] px-3 py-1 text-[12px] font-medium text-fg"
                      >
                        <span className="ask-stream-dot size-2 shrink-0 rounded-[999px] bg-accent" aria-hidden />
                        <span className="truncate">
                          {latestTurn.status ||
                            (latestTurn.phase === "streaming" ? "Writing answer..." : "Working on your question...")}
                        </span>
                        {(latestTurn.steps?.length ?? 0) > 1 && (
                          <span className="shrink-0 text-[11px] text-muted tabular-nums">
                            Step {latestTurn.steps!.length}
                          </span>
                        )}
                      </div>
                    </div>
                  )}
                  {waitingAsks.map((a) => (
                    <AskPersonCard key={a.question_id} ask={a} conversationId={liveConversationId} />
                  ))}
                  {activeClarify?.clarify && (
                    <div className="rounded-xl border border-border bg-surface/85 px-3.5 py-2.5 shadow-sm" data-testid="composer-clarify">
                      {activeClarify.clarify.question && (
                        <p className="mb-2 text-[13.5px] font-medium text-fg">{activeClarify.clarify.question}</p>
                      )}
                      <ClarifyPart
                        a={activeClarify}
                        hideInput
                        onReply={busy ? undefined : (words, reply) => run(words, undefined, undefined, [], { clarified: reply }, spaceOpts)}
                      />
                    </div>
                  )}
                  {ported && (
                    <AskPortCard
                      compact
                      payload={ported}
                      onDetach={handleDetachPort}
                      onPickPrompt={busy ? undefined : handlePickPortPrompt}
                    />
                  )}
                  {composer}
                </div>
              </div>
            </div>
          )}
        </div>
        {activeArtifact && !isCompactViewport && (
          <>
            <div
              role="separator"
              aria-orientation="vertical"
              aria-label="Resize side panel"
              data-testid="side-panel-resize-handle"
              onPointerDown={(e) => {
                e.preventDefault();
                resizing.current = true;
              }}
              className="group relative hidden w-1.5 shrink-0 touch-none select-none cursor-col-resize bg-border/50 transition-colors hover:bg-accent/55 xl:flex xl:items-center xl:justify-center"
            >
              <span className="h-8 w-0.5 rounded bg-border-strong/80 transition-colors group-hover:bg-accent" aria-hidden />
            </div>
            <aside
              style={{ width: `${panelWidth}px` }}
              className="ask-panel glass hidden min-h-0 shrink-0 flex-col plx-drawer-animate xl:flex"
              aria-label="Deliverable preview"
              data-testid="ask-side-panel"
            >
              <AskSidePanelContent artifact={activeArtifact} onClose={() => setActiveArtifact(null)} />
            </aside>
          </>
        )}
      </div>
    </div>
  );
}

export default function AskPage() {
  return (
    <Suspense fallback={null}>
      <Ask />
    </Suspense>
  );
}
