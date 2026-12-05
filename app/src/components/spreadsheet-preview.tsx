"use client";

import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { getSpreadsheetPreview, type SpreadsheetDocumentBlock, type SpreadsheetPreviewData } from "@/lib/api";
import { cn } from "@/lib/cn";
import { plainError } from "@/lib/errors";
import { plural, safeHref } from "@/lib/format";
import { ChevronLeft, ChevronRight, Download, FileSpreadsheet, FolderUp, Loader2, Search, X } from "@/lib/icons";

const NUMERIC_CELL_RE = /^-?\$?[\d,]+(?:\.\d+)?%?$/;
const TOTAL_ROW_RE = /^(?:total|subtotal|grand\s+total|net\s+total|net\s+balance)\b/i;
const COVER_SHEET_RE = /^(?:summary|notes?|overview|cover|read\s*me|index|about|contents|sources)$/i;

/** Pick the first multi-row data sheet (skipping tiny Summary/Notes cover tabs) so previews open on real data. */
export function defaultSheetIndex(sheets: readonly { name?: string; rows?: readonly unknown[] }[]): number {
  if (!sheets.length) return 0;
  const firstData = sheets.findIndex(
    (s) => (s.rows?.length ?? 0) > 2 && !COVER_SHEET_RE.test((s.name ?? "").trim()),
  );
  if (firstData >= 0) return firstData;
  const firstMultiRow = sheets.findIndex((s) => (s.rows?.length ?? 0) > 2);
  return firstMultiRow >= 0 ? firstMultiRow : 0;
}

function isNumericCell(value: string): boolean {
  const s = value.trim();
  if (!s) return false;
  if (/^\d{4}-\d{2}-\d{2}$/.test(s)) return false;
  return NUMERIC_CELL_RE.test(s);
}

/** Index of a total row's label (its first filled cell, whatever the column's type), or -1. */
function totalLabelIndex(row: readonly string[]): number {
  for (let i = 0; i < row.length; i++) {
    const cell = (row[i] ?? "").trim();
    if (!cell) continue;
    return TOTAL_ROW_RE.test(cell) ? i : -1;
  }
  return -1;
}

/** A Read Me / notes sheet as document text: title, headings, wrapped paragraphs and
 * label / value / note rows (key figures), never a table with a guessed header row. */
function DocumentSheet({ blocks, filter }: { blocks: readonly SpreadsheetDocumentBlock[]; filter: string }) {
  const q = filter.trim().toLowerCase();
  const shown = q
    ? blocks.filter((b) => (b.text ?? (b.cells ?? []).join(" ")).toLowerCase().includes(q))
    : blocks;
  if (shown.length === 0) {
    return <p className="px-4 py-8 text-center text-[12.5px] text-muted-foreground">Nothing matches that filter.</p>;
  }
  return (
    <div data-testid="spreadsheet-document" className="space-y-1.5 px-4 py-3 text-[12.5px] text-fg">
      {shown.map((b, i) => {
        if (b.type === "title") return <h3 key={i} className="text-[15px] font-semibold">{b.text}</h3>;
        if (b.type === "heading")
          return <h4 key={i} className="pt-3 text-[13px] font-semibold text-fg">{b.text}</h4>;
        if (b.type === "text") return <p key={i} className="whitespace-normal break-words text-muted-foreground">{b.text}</p>;
        const [label, value, ...note] = b.cells ?? [];
        return (
          <div key={i} className="grid grid-cols-[minmax(0,1fr)_auto] gap-x-4 border-b border-border/50 py-1.5">
            <span className="break-words">{label}</span>
            <span className={cn("text-right tabular-nums", isNumericCell(value ?? "") && "font-medium")}>{value}</span>
            {note.length > 0 && (
              <span className="col-span-2 break-words text-[11.5px] text-muted-foreground">{note.join(" ")}</span>
            )}
          </div>
        );
      })}
    </div>
  );
}

