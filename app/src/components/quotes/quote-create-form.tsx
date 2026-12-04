"use client";

import { useRef, useState } from "react";
import { Calculator, Sparkles, X } from "@/lib/icons";
import Link from "next/link";
import { Button } from "@/components/ui/button";
import { ErrorNotice } from "@/components/ui/notice";
import { quoteErrorText, startQuote } from "./quotes-api";
import {
  parseNumberList,
  type QuoteAskResponse,
  type QuoteCandidate,
  type QuoteCurrency,
  type QuoteStartRequest,
  type QuoteViewResponse,
} from "./quotes-types";

export function QuoteCreateForm({
  onCreated,
  onCancel,
  showCancel = true,
}: {
  onCreated: (created: QuoteViewResponse) => void;
  onCancel?: () => void;
  showCancel?: boolean;
}) {
  const [customer, setCustomer] = useState("");
  const [product, setProduct] = useState("");
  const [quantitiesText, setQuantitiesText] = useState("");
  const [currency, setCurrency] = useState<"" | QuoteCurrency>("");
  const [optionsText, setOptionsText] = useState("");
  const [notes, setNotes] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const submittingRef = useRef(false);
  const [validationError, setValidationError] = useState<string | null>(null);
  const [serverError, setServerError] = useState<string | null>(null);
  const [disambiguate, setDisambiguate] = useState<QuoteAskResponse | null>(null);

  const submitWith = async (overrides?: { customer?: string; product?: string }) => {
    if (submittingRef.current || submitting) return;
    const cust = (overrides?.customer ?? customer).trim();
    const prod = (overrides?.product ?? product).trim();
    const parsedQtys = parseNumberList(quantitiesText);

    setValidationError(null);
    setServerError(null);

    if (!cust) {
      setValidationError("Enter a customer name or code.");
      return;
    }
    if (!prod) {
      setValidationError("Enter a product name or item code.");
      return;
    }
    if (parsedQtys === null || parsedQtys.length === 0) {
      setValidationError("Enter one or more positive quantities, separated by commas.");
      return;
    }

    const optionCodes = optionsText
      .split(/[\s,;]+/)
      .map((s) => s.trim())
      .filter(Boolean);

    const payload: QuoteStartRequest = {
      customer: cust,
      product: prod,
      ...(parsedQtys.length === 1 ? { quantity: parsedQtys[0] } : { tiers: parsedQtys }),
      ...(optionCodes.length > 0 ? { options: optionCodes } : {}),
      ...(currency ? { currency } : {}),
      ...(notes.trim() ? { text: notes.trim() } : {}),
    };

    submittingRef.current = true;
    setSubmitting(true);
    try {
      const res = await startQuote(payload);
      if (res.status === "ask") {
        setDisambiguate(res);
        return;
      }
      setDisambiguate(null);
      onCreated(res);
    } catch (err) {
      setServerError(quoteErrorText(err));
    } finally {
      submittingRef.current = false;
      setSubmitting(false);
    }
  };

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    void submitWith();
  };

  const pickCandidate = (candidate: QuoteCandidate) => {
    if (!disambiguate) return;
    if (disambiguate.which === "customer") {
      const next = candidate.customer_code || candidate.name || "";
      setCustomer(next);
      setDisambiguate(null);
      void submitWith({ customer: next });
    } else {
      const next = candidate.item_code || candidate.name || "";
      setProduct(next);
      setDisambiguate(null);
      void submitWith({ product: next });
    }
  };

  return (
    <section
      className="rounded-[14px] border border-border bg-bg p-5 shadow-[var(--w-shadow-card)] sm:p-6"
      data-testid="quote-create-form"
      aria-labelledby="new-quote-heading"
    >
      <div className="flex items-start justify-between gap-3 border-b border-border pb-4">
        <div className="space-y-1">
          <div className="flex items-center gap-2">
            <span className="inline-flex size-7 items-center justify-center rounded-lg bg-[var(--w-green-tint)] text-[var(--w-green)]">
              <Calculator className="size-4" aria-hidden />
            </span>
            <h2 id="new-quote-heading" className="text-[16px] font-semibold tracking-[-0.015em] text-fg">
              New draft quote
            </h2>
          </div>
          <p className="text-[13px] text-muted">
            Pulls the newest manufacturing bill of materials, component purchase history, customer invoice price, and exchange rate.
          </p>
        </div>
        {showCancel && onCancel && (
          <button
            type="button"
            onClick={onCancel}
            aria-label="Close new quote form"
            className="inline-flex size-8 items-center justify-center rounded-lg text-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
          >
            <X className="size-4" aria-hidden />
          </button>
        )}
      </div>

      <form onSubmit={handleSubmit} className="mt-5 space-y-4" noValidate>
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <label className="block space-y-1.5">
            <span className="text-[12.5px] font-medium text-fg">
              Customer <span className="text-late">*</span>
            </span>
            <input
              type="text"
              name="customer"
              maxLength={200}
              value={customer}
              onChange={(e) => setCustomer(e.target.value)}
              placeholder="Customer name or account code"
              autoComplete="off"
              className="h-9 w-full rounded-[9px] border border-border bg-surface px-3 text-[13.5px] text-fg outline-none transition-colors placeholder:text-muted focus:border-[var(--w-accent)]"
            />
          </label>

          <label className="block space-y-1.5">
            <span className="text-[12.5px] font-medium text-fg">
              Product or item code <span className="text-late">*</span>
            </span>
            <input
              type="text"
              name="product"
              maxLength={200}
              value={product}
              onChange={(e) => setProduct(e.target.value)}
              placeholder="Item code or product name"
              autoComplete="off"
              className="h-9 w-full rounded-[9px] border border-border bg-surface px-3 text-[13.5px] text-fg outline-none transition-colors placeholder:text-muted focus:border-[var(--w-accent)]"
            />
          </label>
        </div>

        <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
          <label className="block space-y-1.5 sm:col-span-2">
            <span className="text-[12.5px] font-medium text-fg">
              Quantity or tiers (selling units) <span className="text-late">*</span>
            </span>
            <input
              type="text"
              name="quantities"
              value={quantitiesText}
              onChange={(e) => setQuantitiesText(e.target.value)}
              placeholder="e.g. 100 or 100, 400, 1000"
              autoComplete="off"
              className="h-9 w-full rounded-[9px] border border-border bg-surface px-3 text-[13.5px] tabular-nums text-fg outline-none transition-colors placeholder:text-muted focus:border-[var(--w-accent)]"
            />
          </label>

          <label className="block space-y-1.5">
            <span className="text-[12.5px] font-medium text-fg">Currency</span>
            <select
              name="currency"
              value={currency}
              onChange={(e) => setCurrency(e.target.value as "" | QuoteCurrency)}
              className="h-9 w-full rounded-[9px] border border-border bg-surface px-2.5 text-[13.5px] text-fg outline-none transition-colors focus:border-[var(--w-accent)]"
            >
              <option value="">Customer default</option>
              <option value="CAD">CAD</option>
              <option value="USD">USD</option>
            </select>
          </label>
        </div>

        <label className="block space-y-1.5">
          <span className="text-[12.5px] font-medium text-fg">
            Packaging variant codes <span className="font-normal text-muted">(optional)</span>
          </span>
          <input
            type="text"
            name="options"
            value={optionsText}
            onChange={(e) => setOptionsText(e.target.value)}
            placeholder="Comma-separated item codes filled from the same bulk"
            autoComplete="off"
            className="h-9 w-full rounded-[9px] border border-border bg-surface px-3 text-[13.5px] text-fg outline-none transition-colors placeholder:text-muted focus:border-[var(--w-accent)]"
          />
        </label>

        <label className="block space-y-1.5">
          <span className="text-[12.5px] font-medium text-fg">
            Request notes <span className="font-normal text-muted">(optional)</span>
          </span>
          <textarea
            name="text"
            rows={2}
            maxLength={2000}
            value={notes}
            onChange={(e) => setNotes(e.target.value)}
            placeholder="Context from the customer email, freight assumptions, or special terms"
            className="w-full rounded-[9px] border border-border bg-surface px-3 py-2 text-[13.5px] text-fg outline-none transition-colors placeholder:text-muted focus:border-[var(--w-accent)]"
          />
        </label>

        {validationError && <ErrorNotice message={validationError} />}
        {serverError && <ErrorNotice message={serverError} />}

        {disambiguate && (
          <div
            className="rounded-[12px] border border-border bg-surface p-4 space-y-2.5"
            data-testid="quote-disambiguate"
            role="region"
            aria-label="Choose matching record"
          >
            <p className="text-[13px] font-medium text-fg">
              {disambiguate.candidates.length > 0
                ? `Select the exact ${disambiguate.which} to quote`
                : `No matching ${disambiguate.which} found`}
            </p>
            <p className="text-[12.5px] text-muted">{disambiguate.why}</p>
            {disambiguate.candidates.length > 0 ? (
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                {disambiguate.candidates.map((cand, idx) => {
                  const code = cand.customer_code || cand.item_code || cand.codes || "";
                  const label = cand.name || code || `Option ${idx + 1}`;
                  return (
                    <button
                      key={`${code}-${idx}`}
                      type="button"
                      disabled={submitting}
                      onClick={() => pickCandidate(cand)}
                      className="flex items-center justify-between gap-2 rounded-[9px] border border-border bg-bg px-3 py-2 text-left text-[13px] transition-colors hover:border-[var(--w-accent)] hover:bg-hover cursor-pointer"
                    >
                      <span className="min-w-0 truncate font-medium text-fg">{label}</span>
                      <span className="shrink-0 font-mono text-[12px] text-muted">
                        {code}
                        {cand.currency ? ` · ${cand.currency}` : ""}
                      </span>
                    </button>
                  );
                })}
              </div>
            ) : (
              <p className="text-[12.5px] text-muted">
                Check the spelling or enter an exact code, then try again.
              </p>
            )}
          </div>
        )}

        <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
          <Link
            href={`/ask?q=${encodeURIComponent("Draft a customer quote")}`}
            className="inline-flex items-center gap-1.5 text-[12.5px] font-medium text-muted transition-colors hover:text-fg"
          >
            <Sparkles className="size-3.5" aria-hidden />
            Draft in Ask instead
          </Link>

          <div className="flex items-center gap-2">
            {showCancel && onCancel && (
              <Button type="button" variant="outline" size="md" onClick={onCancel} disabled={submitting}>
                Cancel
              </Button>
            )}
            <Button type="submit" variant="primary" size="md" loading={submitting} data-testid="quote-create-submit">
              Create draft quote
            </Button>
          </div>
        </div>
      </form>
    </section>
  );
}
