"use client";

// End-to-End Malleable Quote Scenario Studio:
// Compare packaging and formula options side-by-side (Option A vs Option B, + Add Option C)
// with live Unit Cost (CAD), Landed Margin %, Dual USD + CAD Revenue & Gross Profit, Delta vs
// Option A, automatic margin verdict badges, 1-click Promote Winning Option to Draft, and
// 1-click handoffs to Excel (.xlsx), Assist (plx.template + bc sales_quote_create), and
// confirm-before-send Customer Quote Email draft (never auto-posted or auto-sent).
import {
  AlertTriangle,
  Calculator,
  Check,
  CheckCircle2,
  Columns3,
  Download,
  FileSpreadsheet,
  Loader2,
  Mail,
  Plus,
  Sparkles,
  Trash2,
  Workflow,
  X,
} from "@/lib/icons";
import { useMemo, useState } from "react";
import { ActionDialog } from "@/components/card-actions";
import { exportXlsx, prepareEmailDraft, requestAssistJob, type AssistJob } from "@/lib/api";
import { plainError } from "@/lib/errors";
import type {
  ActionResult,
  CardActionOffer,
  EmailDraftPrepared,
  EmailDraftRequest,
  ExportXlsxRequest,
} from "@/lib/types";
import type { DraftCurrency, MalleableDraftLine, MalleableDraftModel } from "./malleable-draft-editor";

export type QuoteScenario = {
  id: string;
  name: string;
  skuItem: string;
  packagingNote: string;
  rawMaterialCostCad: number;
  packagingCostCad: number;
  quantity: number;
  sellPrice: number;
  priceCurrency: DraftCurrency;
};

export type MarginStatus = "makes_money" | "thin_margin" | "negative_margin";

export type QuoteScenarioMetrics = {
  id: string;
  unitCostCad: number;
  unitPriceUsd: number;
  unitPriceCad: number;
  totalRevenueUsd: number;
  totalRevenueCad: number;
  totalCostCad: number;
  totalCostUsd: number;
  grossProfitCad: number;
  grossProfitUsd: number;
  landedMarginPct: number | null;
  status: MarginStatus;
  statusLabel: "Makes Money" | "Thin Margin (<20%)" | "Negative Margin";
  deltaProfitCad: number;
  deltaProfitUsd: number;
  deltaMarginPts: number | null;
};

const SEND_EMAIL_OFFER: CardActionOffer = {
  kind: "send_email",
  label: "Send customer quote email",
  outbound: true,
};

const OPTION_LETTERS = ["A", "B", "C", "D"];

