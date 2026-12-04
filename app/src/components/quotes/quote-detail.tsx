"use client";

import { Fragment, useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  History,
  Layers,
  Percent,
  Plus,
  SlidersHorizontal,
  Sparkles,
  StickyNote,
  Trash2,
  X,
} from "@/lib/icons";
import Link from "next/link";
import { Button } from "@/components/ui/button";
import { ErrorNotice } from "@/components/ui/notice";
import { cn } from "@/lib/cn";
import { formatDate } from "@/lib/format";
import { changeQuote, quoteErrorText } from "./quotes-api";
import { QuoteFinishPanel } from "./quote-finish-panel";
import {
  computeExactTotal,
  formatQuoteMoney,
  formatUnitCost,
  parseNumberList,
  type QuoteChangeOp,
  type QuoteChangeRecord,
  type QuoteCostLine,
  type QuoteCurrency,
  type QuoteFinishResponse,
  type QuoteViewResponse,
} from "./quotes-types";

function roleBadgeLabel(role: string): string {
  if (role === "fill") return "Fill";
  if (role === "packaging") return "Packaging";
  if (role === "raw_material") return "Material";
  return role.replace(/_/g, " ");
}

function ComponentRepriceRow({
  line,
  optionId,
  busy,
  onApply,
  onClose,
}: {
  line: QuoteCostLine;
  optionId: string;
  busy: boolean;
  onApply: (op: QuoteChangeOp) => Promise<boolean>;
  onClose: () => void;
}) {
  const [basis, setBasis] = useState<"latest_po" | "filemaker_order" | "supplier" | "person">(
    line.newest_po ? "latest_po" : "person",
  );
  const [supplier, setSupplier] = useState(line.choices?.[0]?.supplier ?? "");
  const [price, setPrice] = useState(line.unit_price ?? "");
  const [currency, setCurrency] = useState<QuoteCurrency>(
    line.currency === "USD" ? "USD" : "CAD",
  );
  const [localError, setLocalError] = useState<string | null>(null);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (busy) return;
    setLocalError(null);
    if (basis === "person") {
      const trimmed = price.trim();
      const n = trimmed === "" ? Number.NaN : Number(trimmed);
      if (!Number.isFinite(n) || n < 0) {
        setLocalError("Enter a valid unit price (0 or higher).");
        return;
      }
      const ok = await onApply({
        op: "reprice_component",
        option: optionId,
        component: line.item_code,
        basis: "person",
        price: n,
        currency,
      });
      if (ok) onClose();
      return;
    }
    if (basis === "supplier") {
      if (!supplier.trim()) {
        setLocalError("Choose or enter a supplier name.");
        return;
      }
      const ok = await onApply({
        op: "reprice_component",
        option: optionId,
        component: line.item_code,
        basis: "supplier",
        supplier: supplier.trim(),
      });
      if (ok) onClose();
      return;
    }
    const ok = await onApply({
      op: "reprice_component",
      option: optionId,
      component: line.item_code,
      basis,
    });
    if (ok) onClose();
  };

  return (
    <tr className="bg-surface/70">
      <td colSpan={6} className="px-3 py-3">
        <form onSubmit={(e) => void submit(e)} className="flex flex-wrap items-end gap-2.5" noValidate>
          <label className="space-y-1">
            <span className="block text-[11.5px] font-medium text-muted">Price basis</span>
            <select
              value={basis}
              onChange={(e) => setBasis(e.target.value as typeof basis)}
              className="h-8 rounded-md border border-border bg-bg px-2 text-[12.5px] text-fg"
            >
              <option value="latest_po">Newest PO line</option>
              <option value="filemaker_order">FileMaker order price</option>
              {(line.choices?.length ?? 0) > 0 && <option value="supplier">Specific supplier</option>}
              <option value="person">Custom unit price</option>
            </select>
          </label>

          {basis === "supplier" && (
            <label className="space-y-1">
              <span className="block text-[11.5px] font-medium text-muted">Supplier</span>
              <select
                value={supplier}
                onChange={(e) => setSupplier(e.target.value)}
                className="h-8 rounded-md border border-border bg-bg px-2 text-[12.5px] text-fg"
              >
                {(line.choices ?? []).map((c) => (
                  <option key={`${c.supplier}-${c.po}`} value={c.supplier}>
                    {c.supplier} ({c.price} {c.currency}, PO {c.po})
                  </option>
                ))}
              </select>
            </label>
          )}

          {basis === "person" && (
            <>
              <label className="space-y-1">
                <span className="block text-[11.5px] font-medium text-muted">Unit price</span>
                <input
                  type="number"
                  step="any"
                  min="0"
                  value={price}
                  onChange={(e) => setPrice(e.target.value)}
                  className="h-8 w-28 rounded-md border border-border bg-bg px-2 text-[12.5px] tabular-nums text-fg"
                />
              </label>
              <label className="space-y-1">
                <span className="block text-[11.5px] font-medium text-muted">Currency</span>
                <select
                  value={currency}
                  onChange={(e) => setCurrency(e.target.value as QuoteCurrency)}
                  className="h-8 rounded-md border border-border bg-bg px-2 text-[12.5px] text-fg"
                >
                  <option value="CAD">CAD</option>
                  <option value="USD">USD</option>
                </select>
              </label>
            </>
          )}

          <div className="flex items-center gap-1.5">
            <Button type="submit" size="xs" variant="primary" loading={busy}>
              Apply
            </Button>
            <Button type="button" size="xs" variant="ghost" onClick={onClose} disabled={busy}>
              Cancel
            </Button>
          </div>
          {localError && <p className="w-full text-[12px] text-late">{localError}</p>}
        </form>
      </td>
    </tr>
  );
}

