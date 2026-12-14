"use client";

import { useEffect, useRef, useState } from "react";
import {
  Building2,
  Check,
  CheckCircle2,
  Copy,
  Download,
  FileText,
  Mail,
  Send,
} from "@/lib/icons";
import { PreparedChange } from "@/components/prepared-change";
import { Button } from "@/components/ui/button";
import { ErrorNotice } from "@/components/ui/notice";
import { formatDate, safeHref } from "@/lib/format";
import { finishQuote, quoteErrorText } from "./quotes-api";
import {
  formatQuoteMoney,
  formatSageCopyText,
  type QuoteDraft,
  type QuoteFinishOutput,
  type QuoteFinishResponse,
} from "./quotes-types";
import { useLater } from "@/lib/use-later";

export function QuoteFinishPanel({
  draft,
  liveFinish,
  hasUnpricedTier,
  onFinished,
}: {
  draft: QuoteDraft;
  liveFinish: QuoteFinishResponse | null;
  hasUnpricedTier: boolean;
  onFinished: (res: QuoteFinishResponse) => void;
}) {
  const later = useLater();
  const [toInput, setToInput] = useState(draft.customer?.email ?? "");
  const [bcCustomer, setBcCustomer] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const submittingRef = useRef(false);
  const mountedRef = useRef(true);
  const [error, setError] = useState<string | null>(null);
  const [copiedSage, setCopiedSage] = useState(false);
  const [copiedDoc, setCopiedDoc] = useState(false);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const output: QuoteFinishOutput | null = liveFinish ?? draft.finish ?? null;
  const isFinished = draft.status === "finished" || output !== null;

  const handleFinish = async (e: React.FormEvent) => {
    e.preventDefault();
    if (submittingRef.current || submitting || hasUnpricedTier) return;
    setError(null);
    const recipients = toInput
      .split(/[\s,;]+/)
      .map((s) => s.trim())
      .filter(Boolean);
    submittingRef.current = true;
    setSubmitting(true);
    try {
      const res = await finishQuote(draft.id, {
        to: recipients,
        bc_customer: bcCustomer.trim(),
      });
      onFinished(res);
    } catch (err) {
      if (mountedRef.current) setError(quoteErrorText(err));
    } finally {
      submittingRef.current = false;
      if (mountedRef.current) setSubmitting(false);
    }
  };

  const copyText = async (text: string, which: "sage" | "doc") => {
    try {
      await navigator.clipboard?.writeText(text);
      if (which === "sage") {
        setCopiedSage(true);
        later(() => setCopiedSage(false), 2000);
      } else {
        setCopiedDoc(true);
        later(() => setCopiedDoc(false), 2000);
      }
    } catch {
      // ignore clipboard errors in restricted environments
    }
  };

  return (
    <section
      className="rounded-[14px] border border-border bg-bg p-5 shadow-[var(--w-shadow-card)] space-y-4"
      data-testid="quote-finish-panel"
      aria-labelledby="quote-finish-heading"
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <h3 id="quote-finish-heading" className="text-[14.5px] font-semibold text-fg">
            {isFinished ? "Finished quote package" : "Finish quote"}
          </h3>
          {!isFinished && (
            <p className="mt-1 text-[12.5px] text-muted" data-testid="quote-finish-reassurance">
              Finishing designs the customer&apos;s quotation from this draft and its PDF (about a minute), and prepares the email and Business Central quote cards; nothing is sent or written to Business Central until you confirm.
            </p>
          )}
        </div>
        {output && (
          <span className="inline-flex items-center gap-1.5 rounded-[7px] bg-[var(--w-green-tint)] px-2.5 py-0.5 text-[12px] font-medium text-[var(--w-green)]">
            <CheckCircle2 className="size-3.5" aria-hidden />
            {output.quote_number} · Valid until {formatDate(output.valid_until)}
          </span>
        )}
      </div>

      {!isFinished && (
        <form onSubmit={handleFinish} className="space-y-3" data-testid="quote-finish-form">
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <label className="block space-y-1">
              <span className="text-[12px] font-medium text-fg">
                Recipient emails <span className="font-normal text-muted">(optional)</span>
              </span>
              <input
                type="text"
                name="to"
                value={toInput}
                onChange={(e) => setToInput(e.target.value)}
                placeholder="buyer@customer.example, sales@customer.example"
                className="h-9 w-full rounded-[9px] border border-border bg-surface px-3 text-[13px] text-fg outline-none focus:border-[var(--w-accent)]"
              />
            </label>
            <label className="block space-y-1">
              <span className="text-[12px] font-medium text-fg">
                Business Central customer # <span className="font-normal text-muted">(optional)</span>
              </span>
              <input
                type="text"
                name="bc_customer"
                maxLength={40}
                value={bcCustomer}
                onChange={(e) => setBcCustomer(e.target.value)}
                placeholder="Only needed if BC holds multiple matches"
                className="h-9 w-full rounded-[9px] border border-border bg-surface px-3 text-[13px] text-fg outline-none focus:border-[var(--w-accent)]"
              />
            </label>
          </div>

          {hasUnpricedTier && (
            <ErrorNotice
              tone="notice"
              message="At least one tier has an unknown cost and cannot be quoted yet. Reprice the missing component or set a price before finishing."
            />
          )}

          {error && <ErrorNotice message={error} />}

          <div className="flex justify-end">
            <Button
              type="submit"
              variant="primary"
              size="md"
              loading={submitting}
              disabled={hasUnpricedTier}
              data-testid="quote-finish-submit"
            >
              <Send className="size-3.5" aria-hidden />
              Finish quote
            </Button>
          </div>
        </form>
      )}

      {output && (
        <div className="space-y-4" data-testid="quote-finish-output">
          {output.record && (
            <p className="rounded-[10px] border border-border bg-surface px-3.5 py-2.5 text-[12.5px] leading-5 text-muted">
              {output.record}
            </p>
          )}

          {/* 1. Customer PDF Document */}
          <div
            className="rounded-[12px] border border-border bg-surface/60 p-4 space-y-2.5"
            data-testid="quote-finish-document"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <FileText className="size-4 text-muted" aria-hidden />
                <span className="text-[13.5px] font-semibold text-fg">Customer PDF document</span>
              </div>
              {(() => {
                const href = output.document.made ? safeHref(output.document.download_url) : null;
                if (href) {
                  return (
                    <a
                      href={href}
                      download={output.document.name || undefined}
                      target="_blank"
                      rel="noopener noreferrer"
                      data-testid="quote-pdf-download"
                      className="inline-flex h-8 items-center gap-1.5 rounded-md bg-accent px-3 text-[12.5px] font-medium text-accent-fg transition-opacity hover:opacity-90"
                    >
                      <Download className="size-3.5" aria-hidden />
                      Download PDF
                    </a>
                  );
                }
                return null;
              })()}
            </div>

            {output.document.made && safeHref(output.document.download_url) ? (
              <p className="text-[12.5px] text-muted">
                {output.document.name || `${output.quote_number}.pdf`}
                {output.document.size
                  ? ` · ${Math.max(1, Math.round(output.document.size / 1024))} KB`
                  : ""}
                {safeHref(output.document.page_url) && (
                  <>
                    {" · "}
                    <a
                      href={safeHref(output.document.page_url) ?? undefined}
                      target="_blank"
                      rel="noopener noreferrer"
                      data-testid="quote-page-open"
                      className="font-medium text-accent hover:underline"
                    >
                      Open the quotation page
                    </a>
                  </>
                )}
              </p>
            ) : (
              <div className="space-y-2">
                <p className="text-[12.5px] text-muted">
                  {output.document.why || "The PDF download link is not available for this quote."}
                </p>
                {output.document.content && (
                  <div className="space-y-1.5">
                    <div className="flex justify-end">
                      <Button
                        type="button"
                        variant="outline"
                        size="xs"
                        onClick={() => void copyText(output.document.content || "", "doc")}
                      >
                        {copiedDoc ? <Check className="size-3" aria-hidden /> : <Copy className="size-3" aria-hidden />}
                        {copiedDoc ? "Copied text" : "Copy quote text"}
                      </Button>
                    </div>
                    <pre className="max-h-56 overflow-auto rounded-[9px] border border-border bg-bg p-3 font-mono text-[11.5px] leading-5 whitespace-pre-wrap text-fg">
                      {output.document.content}
                    </pre>
                  </div>
                )}
              </div>
            )}
          </div>

          {/* 2. Prepared Email + 3. Prepared BC Quote */}
          <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
            <div
              className="rounded-[12px] border border-border bg-surface/60 p-4 space-y-2.5"
              data-testid="quote-finish-email"
            >
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <Mail className="size-4 text-muted" aria-hidden />
                  <span className="text-[13.5px] font-semibold text-fg">Customer email</span>
                </div>
                <span
                  className={
                    output.email.prepared
                      ? "rounded-[7px] bg-[var(--w-green-tint)] px-2 py-0.5 text-[11.5px] font-medium text-[var(--w-green)]"
                      : "rounded-[7px] bg-[var(--w-amber-tint)] px-2 py-0.5 text-[11.5px] font-medium text-[var(--w-amber)]"
                  }
                >
                  {output.email.prepared ? "Prepared for confirm" : "Not prepared"}
                </span>
              </div>

              {output.email.draft && (
                <div className="rounded-[9px] border border-border bg-bg px-3 py-2 text-[12.5px] space-y-1">
                  <p className="text-muted">
                    <span className="font-medium text-fg">To:</span>{" "}
                    {output.email.draft.to.length > 0 ? output.email.draft.to.join(", ") : "(none)"}
                  </p>
                  <p className="text-muted">
                    <span className="font-medium text-fg">Subject:</span> {output.email.draft.subject}
                  </p>
                  <details className="pt-1">
                    <summary className="cursor-pointer text-[12px] font-medium text-accent hover:underline">
                      Preview email body
                    </summary>
                    <p className="mt-1.5 whitespace-pre-wrap border-l-2 border-border pl-2.5 text-[12px] leading-5 text-fg">
                      {output.email.draft.body}
                    </p>
                  </details>
                </div>
              )}

              {output.email.prepared && output.email.prepared_id ? (
                <div className="space-y-2">
                  {output.email.confirm && (
                    <p className="text-[12px] text-muted">{output.email.confirm}</p>
                  )}
                  <ul className="list-none p-0">
                    <PreparedChange id={output.email.prepared_id} />
                  </ul>
                </div>
              ) : (
                <p className="text-[12.5px] text-muted">
                  {output.email.why || "No email draft was prepared."}
                </p>
              )}
            </div>

            <div
              className="rounded-[12px] border border-border bg-surface/60 p-4 space-y-2.5"
              data-testid="quote-finish-bc"
            >
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <Building2 className="size-4 text-muted" aria-hidden />
                  <span className="text-[13.5px] font-semibold text-fg">Business Central quote</span>
                </div>
                <span
                  className={
                    output.bc.prepared
                      ? "rounded-[7px] bg-[var(--w-green-tint)] px-2 py-0.5 text-[11.5px] font-medium text-[var(--w-green)]"
                      : "rounded-[7px] bg-[var(--w-amber-tint)] px-2 py-0.5 text-[11.5px] font-medium text-[var(--w-amber)]"
                  }
                >
                  {output.bc.prepared ? "Prepared for confirm" : "Not prepared"}
                </span>
              </div>

              {output.bc.prepared && output.bc.prepared_id ? (
                <div className="space-y-2">
                  {output.bc.confirm && (
                    <p className="text-[12px] text-muted">{output.bc.confirm}</p>
                  )}
                  <ul className="list-none p-0">
                    <PreparedChange id={output.bc.prepared_id} />
                  </ul>
                </div>
              ) : (
                <p className="text-[12.5px] text-muted">
                  {output.bc.why || "No Business Central sales quote was prepared."}
                </p>
              )}
            </div>
          </div>

          {/* 4. Copyable Sage Lines Block */}
          <div
            className="rounded-[12px] border border-border bg-surface/60 p-4 space-y-3"
            data-testid="quote-finish-sage"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h4 className="text-[13.5px] font-semibold text-fg">
                  Sage O/E quote lines
                </h4>
                <p className="text-[12px] text-muted">
                  Customer {output.sage.customer_number || "—"} · Ref {output.sage.reference} · Expires{" "}
                  {output.sage.expiration_date} · {output.sage.currency}
                </p>
              </div>
              <Button
                type="button"
                variant="outline"
                size="sm"
                data-testid="quote-copy-sage"
                onClick={() => void copyText(formatSageCopyText(output.sage), "sage")}
              >
                {copiedSage ? <Check className="size-3.5" aria-hidden /> : <Copy className="size-3.5" aria-hidden />}
                {copiedSage ? "Copied Sage lines" : "Copy Sage lines"}
              </Button>
            </div>

            <div className="overflow-x-auto rounded-[9px] border border-border bg-bg">
              <table className="w-full text-left text-[12.5px] tabular-nums">
                <thead>
                  <tr className="border-b border-border bg-surface/60 text-muted">
                    <th className="px-3 py-2 font-medium">Item #</th>
                    <th className="px-3 py-2 font-medium text-right">Quantity</th>
                    <th className="px-3 py-2 font-medium">Unit</th>
                    <th className="px-3 py-2 font-medium text-right">Unit price</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-border">
                  {output.sage.lines.map((ln, idx) => (
                    <tr key={`${ln.item_number ?? "line"}-${ln.quantity}-${idx}`}>
                      <td className="px-3 py-2 font-mono text-fg">{ln.item_number || "—"}</td>
                      <td className="px-3 py-2 text-right text-fg">{ln.quantity}</td>
                      <td className="px-3 py-2 text-muted">{ln.unit || "—"}</td>
                      <td className="px-3 py-2 text-right font-medium text-fg">
                        {formatQuoteMoney(ln.unit_price, output.sage.currency)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            {output.sage.note && (
              <p className="text-[12px] leading-5 text-muted">{output.sage.note}</p>
            )}
          </div>
        </div>
      )}
    </section>
  );
}
