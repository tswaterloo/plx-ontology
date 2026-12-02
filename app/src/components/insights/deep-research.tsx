"use client";

import {
  Activity,
  AlertTriangle,
  Check,
  GitBranch,
  Loader2,
  ThumbsDown,
  ThumbsUp,
  TrendingUp,
} from "@/lib/icons";
import { useEffect, useRef, useState } from "react";
import { loadStoredBenchmarks, saveStoredBenchmarks } from "@/components/insights/benchmarks-panel";
import { WhyDidItChange } from "@/components/insights/why";
import { human } from "@/components/charts/scale";
import { sendNoteFeedback } from "@/lib/api";
import { cn } from "@/lib/cn";
import { plainError } from "@/lib/errors";
import type { InsightInfo, InsightResult } from "@/lib/types";

export type ResearchMode = "why" | "forecast" | "anomalies";

export const MCP_TIMEOUT_MS = 8_000;

interface ResearchTable {
  summary: string;
  columns: string[];
  rows: (string | null)[][];
  /** Optional grouped sections (e.g. separate CAD / USD currency blocks in multi-currency forecasts). */
  sections?: Array<{ label: string; rows: (string | null)[][] }>;
  numericCols?: boolean[];
  sql?: string | null;
  source: "mcp" | "statistical";
}

function parseMcpToolPayload(raw: unknown): { payload: Record<string, unknown> | null; error?: string } {
  if (!raw || typeof raw !== "object") return { payload: null, error: "Empty response" };
  const rpc = raw as { error?: { message?: string }; result?: { isError?: boolean; content?: Array<{ text?: string }> } };
  if (rpc.error?.message) return { payload: null, error: rpc.error.message };
  const text = rpc.result?.content?.[0]?.text;
  if (!text) return { payload: null, error: "No result returned" };
  try {
    const parsed = JSON.parse(text) as Record<string, unknown>;
    if (rpc.result?.isError) {
      const errObj = parsed.error as { message?: string } | string | undefined;
      const msg = typeof errObj === "string" ? errObj : errObj?.message || "Analysis unavailable for this metric";
      return { payload: null, error: msg };
    }
    return { payload: parsed };
  } catch {
    return { payload: null, error: "Unreadable analysis response" };
  }
}

function normalizeMcpRows(payload: Record<string, unknown>): { columns: string[]; rows: (string | null)[][] } {
  const rawCols = Array.isArray(payload.columns) ? payload.columns.map(String) : [];
  const rawRows = Array.isArray(payload.rows) ? payload.rows : [];
  if (rawCols.length > 0 && rawRows.length > 0) {
    const first = rawRows[0];
    if (first && typeof first === "object" && "cells" in (first as Record<string, unknown>)) {
      return {
        columns: rawCols,
        rows: rawRows.map((r) => {
          const cells = (r as { cells?: unknown[] }).cells ?? [];
          return cells.map((c) => (c === null || c === undefined ? null : String(c)));
        }),
      };
    }
    if (Array.isArray(first)) {
      return {
        columns: rawCols,
        rows: rawRows.map((r) => (r as unknown[]).map((c) => (c === null || c === undefined ? null : String(c)))),
      };
    }
  }
  if (rawRows.length > 0 && rawRows[0] && typeof rawRows[0] === "object" && !Array.isArray(rawRows[0])) {
    const objRows = rawRows as Record<string, unknown>[];
    const cols = rawCols.length > 0 ? rawCols : Object.keys(objRows[0]);
    return {
      columns: cols,
      rows: objRows.map((r) => cols.map((c) => (r[c] === null || r[c] === undefined ? null : String(r[c])))),
    };
  }
  return { columns: rawCols, rows: [] };
}

const MONTHS_SHORT = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const CURRENCY_COL_RE = /(^|_)(currency|currency_code|ccy)$/i;
const PERIOD_COL_RE = /(^|_)(month|period|date|quarter|week|year|horizon)$/i;
const FORECAST_FLAG_COL_RE = /(^|_)(kind|type|series|is_forecast|forecast|status|projected)$/i;
const FORECAST_VAL_RE = /^(forecast|projected|predicted|true|1|yes)$/i;
const NUMERIC_CELL_RE = /^-?\d+(?:\.\d+)?$/;

