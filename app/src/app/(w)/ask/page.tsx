"use client";

import dynamic from "next/dynamic";
import { cellText, colLabel, formatCellValue, isHiddenColumn, isIdColumn, isMonthStartColumn, RecordCell, stripFocusPrefix } from "@/components/answer-format";
import { ArrowUp, BarChart3, Check, Clock, Code2, Copy, Download, FileText, MessagesSquare, PanelLeftOpen, PanelRightClose, PanelRightOpen, Pin, SquarePen, Table2, X } from "@/lib/icons";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AnswerCard, isSimple } from "@/components/answer-card";
import { AnswerCharts, pinChartSpec } from "@/components/answer-chart";
import { AskBox, type Pin as AskPin } from "@/components/ask-box";
import { type AskOptionalityState } from "@/components/ask-command-bar";
import { AskChatList } from "@/components/ask-chats";
import { AskPortCard } from "@/components/ask-port-card";
import { ASK_SPACES, AskStart, spaceById, type AskSpaceId } from "@/components/ask-start";
import {
  ALL_MCP_SOURCE_IDS,
  ASK_MODES,
  DEPARTMENT_SKILLS,
  DISPLAY_FORMATS,
  expandCommandPrompt,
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
import { saveCsv } from "@/components/charts/export";
import { artifactsFromAnswer, type CanvasArtifact } from "@/components/simple-answer";

const AskNote = dynamic(() => import("@/components/ask-note").then((m) => m.AskNote));
const ClarifyPart = dynamic(() => import("@/components/clarify-part").then((m) => m.ClarifyPart));
const ExcelExportButton = dynamic(() => import("@/components/excel-export-button").then((m) => m.ExcelExportButton));
import { PageIntro } from "@/components/ui/page-intro";
import { ErrorNotice } from "@/components/ui/notice";
import { SafeBoundary } from "@/components/ui/safe-boundary";
import { Sheet } from "@/components/ui/sheet";
import { SidebarPinButton } from "@/components/ui/sidebar-pin-button";
import { Toolbar, ToolbarButton } from "@/components/ui/toolbar";
import { cn } from "@/lib/cn";
import { formatDate, plural } from "@/lib/format";
import { useShortcut } from "@/lib/platform";
import { takePending } from "@/lib/pending";
import { askUrlKey, conversationOf, lastActiveAskId, useThread, type AskRunExtra } from "@/lib/thread";
import { askOptionality, getWorkThread, saveInsight } from "@/lib/api";
import { FINAL_ERRORS, plainError } from "@/lib/errors";
import type { Answer, AskChat } from "@/lib/types";

/** Clean centered reading measure for simple Ask conversations and composer; full-rail cards expand only when needed. */
const READING_FRAME = "ask-frame mx-auto w-full max-w-[880px] px-4 sm:px-6";
const FULL_FRAME = "mx-auto w-full max-w-[1048px] px-4 sm:px-8";
const FULL_COLUMN = "xl:pr-[296px]";

const PANEL_BTN =
  "inline-flex h-7 items-center gap-1.5 rounded-lg border border-border bg-bg px-2.5 text-[12px] font-medium text-fg transition-all duration-150 hover:border-border-strong hover:bg-surface-2 active:scale-[0.98] disabled:opacity-50 cursor-pointer";

const KIND_META = {
  chart: { label: "Chart", icon: BarChart3 },
  table: { label: "Table", icon: Table2 },
  document: { label: "Document", icon: FileText },
} as const;

function AskSidePanelContent({ artifact, onClose }: { artifact: CanvasArtifact; onClose?: () => void }) {
  const [showSql, setShowSql] = useState(false);
  const [copiedSql, setCopiedSql] = useState(false);
  const [pinState, setPinState] = useState<"idle" | "saving" | "pinned" | "failed">("idle");
  const [pinError, setPinError] = useState("");
  const tableScrollRef = useRef<HTMLDivElement>(null);
  const [canScrollRight, setCanScrollRight] = useState(false);

  const syncTableScroll = useCallback(() => {
    const el = tableScrollRef.current;
    if (!el) {
      setCanScrollRight(false);
      return;
    }
    setCanScrollRight(el.scrollWidth - el.clientWidth - el.scrollLeft > 4);
  }, []);

  useEffect(() => {
    setShowSql(false);
    setCopiedSql(false);
    setPinState("idle");
    setPinError("");
  }, [artifact.id]);

  useEffect(() => {
    const el = tableScrollRef.current;
    if (!el) {
      setCanScrollRight(false);
      return;
    }
    syncTableScroll();
    if (typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(syncTableScroll);
    ro.observe(el);
    return () => ro.disconnect();
  }, [artifact.id, artifact.kind, syncTableScroll]);

  const meta = KIND_META[artifact.kind];
  const Icon = meta.icon;
  const pinnableChart = (artifact.charts ?? []).find((c) => !!c.sql);
  const sqlItems: { label: string; sql: string }[] = [];
  const seenSql = new Set<string>();
  for (const c of artifact.charts ?? []) {
    if (c.sql && !seenSql.has(c.sql)) {
      seenSql.add(c.sql);
      sqlItems.push({ label: c.title || artifact.title, sql: c.sql });
    }
  }
  if (artifact.table?.sql && !seenSql.has(artifact.table.sql)) {
    seenSql.add(artifact.table.sql);
    sqlItems.push({ label: artifact.title, sql: artifact.table.sql });
  }
  for (const t of artifact.cited ?? []) {
    if (t.query && !seenSql.has(t.query)) {
      seenSql.add(t.query);
      sqlItems.push({ label: t.about, sql: t.query });
    }
  }

  const exportTables = artifact.table
    ? [
        {
          title: artifact.title,
          columns: artifact.table.head,
          rows: artifact.table.rows,
          sql: artifact.table.sql ?? null,
          as_of: artifact.table.asOf ?? null,
          total_rows: artifact.table.totalRows ?? artifact.table.rows.length,
          records: artifact.table.totalRows ?? artifact.table.rows.length,
          truncated: Boolean(artifact.table.truncated),
        },
      ]
    : (artifact.cited ?? []).map((t) => ({
        title: t.about,
        columns: t.columns,
        rows: t.rows,
        sql: t.query ?? null,
        as_of: t.as_of ?? null,
        total_rows: t.records,
        records: t.records,
        truncated: t.rows.length < t.records,
      }));

  const handlePin = async () => {
    if (!pinnableChart?.sql || pinState === "saving") return;
    setPinState("saving");
    setPinError("");
    try {
      await saveInsight({
        title: (pinnableChart.title || artifact.question).slice(0, 160) || "Pinned chart",
        question: artifact.question.slice(0, 2000),
        sql: pinnableChart.sql,
        chart: pinChartSpec(pinnableChart),
        schedule: "",
        notify: "never",
      });
      setPinState("pinned");
    } catch (err) {
      setPinError(plainError(err));
      setPinState("failed");
    }
  };

  return (
    <div className="flex min-h-0 flex-1 flex-col bg-bg-subtle">
      <div className="flex shrink-0 items-start justify-between gap-3 border-b border-border px-4 py-3">
        <div className="flex min-w-0 items-start gap-2.5">
          <span className="artifact-glyph mt-0.5" aria-hidden>
            <Icon className="size-[18px]" strokeWidth={2.2} />
          </span>
          <div className="min-w-0">
            <div className="flex items-start gap-2">
              <h2 className="line-clamp-2 text-[15px] leading-5 font-semibold text-fg">
                {artifact.title ? artifact.title[0].toUpperCase() + artifact.title.slice(1) : artifact.title}
              </h2>
              <span className="mt-0.5 shrink-0 rounded-md bg-surface-2 px-1.5 py-0.5 text-[11.5px] font-medium text-muted">
                {meta.label}
              </span>
            </div>
            <p className="truncate text-[12px] leading-4 text-muted">{artifact.subtitle}</p>
          </div>
        </div>
        {onClose && (
          <button
            type="button"
            onClick={onClose}
            aria-label="Close side panel"
            title="Close side panel"
            data-testid="close-side-panel"
            className="inline-flex size-7 shrink-0 items-center justify-center rounded-lg text-muted transition-colors hover:bg-surface-2 hover:text-fg cursor-pointer"
          >
            <X className="size-4" strokeWidth={2} aria-hidden />
          </button>
        )}
      </div>

      <div className="flex shrink-0 flex-wrap items-center gap-1.5 border-b border-border/80 bg-surface/50 px-4 py-2" data-testid="side-panel-actions">
        {sqlItems.length > 0 && (
          <button
            type="button"
            onClick={() => setShowSql((v) => !v)}
            aria-expanded={showSql}
            data-testid="side-panel-sql-btn"
            className={cn(PANEL_BTN, showSql && "border-accent/40 bg-accent-soft text-accent")}
          >
            <Code2 className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
            <span>{showSql ? "Hide SQL" : "Show SQL"}</span>
          </button>
        )}
        {(exportTables.length > 0 || (artifact.charts ?? []).length > 0) && (
          <ExcelExportButton
            title={artifact.title || artifact.question}
            label="Export Excel"
            className={PANEL_BTN}
            req={() => ({
              title: artifact.title || artifact.question,
              summary: artifact.summary ?? "",
              tables: exportTables,
              charts: artifact.charts ?? [],
            })}
          />
        )}
        {pinnableChart && (
          pinState === "pinned" ? (
            <Link
              href="/insights"
              data-testid="side-panel-pin-done"
              className="inline-flex h-7 items-center gap-1.5 rounded-lg border border-ok-line bg-ok-soft px-2.5 text-[12px] font-medium text-ok hover:opacity-85"
            >
              <Check className="size-3.5 shrink-0" strokeWidth={2.2} aria-hidden />
              <span>Pinned to Dashboard</span>
            </Link>
          ) : (
            <button
              type="button"
              onClick={() => void handlePin()}
              disabled={pinState === "saving"}
              data-testid="side-panel-pin-btn"
              className={PANEL_BTN}
            >
              <Pin className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
              <span>{pinState === "saving" ? "Pinning" : "Pin to Dashboard"}</span>
            </button>
          )
        )}
        {pinState === "failed" && pinError && (
          <span className="text-[12px] text-late" role="alert">
            {pinError}
          </span>
        )}
      </div>

      <div className="min-h-0 flex-1 space-y-4 overflow-y-auto p-4">
        {showSql && sqlItems.length > 0 && (
          <div className="space-y-2 rounded-xl border border-border bg-bg p-3 plx-panel-animate" data-testid="side-panel-sql">
            <div className="flex items-center justify-between gap-2">
              <span className="text-[11px] font-semibold uppercase tracking-[0.04em] text-faint">SQL query</span>
              <button
                type="button"
                onClick={() => {
                  const full = sqlItems.map((s) => s.sql).join("\n\n");
                  if (typeof navigator !== "undefined" && navigator.clipboard) {
                    void navigator.clipboard.writeText(full).then(() => {
                      setCopiedSql(true);
                      setTimeout(() => setCopiedSql(false), 1800);
                    });
                  }
                }}
                className="inline-flex h-6 items-center gap-1 rounded-md px-2 text-[11.5px] font-medium text-muted hover:bg-hover hover:text-fg cursor-pointer"
              >
                {copiedSql ? <Check className="size-3 text-ok" strokeWidth={2.2} aria-hidden /> : <Copy className="size-3" strokeWidth={2} aria-hidden />}
                <span>{copiedSql ? "Copied" : "Copy"}</span>
              </button>
            </div>
            {sqlItems.map((item, idx) => (
              <div key={idx} className="space-y-1">
                {sqlItems.length > 1 && <p className="text-[11.5px] font-medium text-muted">{item.label}</p>}
                <pre className="overflow-x-auto whitespace-pre-wrap rounded-lg border border-border bg-surface/60 p-2.5 font-mono text-[11.5px] leading-5 text-fg">
                  {item.sql}
                </pre>
              </div>
            ))}
          </div>
        )}

        {artifact.kind === "chart" && artifact.charts && artifact.charts.length > 0 && (
          <div className="rounded-xl border border-border bg-bg p-4">
            <AnswerCharts charts={artifact.charts} question={artifact.question} caption={false} hideFooter />
          </div>
        )}

        {artifact.kind === "table" && artifact.table && (() => {
          const keepCols = artifact.table.head
            .map((h, idx) => (isHiddenColumn(h, artifact.table!.rows, idx) ? -1 : idx))
            .filter((idx) => idx >= 0);
          const visibleIndices = keepCols.length > 0 ? keepCols : artifact.table.head.map((_, idx) => idx);
          const visibleHead = visibleIndices.map((idx) => artifact.table!.head[idx]);
          const visibleRows = artifact.table.rows.map((r) => visibleIndices.map((idx) => r[idx] ?? null));
          const monthCols = visibleHead.map((h, j) => isMonthStartColumn(h, visibleRows, j));
          return (
            <div className="space-y-2.5 rounded-xl border border-border bg-bg p-3.5">
              <div className="flex items-center justify-between gap-2 text-[12px] text-muted">
                <span className="tabular-nums">
                  {plural(visibleRows.length, "row")}
                  {artifact.table.asOf ? ` · as of ${formatDate(artifact.table.asOf)}` : ""}
                  {canScrollRight ? " · Scroll for more columns" : ""}
                </span>
                <button
                  type="button"
                  onClick={() => saveCsv(visibleHead, visibleRows, artifact.title)}
                  className="inline-flex h-7 items-center gap-1.5 rounded-md px-2 text-[12px] font-medium text-muted hover:bg-hover hover:text-fg cursor-pointer"
                >
                  <Download className="size-3.5" strokeWidth={2} aria-hidden />
                  <span>CSV</span>
                </button>
              </div>
              <div
                ref={tableScrollRef}
                onScroll={syncTableScroll}
                data-testid="side-panel-table-scroll"
                className={cn(
                  "max-h-[60vh] overflow-auto overscroll-x-contain rounded-lg border border-border",
                  canScrollRight && "cat-tabs",
                )}
              >
                <table className="w-full border-collapse text-left text-[13px] [overflow-wrap:normal]">
                  <thead className="sticky top-0 bg-surface">
                    <tr className="border-b border-border-strong">
                      {visibleHead.map((h, i) => (
                        <th key={i} className="whitespace-nowrap px-3 py-2 text-[12px] font-medium text-muted">
                          {colLabel(h)}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {visibleRows.map((r, i) => (
                      <tr key={i} className="border-b border-border/60 last:border-0 hover:bg-hover/40">
                        {visibleHead.map((h, j) => {
                          const raw = (r[j] ?? "").replace(/\*\*/g, "");
                          const isId = isIdColumn(h);
                          const v = isId
                            ? cellText(raw)
                            : formatCellValue(raw, h, { monthOnly: monthCols[j] });
                          return (
                            <td
                              key={j}
                              title={v.length > 32 ? v : undefined}
                              className="max-w-[240px] truncate whitespace-nowrap px-3 py-2 align-middle text-fg tabular-nums"
                            >
                              {isId && v ? <RecordCell value={v} kind={colLabel(h)} /> : (v || "-")}
                            </td>
                          );
                        })}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          );
        })()}

        {artifact.kind === "document" && artifact.documents && artifact.documents.length > 0 && (
          <div className="space-y-3">
            {artifact.documents.map((d) => (
              <div key={d.download_url} className="space-y-3 rounded-xl border border-border bg-bg p-4">
                <div className="flex items-center justify-between gap-3">
                  <div className="min-w-0">
                    <p className="truncate text-[14px] font-semibold text-fg">{d.name}</p>
                    <p className="text-[12px] text-muted">{Math.max(1, Math.round(d.size / 1024))} KB</p>
                  </div>
                  <a
                    href={d.download_url}
                    download={d.name}
                    className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-lg bg-fg px-3 text-[12px] font-medium text-bg hover:opacity-90"
                  >
                    <Download className="size-3.5" strokeWidth={2} aria-hidden />
                    <span>Download</span>
                  </a>
                </div>
                {(d.changes ?? []).length > 0 && (
                  <div className="space-y-1.5 border-t border-border pt-3 text-[12.5px]">
                    <p className="text-[11px] font-semibold uppercase tracking-[0.04em] text-faint">
                      {(d.changes ?? []).length === 1 ? "1 revision" : `${(d.changes ?? []).length} revisions`}
                    </p>
                    <ol className="space-y-1">
                      {(d.changes ?? []).map((c, idx) => (
                        <li key={idx}>
                          <span className="text-muted">{c.field}: </span>
                          {c.before && <del className="text-late">{c.before}</del>}
                          {c.before && c.after && " "}
                          {c.after && <ins className="text-ok no-underline">{c.after}</ins>}
                        </li>
                      ))}
                    </ol>
                  </div>
                )}
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

const MODE_ID_SET = new Set<string>(ASK_MODES.map((m) => m.id));
const FORMAT_ID_SET = new Set<string>(DISPLAY_FORMATS.map((f) => f.id));
const SOURCE_ID_SET = new Set<string>(ALL_MCP_SOURCE_IDS);

function parseOptionalityParams(params: { get(k: string): string | null }): AskOptionalityState {
  const modeRaw = params.get("mode")?.trim() ?? "";
  const formatRaw = params.get("format")?.trim() ?? "";
  const sourcesRaw = params.get("sources")?.trim() ?? "";
  const skillRaw = params.get("skill")?.trim() ?? "";
  const mode = (MODE_ID_SET.has(modeRaw) ? modeRaw : "auto") as AskModeId;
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
    const mode = typeof row.mode === "string" && MODE_ID_SET.has(row.mode) ? (row.mode as AskModeId) : "auto";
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
  const [panelWidth, setPanelWidth] = useState(480);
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

  // "Continue" from the work log: the session's turns as they were answered; a follow-up
  // carries their history and conversation id like any other. When the conversation is
  // already live in the client store (e.g. clicking away and back), switch to it immediately
  // without refetching or interrupting its stream.
  const resumeId = params.get("c");
  const resumed = useRef<string | null>(null);
  // a conversation that could not be opened says so, with a way to try again (never a blank page)
  const [resumeFailed, setResumeFailed] = useState<string | null>(null);
  const [resumeTry, setResumeTry] = useState(0);
  const selectRef = useRef(select);
  selectRef.current = select;
  useEffect(() => {
    const key = `${resumeId}#${resumeTry}`;
    if (!resumeId || q || resumed.current === key) return;
    resumed.current = key;
    setResumeFailed(null);
    if (typeof selectRef.current === "function" && selectRef.current(resumeId)) return;
    const c = new AbortController();
    let settled = false;
    getWorkThread(`ask:${resumeId}`, c.signal)
      .finally(() => {
        settled = true;
      })
      .then((t) =>
        seed(
          (t.resume.turns ?? []).map((x) => ({ question: x.question, answer: (x.answer ?? null) as unknown as Answer | null, withheld: x.withheld })),
          { conversationId: resumeId, activeRun: t.resume.active_run ?? null },
        ),
      )
      .catch((err) => {
        // say why (gone, not yours, the server failed), never only "couldn't be opened"
        if (!c.signal.aborted) setResumeFailed(plainError(err));
      });
    return () => {
      c.abort();
      // an aborted read (strict mode, a new address) is read again on the next run
      if (!settled && resumed.current === key) resumed.current = null;
    };
  }, [resumeId, resumeTry, q, seed]);

  // After a full browser reload on /ask (no ?c= or ?q=), reattach to the last active
  // conversation if the server still has it running or already saved its finished answer.
  const reloadedRef = useRef(false);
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
        const prior = (t.resume.turns ?? []).map((x) => ({
          question: x.question,
          answer: (x.answer ?? null) as unknown as Answer | null,
          withheld: x.withheld,
        }));
        if (prior.length > 0 || t.resume.active_run) {
          seed(prior, { conversationId: savedId, activeRun: t.resume.active_run ?? null });
        }
      })
      .catch(() => undefined);
    return () => c.abort();
  }, [resumeId, q, turns.length, seed]);

  const { shortcut } = useShortcut();

  // the chat open now: the live store's conversation, else the answered one or ?c=
  const liveConversationId = conversationId ?? conversationOf(turns);
  const current = liveConversationId ?? resumeId;

  // Keep the browser URL synchronized to ?c=<id> once a live conversation has an ID so reloading preserves it.
  useEffect(() => {
    if (!liveConversationId || turns.length === 0 || typeof window === "undefined") return;
    resumed.current = `${liveConversationId}#${resumeTry}`;
    const nextUrl = `/ask?c=${encodeURIComponent(liveConversationId)}`;
    const curParams = new URLSearchParams(window.location.search);
    if (curParams.get("c") !== liveConversationId || curParams.has("q") || curParams.has("port")) {
      window.history.replaceState(window.history.state, "", nextUrl);
    }
  }, [liveConversationId, turns.length, resumeTry]);

  // Reset scroll position to top when switching or initially loading an existing chat;
  // auto-scroll smoothly to latest turn on follow-ups and stay gently pinned while streaming
  // unless the user manually scrolls up.
  const prevChatIdRef = useRef<string | null>(current ?? null);
  const prevTurnsLenRef = useRef<number>(turns.length);
  const stickToBottomRef = useRef<boolean>(true);
  const streamScrollRafRef = useRef<number>(0);

  useEffect(() => {
    const prevId = prevChatIdRef.current;
    const prevLen = prevTurnsLenRef.current;
    prevChatIdRef.current = current ?? null;
    prevTurnsLenRef.current = turns.length;
    if (prevId !== (current ?? null)) {
      stickToBottomRef.current = true;
      if (scroller.current) scroller.current.scrollTop = 0;
      setActiveArtifact(null);
      return;
    }
    if (prevLen === 0 && turns.length > 0) {
      stickToBottomRef.current = true;
      if (scroller.current) scroller.current.scrollTop = 0;
      return;
    }
    if (queued.length > 0) {
      lastQueued.current?.scrollIntoView({ block: "nearest", behavior: "smooth" });
    } else if (prevLen > 0 && turns.length > prevLen) {
      stickToBottomRef.current = true;
      lastTurn.current?.scrollIntoView({ block: "start", behavior: "smooth" });
    }
  }, [current, turns.length, queued.length]);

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

  const empty = turns.length === 0;
  const resuming = Boolean(resumeId && !resumeFailed && !q && empty);
  const [chatsOpen, setChatsOpen] = useState(false);
  const [isCompactViewport, setIsCompactViewport] = useState(false);
  const [railOpen, setRailOpen] = useState(true);
  // the chat list steps aside while a side panel is open (the thread keeps its width) and comes back after,
  // but never auto-re-expands below 1200px so compact viewports keep full reading room
  const railBefore = useRef<boolean | null>(null);
  useEffect(() => {
    if (activeArtifact && railBefore.current === null) {
      railBefore.current = railOpen;
      setRailOpen(false);
    }
    if (!activeArtifact && railBefore.current !== null) {
      const shouldRestore = railBefore.current && !isCompactViewport && (typeof window === "undefined" || window.innerWidth >= 1200);
      if (shouldRestore) setRailOpen(true);
      railBefore.current = null;
    }
  }, [activeArtifact, isCompactViewport]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return;
    const mq = window.matchMedia("(max-width: 1199px)");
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

  // Drag resize for the desktop Split Canvas Panel.
  useEffect(() => {
    const onMove = (e: PointerEvent) => {
      if (!resizing.current) return;
      const maxWidth = Math.min(640, Math.floor(window.innerWidth * 0.42));
      const next = Math.min(maxWidth, Math.max(340, window.innerWidth - e.clientX));
      setPanelWidth(next);
    };
    const onUp = () => {
      resizing.current = false;
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    return () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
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
    reset();
    started.current = null;
    handledPortRef.current = null;
    if (ported) clearAskPort(ported.id);
    setPorted(null);
    setPortPrefill(null);
    setChatsOpen(false);
    setActiveArtifact(null);
    router.replace("/ask");
  }, [ported, reset, router]);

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

  const liveChats = useMemo<AskChat[]>(() => {
    if (!liveConversationId || turns.length === 0) return [];
    const firstRaw = stripPortedContextPrefix(turns[0]?.question || "").cleanQuestion;
    const firstTitle = stripFocusPrefix(firstRaw).text || firstRaw || "New chat";
    return [
      {
        conversation_id: liveConversationId,
        title: firstTitle,
        named: false,
        pinned: false,
        questions: turns.length,
        last_at: new Date().toISOString(),
        running: busy,
      },
    ];
  }, [liveConversationId, turns, busy]);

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

  const dispatchAsk = (
    action: "submit" | "queue" | "steer",
    question: string,
    pins: AskPin[],
    files: Attachment[],
    opts?: { deep?: boolean },
  ) => {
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
              ? `Ask about ${ported.title}, @ for customers, POs, or orders, / for commands...`
              : turns.length
                ? `Ask a follow-up${activeSpace.id !== "all" ? ` in ${activeSpace.label}` : ""}`
                : activeSpace.id !== "all"
                  ? `Ask ${activeSpace.label}, @ for customers, POs, or orders, / for commands...`
                  : "Ask a question, @ for customers, POs, or orders, / for commands..."
      }
    />
  );

  return (
    <div className="flex h-[calc(100dvh-20px)] max-h-[calc(100dvh-20px)] min-h-0 flex-1 flex-col overflow-hidden bg-bg" data-own-scroll>
      <Sheet open={chatsOpen} onOpenChange={setChatsOpen} title="Chats" bodyClassName="p-0">
        <AskChatList current={current} liveChats={liveChats} refreshKey={`${current}#${answered}#${busy ? 1 : 0}`} onNew={newChat} className="h-full" />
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
              refreshKey={`${current}#${answered}#${busy ? 1 : 0}`}
              onNew={newChat}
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
                {!empty && (
                  <ToolbarButton onClick={newChat} title="New chat" aria-label="New chat" className="md:hidden">
                    <SquarePen strokeWidth={2} aria-hidden />
                  </ToolbarButton>
                )}
              </>
            }
          />
          {/* relative: the thread's screen-reader lines (absolute) belong to this scroller, so they
              never stretch the page under it and make it scroll as a whole on a phone */}
          <div
            ref={scroller}
            className="relative min-h-0 flex-1 overflow-y-auto"
            onScroll={(e) => {
              const el = e.currentTarget;
              (el.closest(".ask-main") as HTMLElement | null)?.toggleAttribute("data-scrolled", el.scrollTop > 24);
              stickToBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 140;
            }}
          >
            {resuming ? (
              <div className={cn(READING_FRAME, "space-y-4 pt-8 pb-8")} aria-busy="true" aria-label="Opening conversation" data-testid="ask-resuming">
                <div className="ml-auto h-9 w-2/3 max-w-[360px] rounded-2xl bg-surface-2/80 skeleton-shimmer" />
                <div className="space-y-2.5 pt-2">
                  <div className="h-4 w-5/6 rounded bg-surface-2/80 skeleton-shimmer" />
                  <div className="h-4 w-3/4 rounded bg-surface-2/70 skeleton-shimmer" />
                  <div className="h-4 w-2/3 rounded bg-surface-2/60 skeleton-shimmer" />
                </div>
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
                  "space-y-8 pt-6",
                  activeClarify || ported ? "pb-80" : "pb-72",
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
                      "ask-turn-enter scroll-mt-24 space-y-6",
                      i > 0 && "border-t border-border/60 pt-8",
                      i === turns.length - 1 && turns.length > 1 && queued.length === 0 && "min-h-[calc(100dvh-280px)]",
                    )}
                  >
                    <div className={cn("flex flex-col items-end", streamColumn)}>
                      {spaceBadge && (
                        <span
                          className="mb-1.5 inline-flex items-center rounded-md border border-border bg-surface px-2 py-0.5 text-[11px] font-medium text-muted"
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
                      {showQuestionHeading && (
                        <h2
                          className="ask-q max-w-[85%] break-words"
                          data-testid="user-question"
                        >
                          {displayQ}
                        </h2>
                      )}
                    </div>
                    <SafeBoundary label="Answer" resetKey={t.id}>
                      <AnswerCard
                        turn={t}
                        onRetry={() => retry(t)}
                        onPick={busy ? undefined : (c) => run(`I mean ${c.label}`, c.object_id, undefined, [], {}, spaceOpts)}
                        onAsk={busy ? undefined : (next) => followUp(next, t)}
                        onInstruct={busy ? undefined : (next, extra) => run(next, extra.object_id ?? undefined, extra.source ?? undefined, [], { context: extra.context, mode: extra.mode, instruction: extra.instruction }, spaceOpts)}
                        onClarify={busy ? undefined : (words, reply) => run(words, undefined, undefined, [], { clarified: reply }, spaceOpts)}
                        onDeeper={busy ? undefined : () => deeper(t)}
                        onOpenArtifact={setActiveArtifact}
                        activeArtifactId={activeArtifact?.id ?? null}
                        noteRecord={t.request?.objectId ?? scope ?? undefined}
                        showNote
                        hideClarify={activeClarify?.answer_id === t.answer?.answer_id && i === turns.length - 1}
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
          {!empty && (
            <div className="ask-dock" data-testid="composer-dock">
              <div className={streamFrame}>
                <div className={cn("space-y-2.5", streamColumn)}>
                  {busy && latestTurn && (latestTurn.phase === "thinking" || latestTurn.phase === "streaming") && (
                    <div className="flex justify-center">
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
        {!empty && activeArtifact && !isCompactViewport && (
          <>
            <div
              role="separator"
              aria-orientation="vertical"
              aria-label="Resize side panel"
              onPointerDown={() => {
                resizing.current = true;
              }}
              className="hidden w-1 shrink-0 cursor-col-resize bg-border/60 transition-colors hover:bg-accent/60 xl:block"
            />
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
