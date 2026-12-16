"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { getGridRows, getWorkbookGrid, type GridSheet, type WorkbookGridData } from "@/lib/api";
import { cn } from "@/lib/cn";
import { plainError, ApiError } from "@/lib/errors";
import { plural } from "@/lib/format";
import { Minus, Plus, Search, X } from "@/lib/icons";
import { cellStyle, columnName, isCovered, layout, overflowWidth, placed, spanOf } from "./grid-layout";
import { SheetChart } from "./sheet-chart";

const ROW_HEAD = 44;
const COL_HEAD = 22;
const FIRST_ROWS = 400;
const GRID_LINE = "1px solid #E1E1E1";
const ZOOMS = [0.5, 0.75, 0.9, 1, 1.25, 1.5, 2];

/** Rows a sheet shows: all of them, or those holding the filter's words (frozen rows kept). */
function shownRows(sheet: GridSheet, rows: number, filter: string, cells: ReturnType<typeof layout>["cells"]): number[] {
  const all = Array.from({ length: rows }, (_, i) => i);
  const q = filter.trim().toLowerCase();
  if (!q) return all;
  return all.filter((r) => r < sheet.freeze.rows || [...(cells.get(r)?.values() ?? [])].some((c) => c.text.toLowerCase().includes(q)));
}

const WINDOW = 2000;

/** Read flat sheets as a document. Keep every value, its authored emphasis,
 * alignment and formula. The original grid remains available at any time. */
function ReadingTable({ data, sheet, layout: l, drawn, zoom }: {
  data: WorkbookGridData;
  sheet: GridSheet;
  layout: ReturnType<typeof layout>;
  drawn: number[];
  zoom: number;
}) {
  // The Excel layout adds blank margins after the used range. Omit only those margins.
  const columns = l.widths.map((_, i) => i).filter((i) => l.widths[i] > 0 && i < sheet.max_col);
  const rows = drawn.filter((i) => l.heights[i] > 0 && i < sheet.max_row);
  // Freezing a row affects its position. Its cells may still contain data.
  const frozenRows = sheet.freeze.rows;
  const render = (r: number) => {
    return (
      <tr key={r}>
        {columns.map((c) => {
          const cell = l.cells.get(r)?.get(c);
          if (!cell) return <td key={c} />;
          const style = data.styles[cell.style] ?? {};
          const css = cellStyle(style, cell.kind, data.font, zoom);
          const numeric = cell.kind === "s" && r < frozenRows && l.cells.get(frozenRows)?.get(c)?.kind === "n";
          return (
            <td
              key={c}
              title={cell.formula ? `${cell.formula} = ${cell.text}` : cell.text}
              data-formula={cell.formula || undefined}
              style={{
                fontSize: "inherit",
                textAlign: numeric ? "right" : css.textAlign,
                fontWeight: style.b ? 600 : undefined, fontStyle: css.fontStyle,
                color: style.c ? css.color : undefined, backgroundColor: css.backgroundColor,
                textDecoration: css.textDecoration,
              }}
            >
              {cell.text}
            </td>
          );
        })}
      </tr>
    );
  };
  return (
    <table className="reader-table" data-testid="workbook-grid-table" aria-label={sheet.name} style={{ fontSize: 16 * zoom }}>
      {frozenRows > 0 && <thead>{rows.filter((r) => r < frozenRows).map(render)}</thead>}
      <tbody>{rows.filter((r) => r >= frozenRows).map(render)}</tbody>
    </table>
  );
}