function fmtMoney(n: number, currency: DraftCurrency): string {
  const abs = Math.abs(n);
  const formatted = abs.toLocaleString("en-CA", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
  return `${n < 0 ? "-" : ""}${currency === "USD" ? "US$" : "CA$"}${formatted}`;
}

function fmtSignedMoney(n: number, currency: DraftCurrency): string {
  const sign = n > 0 ? "+" : n < 0 ? "-" : "";
  const formatted = Math.abs(n).toLocaleString("en-CA", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
  return `${sign}${currency === "USD" ? "US$" : "CA$"}${formatted}`;
}

function todayIso(): string {
  return new Date().toISOString().slice(0, 10);
}

/** Calculate Unit Cost (CAD), Landed Margin %, Dual USD+CAD Revenue & Profit, and Delta vs Option A. */
export function computeScenarioMetrics(
  scenario: QuoteScenario,
  fxRate: number,
  baseline?: QuoteScenarioMetrics | null,
): QuoteScenarioMetrics {
  const fx = Number.isFinite(fxRate) && fxRate > 0 ? fxRate : 1;
  const qty = Math.max(0, Number.isFinite(scenario.quantity) ? scenario.quantity : 0);
  const rawCost = Math.max(0, Number.isFinite(scenario.rawMaterialCostCad) ? scenario.rawMaterialCostCad : 0);
  const packCost = Math.max(0, Number.isFinite(scenario.packagingCostCad) ? scenario.packagingCostCad : 0);
  const unitCostCad = rawCost + packCost;
  const price = Math.max(0, Number.isFinite(scenario.sellPrice) ? scenario.sellPrice : 0);
  const unitPriceUsd = scenario.priceCurrency === "USD" ? price : price / fx;
  const unitPriceCad = scenario.priceCurrency === "CAD" ? price : price * fx;

  const totalCostCad = qty * unitCostCad;
  const totalCostUsd = totalCostCad / fx;
  const totalRevenueUsd = qty * unitPriceUsd;
  const totalRevenueCad = qty * unitPriceCad;
  const grossProfitCad = totalRevenueCad - totalCostCad;
  const grossProfitUsd = grossProfitCad / fx;
  const landedMarginPct =
    totalRevenueCad > 0 ? (grossProfitCad / totalRevenueCad) * 100 : totalCostCad > 0 ? -100 : null;

  let status: MarginStatus = "makes_money";
  let statusLabel: QuoteScenarioMetrics["statusLabel"] = "Makes Money";
  if (landedMarginPct !== null && landedMarginPct < 0) {
    status = "negative_margin";
    statusLabel = "Negative Margin";
  } else if (landedMarginPct === null || landedMarginPct < 20) {
    status = "thin_margin";
    statusLabel = "Thin Margin (<20%)";
  }

  const deltaProfitCad = baseline ? grossProfitCad - baseline.grossProfitCad : 0;
  const deltaProfitUsd = baseline ? grossProfitUsd - baseline.grossProfitUsd : 0;
  const deltaMarginPts =
    baseline && landedMarginPct !== null && baseline.landedMarginPct !== null
      ? landedMarginPct - baseline.landedMarginPct
      : null;

  return {
    id: scenario.id,
    unitCostCad,
    unitPriceUsd,
    unitPriceCad,
    totalRevenueUsd,
    totalRevenueCad,
    totalCostCad,
    totalCostUsd,
    grossProfitCad,
    grossProfitUsd,
    landedMarginPct,
    status,
    statusLabel,
    deltaProfitCad,
    deltaProfitUsd,
    deltaMarginPts,
  };
}

/** Seed initial Option A and Option B scenarios from an active MalleableDraftModel or clean defaults. */
export function buildInitialQuoteStudioState(draft?: MalleableDraftModel | null): {
  fxRate: number;
  fxSource: string;
  fxDate: string;
  currency: DraftCurrency;
  scenarios: QuoteScenario[];
} {
  const firstLine = draft?.lines?.[0];
  const currency: DraftCurrency = draft?.currency ?? firstLine?.priceCurrency ?? "USD";
  const fxRate = draft && Number.isFinite(draft.fxRate) && draft.fxRate > 0 ? draft.fxRate : NaN;   // never a constant: the person states the rate
  const fxSource = draft?.fxSource?.trim() || "";
  const fxDate = draft?.fxDate?.trim() || todayIso();

  if (firstLine) {
    const totalUnitCost = Math.max(0, firstLine.unitCostCad);
    const rawEst = Number((totalUnitCost * 0.65).toFixed(2));
    const packEst = Number((totalUnitCost - rawEst).toFixed(2));
    const altPack = Number(Math.max(0.15, packEst * 0.8).toFixed(2));
    const optionA: QuoteScenario = {
      id: "scenario-a",
      name: "Option A (Current Draft)",
      skuItem: firstLine.item || "SKU-001",
      packagingNote: firstLine.packagingNote || "Standard packaging",
      rawMaterialCostCad: rawEst,
      packagingCostCad: packEst,
      quantity: firstLine.quantity > 0 ? firstLine.quantity : 1000,
      sellPrice: firstLine.unitPrice,
      priceCurrency: firstLine.priceCurrency,
    };
    const optionB: QuoteScenario = {
      id: "scenario-b",
      name: "Option B (Alternate Pack)",
      skuItem: firstLine.item || "SKU-001",
      packagingNote: firstLine.packagingNote
        ? `${firstLine.packagingNote} - alternate component`
        : "Alternate bottle and cap, 12/case",
      rawMaterialCostCad: rawEst,
      packagingCostCad: altPack,
      quantity: optionA.quantity,
      sellPrice: optionA.sellPrice,
      priceCurrency: optionA.priceCurrency,
    };
    return { fxRate, fxSource, fxDate, currency, scenarios: [optionA, optionB] };
  }

  return {
    fxRate,
    fxSource,
    fxDate,
    currency,
    scenarios: [
      {
        id: "scenario-a",
        name: "Option A (Standard Pack)",
        skuItem: "SKU-250-WASH - 250ml Botanical Body Wash",
        packagingNote: "250ml PET bottle + disc cap, 12/case",
        rawMaterialCostCad: 1.95,
        packagingCostCad: 1.15,
        quantity: 2500,
        sellPrice: 3.65,
        priceCurrency: currency,
      },
      {
        id: "scenario-b",
        name: "Option B (Alternate Pack)",
        skuItem: "SKU-250-WASH - 250ml Botanical Body Wash",
        packagingNote: "250ml frosted glass jar + pump, 12/case",
        rawMaterialCostCad: 1.95,
        packagingCostCad: 1.85,
        quantity: 2500,
        sellPrice: 4.45,
        priceCurrency: currency,
      },
    ],
  };
}

/** Promote a winning scenario into a MalleableDraftModel (merging with baseModel when editing an active draft). */
export function scenarioToDraftModel(
  scenario: QuoteScenario,
  fxRate: number,
  fxSource: string,
  fxDate: string,
  baseModel?: MalleableDraftModel | null,
): MalleableDraftModel {
  const unitCostCad = Number(
    (
      Math.max(0, scenario.rawMaterialCostCad) + Math.max(0, scenario.packagingCostCad)
    ).toFixed(4),
  );
  const existingFirst = baseModel?.lines?.[0];
  const promotedLine: MalleableDraftLine = {
    id: existingFirst?.id ?? "line-1",
    item: scenario.skuItem.trim() || "Quote line 1",
    packagingNote: scenario.packagingNote.trim(),
    quantity: Math.max(0, scenario.quantity),
    unitCostCad,
    unitPrice: Math.max(0, scenario.sellPrice),
    priceCurrency: scenario.priceCurrency,
    uom: existingFirst?.uom,
    raw: existingFirst?.raw ? { ...existingFirst.raw } : undefined,
  };
  const restLines = baseModel?.lines?.slice(1) ?? [];
  return {
    operation: baseModel?.operation ?? "sales_quote_create",
    operationLabel: baseModel?.operationLabel ?? "Preliminary Sales Quote",
    lineKey: baseModel?.lineKey ?? "salesQuoteLines",
    currency: scenario.priceCurrency,
    fxRate: Number.isFinite(fxRate) && fxRate > 0 ? fxRate : NaN,
    fxSource: fxSource.trim(),
    fxDate: fxDate.trim(),
    lines: [promotedLine, ...restLines],
  };
}

/** Build the formatted POST /api/export/xlsx request payload for side-by-side quote scenarios. */
export function buildQuoteWorkbookRequest(
  scenarios: QuoteScenario[],
  metricsList: QuoteScenarioMetrics[],
  fxRate: number,
  fxSource: string,
  fxDate: string,
  customerRef = "",
): ExportXlsxRequest {
  const fxText = Number.isFinite(fxRate) && fxRate > 0 ? fxRate.toFixed(4) : "not stated";
  const fxAttr = [fxSource.trim(), fxDate.trim()].filter(Boolean).join(" | ") || "Unattributed";
  const title = customerRef.trim()
    ? `Quote Scenario Comparison - ${customerRef.trim()}`
    : "Quote Scenario Comparison";

  const rows: (string | null)[][] = scenarios.map((sc, i) => {
    const m = metricsList[i];
    return [
      sc.name,
      sc.skuItem,
      sc.packagingNote,
      String(sc.quantity),
      sc.rawMaterialCostCad.toFixed(2),
      sc.packagingCostCad.toFixed(2),
      m.unitCostCad.toFixed(2),
      `${sc.priceCurrency} ${sc.sellPrice.toFixed(2)}`,
      fxText,
      m.totalRevenueUsd.toFixed(2),
      m.totalRevenueCad.toFixed(2),
      m.grossProfitUsd.toFixed(2),
      m.grossProfitCad.toFixed(2),
      m.landedMarginPct === null ? "-" : `${m.landedMarginPct.toFixed(1)}%`,
      m.statusLabel,
    ];
  });

  return {
    title,
    summary: `FX Rate: ${fxText} CAD/USD (${fxAttr}). Side-by-side packaging and margin comparison.`,
    tables: [
      {
        title: "Quote Scenarios",
        as_of: fxDate.trim() || undefined,
        columns: [
          "Scenario",
          "SKU / Item",
          "Packaging",
          "Qty",
          "Raw Material Cost (CAD)",
          "Packaging Cost (CAD)",
          "Unit Cost (CAD)",
          "Sell Price",
          "FX Rate (CAD/USD)",
          "Extended USD",
          "Extended CAD",
          "Gross Profit (USD)",
          "Gross Profit (CAD)",
          "Gross Margin %",
          "Margin Verdict",
        ],
        rows,
      },
    ],
  };
}

/** Build the Assist job prompt referencing plx.template (Petra Quote .xlsx) and bc sales_quote_create. */
export function buildAssistQuoteHandoffPrompt(
  winner: QuoteScenario,
  metrics: QuoteScenarioMetrics,
  fxRate: number,
  fxSource: string,
  fxDate: string,
  customerRef = "",
): string {
  const fxText = Number.isFinite(fxRate) && fxRate > 0 ? fxRate.toFixed(4) : "not stated";
  const fxAttr = [fxSource.trim(), fxDate.trim()].filter(Boolean).join(", ") || "unattributed FX";
  const marginText = metrics.landedMarginPct === null ? "N/A" : `${metrics.landedMarginPct.toFixed(1)}%`;
  const customerLine = customerRef.trim() ? `Customer / Reference: ${customerRef.trim()}. ` : "";

  return [
    `Prepare a Business Central sales quote and filled quote workbook for ${winner.skuItem} (${winner.name}).`,
    `${customerLine}Packaging / formula option: ${winner.packagingNote || "Standard"}.`,
    `Commercial terms: Qty ${winner.quantity}, Unit Raw Material Cost CA$${winner.rawMaterialCostCad.toFixed(2)}, Unit Packaging Cost CA$${winner.packagingCostCad.toFixed(2)}, Total Unit Cost CA$${metrics.unitCostCad.toFixed(2)}, Sell Price ${winner.priceCurrency} ${winner.sellPrice.toFixed(2)}.`,
    `FX Rate: ${fxText} CAD/USD (${fxAttr}). Extended Revenue: ${fmtMoney(metrics.totalRevenueUsd, "USD")} / ${fmtMoney(metrics.totalRevenueCad, "CAD")}. Gross Profit: ${fmtMoney(metrics.grossProfitUsd, "USD")} / ${fmtMoney(metrics.grossProfitCad, "CAD")} (Landed Margin ${marginText}, ${metrics.statusLabel}).`,
    `Use plx.template to populate the mined Petra Quote .xlsx template and prepare bc sales_quote_create with these exact lines and FX metadata. Prepare both for 2-step approval only; do not auto-post or auto-send.`,
  ].join("\n");
}

/** Build the POST /api/email-draft payload for a customer quote email preview (never auto-sent). */
export function buildCustomerQuoteEmailRequest(
  winner: QuoteScenario,
  metrics: QuoteScenarioMetrics,
  fxRate: number,
  fxSource: string,
  fxDate: string,
  customerRef = "",
  recipientEmail = "",
): EmailDraftRequest {
  const fxText = Number.isFinite(fxRate) && fxRate > 0 ? fxRate.toFixed(4) : "not stated";
  const title = customerRef.trim()
    ? `Quote for ${customerRef.trim()} - ${winner.skuItem}`
    : `Quote for ${winner.skuItem}`;
  const summary = [
    `Selected option: ${winner.name}`,
    `Item: ${winner.skuItem}`,
    `Packaging: ${winner.packagingNote || "Standard"}`,
    `Quantity: ${winner.quantity.toLocaleString("en-CA")}`,
    `Unit Price: ${winner.priceCurrency} ${winner.sellPrice.toFixed(2)}`,
    `Extended Total: ${fmtMoney(metrics.totalRevenueUsd, "USD")} (${fmtMoney(metrics.totalRevenueCad, "CAD")} at ${fxText} CAD/USD${fxDate.trim() ? `, ${fxDate.trim()}` : ""})`,
    fxSource.trim() ? `FX Source: ${fxSource.trim()}` : "",
  ]
    .filter(Boolean)
    .join("\n");

  return {
    title,
    summary,
    to: recipientEmail.trim() || null,
    format: "xlsx",
    attach_file: false,
  };
}

function triggerBlobDownload(blob: Blob, filename: string): void {
  if (typeof window === "undefined" || typeof URL.createObjectURL !== "function") return;
  const href = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = href;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(href), 1500);
}

export function QuoteScenarioStudio({
  initialDraft,
  readOnly = false,
  onPromoteToDraft,
  onJobCreated,
  onClose,
  className = "",
}: {
  initialDraft?: MalleableDraftModel | null;
  readOnly?: boolean;
  onPromoteToDraft?: (nextModel: MalleableDraftModel, winner: QuoteScenario) => void;
  onJobCreated?: (job: AssistJob, winner: QuoteScenario) => void;
  onClose?: () => void;
  className?: string;
}) {
  const initial = useMemo(() => buildInitialQuoteStudioState(initialDraft), [initialDraft]);
  const [fxRate, setFxRate] = useState<number>(initial.fxRate);
  const [fxSource, setFxSource] = useState<string>(initial.fxSource);
  const [fxDate, setFxDate] = useState<string>(initial.fxDate);
  const [currency, setCurrency] = useState<DraftCurrency>(initial.currency);
  const [customerRef, setCustomerRef] = useState<string>("");
  const [customerEmail, setCustomerEmail] = useState<string>("");
  const [scenarios, setScenarios] = useState<QuoteScenario[]>(initial.scenarios);
  const [selectedId, setSelectedId] = useState<string>(initial.scenarios[0]?.id ?? "scenario-a");

  const [exporting, setExporting] = useState(false);
  const [preparingBc, setPreparingBc] = useState(false);
  const [draftingEmail, setDraftingEmail] = useState(false);
  const [emailDraft, setEmailDraft] = useState<EmailDraftPrepared | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const metricsList = useMemo(() => {
    const baseline = scenarios[0] ? computeScenarioMetrics(scenarios[0], fxRate) : null;
    return scenarios.map((sc, idx) =>
      idx === 0 ? (baseline as QuoteScenarioMetrics) : computeScenarioMetrics(sc, fxRate, baseline),
    );
  }, [scenarios, fxRate]);

  const activeIdx = Math.max(
    0,
    scenarios.findIndex((s) => s.id === selectedId),
  );
  const activeScenario = scenarios[activeIdx] ?? scenarios[0];
  const activeMetrics = metricsList[activeIdx] ?? metricsList[0];

  const fxInvalid = !Number.isFinite(fxRate) || fxRate <= 0;
  const fxUnattributed = fxInvalid || !fxSource.trim() || !fxDate.trim();

  const updateScenario = (id: string, patch: Partial<QuoteScenario>) => {
    setScenarios((prev) => prev.map((sc) => (sc.id === id ? { ...sc, ...patch } : sc)));
  };

  const setCurrencyAll = (nextCurrency: DraftCurrency) => {
    setCurrency(nextCurrency);
    setScenarios((prev) => prev.map((sc) => ({ ...sc, priceCurrency: nextCurrency })));
  };

  const addScenario = () => {
    if (scenarios.length >= 4) return;
    const base = scenarios[0];
    const letter = OPTION_LETTERS[scenarios.length] ?? String(scenarios.length + 1);
    const id = `scenario-${letter.toLowerCase()}-${Date.now()}`;
    setScenarios((prev) => [
      ...prev,
      {
        id,
        name: `Option ${letter}`,
        skuItem: base?.skuItem ?? "SKU-001",
        packagingNote: "Alternate packaging or volume tier",
        rawMaterialCostCad: base?.rawMaterialCostCad ?? 1.95,
        packagingCostCad: Number(((base?.packagingCostCad ?? 1.15) * 0.9).toFixed(2)),
        quantity: base?.quantity ?? 2500,
        sellPrice: base?.sellPrice ?? 3.65,
        priceCurrency: currency,
      },
    ]);
    setSelectedId(id);
  };

  const removeScenario = (id: string) => {
    if (scenarios.length <= 2) return;
    setScenarios((prev) => {
      const next = prev.filter((sc) => sc.id !== id);
      if (selectedId === id && next[0]) setSelectedId(next[0].id);
      return next;
    });
  };

  const handlePromote = async (sc: QuoteScenario, metrics: QuoteScenarioMetrics) => {
    setErrorMessage(null);
    setStatusMessage(null);
    setSelectedId(sc.id);
    if (onPromoteToDraft) {
      const nextModel = scenarioToDraftModel(sc, fxRate, fxSource, fxDate, initialDraft);
      onPromoteToDraft(nextModel, sc);
      setStatusMessage(`Promoted ${sc.name} to the active draft.`);
      return;
    }
    if (readOnly) return;
    setPreparingBc(true);
    try {
      const prompt = buildAssistQuoteHandoffPrompt(sc, metrics, fxRate, fxSource, fxDate, customerRef);
      const job = await requestAssistJob(prompt);
      setStatusMessage(`Started Assist quote job for ${sc.name}. Review and confirm in Assist.`);
      onJobCreated?.(job, sc);
    } catch (err) {
      setErrorMessage(plainError(err));
    } finally {
      setPreparingBc(false);
    }
  };

  const handleExportXlsx = async () => {
    setExporting(true);
    setErrorMessage(null);
    setStatusMessage(null);
    try {
      const req = buildQuoteWorkbookRequest(scenarios, metricsList, fxRate, fxSource, fxDate, customerRef);
      const blob = await exportXlsx(req);
      const slug = (customerRef.trim() || activeScenario?.skuItem || "quote-scenarios")
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, "-")
        .replace(/^-|-$/g, "")
        .slice(0, 48);
      triggerBlobDownload(blob, `${slug || "quote"}-scenarios.xlsx`);
      setStatusMessage("Downloaded formatted quote workbook (.xlsx).");
    } catch (err) {
      setErrorMessage(plainError(err));
    } finally {
      setExporting(false);
    }
  };

  const handlePrepareBcAssist = async () => {
    if (!activeScenario || !activeMetrics || readOnly) return;
    setPreparingBc(true);
    setErrorMessage(null);
    setStatusMessage(null);
    try {
      const prompt = buildAssistQuoteHandoffPrompt(
        activeScenario,
        activeMetrics,
        fxRate,
        fxSource,
        fxDate,
        customerRef,
      );
      const job = await requestAssistJob(prompt);
      setStatusMessage(`Prepared Assist job for ${activeScenario.name} (Petra template and BC Quote awaiting 2-step approval).`);
      onJobCreated?.(job, activeScenario);
    } catch (err) {
      setErrorMessage(plainError(err));
    } finally {
      setPreparingBc(false);
    }
  };

  const handleDraftEmail = async () => {
    if (!activeScenario || !activeMetrics || readOnly) return;
    setDraftingEmail(true);
    setErrorMessage(null);
    setStatusMessage(null);
    try {
      const req = buildCustomerQuoteEmailRequest(
        activeScenario,
        activeMetrics,
        fxRate,
        fxSource,
        fxDate,
        customerRef,
        customerEmail,
      );
      const prepared = await prepareEmailDraft(req);
      setEmailDraft(prepared);
    } catch (err) {
      setErrorMessage(plainError(err));
    } finally {
      setDraftingEmail(false);
    }
  };

  const handleEmailDone = (res: ActionResult) => {
    setEmailDraft(null);
    setStatusMessage(
      res.status === "sent"
        ? "Customer quote email sent."
        : res.status === "dry_run"
          ? "Customer quote email draft checked (dry run, not sent)."
          : `Customer quote email status: ${res.status}.`,
    );
  };

  const nextOptionLetter = OPTION_LETTERS[scenarios.length] ?? String(scenarios.length + 1);

  return (
    <section
      className={`rounded-[14px] border border-[var(--w-line)] bg-[var(--w-canvas)] shadow-[var(--w-shadow-1)] ${className}`}
      data-testid="quote-scenario-studio"
      aria-label="Quote Scenario Studio"
    >
      {/* Header */}
      <header className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--w-line)] bg-[var(--w-well)]/60 px-4 py-3">
        <div className="flex flex-wrap items-center gap-2">
          <Columns3 className="size-4 text-[var(--w-accent)]" aria-hidden />
          <h3 className="text-[14.5px] font-semibold text-[var(--w-ink)]">Quote Scenario Studio</h3>
          <span className="text-[12.5px] text-[var(--w-ink-3)]">
            Compare packaging options, check margin, and hand off to Excel, BC Quote, or email
          </span>
          {fxUnattributed && (
            <span className="badge g-amber inline-flex items-center gap-1" data-testid="studio-fx-warning">
              <AlertTriangle className="size-3" aria-hidden />
              FX source unattributed
            </span>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <div
            className="inline-flex rounded-[8px] border border-[var(--w-line)] bg-[var(--w-canvas)] p-0.5 text-[12px]"
            role="group"
            aria-label="Scenario quote currency"
          >
            {(["USD", "CAD"] as const).map((cur) => (
              <button
                key={cur}
                type="button"
                disabled={readOnly}
                aria-pressed={currency === cur}
                onClick={() => setCurrencyAll(cur)}
                className={`rounded-[6px] px-2 py-0.5 font-semibold transition-colors cursor-pointer ${
                  currency === cur
                    ? "bg-[var(--w-accent)] text-white"
                    : "text-[var(--w-ink-2)] hover:text-[var(--w-ink)]"
                }`}
              >
                {cur}
              </button>
            ))}
          </div>
          {!readOnly && scenarios.length < 4 && (
            <button
              type="button"
              onClick={addScenario}
              data-testid="studio-add-option"
              className="btn btn-sm inline-flex items-center gap-1"
            >
              <Plus className="size-3.5" aria-hidden />
              Add Option {nextOptionLetter}
            </button>
          )}
          {onClose && (
            <button
              type="button"
              onClick={onClose}
              aria-label="Close Quote Studio"
              data-testid="studio-close-btn"
              className="btn btn-quiet btn-sm !px-2"
            >
              <X className="size-4" aria-hidden />
            </button>
          )}
        </div>
      </header>

      {/* Shared FX & Customer Context Strip */}
      <div className="grid grid-cols-1 gap-2.5 border-b border-[var(--w-line)] bg-[var(--w-well)]/30 px-4 py-3 sm:grid-cols-2 lg:grid-cols-5">
        <label className="space-y-0.5 text-[11.5px] text-[var(--w-ink-3)]">
          <span className="block font-medium">FX Rate (CAD/USD)</span>
          <input
            type="number"
            step="0.0001"
            min="0.0001"
            disabled={readOnly}
            aria-label="Studio FX Rate"
            data-testid="studio-fx-rate"
            value={Number.isFinite(fxRate) ? fxRate : ""}
            onChange={(e) => setFxRate(Number(e.target.value))}
            className="num h-8 w-full rounded-[7px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2 text-[13px] font-semibold text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
          />
        </label>
        <label className="space-y-0.5 text-[11.5px] text-[var(--w-ink-3)]">
          <span className="block font-medium">FX Source</span>
          <input
            type="text"
            disabled={readOnly}
            aria-label="Studio FX Source"
            data-testid="studio-fx-source"
            value={fxSource}
            placeholder="Bank of Canada daily noon rate"
            onChange={(e) => setFxSource(e.target.value)}
            className="h-8 w-full rounded-[7px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2.5 text-[13px] text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
          />
        </label>
        <label className="space-y-0.5 text-[11.5px] text-[var(--w-ink-3)]">
          <span className="block font-medium">FX Date</span>
          <input
            type="text"
            disabled={readOnly}
            aria-label="Studio FX Date"
            data-testid="studio-fx-date"
            value={fxDate}
            placeholder="YYYY-MM-DD"
            onChange={(e) => setFxDate(e.target.value)}
            className="num h-8 w-full rounded-[7px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2 text-[13px] text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
          />
        </label>
        <label className="space-y-0.5 text-[11.5px] text-[var(--w-ink-3)]">
          <span className="block font-medium">Customer / Quote Ref</span>
          <input
            type="text"
            disabled={readOnly}
            aria-label="Customer or quote reference"
            data-testid="studio-customer-ref"
            value={customerRef}
            placeholder="Optional account or quote ref"
            onChange={(e) => setCustomerRef(e.target.value)}
            className="h-8 w-full rounded-[7px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2.5 text-[13px] text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
          />
        </label>
        <label className="space-y-0.5 text-[11.5px] text-[var(--w-ink-3)]">
          <span className="block font-medium">Customer Email (Draft)</span>
          <input
            type="email"
            disabled={readOnly}
            aria-label="Customer email for quote draft"
            data-testid="studio-customer-email"
            value={customerEmail}
            placeholder="buyer@customer.example"
            onChange={(e) => setCustomerEmail(e.target.value)}
            className="h-8 w-full rounded-[7px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2.5 text-[13px] text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
          />
        </label>
      </div>

      {/* Side-by-Side Scenario Cards */}
      <div className="grid grid-cols-1 gap-3 p-4 md:grid-cols-2 xl:grid-cols-3">
        {scenarios.map((sc, idx) => {
          const m = metricsList[idx];
          const isSelected = sc.id === activeScenario?.id;
          const badgeTone =
            m.status === "negative_margin"
              ? "g-red"
              : m.status === "thin_margin"
                ? "g-amber"
                : "g-green";
          const marginColor =
            m.status === "negative_margin"
              ? "text-[var(--w-red)]"
              : m.status === "thin_margin"
                ? "text-[var(--w-amber)]"
                : "text-[var(--w-green)]";

          return (
            <article
              key={sc.id}
              data-testid={`scenario-card-${idx}`}
              className={`flex flex-col rounded-[12px] border p-3.5 transition-colors ${
                isSelected
                  ? "border-[var(--w-accent)] bg-[var(--w-accent-tint)]/20"
                  : "border-[var(--w-line)] bg-[var(--w-canvas)]"
              }`}
            >
              {/* Card Header: Name + Verdict Badge + Remove */}
              <div className="flex items-start justify-between gap-2">
                <div className="min-w-0 flex-1">
                  <input
                    type="text"
                    disabled={readOnly}
                    aria-label={`Scenario ${idx + 1} name`}
                    data-testid={`scenario-name-${idx}`}
                    value={sc.name}
                    onChange={(e) => updateScenario(sc.id, { name: e.target.value })}
                    className="h-7 w-full rounded-[6px] border border-transparent bg-transparent px-1 text-[14px] font-semibold text-[var(--w-ink)] outline-none hover:border-[var(--w-line)] focus:border-[var(--w-accent)] focus:bg-[var(--w-canvas)]"
                  />
                </div>
                <div className="flex shrink-0 items-center gap-1.5">
                  <span
                    className={`badge ${badgeTone}`}
                    data-testid={`scenario-verdict-${idx}`}
                  >
                    {m.statusLabel}
                  </span>
                  {!readOnly && scenarios.length > 2 && (
                    <button
                      type="button"
                      onClick={() => removeScenario(sc.id)}
                      aria-label={`Remove ${sc.name}`}
                      className="rounded-[6px] p-1 text-[var(--w-ink-3)] hover:bg-[var(--w-well)] hover:text-[var(--w-red)] cursor-pointer"
                    >
                      <Trash2 className="size-3.5" aria-hidden />
                    </button>
                  )}
                </div>
              </div>

              {/* Editable Commercial Inputs */}
              <div className="mt-2.5 space-y-2">
                <label className="block space-y-0.5 text-[11.5px] text-[var(--w-ink-3)]">
                  <span className="font-medium">SKU / Item</span>
                  <input
                    type="text"
                    disabled={readOnly}
                    aria-label={`Scenario ${idx + 1} SKU or item`}
                    data-testid={`scenario-sku-${idx}`}
                    value={sc.skuItem}
                    onChange={(e) => updateScenario(sc.id, { skuItem: e.target.value })}
                    className="h-7 w-full rounded-[6px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2 text-[12.5px] font-medium text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
                  />
                </label>

                <label className="block space-y-0.5 text-[11.5px] text-[var(--w-ink-3)]">
                  <span className="font-medium">Packaging / Formula Variant</span>
                  <input
                    type="text"
                    disabled={readOnly}
                    aria-label={`Scenario ${idx + 1} packaging variant`}
                    data-testid={`scenario-packaging-${idx}`}
                    value={sc.packagingNote}
                    placeholder="e.g. 250ml jar + pump, 12/case"
                    onChange={(e) => updateScenario(sc.id, { packagingNote: e.target.value })}
                    className="h-7 w-full rounded-[6px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2 text-[12.5px] text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
                  />
                </label>

                <div className="grid grid-cols-2 gap-2">
                  <label className="block space-y-0.5 text-[11.5px] text-[var(--w-ink-3)]">
                    <span className="font-medium">Raw Material (CAD)</span>
                    <input
                      type="number"
                      min="0"
                      step="0.01"
                      disabled={readOnly}
                      aria-label={`Scenario ${idx + 1} raw material cost CAD`}
                      data-testid={`scenario-raw-cost-${idx}`}
                      value={sc.rawMaterialCostCad}
                      onChange={(e) =>
                        updateScenario(sc.id, { rawMaterialCostCad: Number(e.target.value) })
                      }
                      className="num h-7 w-full rounded-[6px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2 text-right text-[12.5px] text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
                    />
                  </label>
                  <label className="block space-y-0.5 text-[11.5px] text-[var(--w-ink-3)]">
                    <span className="font-medium">Packaging (CAD)</span>
                    <input
                      type="number"
                      min="0"
                      step="0.01"
                      disabled={readOnly}
                      aria-label={`Scenario ${idx + 1} packaging cost CAD`}
                      data-testid={`scenario-pack-cost-${idx}`}
                      value={sc.packagingCostCad}
                      onChange={(e) =>
                        updateScenario(sc.id, { packagingCostCad: Number(e.target.value) })
                      }
                      className="num h-7 w-full rounded-[6px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2 text-right text-[12.5px] text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
                    />
                  </label>
                </div>

                <div className="grid grid-cols-2 gap-2">
                  <label className="block space-y-0.5 text-[11.5px] text-[var(--w-ink-3)]">
                    <span className="font-medium">Quantity</span>
                    <input
                      type="number"
                      min="0"
                      step="1"
                      disabled={readOnly}
                      aria-label={`Scenario ${idx + 1} quantity`}
                      data-testid={`scenario-qty-${idx}`}
                      value={sc.quantity}
                      onChange={(e) =>
                        updateScenario(sc.id, { quantity: Number(e.target.value) })
                      }
                      className="num h-7 w-full rounded-[6px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2 text-right text-[12.5px] text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
                    />
                  </label>
                  <label className="block space-y-0.5 text-[11.5px] text-[var(--w-ink-3)]">
                    <span className="font-medium">Sell Price ({sc.priceCurrency})</span>
                    <input
                      type="number"
                      min="0"
                      step="0.01"
                      disabled={readOnly}
                      aria-label={`Scenario ${idx + 1} sell price`}
                      data-testid={`scenario-price-${idx}`}
                      value={sc.sellPrice}
                      onChange={(e) =>
                        updateScenario(sc.id, { sellPrice: Number(e.target.value) })
                      }
                      className="num h-7 w-full rounded-[6px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2 text-right text-[12.5px] font-medium text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
                    />
                  </label>
                </div>
              </div>

              {/* Live Computed Metrics Readout */}
              <dl className="mt-3 grid grid-cols-2 gap-2 rounded-[9px] border border-[var(--w-line)] bg-[var(--w-well)]/55 p-2.5 text-[12px]">
                <div>
                  <dt className="text-[11px] text-[var(--w-ink-3)]">Unit Cost (CAD)</dt>
                  <dd className="num font-semibold text-[var(--w-ink)]" data-testid={`scenario-unit-cost-${idx}`}>
                    {fmtMoney(m.unitCostCad, "CAD")}
                  </dd>
                </div>
                <div className="text-right">
                  <dt className="text-[11px] text-[var(--w-ink-3)]">Landed Margin</dt>
                  <dd className={`num font-bold ${marginColor}`} data-testid={`scenario-margin-${idx}`}>
                    {m.landedMarginPct === null ? "-" : `${m.landedMarginPct.toFixed(1)}%`}
                  </dd>
                </div>
                <div>
                  <dt className="text-[11px] text-[var(--w-ink-3)]">Revenue (USD / CAD)</dt>
                  <dd className="num font-medium text-[var(--w-ink)]" data-testid={`scenario-revenue-${idx}`}>
                    <span>{fmtMoney(m.totalRevenueUsd, "USD")}</span>
                    <span className="block text-[11px] text-[var(--w-ink-2)]">
                      {fmtMoney(m.totalRevenueCad, "CAD")}
                    </span>
                  </dd>
                </div>
                <div className="text-right">
                  <dt className="text-[11px] text-[var(--w-ink-3)]">Gross Profit (USD / CAD)</dt>
                  <dd className={`num font-semibold ${marginColor}`} data-testid={`scenario-profit-${idx}`}>
                    <span>{fmtMoney(m.grossProfitUsd, "USD")}</span>
                    <span className="block text-[11px] font-medium">
                      {fmtMoney(m.grossProfitCad, "CAD")}
                    </span>
                  </dd>
                </div>
              </dl>

              {/* Delta vs Option A */}
              <div
                className="mt-2 flex items-center justify-between rounded-[7px] bg-[var(--w-well)]/40 px-2.5 py-1.5 text-[12px]"
                data-testid={`scenario-delta-${idx}`}
              >
                <span className="text-[var(--w-ink-3)]">Delta vs Option A</span>
                {idx === 0 ? (
                  <span className="font-medium text-[var(--w-ink-2)]">Baseline</span>
                ) : (
                  <span
                    className={`num font-semibold ${
                      m.deltaProfitCad > 0
                        ? "text-[var(--w-green)]"
                        : m.deltaProfitCad < 0
                          ? "text-[var(--w-red)]"
                          : "text-[var(--w-ink-2)]"
                    }`}
                  >
                    {fmtSignedMoney(m.deltaProfitCad, "CAD")}
                    {m.deltaMarginPts !== null
                      ? ` / ${m.deltaMarginPts >= 0 ? "+" : ""}${m.deltaMarginPts.toFixed(1)}% margin`
                      : ""}
                  </span>
                )}
              </div>

              {/* Card Footer Actions */}
              <div className="mt-3 flex flex-wrap items-center justify-between gap-2 pt-1">
                <button
                  type="button"
                  onClick={() => setSelectedId(sc.id)}
                  aria-pressed={isSelected}
                  data-testid={`scenario-select-${idx}`}
                  className={`inline-flex h-7 items-center gap-1 rounded-[7px] border px-2 text-[12px] font-medium transition-colors cursor-pointer ${
                    isSelected
                      ? "border-[var(--w-accent)] bg-[var(--w-accent)] text-white"
                      : "border-[var(--w-line)] bg-[var(--w-canvas)] text-[var(--w-ink-2)] hover:text-[var(--w-ink)]"
                  }`}
                >
                  {isSelected && <Check className="size-3" aria-hidden />}
                  {isSelected ? "Selected for handoff" : "Select option"}
                </button>
                <button
                  type="button"
                  disabled={readOnly || preparingBc}
                  onClick={() => void handlePromote(sc, m)}
                  data-testid={`scenario-promote-${idx}`}
                  className="btn btn-primary btn-sm inline-flex items-center gap-1"
                >
                  <Sparkles className="size-3.5" aria-hidden />
                  {onPromoteToDraft ? "Promote to Draft" : "Promote to Assist Job"}
                </button>
              </div>
            </article>
          );
        })}
      </div>

      {/* End-to-End Handoff Bar */}
      <footer
        className="flex flex-col gap-2.5 border-t border-[var(--w-line)] bg-[var(--w-well)]/50 px-4 py-3"
        data-testid="studio-handoff-bar"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2 text-[12.5px] text-[var(--w-ink-2)]">
            <Calculator className="size-3.5 text-[var(--w-accent)]" aria-hidden />
            <span>
              Active handoff option:{" "}
              <strong className="text-[var(--w-ink)]" data-testid="studio-active-option-name">
                {activeScenario?.name}
              </strong>
            </span>
            {activeMetrics && (
              <span className="num text-[var(--w-ink-3)]">
                ({fmtMoney(activeMetrics.totalRevenueUsd, "USD")} / {fmtMoney(activeMetrics.totalRevenueCad, "CAD")} ·{" "}
                {activeMetrics.landedMarginPct === null ? "-" : `${activeMetrics.landedMarginPct.toFixed(1)}%`} margin)
              </span>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              disabled={exporting}
              onClick={() => void handleExportXlsx()}
              data-testid="quote-export-xlsx"
              className="btn btn-sm inline-flex items-center gap-1.5"
            >
              {exporting ? (
                <Loader2 className="size-3.5 animate-spin" aria-hidden />
              ) : (
                <FileSpreadsheet className="size-3.5" aria-hidden />
              )}
              <span>Export Quote Workbook (.xlsx)</span>
              <Download className="size-3" aria-hidden />
            </button>

            <button
              type="button"
              disabled={readOnly || preparingBc}
              onClick={() => void handlePrepareBcAssist()}
              data-testid="quote-prepare-bc-assist"
              className="btn btn-primary btn-sm inline-flex items-center gap-1.5"
              title="Creates an Assist job referencing plx.template and bc sales_quote_create for 2-step approval"
            >
              {preparingBc ? (
                <Loader2 className="size-3.5 animate-spin" aria-hidden />
              ) : (
                <Workflow className="size-3.5" aria-hidden />
              )}
              <span>Prepare BC Quote &amp; Petra Template in Assist</span>
            </button>

            <button
              type="button"
              disabled={readOnly || draftingEmail}
              onClick={() => void handleDraftEmail()}
              data-testid="quote-draft-email"
              className="btn btn-sm inline-flex items-center gap-1.5"
              title="Prepares an email preview for confirm-before-send; never auto-sent"
            >
              {draftingEmail ? (
                <Loader2 className="size-3.5 animate-spin" aria-hidden />
              ) : (
                <Mail className="size-3.5" aria-hidden />
              )}
              <span>Draft Customer Quote Email</span>
            </button>
          </div>
        </div>

        {statusMessage && (
          <p
            role="status"
            data-testid="studio-status-message"
            className="inline-flex items-center gap-1.5 text-[12.5px] font-medium text-[var(--w-green)]"
          >
            <CheckCircle2 className="size-3.5 shrink-0" aria-hidden />
            <span>{statusMessage}</span>
          </p>
        )}
        {errorMessage && (
          <p
            role="alert"
            data-testid="studio-error-message"
            className="inline-flex items-center gap-1.5 text-[12.5px] font-medium text-[var(--w-red)]"
          >
            <AlertTriangle className="size-3.5 shrink-0" aria-hidden />
            <span>{errorMessage}</span>
          </p>
        )}
      </footer>

      {emailDraft && (
        <ActionDialog
          card={{ id: emailDraft.card_id, subject: { label: emailDraft.subject } }}
          offer={SEND_EMAIL_OFFER}
          preset={emailDraft.to ? { to: [emailDraft.to] } : undefined}
          onClose={() => setEmailDraft(null)}
          onDone={handleEmailDone}
        />
      )}
    </section>
  );
}
