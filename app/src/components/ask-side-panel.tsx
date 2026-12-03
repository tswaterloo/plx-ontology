"use client";

import dynamic from "next/dynamic";
import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import { cellText, colLabel, formatCellValue, isHiddenColumn, isIdColumn, isMonthStartColumn, RecordCell } from "@/components/answer-format";
import { AnswerCharts } from "@/components/answer-chart";
import type { GalleryArtifact } from "@/components/artifacts/artifacts-studio";
import { pinChartSpec, type CanvasArtifact } from "@/components/ask-answer-helpers";
import { saveCsv } from "@/components/charts/export";
import { SpreadsheetPreview } from "@/components/spreadsheet-preview";
import { getSharePointFolders, saveInsight, type SharePointFolderInfo } from "@/lib/api";
import { cn } from "@/lib/cn";
import { plainError } from "@/lib/errors";
import { formatDate, plural } from "@/lib/format";
import { BarChart3, Check, Code2, Copy, Download, FileText, FolderUp, Pin, Table2, X } from "@/lib/icons";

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
  "inline-flex h-7 items-center gap-1.5 rounded-lg border border-border bg-bg px-2.5 text-[12px] font-medium text-fg transition-all duration-150 hover:border-border-strong hover:bg-surface-2 active:scale-[0.98] disabled:opacity-50 cursor-pointer";

const KIND_META = {
  chart: { label: "Chart", icon: BarChart3 },
  table: { label: "Table", icon: Table2 },
  document: { label: "Document", icon: FileText },
} as const;

export function AskSidePanelContent({ artifact, onClose }: { artifact: CanvasArtifact; onClose?: () => void }) {
  const [showSql, setShowSql] = useState(false);
  const [copiedSql, setCopiedSql] = useState(false);
  const [pinState, setPinState] = useState<"idle" | "saving" | "pinned" | "failed">("idle");
  const [pinError, setPinError] = useState("");
  const [spUpload, setSpUpload] = useState<{ artifact: GalleryArtifact; defaultFormat: string } | null>(null);
  const [spFolders, setSpFolders] = useState<SharePointFolderInfo[]>([]);
  const spFoldersAbortRef = useRef<AbortController | null>(null);
  const tableScrollRef = useRef<HTMLDivElement>(null);
  const [canScrollRight, setCanScrollRight] = useState(false);

  useEffect(() => {
    return () => {
      spFoldersAbortRef.current?.abort();
    };
  }, []);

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
    setCopiedSql(false);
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
            {artifact.documents.map((d) => {
              const fid = extractFileId(d.download_url);
              const showSpreadsheet = Boolean(fid && isSpreadsheetDoc(d.name, d.kind));
              return (
                <div key={d.download_url} className="space-y-3">
                  {showSpreadsheet && fid ? (
                    <SpreadsheetPreview
                      fileId={fid}
                      name={d.name}
                      downloadUrl={d.download_url}
                      size={d.size}
                      onSaveToSharePoint={() => openSharePointUpload(d)}
                    />
                  ) : (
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
                          <a
                            href={d.download_url}
                            download={d.name}
                            className="inline-flex h-7 shrink-0 items-center gap-1.5 rounded-lg bg-fg px-2.5 text-[12px] font-medium text-bg hover:opacity-90"
                          >
                            <Download className="size-3.5" strokeWidth={2} aria-hidden />
                            <span>Download</span>
                          </a>
                        </div>
                      </div>
                    </div>
                  )}
                  {(d.changes ?? []).length > 0 && (
                    <div className="space-y-1.5 rounded-xl border border-border bg-bg p-3.5 text-[12.5px]">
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
              );
            })}
          </div>
        )}
      </div>

      {spUpload && (
        <SharePointUploadPopover
          artifact={spUpload.artifact}
          folders={spFolders}
          defaultFormat={spUpload.defaultFormat}
          onClose={() => setSpUpload(null)}
        />
      )}
    </div>
  );
}
