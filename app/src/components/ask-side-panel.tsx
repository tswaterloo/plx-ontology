"use client";

import dynamic from "next/dynamic";
import Link from "next/link";
import { createPortal } from "react-dom";
import { useCallback, useEffect, useRef, useState } from "react";
import { cellText, colLabel, formatCellValue, isHiddenColumn, isIdColumn, isMonthStartColumn, RecordCell } from "@/components/answer-format";
import { AnswerCharts } from "@/components/answer-chart";
import type { GalleryArtifact } from "@/components/artifacts/artifacts-studio";
import { pinChartSpec, type CanvasArtifact } from "@/components/ask-answer-helpers";
import { saveCsv } from "@/components/charts/export";
import { SpreadsheetPreview } from "@/components/spreadsheet-preview";
import { getSharePointFolders, reportHref, saveInsight, type SharePointFolderInfo } from "@/lib/api";
import { cn } from "@/lib/cn";
import { plainError } from "@/lib/errors";
import { formatDate, plural, safeHref } from "@/lib/format";
import { BarChart3, Check, Code2, Copy, Download, Ellipsis, FileSpreadsheet, FileText, FolderUp, Maximize2, Pin, Table2, X } from "@/lib/icons";

const ExcelExportButton = dynamic(() => import("@/components/excel-export-button").then((m) => m.ExcelExportButton));
const SharePointUploadPopover = dynamic(() =>
  import("@/components/artifacts/sharepoint-upload-popover").then((m) => m.SharePointUploadPopover),
);

const FILE_ID_RE = /\/api\/instruct\/files\/(f_[0-9a-f]{24})(?:\?|$)/;

function extractFileId(downloadUrl: string): string | null {
  const m = FILE_ID_RE.exec(downloadUrl || "");
  return m ? m[1] : null;
}

function isSpreadsheetDoc(name: string, kind?: string): boolean {
  const k = (kind || "").toLowerCase();
  if (k === "xlsx" || k === "csv") return true;
  return /\.(xlsx|csv)$/i.test(name || "");
}

function docBadgeType(name: string, kind?: string): GalleryArtifact["type"] {
  const k = (kind || "").toLowerCase();
  if (k === "xlsx" || k === "csv" || /\.(xlsx|csv)$/i.test(name || "")) return "Sheet";
  if (k === "pptx" || /\.pptx$/i.test(name || "")) return "Slides";
  return "Doc";
}

function docUploadFormat(name: string, kind?: string): string {
  const k = (kind || "").toLowerCase();
  if (k === "csv" || /\.csv$/i.test(name || "")) return "csv";
  if (k === "xlsx" || /\.xlsx$/i.test(name || "")) return "xlsx";
  if (k === "pptx" || /\.pptx$/i.test(name || "")) return "pptx";
  if (k === "pdf" || /\.pdf$/i.test(name || "")) return "pdf";
  return "docx";
}

const PANEL_BTN =
  "inline-flex h-7 items-center gap-1.5 rounded-lg border border-border bg-bg px-2 text-[12px] font-medium text-fg transition-all duration-150 hover:border-border-strong hover:bg-surface-2 active:scale-[0.98] disabled:opacity-50 cursor-pointer";

const ICON_BTN =
  "inline-flex size-7 shrink-0 items-center justify-center rounded-lg text-muted transition-colors hover:bg-surface-2 hover:text-fg cursor-pointer";

const KIND_META = {
  chart: { label: "Chart", icon: BarChart3 },
  table: { label: "Table", icon: Table2 },
  document: { label: "Document", icon: FileText },
} as const;

