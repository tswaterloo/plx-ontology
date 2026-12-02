"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowUpRight,
  Bot,
  Check,
  CheckCircle2,
  ChevronRight,
  Clock,
  Copy,
  FileText,
  Mail,
  RefreshCw,
  Search,
  Sparkles,
  Truck,
  X,
} from "lucide-react";
import { LoadProblem } from "@/components/ui/notice";
import { prepareEmailDraft, readPath, requestAssistJob } from "@/lib/api";
import { askPortHref, portToAsk } from "@/lib/ask-port";
import { plainError } from "@/lib/errors";
import { formatDate } from "@/lib/format";

export type PipelineStageKey =
  | "created"
  | "sent"
  | "eta_confirmed"
  | "shipped_bol"
  | "pod_received"
  | "receipt_posted";

export type PipelineExceptionKey =
  | "missing_eta"
  | "overdue_eta"
  | "shipped_no_pod"
  | "pod_missing_erp_receipt"
  | "receipt_missing_invoice";

export interface PurchasingEvidenceCitation {
  kind: string;
  handle: string;
  label: string;
  date?: string | null;
  snippet?: string | null;
  system?: string | null;
  open_url: string;
}

export interface PurchasingActionDraft {
  action_kind: string;
  recommended_step: string;
  requires_confirmation: boolean;
  editable_fields: Record<string, unknown>;
  missing_fields: string[];
  template_id?: string | null;
}

export interface PurchasingPipelineException {
  exception_kind: string;
  severity: string;
  why: string;
  recommended_next_step: string;
  citations: PurchasingEvidenceCitation[];
  draft: PurchasingActionDraft;
}

export interface PurchasingPipelineItem {
  po_number: string;
  supplier_po_number?: string | null;
  po_handle: string;
  open_url: string;
  supplier: string;
  supplier_handle?: string | null;
  status: string;
  stage: PipelineStageKey | string;
  stage_index: number;
  stage_timestamps: Record<string, string | null>;
  order_date?: string | null;
  requested_date?: string | null;
  eta_date?: string | null;
  eta_source?: string | null;
  days_overdue?: number | null;
  carrier?: string | null;
  tracking_number?: string | null;
  bol_number?: string | null;
  pod_status: "received" | "missing" | "pending";
  receipt_status: "posted" | "short" | "missing" | "pending";
  receipt_numbers: string[];
  invoice_numbers: string[];
  ordered_qty?: string | null;
  received_qty?: string | null;
  receipt_gap_qty?: string | null;
  exceptions: string[];
  exception_details?: PurchasingPipelineException[];
  why?: string | null;
  citations: PurchasingEvidenceCitation[];
  recommended_next_step?: string | null;
  draft_followup?: PurchasingActionDraft | null;
}

export interface PurchasingPipelineSummary {
  as_of: string;
  total_evaluated: number;
  stages: Record<string, number>;
  exceptions: Record<string, number>;
}

export interface PurchasingPipelineResponse {
  summary: PurchasingPipelineSummary;
  items: PurchasingPipelineItem[];
  total: number;
  limit: number;
  offset: number;
  has_more: boolean;
}

export const PIPELINE_STAGES: ReadonlyArray<{
  key: PipelineStageKey;
  label: string;
  shortLabel: string;
}> = [
  { key: "created", label: "Created", shortLabel: "Created" },
  { key: "sent", label: "Sent", shortLabel: "Sent" },
  { key: "eta_confirmed", label: "ETA Confirmed", shortLabel: "ETA" },
  { key: "shipped_bol", label: "Shipped/BOL", shortLabel: "BOL" },
  { key: "pod_received", label: "POD Received", shortLabel: "POD" },
  { key: "receipt_posted", label: "Receipt Posted", shortLabel: "Receipt" },
];

export const PIPELINE_EXCEPTIONS: ReadonlyArray<{
  key: PipelineExceptionKey;
  label: string;
  tone: "late" | "risk";
}> = [
  { key: "missing_eta", label: "Missing ETA", tone: "risk" },
  { key: "overdue_eta", label: "Overdue ETA", tone: "late" },
  { key: "shipped_no_pod", label: "Shipped - No POD", tone: "late" },
  { key: "pod_missing_erp_receipt", label: "POD - Missing ERP Receipt", tone: "late" },
  { key: "receipt_missing_invoice", label: "Receipt - Missing Invoice", tone: "risk" },
];

const STAGE_LABELS: Record<string, string> = Object.fromEntries(
  PIPELINE_STAGES.map((s) => [s.key, s.label]),
);

const EXCEPTION_LABELS: Record<string, string> = Object.fromEntries(
  PIPELINE_EXCEPTIONS.map((e) => [e.key, e.label]),
);

const STEP_LABELS: Record<string, string> = {
  follow_up_supplier_for_eta: "Follow up for ETA",
  request_pod: "Request signed POD",
  post_erp_receipt: "Post ERP receipt",
  match_supplier_invoice: "Match supplier invoice",
};

