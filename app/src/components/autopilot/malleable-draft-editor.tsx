"use client";

// Malleable Preliminary Draft Quote / PO / Sales Order Line Editor rendered directly inside
// Assist cards whenever a piece or item prepares structured commercial lines. Recalculates
// Dual USD + CAD totals and Gross Margin % live on every keystroke, flags negative/thin
// (<20%) margin or unattributed FX rates, and serializes cleanly into the prepared write
// payload before the existing 2-step confirmation flow.
import { AlertTriangle, Calculator, Columns3, Plus, Trash2 } from "@/lib/icons";
import { useMemo, useState } from "react";
import type { AssistJob, AssistPiece, PreparedItem } from "@/lib/api";
import { QuoteScenarioStudio } from "./quote-scenario-studio";

export type StructuredDraftOperation =
  | "sales_quote_create"
  | "purchase_order_create"
  | "sales_order_create"
  | "structured_draft";

export type DraftCurrency = "USD" | "CAD";

export type MalleableDraftLine = {
  id: string;
  item: string;
  packagingNote: string;
  quantity: number;
  unitCostCad: number;
  unitPrice: number;
  priceCurrency: DraftCurrency;
  uom?: string;
  raw?: Record<string, unknown>;
};

export type MalleableDraftModel = {
  operation: StructuredDraftOperation;
  operationLabel: string;
  lineKey: "salesQuoteLines" | "purchaseOrderLines" | "salesOrderLines" | "lines";
  currency: DraftCurrency;
  fxRate: number;
  fxSource: string;
  fxDate: string;
  lines: MalleableDraftLine[];
};

export type LineCalc = {
  id: string;
  unitPriceUsd: number;
  unitPriceCad: number;
  extCostCad: number;
  extCostUsd: number;
  extTotalUsd: number;
  extTotalCad: number;
  grossProfitCad: number;
  grossMarginPct: number | null;
  isNegativeMargin: boolean;
  isThinMargin: boolean;
};

export type DraftTotals = {
  lines: LineCalc[];
  totalUsd: number;
  totalCad: number;
  totalCostCad: number;
  totalCostUsd: number;
  grossProfitCad: number;
  grossProfitUsd: number;
  grossMarginPct: number | null;
  isNegativeMargin: boolean;
  isThinMargin: boolean;
  fxUnattributed: boolean;
  fxInvalid: boolean;
};

const SUPPORTED_OP_MAP: Record<string, StructuredDraftOperation> = {
  sales_quote_create: "sales_quote_create",
  create_quote: "sales_quote_create",
  purchase_order_create: "purchase_order_create",
  create_purchase_order: "purchase_order_create",
  sales_order_create: "sales_order_create",
  create_sales_order: "sales_order_create",
};

const OP_LABELS: Record<StructuredDraftOperation, string> = {
  sales_quote_create: "Preliminary Sales Quote",
  purchase_order_create: "Preliminary Purchase Order",
  sales_order_create: "Preliminary Sales Order",
  structured_draft: "Preliminary Line Draft",
};

const LINE_KEYS: Array<"salesQuoteLines" | "purchaseOrderLines" | "salesOrderLines" | "lines"> = [
  "salesQuoteLines",
  "purchaseOrderLines",
  "salesOrderLines",
  "lines",
];

function asNum(v: unknown, fallback = 0): number {
  if (typeof v === "number" && Number.isFinite(v)) return v;
  if (typeof v === "string") {
    const parsed = Number(v.replace(/[$,\s]/g, ""));
    if (Number.isFinite(parsed)) return parsed;
  }
  return fallback;
}

function asCurrency(v: unknown, fallback: DraftCurrency = "USD"): DraftCurrency {
  const s = String(v ?? "").trim().toUpperCase();
  if (s === "CAD") return "CAD";
  if (s === "USD") return "USD";
  return fallback;
}