export function AskSidePanelContent({
  artifact,
  onClose,
  inLightbox = false,
}: {
  artifact: CanvasArtifact;
  onClose?: () => void;
  inLightbox?: boolean;
}) {
  const [showSql, setShowSql] = useState(false);
  const [moreOpen, setMoreOpen] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [sheetCount, setSheetCount] = useState<number | null>(null);
  const [sqlCopyState, setSqlCopyState] = useState<"idle" | "copied" | "failed">("idle");
  const [pinState, setPinState] = useState<"idle" | "saving" | "pinned" | "failed">("idle");
  const [pinError, setPinError] = useState("");
  const [spUpload, setSpUpload] = useState<{ artifact: GalleryArtifact; defaultFormat: string } | null>(null);
  const [spFolders, setSpFolders] = useState<SharePointFolderInfo[]>([]);
  const spFoldersAbortRef = useRef<AbortController | null>(null);
  const moreRef = useRef<HTMLDivElement>(null);
  const expandBtnRef = useRef<HTMLButtonElement>(null);
  const lightboxRef = useRef<HTMLDivElement>(null);
  const wasExpandedRef = useRef(false);
  const tableScrollRef = useRef<HTMLDivElement>(null);
  const [canScrollRight, setCanScrollRight] = useState(false);

  useEffect(() => {
    return () => {
      spFoldersAbortRef.current?.abort();
    };
  }, []);

  useEffect(() => {
    if (!moreOpen) return;
    const onPointerDown = (e: MouseEvent) => {
      if (moreRef.current && !moreRef.current.contains(e.target as Node)) setMoreOpen(false);
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        setMoreOpen(false);
      }
    };
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown, true);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown, true);
    };
  }, [moreOpen]);

  useEffect(() => {
    if (!expanded) {
      if (wasExpandedRef.current) {
        wasExpandedRef.current = false;
        expandBtnRef.current?.focus();
      }
      return;
    }
    wasExpandedRef.current = true;
    const prevOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    const focusTarget =
      lightboxRef.current?.querySelector<HTMLElement>('[data-testid="close-side-panel"]') ??
      lightboxRef.current;
    focusTarget?.focus();
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented) return;
      if (
        lightboxRef.current?.querySelector('[role="menu"]') ||
        document.querySelector('[data-testid="sharepoint-upload-popover"]')
      ) {
        return;
      }
      e.preventDefault();
      setExpanded(false);
    };
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      document.body.style.overflow = prevOverflow;
    };
  }, [expanded]);

  const openSharePointUpload = useCallback(
    (doc: { name: string; kind?: string; download_url: string; size?: number }) => {
      const fid = extractFileId(doc.download_url);
      setSpUpload({
        artifact: {
          id: fid || doc.download_url,
          title: doc.name,
          subtitle: artifact.subtitle || "",
          subtitleParts: artifact.subtitle ? [artifact.subtitle] : [],
          type: docBadgeType(doc.name, doc.kind),
          date: new Date().toISOString(),
          href: doc.download_url,
          openLabel: "Download",
          sourceKind: "chat",
        },
        defaultFormat: docUploadFormat(doc.name, doc.kind),
      });
      if (spFolders.length === 0) {
        spFoldersAbortRef.current?.abort();
        const ctrl = new AbortController();
        spFoldersAbortRef.current = ctrl;
        getSharePointFolders(ctrl.signal)
          .then((res) => {
            if (!ctrl.signal.aborted) setSpFolders(res.folders ?? []);
          })
          .catch(() => undefined);
      }
    },
    [artifact.subtitle, spFolders.length],
  );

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
    setMoreOpen(false);
    setExpanded(false);
    setSheetCount(null);
    setSqlCopyState("idle");
    setPinState("idle");
    setPinError("");
    setSpUpload(null);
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

  const docs = artifact.kind === "document" ? (artifact.documents ?? []) : [];
  const primaryDoc = docs.length === 1 ? docs[0] : null;
  const primaryDocFileId = primaryDoc ? extractFileId(primaryDoc.download_url) : null;
  const primaryIsSpreadsheet = Boolean(primaryDoc && primaryDocFileId && isSpreadsheetDoc(primaryDoc.name, primaryDoc.kind));
  const primaryDownloadHref = primaryDoc ? safeHref(primaryDoc.download_url) : null;

  const meta = KIND_META[artifact.kind];
  const Icon = primaryIsSpreadsheet ? FileSpreadsheet : meta.icon;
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

  const isGeneratedDocument = artifact.kind === "document" && docs.length > 0;
  const showExportExcel =
    !isGeneratedDocument && (exportTables.length > 0 || (artifact.charts ?? []).length > 0);
  const hasMoreMenu = sqlItems.length > 0 || showExportExcel || Boolean(pinnableChart);

  const headerTitle = primaryDoc
    ? primaryDoc.name
    : artifact.title
      ? artifact.title[0].toUpperCase() + artifact.title.slice(1)
      : artifact.title;
  const primarySizeLabel =
    primaryDoc && primaryDoc.size > 0 ? `${Math.max(1, Math.round(primaryDoc.size / 1024))} KB` : "";
  const headerMeta = primaryIsSpreadsheet
    ? [sheetCount ? plural(sheetCount, "sheet") : null, primarySizeLabel || null].filter(Boolean).join(" · ") ||
      artifact.subtitle
    : primaryDoc
      ? primarySizeLabel || artifact.subtitle
      : artifact.subtitle;

  const fullHeightSpreadsheet = Boolean(primaryIsSpreadsheet && primaryDoc && primaryDocFileId);

  const moreMenuNode = hasMoreMenu ? (
    <div ref={moreRef} className={cn("relative", primaryDoc && "ml-auto")}>
      <button
        type="button"
        onClick={() => setMoreOpen((v) => !v)}
        aria-haspopup="menu"
        aria-expanded={moreOpen}
        aria-label="More options"
        title="More options"
        data-testid="side-panel-more-btn"
        className={cn(ICON_BTN, moreOpen && "bg-surface-2 text-fg")}
      >
        <Ellipsis className="size-4" strokeWidth={2} aria-hidden />
      </button>
      {moreOpen && (
        <div
          role="menu"
          data-testid="side-panel-more-menu"
          className="absolute right-0 z-40 mt-1 flex w-48 flex-col gap-0.5 rounded-xl border border-border bg-raised p-1 shadow-pop"
        >
          {showExportExcel && (
            <ExcelExportButton
              title={artifact.title || artifact.question}
              label="Export Excel"
              className="flex w-full items-center gap-2 rounded-md px-2.5 py-1.5 text-left text-[12.5px] font-medium text-fg transition-colors hover:bg-hover cursor-pointer"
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
                onClick={() => setMoreOpen(false)}
                className="flex w-full items-center gap-2 rounded-md px-2.5 py-1.5 text-left text-[12.5px] font-medium text-ok hover:bg-hover"
              >
                <Check className="size-3.5 shrink-0" strokeWidth={2.2} aria-hidden />
                <span>Pinned to Dashboard</span>
              </Link>
            ) : (
              <button
                type="button"
                role="menuitem"
                onClick={() => {
                  setMoreOpen(false);
                  void handlePin();
                }}
                disabled={pinState === "saving"}
                data-testid="side-panel-pin-btn"
                className="flex w-full items-center gap-2 rounded-md px-2.5 py-1.5 text-left text-[12.5px] font-medium text-fg transition-colors hover:bg-hover disabled:opacity-50 cursor-pointer"
              >
                <Pin className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                <span>{pinState === "saving" ? "Pinning" : "Pin to Dashboard"}</span>
              </button>
            )
          )}
          {sqlItems.length > 0 && (
            <button
              type="button"
              role="menuitem"
              onClick={() => {
                setShowSql((v) => !v);
                setMoreOpen(false);
              }}
              aria-expanded={showSql}
              data-testid="side-panel-sql-btn"
              className="flex w-full items-center gap-2 rounded-md px-2.5 py-1.5 text-left text-[12.5px] font-medium text-fg transition-colors hover:bg-hover cursor-pointer"
            >
              <Code2 className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
              <span>{showSql ? "Hide SQL" : "Show SQL"}</span>
            </button>
          )}
        </div>
      )}
    </div>
  ) : null;

  return (
    <div className="flex min-h-0 flex-1 flex-col bg-bg">
      {/* Header: Row 1 gives long filenames full width beside Expand/Close; Row 2 holds primary document actions */}
      <div className="shrink-0 border-b border-border/80 bg-bg px-4 py-2.5">
        <div
          className="flex items-start justify-between gap-2.5"
          data-testid="side-panel-header-row-1"
        >
          <div className="flex min-w-0 flex-1 items-center gap-2.5">
            <Icon
              className={cn("size-4 shrink-0", primaryIsSpreadsheet ? "text-ok" : "text-muted")}
              strokeWidth={2}
              aria-hidden
            />
            <div className="min-w-0 flex-1">
              <h2 className="truncate text-[14px] leading-5 font-semibold text-fg" title={headerTitle}>
                {headerTitle}
              </h2>
              {headerMeta && (
                <p className="truncate text-[11.5px] leading-4 text-muted tabular-nums" data-testid="side-panel-meta">
                  {headerMeta}
                </p>
              )}
            </div>
          </div>
          <div
            className="flex shrink-0 items-center gap-1"
            data-testid={primaryDoc ? "side-panel-window-controls" : "side-panel-actions"}
          >
            {!inLightbox && (
              <button
                ref={expandBtnRef}
                type="button"
                onClick={() => setExpanded(true)}
                aria-label="Expand preview"
                title="Expand preview"
                data-testid="side-panel-expand"
                className={ICON_BTN}
              >
                <Maximize2 className="size-3.5" strokeWidth={2} aria-hidden />
              </button>
            )}
            {!primaryDoc && moreMenuNode}
            {onClose && (
              <button
                type="button"
                onClick={onClose}
                aria-label={inLightbox ? "Close expanded preview" : "Close side panel"}
                title={inLightbox ? "Close expanded preview" : "Close side panel"}
                data-testid="close-side-panel"
                className={ICON_BTN}
              >
                <X className="size-4" strokeWidth={2} aria-hidden />
              </button>
            )}
          </div>
        </div>
        {primaryDoc && (
          <div
            className="mt-2 flex flex-wrap items-center gap-1.5"
            data-testid="side-panel-actions"
          >
            <button
              type="button"
              onClick={() => openSharePointUpload(primaryDoc)}
              data-testid={primaryIsSpreadsheet ? "spreadsheet-save-sharepoint" : "doc-save-sharepoint"}
              title="Save to SharePoint"
              className={PANEL_BTN}
            >
              <FolderUp className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
              <span>Save to SharePoint</span>
            </button>
            {reportHref(primaryDoc.download_url) && (
              <a
                href={reportHref(primaryDoc.download_url) ?? undefined}
                target="_blank"
                rel="noreferrer"
                data-testid="side-panel-report"
                className={PANEL_BTN}
              >
                <span>Open as report</span>
              </a>
            )}
            {primaryDownloadHref && (
              <a
                href={primaryDownloadHref}
                download={primaryDoc.name}
                data-testid="spreadsheet-download"
                className="inline-flex h-7 shrink-0 items-center gap-1.5 rounded-lg bg-fg px-2.5 text-[12px] font-medium text-bg transition-opacity hover:opacity-90"
              >
                <Download className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                <span>Download</span>
              </a>
            )}
            {moreMenuNode}
          </div>
        )}
      </div>

      {pinState === "failed" && pinError && (
        <div className="shrink-0 border-b border-border/60 bg-surface/50 px-4 py-1.5 text-[12px] text-late" role="alert">
          {pinError}
        </div>
      )}

      {showSql && sqlItems.length > 0 && (
        <div className="shrink-0 space-y-2 border-b border-border bg-surface/40 px-4 py-3 plx-panel-animate" data-testid="side-panel-sql">
          <div className="flex items-center justify-between gap-2">
            <span className="text-[11px] font-semibold uppercase tracking-[0.04em] text-faint">SQL query</span>
            <button
              type="button"
              onClick={() => {
                const full = sqlItems.map((s) => s.sql).join("\n\n");
                if (typeof navigator !== "undefined" && navigator.clipboard) {
                  void navigator.clipboard
                    .writeText(full)
                    .then(() => {
                      setSqlCopyState("copied");
                      setTimeout(() => setSqlCopyState("idle"), 1800);
                    })
                    .catch(() => {
                      setSqlCopyState("failed");
                      setTimeout(() => setSqlCopyState("idle"), 2200);
                    });
                } else {
                  setSqlCopyState("failed");
                  setTimeout(() => setSqlCopyState("idle"), 2200);
                }
              }}
              className={cn(
                "inline-flex h-6 items-center gap-1 rounded-md px-2 text-[11.5px] font-medium hover:bg-hover cursor-pointer",
                sqlCopyState === "failed" ? "text-late" : "text-muted hover:text-fg",
              )}
            >
              {sqlCopyState === "copied" ? <Check className="size-3 text-ok" strokeWidth={2.2} aria-hidden /> : <Copy className="size-3" strokeWidth={2} aria-hidden />}
              <span>{sqlCopyState === "copied" ? "Copied" : sqlCopyState === "failed" ? "Copy failed" : "Copy"}</span>
            </button>
          </div>
          {sqlItems.map((item, idx) => (
            <div key={idx} className="space-y-1">
              {sqlItems.length > 1 && <p className="text-[11.5px] font-medium text-muted">{item.label}</p>}
              <pre className="max-h-40 overflow-auto whitespace-pre-wrap rounded-lg border border-border bg-bg p-2.5 font-mono text-[11.5px] leading-5 text-fg">
                {item.sql}
              </pre>
            </div>
          ))}
        </div>
      )}

      {/* Body fills 100% of remaining vertical height — zero dead whitespace below the grid */}
      {fullHeightSpreadsheet && primaryDoc && primaryDocFileId ? (
        <div className="flex min-h-0 flex-1 flex-col">
          <SpreadsheetPreview
            fileId={primaryDocFileId}
            name={primaryDoc.name}
            downloadUrl={primaryDoc.download_url}
            size={primaryDoc.size}
            embedded
            onSheetsLoaded={setSheetCount}
            onSaveToSharePoint={() => openSharePointUpload(primaryDoc)}
          />
          {(primaryDoc.changes ?? []).length > 0 && (
            <details
              data-testid="side-panel-revisions"
              className="group shrink-0 border-t border-border/70 bg-surface/40 px-4 py-2 text-[12px]"
            >
              <summary className="flex cursor-pointer list-none items-center gap-1.5 font-medium text-muted select-none hover:text-fg [&::-webkit-details-marker]:hidden">
                <span>
                  {(primaryDoc.changes ?? []).length === 1
                    ? "1 revision"
                    : `${(primaryDoc.changes ?? []).length} revisions`}
                </span>
                <span aria-hidden className="text-[11px] text-faint transition-transform group-open:rotate-90">
                  ▸
                </span>
              </summary>
              <ol className="mt-2 max-h-36 space-y-1 overflow-y-auto text-[12px]">
                {(primaryDoc.changes ?? []).map((c, idx) => (
                  <li key={idx}>
                    <span className="text-muted">{c.field}: </span>
                    {c.before && <del className="text-late">{c.before}</del>}
                    {c.before && c.after && " "}
                    {c.after && <ins className="text-ok no-underline">{c.after}</ins>}
                  </li>
                ))}
              </ol>
            </details>
          )}
        </div>
      ) : (
        <div className="flex min-h-0 flex-1 flex-col overflow-y-auto p-4">
          {artifact.kind === "chart" && artifact.charts && artifact.charts.length > 0 && (
            <div className="rounded-xl border border-border/80 bg-bg p-4">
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
              <div className="flex min-h-0 flex-1 flex-col space-y-2.5">
                <div className="flex shrink-0 items-center justify-between gap-2 text-[12px] text-muted">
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
                    "min-h-0 flex-1 overflow-auto overscroll-x-contain rounded-lg border border-border/80 bg-bg",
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

          {artifact.kind === "document" && docs.length > 0 && (
            <div className="flex min-h-0 flex-1 flex-col space-y-3">
              {docs.map((d) => {
                const fid = extractFileId(d.download_url);
                const showSpreadsheet = Boolean(fid && isSpreadsheetDoc(d.name, d.kind));
                const safeDocUrl = safeHref(d.download_url);
                const isSingle = docs.length === 1;
                return (
                  <div key={d.download_url} className={cn("space-y-3", showSpreadsheet && isSingle && "flex min-h-0 flex-1 flex-col")}>
                    {showSpreadsheet && fid ? (
                      <SpreadsheetPreview
                        fileId={fid}
                        name={d.name}
                        downloadUrl={d.download_url}
                        size={d.size}
                        embedded={isSingle}
                        onSheetsLoaded={isSingle ? setSheetCount : undefined}
                        onSaveToSharePoint={() => openSharePointUpload(d)}
                      />
                    ) : !isSingle ? (
                      <div className="space-y-3 rounded-xl border border-border bg-bg p-4">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="min-w-0 flex-1">
                            <p className="truncate text-[14px] font-semibold text-fg">{d.name}</p>
                            <p className="text-[12px] text-muted">{Math.max(1, Math.round(d.size / 1024))} KB</p>
                          </div>
                          <div className="flex shrink-0 items-center gap-1.5">
                            <button
                              type="button"
                              onClick={() => openSharePointUpload(d)}
                              data-testid="doc-save-sharepoint"
                              className={PANEL_BTN}
                            >
                              <FolderUp className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                              <span>Save to SharePoint</span>
                            </button>
                            {safeDocUrl && (
                              <a
                                href={safeDocUrl}
                                download={d.name}
                                className="inline-flex h-7 shrink-0 items-center gap-1.5 rounded-lg bg-fg px-2.5 text-[12px] font-medium text-bg hover:opacity-90"
                              >
                                <Download className="size-3.5" strokeWidth={2} aria-hidden />
                                <span>Download</span>
                              </a>
                            )}
                          </div>
                        </div>
                      </div>
                    ) : (
                      <div className="rounded-xl border border-border/70 bg-surface/40 p-4 text-[13px] text-muted">
                        <p className="text-fg">Ready to download or save to SharePoint.</p>
                      </div>
                    )}
                    {(d.changes ?? []).length > 0 && (
                      <details
                        data-testid="side-panel-revisions"
                        className="group rounded-xl border border-border bg-bg px-3.5 py-2 text-[12.5px]"
                      >
                        <summary className="flex cursor-pointer list-none items-center gap-1.5 font-medium text-muted select-none hover:text-fg [&::-webkit-details-marker]:hidden">
                          <span>
                            {(d.changes ?? []).length === 1 ? "1 revision" : `${(d.changes ?? []).length} revisions`}
                          </span>
                          <span aria-hidden className="text-[11px] text-faint transition-transform group-open:rotate-90">
                            ▸
                          </span>
                        </summary>
                        <ol className="mt-2 space-y-1">
                          {(d.changes ?? []).map((c, idx) => (
                            <li key={idx}>
                              <span className="text-muted">{c.field}: </span>
                              {c.before && <del className="text-late">{c.before}</del>}
                              {c.before && c.after && " "}
                              {c.after && <ins className="text-ok no-underline">{c.after}</ins>}
                            </li>
                          ))}
                        </ol>
                      </details>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}

      {spUpload && (
        <SharePointUploadPopover
          artifact={spUpload.artifact}
          folders={spFolders}
          defaultFormat={spUpload.defaultFormat}
          onClose={() => setSpUpload(null)}
        />
      )}

      {!inLightbox && expanded && typeof document !== "undefined" &&
        createPortal(
          <div
            ref={lightboxRef}
            tabIndex={-1}
            role="dialog"
            aria-modal="true"
            aria-label={headerTitle || "Expanded preview"}
            data-testid="side-panel-lightbox"
            onClick={(e) => {
              if (e.target === e.currentTarget) setExpanded(false);
            }}
            className="fixed inset-0 z-50 flex items-center justify-center bg-fg/40 p-4 backdrop-blur-xs outline-none"
          >
            <div className="flex h-[90vh] w-[90vw] max-w-[1440px] flex-col overflow-hidden rounded-2xl border border-border-strong bg-bg shadow-2xl">
              <AskSidePanelContent artifact={artifact} onClose={() => setExpanded(false)} inLightbox />
            </div>
          </div>,
          document.body,
        )}
    </div>
  );
}