function formatForecastPeriod(raw: string | null): string {
  if (!raw) return "";
  const s = raw.trim();
  const ym = /^(\d{4})-(\d{2})(?:-01)?$/.exec(s);
  if (ym) {
    const m = Number(ym[2]);
    if (m >= 1 && m <= 12) return `${MONTHS_SHORT[m - 1]} ${ym[1]}`;
  }
  return s;
}

function formatResearchNumber(
  raw: string | null,
  colName: string,
  currency?: string | null,
  integerCount = false,
): string {
  if (raw === null || raw === undefined) return "";
  const s = raw.trim();
  if (!s || !NUMERIC_CELL_RE.test(s)) return s;
  if (/(^|_)(id|year)$/i.test(colName)) return s;
  const n = Number(s);
  if (!Number.isFinite(n)) return s;
  if (integerCount && !currency && !/(^|_)(unusual|z_score|spread|pct|percent|rate)$/i.test(colName)) {
    return Math.round(n).toLocaleString("en-US", { maximumFractionDigits: 0 });
  }
  const isMoneyOrDecimal = Boolean(currency) || s.includes(".") || /(^|_)(value|amount|total|revenue|cost|price|spend|projected|forecast|lower|upper|balance)$/i.test(colName);
  const formatted = n.toLocaleString("en-US", {
    minimumFractionDigits: isMoneyOrDecimal ? 2 : 0,
    maximumFractionDigits: 2,
  });
  return currency ? `${formatted} ${currency}` : formatted;
}

const ANOMALY_COL_LABELS_WEEKLY: Record<string, string> = {
  current: "Current (wk)",
  usual: "Usual (wk)",
  spread: "Spread",
  lowest: "Low",
  highest: "High",
  periods_before: "Wks",
  unusual: "Unusual",
};

const ANOMALY_COL_LABELS_DEFAULT: Record<string, string> = {
  current: "Current",
  usual: "Usual",
  spread: "Spread",
  lowest: "Low",
  highest: "High",
  periods_before: "Wks",
  unusual: "Unusual",
};

/**
 * Pure: order and format MCP forecast rows so forecast periods sit at the TOP (newest/forecast first),
 * numbers use comma grouping and 2 decimals (or whole integers for counts), and multi-currency rows are separated cleanly.
 */