function Sheet({ data, index, sheet: first, zoom, filter, reading: readerMode }: { reading: boolean; data: WorkbookGridData; index: number; sheet: GridSheet; zoom: number; filter: string }) {
  // the sheet's cells past the first answer are read window by window when every row is asked for
  const [sheet, setSheet] = useState(first);
  const [reading, setReading] = useState<string | null>(null);
  const l = useMemo(() => layout(sheet, zoom), [sheet, zoom]);
  const [showAll, setShowAll] = useState(false);
  useEffect(() => {
    setSheet(first);
    setShowAll(false);
  }, [first]);
  const readAll = async () => {
    let at = sheet.more_from;
    let cells = sheet.cells;
    try {
      while (at != null) {
        setReading(`Reading rows from ${at + 1}`);
        const got = await getGridRows(data.handle, index, at, at + WINDOW);
        cells = [...cells, ...got.cells];
        at = got.more_from ?? null;
      }
      setSheet({ ...sheet, cells, more_from: null });
      setReading(null);
    } catch (e) {
      setReading(e instanceof ApiError && e.detail ? e.detail : plainError(e));
    }
  };
  useEffect(() => {
    if (filter.trim() && sheet.more_from != null && !reading) void readAll();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filter]);
  const rows = useMemo(() => shownRows(sheet, l.rows, filter, l.cells), [sheet, l, filter]);
  const drawn = showAll ? rows : rows.slice(0, FIRST_ROWS);
  const filtered = rows.length !== l.rows;
  const fr = sheet.freeze.rows;
  const fc = sheet.freeze.cols;
  const width = ROW_HEAD + l.lefts[l.cols];
  const head = Math.round(COL_HEAD * Math.max(zoom, 0.75));
  const grid = sheet.gridlines ? GRID_LINE : undefined;

  return (
    <div className="relative" style={{ width: readerMode ? undefined : width }}>
      {readerMode ? (
        <ReadingTable data={data} sheet={sheet} layout={l} drawn={drawn} zoom={zoom} />
      ) : (
      <table
        data-testid="workbook-grid-table"
        className="border-separate"
        style={{ tableLayout: "fixed", width, borderSpacing: 0, background: "#fff" }}
      >
        <colgroup>
          <col style={{ width: ROW_HEAD }} />
          {l.widths.map((w, c) => (
            <col key={c} style={{ width: w }} />
          ))}
        </colgroup>
        <thead>
          <tr style={{ height: head }}>
            <th className="sticky left-0 top-0 z-30 border-b border-r border-border bg-surface" />
            {l.widths.map((w, c) => (
              <th
                key={c}
                scope="col"
                className="sticky top-0 z-20 border-b border-r border-border bg-surface text-center text-[11px] font-normal text-muted tabular-nums"
                style={{ display: w === 0 ? "none" : undefined, left: c < fc ? ROW_HEAD + l.lefts[c] : undefined, zIndex: c < fc ? 25 : undefined }}
              >
                {columnName(c)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {drawn.map((r) => {
            const h = l.heights[r];
            const frozenRow = r < fr && !filtered;
            const top = frozenRow ? head + l.tops[r] : undefined;
            return (
              <tr key={r} style={{ height: h, display: h === 0 ? "none" : undefined }}>
                <th
                  scope="row"
                  className="sticky left-0 border-b border-r border-border bg-surface px-1 text-right text-[11px] font-normal text-muted tabular-nums"
                  style={{ top, zIndex: frozenRow ? 24 : 10 }}
                >
                  {r + 1}
                </th>
                {l.widths.map((w, c) => {
                  if (w === 0 || isCovered(l, r, c)) return null;
                  const cell = l.cells.get(r)?.get(c);
                  const span = spanOf(l, r, c);
                  const style = cell ? data.styles[cell.style] ?? {} : {};
                  const css = cellStyle(style, cell?.kind ?? "s", data.font, zoom);
                  const frozenCol = c < fc;
                  const text = cell?.text ?? "";
                  const runs = !style.wrap && !span && text && css.textAlign === "left";
                  return (
                    <td
                      key={c}
                      rowSpan={span?.rowSpan}
                      colSpan={span?.colSpan}
                      title={cell?.formula ? `${cell.formula}${text ? ` = ${text}` : ""}` : text.length > 30 ? text : undefined}
                      data-formula={cell?.formula || undefined}
                      style={{
                        ...css,
                        padding: `0 ${3 * zoom}px`,
                        paddingLeft: css.paddingLeft ?? `${3 * zoom}px`,
                        lineHeight: 1.2,
                        overflow: runs ? "visible" : "hidden",
                        borderRight: css.borderRight ?? grid,
                        borderBottom: css.borderBottom ?? grid,
                        position: frozenRow || frozenCol ? "sticky" : undefined,
                        top,
                        left: frozenCol ? ROW_HEAD + l.lefts[c] : undefined,
                        // text running over the empty cells beside it sits above them (a frozen
                        // pane's cells are opaque and stacked: the runner goes one higher, the
                        // frozen corner's too: 12-15 an A1 title under frozen panes showed
                        // "10 mo", B1 painted over it at the same level)
                        zIndex: frozenRow && frozenCol ? (runs ? 20 : 19) : frozenRow || frozenCol ? (runs ? 16 : 15) : undefined,
                        backgroundColor: css.backgroundColor ?? (frozenRow || frozenCol ? "#fff" : undefined),
                        maxWidth: runs ? undefined : w,
                      }}
                    >
                      {runs ? (
                        <span className="relative z-[1] block overflow-hidden" style={{ width: overflowWidth(l, r, c) - 6 * zoom }}>
                          {text}
                        </span>
                      ) : (
                        text
                      )}
                    </td>
                  );
                })}
              </tr>
            );
          })}
        </tbody>
      </table>
      )}
      {!filtered &&
        sheet.pictures.map((p, i) => {
          const at = placed(l, p.at, zoom);
          // eslint-disable-next-line @next/next/no-img-element
          return <img key={i} src={p.src} alt="" className="absolute" style={{ left: ROW_HEAD + at.left, top: head + at.top, width: at.width, height: at.height }} />;
        })}
      {!filtered &&
        sheet.charts.map((ch, i) => {
          const at = placed(l, ch.at, zoom);
          return (
            <div key={i} className="absolute" style={{ left: ROW_HEAD + at.left, top: head + at.top }}>
              <SheetChart title={ch.title} kind={ch.kind} series={ch.series} width={Math.max(160, at.width)} height={Math.max(120, at.height)} dress={ch} />
            </div>
          );
        })}
      {rows.length > drawn.length && (
        <div className="sticky left-0 flex items-center gap-3 border-t border-border bg-surface/80 px-3 py-2 text-[12px] text-muted" style={{ width: "min(100%, 640px)" }}>
          <span className="tabular-nums">
            {drawn.length} of {plural(rows.length, "row")} drawn
          </span>
          <button
            type="button"
            onClick={() => {
              setShowAll(true);
              if (sheet.more_from != null) void readAll();
            }}
            data-testid="workbook-show-all"
            className="font-medium text-fg underline underline-offset-2 hover:no-underline cursor-pointer"
          >
            Show all {rows.length} rows
          </button>
          {reading && <span data-testid="workbook-reading">{reading}</span>}
        </div>
      )}
    </div>
  );
}

/** A workbook as Excel shows it: each sheet's cells with their formats, fills, borders,
 *  merges and frozen panes, its charts and pictures where they sit, and its tabs. */
export function WorkbookGrid({ handle, onSheets, className, reader = false }: { reader?: boolean; handle: string; onSheets?: (n: number) => void; className?: string }) {
  const [data, setData] = useState<WorkbookGridData | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [active, setActive] = useState(0);
  const [zoom, setZoom] = useState(1);
  const [grid, setGrid] = useState(false);
  const [filter, setFilter] = useState("");
  const scrollRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const c = new AbortController();
    setData(null);
    setError(null);
    getWorkbookGrid(handle, c.signal)
      .then((d) => {
        if (c.signal.aborted) return;
        setData(d);
        setActive(d.active);
        onSheets?.(d.sheets.length);
      })
      .catch((e) => !c.signal.aborted && setError(e instanceof ApiError && e.detail ? e.detail : plainError(e)));
    return () => c.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [handle]);

  if (error)
    return (
      <p data-testid="workbook-grid-error" role="alert" className="p-4 text-[12.5px] text-muted">
        {error}
      </p>
    );
  if (!data)
    return (
      <p data-testid="workbook-grid-loading" aria-busy="true" className="p-4 text-[12.5px] text-muted">
        Opening the workbook
      </p>
    );
  const sheet = data.sheets[active] ?? data.sheets[0];
  // Coordinate-sensitive sheets always use their original geometry.
  const canRead = reader && sheet && sheet.max_row > 0 && sheet.max_col > 0 &&
    !sheet.charts.length && !sheet.pictures.length && !sheet.merges.length && !sheet.freeze.cols && !sheet.rtl;
  const reading = !!canRead && !grid;
  const step = (d: number) => setZoom((z) => ZOOMS[Math.max(0, Math.min(ZOOMS.length - 1, ZOOMS.indexOf(z) + d))] ?? 1);

  return (
    <div data-testid="workbook-grid" data-reading={reading} className={cn("flex min-h-0 flex-1 flex-col overflow-hidden bg-bg", className)}>
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border px-3 py-1.5">
        <label className="flex h-7 w-48 items-center gap-1.5 rounded-md border border-border bg-surface/70 px-2 text-[12px] focus-within:border-border-strong focus-within:bg-bg">
          <Search className="size-3 shrink-0 text-faint" strokeWidth={2} aria-hidden />
          <input
            type="text"
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
            placeholder="Find rows"
            aria-label="Find rows"
            data-testid="workbook-filter"
            className="min-w-0 flex-1 bg-transparent outline-none placeholder:text-faint"
          />
          {filter && (
            <button type="button" onClick={() => setFilter("")} aria-label="Clear" className="text-faint hover:text-fg cursor-pointer">
              <X className="size-3" aria-hidden />
            </button>
          )}
        </label>
        <div className="flex items-center gap-1 text-[12px] text-muted">
          {canRead && (
            <button type="button" className="reader-grid-toggle" aria-pressed={grid}
              onClick={() => setGrid((current) => !current)}>
              Original grid
            </button>
          )}
          <button type="button" aria-label="Zoom out" onClick={() => step(-1)} className="inline-flex size-6 items-center justify-center rounded hover:bg-hover cursor-pointer">
            <Minus className="size-3.5" aria-hidden />
          </button>
          <button type="button" onClick={() => setZoom(1)} className="w-11 text-center tabular-nums hover:text-fg cursor-pointer" title="Back to 100%">
            {Math.round(zoom * 100)}%
          </button>
          <button type="button" aria-label="Zoom in" onClick={() => step(1)} className="inline-flex size-6 items-center justify-center rounded hover:bg-hover cursor-pointer">
            <Plus className="size-3.5" aria-hidden />
          </button>
        </div>
      </div>
      <div ref={scrollRef} data-testid="workbook-grid-scroll" className="min-h-0 flex-1 overflow-auto overscroll-contain bg-[#f3f3f3]" dir={sheet?.rtl ? "rtl" : undefined}>
        {sheet && (sheet.cells.length > 0 || sheet.charts.length > 0 || sheet.pictures.length > 0) ? (
          <Sheet reading={reading} data={data} index={data.sheets.indexOf(sheet)} sheet={sheet} zoom={zoom} filter={filter} />
        ) : (
          <p className="p-6 text-[12.5px] text-muted">This sheet is empty.</p>
        )}
      </div>
      {sheet && sheet.notes.length > 0 && (
        <div data-testid="workbook-notes" className="shrink-0 border-t border-border bg-surface/50 px-3 py-1.5 text-[11.5px] text-muted">
          {sheet.notes.join(" ")}
        </div>
      )}
      <div role="tablist" aria-label="Sheets" data-testid="workbook-tabs" className="flex shrink-0 items-center gap-0.5 overflow-x-auto border-t border-border bg-surface/80 px-2 pb-1 [scrollbar-width:thin]">
        {data.sheets.map((s, i) => (
          <button
            key={`${s.name}-${i}`}
            type="button"
            role="tab"
            aria-selected={i === active}
            data-testid={`workbook-tab-${i}`}
            title={s.hidden ? `${s.name} (hidden in the workbook)` : s.name}
            onClick={() => {
              setActive(i);
              setFilter("");
              scrollRef.current?.scrollTo?.({ top: 0, left: 0 });
            }}
            className={cn(
              "inline-flex h-8 shrink-0 items-center whitespace-nowrap rounded-b-md border-t-2 px-3 text-[12px] cursor-pointer",
              i === active ? "border-accent bg-bg font-semibold text-fg shadow-xs" : "border-transparent text-muted hover:bg-hover/60 hover:text-fg",
              s.hidden && "italic opacity-60",
            )}
            style={s.tab_color ? { boxShadow: `inset 0 -3px 0 #${s.tab_color}` } : undefined}
          >
            {s.name}
          </button>
        ))}
      </div>
    </div>
  );
}