function parseRawLines(
  rawLines: unknown[],
  defaultCurrency: DraftCurrency,
  operation: StructuredDraftOperation,
): MalleableDraftLine[] {
  return rawLines
    .filter((entry): entry is Record<string, unknown> => Boolean(entry && typeof entry === "object"))
    .map((entry, idx) => {
      const itemCode = String(entry.lineObjectNumber ?? entry.item ?? entry.sku ?? "").trim();
      const desc = String(entry.description ?? "").trim();
      const itemLabel =
        itemCode && desc && !desc.toLowerCase().includes(itemCode.toLowerCase())
          ? `${itemCode} - ${desc}`
          : desc || itemCode || `Line ${idx + 1}`;
      const packagingNote = String(entry.packaging_note ?? entry.packagingNote ?? entry.packaging ?? "").trim();
      const quantity = Math.max(0, asNum(entry.quantity ?? entry.qty, 1));
      const directCost = asNum(entry.directUnitCost, NaN);
      const explicitCostCad = asNum(entry.unit_cost_cad ?? entry.unitCostCad ?? entry.unit_cost, NaN);
      const explicitPrice = asNum(entry.unitPrice ?? entry.unit_price ?? entry.price, NaN);
      const isPO = operation === "purchase_order_create";
      const unitCostCad = Number.isFinite(explicitCostCad)
        ? Math.max(0, explicitCostCad)
        : isPO && Number.isFinite(directCost)
          ? Math.max(0, directCost)
          : 0;
      const unitPrice = Number.isFinite(explicitPrice)
        ? Math.max(0, explicitPrice)
        : Number.isFinite(directCost)
          ? Math.max(0, directCost)
          : unitCostCad;
      const priceCurrency = asCurrency(entry.currency ?? entry.currencyCode, defaultCurrency);
      return {
        id: `line-${idx + 1}`,
        item: itemLabel,
        packagingNote,
        quantity,
        unitCostCad,
        unitPrice,
        priceCurrency,
        uom: typeof entry.unitOfMeasureCode === "string" ? entry.unitOfMeasureCode : undefined,
        raw: { ...entry },
      };
    });
}

function defaultLineKeyFor(op: StructuredDraftOperation): MalleableDraftModel["lineKey"] {
  if (op === "sales_quote_create") return "salesQuoteLines";
  if (op === "purchase_order_create") return "purchaseOrderLines";
  if (op === "sales_order_create") return "salesOrderLines";
  return "lines";
}

function extractFromPayload(
  opRaw: string | undefined,
  change: Record<string, unknown> | undefined,
): MalleableDraftModel | null {
  if (!change || typeof change !== "object") return null;
  const opNorm = String(opRaw ?? change.operation ?? "").trim().toLowerCase();
  const mappedOp = SUPPORTED_OP_MAP[opNorm];
  const isKnownOp = Boolean(mappedOp);

  let foundKey: MalleableDraftModel["lineKey"] | null = null;
  let rawLines: unknown[] = [];
  for (const key of LINE_KEYS) {
    const val = change[key];
    if (Array.isArray(val) && val.length > 0) {
      foundKey = key;
      rawLines = val;
      break;
    }
  }

  if (!isKnownOp && rawLines.length === 0) return null;

  const operation: StructuredDraftOperation = mappedOp
    ?? (foundKey === "salesQuoteLines"
      ? "sales_quote_create"
      : foundKey === "purchaseOrderLines"
        ? "purchase_order_create"
        : foundKey === "salesOrderLines"
          ? "sales_order_create"
          : "structured_draft");

  const currency = asCurrency(change.currencyCode ?? change.currency, "USD");
  const fxRateRaw = asNum(change.fx_rate ?? change.fxRate, NaN);
  const fxRate = Number.isFinite(fxRateRaw) && fxRateRaw > 0 ? fxRateRaw : NaN;   // never a constant: no stated rate, none shown
  const fxSource = String(change.fx_source ?? change.fxSource ?? "").trim();
  const fxDate = String(change.fx_date ?? change.fxDate ?? "").trim();
  const lines = parseRawLines(rawLines, currency, operation);

  if (lines.length === 0 && isKnownOp) {
    lines.push({
      id: "line-1",
      item: String(change.description ?? change.item ?? "Line item 1"),
      packagingNote: String(change.packaging_note ?? ""),
      quantity: Math.max(0, asNum(change.quantity, 1)),
      unitCostCad: Math.max(0, asNum(change.unit_cost_cad ?? change.directUnitCost, 0)),
      unitPrice: Math.max(0, asNum(change.unitPrice ?? change.unit_price, 0)),
      priceCurrency: currency,
    });
  }

  return {
    operation,
    operationLabel: OP_LABELS[operation],
    lineKey: foundKey ?? defaultLineKeyFor(operation),
    currency,
    fxRate,
    fxSource,
    fxDate,
    lines,
  };
}