export function QuoteDetail({
  view,
  lastChange,
  liveFinish,
  onClearLastChange,
  onUpdated,
  onFinished,
}: {
  view: QuoteViewResponse;
  lastChange: QuoteChangeRecord | null;
  liveFinish: QuoteFinishResponse | null;
  onClearLastChange: () => void;
  onUpdated: (next: QuoteViewResponse, change?: QuoteChangeRecord) => void;
  onFinished: (res: QuoteFinishResponse) => void;
}) {
  const { draft, figures, headline } = view;
  const isDraft = draft.status === "draft";
  const currency: QuoteCurrency = draft.quote_currency === "USD" ? "USD" : "CAD";

  const selectedOption =
    draft.options.find((o) => o.id === draft.selected) ?? draft.options[0] ?? null;
  const selectedFigs =
    figures.options.find((o) => o.id === (selectedOption?.id ?? draft.selected)) ??
    figures.options[0] ??
    null;
  const primaryTier = selectedFigs?.tiers[0] ?? null;

  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);
  const mountedRef = useRef(true);
  const [changeError, setChangeError] = useState<string | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // Live editor form states synced to draft changes
  const [marginInput, setMarginInput] = useState(draft.target_margin_pct ?? "");
  const [priceTier, setPriceTier] = useState<string>("__all__");
  const [priceInput, setPriceInput] = useState(primaryTier?.price ?? "");
  const [tiersInput, setTiersInput] = useState((draft.tiers ?? []).join(", "));
  const [fxInput, setFxInput] = useState(draft.fx?.rate ?? "");
  const [showFxEditor, setShowFxEditor] = useState(false);

  // Fixed cost form
  const [costLabel, setCostLabel] = useState("");
  const [costAmount, setCostAmount] = useState("");
  const [costCurrency, setCostCurrency] = useState<QuoteCurrency>("CAD");

  // Notes form
  const [noteInput, setNoteInput] = useState("");

  // Variant add form
  const [variantInput, setVariantInput] = useState("");

  // Reprice component row state
  const [repricingKey, setRepricingKey] = useState<string | null>(null);

  useEffect(() => {
    setMarginInput(draft.target_margin_pct ?? "");
    setTiersInput((draft.tiers ?? []).join(", "));
    setFxInput(draft.fx?.rate ?? "");
    setPriceInput(primaryTier?.price ?? "");
    setPriceTier("__all__");
    setChangeError(null);
    setRepricingKey(null);
  }, [draft.id, draft.version, draft.target_margin_pct, draft.fx?.rate, primaryTier?.price, draft.tiers]);

  const applyChanges = async (ops: QuoteChangeOp[]): Promise<boolean> => {
    if (!isDraft || ops.length === 0 || busyRef.current) return false;
    busyRef.current = true;
    setBusy(true);
    setChangeError(null);
    try {
      const res = await changeQuote(draft.id, ops);
      onUpdated({ status: "ok", draft: res.draft, figures: res.figures, headline: res.headline }, res.change);
      return true;
    } catch (err) {
      if (mountedRef.current) setChangeError(quoteErrorText(err));
      return false;
    } finally {
      busyRef.current = false;
      if (mountedRef.current) setBusy(false);
    }
  };

  const handleApplyMargin = (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = marginInput.trim();
    const pct = trimmed === "" ? Number.NaN : Number(trimmed);
    if (!Number.isFinite(pct) || pct < 0 || pct >= 100) {
      setChangeError("Target margin must be between 0% and 99.9%.");
      return;
    }
    void applyChanges([{ op: "set_margin", pct }]);
  };

  const handleSetPrice = (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = priceInput.trim();
    const p = trimmed === "" ? Number.NaN : Number(trimmed);
    if (!Number.isFinite(p) || p <= 0) {
      setChangeError(`Enter a positive unit price in ${currency}.`);
      return;
    }
    const op: QuoteChangeOp =
      priceTier === "__all__"
        ? { op: "set_price", price: p }
        : { op: "set_price", price: p, quantity: priceTier };
    void applyChanges([op]);
  };

  const handleUpdateTiers = (e: React.FormEvent) => {
    e.preventDefault();
    const parsed = parseNumberList(tiersInput);
    if (!parsed || parsed.length === 0) {
      setChangeError("Enter one or more positive tier quantities separated by commas.");
      return;
    }
    void applyChanges([{ op: "set_tiers", quantities: parsed }]);
  };

  const handleAddCost = async (e: React.FormEvent) => {
    e.preventDefault();
    const label = costLabel.trim();
    const trimmedAmt = costAmount.trim();
    const amt = trimmedAmt === "" ? Number.NaN : Number(trimmedAmt);
    if (!label) {
      setChangeError("Enter a label for the fixed cost (e.g. Freight).");
      return;
    }
    if (!Number.isFinite(amt) || amt <= 0) {
      setChangeError("Enter a fixed cost amount above 0.");
      return;
    }
    const ok = await applyChanges([{ op: "add_cost", label, amount: amt, currency: costCurrency }]);
    if (ok && mountedRef.current) {
      setCostLabel("");
      setCostAmount("");
    }
  };

  const handleAddNote = async (e: React.FormEvent) => {
    e.preventDefault();
    const text = noteInput.trim();
    if (!text) return;
    const ok = await applyChanges([{ op: "note", text }]);
    if (ok && mountedRef.current) setNoteInput("");
  };

  const handleSetCustomFx = async (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = fxInput.trim();
    const rate = trimmed === "" ? Number.NaN : Number(trimmed);
    if (!Number.isFinite(rate) || rate <= 0) {
      setChangeError("Exchange rate must be CAD per 1 USD above 0.");
      return;
    }
    const ok = await applyChanges([{ op: "set_fx", basis: "person", rate }]);
    if (ok && mountedRef.current) setShowFxEditor(false);
  };

  const handleAddVariant = async (e: React.FormEvent) => {
    e.preventDefault();
    const code = variantInput.trim();
    if (!code) return;
    const ok = await applyChanges([{ op: "add_option", item_code: code }]);
    if (ok && mountedRef.current) setVariantInput("");
  };

  const hasCustomPrices = Object.keys(draft.prices ?? {}).length > 0;
  const hasUnpricedTier =
    !selectedFigs || selectedFigs.tiers.length === 0 || selectedFigs.tiers.some((t) => !t.price);

  const primaryTotal =
    currency === "USD"
      ? primaryTier?.revenue_usd ?? computeExactTotal(primaryTier?.price, primaryTier?.units ?? primaryTier?.quantity)
      : primaryTier?.revenue_cad ?? computeExactTotal(primaryTier?.price, primaryTier?.units ?? primaryTier?.quantity);

  const askHref = `/ask?q=${encodeURIComponent(
    `Help me review quote ${draft.id} for ${draft.customer?.name || "this customer"} (${draft.product?.name || draft.product?.item_code || "product"})`,
  )}`;

  const currencyMove = lastChange?.moved?.find((m) => m.what === "currency");
  const beforeCurrency =
    typeof currencyMove?.before === "string" && currencyMove.before
      ? currencyMove.before
      : currency;

  const beforeTotal = lastChange
    ? computeExactTotal(lastChange.before.price, lastChange.before.quantity)
    : null;
  const afterTotal = lastChange
    ? computeExactTotal(lastChange.after.price, lastChange.after.quantity)
    : null;

  const existingCodes = new Set(
    draft.options.map((o) => (o.product.item_code || o.product.fm_code || "").toUpperCase()),
  );
  const availableVariants = (draft.evidence?.variants_available ?? []).filter((v) => {
    const code = (v.erp_code || v.item_code || v.fm_code || "").toUpperCase();
    return code && !existingCodes.has(code);
  });

  return (
    <div className="space-y-4" data-testid="quote-detail">
      {/* Header Card */}
      <section className="rounded-[14px] border border-border bg-bg p-5 shadow-[var(--w-shadow-card)] space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0 space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="text-[18px] font-semibold tracking-[-0.02em] text-fg">
                {draft.customer?.name || "Unnamed customer"}
              </h2>
              {draft.customer?.customer_code && (
                <span className="rounded-md bg-surface px-2 py-0.5 font-mono text-[11.5px] text-muted">
                  {draft.customer.customer_code}
                </span>
              )}
              <span
                data-testid="quote-status-badge"
                className={cn(
                  "inline-flex items-center rounded-[7px] px-2.5 py-0.5 text-[11.5px] font-medium capitalize",
                  isDraft
                    ? "bg-[var(--w-amber-tint)] text-[var(--w-amber)]"
                    : "bg-[var(--w-green-tint)] text-[var(--w-green)]",
                )}
              >
                {draft.status}
              </span>
              <span className="text-[12px] text-muted tabular-nums">v{draft.version}</span>
            </div>
            <p className="text-[13.5px] text-fg">
              {draft.product?.name || "Unnamed product"}
              {draft.product?.item_code && (
                <span className="ml-2 font-mono text-[12px] text-muted">{draft.product.item_code}</span>
              )}
              {draft.product?.selling_unit && (
                <span className="ml-1.5 text-[12px] text-muted">· sold by {draft.product.selling_unit}</span>
              )}
            </p>
            <p className="text-[12px] text-muted">
              Updated {formatDate(draft.updated_at)}
              {draft.customer?.contact_person ? ` · Contact: ${draft.customer.contact_person}` : ""}
              {draft.customer?.email ? ` (${draft.customer.email})` : ""}
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {/* Currency toggle */}
            <div
              className="inline-flex items-center rounded-lg border border-border bg-surface p-0.5"
              role="group"
              aria-label="Quote currency"
            >
              {(["CAD", "USD"] as const).map((cur) => (
                <button
                  key={cur}
                  type="button"
                  disabled={!isDraft || busy || currency === cur}
                  onClick={() => void applyChanges([{ op: "set_currency", currency: cur }])}
                  data-testid={`quote-currency-${cur}`}
                  className={cn(
                    "h-7 rounded-md px-2.5 text-[12px] font-medium transition-colors",
                    currency === cur
                      ? "bg-bg text-fg shadow-xs"
                      : "text-muted hover:text-fg disabled:cursor-default disabled:opacity-50 cursor-pointer",
                  )}
                >
                  {cur}
                </button>
              ))}
            </div>

            <Link
              href={askHref}
              className="inline-flex h-8 items-center gap-1.5 rounded-md border border-border bg-surface px-3 text-[12.5px] font-medium text-fg transition-colors hover:bg-hover"
            >
              <Sparkles className="size-3.5 text-muted" aria-hidden />
              Ask about quote
            </Link>
          </div>
        </div>

        {/* What Moved Banner */}
        {lastChange && (
          <div
            data-testid="quote-what-moved"
            role="status"
            className="rounded-[11px] border border-[var(--w-accent-underline)] bg-[var(--w-accent-tint)]/60 px-4 py-3 text-[13px] space-y-1.5"
          >
            <div className="flex items-start justify-between gap-2">
              <div className="space-y-1">
                <p className="font-semibold text-fg">
                  Updated to v{lastChange.version}: {lastChange.said.join(" ")}
                </p>
                <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[12.5px] tabular-nums text-[var(--w-ink-2)]">
                  <span>
                    Margin:{" "}
                    <strong>{lastChange.before.margin_pct ? `${lastChange.before.margin_pct}%` : "—"}</strong>{" "}
                    <ArrowRight className="inline size-3" aria-hidden />{" "}
                    <strong>{lastChange.after.margin_pct ? `${lastChange.after.margin_pct}%` : "—"}</strong>
                  </span>
                  <span>
                    Unit price:{" "}
                    <strong>{formatQuoteMoney(lastChange.before.price, beforeCurrency)}</strong>{" "}
                    <ArrowRight className="inline size-3" aria-hidden />{" "}
                    <strong>{formatQuoteMoney(lastChange.after.price, currency)}</strong>
                  </span>
                  {(beforeTotal || afterTotal) && (
                    <span>
                      Order total:{" "}
                      <strong>{formatQuoteMoney(beforeTotal, beforeCurrency)}</strong>{" "}
                      <ArrowRight className="inline size-3" aria-hidden />{" "}
                      <strong>{formatQuoteMoney(afterTotal, currency)}</strong>
                    </span>
                  )}
                </div>
              </div>
              <button
                type="button"
                onClick={onClearLastChange}
                aria-label="Dismiss change summary"
                className="inline-flex size-6 shrink-0 items-center justify-center rounded-md text-muted hover:bg-bg/70 hover:text-fg cursor-pointer"
              >
                <X className="size-3.5" aria-hidden />
              </button>
            </div>
          </div>
        )}

        {changeError && <ErrorNotice message={changeError} />}

        {/* KPI Strip */}
        <div className="grid grid-cols-2 gap-3 lg:grid-cols-4" data-testid="quote-kpi-strip">
          <div className="rounded-[11px] border border-border bg-surface/60 px-3.5 py-3">
            <p className="text-[11.5px] font-medium text-muted">
              Selling price ({selectedFigs?.unit || draft.product?.selling_unit || "unit"})
            </p>
            <p className="mt-1 text-[18px] font-semibold tabular-nums text-fg" data-testid="kpi-price">
              {formatQuoteMoney(primaryTier?.price ?? headline.price, currency)}
            </p>
            <p className="mt-0.5 truncate text-[11.5px] text-muted">
              {primaryTier?.price_basis || headline.status || "—"}
            </p>
          </div>

          <div className="rounded-[11px] border border-border bg-surface/60 px-3.5 py-3">
            <p className="text-[11.5px] font-medium text-muted">
              Order total ({primaryTier?.units ?? primaryTier?.quantity ?? headline.quantity ?? "—"} {selectedFigs?.unit || ""})
            </p>
            <p className="mt-1 text-[18px] font-semibold tabular-nums text-fg" data-testid="kpi-total">
              {formatQuoteMoney(primaryTotal, currency)}
            </p>
            <p className="mt-0.5 text-[11.5px] tabular-nums text-muted">
              {currency === "CAD" && primaryTier?.revenue_usd
                ? `${formatQuoteMoney(primaryTier.revenue_usd, "USD")}`
                : currency === "USD" && primaryTier?.revenue_cad
                  ? `${formatQuoteMoney(primaryTier.revenue_cad, "CAD")}`
                  : draft.fx
                    ? `FX ${draft.fx.rate} CAD/USD`
                    : "No FX rate"}
            </p>
          </div>

          <div className="rounded-[11px] border border-border bg-surface/60 px-3.5 py-3">
            <p className="text-[11.5px] font-medium text-muted">Unit cost (CAD)</p>
            <p className="mt-1 text-[18px] font-semibold tabular-nums text-fg" data-testid="kpi-unit-cost">
              {formatUnitCost(selectedFigs?.unit_cost_cad, "CAD")}
            </p>
            <p className="mt-0.5 text-[11.5px] tabular-nums text-muted">
              {selectedFigs?.cost_cad_per_kg
                ? `${formatUnitCost(selectedFigs.cost_cad_per_kg, "CAD")} / kg`
                : selectedOption?.product.each_per_unit
                  ? `${selectedOption.product.each_per_unit} EA / ${selectedFigs?.unit || "unit"}`
                  : "Cost breakdown below"}
            </p>
          </div>

          <div className="rounded-[11px] border border-border bg-surface/60 px-3.5 py-3">
            <p className="text-[11.5px] font-medium text-muted">Selected margin</p>
            <p
              data-testid="kpi-margin"
              className={cn(
                "mt-1 text-[18px] font-semibold tabular-nums",
                primaryTier?.margin_pct == null
                  ? "text-[var(--w-amber)]"
                  : primaryTier.making_money
                    ? "text-[var(--w-green)]"
                    : "text-[var(--w-red)]",
              )}
            >
              {primaryTier?.margin_pct != null ? `${primaryTier.margin_pct}%` : "Unknown"}
            </p>
            <p className="mt-0.5 text-[11.5px] tabular-nums text-muted">
              {primaryTier?.margin_cad
                ? `${formatQuoteMoney(primaryTier.margin_cad, "CAD")}${
                    primaryTier.margin_usd ? ` · ${formatQuoteMoney(primaryTier.margin_usd, "USD")}` : ""
                  }`
                : primaryTier?.status || "Cost missing"}
            </p>
          </div>
        </div>
      </section>

      {/* Recommendation & Price Moves */}
      {figures.recommendation &&
        ((figures.recommendation.why?.length ?? 0) > 0 ||
          (figures.recommendation.price_moves?.length ?? 0) > 0) && (
          <section className="rounded-[14px] border border-border bg-bg p-4 shadow-[var(--w-shadow-card)] space-y-2.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <CheckCircle2 className="size-4 text-[var(--w-green)]" aria-hidden />
                <h3 className="text-[13.5px] font-semibold text-fg">
                  Recommendation
                  {figures.recommendation.option ? `: Option ${figures.recommendation.option}` : ""}
                </h3>
              </div>
              {isDraft &&
                figures.recommendation.option &&
                figures.recommendation.option !== draft.selected && (
                  <Button
                    type="button"
                    size="xs"
                    variant="outline"
                    disabled={busy}
                    onClick={() =>
                      void applyChanges([
                        { op: "select_option", option: figures.recommendation!.option! },
                      ])
                    }
                  >
                    Select Option {figures.recommendation.option}
                  </Button>
                )}
            </div>
            {(figures.recommendation.why ?? []).length > 0 && (
              <ul className="space-y-1 pl-4 text-[12.5px] leading-5 text-muted list-disc">
                {figures.recommendation.why!.map((line, i) => (
                  <li key={i}>{line}</li>
                ))}
              </ul>
            )}
            {(figures.recommendation.price_moves ?? []).length > 0 && (
              <div className="rounded-[9px] border border-border bg-[var(--w-amber-tint)]/50 px-3 py-2 space-y-1">
                <p className="flex items-center gap-1.5 text-[12px] font-semibold text-[var(--w-amber)]">
                  <AlertTriangle className="size-3.5" aria-hidden />
                  Component PO prices moved since the manufacturing order
                </p>
                <ul className="space-y-0.5 pl-4 text-[12px] leading-5 text-fg list-disc">
                  {figures.recommendation.price_moves!.map((m, i) => (
                    <li key={i}>{m}</li>
                  ))}
                </ul>
              </div>
            )}
          </section>
        )}

      {/* Product / Packaging Options */}
      <section className="rounded-[14px] border border-border bg-bg p-5 shadow-[var(--w-shadow-card)] space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Layers className="size-4 text-muted" aria-hidden />
            <h3 className="text-[14px] font-semibold text-fg">
              Product options ({draft.options.length})
            </h3>
          </div>
          {isDraft && (
            <form onSubmit={(e) => void handleAddVariant(e)} className="flex items-center gap-1.5">
              {availableVariants.length > 0 ? (
                <select
                  aria-label="Add packaging variant"
                  value={variantInput}
                  onChange={(e) => setVariantInput(e.target.value)}
                  className="h-7 rounded-md border border-border bg-surface px-2 text-[12px] text-fg"
                >
                  <option value="">Add same-bulk variant...</option>
                  {availableVariants.map((v, i) => {
                    const code = v.erp_code || v.item_code || v.fm_code || "";
                    return (
                      <option key={`${code}-${i}`} value={code}>
                        {code} {v.name ? `— ${v.name}` : ""}
                      </option>
                    );
                  })}
                </select>
              ) : (
                <input
                  type="text"
                  value={variantInput}
                  onChange={(e) => setVariantInput(e.target.value)}
                  placeholder="Variant item code"
                  aria-label="Add variant item code"
                  className="h-7 w-36 rounded-md border border-border bg-surface px-2 text-[12px] text-fg placeholder:text-muted"
                />
              )}
              <Button type="submit" size="xs" variant="outline" disabled={busy || !variantInput.trim()}>
                <Plus className="size-3" aria-hidden />
                Add
              </Button>
            </form>
          )}
        </div>

        <div className="grid grid-cols-1 gap-2.5 md:grid-cols-2" data-testid="quote-options-grid">
          {draft.options.map((opt) => {
            const optFigs = figures.options.find((f) => f.id === opt.id);
            const active = opt.id === draft.selected;
            const isRec = figures.recommendation?.option === opt.id;
            const firstTier = optFigs?.tiers[0];
            return (
              <div
                key={opt.id}
                data-testid={`quote-option-${opt.id}`}
                className={cn(
                  "rounded-[11px] border p-3.5 transition-colors",
                  active
                    ? "border-[var(--w-accent)] bg-[var(--w-accent-tint)]/35"
                    : "border-border bg-surface/50 hover:border-border-strong",
                )}
              >
                <div className="flex items-start justify-between gap-2">
                  <button
                    type="button"
                    disabled={!isDraft || busy || active}
                    onClick={() => void applyChanges([{ op: "select_option", option: opt.id }])}
                    className={cn(
                      "min-w-0 flex-1 text-left",
                      isDraft && !active ? "cursor-pointer" : "cursor-default",
                    )}
                  >
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="inline-flex size-5 items-center justify-center rounded-md bg-bg font-mono text-[11.5px] font-semibold text-fg ring-1 ring-border">
                        {opt.id}
                      </span>
                      <span className="truncate text-[13.5px] font-semibold text-fg">{opt.label}</span>
                      {active && (
                        <span className="rounded-[7px] bg-accent px-2 py-0.5 text-[10.5px] font-medium text-accent-fg">
                          Selected
                        </span>
                      )}
                      {isRec && (
                        <span className="rounded-[7px] bg-[var(--w-green-tint)] px-2 py-0.5 text-[10.5px] font-medium text-[var(--w-green)]">
                          Recommended
                        </span>
                      )}
                    </div>
                    <p className="mt-1 text-[12px] text-muted">
                      {opt.product.item_code || opt.product.fm_code || "No item code"}
                      {opt.bom?.order ? ` · MO ${opt.bom.order} (${opt.bom.date || "undated"})` : ""}
                    </p>
                    <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-[12px] tabular-nums">
                      <span className="text-fg">
                        Cost: <strong>{formatUnitCost(optFigs?.unit_cost_cad, "CAD")}</strong>/{optFigs?.unit || "unit"}
                      </span>
                      {firstTier?.price && (
                        <span className="text-fg">
                          Price: <strong>{formatQuoteMoney(firstTier.price, currency)}</strong>
                        </span>
                      )}
                      {firstTier?.margin_pct != null && (
                        <span className="text-muted">Margin: {firstTier.margin_pct}%</span>
                      )}
                    </div>
                    {(optFigs?.gaps?.length ?? 0) > 0 && (
                      <p className="mt-1.5 text-[11.5px] text-[var(--w-amber)]">
                        {optFigs!.gaps.join("; ")}
                      </p>
                    )}
                  </button>

                  {isDraft && draft.options.length > 1 && (
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() => void applyChanges([{ op: "drop_option", option: opt.id }])}
                      aria-label={`Remove option ${opt.id}`}
                      title={`Remove option ${opt.id}`}
                      className="inline-flex size-7 shrink-0 items-center justify-center rounded-md text-muted hover:bg-hover hover:text-late cursor-pointer"
                    >
                      <Trash2 className="size-3.5" aria-hidden />
                    </button>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      </section>

      {/* Tiers & Live Margin / Pricing Controls */}
      <section className="rounded-[14px] border border-border bg-bg p-5 shadow-[var(--w-shadow-card)] space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <SlidersHorizontal className="size-4 text-muted" aria-hidden />
            <h3 className="text-[14px] font-semibold text-fg">
              Tiers &amp; margin ({currency})
            </h3>
          </div>
          <div className="flex flex-wrap items-center gap-2 text-[12px] text-muted">
            <span>
              FX:{" "}
              <strong className="tabular-nums text-fg">
                {draft.fx ? `${draft.fx.rate} CAD/USD` : "Not stated"}
              </strong>
              {draft.fx?.label ? ` (${draft.fx.label})` : ""}
            </span>
            {isDraft && (
              <button
                type="button"
                onClick={() => setShowFxEditor((v) => !v)}
                className="font-medium text-accent hover:underline cursor-pointer"
              >
                {showFxEditor ? "Hide FX" : "Edit FX"}
              </button>
            )}
          </div>
        </div>

        {showFxEditor && isDraft && (
          <div className="rounded-[10px] border border-border bg-surface p-3 space-y-2">
            <form onSubmit={(e) => void handleSetCustomFx(e)} className="flex flex-wrap items-end gap-2" noValidate>
              <label className="space-y-1">
                <span className="block text-[11.5px] font-medium text-muted">Custom CAD per 1 USD</span>
                <input
                  type="number"
                  step="any"
                  min="0.0001"
                  value={fxInput}
                  onChange={(e) => setFxInput(e.target.value)}
                  className="h-8 w-32 rounded-md border border-border bg-bg px-2.5 text-[12.5px] tabular-nums text-fg"
                />
              </label>
              <Button type="submit" size="sm" variant="primary" loading={busy}>
                Apply rate
              </Button>
              {(draft.fx_other ?? []).map((oth) => (
                <Button
                  key={`${oth.basis}-${oth.rate}`}
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={busy}
                  onClick={() => {
                    if (oth.basis === "person") {
                      const rateNum = Number(oth.rate);
                      if (!Number.isFinite(rateNum) || rateNum <= 0) {
                        setChangeError("Saved exchange rate is not a valid positive number.");
                        return;
                      }
                      void applyChanges([{ op: "set_fx", basis: "person", rate: rateNum }]);
                      return;
                    }
                    void applyChanges([
                      {
                        op: "set_fx",
                        basis: oth.basis === "sage_posted" ? "sage_posted" : "bc_rate_table",
                      },
                    ]);
                  }}
                >
                  Use {oth.label || oth.basis} ({oth.rate})
                </Button>
              ))}
            </form>
          </div>
        )}

        {/* Tiers Table */}
        <div className="overflow-x-auto rounded-[10px] border border-border">
          <table className="w-full text-left text-[12.5px] tabular-nums" data-testid="quote-tiers-table">
            <thead>
              <tr className="border-b border-border bg-surface/60 text-muted">
                <th className="px-3 py-2 font-medium">Quantity</th>
                <th className="px-3 py-2 font-medium text-right">Unit price</th>
                <th className="px-3 py-2 font-medium">Price basis</th>
                <th className="px-3 py-2 font-medium text-right">Unit cost (CAD)</th>
                <th className="px-3 py-2 font-medium text-right">Total ({currency})</th>
                <th className="px-3 py-2 font-medium text-right">Margin</th>
                <th className="px-3 py-2 font-medium text-right">Margin %</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {(selectedFigs?.tiers ?? []).map((tier) => {
                const tierTotal =
                  currency === "USD"
                    ? tier.revenue_usd ?? computeExactTotal(tier.price, tier.units ?? tier.quantity)
                    : tier.revenue_cad ?? computeExactTotal(tier.price, tier.units ?? tier.quantity);
                const tierMargin = currency === "USD" ? tier.margin_usd : tier.margin_cad;
                return (
                  <tr key={tier.quantity}>
                    <td className="px-3 py-2.5 font-medium text-fg">
                      {tier.units ?? tier.quantity} {selectedFigs?.unit || ""}
                      {tier.equal_bulk_of && (
                        <span className="block text-[11px] font-normal text-muted">
                          Same bulk as {tier.equal_bulk_of}
                        </span>
                      )}
                    </td>
                    <td className="px-3 py-2.5 text-right font-semibold text-fg">
                      {tier.price ? formatQuoteMoney(tier.price, currency) : "—"}
                    </td>
                    <td className="px-3 py-2.5 text-muted">
                      {tier.price_basis || tier.status || "—"}
                    </td>
                    <td className="px-3 py-2.5 text-right text-fg">
                      {formatUnitCost(tier.unit_cost_cad, "CAD")}
                    </td>
                    <td className="px-3 py-2.5 text-right font-medium text-fg">
                      {formatQuoteMoney(tierTotal, currency)}
                    </td>
                    <td className="px-3 py-2.5 text-right text-fg">
                      {formatQuoteMoney(tierMargin, currency)}
                    </td>
                    <td
                      className={cn(
                        "px-3 py-2.5 text-right font-semibold",
                        tier.margin_pct == null
                          ? "text-[var(--w-amber)]"
                          : tier.making_money
                            ? "text-[var(--w-green)]"
                            : "text-[var(--w-red)]",
                      )}
                    >
                      {tier.margin_pct != null ? `${tier.margin_pct}%` : "—"}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>

        {selectedFigs?.at_last_price && (
          <p className="text-[12px] text-muted">
            Last invoiced price to this customer:{" "}
            <strong className="text-fg">
              {formatQuoteMoney(selectedFigs.at_last_price.price, selectedFigs.at_last_price.currency)}
            </strong>
            {selectedFigs.at_last_price.invoice ? ` on ${selectedFigs.at_last_price.invoice}` : ""}
            {selectedFigs.at_last_price.margin_pct != null
              ? ` (${selectedFigs.at_last_price.margin_pct}% margin at current cost)`
              : ""}
            .
          </p>
        )}

        {/* Live Editing Controls (Draft only) */}
        {isDraft && (
          <div className="grid grid-cols-1 gap-3 border-t border-border pt-4 xl:grid-cols-3" data-testid="quote-live-editor">
            {/* Target Margin */}
            <form
              onSubmit={handleApplyMargin}
              noValidate
              className="rounded-[10px] border border-border bg-surface/50 p-3 space-y-2"
            >
              <label className="block space-y-1">
                <span className="flex items-center gap-1 text-[12px] font-medium text-fg">
                  <Percent className="size-3.5 text-muted" aria-hidden />
                  Target margin (%)
                </span>
                <input
                  type="number"
                  name="target_margin"
                  step="any"
                  min="0"
                  max="99.9"
                  value={marginInput}
                  onChange={(e) => setMarginInput(e.target.value)}
                  className="h-8 w-full rounded-md border border-border bg-bg px-2.5 text-[13px] tabular-nums text-fg outline-none focus:border-[var(--w-accent)]"
                />
              </label>
              <Button
                type="submit"
                size="sm"
                variant="secondary"
                loading={busy}
                className="w-full"
                data-testid="quote-apply-margin"
              >
                Apply margin
              </Button>
            </form>

            {/* Set Price Override */}
            <form
              onSubmit={handleSetPrice}
              noValidate
              className="rounded-[10px] border border-border bg-surface/50 p-3 space-y-2"
            >
              <div className="flex items-center justify-between gap-2">
                <span className="text-[12px] font-medium text-fg">Set unit price ({currency})</span>
                {hasCustomPrices && (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void applyChanges([{ op: "clear_price" }])}
                    data-testid="quote-clear-price"
                    className="text-[11.5px] font-medium text-accent hover:underline cursor-pointer"
                  >
                    Clear override
                  </button>
                )}
              </div>
              <div className="flex gap-1.5">
                <select
                  aria-label="Tier to price"
                  value={priceTier}
                  onChange={(e) => setPriceTier(e.target.value)}
                  className="h-8 rounded-md border border-border bg-bg px-2 text-[12px] text-fg"
                >
                  <option value="__all__">All tiers</option>
                  {(draft.tiers ?? []).map((t) => (
                    <option key={t} value={t}>
                      Qty {t}
                    </option>
                  ))}
                </select>
                <input
                  type="number"
                  name="custom_price"
                  aria-label="Custom unit price"
                  step="any"
                  min="0.01"
                  value={priceInput}
                  onChange={(e) => setPriceInput(e.target.value)}
                  placeholder="Unit price"
                  className="h-8 min-w-0 flex-1 rounded-md border border-border bg-bg px-2.5 text-[13px] tabular-nums text-fg outline-none focus:border-[var(--w-accent)]"
                />
              </div>
              <Button
                type="submit"
                size="sm"
                variant="secondary"
                loading={busy}
                className="w-full"
                data-testid="quote-apply-price"
              >
                Set price
              </Button>
            </form>

            {/* Tier Quantities */}
            <form
              onSubmit={handleUpdateTiers}
              className="rounded-[10px] border border-border bg-surface/50 p-3 space-y-2"
            >
              <label className="block space-y-1">
                <span className="block text-[12px] font-medium text-fg">Order tiers (comma-separated)</span>
                <input
                  type="text"
                  name="tiers"
                  value={tiersInput}
                  onChange={(e) => setTiersInput(e.target.value)}
                  placeholder="100, 400, 1000"
                  className="h-8 w-full rounded-md border border-border bg-bg px-2.5 text-[13px] tabular-nums text-fg outline-none focus:border-[var(--w-accent)]"
                />
              </label>
              <Button
                type="submit"
                size="sm"
                variant="secondary"
                loading={busy}
                className="w-full"
                data-testid="quote-apply-tiers"
              >
                Update tiers
              </Button>
            </form>
          </div>
        )}
      </section>

      {/* Cost Breakdown (Selected Option BOM & Fill) */}
      {selectedOption && (
        <section className="rounded-[14px] border border-border bg-bg p-5 shadow-[var(--w-shadow-card)] space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h3 className="text-[14px] font-semibold text-fg">
                Cost breakdown · Option {selectedOption.id}
              </h3>
              <p className="text-[12px] text-muted">
                {selectedOption.product.each_basis || "Per-each costs multiplied by eaches per selling unit."}
              </p>
            </div>
            <span className="text-[13px] font-semibold tabular-nums text-fg">
              Total: {formatUnitCost(selectedFigs?.unit_cost_cad, "CAD")} / {selectedFigs?.unit || "unit"}
            </span>
          </div>

          <div className="overflow-x-auto rounded-[10px] border border-border">
            <table className="w-full text-left text-[12.5px] tabular-nums" data-testid="quote-cost-table">
              <thead>
                <tr className="border-b border-border bg-surface/60 text-muted">
                  <th className="px-3 py-2 font-medium">Component</th>
                  <th className="px-3 py-2 font-medium">Role</th>
                  <th className="px-3 py-2 font-medium text-right">Qty / each</th>
                  <th className="px-3 py-2 font-medium text-right">Unit price</th>
                  <th className="px-3 py-2 font-medium text-right">CAD / each</th>
                  <th className="px-3 py-2 font-medium">Source</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {selectedOption.lines.map((line) => {
                  const isFill = line.role === "fill";
                  const repricing = repricingKey === line.key;
                  return (
                    <Fragment key={line.key}>
                      <tr>
                        <td className="px-3 py-2.5">
                          <span className="font-medium text-fg">{line.name || line.item_code || "Fill"}</span>
                          {line.item_code && (
                            <span className="ml-1.5 font-mono text-[11.5px] text-muted">{line.item_code}</span>
                          )}
                        </td>
                        <td className="px-3 py-2.5">
                          <span className="rounded-md bg-surface px-2 py-0.5 text-[11px] font-medium capitalize text-muted">
                            {roleBadgeLabel(line.role)}
                          </span>
                        </td>
                        <td className="px-3 py-2.5 text-right text-fg">{line.qty_per_each ?? "—"}</td>
                        <td className="px-3 py-2.5 text-right text-fg">
                          {line.unit_price ? formatUnitCost(line.unit_price, line.currency || "CAD") : "—"}
                        </td>
                        <td className="px-3 py-2.5 text-right font-medium text-fg">
                          {formatUnitCost(line.cost_cad_per_each, "CAD")}
                        </td>
                        <td className="px-3 py-2.5">
                          <div className="flex items-start justify-between gap-2">
                            <div className="min-w-0 space-y-0.5">
                              {line.gap ? (
                                <p className="text-[12px] font-medium text-[var(--w-red)]">{line.gap}</p>
                              ) : (
                                <p className="text-[12px] text-muted">{line.price_label || "—"}</p>
                              )}
                              {line.zero_price && (
                                <p className="text-[11.5px] text-[var(--w-amber)]">{line.zero_price}</p>
                              )}
                            </div>
                            {isDraft && !isFill && line.item_code && (
                              <button
                                type="button"
                                disabled={busy}
                                onClick={() => setRepricingKey(repricing ? null : line.key)}
                                className="shrink-0 text-[11.5px] font-medium text-accent hover:underline cursor-pointer"
                              >
                                {repricing ? "Close" : "Reprice"}
                              </button>
                            )}
                          </div>
                        </td>
                      </tr>
                      {repricing && isDraft && !isFill && (
                        <ComponentRepriceRow
                          line={line}
                          optionId={selectedOption.id}
                          busy={busy}
                          onApply={(op) => applyChanges([op])}
                          onClose={() => setRepricingKey(null)}
                        />
                      )}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {/* Fixed Order Costs + Customer Notes */}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
        <section className="rounded-[14px] border border-border bg-bg p-5 shadow-[var(--w-shadow-card)] space-y-3">
          <div className="flex items-center justify-between gap-2">
            <h3 className="text-[14px] font-semibold text-fg">
              Fixed order costs ({draft.fixed_costs.length})
            </h3>
            {figures.fixed_cad_per_order && figures.fixed_cad_per_order !== "0.00" && (
              <span className="text-[12px] font-medium tabular-nums text-muted">
                {formatQuoteMoney(figures.fixed_cad_per_order, "CAD")} / order
              </span>
            )}
          </div>

          {draft.fixed_costs.length === 0 ? (
            <p className="text-[12.5px] text-muted">
              No fixed per-order costs added yet (freight, setup, or tooling).
            </p>
          ) : (
            <ul className="divide-y divide-border rounded-[10px] border border-border">
              {draft.fixed_costs.map((fc) => (
                <li key={fc.key} className="flex items-center justify-between gap-2 px-3 py-2 text-[13px]">
                  <div className="min-w-0">
                    <span className="font-medium text-fg">{fc.label}</span>
                    {fc.source?.label && (
                      <span className="ml-1.5 text-[12px] text-muted">· {fc.source.label}</span>
                    )}
                  </div>
                  <div className="flex items-center gap-2 shrink-0">
                    <span className="font-medium tabular-nums text-fg">
                      {formatQuoteMoney(fc.amount, fc.currency)}
                    </span>
                    {isDraft && (
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => void applyChanges([{ op: "remove_cost", key: fc.key }])}
                        aria-label={`Remove ${fc.label}`}
                        className="inline-flex size-6 items-center justify-center rounded-md text-muted hover:bg-hover hover:text-late cursor-pointer"
                      >
                        <Trash2 className="size-3.5" aria-hidden />
                      </button>
                    )}
                  </div>
                </li>
              ))}
            </ul>
          )}

          {isDraft && (
            <form onSubmit={(e) => void handleAddCost(e)} className="flex flex-wrap items-center gap-2 pt-1" noValidate>
              <input
                type="text"
                value={costLabel}
                onChange={(e) => setCostLabel(e.target.value)}
                placeholder="Cost label (e.g. Freight)"
                aria-label="Fixed cost label"
                className="h-8 min-w-[140px] flex-1 rounded-md border border-border bg-surface px-2.5 text-[12.5px] text-fg placeholder:text-muted"
              />
              <input
                type="number"
                step="any"
                min="0.01"
                value={costAmount}
                onChange={(e) => setCostAmount(e.target.value)}
                placeholder="Amount"
                aria-label="Fixed cost amount"
                className="h-8 w-24 rounded-md border border-border bg-surface px-2.5 text-[12.5px] tabular-nums text-fg placeholder:text-muted"
              />
              <select
                aria-label="Fixed cost currency"
                value={costCurrency}
                onChange={(e) => setCostCurrency(e.target.value as QuoteCurrency)}
                className="h-8 rounded-md border border-border bg-surface px-2 text-[12.5px] text-fg"
              >
                <option value="CAD">CAD</option>
                <option value="USD">USD</option>
              </select>
              <Button type="submit" size="sm" variant="outline" loading={busy} data-testid="quote-add-cost">
                <Plus className="size-3.5" aria-hidden />
                Add
              </Button>
            </form>
          )}
        </section>

        {/* Customer Quote Notes */}
        <section className="rounded-[14px] border border-border bg-bg p-5 shadow-[var(--w-shadow-card)] space-y-3">
          <div className="flex items-center gap-2">
            <StickyNote className="size-4 text-muted" aria-hidden />
            <h3 className="text-[14px] font-semibold text-fg">
              Customer quote notes ({(draft.notes ?? []).length})
            </h3>
          </div>

          {(draft.notes ?? []).length === 0 ? (
            <p className="text-[12.5px] text-muted">
              Lines added here appear under Terms on the customer PDF document.
            </p>
          ) : (
            <ul className="space-y-1.5 pl-4 text-[12.5px] leading-5 text-fg list-disc">
              {(draft.notes ?? []).map((n, idx) => (
                <li key={idx}>{n}</li>
              ))}
            </ul>
          )}

          {isDraft && (
            <form onSubmit={(e) => void handleAddNote(e)} className="flex items-center gap-2 pt-1">
              <input
                type="text"
                maxLength={400}
                value={noteInput}
                onChange={(e) => setNoteInput(e.target.value)}
                placeholder="Add a term or delivery note to the customer quote"
                aria-label="Customer quote note"
                className="h-8 min-w-0 flex-1 rounded-md border border-border bg-surface px-2.5 text-[12.5px] text-fg placeholder:text-muted"
              />
              <Button type="submit" size="sm" variant="outline" loading={busy} disabled={!noteInput.trim()}>
                Add note
              </Button>
            </form>
          )}
        </section>
      </div>

      {/* Assumptions & Change History */}
      <section className="rounded-[14px] border border-border bg-bg px-5 py-3.5 shadow-[var(--w-shadow-card)] space-y-2.5">
        <details>
          <summary className="cursor-pointer text-[13px] font-semibold text-fg">
            Assumptions &amp; evidence ({draft.assumptions.length})
          </summary>
          <ul className="mt-2 space-y-1 pl-4 text-[12.5px] leading-5 text-muted list-disc">
            {draft.assumptions.map((a, idx) => (
              <li key={idx}>{a}</li>
            ))}
          </ul>
        </details>

        {draft.history.length > 0 && (
          <details className="border-t border-border pt-2.5">
            <summary className="flex cursor-pointer items-center gap-1.5 text-[13px] font-semibold text-fg">
              <History className="size-3.5 text-muted" aria-hidden />
              Change history ({draft.history.length})
            </summary>
            <ol className="mt-2 space-y-1.5 text-[12.5px]">
              {[...draft.history].reverse().map((h) => (
                <li
                  key={h.version}
                  className="rounded-lg border border-border bg-surface/50 px-3 py-2 space-y-0.5"
                >
                  <p className="font-medium text-fg">
                    v{h.version} · {formatDate(h.at)}: {h.said.join(" ")}
                  </p>
                  <p className="text-[12px] tabular-nums text-muted">
                    Margin {h.before.margin_pct != null ? `${h.before.margin_pct}%` : "—"} →{" "}
                    {h.after.margin_pct != null ? `${h.after.margin_pct}%` : "—"} · Price{" "}
                    {h.before.price ?? "—"} → {h.after.price ?? "—"}
                  </p>
                </li>
              ))}
            </ol>
          </details>
        )}
      </section>

      {/* Finish Quote Panel */}
      <QuoteFinishPanel
        key={draft.id}
        draft={draft}
        liveFinish={liveFinish}
        hasUnpricedTier={hasUnpricedTier}
        onFinished={onFinished}
      />
    </div>
  );
}