export function formatForecastTable(
  rawColumns: string[],
  rawRows: (string | null)[][],
  defaultCurrency?: string | null,
  opts?: { integerCount?: boolean; mode?: "forecast" | "anomalies"; weeklyWindow?: boolean },
): {
  columns: string[];
  rows: (string | null)[][];
  sections?: Array<{ label: string; rows: (string | null)[][] }>;
  numericCols: boolean[];
} {
  if (rawRows.length === 0) {
    return {
      columns: rawColumns.map((c) => human(c)),
      rows: [],
      numericCols: rawColumns.map(() => false),
    };
  }
  const periodIdx = rawColumns.findIndex((c) => PERIOD_COL_RE.test(c));
  const flagIdx = rawColumns.findIndex((c) => FORECAST_FLAG_COL_RE.test(c));
  const ccyIdx = rawColumns.findIndex((c) => CURRENCY_COL_RE.test(c));
  const isAnomalyTable = opts?.mode === "anomalies";
  const weeklyWindow = Boolean(opts?.weeklyWindow);
  const integerCount = Boolean(opts?.integerCount);

  const isForecastRow = (row: (string | null)[]): boolean => {
    if (flagIdx >= 0) {
      return FORECAST_VAL_RE.test(String(row[flagIdx] ?? "").trim());
    }
    return false;
  };

  const sortRowsNewestForecastFirst = (list: (string | null)[][]): (string | null)[][] =>
    [...list].sort((a, b) => {
      const af = isForecastRow(a) ? 0 : 1;
      const bf = isForecastRow(b) ? 0 : 1;
      if (af !== bf) return af - bf;
      if (periodIdx >= 0) {
        const ap = String(a[periodIdx] ?? "");
        const bp = String(b[periodIdx] ?? "");
        if (ap !== bp) return bp.localeCompare(ap);
      }
      return 0;
    });

  // Detect distinct currencies when a currency column is present
  const distinctCurrencies =
    ccyIdx >= 0
      ? [...new Set(rawRows.map((r) => String(r[ccyIdx] ?? "").trim().toUpperCase()).filter(Boolean))]
      : [];
  const splitByCurrency = distinctCurrencies.length > 1;

  // When splitting into currency sections, drop the redundant Currency column from the inner table
  const keptIndices = rawColumns
    .map((_, idx) => idx)
    .filter((idx) => !(splitByCurrency && idx === ccyIdx));

  const colMap = weeklyWindow ? ANOMALY_COL_LABELS_WEEKLY : ANOMALY_COL_LABELS_DEFAULT;
  const outCols = keptIndices.map((idx) => {
    const col = rawColumns[idx];
    const lower = col.trim().toLowerCase();
    if (isAnomalyTable && colMap[lower]) return colMap[lower];
    if (FORECAST_FLAG_COL_RE.test(col)) return "Series";
    return human(col);
  });

  const numericCols = keptIndices.map((origIdx) => {
    const col = rawColumns[origIdx];
    if (PERIOD_COL_RE.test(col) || CURRENCY_COL_RE.test(col) || FORECAST_FLAG_COL_RE.test(col)) return false;
    const filled = rawRows.map((r) => r[origIdx]).filter((v): v is string => Boolean(v && v.trim()));
    return filled.length > 0 && filled.every((v) => NUMERIC_CELL_RE.test(v.trim()));
  });

  const formatRow = (row: (string | null)[], rowCurrency: string | null): (string | null)[] =>
    keptIndices.map((origIdx, outIdx) => {
      const col = rawColumns[origIdx];
      const cell = row[origIdx];
      if (cell === null || cell === undefined) return "";
      if (origIdx === periodIdx) return formatForecastPeriod(cell);
      if (origIdx === ccyIdx) return cell.trim().toUpperCase();
      if (origIdx === flagIdx) {
        const s = cell.trim();
        if (/^(true|1|yes|forecast|projected|predicted)$/i.test(s)) return "Forecast";
        if (/^(false|0|no|actual|historical)$/i.test(s)) return "Actual";
        return s ? s[0].toUpperCase() + s.slice(1) : "";
      }
      if (numericCols[outIdx]) {
        // In multi-currency anomaly tables, the currency section header ("CAD" / "USD") already names
        // the unit, so omitting repeated currency codes per cell prevents right-column clipping.
        const attachCcy =
          rowCurrency &&
          !(isAnomalyTable && splitByCurrency) &&
          /(^|_)(value|amount|total|revenue|cost|price|spend|projected|forecast|lower|upper|balance|current|usual|lowest|highest)$/i.test(col)
            ? rowCurrency
            : null;
        if (isAnomalyTable && !/(^|_)(unusual|z_score|pct|percent|rate)$/i.test(col)) {
          const n = Number(cell.trim());
          if (Number.isFinite(n) && Math.abs(n) >= 1000) {
            const compactNum = Math.round(n).toLocaleString("en-US", { maximumFractionDigits: 0 });
            return attachCcy ? `${compactNum} ${attachCcy}` : compactNum;
          }
        }
        return formatResearchNumber(cell, col, attachCcy, integerCount);
      }
      return cell;
    });

  if (splitByCurrency) {
    const sections = distinctCurrencies.map((ccy) => {
      const matching = sortRowsNewestForecastFirst(
        rawRows.filter((r) => String(r[ccyIdx] ?? "").trim().toUpperCase() === ccy),
      );
      return {
        label: ccy,
        rows: matching.map((r) => formatRow(r, ccy)),
      };
    });
    return {
      columns: outCols,
      rows: sections.flatMap((s) => s.rows),
      sections,
      numericCols,
    };
  }

  const singleCcy = distinctCurrencies[0] ?? (defaultCurrency && /^[A-Z]{3}$/.test(defaultCurrency) ? defaultCurrency : null);
  const sorted = sortRowsNewestForecastFirst(rawRows);
  return {
    columns: outCols,
    rows: sorted.map((r) => formatRow(r, singleCcy)),
    numericCols,
  };
}