/** Extract an editable Quote / PO / Sales Order draft model from an AssistPiece, if present. */
export function extractStructuredDraftFromPiece(piece: AssistPiece): {
  proposalIndex: number;
  model: MalleableDraftModel;
} | null {
  const proposals = piece.proposals ?? [];
  for (let i = 0; i < proposals.length; i += 1) {
    const p = proposals[i];
    const args = p?.arguments;
    const model = extractFromPayload(
      args?.operation ?? p?.tool,
      args?.change as Record<string, unknown> | undefined,
    );
    if (model) {
      return { proposalIndex: i, model };
    }
  }
  return null;
}

/** Extract an editable Quote / PO / Sales Order draft model from a PreparedItem, if present. */
export function extractStructuredDraftFromItem(item: PreparedItem): MalleableDraftModel | null {
  const writes = (item.prepared_writes ?? []) as Array<Record<string, unknown>>;
  for (const w of writes) {
    const change = (w.change ?? w.payload ?? w) as Record<string, unknown>;
    const model = extractFromPayload(typeof w.operation === "string" ? w.operation : undefined, change);
    if (model) return model;
  }
  return null;
}

/** Compute live Dual USD + CAD totals, gross margin %, and risk flags. */
export function computeMalleableDraftTotals(model: MalleableDraftModel): DraftTotals {
  const fxInvalid = !Number.isFinite(model.fxRate) || model.fxRate <= 0;
  const fx = fxInvalid ? 1 : model.fxRate;
  const fxUnattributed = fxInvalid || !model.fxSource.trim() || !model.fxDate.trim();

  let totalUsd = 0;
  let totalCad = 0;
  let totalCostCad = 0;
  let anyNeg = false;
  let anyThin = false;

  const lines: LineCalc[] = model.lines.map((line) => {
    const qty = Math.max(0, Number.isFinite(line.quantity) ? line.quantity : 0);
    const costCad = Math.max(0, Number.isFinite(line.unitCostCad) ? line.unitCostCad : 0);
    const price = Math.max(0, Number.isFinite(line.unitPrice) ? line.unitPrice : 0);
    const unitPriceUsd = line.priceCurrency === "USD" ? price : price / fx;
    const unitPriceCad = line.priceCurrency === "CAD" ? price : price * fx;

    const extCostCad = qty * costCad;
    const extCostUsd = extCostCad / fx;
    const extTotalUsd = qty * unitPriceUsd;
    const extTotalCad = qty * unitPriceCad;
    const grossProfitCad = extTotalCad - extCostCad;
    const grossMarginPct =
      extTotalCad > 0 ? (grossProfitCad / extTotalCad) * 100 : extCostCad > 0 ? -100 : null;
    const isNegativeMargin = grossMarginPct !== null && grossMarginPct < 0;
    const isThinMargin = grossMarginPct !== null && grossMarginPct >= 0 && grossMarginPct < 20;

    if (isNegativeMargin) anyNeg = true;
    if (isThinMargin) anyThin = true;

    totalUsd += extTotalUsd;
    totalCad += extTotalCad;
    totalCostCad += extCostCad;

    return {
      id: line.id,
      unitPriceUsd,
      unitPriceCad,
      extCostCad,
      extCostUsd,
      extTotalUsd,
      extTotalCad,
      grossProfitCad,
      grossMarginPct,
      isNegativeMargin,
      isThinMargin,
    };
  });

  const totalCostUsd = totalCostCad / fx;
  const grossProfitCad = totalCad - totalCostCad;
  const grossProfitUsd = grossProfitCad / fx;
  const grossMarginPct =
    totalCad > 0 ? (grossProfitCad / totalCad) * 100 : totalCostCad > 0 ? -100 : null;
  const isNegativeMargin = anyNeg || (grossMarginPct !== null && grossMarginPct < 0);
  const isThinMargin = !isNegativeMargin && (anyThin || (grossMarginPct !== null && grossMarginPct < 20));

  return {
    lines,
    totalUsd,
    totalCad,
    totalCostCad,
    totalCostUsd,
    grossProfitCad,
    grossProfitUsd,
    grossMarginPct,
    isNegativeMargin,
    isThinMargin,
    fxUnattributed,
    fxInvalid,
  };
}