export function SpreadsheetPreview({
  fileId,
  name,
  downloadUrl,
  size,
  initialData,
  onSaveToSharePoint,
  embedded = false,
  onSheetsLoaded,
  className,
}: {
  fileId: string;
  name: string;
  downloadUrl: string;
  size?: number;
  initialData?: SpreadsheetPreviewData;
  onSaveToSharePoint?: () => void;
  /** Suppress duplicate outer card border & header when embedded inside AskSidePanelContent or a lightbox. */
  embedded?: boolean;
  onSheetsLoaded?: (sheetCount: number) => void;
  className?: string;
}) {
  const baseId = useId();
  const [data, setData] = useState<SpreadsheetPreviewData | null>(initialData ?? null);
  const [loading, setLoading] = useState(!initialData);
  const [error, setError] = useState<string | null>(null);
  const [activeIdx, setActiveIdx] = useState(() => defaultSheetIndex(initialData?.sheets ?? []));
  const [filter, setFilter] = useState("");
  const tabsScrollRef = useRef<HTMLDivElement>(null);
  const [canScrollTabsLeft, setCanScrollTabsLeft] = useState(false);
  const [canScrollTabsRight, setCanScrollTabsRight] = useState(false);

  const syncTabScroll = useCallback(() => {
    const el = tabsScrollRef.current;
    if (!el) {
      setCanScrollTabsLeft(false);
      setCanScrollTabsRight(false);
      return;
    }
    setCanScrollTabsLeft(el.scrollLeft > 4);
    setCanScrollTabsRight(el.scrollWidth - el.clientWidth - el.scrollLeft > 4);
  }, []);

  useEffect(() => {
    if (initialData) {
      setData(initialData);
      setLoading(false);
      setError(null);
      setActiveIdx(defaultSheetIndex(initialData.sheets ?? []));
      setFilter("");
      return;
    }
    const ctrl = new AbortController();
    setData(null);
    setLoading(true);
    setError(null);
    setActiveIdx(0);
    setFilter("");
    getSpreadsheetPreview(fileId, ctrl.signal)
      .then((res) => {
        if (!ctrl.signal.aborted) {
          setData(res);
          setActiveIdx(defaultSheetIndex(res.sheets ?? []));
          setLoading(false);
        }
      })
      .catch((err) => {
        if (!ctrl.signal.aborted) {
          setError(plainError(err));
          setLoading(false);
        }
      });
    return () => ctrl.abort();
  }, [fileId, initialData]);

  const sheets = useMemo(() => data?.sheets ?? [], [data?.sheets]);
  const activeSheet = sheets[activeIdx] ?? sheets[0] ?? null;

  useEffect(() => {
    if (sheets.length > 0) onSheetsLoaded?.(sheets.length);
  }, [sheets.length, onSheetsLoaded]);

  useEffect(() => {
    const el = tabsScrollRef.current;
    if (!el) {
      setCanScrollTabsLeft(false);
      setCanScrollTabsRight(false);
      return;
    }
    syncTabScroll();
    if (typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(syncTabScroll);
    ro.observe(el);
    return () => ro.disconnect();
  }, [sheets, syncTabScroll]);

  const filteredRows = useMemo(() => {
    if (!activeSheet) return [];
    const q = filter.trim().toLowerCase();
    if (!q) return activeSheet.rows;
    return activeSheet.rows.filter((row) =>
      row.some((cell) => (cell ?? "").toLowerCase().includes(q)),
    );
  }, [activeSheet, filter]);

  // Identify numeric columns once per active sheet so column alignment stays consistent
  const numericCols = useMemo(() => {
    if (!activeSheet) return new Set<number>();
    const out = new Set<number>();
    const colCount = activeSheet.headers.length || activeSheet.rows[0]?.length || 0;
    for (let c = 0; c < colCount; c++) {
      let seen = 0;
      let numeric = 0;
      for (const row of activeSheet.rows) {
        const val = (row[c] ?? "").trim();
        if (!val) continue;
        seen++;
        if (isNumericCell(val)) numeric++;
      }
      if (seen > 0 && numeric / seen >= 0.75) out.add(c);
    }
    return out;
  }, [activeSheet]);

  const sizeLabel = size ? `${Math.max(1, Math.round(size / 1024))} KB` : "";
  const safeDownloadHref = safeHref(downloadUrl);

  return (
    <div
      data-testid="spreadsheet-preview"
      data-embedded={embedded ? "true" : undefined}
      className={cn(
        embedded
          ? "flex min-h-0 flex-1 flex-col overflow-hidden bg-bg"
          : "flex flex-col overflow-hidden rounded-xl border border-border bg-bg shadow-sm",
        className,
      )}
    >
      {/* Top toolbar (suppressed when embedded inside AskSidePanelContent so filename/size never duplicate) */}
      {!embedded && (
        <div
          data-testid="spreadsheet-preview-header"
          className="flex flex-wrap items-center justify-between gap-2 border-b border-border bg-surface/60 px-3.5 py-2.5"
        >
          <div className="flex min-w-0 items-center gap-2">
            <FileSpreadsheet className="size-4 shrink-0 text-ok" strokeWidth={2} aria-hidden />
            <div className="min-w-0">
              <p className="truncate text-[13.5px] font-semibold text-fg" title={name}>
                {name}
              </p>
              <p className="text-[11.5px] text-muted-foreground tabular-nums">
                {sheets.length > 0 ? plural(sheets.length, "sheet") : "Spreadsheet"}
                {sizeLabel ? ` · ${sizeLabel}` : ""}
              </p>
            </div>
          </div>
          <div className="flex shrink-0 items-center gap-1.5">
            {onSaveToSharePoint && (
              <button
                type="button"
                onClick={onSaveToSharePoint}
                data-testid="spreadsheet-save-sharepoint"
                className="inline-flex h-7 items-center gap-1.5 rounded-lg border border-border bg-bg px-2.5 text-[12px] font-medium text-fg transition-colors hover:border-border-strong hover:bg-surface-2 cursor-pointer"
              >
                <FolderUp className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                <span>Save to SharePoint</span>
              </button>
            )}
            {safeDownloadHref && (
              <a
                href={safeDownloadHref}
                download={name}
                data-testid="spreadsheet-download"
                className="inline-flex h-7 items-center gap-1.5 rounded-lg bg-fg px-2.5 text-[12px] font-medium text-bg transition-opacity hover:opacity-90"
              >
                <Download className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                <span>Download</span>
              </a>
            )}
          </div>
        </div>
      )}

      {loading && (
        <div
          data-testid="spreadsheet-preview-loading"
          className="flex items-center justify-center gap-2 py-12 text-[12.5px] text-muted-foreground"
        >
          <Loader2 className="size-4 animate-spin" aria-hidden />
          <span>Loading spreadsheet preview...</span>
        </div>
      )}

      {!loading && error && (
        <div data-testid="spreadsheet-preview-error" className="p-4 text-[12.5px] text-late" role="alert">
          {error}
        </div>
      )}

      {!loading && !error && activeSheet && (
        <>
          {/* Sheet title, subtitle & search bar */}
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/70 px-3.5 py-2">
            <div className="min-w-0 flex-1">
              {activeSheet.title && (
                <p className="truncate text-[13px] font-semibold text-fg">{activeSheet.title}</p>
              )}
              {activeSheet.subtitle && (
                <p className="line-clamp-2 text-[11.5px] italic text-muted-foreground">{activeSheet.subtitle}</p>
              )}
              {!activeSheet.title && !activeSheet.subtitle && (
                <span className="text-[11.5px] text-muted-foreground tabular-nums">
                  {plural(filteredRows.length, "row")}
                  {activeSheet.truncated ? ` of ${activeSheet.total_rows}` : ""}
                </span>
              )}
            </div>
            <label className="flex h-7 w-44 items-center gap-1.5 rounded-md border border-border bg-surface/70 px-2 text-[12px] text-fg focus-within:border-border-strong focus-within:bg-bg">
              <Search className="size-3 shrink-0 text-faint" strokeWidth={2} aria-hidden />
              <input
                type="text"
                value={filter}
                onChange={(e) => setFilter(e.target.value)}
                placeholder="Filter rows"
                aria-label="Filter rows"
                data-testid="spreadsheet-filter-input"
                className="min-w-0 flex-1 bg-transparent text-[12px] text-fg outline-none placeholder:text-faint"
              />
              {filter && (
                <button
                  type="button"
                  onClick={() => setFilter("")}
                  aria-label="Clear filter"
                  className="text-faint hover:text-fg cursor-pointer"
                >
                  <X className="size-3" aria-hidden />
                </button>
              )}
            </label>
          </div>

          {/* Grid viewport */}
          <div
            id={`${baseId}-panel-${activeIdx}`}
            role="tabpanel"
            aria-labelledby={`${baseId}-tab-${activeIdx}`}
            data-testid="spreadsheet-grid-scroll"
            className={cn(
              "overflow-auto overscroll-x-contain bg-bg",
              embedded ? "min-h-0 flex-1" : "max-h-[54vh]",
            )}
          >
            {activeSheet.kind === "document" ? (
              <DocumentSheet blocks={activeSheet.blocks ?? []} filter={filter} />
            ) : activeSheet.headers.length === 0 && filteredRows.length === 0 ? (
              <p className="px-4 py-8 text-center text-[12.5px] text-muted-foreground">This sheet has no rows.</p>
            ) : (
              <table className="w-max min-w-full border-collapse text-left text-[12.5px]">
                {activeSheet.headers.length > 0 && (
                  <thead className="sticky top-0 z-10 bg-surface">
                    <tr className="border-b border-border-strong">
                      <th
                        scope="col"
                        className="sticky left-0 z-20 w-9 select-none bg-surface border-r border-border/70 px-2 py-2 text-right text-[11px] font-medium text-faint tabular-nums"
                      >
                        #
                      </th>
                      {activeSheet.headers.map((h, colIdx) => (
                        <th
                          key={colIdx}
                          scope="col"
                          className={cn(
                            "whitespace-nowrap border-r border-border/60 px-2 py-2 text-[11.5px] font-semibold text-fg last:border-r-0",
                            numericCols.has(colIdx) && "text-right",
                            colIdx === 0 && "sticky left-9 z-20 bg-surface",
                          )}
                        >
                          {h}
                        </th>
                      ))}
                    </tr>
                  </thead>
                )}
                <tbody>
                  {filteredRows.length === 0 ? (
                    <tr>
                      <td
                        colSpan={Math.max(activeSheet.headers.length, 1) + 1}
                        className="px-4 py-6 text-center text-[12px] text-muted-foreground"
                      >
                        No rows match that filter.
                      </td>
                    </tr>
                  ) : (
                    filteredRows.map((row, rowIdx) => {
                      const labelAt = totalLabelIndex(row);
                      const totalRow = labelAt >= 0;
                      let labelEnd = row.length;
                      for (let k = labelAt + 1; k < row.length && labelAt >= 0; k++) {
                        if ((row[k] ?? "").trim()) { labelEnd = k; break; }
                      }
                      return (
                        <tr
                          key={rowIdx}
                          className={cn(
                            "border-b border-border/50 last:border-b-0",
                            totalRow
                              ? "border-t border-border-strong bg-surface font-semibold text-fg"
                              : rowIdx % 2 === 1
                                ? "bg-surface/40 hover:bg-hover/40"
                                : "hover:bg-hover/40",
                          )}
                        >
                          <td className="sticky left-0 z-[1] w-9 select-none bg-bg border-r border-border/60 px-2 py-1.5 text-right text-[11px] text-faint tabular-nums">
                            {rowIdx + 1}
                          </td>
                          {row.map((cell, colIdx) => {
                            const text = cell ?? "";
                            if (totalRow && colIdx > labelAt && colIdx < labelEnd) return null;
                            if (totalRow && colIdx === labelAt) {
                              // the label reads left-aligned across the leading columns, not squeezed into the first
                              return (
                                <td
                                  key={colIdx}
                                  colSpan={labelEnd - labelAt}
                                  className="whitespace-nowrap border-r border-border/40 px-2 py-1.5 text-left font-semibold text-fg"
                                >
                                  {text}
                                </td>
                              );
                            }
                            const right = numericCols.has(colIdx) || isNumericCell(text);
                            return (
                              <td
                                key={colIdx}
                                title={text.length > 40 ? text : undefined}
                                className={cn(
                                  "max-w-[260px] truncate whitespace-nowrap border-r border-border/40 px-2 py-1.5 align-middle last:border-r-0",
                                  colIdx === 0 && !totalRow && "sticky left-9 z-[1] bg-bg",
                                  right ? "text-right tabular-nums" : "text-left",
                                  totalRow ? "font-semibold text-fg" : "text-fg",
                                )}
                              >
                                {text || ""}
                              </td>
                            );
                          })}
                        </tr>
                      );
                    })
                  )}
                </tbody>
              </table>
            )}
          </div>

          {activeSheet.truncated && (
            <div className="border-t border-border/70 bg-surface/40 px-3.5 py-1.5 text-[11.5px] text-muted-foreground">
              Showing {activeSheet.rows.length} of {activeSheet.total_rows} rows; download the file to view all rows.
            </div>
          )}

          {/* Excel-style bottom sheet tabs */}
          <div className="relative flex min-w-0 items-center border-t border-border bg-surface/80">
            {canScrollTabsLeft && (
              <div className="flex shrink-0 items-center border-r border-border/60 bg-surface/95 px-1 py-1">
                <button
                  type="button"
                  aria-label="Scroll sheets left"
                  onClick={() => tabsScrollRef.current?.scrollBy?.({ left: -140, behavior: "smooth" })}
                  className="inline-flex size-6 items-center justify-center rounded border border-border/80 bg-bg text-muted-foreground shadow-2xs hover:text-fg cursor-pointer"
                >
                  <ChevronLeft className="size-3.5" aria-hidden />
                </button>
              </div>
            )}
            <div
              ref={tabsScrollRef}
              onScroll={syncTabScroll}
              role="tablist"
              aria-label="Workbook sheets"
              data-testid="spreadsheet-sheet-tabs"
              className={cn(
                "flex min-w-0 w-full flex-nowrap items-center gap-0.5 overflow-x-auto overscroll-x-contain px-2 pt-0 pb-1 [scrollbar-width:thin]",
                canScrollTabsRight && "cat-tabs",
              )}
            >
              {sheets.map((sh, idx) => {
                const selected = idx === activeIdx;
                return (
                  <button
                    key={`${sh.name}-${idx}`}
                    id={`${baseId}-tab-${idx}`}
                    type="button"
                    role="tab"
                    aria-selected={selected}
                    aria-controls={`${baseId}-panel-${idx}`}
                    data-testid={`spreadsheet-tab-${idx}`}
                    title={sh.name}
                    onClick={(e) => {
                      setActiveIdx(idx);
                      setFilter("");
                      e.currentTarget.scrollIntoView?.({
                        behavior: "smooth",
                        block: "nearest",
                        inline: "nearest",
                      });
                    }}
                    className={cn(
                      "inline-flex h-8 shrink-0 whitespace-nowrap items-center gap-1.5 rounded-b-md border-t-2 px-3 text-[12px] transition-colors cursor-pointer",
                      selected
                        ? "border-accent bg-bg font-semibold text-fg shadow-xs"
                        : "border-transparent text-muted-foreground hover:bg-hover/60 hover:text-fg",
                    )}
                  >
                    <span className="whitespace-nowrap">{sh.name}</span>
                    <span className="shrink-0 text-[10.5px] font-normal text-faint tabular-nums">
                      {sh.total_rows}
                    </span>
                  </button>
                );
              })}
            </div>
            {canScrollTabsRight && (
              <div className="flex shrink-0 items-center border-l border-border/60 bg-surface/95 px-1 py-1">
                <button
                  type="button"
                  aria-label="Scroll sheets right"
                  onClick={() => tabsScrollRef.current?.scrollBy?.({ left: 140, behavior: "smooth" })}
                  className="inline-flex size-6 items-center justify-center rounded border border-border/80 bg-bg text-muted-foreground shadow-2xs hover:text-fg cursor-pointer"
                >
                  <ChevronRight className="size-3.5" aria-hidden />
                </button>
              </div>
            )}
          </div>
        </>
      )}
    </div>
  );
}