/** Pure: compute a simple linear-trend 3-period projection from a tile's numeric series when MCP is unavailable. */
export function computeLocalForecast(data: InsightResult): ResearchTable | null {
  const series = data.drawn?.series?.[0];
  const labels = data.drawn?.labels ?? [];
  const ccy = data.drawn?.currency && /^[A-Z]{3}$/.test(data.drawn.currency) ? data.drawn.currency : null;
  const pts: { x: number; label: string; y: number }[] = [];
  if (series && labels.length >= 3) {
    for (let i = 0; i < labels.length; i++) {
      const v = series.values[i];
      if (typeof v === "number" && Number.isFinite(v)) pts.push({ x: i, label: labels[i], y: v });
    }
  }
  if (pts.length < 3) return null;
  const n = pts.length;
  const mx = pts.reduce((s, p) => s + p.x, 0) / n;
  const my = pts.reduce((s, p) => s + p.y, 0) / n;
  const num = pts.reduce((s, p) => s + (p.x - mx) * (p.y - my), 0);
  const den = pts.reduce((s, p) => s + (p.x - mx) ** 2, 0) || 1;
  const slope = num / den;
  const intercept = my - slope * mx;
  const rows: (string | null)[][] = [1, 2, 3].map((step) => {
    const projected = Math.max(0, intercept + slope * (n - 1 + step));
    const delta = my !== 0 ? ((projected - my) / Math.abs(my)) * 100 : 0;
    const formatted = projected.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    return [
      `+${step} ${step === 1 ? "period" : "periods"}`,
      ccy ? `${formatted} ${ccy}` : formatted,
      `${delta >= 0 ? "+" : ""}${delta.toFixed(1)}% vs avg`,
    ];
  });
  const dir = slope > 0 ? "upward" : slope < 0 ? "downward" : "flat";
  const slopeFmt = slope.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return {
    summary: `Linear trend over ${n} periods is ${dir} (${slope >= 0 ? "+" : ""}${slopeFmt}${ccy ? ` ${ccy}` : ""} per period).`,
    columns: ["Horizon", ccy ? `Projected (${ccy})` : "Projected", "Vs historical avg"],
    rows,
    numericCols: [false, true, true],
    source: "statistical",
  };
}

/** Pure: flag points >= 2.0 standard deviations from historical mean (matching backend UNUSUAL_LINE = 2.0). */
export function computeLocalAnomalies(data: InsightResult): ResearchTable | null {
  const series = data.drawn?.series?.[0];
  const labels = data.drawn?.labels ?? [];
  const pts: { label: string; y: number }[] = [];
  if (series && labels.length >= 4) {
    for (let i = 0; i < labels.length; i++) {
      const v = series.values[i];
      if (typeof v === "number" && Number.isFinite(v)) pts.push({ label: labels[i], y: v });
    }
  }
  if (pts.length < 4) return null;
  const mean = pts.reduce((s, p) => s + p.y, 0) / pts.length;
  const variance = pts.reduce((s, p) => s + (p.y - mean) ** 2, 0) / (pts.length - 1);
  const sd = Math.sqrt(variance);
  if (sd === 0) {
    return {
      summary: `All ${pts.length} periods sit at ${mean.toLocaleString("en-CA", { maximumFractionDigits: 1 })} with zero spread.`,
      columns: ["Period", "Value", "Z-score"],
      rows: [],
      source: "statistical",
    };
  }
  const scored = pts
    .map((p) => ({ ...p, z: (p.y - mean) / sd }))
    .filter((p) => Math.abs(p.z) >= 1.5)
    .sort((a, b) => Math.abs(b.z) - Math.abs(a.z));
  const flagged = scored.filter((p) => Math.abs(p.z) >= 2.0);
  const rows: (string | null)[][] = scored.slice(0, 6).map((p) => [
    p.label,
    p.y.toLocaleString("en-CA", { maximumFractionDigits: 1 }),
    `${p.z >= 0 ? "+" : ""}${p.z.toFixed(1)} SD`,
    Math.abs(p.z) >= 2.0 ? "Unusual" : "Notable",
  ]);
  return {
    summary:
      flagged.length > 0
        ? `Found ${flagged.length} statistically unusual ${flagged.length === 1 ? "period" : "periods"} (past 2.0 spreads from mean ${mean.toLocaleString("en-CA", { maximumFractionDigits: 1 })}).`
        : `No period crosses 2.0 spreads from the mean (${mean.toLocaleString("en-CA", { maximumFractionDigits: 1 })}, spread ${sd.toLocaleString("en-CA", { maximumFractionDigits: 1 })}).`,
    columns: ["Period", "Value", "Spread", "Flag"],
    rows,
    source: "statistical",
  };
}