/** Serialize edited lines & FX metadata into the exact proposal change payload shape. */
export function serializeMalleableDraftToChange(model: MalleableDraftModel): Record<string, unknown> {
  const isPO = model.operation === "purchase_order_create";
  const serializedLines = model.lines.map((line) => {
    const base: Record<string, unknown> = {};
    if (line.raw) {
      for (const keep of ["itemId", "lineObjectNumber", "lineType", "unitOfMeasureCode", "locationId", "expectedReceiptDate", "shipmentDate", "discountPercent"]) {
        if (line.raw[keep] !== undefined && line.raw[keep] !== null && line.raw[keep] !== "") {
          base[keep] = line.raw[keep];
        }
      }
    }
    base.item = line.item;
    base.description = line.packagingNote ? `${line.item} (${line.packagingNote})` : line.item;
    if (line.packagingNote.trim()) {
      base.packaging_note = line.packagingNote.trim();
    }
    base.quantity = Number(line.quantity) || 0;
    base.unit_cost_cad = Number(line.unitCostCad) || 0;
    base.unit_price = Number(line.unitPrice) || 0;
    base.currency = line.priceCurrency;
    if (isPO) {
      base.directUnitCost = Number(line.unitPrice || line.unitCostCad) || 0;
    } else {
      base.unitPrice = Number(line.unitPrice) || 0;
    }
    if (line.uom) {
      base.unitOfMeasureCode = line.uom;
    }
    return base;
  });

  return {
    [model.lineKey]: serializedLines,
    currencyCode: model.currency,
    fx_rate: Number(model.fxRate) > 0 ? Number(model.fxRate) : null,
    fx_source: model.fxSource.trim(),
    fx_date: model.fxDate.trim(),
  };
}

