"use client";

import { useEffect, useId, useMemo, useState } from "react";
import { getSpreadsheetPreview, type SpreadsheetPreviewData } from "@/lib/api";
import { cn } from "@/lib/cn";
import { plainError } from "@/lib/errors";
import { plural } from "@/lib/format";
import { Download, FileSpreadsheet, FolderUp, Loader2, Search, X } from "@/lib/icons";

const NUMERIC_CELL_RE = /^-?\$?[\d,]+(?:\.\d+)?%?$/;
const TOTAL_ROW_RE = /^(?:total|subtotal|grand\s+total|net\s+total|net\s+balance)\b/i;

function isNumericCell(value: string): boolean {
  const s = value.trim();
  if (!s) return false;
  if (/^\d{4}-\d{2}-\d{2}$/.test(s)) return false;
  return NUMERIC_CELL_RE.test(s);
}

function isTotalRow(row: readonly string[], numericCols: ReadonlySet<number>): boolean {
  for (let i = 0; i < row.length; i++) {
    if (numericCols.has(i)) continue;
    const cell = (row[i] ?? "").trim();
    if (!cell) continue;
    return TOTAL_ROW_RE.test(cell);
  }
  return false;
}

export function SpreadsheetPreview({
  fileId,
  name,
  downloadUrl,
  size,
  initialData,
  onSaveToSharePoint,
  className,
}: {
  fileId: string;
  name: string;
  downloadUrl: string;
  size?: number;
  initialData?: SpreadsheetPreviewData;
  onSaveToSharePoint?: () => void;
  className?: string;
}) {
  const baseId = useId();
  const [data, setData] = useState<SpreadsheetPreviewData | null>(initialData ?? null);
  const [loading, setLoading] = useState(!initialData);
  const [error, setError] = useState<string | null>(null);
  const [activeIdx, setActiveIdx] = useState(0);
  const [filter, setFilter] = useState("");

  useEffect(() => {
    if (initialData) {
      setData(initialData);
      setLoading(false);
      setError(null);
      setActiveIdx(0);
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

  const sheets = data?.sheets ?? [];
  const activeSheet = sheets[activeIdx] ?? sheets[0] ?? null;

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

  return (
    <div
      data-testid="spreadsheet-preview"
      className={cn(
        "flex flex-col overflow-hidden rounded-xl border border-border bg-bg shadow-sm",
        className,
      )}
    >
      {/* Top toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border bg-surface/60 px-3.5 py-2.5">
        <div className="flex min-w-0 items-center gap-2">
          <FileSpreadsheet className="size-4 shrink-0 text-ok" strokeWidth={2} aria-hidden />
          <div className="min-w-0">
            <p className="truncate text-[13.5px] font-semibold text-fg" title={name}>
              {name}
            </p>
            <p className="text-[11.5px] text-muted tabular-nums">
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
          <a
            href={downloadUrl}
            download={name}
            data-testid="spreadsheet-download"
            className="inline-flex h-7 items-center gap-1.5 rounded-lg bg-fg px-2.5 text-[12px] font-medium text-bg transition-opacity hover:opacity-90"
          >
            <Download className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
            <span>Download</span>
          </a>
        </div>
      </div>

      {loading && (
        <div
          data-testid="spreadsheet-preview-loading"
          className="flex items-center justify-center gap-2 py-12 text-[12.5px] text-muted"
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
                <p className="line-clamp-2 text-[11.5px] italic text-muted">{activeSheet.subtitle}</p>
              )}
              {!activeSheet.title && !activeSheet.subtitle && (
                <span className="text-[11.5px] text-muted tabular-nums">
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
            className="max-h-[54vh] overflow-auto overscroll-x-contain bg-bg"
          >
            {activeSheet.headers.length === 0 && filteredRows.length === 0 ? (
              <p className="px-4 py-8 text-center text-[12.5px] text-muted">This sheet has no rows.</p>
            ) : (
              <table className="w-full border-collapse text-left text-[12.5px]">
                {activeSheet.headers.length > 0 && (
                  <thead className="sticky top-0 z-10 bg-surface">
                    <tr className="border-b border-border-strong">
                      <th
                        scope="col"
                        className="w-9 select-none border-r border-border/70 px-2 py-2 text-right text-[11px] font-medium text-faint tabular-nums"
                      >
                        #
                      </th>
                      {activeSheet.headers.map((h, colIdx) => (
                        <th
                          key={colIdx}
                          scope="col"
                          className={cn(
                            "whitespace-nowrap border-r border-border/60 px-2.5 py-2 text-[11.5px] font-semibold text-fg last:border-r-0",
                            numericCols.has(colIdx) && "text-right",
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
                        className="px-4 py-6 text-center text-[12px] text-muted"
                      >
                        No rows match that filter.
                      </td>
                    </tr>
                  ) : (
                    filteredRows.map((row, rowIdx) => {
                      const totalRow = isTotalRow(row, numericCols);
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
                          <td className="w-9 select-none border-r border-border/60 px-2 py-1.5 text-right text-[11px] text-faint tabular-nums">
                            {rowIdx + 1}
                          </td>
                          {row.map((cell, colIdx) => {
                            const text = cell ?? "";
                            const right = numericCols.has(colIdx) || isNumericCell(text);
                            return (
                              <td
                                key={colIdx}
                                title={text.length > 40 ? text : undefined}
                                className={cn(
                                  "max-w-[260px] truncate whitespace-nowrap border-r border-border/40 px-2.5 py-1.5 align-middle last:border-r-0",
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
            <div className="border-t border-border/70 bg-surface/40 px-3.5 py-1.5 text-[11.5px] text-muted">
              Showing {activeSheet.rows.length} of {activeSheet.total_rows} rows; download the file to view all rows.
            </div>
          )}

          {/* Excel-style bottom sheet tabs */}
          <div
            role="tablist"
            aria-label="Workbook sheets"
            data-testid="spreadsheet-sheet-tabs"
            className="flex items-center gap-0.5 overflow-x-auto border-t border-border bg-surface/80 px-2 pt-0 pb-1"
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
                  onClick={() => {
                    setActiveIdx(idx);
                    setFilter("");
                  }}
                  className={cn(
                    "inline-flex h-8 shrink-0 items-center gap-1.5 rounded-b-md border-t-2 px-3 text-[12px] transition-colors cursor-pointer",
                    selected
                      ? "border-accent bg-bg font-semibold text-fg shadow-xs"
                      : "border-transparent text-muted hover:bg-hover/60 hover:text-fg",
                  )}
                >
                  <span className="max-w-[160px] truncate">{sh.name}</span>
                  <span className="text-[10.5px] font-normal text-faint tabular-nums">
                    {sh.total_rows}
                  </span>
                </button>
              );
            })}
          </div>
        </>
      )}
    </div>
  );
}