async function runGenieMcpMeasure(
  args: Record<string, unknown>,
  timeoutMs = MCP_TIMEOUT_MS,
): Promise<{ payload: Record<string, unknown> | null; error?: string; timedOut?: boolean }> {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), timeoutMs);
  try {
    const res = await fetch("/api/mcp", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      signal: ctl.signal,
      body: JSON.stringify({
        jsonrpc: "2.0",
        id: Date.now(),
        method: "tools/call",
        params: { name: "genie_run_measure", arguments: args },
      }),
    });
    if (!res.ok) return { payload: null, error: `HTTP ${res.status}` };
    const json = (await res.json()) as unknown;
    return parseMcpToolPayload(json);
  } catch (err) {
    if (ctl.signal.aborted) {
      return { payload: null, error: "This took too long. Try again.", timedOut: true };
    }
    throw err;
  } finally {
    clearTimeout(timer);
  }
}

/**
 * Genie Deep Research Mode (`Why?`, `Forecast`, `Anomalies`) + Accuracy Feedback Loop
 * that writes verdicts directly into Benchmarks and sends flagged notes to Feedback triage.
 */
export function DeepResearchPanel({
  item,
  data,
  initialMode = null,
  hasMeasureWhy = false,
  onAskPrompt,
  onPreserveScroll,
}: {
  item: InsightInfo;
  data: InsightResult;
  initialMode?: ResearchMode | null;
  hasMeasureWhy?: boolean;
  onAskPrompt?: (prompt: string) => void;
  onPreserveScroll?: (fn: () => void) => void;
}) {
  // a forecast or anomaly scan asked for from the card's menu is read as the panel opens; before
  // 12-02 it only set the tab, and the panel showed an empty box with nothing reading
  const startsReading = initialMode === "forecast" || initialMode === "anomalies";
  const [mode, setMode] = useState<ResearchMode | null>(startsReading ? null : initialMode);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<ResearchTable | null>(null);
  const reqGenRef = useRef(0);

  // Accuracy feedback state (feeds Benchmarks + /api/feedback/note)
  const checkId = item.measure ? `measure_check_${item.measure.id}` : `tile_check_${item.id}`;
  const [verdict, setVerdict] = useState<"verified" | "flagged" | null>(() => {
    const stored = loadStoredBenchmarks();
    return stored.verdicts[checkId]?.status ?? null;
  });
  const [flagOpen, setFlagOpen] = useState(false);
  const [flagNote, setFlagNote] = useState("");
  const [feedbackSaving, setFeedbackSaving] = useState(false);
  const [feedbackNotice, setFeedbackNotice] = useState<string | null>(null);

  const started = useRef(false);
  useEffect(() => {
    if (started.current || !startsReading || !initialMode) return;
    started.current = true;
    void runAnalysis(initialMode);
  }); // eslint-disable-line react-hooks/exhaustive-deps

  const runAnalysis = async (nextMode: ResearchMode) => {
    const applyState = (fn: () => void) => (onPreserveScroll ? onPreserveScroll(fn) : fn());
    if (mode === nextMode && !error) {
      applyState(() => setMode(null));
      return;
    }
    applyState(() => {
      setMode(nextMode);
      setError(null);
      setResult(null);
    });

    if (nextMode === "why") {
      if (!hasMeasureWhy && onAskPrompt) {
        onAskPrompt(`Why did "${item.title}" change recently? Break down the main drivers.`);
      }
      return;
    }

    const measureId = item.measure?.id || (item.id.startsWith("measure_") ? item.id.slice("measure_".length) : null);
    const reqId = ++reqGenRef.current;
    setBusy(true);
    try {
      if (measureId) {
        const mcpArgs = nextMode === "forecast" ? { id: measureId, forecast: 3 } : { id: measureId, unusual: true };
        const got = await runGenieMcpMeasure(mcpArgs, MCP_TIMEOUT_MS);
        if (reqGenRef.current !== reqId) return;
        if (got.payload) {
          const table = normalizeMcpRows(got.payload);
          if (table.rows.length > 0 || table.columns.length > 0) {
            const rawSeriesVals =
              data.drawn?.series?.[0]?.values ??
              data.drawn?.panels?.[0]?.series?.[0]?.values ??
              (() => {
                const vi = (data.columns ?? []).indexOf("value");
                return vi >= 0
                  ? (data.rows ?? []).map((r) => {
                      const n = Number(r[vi]);
                      return Number.isFinite(n) ? n : null;
                    })
                  : [];
              })();
            const tileVals = rawSeriesVals.filter(
              (v): v is number => typeof v === "number" && Number.isFinite(v),
            );
            const isCountMetric =
              !data.drawn?.currency &&
              !table.columns.some((c) => CURRENCY_COL_RE.test(c)) &&
              tileVals.length > 0 &&
              tileVals.every((v) => Number.isInteger(v));
            const sqlStr = typeof got.payload.sql === "string" ? got.payload.sql : "";
            const isWeeklyWindow =
              nextMode === "anomalies" &&
              (table.columns.some((c) => /^periods_before$/i.test(c)) ||
                /\/\s*604800\b|7\s*days?\b|date_trunc\('week'/i.test(sqlStr) ||
                (table.columns.some((c) => /^usual$/i.test(c)) &&
                  tileVals.length >= 2 &&
                  (() => {
                    const avgTile = tileVals.reduce((a, b) => a + Math.abs(b), 0) / tileVals.length;
                    const uIdx = table.columns.findIndex((c) => /^usual$/i.test(c));
                    const uVal = uIdx >= 0 ? Math.abs(Number(table.rows[0]?.[uIdx] ?? NaN)) : NaN;
                    return Number.isFinite(uVal) && avgTile > 0 && uVal > 0 && uVal < avgTile * 0.45;
                  })()));
            if (nextMode === "forecast") {
              const formatted = formatForecastTable(table.columns, table.rows, data.drawn?.currency, {
                integerCount: isCountMetric,
                mode: "forecast",
              });
              setResult({
                summary: `3-month forecast for ${item.title}.`,
                columns: formatted.columns,
                rows: formatted.rows,
                sections: formatted.sections,
                numericCols: formatted.numericCols,
                sql: sqlStr || null,
                source: "mcp",
              });
            } else {
              const formatted = formatForecastTable(table.columns, table.rows, data.drawn?.currency, {
                integerCount: isCountMetric,
                mode: "anomalies",
                weeklyWindow: isWeeklyWindow,
              });
              setResult({
                summary: isWeeklyWindow
                  ? `Weekly anomaly scan (7-day rolling buckets, vs monthly chart above) for ${item.title}.`
                  : `Anomaly scan for ${item.title}.`,
                columns: formatted.columns,
                rows: formatted.rows,
                sections: formatted.sections,
                numericCols: formatted.numericCols,
                sql: sqlStr || null,
                source: "mcp",
              });
            }
            return;
          }
        }
        // Fallback to statistical summary on tile series if measure doesn't support MCP forecast/unusual or timed out
        const local = nextMode === "forecast" ? computeLocalForecast(data) : computeLocalAnomalies(data);
        if (local) {
          setResult(local);
          return;
        }
        setError(got.error || "Not enough historical periods to run this analysis.");
      } else {
        const local = nextMode === "forecast" ? computeLocalForecast(data) : computeLocalAnomalies(data);
        if (local) {
          setResult(local);
        } else if (onAskPrompt) {
          onAskPrompt(
            nextMode === "forecast"
              ? `Forecast "${item.title}" for the next 3 periods based on historical data.`
              : `What is unusual or anomalous in "${item.title}" right now?`,
          );
        } else {
          setError("Not enough historical series points on this tile to run statistical analysis.");
        }
      }
    } catch (err) {
      if (reqGenRef.current !== reqId) return;
      const local = nextMode === "forecast" ? computeLocalForecast(data) : computeLocalAnomalies(data);
      if (local) setResult(local);
      else setError(plainError(err));
    } finally {
      if (reqGenRef.current === reqId) setBusy(false);
    }
  };

  const recordVerdict = async (next: "verified" | "flagged", noteText = "") => {
    setFeedbackSaving(true);
    setFeedbackNotice(null);
    const now = new Date().toISOString();
    const stored = loadStoredBenchmarks();
    stored.verdicts[checkId] = { status: next, at: now };
    saveStoredBenchmarks(stored);
    setVerdict(next);
    setFlagOpen(false);
    try {
      await sendNoteFeedback({
        kind: "page",
        label: item.title,
        note:
          next === "verified"
            ? `Verified chart "${item.title}" (${item.id})`
            : `Flagged chart "${item.title}" (${item.id}): ${noteText.trim() || "Needs accuracy review"}`,
        page: `/insights#insight-${item.id}`,
      });
      setFeedbackNotice(next === "verified" ? "Marked accurate." : "Flagged and sent for review.");
    } catch {
      setFeedbackNotice(next === "verified" ? "Marked accurate." : "Flagged.");
    } finally {
      setFeedbackSaving(false);
      setFlagNote("");
    }
  };

  const chip = (active: boolean) =>
    cn(
      "inline-flex h-7 items-center gap-1.5 rounded-md border px-2.5 text-[12px] font-medium transition-colors cursor-pointer",
      active
        ? "border-accent bg-accent-soft text-accent"
        : "border-border bg-bg text-fg hover:border-border-strong hover:bg-hover",
    );

  return (
    <div className="space-y-2.5 rounded-lg border border-border/80 bg-surface/40 p-2.5" data-testid={`deep-research-${item.id}`}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Deep analysis actions">
          <button
            type="button"
            aria-pressed={mode === "why"}
            onClick={() => void runAnalysis("why")}
            data-testid={`research-why-${item.id}`}
            className={chip(mode === "why")}
          >
            <GitBranch className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
            Why did this change?
          </button>
          <button
            type="button"
            aria-pressed={mode === "forecast"}
            onClick={() => void runAnalysis("forecast")}
            data-testid={`research-forecast-${item.id}`}
            className={chip(mode === "forecast")}
          >
            <TrendingUp className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
            Forecast
          </button>
          <button
            type="button"
            aria-pressed={mode === "anomalies"}
            onClick={() => void runAnalysis("anomalies")}
            data-testid={`research-anomalies-${item.id}`}
            className={chip(mode === "anomalies")}
          >
            <AlertTriangle className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
            Anomalies
          </button>
        </div>

        {/* Accuracy Feedback Loop */}
        <div className="flex items-center gap-1" role="group" aria-label={`Rate accuracy of ${item.title}`}>
          <span className="mr-1 text-[11.5px] text-faint">Accurate?</span>
          <button
            type="button"
            disabled={feedbackSaving}
            aria-pressed={verdict === "verified"}
            aria-label={`Mark ${item.title} accurate`}
            onClick={() => void recordVerdict("verified")}
            data-testid={`tile-feedback-up-${item.id}`}
            className={cn(
              "inline-flex size-7 items-center justify-center rounded-md border transition-colors cursor-pointer disabled:opacity-50",
              verdict === "verified"
                ? "border-ok/40 bg-ok/10 text-ok"
                : "border-border bg-bg text-muted hover:border-border-strong hover:text-fg",
            )}
          >
            <ThumbsUp className="size-3.5" strokeWidth={2} aria-hidden />
          </button>
          <button
            type="button"
            disabled={feedbackSaving}
            aria-pressed={verdict === "flagged"}
            aria-label={`Flag ${item.title} as inaccurate`}
            onClick={() => setFlagOpen((v) => !v)}
            data-testid={`tile-feedback-down-${item.id}`}
            className={cn(
              "inline-flex size-7 items-center justify-center rounded-md border transition-colors cursor-pointer disabled:opacity-50",
              verdict === "flagged"
                ? "border-late/40 bg-late/10 text-late"
                : "border-border bg-bg text-muted hover:border-border-strong hover:text-fg",
            )}
          >
            <ThumbsDown className="size-3.5" strokeWidth={2} aria-hidden />
          </button>
        </div>
      </div>

      {flagOpen && (
        <form
          className="flex flex-wrap items-center gap-1.5 rounded-md border border-border bg-bg p-2"
          onSubmit={(e) => {
            e.preventDefault();
            void recordVerdict("flagged", flagNote);
          }}
          data-testid={`tile-flag-form-${item.id}`}
        >
          <input
            type="text"
            value={flagNote}
            onChange={(e) => setFlagNote(e.target.value)}
            placeholder="What looks wrong or what number did you expect?"
            aria-label="Accuracy issue note"
            className="h-7 min-w-[200px] flex-1 bg-transparent px-1 text-[12px] text-fg outline-none placeholder:text-faint"
          />
          <button
            type="submit"
            disabled={feedbackSaving}
            className="inline-flex h-7 items-center rounded-md bg-fg px-2.5 text-[11.5px] font-medium text-bg hover:opacity-90 disabled:opacity-50 cursor-pointer"
          >
            Submit flag
          </button>
          <button
            type="button"
            onClick={() => setFlagOpen(false)}
            className="inline-flex h-7 items-center rounded-md border border-border px-2 text-[11.5px] text-muted hover:text-fg cursor-pointer"
          >
            Cancel
          </button>
        </form>
      )}

      {feedbackNotice && (
        <p className="inline-flex items-center gap-1 text-[11.5px] text-muted" role="status" data-testid={`tile-feedback-status-${item.id}`}>
          <Check className="size-3 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
          {feedbackNotice}
        </p>
      )}

      {/* Active Deep Research Output */}
      {mode === "why" && hasMeasureWhy && (
        <div className="rounded-md border border-border/70 bg-bg p-2.5" data-testid={`deep-why-${item.id}`}>
          <WhyDidItChange
            id={item.id}
            testId={`deep-why-body-${item.id}`}
            autoStart
            currency={data.drawn?.currency ?? null}
          />
        </div>
      )}

      {(mode === "forecast" || mode === "anomalies") && (
        <div className="space-y-2 rounded-md border border-border/70 bg-bg p-2.5 text-[12px]" data-testid={`deep-${mode}-${item.id}`}>
          {busy ? (
            <div className="space-y-2 py-1" aria-busy="true">
              <div className="flex items-center gap-2 text-muted">
                <Loader2 className="size-3.5 animate-spin shrink-0" aria-hidden />
                <span>{mode === "forecast" ? "Computing forecast" : "Scanning for unusual periods"}</span>
              </div>
              <div className="skeleton h-3 w-3/4" />
              <div className="skeleton h-3 w-1/2" />
            </div>
          ) : error ? (
            <p className="text-late" role="alert">{error}</p>
          ) : result ? (
            <>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <p className="font-medium text-fg">{result.summary}</p>
                <span className="inline-flex items-center gap-1 text-[11px] text-faint">
                  <Activity className="size-3 shrink-0" aria-hidden />
                  {result.source === "mcp" ? "Worked out from the records" : "Read from the chart's points"}
                </span>
              </div>
              {result.rows.length > 0 && (
                <div className="max-h-56 w-full max-w-full overflow-x-auto overflow-y-auto rounded-md border border-border/60">
                  <table className="w-full table-auto border-collapse text-left text-[11px]">
                    <thead className="sticky top-0 z-10 border-b border-border bg-surface text-muted">
                      <tr>
                        {result.columns.map((col, idx) => (
                          <th
                            key={col}
                            className={cn(
                              mode === "anomalies" ? "px-1.5 py-1 font-medium whitespace-nowrap" : "px-2 py-1.5 font-medium whitespace-nowrap",
                              result.numericCols?.[idx] && "text-right",
                            )}
                          >
                            {col}
                          </th>
                        ))}
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-border/60">
                      {result.sections && result.sections.length > 1
                        ? result.sections.flatMap((sec) => [
                            <tr key={`sec-${sec.label}`} className="bg-surface/70">
                              <td
                                colSpan={result.columns.length}
                                className="px-1.5 py-1 text-[10.5px] font-semibold uppercase tracking-[0.04em] text-muted"
                              >
                                {sec.label}
                              </td>
                            </tr>,
                            ...sec.rows.map((r, i) => (
                              <tr key={`${sec.label}-${i}`}>
                                {r.map((cell, j) => (
                                  <td
                                    key={j}
                                    className={cn(
                                      mode === "anomalies" ? "px-1.5 py-1 tabular-nums whitespace-nowrap" : "px-2 py-1.5 tabular-nums whitespace-nowrap",
                                      result.numericCols?.[j] && "text-right",
                                    )}
                                  >
                                    {cell ?? ""}
                                  </td>
                                ))}
                              </tr>
                            )),
                          ])
                        : result.rows.map((r, i) => (
                            <tr key={i}>
                              {r.map((cell, j) => (
                                <td
                                  key={j}
                                  className={cn(
                                    mode === "anomalies" ? "px-1.5 py-1 tabular-nums whitespace-nowrap" : "px-2 py-1.5 tabular-nums whitespace-nowrap",
                                    result.numericCols?.[j] && "text-right",
                                  )}
                                >
                                  {cell ?? ""}
                                </td>
                              ))}
                            </tr>
                          ))}
                    </tbody>
                  </table>
                </div>
              )}
            </>
          ) : null}
        </div>
      )}
    </div>
  );
}
