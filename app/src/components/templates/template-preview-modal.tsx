"use client";

import { ArrowUpRight, Loader2, X } from "@/lib/icons";
import { useEffect, useRef, useState } from "react";
import { refusal, shareLabel, TemplateFilledView } from "@/components/templates";
import { deleteTemplate, fillTemplate } from "@/lib/api";
import type { TemplateFilled } from "@/lib/types";
import type { StudioTemplateItem } from "./studio-types";

export interface TemplatePreviewModalProps {
  item: StudioTemplateItem;
  onClose: () => void;
  onUseInAsk: (prompt: string) => void;
  onEdit?: (item: StudioTemplateItem) => void;
  onDeleted?: () => void;
}

/** Airy, full-size Preview & Fill modal for structured, learned, and personal templates/skills. */
export function TemplatePreviewModal({
  item,
  onClose,
  onUseInAsk,
  onEdit,
  onDeleted,
}: TemplatePreviewModalProps) {
  const [recordInput, setRecordInput] = useState("");
  const [filling, setFilling] = useState(false);
  const [filled, setFilled] = useState<TemplateFilled | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [deleting, setDeleting] = useState(false);

  const mountedRef = useRef(true);
  const fillBusyRef = useRef(false);
  const deleteBusyRef = useRef(false);
  const fillSeqRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      fillSeqRef.current += 1;
    };
  }, []);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [onClose]);

  const saved = item.rawTemplate;
  const isOwned = Boolean(saved?.mine);

  const handleFill = async () => {
    if (!saved || fillBusyRef.current || deleteBusyRef.current) return;
    fillBusyRef.current = true;
    const seq = ++fillSeqRef.current;
    setProblem(null);
    setFilling(true);
    try {
      const res = await fillTemplate(saved.id, recordInput.trim() || null);
      if (!mountedRef.current || seq !== fillSeqRef.current) return;
      setFilled(res);
    } catch (err) {
      if (mountedRef.current && seq === fillSeqRef.current) {
        setProblem(refusal(err));
      }
    } finally {
      fillBusyRef.current = false;
      if (mountedRef.current && seq === fillSeqRef.current) {
        setFilling(false);
      }
    }
  };

  const handleDelete = async () => {
    if (!saved || deleteBusyRef.current || fillBusyRef.current) return;
    deleteBusyRef.current = true;
    fillSeqRef.current += 1;
    setProblem(null);
    setDeleting(true);
    try {
      await deleteTemplate(saved.id);
      if (!mountedRef.current) return;
      setConfirmDelete(false);
      onDeleted?.();
      onClose();
    } catch (err) {
      if (mountedRef.current) setProblem(refusal(err));
    } finally {
      deleteBusyRef.current = false;
      if (mountedRef.current) setDeleting(false);
    }
  };

  const handleUseInAsk = () => {
    const target = recordInput.trim();
    const prompt = target
      ? item.askPrompt.endsWith(" ")
        ? `${item.askPrompt}${target}`
        : `${item.askPrompt} (${target})`
      : item.askPrompt.trim();
    onUseInAsk(prompt);
  };

  const currency = item.currencyPolicy as
    | { primary_quote_currency?: string; secondary_currency?: string; default_functional_currency?: string }
    | null
    | undefined;

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/45 p-4 sm:p-6"
      role="dialog"
      aria-modal="true"
      aria-labelledby="template-preview-title"
      data-testid="template-preview-modal"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="flex max-h-[88vh] w-full max-w-[780px] flex-col overflow-hidden rounded-lg border border-border bg-bg shadow-xl">
        {/* Header */}
        <div className="flex items-start justify-between gap-4 border-b border-border px-6 py-5">
          <div className="min-w-0 space-y-1">
            <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1 text-[12px] text-muted">
              <span className="font-mono text-fg">{item.formatLabel}</span>
              <span aria-hidden>·</span>
              <span>{item.sourceLabel}</span>
              <span aria-hidden>·</span>
              <span className="capitalize">{item.docTypeLabel}</span>
              {item.ownerNote && (
                <>
                  <span aria-hidden>·</span>
                  <span>{item.ownerNote}</span>
                </>
              )}
            </div>
            <h2
              id="template-preview-title"
              className="text-[18px] font-semibold tracking-[-0.02em] text-fg"
            >
              {item.title}
            </h2>
          </div>

          <button
            type="button"
            onClick={onClose}
            aria-label="Close preview"
            data-testid="template-preview-close"
            className="inline-flex size-8 shrink-0 cursor-pointer items-center justify-center rounded-md text-muted transition-colors hover:bg-hover hover:text-fg"
          >
            <X className="size-4" aria-hidden />
          </button>
        </div>

        {/* Scrollable Content */}
        <div className="flex-1 space-y-6 overflow-y-auto px-6 py-5">
          {item.description && (
            <p className="text-[13.5px] leading-[1.6] text-muted">{item.description}</p>
          )}

          {item.styleNotes && item.styleNotes !== item.description && (
            <div className="space-y-1">
              <h3 className="text-[12px] font-medium tracking-wide text-faint uppercase">
                Style &amp; playbook notes
              </h3>
              <p className="text-[13px] leading-5 text-fg">{item.styleNotes}</p>
            </div>
          )}

          {/* Structured Workbook Tabs / Sections */}
          {item.tabs && item.tabs.length > 0 && (
            <div className="space-y-2" data-testid="preview-tabs-section">
              <h3 className="text-[12px] font-medium tracking-wide text-faint uppercase">
                Structure ({item.tabs.length} {item.tabs.length === 1 ? "section" : "sections"})
              </h3>
              <div className="divide-y divide-border border-y border-border">
                {item.tabs.map((tab) => (
                  <div
                    key={tab.name}
                    className="grid grid-cols-1 gap-1 py-2.5 sm:grid-cols-[160px_minmax(0,1fr)] sm:gap-4"
                  >
                    <span className="text-[13px] font-medium text-fg">{tab.name}</span>
                    <span className="text-[13px] leading-5 text-muted">{tab.purpose}</span>
                  </div>
                ))}
              </div>
            </div>
          )}

          {/* Currency Policy */}
          {currency && (
            <div className="space-y-1">
              <h3 className="text-[12px] font-medium tracking-wide text-faint uppercase">
                Currency policy
              </h3>
              <p className="font-mono text-[12.5px] text-fg">
                Primary {currency.primary_quote_currency || "USD"} · Secondary{" "}
                {currency.secondary_currency || "CAD"} · Functional{" "}
                {currency.default_functional_currency || "CAD"}
              </p>
            </div>
          )}

          {/* Fields / Placeholders */}
          {item.fields.length > 0 && (
            <div className="space-y-2" data-testid="preview-fields-section">
              <h3 className="text-[12px] font-medium tracking-wide text-faint uppercase">
                Fields ({item.fields.length})
              </h3>
              <div className="flex flex-wrap gap-x-3 gap-y-1.5 font-mono text-[12px] text-fg">
                {item.fields.map((field) => (
                  <span
                    key={field}
                    className="rounded border border-border bg-surface px-2 py-0.5 text-muted"
                  >
                    {field}
                  </span>
                ))}
              </div>
            </div>
          )}

          {/* Full Template Body / Instructions */}
          {item.bodyPreview && (
            <div className="space-y-2" data-testid="preview-body-section">
              <h3 className="text-[12px] font-medium tracking-wide text-faint uppercase">
                {item.isSkill ? "Playbook instructions" : "Template content"}
              </h3>
              <pre className="whitespace-pre-wrap break-words rounded-md border border-border bg-surface px-4 py-3.5 font-mono text-[12.5px] leading-[1.6] text-fg">
                {item.bodyPreview}
              </pre>
            </div>
          )}

          {/* Standard Terms */}
          {item.standardTerms && item.standardTerms.length > 0 && (
            <div className="space-y-2">
              <h3 className="text-[12px] font-medium tracking-wide text-faint uppercase">
                Standard terms
              </h3>
              <ul className="space-y-1.5 text-[13px] leading-5 text-muted">
                {item.standardTerms.map((term, idx) => (
                  <li key={idx} className="flex gap-2">
                    <span className="font-mono text-[12px] text-faint">{idx + 1}.</span>
                    <span>{term}</span>
                  </li>
                ))}
              </ul>
            </div>
          )}

          {/* Sharing info for owned templates */}
          {saved?.mine && (saved.shared_with ?? []).length > 0 && (
            <div className="space-y-1">
              <h3 className="text-[12px] font-medium tracking-wide text-faint uppercase">
                Shared with
              </h3>
              <p className="text-[13px] text-muted">
                {(saved.shared_with ?? []).map(shareLabel).join(", ")}
              </p>
            </div>
          )}

          {/* Inline Fill Runner (for saved templates) or Target Record Input (for repo/learned) */}
          <div className="space-y-3 border-t border-border pt-5">
            <h3 className="text-[12px] font-medium tracking-wide text-faint uppercase">
              {saved ? "Fill from a record" : "Target customer or record"}
            </h3>
            <div className="flex flex-wrap items-center gap-2">
              <input
                type="text"
                value={recordInput}
                onChange={(e) => setRecordInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && saved) {
                    e.preventDefault();
                    void handleFill();
                  }
                }}
                placeholder={
                  saved
                    ? "Optional record, e.g. SO 5512 or PO 1234"
                    : "Customer, item, or order reference for Ask"
                }
                aria-label="Record reference"
                data-testid="preview-record-input"
                className="h-9 min-w-[240px] flex-1 rounded-md border border-border bg-bg px-3 text-[13px] text-fg placeholder:text-faint focus:border-fg focus:outline-none"
              />
              {saved && (
                <button
                  type="button"
                  disabled={filling || deleting}
                  onClick={() => void handleFill()}
                  data-testid="preview-fill-btn"
                  className="inline-flex h-9 cursor-pointer items-center gap-1.5 rounded-md border border-border bg-bg px-3.5 text-[13px] font-medium text-fg transition-colors hover:border-border-strong hover:bg-hover disabled:opacity-50"
                >
                  {filling && <Loader2 className="size-3.5 animate-spin" aria-hidden />}
                  <span>{filling ? "Filling..." : "Fill template"}</span>
                </button>
              )}
            </div>
            {problem && (
              <p
                role="alert"
                data-testid="preview-problem"
                className="rounded-md border border-late/30 bg-late-soft px-3 py-2 text-[12.5px] text-late"
              >
                {problem}
              </p>
            )}
            {filled && <TemplateFilledView filled={filled} />}
          </div>
        </div>

        {/* Footer */}
        <div className="flex flex-wrap items-center justify-between gap-3 border-t border-border bg-surface/50 px-6 py-3.5">
          <div className="flex flex-wrap items-center gap-2">
            {isOwned && !confirmDelete && (
              <>
                {onEdit && (
                  <button
                    type="button"
                    onClick={() => {
                      onClose();
                      onEdit(item);
                    }}
                    data-testid="preview-edit-btn"
                    className="inline-flex h-8 cursor-pointer items-center rounded-md border border-border bg-bg px-3 text-[12.5px] font-medium text-fg transition-colors hover:border-border-strong hover:bg-hover"
                  >
                    Edit
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => setConfirmDelete(true)}
                  data-testid="preview-delete-btn"
                  className="inline-flex h-8 cursor-pointer items-center rounded-md px-2.5 text-[12.5px] text-muted transition-colors hover:text-late"
                >
                  Delete
                </button>
              </>
            )}
            {isOwned && confirmDelete && (
              <>
                <button
                  type="button"
                  disabled={deleting || filling}
                  onClick={() => void handleDelete()}
                  data-testid="preview-delete-confirm"
                  className="inline-flex h-8 cursor-pointer items-center rounded-md border border-late/40 bg-late-soft px-3 text-[12.5px] font-medium text-late transition-colors hover:bg-late/20 disabled:opacity-50"
                >
                  {deleting ? "Deleting..." : "Confirm delete"}
                </button>
                <button
                  type="button"
                  disabled={deleting || filling}
                  onClick={() => setConfirmDelete(false)}
                  className="inline-flex h-8 cursor-pointer items-center px-2.5 text-[12.5px] text-muted hover:text-fg"
                >
                  Cancel
                </button>
              </>
            )}
          </div>

          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={onClose}
              className="inline-flex h-8 cursor-pointer items-center rounded-md px-3 text-[12.5px] text-muted transition-colors hover:bg-hover hover:text-fg"
            >
              Close
            </button>
            <button
              type="button"
              onClick={handleUseInAsk}
              data-testid="preview-use-in-ask"
              className="inline-flex h-8 cursor-pointer items-center gap-1.5 rounded-md bg-fg px-3.5 text-[12.5px] font-medium text-bg transition-opacity hover:opacity-90"
            >
              <span>Use in Ask</span>
              <ArrowUpRight className="size-3.5" aria-hidden />
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