function fmtMoney(n: number, currency: "USD" | "CAD"): string {
  const abs = Math.abs(n);
  const formatted = abs.toLocaleString("en-CA", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
  return `${n < 0 ? "-" : ""}${currency === "USD" ? "US$" : "CA$"}${formatted}`;
}

export function MalleableDraftEditor({
  model,
  onChange,
  readOnly = false,
  className = "",
  onAssistJobCreated,
}: {
  model: MalleableDraftModel;
  onChange: (next: MalleableDraftModel, serialized: Record<string, unknown>) => void;
  readOnly?: boolean;
  className?: string;
  onAssistJobCreated?: (job: AssistJob) => void;
}) {
  const totals = useMemo(() => computeMalleableDraftTotals(model), [model]);
  const [showStudio, setShowStudio] = useState(false);

  const emit = (next: MalleableDraftModel) => {
    onChange(next, serializeMalleableDraftToChange(next));
  };

  const updateLine = (id: string, patch: Partial<MalleableDraftLine>) => {
    const next: MalleableDraftModel = {
      ...model,
      lines: model.lines.map((l) => (l.id === id ? { ...l, ...patch } : l)),
    };
    emit(next);
  };

  const addLine = () => {
    const nextIdx = model.lines.length + 1;
    const next: MalleableDraftModel = {
      ...model,
      lines: [
        ...model.lines,
        {
          id: `line-${Date.now()}-${nextIdx}`,
          item: `Line item ${nextIdx}`,
          packagingNote: "",
          quantity: 1,
          unitCostCad: 0,
          unitPrice: 0,
          priceCurrency: model.currency,
        },
      ],
    };
    emit(next);
  };

  const removeLine = (id: string) => {
    if (model.lines.length <= 1) return;
    const next: MalleableDraftModel = {
      ...model,
      lines: model.lines.filter((l) => l.id !== id),
    };
    emit(next);
  };

  const setCurrencyAll = (currency: DraftCurrency) => {
    const next: MalleableDraftModel = {
      ...model,
      currency,
      lines: model.lines.map((l) => ({ ...l, priceCurrency: currency })),
    };
    emit(next);
  };

  return (
    <section
      className={`rounded-[12px] border border-[var(--w-line)] bg-[var(--w-canvas)] ${className}`}
      data-testid="malleable-draft-editor"
      aria-label={model.operationLabel}
    >
      <header className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--w-line)] bg-[var(--w-well)]/60 px-4 py-2.5">
        <div className="flex flex-wrap items-center gap-2">
          <Calculator className="size-4 text-[var(--w-accent)]" aria-hidden />
          <h4 className="text-[13.5px] font-semibold text-[var(--w-ink)]">{model.operationLabel}</h4>
          {totals.isNegativeMargin && (
            <span
              className="badge g-red inline-flex items-center gap-1"
              data-testid="malleable-warning-negative-margin"
            >
              <AlertTriangle className="size-3" aria-hidden />
              Negative margin
            </span>
          )}
          {totals.isThinMargin && (
            <span
              className="badge g-amber inline-flex items-center gap-1"
              data-testid="malleable-warning-thin-margin"
            >
              <AlertTriangle className="size-3" aria-hidden />
              Thin margin (&lt;20%)
            </span>
          )}
          {totals.fxUnattributed && (
            <span
              className="badge g-amber inline-flex items-center gap-1"
              data-testid="malleable-warning-fx-unattributed"
            >
              <AlertTriangle className="size-3" aria-hidden />
              FX source unattributed
            </span>
          )}
        </div>
        <div className="flex items-center gap-2">
          <div className="inline-flex rounded-[8px] border border-[var(--w-line)] bg-[var(--w-canvas)] p-0.5 text-[12px]" role="group" aria-label="Quote price currency">
            {(["USD", "CAD"] as const).map((cur) => (
              <button
                key={cur}
                type="button"
                disabled={readOnly}
                aria-pressed={model.currency === cur}
                onClick={() => setCurrencyAll(cur)}
                className={`rounded-[6px] px-2 py-0.5 font-semibold transition-colors cursor-pointer ${
                  model.currency === cur
                    ? "bg-[var(--w-accent)] text-white"
                    : "text-[var(--w-ink-2)] hover:text-[var(--w-ink)]"
                }`}
              >
                {cur}
              </button>
            ))}
          </div>
          <button
            type="button"
            onClick={() => setShowStudio((v) => !v)}
            aria-expanded={showStudio}
            data-testid="malleable-compare-options"
            className="btn btn-sm inline-flex items-center gap-1"
          >
            <Columns3 className="size-3.5" aria-hidden />
            {showStudio ? "Hide Options" : "Compare Options"}
          </button>
          {!readOnly && (
            <button
              type="button"
              onClick={addLine}
              data-testid="malleable-add-line"
              className="btn btn-sm inline-flex items-center gap-1"
            >
              <Plus className="size-3.5" aria-hidden />
              Add line
            </button>
          )}
        </div>
      </header>

      {/* FX Rate + Attribution strip */}
      <div className="grid grid-cols-1 gap-2 border-b border-[var(--w-line)] bg-[var(--w-well)]/30 px-4 py-2.5 sm:grid-cols-[130px_1fr_140px]">
        <label className="space-y-0.5 text-[11.5px] text-[var(--w-ink-3)]">
          <span className="block font-medium">FX Rate (CAD/USD)</span>
          <input
            type="number"
            step="0.0001"
            min="0.0001"
            disabled={readOnly}
            aria-label="FX Rate (CAD per USD)"
            data-testid="malleable-fx-rate"
            value={Number.isFinite(model.fxRate) ? model.fxRate : ""}
            onChange={(e) => emit({ ...model, fxRate: Number(e.target.value) })}
            className="num h-8 w-full rounded-[7px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2 text-[13px] font-semibold text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
          />
        </label>
        <label className="space-y-0.5 text-[11.5px] text-[var(--w-ink-3)]">
          <span className="block font-medium">FX Source</span>
          <input
            type="text"
            disabled={readOnly}
            aria-label="FX Source"
            data-testid="malleable-fx-source"
            value={model.fxSource}
            placeholder="e.g. Bank of Canada daily noon rate"
            onChange={(e) => emit({ ...model, fxSource: e.target.value })}
            className="h-8 w-full rounded-[7px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2.5 text-[13px] text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
          />
        </label>
        <label className="space-y-0.5 text-[11.5px] text-[var(--w-ink-3)]">
          <span className="block font-medium">FX Date</span>
          <input
            type="text"
            disabled={readOnly}
            aria-label="FX Date"
            data-testid="malleable-fx-date"
            value={model.fxDate}
            placeholder="YYYY-MM-DD"
            onChange={(e) => emit({ ...model, fxDate: e.target.value })}
            className="num h-8 w-full rounded-[7px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2 text-[13px] text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
          />
        </label>
      </div>

      {/* Editable Lines Table */}
      <div className="overflow-x-auto">
        <table className="w-full border-collapse text-left text-[13px]">
          <thead>
            <tr className="border-b border-[var(--w-line)] text-[11.5px] font-semibold uppercase tracking-wide text-[var(--w-ink-3)]">
              <th className="px-3 py-2">Item / Packaging note</th>
              <th className="w-[82px] px-2 py-2 text-right">Qty</th>
              <th className="w-[108px] px-2 py-2 text-right">Unit Cost (CAD)</th>
              <th className="w-[116px] px-2 py-2 text-right">Unit Price ({model.currency})</th>
              <th className="w-[84px] px-2 py-2 text-right">Margin</th>
              <th className="w-[104px] px-2 py-2 text-right">Ext. USD</th>
              <th className="w-[104px] px-2 py-2 text-right">Ext. CAD</th>
              {!readOnly && <th className="w-[36px] px-2 py-2" aria-label="Actions" />}
            </tr>
          </thead>
          <tbody className="divide-y divide-[var(--w-line)]">
            {model.lines.map((line, idx) => {
              const calc = totals.lines[idx];
              const marginColor = calc?.isNegativeMargin
                ? "text-[var(--w-red)] font-semibold"
                : calc?.isThinMargin
                  ? "text-[var(--w-amber)] font-semibold"
                  : "text-[var(--w-green)] font-semibold";
              return (
                <tr key={line.id} data-testid={`malleable-line-${idx}`}>
                  <td className="min-w-[200px] px-3 py-2 align-top">
                    <input
                      type="text"
                      disabled={readOnly}
                      aria-label={`Line ${idx + 1} item`}
                      data-testid={`malleable-item-${idx}`}
                      value={line.item}
                      onChange={(e) => updateLine(line.id, { item: e.target.value })}
                      className="h-7 w-full rounded-[6px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2 text-[13px] font-medium text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
                    />
                    <input
                      type="text"
                      disabled={readOnly}
                      aria-label={`Line ${idx + 1} packaging note`}
                      data-testid={`malleable-packaging-${idx}`}
                      value={line.packagingNote}
                      placeholder="Packaging / spec note (e.g. 250ml jar, 12/case)"
                      onChange={(e) => updateLine(line.id, { packagingNote: e.target.value })}
                      className="mt-1 h-7 w-full rounded-[6px] border border-[var(--w-line)]/80 bg-[var(--w-well)]/40 px-2 text-[12px] text-[var(--w-ink-2)] outline-none focus:border-[var(--w-accent)]"
                    />
                  </td>
                  <td className="px-2 py-2 align-top">
                    <input
                      type="number"
                      min="0"
                      step="any"
                      disabled={readOnly}
                      aria-label={`Line ${idx + 1} quantity`}
                      data-testid={`malleable-qty-${idx}`}
                      value={line.quantity}
                      onChange={(e) => updateLine(line.id, { quantity: Number(e.target.value) })}
                      className="num h-7 w-full rounded-[6px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2 text-right text-[13px] text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
                    />
                  </td>
                  <td className="px-2 py-2 align-top">
                    <input
                      type="number"
                      min="0"
                      step="0.01"
                      disabled={readOnly}
                      aria-label={`Line ${idx + 1} unit cost CAD`}
                      data-testid={`malleable-cost-${idx}`}
                      value={line.unitCostCad}
                      onChange={(e) => updateLine(line.id, { unitCostCad: Number(e.target.value) })}
                      className="num h-7 w-full rounded-[6px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2 text-right text-[13px] text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
                    />
                  </td>
                  <td className="px-2 py-2 align-top">
                    <input
                      type="number"
                      min="0"
                      step="0.01"
                      disabled={readOnly}
                      aria-label={`Line ${idx + 1} unit price`}
                      data-testid={`malleable-price-${idx}`}
                      value={line.unitPrice}
                      onChange={(e) => updateLine(line.id, { unitPrice: Number(e.target.value) })}
                      className="num h-7 w-full rounded-[6px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2 text-right text-[13px] font-medium text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
                    />
                  </td>
                  <td className={`num px-2 py-2.5 text-right align-top ${marginColor}`} data-testid={`malleable-margin-${idx}`}>
                    {calc?.grossMarginPct === null ? "—" : `${calc.grossMarginPct.toFixed(1)}%`}
                  </td>
                  <td className="num px-2 py-2.5 text-right align-top text-[var(--w-ink)]" data-testid={`malleable-ext-usd-${idx}`}>
                    {fmtMoney(calc?.extTotalUsd ?? 0, "USD")}
                  </td>
                  <td className="num px-2 py-2.5 text-right align-top text-[var(--w-ink)]" data-testid={`malleable-ext-cad-${idx}`}>
                    {fmtMoney(calc?.extTotalCad ?? 0, "CAD")}
                  </td>
                  {!readOnly && (
                    <td className="px-2 py-2 text-center align-top">
                      <button
                        type="button"
                        onClick={() => removeLine(line.id)}
                        disabled={model.lines.length <= 1}
                        aria-label={`Remove line ${idx + 1}`}
                        className="rounded-[6px] p-1 text-[var(--w-ink-3)] hover:bg-[var(--w-well)] hover:text-[var(--w-red)] disabled:opacity-35 cursor-pointer"
                      >
                        <Trash2 className="size-3.5" aria-hidden />
                      </button>
                    </td>
                  )}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>

      {/* Dual USD + CAD Totals & Margin summary bar */}
      <footer
        className="flex flex-wrap items-center justify-between gap-3 border-t border-[var(--w-line)] bg-[var(--w-well)]/50 px-4 py-2.5 text-[13px]"
        data-testid="malleable-totals"
      >
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[var(--w-ink-2)]">
          <span>
            FX: <strong className="num text-[var(--w-ink)]">{totals.fxInvalid ? "Invalid" : `${model.fxRate.toFixed(4)} CAD/USD`}</strong>
            {model.fxSource.trim() || model.fxDate.trim() ? (
              <span className="ml-1 text-[12px] text-[var(--w-ink-3)]">
                ({[model.fxSource.trim(), model.fxDate.trim()].filter(Boolean).join(" · ")})
              </span>
            ) : (
              <span className="ml-1 text-[12px] font-medium text-[var(--w-amber)]">(unattributed)</span>
            )}
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
          <span>
            <span className="text-[var(--w-ink-3)]">Total USD: </span>
            <strong className="num text-[var(--w-ink)]" data-testid="malleable-total-usd">
              {fmtMoney(totals.totalUsd, "USD")}
            </strong>
          </span>
          <span>
            <span className="text-[var(--w-ink-3)]">Total CAD: </span>
            <strong className="num text-[var(--w-ink)]" data-testid="malleable-total-cad">
              {fmtMoney(totals.totalCad, "CAD")}
            </strong>
          </span>
          <span>
            <span className="text-[var(--w-ink-3)]">Gross Margin: </span>
            <strong
              className={`num ${
                totals.isNegativeMargin
                  ? "text-[var(--w-red)]"
                  : totals.isThinMargin
                    ? "text-[var(--w-amber)]"
                    : "text-[var(--w-green)]"
              }`}
              data-testid="malleable-gross-margin"
            >
              {totals.grossMarginPct === null ? "—" : `${totals.grossMarginPct.toFixed(1)}%`}
            </strong>
          </span>
        </div>
      </footer>

      {showStudio && (
        <div className="border-t border-[var(--w-line)] p-3 bg-[var(--w-well)]/30" data-testid="malleable-studio-panel">
          <QuoteScenarioStudio
            initialDraft={model}
            readOnly={readOnly}
            onPromoteToDraft={(nextModel) => {
              emit(nextModel);
              setShowStudio(false);
            }}
            onJobCreated={onAssistJobCreated}
            onClose={() => setShowStudio(false)}
          />
        </div>
      )}
    </section>
  );
}
