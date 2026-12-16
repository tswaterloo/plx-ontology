"use client";

import { fastLazy } from "@/lib/fast-lazy";
import { stripFocusPrefix } from "@/components/answer-format";
import { ArrowUp, Clock, MessagesSquare, BookOpen, PanelLeftClose, PanelLeftOpen, PanelRightClose, PanelRightOpen, SquarePen, X } from "@/lib/icons";
import { AskWorkspace } from "@/lib/ask-workspace";
import { AskReader } from "@/components/ask-reader";
import { chatFiles } from "@/lib/ask-chat-files";
import { AskSplitPanel, useWideSplit } from "@/components/ask-split-panel";
import { useRouter, useSearchParams } from "next/navigation";
import { memo, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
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
import { AskQuestionActions, QuestionEditor } from "@/components/ask-question-actions";
import { forget as forgetTab } from "@/lib/tab-memory";
import {
  askPortKindLabel,
  clearAskPort,
  consumeAskPort,
  formatPortedContextForAsk,
  readAskPort,
  stripPortedContextPrefix,
  type AskPortPayload,
} from "@/lib/ask-port";
import { artifactsFromAnswer, isSimple, knownAnswerRecords, primaryFileArtifact, type CanvasArtifact } from "@/components/ask-answer-helpers";
import { autoOpenMemory, madeFileToOpen, notePanelClosed } from "@/lib/ask-auto-open";

const loadAnswerCard = () => import("@/components/answer-card");
const AnswerCard = fastLazy(() => loadAnswerCard().then((m) => m.AnswerCard));
const AskSidePanelContent = fastLazy(() => import("@/components/ask-side-panel").then((m) => m.AskSidePanelContent));
const AskNote = fastLazy(() => import("@/components/ask-note").then((m) => m.AskNote));
const ClarifyPart = fastLazy(() => import("@/components/clarify-part").then((m) => m.ClarifyPart));
const AskPersonCard = fastLazy(() => import("@/components/ask-person-card").then((m) => m.AskPersonCard));
const AskPortCard = fastLazy(() => import("@/components/ask-port-card").then((m) => m.AskPortCard));
const AskChatList = fastLazy(
  () => import("@/components/ask-chats").then((m) => m.AskChatList),
  () => <div className="h-full w-full p-3" data-testid="ask-chats-skeleton" />,
);
import { PageIntro } from "@/components/ui/page-intro";
import { ErrorNotice } from "@/components/ui/notice";
import { SafeBoundary } from "@/components/ui/safe-boundary";
import { Sheet } from "@/components/ui/sheet";
import { SidebarPinButton } from "@/components/ui/sidebar-pin-button";
import { Toolbar, ToolbarButton } from "@/components/ui/toolbar";
import { cn } from "@/lib/cn";
import { followTargetOf } from "@/lib/ask-scroll";
import { useShortcut } from "@/lib/platform";
import { takePending } from "@/lib/pending";
import { askUrlKey, conversationOf, lastActiveAskId, useThread, type AskRunExtra } from "@/lib/thread";
import { useAnswerOnScreen } from "@/components/feedback-dialog";
import { useDesktopShell } from "@/components/mobile-chrome";
import { askOptionality, getWorkThread, peekAskChats } from "@/lib/api";
import { FINAL_ERRORS, plainError } from "@/lib/errors";
import type { Pick as AnswerPick, Turn } from "@/components/answer-card";
import { progressSteps } from "@/lib/ask-progress";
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
  const dock = useRef<HTMLDivElement>(null);
  const lastTurn = useRef<HTMLElement>(null);
  const lastQueued = useRef<HTMLDivElement>(null);
  const [spaceId, setSpaceId] = useState<AskSpaceId>("all");
  const [draftQuery, setDraftQuery] = useState("");
  const [activeArtifact, setActiveArtifact] = useState<CanvasArtifact | null>(null);
  const desktop = useDesktopShell();
  const wide = useWideSplit();
  // a made file on a wide window opens beside the conversation (the chat stays usable); a
  // narrower desktop and the answer's own views (sources, How I got this, tables) keep the
  // full reader; a phone keeps its sheet
  const split = !!desktop && !!wide && activeArtifact?.kind === "document";
  const reading = !!desktop && !!activeArtifact && !split;
  const readerOrigin = useRef<{ element: HTMLElement | null; top: number } | null>(null);
  const openArtifact = useCallback((artifact: CanvasArtifact) => {
    const element = document.activeElement;
    readerOrigin.current = {
      element: element instanceof HTMLElement ? element : null,
      top: scroller.current?.scrollTop ?? 0,
    };
    setActiveArtifact(artifact);
  }, []);

  // Keep the thread mounted at its original width, including the unsent composer draft.
  useLayoutEffect(() => {
    if (!activeArtifact && readerOrigin.current) {
      const saved = readerOrigin.current;
      readerOrigin.current = null;
      if (!desktop || !saved.element?.isConnected) return;
      if (scroller.current) scroller.current.scrollTop = saved.top;
      saved.element.focus({ preventScroll: true });
    }
  }, [desktop, activeArtifact]);
  const [ported, setPorted] = useState<AskPortPayload | null>(null);
  const [portPrefill, setPortPrefill] = useState<{ key: string; text: string } | null>(null);
  // a question asked earlier, edited where it stands (its bubble becomes the edit box) and sent
  // again as a new turn; nothing goes in the composer, so no draft is left behind (12-15)
  const [editingTurn, setEditingTurn] = useState<string | null>(null);
  useEffect(() => {
    forgetTab(LEGACY_DRAFT_KEY);   // the one box-wide draft kept before 12-15
  }, []);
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
            ended: x.ended,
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
          ended: x.ended,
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

  // the newest answer shown: feedback given on this page is about it
  const shownAnswer = useMemo(() => {
    for (let i = turns.length - 1; i >= 0; i--) {
      const id = turns[i].answer?.answer_id;
      if (id) return { answer_id: id, question: turns[i].question };
    }
    return null;
  }, [turns]);
  useAnswerOnScreen(shownAnswer);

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
    if (reading) return;
    if (queued.length > 0) {
      lastQueued.current?.scrollIntoView({ block: "nearest", behavior: "smooth" });
    } else if (prevLen > 0 && turns.length > prevLen && autoScrolledChatRef.current === chatKey) {
      stickToBottomRef.current = true;
      lastTurn.current?.scrollIntoView({ block: "start", behavior: "smooth" });
    }
  }, [current, liveConversationId, resuming, turns.length, queued.length, reading]);

  useEffect(() => {
    const chatKey = liveConversationId ?? current ?? null;
    if (reading || !chatKey || resuming || turns.length === 0) return;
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
  }, [liveConversationId, current, resuming, turns.length, reading]);

  const latestTurnForScroll = turns[turns.length - 1];
  const latestStreamLen = latestTurnForScroll?.streamed?.length ?? 0;
  const latestStepsLen = latestTurnForScroll?.steps?.length ?? 0;
  useEffect(() => {
    if (reading || !busy || !stickToBottomRef.current) return;
    const el = scroller.current;
    if (!el || typeof el.scrollTo !== "function") return;
    if (streamScrollRafRef.current) cancelAnimationFrame(streamScrollRafRef.current);
    streamScrollRafRef.current = requestAnimationFrame(() => {
      streamScrollRafRef.current = 0;
      // the newest question held at the top while its answer fits under it, then the
      // answer's last line kept in view (12-09 walk: following the bottom of the turn's empty
      // room scrolled the question away before a word came); only ever forward, and checked
      // again here since the reader may have scrolled up since the words came
      if (!stickToBottomRef.current) return;
      const target = followTargetOf(el, lastTurn.current);
      if (target - el.scrollTop > 1) el.scrollTop = target;
    });
    return () => {
      if (streamScrollRafRef.current) {
        cancelAnimationFrame(streamScrollRafRef.current);
        streamScrollRafRef.current = 0;
      }
    };
  }, [reading, busy, latestStreamLen, latestStepsLen, latestTurnForScroll?.phase]);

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
  useEffect(() => {
    const mq = window.matchMedia("(max-width: 1279px)");
    const sync = () => {
      setIsCompactViewport(mq.matches);
      if (mq.matches) setRailOpen(false);
    };
    sync();
    mq.addEventListener?.("change", sync);
    return () => mq.removeEventListener?.("change", sync);
  }, []);

  // Compact sheets share the shell drawer. The desktop reader stays behind a record
  // so a failed lookup or closing the record cannot discard the evidence view.
  useEffect(() => {
    if (desktop || !activeArtifact) return;
    const obs = new MutationObserver(() => {
      if (document.documentElement.hasAttribute("data-record-open")) setActiveArtifact(null);
    });
    obs.observe(document.documentElement, { attributes: true, attributeFilter: ["data-record-open"] });
    return () => obs.disconnect();
  }, [desktop, activeArtifact]);

  // the header's Open: the latest turn's made file when it made one (it wins over the
  // answer's working tables and charts), else its first table or chart
  const latestArtifact = useMemo(() => {
    for (let i = turns.length - 1; i >= 0; i--) {
      const t = turns[i];
      if (!isSimple(t)) continue;
      const made = primaryFileArtifact(t.answer, t.question);
      if (made) return made;
      const list = artifactsFromAnswer(t.answer, t.charts, t.question, t.id);
      if (list.length > 0) return list[0];
    }
    return null;
  }, [turns]);

  // a file a turn made opens on its own when the turn ends (lib/ask-auto-open)
  const autoOpen = useRef(autoOpenMemory());
  const panelWasOpen = useRef(false);
  useEffect(() => {
    if (panelWasOpen.current && !activeArtifact) notePanelClosed(autoOpen.current, turns);
    panelWasOpen.current = !!activeArtifact;
  }, [activeArtifact, turns]);
  useEffect(() => {
    const file = madeFileToOpen(autoOpen.current, turns);
    if (file) openArtifact(file);
  }, [turns, openArtifact]);

  const sessionFiles = useMemo<AskDrawerFile[]>(
    () => chatFiles(turns, liveConversationId ?? null, new Date().toISOString()),
    [turns, liveConversationId],
  );

  const handleOpenDrawerFile = useCallback((artifact: CanvasArtifact) => {
    openArtifact(artifact);
    setChatsOpen(false);
  }, [openArtifact]);

  const handleOpenDrawerChat = useCallback(
    (id: string) => {
      setChatsOpen(false);
      router.push(`/ask?c=${encodeURIComponent(id)}`);
    },
    [router],
  );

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
    forgetTab(`${DRAFT_KEY}:new`);   // "New chat" always opens an empty box
    setEditingTurn(null);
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

  // the sidebar's Ask clicked while on Ask (``ASK_NEW_CHAT_HREF``): a new chat; a run still
  // going in the chat left keeps going
  const wantsNew = params.get("new") === "1";
  useEffect(() => {
    if (wantsNew) newChat();
  }, [wantsNew, newChat]);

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

  // the last question as it reads in the thread (no scope or ported-context prefix): Up in the
  // empty box puts it back
  const lastQ = turns[turns.length - 1]?.question ?? "";
  const lastAsked = useMemo(() => {
    if (!lastQ) return undefined;
    const portStripped = stripPortedContextPrefix(lastQ);
    return stripFocusPrefix(portStripped.cleanQuestion).text || portStripped.cleanQuestion || lastQ;
  }, [lastQ]);

  // Scroll the history under the glass, reserving the same measured space at
  // the end. Keep status, clarification and port cards in the normal flow.
  const floating = !!desktop && !empty && !resuming && !resumeErrorOnly && !busy && !activeClarify && !ported;
  useLayoutEffect(() => {
    const thread = scroller.current;
    const bar = dock.current;
    if (!floating || !thread || !bar || typeof ResizeObserver === "undefined") return;
    let height = bar.offsetHeight;
    const sync = () => {
      const next = bar.offsetHeight;
      // Flex layout has already shortened the history by this growth when the
      // observer fires. Check the old end so a reader above it stays put.
      const growth = next - height;
      const atEnd = thread.scrollHeight - thread.clientHeight - thread.scrollTop <= growth + 1;
      height = next;
      thread.style.setProperty("--ask-dock-height", height + "px");
      if (atEnd) thread.scrollTop = thread.scrollHeight;
    };
    sync();
    const observer = new ResizeObserver(sync);
    observer.observe(bar);
    return () => {
      observer.disconnect();
      thread.style.removeProperty("--ask-dock-height");
    };
  }, [floating]);

  const composer = (
    <AskBox
      size={empty ? "lg" : "md"}
      inlineComposer={!!desktop}
      dropUp={!empty}
      prefill={portPrefill}
      recall={lastAsked}
      optionality={optionality}
      onOptionalityChange={setOptionality}
      optionalitySkills={optionalitySkills}
      onDraftChange={empty ? setDraftQuery : undefined}
      onSubmit={(question, pins, files, opts) => dispatchAsk("submit", question, pins, files, opts)}
      onQueue={(question, pins, files, opts) => dispatchAsk("queue", question, pins, files, opts)}
      onSteer={(question, pins, files, opts) => dispatchAsk("steer", question, pins, files, opts)}
      attachable
      deepable
      draftKey={`${DRAFT_KEY}:${current ?? "new"}`}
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
                ? isCompactViewport && activeSpace.id !== "all" ? `Ask a follow-up in ${activeSpace.label}` : "Ask a follow-up"
                : isCompactViewport && activeSpace.id !== "all"
                  ? `Ask ${activeSpace.label}, @ for customers, POs, or orders...`
                  : "Ask a question, @ for customers, POs, or orders..."
      }
    />
  );

  const savedChat = desktop && current && !switchingChat
    ? peekAskChats()?.chats.find((chat) => chat.conversation_id === current)
    : undefined;
  const threadTitle = empty || switchingChat ? "Ask" : savedChat?.title.trim() || liveChats[0]?.title || "Ask";
  const iconButton = "size-8 justify-center px-0 rounded-lg hover:bg-black/5 [&_svg]:size-4";
  const pinThread = current && !empty && (
    <SidebarPinButton
      id={`ask:${current}`}
      label={(stripFocusPrefix(stripPortedContextPrefix(firstTurnQuestion).cleanQuestion).text || stripPortedContextPrefix(firstTurnQuestion).cleanQuestion || "Ask thread").slice(0, 72)}
      href={`/ask?c=${encodeURIComponent(current)}`}
      kind="ask"
      compact
      iconOnly={!!desktop}
      className={desktop ? cn(iconButton, "border-0 bg-transparent") : undefined}
      testId="pin-ask-thread"
    />
  );

  return (
    <div className="ask-workspace relative flex h-[calc(100dvh-20px)] max-h-[calc(100dvh-20px)] min-h-0 flex-1 flex-col overflow-hidden bg-bg" data-own-scroll>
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
      {activeArtifact && !desktop && (
        <Sheet open={!!activeArtifact} onOpenChange={(v) => { if (!v) setActiveArtifact(null); }} title={activeArtifact.title} bodyClassName="p-0">
          <AskSidePanelContent artifact={activeArtifact} threadFiles={sessionFiles} onOpenFile={openArtifact} />
        </Sheet>
      )}
      <div className="flex min-h-0 flex-1 overflow-hidden" data-testid="ask-thread-workspace" inert={reading}>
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
              onCollapse={desktop ? undefined : () => setRailOpen(false)}
              className="w-full"
            />
          </aside>
        )}
        <div className="ask-main relative flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
          {desktop ? (
            <header className="flex h-14 shrink-0 items-center gap-2 bg-transparent px-5" data-testid="ask-desktop-header">
              <ToolbarButton
                onClick={() => setRailOpen((open) => !open)}
                aria-expanded={railOpen}
                aria-label={railOpen ? "Hide chats" : "Show chats"}
                title={railOpen ? "Hide chats" : "Show chats"}
                data-testid={railOpen ? "collapse-ask-chats" : "expand-ask-chats"}
                className={cn(iconButton, "shrink-0")}
              >
                {railOpen ? <PanelLeftClose aria-hidden /> : <PanelLeftOpen aria-hidden />}
              </ToolbarButton>
              <h1 className="min-w-0 flex-1 truncate text-[15px] font-medium tracking-[-0.015em] text-[#403c36]" title={threadTitle}>
                {threadTitle}
              </h1>
              <div className="flex shrink-0 items-center gap-1">
                {!empty && latestArtifact && (
                  <ToolbarButton
                    onClick={() => openArtifact(latestArtifact)}
                    title={`Open ${latestArtifact.title}`}
                    aria-label={`Open ${latestArtifact.title}`}
                    data-testid="toggle-side-panel"
                    className={iconButton}
                  >
                    <BookOpen aria-hidden />
                  </ToolbarButton>
                )}
                {pinThread}
                {!empty && !railOpen && (
                  <ToolbarButton onClick={newChat} title={`New chat (${newChatShortcut})`} aria-label="New chat" data-testid="ask-header-new-chat" className={iconButton}>
                    <SquarePen aria-hidden />
                  </ToolbarButton>
                )}
              </div>
            </header>
          ) : (
          <Toolbar
            className="ask-bar"
            title="Ask"
            pin={false}
            actions={
              <>
                {pinThread}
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
          )}
          {/* relative: the thread's screen-reader lines (absolute) belong to this scroller, so they
              never stretch the page under it and make it scroll as a whole on a phone */}
          <div
            ref={scroller}
            className="ask-thread-scroll relative min-h-0 flex-1 overflow-y-auto scroll-pb-44"
            onScroll={(e) => {
              const el = e.currentTarget;
              (el.closest(".ask-main") as HTMLElement | null)?.toggleAttribute("data-scrolled", el.scrollTop > 24);
              // following while at the bottom or at (or under) where the follow holds the
              // newest question; scrolled up past it, the reader is reading and is left there
              stickToBottomRef.current =
                el.scrollHeight - el.scrollTop - el.clientHeight < 140 || el.scrollTop >= followTargetOf(el, lastTurn.current) - 140;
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
                  heading={desktop ? "h2" : "h1"}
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
                  "min-w-0 space-y-8 pt-6 pb-44 lg:pb-3",
                )}
                aria-live="off"
              >
                {!desktop && <h1 className="sr-only">Ask</h1>}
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
                    <div className={cn("group/q relative flex flex-col items-stretch", streamColumn)}>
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
                          align="end"
                          testId="turn-attachments"
                          className={showQuestionHeading ? "mb-2" : undefined}
                        />
                      )}
                      {showQuestionHeading && editingTurn === t.id ? (
                        <QuestionEditor
                          text={displayQ}
                          onCancel={() => setEditingTurn(null)}
                          onSave={(text) => {
                            setEditingTurn(null);
                            dispatchAsk("submit", text, [], []);
                          }}
                        />
                      ) : showQuestionHeading && (
                        <h2
                          className="ask-q break-words"
                          data-testid="user-question"
                        >
                          {displayQ}
                        </h2>
                      )}
                      {showQuestionHeading && editingTurn !== t.id && (
                        <AskQuestionActions text={displayQ} onEdit={busy ? undefined : () => setEditingTurn(t.id)} />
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
                        onOpenArtifact={openArtifact}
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
              ref={dock}
              data-floating={floating || undefined}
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
                        {/* the same count as the progress list's "N steps" (one definition) */}
                        {progressSteps(latestTurn).length > 1 && (
                          <span className="shrink-0 text-[11px] text-muted tabular-nums" data-testid="ask-streaming-step">
                            Step {progressSteps(latestTurn).length}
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
        {activeArtifact && split && (
          <AskSplitPanel title={activeArtifact.title}>
            <AskSidePanelContent
              key={activeArtifact.id}
              artifact={activeArtifact}
              threadFiles={sessionFiles}
              onOpenFile={openArtifact}
              onClose={() => setActiveArtifact(null)}
            />
          </AskSplitPanel>
        )}
      </div>
      {activeArtifact && reading && (
        <AskReader
          title={activeArtifact.kind === "context" && activeArtifact.context ? undefined : activeArtifact.title}
          onReturn={() => setActiveArtifact(null)}
        >
          <AskSidePanelContent artifact={activeArtifact} threadFiles={sessionFiles} onOpenFile={openArtifact} />
        </AskReader>
      )}
    </div>
  );
}


/** The composer's unsent question, kept per chat (`<key>:<conversation>`, a new chat `<key>:new`). */
const DRAFT_KEY = "plx.ask.draft";
const LEGACY_DRAFT_KEY = "plx.ask.draft";

export default function AskPage() {
  return (
    <Suspense fallback={null}>
      <AskWorkspace.Provider value><Ask /></AskWorkspace.Provider>
    </Suspense>
  );
}