function stageBadgeClass(stage: string): string {
  switch (stage) {
    case "receipt_posted":
      return "border-ok/30 bg-ok-soft text-ok";
    case "pod_received":
      return "border-accent/30 bg-accent-soft text-accent";
    case "shipped_bol":
    case "eta_confirmed":
      return "border-border-strong bg-surface-2 text-fg";
    default:
      return "border-risk/30 bg-risk-soft text-risk";
  }
}

function indicatorClass(state: "received" | "posted" | "missing" | "short" | "pending"): string {
  switch (state) {
    case "received":
    case "posted":
      return "border-ok/30 bg-ok-soft text-ok";
    case "missing":
    case "short":
      return "border-late/30 bg-late-soft text-late";
    default:
      return "border-border bg-bg text-muted";
  }
}

function formatPoDisplay(poNumber: string): string {
  const cleaned = poNumber.trim().replace(/^(?:PO[\s#-]*)+/i, "");
  return cleaned ? `PO ${cleaned}` : poNumber.trim();
}

function cleanCitationLabel(kind: string, label: string): string {
  let out = label.trim();
  if (kind === "purchase_order") {
    out = out.replace(/^(?:PO[\s#-]*)+/i, "PO ");
  }
  return out;
}

function dedupeCitations(citations: PurchasingEvidenceCitation[]): PurchasingEvidenceCitation[] {
  const seen = new Set<string>();
  const out: PurchasingEvidenceCitation[] = [];
  for (const c of citations) {
    const cleaned = cleanCitationLabel(c.kind, c.label);
    const key = `${c.kind}::${cleaned.toLowerCase()}`;
    if (seen.has(key)) continue;
    seen.add(key);
    out.push({ ...c, label: cleaned });
  }
  return out;
}

function citationKindLabel(kind: string): string {
  switch (kind) {
    case "purchase_order":
      return "PO";
    case "email":
      return "Email";
    case "attachment":
      return "File";
    case "receipt":
      return "Receipt";
    case "supplier_invoice":
      return "Invoice";
    default:
      return kind;
  }
}

function buildPipelineUrl(params: {
  stage: string | null;
  exception: string | null;
  supplier: string;
  limit: number;
  offset: number;
  refresh?: boolean;
}): string {
  const qs = new URLSearchParams();
  if (params.stage) qs.set("stage", params.stage);
  if (params.exception) qs.set("exception", params.exception);
  const sup = params.supplier.trim();
  if (sup) qs.set("supplier", sup);
  qs.set("limit", String(params.limit));
  qs.set("offset", String(params.offset));
  if (params.refresh) qs.set("refresh", "1");
  return `/api/po/pipeline?${qs.toString()}`;
}

function defaultDraftText(item: PurchasingPipelineItem): {
  to: string;
  subject: string;
  body: string;
} {
  const fields = item.draft_followup?.editable_fields ?? {};
  const to = typeof fields.to === "string"
    ? fields.to
    : typeof fields.supplier_ap_contact === "string"
      ? fields.supplier_ap_contact
      : "";
  const poLabel = formatPoDisplay(item.po_number);
  const subject = typeof fields.subject === "string"
    ? fields.subject
    : item.draft_followup?.action_kind === "erp_entry_sheet"
      ? `ERP Receipt Posting Needed - ${poLabel} (${item.supplier})`
      : item.draft_followup?.action_kind === "ap_match_sheet"
        ? `Supplier Invoice Match Needed - ${poLabel} (${item.supplier})`
        : `Follow-up on ${poLabel} (${item.supplier})`;
  if (typeof fields.body === "string" && fields.body.trim()) {
    return { to, subject, body: fields.body };
  }
  const lines = [
    `${poLabel} - ${item.supplier}`,
    `Stage: ${STAGE_LABELS[item.stage] ?? item.stage}`,
    item.why ? `Issue: ${item.why}` : "",
    item.recommended_next_step
      ? `Next step: ${STEP_LABELS[item.recommended_next_step] ?? item.recommended_next_step}`
      : "",
    item.draft_followup?.action_kind && item.draft_followup.action_kind !== "email_draft"
      ? `Draft fields: ${JSON.stringify(fields, null, 2)}`
      : "",
  ].filter(Boolean);
  return { to, subject, body: lines.join("\n") };
}

function buildPurchasingLeasePrompt(
  item: PurchasingPipelineItem,
  edited: { to: string; subject: string; body: string },
): string {
  const stepLabel = item.recommended_next_step
    ? STEP_LABELS[item.recommended_next_step] ?? item.recommended_next_step
    : "purchasing follow-up";
  const excList = item.exceptions.map((e) => EXCEPTION_LABELS[e] ?? e).join(", ");
  const logistics = [
    item.carrier ? `Carrier: ${item.carrier}` : "",
    item.tracking_number ? `Tracking: ${item.tracking_number}` : "",
    item.bol_number ? `BOL: ${item.bol_number}` : "",
    item.eta_date ? `ETA: ${item.eta_date}` : "ETA: unconfirmed",
  ]
    .filter(Boolean)
    .join(" | ");
  const recipient = edited.to.trim();
  const poLabel = formatPoDisplay(item.po_number);
  return [
    `Purchasing agent task (${stepLabel}) for ${poLabel} (${item.supplier}, handle ${item.po_handle}).`,
    `Current stage: ${STAGE_LABELS[item.stage] ?? item.stage}.`,
    excList ? `Flagged exceptions: ${excList}.` : "",
    item.why ? `Why flagged: ${item.why}` : "",
    logistics ? `Logistics: ${logistics}.` : "",
    recipient && !recipient.startsWith("[TBD") ? `Contact: ${recipient}.` : "",
    edited.subject.trim() ? `Subject: ${edited.subject.trim()}` : "",
    edited.body.trim() ? `Operator draft:\n${edited.body.trim().slice(0, 900)}` : "",
    "Verify the latest emails, BOL/POD attachments, ERP receipts, and invoices, and prepare the follow-up work for human approval. Never send email or post ERP entries without confirmation.",
  ]
    .filter(Boolean)
    .join("\n");
}

function StageProgressStepper({ item }: { item: PurchasingPipelineItem }) {
  const excSet = useMemo(() => new Set(item.exceptions), [item.exceptions]);

  return (
    <div
      className="rounded-lg border border-border bg-surface p-2.5 space-y-2"
      aria-label={`Stage progress for PO ${item.po_number}`}
      data-testid={`po-stage-stepper-${item.po_number}`}
    >
      <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]">
        <span className="font-semibold uppercase tracking-wide text-muted">
          6-Stage Lifecycle Progress
        </span>
        <span className="font-mono text-muted">
          Stage {Math.min(item.stage_index + 1, PIPELINE_STAGES.length)}/{PIPELINE_STAGES.length}
        </span>
      </div>
      <ol className="grid grid-cols-2 gap-1.5 sm:grid-cols-3 lg:grid-cols-6">
        {PIPELINE_STAGES.map((stage, idx) => {
          const ts = item.stage_timestamps?.[stage.key] ?? null;
          const isOverdueEta = stage.key === "eta_confirmed" && excSet.has("overdue_eta");
          const isMissingGap =
            (stage.key === "eta_confirmed" && excSet.has("missing_eta")) ||
            (stage.key === "pod_received" &&
              (excSet.has("shipped_no_pod") || item.pod_status === "missing")) ||
            (stage.key === "receipt_posted" &&
              (excSet.has("pod_missing_erp_receipt") ||
                item.receipt_status === "missing" ||
                item.receipt_status === "short")) ||
            (!ts && idx < item.stage_index && idx > 0);
          const reached = idx <= item.stage_index && !isMissingGap;

          const cardTone = isMissingGap || isOverdueEta
            ? "border-late/35 bg-late-soft/60 text-fg"
            : reached
              ? "border-ok/30 bg-ok-soft/60 text-fg"
              : "border-border bg-bg text-muted";

          const statusText = ts
            ? formatDate(ts, { short: true }) || ts
            : isMissingGap
              ? stage.key === "receipt_posted" && item.receipt_status === "short"
                ? "Short receipt"
                : "Missing"
              : reached
                ? "Recorded"
                : "Pending";

          return (
            <li
              key={stage.key}
              data-testid={`po-step-${item.po_number}-${stage.key}`}
              className={`rounded-md border px-2 py-1.5 text-[11px] ${cardTone}`}
            >
              <div className="flex items-center justify-between gap-1 font-medium">
                <span className="truncate">
                  {idx + 1}. {stage.shortLabel}
                </span>
                {isMissingGap || isOverdueEta ? (
                  <AlertTriangle className="size-3 shrink-0 text-late" aria-hidden="true" />
                ) : reached ? (
                  <CheckCircle2 className="size-3 shrink-0 text-ok" aria-hidden="true" />
                ) : (
                  <Clock className="size-3 shrink-0 text-muted" aria-hidden="true" />
                )}
              </div>
              <div
                className={`mt-0.5 truncate font-mono text-[10px] ${
                  isMissingGap || isOverdueEta
                    ? "font-semibold text-late"
                    : reached
                      ? "text-ok"
                      : "text-muted"
                }`}
              >
                {statusText}
                {isOverdueEta && ts ? " (overdue)" : ""}
              </div>
            </li>
          );
        })}
      </ol>
    </div>
  );
}

function DraftPanel({
  item,
  onClose,
  onRefineInAsk,
}: {
  item: PurchasingPipelineItem;
  onClose: () => void;
  onRefineInAsk: (edited: { to: string; subject: string; body: string }) => void;
}) {
  const initial = useMemo(() => defaultDraftText(item), [item]);
  const [to, setTo] = useState(initial.to);
  const [subject, setSubject] = useState(initial.subject);
  const [body, setBody] = useState(initial.body);
  const [copied, setCopied] = useState(false);

  const [savingDraft, setSavingDraft] = useState(false);
  const [savedDraftId, setSavedDraftId] = useState<string | null>(null);
  const [draftError, setDraftError] = useState<string | null>(null);

  const [leasingAgent, setLeasingAgent] = useState(false);
  const [leasedJobId, setLeasedJobId] = useState<string | null>(null);
  const [leaseError, setLeaseError] = useState<string | null>(null);

  const actionKind = item.draft_followup?.action_kind ?? "email_draft";
  const missing = item.draft_followup?.missing_fields ?? [];

  const handleCopy = async () => {
    const headerLines = [
      to.trim() ? `To: ${to.trim()}` : "",
      subject.trim() ? `Subject: ${subject.trim()}` : "",
    ].filter(Boolean);
    const text = headerLines.length > 0 ? `${headerLines.join("\n")}\n\n${body}` : body;
    try {
      await navigator.clipboard?.writeText(text);
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch {
      // clipboard unavailable in restricted environments
    }
  };

  const handleSaveAssistDraft = async () => {
    if (savingDraft) return;
    setSavingDraft(true);
    setDraftError(null);
    try {
      const cleanedTo = to.trim() && !to.trim().startsWith("[TBD") ? to.trim() : null;
      const prepared = await prepareEmailDraft({
        title: subject.trim() || `Follow-up on PO ${item.po_number}`,
        to: cleanedTo,
        summary: body,
        citations: item.citations.slice(0, 6).map((c) => ({
          kind: c.kind,
          handle: c.handle,
          label: c.label,
          date: c.date ?? undefined,
        })),
        attach_file: false,
      });
      setSavedDraftId(prepared.card_id || "saved");
    } catch (err) {
      setDraftError(plainError(err));
    } finally {
      setSavingDraft(false);
    }
  };

  const handleLeaseToAgent = async () => {
    if (leasingAgent) return;
    setLeasingAgent(true);
    setLeaseError(null);
    try {
      const prompt = buildPurchasingLeasePrompt(item, { to, subject, body });
      const job = await requestAssistJob(prompt);
      setLeasedJobId(job.job_id);
    } catch (err) {
      setLeaseError(plainError(err));
    } finally {
      setLeasingAgent(false);
    }
  };

  return (
    <div
      className="mt-3 rounded-lg border border-border-strong bg-bg p-3.5 space-y-3"
      data-testid={`po-draft-panel-${item.po_number}`}
    >
      <StageProgressStepper item={item} />

      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2 text-[12px] font-medium text-fg">
          <Mail className="size-3.5 text-accent" aria-hidden="true" />
          <span>
            {actionKind === "erp_entry_sheet"
              ? "Draft ERP Receipt Entry"
              : actionKind === "ap_match_sheet"
                ? "Draft AP Invoice Match"
                : "Draft Supplier Follow-Up"}
          </span>
          <span className="rounded-md border border-risk/30 bg-risk-soft px-1.5 py-0.5 text-[11px] text-risk">
            Draft only - requires confirmation
          </span>
        </div>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close draft"
          className="rounded-md p-1 text-muted hover:bg-hover hover:text-fg"
        >
          <X className="size-3.5" />
        </button>
      </div>

      {missing.length > 0 && (
        <p className="text-[12px] text-risk">
          Missing fields to confirm: {missing.join(", ")}
        </p>
      )}

      <div className="grid gap-2 sm:grid-cols-2">
        <label className="space-y-1 text-[11px] font-medium text-muted">
          <span>To</span>
          <input
            type="text"
            value={to}
            onChange={(e) => setTo(e.target.value)}
            placeholder="supplier@example.com"
            className="w-full rounded-md border border-border bg-surface px-2.5 py-1.5 text-[12px] text-fg focus:border-accent focus:outline-none"
          />
        </label>
        <label className="space-y-1 text-[11px] font-medium text-muted">
          <span>Subject</span>
          <input
            type="text"
            value={subject}
            onChange={(e) => setSubject(e.target.value)}
            className="w-full rounded-md border border-border bg-surface px-2.5 py-1.5 text-[12px] text-fg focus:border-accent focus:outline-none"
          />
        </label>
      </div>

      <label className="block space-y-1 text-[11px] font-medium text-muted">
        <span>Editable draft</span>
        <textarea
          rows={5}
          value={body}
          onChange={(e) => setBody(e.target.value)}
          className="w-full rounded-md border border-border bg-surface px-2.5 py-1.5 font-mono text-[12px] leading-relaxed text-fg focus:border-accent focus:outline-none"
        />
      </label>

      {(savedDraftId || leasedJobId || draftError || leaseError) && (
        <div className="space-y-1.5 text-[12px]">
          {savedDraftId && (
            <div
              className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-ok/30 bg-ok-soft px-2.5 py-1.5 text-ok"
              data-testid={`po-draft-saved-${item.po_number}`}
            >
              <span className="inline-flex items-center gap-1.5 font-medium">
                <Check className="size-3.5" aria-hidden="true" />
                Saved as Assist email draft for confirmation (not sent).
              </span>
              <Link
                href="/assist"
                className="inline-flex items-center gap-1 font-medium underline hover:opacity-80"
              >
                Open in Assist
                <ArrowUpRight className="size-3" aria-hidden="true" />
              </Link>
            </div>
          )}
          {leasedJobId && (
            <div
              className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-accent/30 bg-accent-soft px-2.5 py-1.5 text-accent"
              data-testid={`po-leased-job-${item.po_number}`}
            >
              <span className="inline-flex items-center gap-1.5 font-medium">
                <Bot className="size-3.5" aria-hidden="true" />
                Leased to Purchasing Agent (Job{" "}
                <span className="font-mono">{leasedJobId}</span>).
              </span>
              <Link
                href="/assist?tab=working"
                className="inline-flex items-center gap-1 font-medium underline hover:opacity-80"
              >
                Track in Assist
                <ArrowUpRight className="size-3" aria-hidden="true" />
              </Link>
            </div>
          )}
          {draftError && (
            <p className="text-late" role="alert">
              Could not save email draft: {draftError}
            </p>
          )}
          {leaseError && (
            <p className="text-late" role="alert">
              Could not lease to Purchasing Agent: {leaseError}
            </p>
          )}
        </div>
      )}

      <div className="flex flex-wrap items-center justify-end gap-2">
        <button
          type="button"
          onClick={handleCopy}
          data-testid={`po-copy-followup-${item.po_number}`}
          className="inline-flex items-center gap-1.5 rounded-md border border-border bg-surface px-2.5 py-1.5 text-[12px] font-medium text-fg hover:bg-hover"
        >
          {copied ? <Check className="size-3.5 text-ok" /> : <Copy className="size-3.5" />}
          {copied ? "Copied" : "Copy Follow-Up"}
        </button>
        <button
          type="button"
          onClick={handleSaveAssistDraft}
          disabled={savingDraft}
          data-testid={`po-save-draft-${item.po_number}`}
          className="inline-flex items-center gap-1.5 rounded-md border border-ok/40 bg-ok-soft px-2.5 py-1.5 text-[12px] font-medium text-ok hover:bg-hover disabled:opacity-50"
        >
          <Mail className="size-3.5" aria-hidden="true" />
          {savingDraft ? "Saving Draft..." : "Save as Assist Email Draft"}
        </button>
        <button
          type="button"
          onClick={handleLeaseToAgent}
          disabled={leasingAgent}
          data-testid={`po-lease-agent-${item.po_number}`}
          className="inline-flex items-center gap-1.5 rounded-md border border-border-strong bg-surface px-2.5 py-1.5 text-[12px] font-medium text-fg hover:bg-hover disabled:opacity-50"
        >
          <Bot className="size-3.5 text-accent" aria-hidden="true" />
          {leasingAgent ? "Leasing..." : "Lease to Purchasing Agent"}
        </button>
        <button
          type="button"
          onClick={() => onRefineInAsk({ to, subject, body })}
          className="inline-flex items-center gap-1.5 rounded-md border border-accent/40 bg-accent-soft px-2.5 py-1.5 text-[12px] font-medium text-accent hover:bg-hover"
          data-testid={`po-refine-ask-${item.po_number}`}
        >
          <Sparkles className="size-3.5" />
          Refine in Ask
        </button>
      </div>
    </div>
  );
}

export function PurchasingPipeline({
  initialLimit = 50,
}: {
  initialLimit?: number;
}) {
  const router = useRouter();
  const [stageFilter, setStageFilter] = useState<string | null>(null);
  const [exceptionFilter, setExceptionFilter] = useState<string | null>(null);
  const [supplierInput, setSupplierInput] = useState("");
  const [supplierQuery, setSupplierQuery] = useState("");
  const [offset, setOffset] = useState(0);
  const [reloadTick, setReloadTick] = useState(0);
  const forceRefreshRef = useRef(false);
  const [data, setData] = useState<PurchasingPipelineResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<unknown>(null);
  const [openDraftPo, setOpenDraftPo] = useState<string | null>(null);

  useEffect(() => {
    const timer = setTimeout(() => {
      setSupplierQuery(supplierInput.trim());
      setOffset(0);
    }, 180);
    return () => clearTimeout(timer);
  }, [supplierInput]);

  useEffect(() => {
    const ctrl = new AbortController();
    setLoading(true);
    setError(null);
    const shouldForceRefresh = forceRefreshRef.current;
    forceRefreshRef.current = false;
    const url = buildPipelineUrl({
      stage: stageFilter,
      exception: exceptionFilter,
      supplier: supplierQuery,
      limit: initialLimit,
      offset,
      refresh: shouldForceRefresh,
    });
    readPath<PurchasingPipelineResponse>(url, ctrl.signal)
      .then((res) => {
        if (!ctrl.signal.aborted) {
          setData(res);
          setLoading(false);
        }
      })
      .catch((err) => {
        if (!ctrl.signal.aborted) {
          setError(err);
          setLoading(false);
        }
      });
    return () => ctrl.abort();
  }, [stageFilter, exceptionFilter, supplierQuery, initialLimit, offset, reloadTick]);

  const toggleStage = useCallback((key: PipelineStageKey) => {
    setStageFilter((prev) => (prev === key ? null : key));
    setOffset(0);
  }, []);

  const toggleException = useCallback((key: PipelineExceptionKey) => {
    setExceptionFilter((prev) => (prev === key ? null : key));
    setOffset(0);
  }, []);

  const clearFilters = useCallback(() => {
    setStageFilter(null);
    setExceptionFilter(null);
    setSupplierInput("");
    setSupplierQuery("");
    setOffset(0);
  }, []);

  const refineInAsk = useCallback(
    (
      item: PurchasingPipelineItem,
      edited?: { to: string; subject: string; body: string },
    ) => {
      const draft = edited ?? defaultDraftText(item);
      const citeLines = item.citations
        .slice(0, 6)
        .map((c) => `- ${citationKindLabel(c.kind)}: ${c.label} (${c.handle})`)
        .join("\n");
      const summaryMarkdown = [
        `### Purchase Order ${item.po_number} - ${item.supplier}`,
        `- **Stage**: ${STAGE_LABELS[item.stage] ?? item.stage}`,
        item.eta_date ? `- **ETA**: ${item.eta_date}` : "- **ETA**: None confirmed",
        item.days_overdue ? `- **Overdue**: ${item.days_overdue} day(s)` : "",
        item.carrier || item.tracking_number || item.bol_number
          ? `- **Logistics**: ${[item.carrier, item.tracking_number, item.bol_number].filter(Boolean).join(" | ")}`
          : "",
        item.why ? `- **Why flagged**: ${item.why}` : "",
        citeLines ? `\n**Chain of Custody**\n${citeLines}` : "",
        draft.body ? `\n**Starting Draft**\n\`\`\`\n${draft.body}\n\`\`\`` : "",
      ]
        .filter(Boolean)
        .join("\n");

      const stepText = item.recommended_next_step
        ? STEP_LABELS[item.recommended_next_step] ?? item.recommended_next_step
        : "follow up";
      const poLabel = formatPoDisplay(item.po_number);
      const port = portToAsk({
        kind: "followup",
        title: `${poLabel} (${item.supplier})`,
        subtitle: `${STAGE_LABELS[item.stage] ?? item.stage}${item.why ? " - Action required" : ""}`,
        backHref: "/assist",
        backLabel: "Purchasing pipeline",
        objectId: item.po_handle,
        summaryMarkdown,
        metadata: [
          { label: "PO", value: item.po_number },
          { label: "Supplier", value: item.supplier },
          { label: "Stage", value: STAGE_LABELS[item.stage] ?? item.stage },
        ],
        linkedRecords: [
          {
            object_id: item.po_handle,
            type: "PurchaseOrder",
            label: poLabel,
          },
        ],
        prefillPrompt: `Refine this purchasing ${stepText.toLowerCase()} draft for ${poLabel} (${item.supplier}) using the linked Chain of Custody evidence. Keep it concise and ready for human confirmation before sending.`,
      });
      router.push(askPortHref(port.id));
    },
    [router],
  );

  const summary = data?.summary;
  const items = data?.items ?? [];
  const hasFilters = Boolean(stageFilter || exceptionFilter || supplierQuery);

  return (
    <section
      aria-label="Purchasing 6-stage lifecycle pipeline"
      className="space-y-4"
      data-testid="purchasing-pipeline"
    >
      {/* 6-Stage Funnel Bar */}
      <div className="rounded-xl border border-border bg-surface p-3.5 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-[14px] font-semibold text-fg">
              6-Stage Purchasing Pipeline
            </h2>
            <p className="text-[12px] text-muted">
              Click any stage or exception below to filter open and recent purchase orders
              {summary?.as_of ? ` (as of ${formatDate(summary.as_of, { short: true }) || summary.as_of})` : ""}.
            </p>
          </div>
          <div className="flex items-center gap-2">
            {hasFilters && (
              <button
                type="button"
                onClick={clearFilters}
                className="inline-flex items-center gap-1 rounded-md border border-border bg-bg px-2.5 py-1 text-[12px] text-muted hover:bg-hover hover:text-fg"
              >
                <X className="size-3.5" />
                Clear filters
              </button>
            )}
            <button
              type="button"
              onClick={() => {
                forceRefreshRef.current = true;
                setReloadTick((t) => t + 1);
              }}
              aria-label="Refresh purchasing pipeline"
              className="inline-flex items-center gap-1.5 rounded-md border border-border bg-bg px-2.5 py-1 text-[12px] text-fg hover:bg-hover"
            >
              <RefreshCw className={`size-3.5 ${loading ? "animate-spin" : ""}`} />
              Refresh
            </button>
          </div>
        </div>

        <div
          className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6"
          role="group"
          aria-label="Lifecycle stage funnel"
          data-testid="po-stage-funnel"
        >
          {PIPELINE_STAGES.map((stage, idx) => {
            const count = summary?.stages?.[stage.key] ?? 0;
            const active = stageFilter === stage.key;
            return (
              <button
                key={stage.key}
                type="button"
                onClick={() => toggleStage(stage.key)}
                aria-pressed={active}
                data-testid={`stage-btn-${stage.key}`}
                className={`flex flex-col justify-between rounded-lg border px-3 py-2.5 text-left transition-colors ${
                  active
                    ? "border-accent bg-accent-soft text-fg"
                    : "border-border bg-bg hover:bg-hover text-fg"
                }`}
              >
                <div className="flex items-center justify-between gap-1 text-[11px] text-muted">
                  <span>{idx + 1}. {stage.shortLabel}</span>
                  {idx < PIPELINE_STAGES.length - 1 && (
                    <ChevronRight className="size-3 text-muted" aria-hidden="true" />
                  )}
                </div>
                <div className="mt-1 flex items-baseline justify-between gap-2">
                  <span className="text-[12px] font-medium text-fg truncate">
                    {stage.label}
                  </span>
                  <span
                    className="font-mono text-[16px] font-semibold tabular-nums text-fg"
                    data-testid={`stage-count-${stage.key}`}
                  >
                    {count}
                  </span>
                </div>
              </button>
            );
          })}
        </div>

        {/* Exception Filter Chips + Supplier Search */}
        <div className="flex flex-wrap items-center justify-between gap-2.5 pt-1 border-t border-border">
          <div
            className="flex flex-wrap items-center gap-1.5"
            role="group"
            aria-label="Purchasing exception filters"
            data-testid="po-exception-filters"
          >
            {PIPELINE_EXCEPTIONS.map((exc) => {
              const count = summary?.exceptions?.[exc.key] ?? 0;
              const active = exceptionFilter === exc.key;
              const toneCls =
                exc.tone === "late"
                  ? active
                    ? "border-late bg-late-soft text-late"
                    : "border-border bg-bg text-fg hover:bg-hover"
                  : active
                    ? "border-risk bg-risk-soft text-risk"
                    : "border-border bg-bg text-fg hover:bg-hover";
              return (
                <button
                  key={exc.key}
                  type="button"
                  onClick={() => toggleException(exc.key)}
                  aria-pressed={active}
                  data-testid={`exception-pill-${exc.key}`}
                  className={`inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1 text-[12px] font-medium transition-colors ${toneCls}`}
                >
                  <AlertTriangle className="size-3 shrink-0" aria-hidden="true" />
                  <span>{exc.label}</span>
                  <span className="font-mono text-[11px] tabular-nums opacity-80">
                    {count}
                  </span>
                </button>
              );
            })}
          </div>

          <label className="relative flex items-center">
            <Search
              className="pointer-events-none absolute left-2.5 size-3.5 text-muted"
              aria-hidden="true"
            />
            <input
              type="search"
              value={supplierInput}
              onChange={(e) => setSupplierInput(e.target.value)}
              placeholder="Filter supplier or PO#..."
              aria-label="Filter by supplier or PO number"
              className="w-56 rounded-md border border-border bg-bg py-1 pl-8 pr-2.5 text-[12px] text-fg placeholder:text-muted focus:border-accent focus:outline-none"
            />
          </label>
        </div>
      </div>

      {/* Error state */}
      {error != null && (
        <LoadProblem
          message={plainError(error)}
          onRetry={() => setReloadTick((t) => t + 1)}
        />
      )}

      {/* Results list */}
      <div className="rounded-xl border border-border bg-surface overflow-hidden">
        <div className="flex items-center justify-between border-b border-border px-4 py-2.5 text-[12px] text-muted">
          <span>
            {loading && !data
              ? "Loading purchasing pipeline..."
              : `Showing ${items.length} of ${data?.total ?? 0} purchase order(s)`}
          </span>
          {summary && (
            <span className="font-mono tabular-nums">
              {summary.total_evaluated} evaluated
            </span>
          )}
        </div>

        {!loading && items.length === 0 ? (
          <div className="px-4 py-10 text-center text-[13px] text-muted">
            No purchase orders match the current stage or exception filters.
          </div>
        ) : (
          <ul className="divide-y divide-border" data-testid="po-pipeline-rows">
            {items.map((item) => {
              const draftOpen = openDraftPo === item.po_number;
              return (
                <li
                  key={item.po_handle || item.po_number}
                  className="px-4 py-3.5 hover:bg-hover/40 transition-colors"
                  data-testid={`po-row-${item.po_number}`}
                >
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    {/* Left: PO#, Supplier, Stage, ETA */}
                    <div className="min-w-0 flex-1 space-y-1.5">
                      <div className="flex flex-wrap items-center gap-2">
                        <Link
                          href={item.open_url}
                          className="inline-flex items-center gap-1 font-mono text-[14px] font-semibold text-fg hover:text-accent hover:underline"
                        >
                          {formatPoDisplay(item.po_number)}
                          <ArrowUpRight className="size-3.5 text-muted" aria-hidden="true" />
                        </Link>
                        <span className="text-[13px] font-medium text-fg">
                          {item.supplier}
                        </span>
                        <span
                          className={`rounded-md border px-2 py-0.5 text-[11px] font-medium ${stageBadgeClass(item.stage)}`}
                        >
                          {STAGE_LABELS[item.stage] ?? item.stage}
                        </span>
                        {item.days_overdue != null && item.days_overdue > 0 && (
                          <span className="rounded-md border border-late/30 bg-late-soft px-2 py-0.5 text-[11px] font-medium text-late">
                            {item.days_overdue}d overdue
                          </span>
                        )}
                      </div>

                      {/* Logistics & Status Strip */}
                      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[12px] text-muted">
                        <span>
                          ETA:{" "}
                          <strong className="font-medium text-fg">
                            {item.eta_date
                              ? formatDate(item.eta_date, { short: true }) || item.eta_date
                              : "Unconfirmed"}
                          </strong>
                        </span>
                        {item.requested_date && (
                          <span>
                            Requested:{" "}
                            {formatDate(item.requested_date, { short: true }) || item.requested_date}
                          </span>
                        )}
                        {(item.carrier || item.tracking_number) && (
                          <span className="inline-flex items-center gap-1">
                            <Truck className="size-3" aria-hidden="true" />
                            {[item.carrier, item.tracking_number].filter(Boolean).join(" · ")}
                          </span>
                        )}
                        {item.bol_number && (
                          <span className="font-mono text-[11px] text-fg">
                            BOL {item.bol_number}
                          </span>
                        )}
                        <span
                          className={`rounded-md border px-1.5 py-0.5 text-[11px] ${indicatorClass(item.pod_status)}`}
                        >
                          POD: {item.pod_status}
                        </span>
                        <span
                          className={`rounded-md border px-1.5 py-0.5 text-[11px] ${indicatorClass(item.receipt_status)}`}
                        >
                          Receipt: {item.receipt_status}
                          {item.receipt_numbers.length > 0
                            ? ` (${item.receipt_numbers.join(", ")})`
                            : ""}
                        </span>
                      </div>

                      {/* Why Flagged */}
                      {item.why && (
                        <div
                          className="rounded-md border border-late/25 bg-late-soft/60 px-2.5 py-1.5 text-[12px] text-fg"
                          data-testid={`po-why-${item.po_number}`}
                        >
                          <span className="font-semibold text-late">Why flagged: </span>
                          <span>{item.why}</span>
                          {item.exceptions.length > 1 && (
                            <span className="ml-1.5 text-[11px] text-muted">
                              ({item.exceptions.map((e) => EXCEPTION_LABELS[e] ?? e).join(", ")})
                            </span>
                          )}
                        </div>
                      )}

                      {/* Chain of Custody Citations */}
                      {item.citations.length > 0 && (
                        <div
                          className="flex flex-wrap items-center gap-1.5 pt-0.5"
                          aria-label={`Chain of custody for PO ${item.po_number}`}
                          data-testid={`po-citations-${item.po_number}`}
                        >
                          <span className="text-[11px] font-medium text-muted">
                            Chain of Custody:
                          </span>
                          {dedupeCitations(item.citations).map((cite) => {
                            const kindLbl = citationKindLabel(cite.kind);
                            const hideKindPrefix =
                              kindLbl.toLowerCase() === "po" && /^po\b/i.test(cite.label);
                            return (
                              <Link
                                key={`${cite.kind}:${cite.handle}:${cite.label}`}
                                href={cite.open_url}
                                title={cite.snippet || cite.label}
                                className="inline-flex items-center gap-1 rounded-md border border-border bg-bg px-2 py-0.5 text-[11px] text-fg hover:border-accent hover:text-accent"
                              >
                                <FileText className="size-3 text-muted" aria-hidden="true" />
                                {!hideKindPrefix && (
                                  <span className="font-medium text-muted">{kindLbl}</span>
                                )}
                                <span className="max-w-[200px] truncate">{cite.label}</span>
                              </Link>
                            );
                          })}
                        </div>
                      )}
                    </div>

                    {/* Right: 1-Click Actions */}
                    <div className="flex shrink-0 flex-wrap items-center gap-2">
                      <button
                        type="button"
                        onClick={() =>
                          setOpenDraftPo(draftOpen ? null : item.po_number)
                        }
                        data-testid={`po-draft-btn-${item.po_number}`}
                        className="inline-flex items-center gap-1.5 rounded-md border border-border-strong bg-bg px-2.5 py-1.5 text-[12px] font-medium text-fg hover:bg-hover"
                      >
                        <Mail className="size-3.5 text-accent" aria-hidden="true" />
                        {draftOpen ? "Hide Draft" : "Draft Follow-Up"}
                      </button>
                      <button
                        type="button"
                        onClick={() => refineInAsk(item)}
                        data-testid={`po-ask-btn-${item.po_number}`}
                        className="inline-flex items-center gap-1.5 rounded-md border border-accent/40 bg-accent-soft px-2.5 py-1.5 text-[12px] font-medium text-accent hover:bg-hover"
                      >
                        <Sparkles className="size-3.5" aria-hidden="true" />
                        Refine in Ask
                      </button>
                    </div>
                  </div>

                  {draftOpen && (
                    <DraftPanel
                      item={item}
                      onClose={() => setOpenDraftPo(null)}
                      onRefineInAsk={(edited) => refineInAsk(item, edited)}
                    />
                  )}
                </li>
              );
            })}
          </ul>
        )}

        {/* Pagination footer */}
        {data && (offset > 0 || data.has_more) && (
          <div className="flex items-center justify-between border-t border-border px-4 py-2.5 text-[12px]">
            <button
              type="button"
              disabled={offset === 0 || loading}
              onClick={() => setOffset((o) => Math.max(0, o - initialLimit))}
              className="rounded-md border border-border bg-bg px-2.5 py-1 text-fg disabled:opacity-40 hover:bg-hover"
            >
              Previous
            </button>
            <span className="text-muted">
              Rows {offset + 1}-{offset + items.length} of {data.total}
            </span>
            <button
              type="button"
              disabled={!data.has_more || loading}
              onClick={() => setOffset((o) => o + initialLimit)}
              className="rounded-md border border-border bg-bg px-2.5 py-1 text-fg disabled:opacity-40 hover:bg-hover"
            >
              Next
            </button>
          </div>
        )}
      </div>
    </section>
  );
}
