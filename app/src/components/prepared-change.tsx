"use client";

// A change Ask prepared in a business system (or a document's text): nothing is done until
// the person previews it and confirms in two clicks. The confirm carries the preview's
// hash, so a change that moved since it was shown is refused and shown again.

import { useEffect, useState } from "react";
import { getPrepared, preparedStep } from "@/lib/api";
import { operationLabel } from "@/lib/autopilot";
import type { PreparedWrite } from "@/lib/types";

type Action = NonNullable<PreparedWrite["actions"]>[number];
import { errorWords } from "./upload-draft";
import { Button } from "./ui/button";

function formatBytesKb(size: number): string {
  if (!Number.isFinite(size) || size <= 0) return "";
  const kb = size / 1024;
  if (kb < 10) return `${kb.toFixed(1).replace(/\.0$/, "")} KB`;
  return `${Math.max(1, Math.round(kb))} KB`;
}

function isAttachmentLike(value: unknown): value is {
  name?: unknown;
  filename?: unknown;
  size?: unknown;
  file_id?: unknown;
  content_b64?: unknown;
  sha256?: unknown;
  content_type?: unknown;
} {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const o = value as Record<string, unknown>;
  const hasName = typeof o.name === "string" || typeof o.filename === "string";
  const hasMeta =
    "size" in o ||
    "file_id" in o ||
    "content_b64" in o ||
    "sha256" in o ||
    "content_type" in o;
  return hasName && hasMeta;
}

const INTERNAL_OBJ_KEYS = new Set(["content_b64", "sha256", "file_id", "content_type"]);

export function formatPreparedValue(value: unknown): string {
  if (value === null || value === undefined || value === "") return "(empty)";
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  if (Array.isArray(value)) {
    if (value.length === 0) return "(empty)";
    return value
      .map((item) => formatPreparedValue(item))
      .filter((s) => s && s !== "(empty)")
      .join(", ") || "(empty)";
  }
  if (isAttachmentLike(value)) {
    const name = String(value.name ?? value.filename ?? "Attachment").trim() || "Attachment";
    const sizeNum = typeof value.size === "number" ? value.size : Number(value.size);
    const sizeText = Number.isFinite(sizeNum) && sizeNum > 0 ? ` (${formatBytesKb(sizeNum)})` : "";
    return `${name}${sizeText}`;
  }
  if (typeof value === "object") {
    const entries = Object.entries(value as Record<string, unknown>).filter(
      ([k, v]) => !INTERNAL_OBJ_KEYS.has(k) && v !== null && v !== undefined && v !== "",
    );
    if (entries.length === 0) return "(empty)";
    return entries.map(([k, v]) => `${k}: ${formatPreparedValue(v)}`).join(", ");
  }
  return JSON.stringify(value);
}

const shown = formatPreparedValue;

const ACKNOWLEDGE_LABELS: Record<string, string> = {
  "term:money": "Involves money or financial figures",
  "term:legal": "Involves legal or contract terms",
  "term:hr": "Involves HR or personnel information",
  "term:confidential": "Contains confidential information",
  "term:pricing": "Involves pricing or margin figures",
  "term:payment": "Involves payment or banking details",
  unknown_domain: "External recipient domain",
  external_recipient: "Sends outside Petra",
  external_recipients: "Sends outside Petra",
  irreversible: "Cannot be undone once sent",
  bulk_send: "Sends to multiple recipients",
  high_value: "Involves a high-value amount",
  has_attachment: "Includes file attachments",
  attachment: "Includes file attachments",
  attachments: "Includes file attachments",
  live_write: "Writes directly to the live system",
};

export function humanizeAcknowledge(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) return "";
  const key = trimmed.toLowerCase();
  if (ACKNOWLEDGE_LABELS[key]) return ACKNOWLEDGE_LABELS[key];
  // Already a human sentence (has spaces and no raw code syntax like foo:bar or foo_bar)
  if (trimmed.includes(" ") && !/[_:]/.test(trimmed)) return trimmed;
  const termMatch = /^term:([a-z0-9_-]+)$/i.exec(trimmed);
  if (termMatch) {
    const topic = termMatch[1].replace(/[_-]+/g, " ").toLowerCase();
    return `Involves ${topic}`;
  }
  const words = trimmed
    .replace(/[:_-]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  if (!words) return trimmed;
  return words.charAt(0).toUpperCase() + words.slice(1);
}

function summarizePreparedHeader(card: PreparedWrite | null): string {
  if (!card) return "Prepared change";
  const rawTitle = (card.title ?? "").trim();
  const isGenericTitle =
    !rawTitle ||
    /^prepared change$/i.test(rawTitle) ||
    /^send email$/i.test(rawTitle);
  const firstAction = (card.actions ?? [])[0];
  if (firstAction?.message) {
    const to = (firstAction.message.to ?? []).filter(Boolean).join(", ");
    const subj = (firstAction.message.subject ?? "").trim();
    if (isGenericTitle || (to && !rawTitle.toLowerCase().includes(to.toLowerCase()) && /^send\s+email\b/i.test(rawTitle))) {
      const head = to ? `Send email to ${to}` : "Send email";
      const combined = subj ? `${head} — ${subj}` : head;
      return combined.length > 96 ? `${combined.slice(0, 93).trimEnd()}…` : combined;
    }
  }
  if (!isGenericTitle) return rawTitle;
  if (firstAction) {
    const op = operationLabel(firstAction.operation ?? "");
    const target = firstAction.record || ids(firstAction.target) || SYSTEMS[firstAction.system ?? ""] || firstAction.system || "";
    const combined = [op, target].filter(Boolean).join(" — ");
    if (combined) return combined.length > 96 ? `${combined.slice(0, 93).trimEnd()}…` : combined;
  }
  return "Prepared change";
}

function sameHeadline(a: string | null | undefined, b: string | null | undefined): boolean {
  const norm = (s: string | null | undefined) =>
    (s ?? "")
      .trim()
      .toLowerCase()
      .replace(/[.!?]+$/, "")
      .replace(/\s+/g, " ");
  const na = norm(a);
  const nb = norm(b);
  return Boolean(na && nb && na === nb);
}

const DONE: Record<string, string> = {
  done: "Done.",
  dry_run: "Recorded only: not written (see why above).",
  needs_confirm: "Not written: it needs your confirm that it goes live.",
  failed: "The system refused it. Nothing changed.",
  unknown: "The system did not answer. Check it before trying again.",
  refused: "Refused by the write checks. Nothing changed.",
  duplicate: "Already done once; not repeated.",
};

const SYSTEMS: Record<string, string> = {
  bc: "Business Central",
  mc: "Mission Control",
  planner: "Planner",
  calendar: "Calendar",
  sharepoint: "SharePoint",
  portal: "Portal",
  graph: "Microsoft 365",
};

function ids(target: unknown): string {
  if (!target || typeof target !== "object") return "";
  return Object.entries(target as Record<string, unknown>)
    .filter(([, v]) => v !== null && v !== undefined && v !== "")
    .map(([k, v]) => `${k} ${shown(v)}`)
    .join(", ");
}

// Every action exactly as it runs: system, operation, the record (its name as the system
// holds it, and its ids), every field it sends, a message whole.
// The BC company the request goes to: its id and BC's own name for it.
type Company = { id?: string | null; name?: string | null } | null | undefined;

function ActionShown({ action }: { action: Action }) {
  const message = action.message;
  const company = (action as { company?: Company }).company;
  const condition = ids(action.condition);
  return (
    <div className="mt-1 text-[12px] leading-4" data-testid="prepared-action">
      <p>
        <span className="font-medium">
          {SYSTEMS[action.system ?? ""] ?? action.system}
        </span>
        {" · "}
        {operationLabel(action.operation ?? "")}
        {action.decision ? ` · ${action.decision}` : ""}
      </p>
      {action.system === "bc" && (
        <p className="text-muted" data-testid="prepared-company">
          Company:{" "}
          {company?.id
            ? `${company.name ?? "(name not checked)"} (${company.id})`
            : "(not known: nothing is written)"}
        </p>
      )}
      {(action.record || ids(action.target)) && (
        <p className="text-muted">
          {action.record ? `${action.record}` : "New record"}
          {ids(action.target) ? ` (${ids(action.target)})` : ""}
        </p>
      )}
      {message ? (
        <div className="mt-1 space-y-0.5" data-testid="prepared-message">
          <p>From: {shown(message.sender)}</p>
          <p>To: {(message.to ?? []).join(", ") || "(nobody)"}</p>
          {(message.cc ?? []).length > 0 && (
            <p>Cc: {(message.cc ?? []).join(", ")}</p>
          )}
          {message.subject !== null && message.subject !== undefined && (
            <p>Subject: {message.subject}</p>
          )}
          <p className="whitespace-pre-wrap border-l border-muted pl-2">
            {shown(message.body)}
          </p>
          {(message.attachments ?? []).map((a) => (
            <p key={a.file_id ?? a.name}>
              Attached:{" "}
              {a.file_id ? (
                <a className="text-accent hover:underline" href={`/api/instruct/files/${encodeURIComponent(a.file_id)}`} download={a.name ?? undefined}>
                  {a.name}
                </a>
              ) : (
                a.name
              )}
              {a.size ? ` (${formatBytesKb(a.size)})` : ""}
            </p>
          ))}
        </div>
      ) : action.fields && typeof action.fields === "object" ? (
        <ul className="mt-0.5">
          {Object.entries(action.fields as Record<string, unknown>).map(
            ([k, v]) => (
              <li key={k}>
                {k}: {shown(v)}
              </li>
            ),
          )}
        </ul>
      ) : null}
      {condition && <p className="text-muted">Only if: {condition}</p>}
      {(action.people ?? []).length > 0 && !message && (
        <p className="text-muted">
          Reaches: {(action.people ?? []).join(", ")}
        </p>
      )}
    </div>
  );
}

const STATES: Record<string, string> = {
  dismissed: "Dismissed; nothing was written.",
  undone: "Undone.",
  expired:
    "Expired after a day. Nothing was written; prepare it again to check it against the system as it is now.",
  not_run:
    "Confirmed, but no result was recorded. Check the system before asking again.",
};

/** ``load``: read the change at once (a view that already asked to prepare it shows it whole). */
export function PreparedChange({ id, load = false }: { id: string; load?: boolean }) {
  const [card, setCard] = useState<PreparedWrite | null>(null);
  const [expanded, setExpanded] = useState(load);
  const [armed, setArmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    setExpanded(load);
    const ctl = new AbortController();
    getPrepared(id, ctl.signal).then(
      (c) => {
        if (!ctl.signal.aborted) setCard(c);
      },
      (e) => {
        if (!ctl.signal.aborted && load) setError(errorWords(e));
      },
    );
    return () => ctl.abort();
  }, [id, load]);
  const run = async (step: () => Promise<PreparedWrite>) => {
    setBusy(true);
    setError(null);
    try {
      setCard(await step());
      setExpanded(true);
    } catch (err) {
      setError(errorWords(err));
    } finally {
      setBusy(false);
      setArmed(false);
    }
  };
  const openReview = () => {
    if (card) {
      setExpanded(true);
      return;
    }
    void run(() => getPrepared(id));
  };
  // a change prepared again is a new item: its steps go to the new id
  const cur = card?.prepared_id ?? id;
  const open = card?.state === "prepared" && !!card.preview_hash;
  const hasMissing = (card?.missing ?? []).length > 0;
  const mcTaskMatch = (card?.actions ?? [])
    .map((a) => `${a.record ?? ""} ${ids(a.target)}`)
    .join(" ")
    .match(/\b(TASK-\d{2,7})\b/i);
  const blockedExternalHref =
    hasMissing && (card?.actions ?? []).some((a) => (a.system ?? "").toLowerCase() === "mc")
      ? mcTaskMatch
        ? `https://mc.plxcustomer.io/tasks/${mcTaskMatch[1].toUpperCase()}`
        : "https://mc.plxcustomer.io/tasks"
      : null;
  const written = (card?.outcome ?? []).some((o) => o.status === "done");
  const outcomes = (card?.outcome ?? []).map((o) => o.status ?? "");
  const retry =
    card?.state === "dismissed" ||
    card?.state === "expired" ||
    (card?.state === "confirmed" &&
      outcomes.length > 0 &&
      outcomes.every((s) =>
        ["failed", "not_performed", "dry_run", "refused", "skipped"].includes(
          s,
        ),
      ));
  const headerText = summarizePreparedHeader(card);
  const showReason = Boolean(
    card?.reason &&
      !sameHeadline(card.reason, headerText) &&
      !sameHeadline(card.reason, card.title),
  );
  const diffRows = card?.diff ?? [];
  const allBeforeEmpty = diffRows.every(
    (d) => d.before === null || d.before === undefined || d.before === "",
  );
  // Real ERP record edits with non-empty Before values stay expanded; brand-new records/emails collapse diff under Field details
  const collapseDiff = allBeforeEmpty;
  const ackItems = (card?.acknowledge ?? [])
    .map((p) => humanizeAcknowledge(p))
    .filter(Boolean);

  const diffTable =
    diffRows.length > 0 ? (
      <div className="mt-1.5 max-w-full overflow-x-auto">
        <table
          className="w-full min-w-[440px] table-fixed border-collapse text-[12px] leading-4"
          data-testid="prepared-diff"
        >
          <thead>
            <tr className="border-b border-border/60 text-left text-muted">
              <th className="w-[128px] min-w-[120px] py-1 pr-3 font-medium whitespace-nowrap">
                Field
              </th>
              <th
                className="w-[156px] min-w-[140px] py-1 pr-3 font-medium whitespace-nowrap"
                title="Before (as the system holds it)"
              >
                Before
              </th>
              <th className="py-1 font-medium">After</th>
            </tr>
          </thead>
          <tbody>
            {diffRows.map((d, i) => (
              <tr key={i} className="border-b border-border/40 align-top last:border-0">
                <td className="w-[128px] min-w-[120px] py-1.5 pr-3 font-medium whitespace-nowrap text-muted">
                  {d.field}
                </td>
                <td className="w-[156px] min-w-[140px] py-1.5 pr-3 text-muted line-through break-words">
                  {shown(d.before)}
                </td>
                <td className="py-1.5 break-words [overflow-wrap:anywhere]">
                  {shown(d.after)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    ) : null;

  return (
    <li
      className="space-y-1.5 border-l-2 border-accent pl-3"
      data-testid="prepared-change"
    >
      <p className="text-[13px] leading-5 font-medium" data-testid="prepared-header">
        {headerText}
      </p>
      {(!expanded || !card) && (
        <Button
          size="sm"
          variant="outline"
          disabled={busy}
          onClick={openReview}
        >
          Review change
        </Button>
      )}
      {expanded && card && (
        <div className="text-[13px] leading-5">
          {showReason && <p className="text-muted" data-testid="prepared-reason">{card.reason}</p>}
          {(card.actions ?? []).map((a, i) => (
            <ActionShown key={i} action={a} />
          ))}
          {diffTable &&
            (collapseDiff ? (
              <details
                className="mt-2 rounded-lg border border-border/60 bg-surface/40 px-2.5 py-1.5"
                data-testid="prepared-diff-details"
              >
                <summary className="cursor-pointer text-[12px] font-medium text-muted hover:text-fg">
                  Field details ({diffRows.length})
                </summary>
                {diffTable}
              </details>
            ) : (
              diffTable
            ))}
          {open && (
            <p className="mt-1.5 text-[12px] leading-4 text-muted" data-testid="prepared-mode">
              {card.live
                ? `Live mode: confirming applies this change in ${Array.from(new Set((card.actions ?? []).map((a) => SYSTEMS[a.system ?? ""] ?? a.system).filter(Boolean))).join(", ") || "the target system"}.`
                : `Pilot dry-run: confirming records this preview in the audit log and writes nothing to ${Array.from(new Set((card.actions ?? []).map((a) => SYSTEMS[a.system ?? ""] ?? a.system).filter(Boolean))).join(", ") || "external systems"}.`}
            </p>
          )}
          {(card.missing ?? []).map((p, i) => (
            <p key={i} className="text-[12px] leading-4 text-muted">
              {p}
            </p>
          ))}
          {open &&
            ackItems.map((p, i) => (
              <p key={`ack-${i}`} className="text-[12px] leading-4 text-fg/90" data-testid="prepared-ack">
                {p}
              </p>
            ))}
          {(card.undo ?? []).filter(Boolean).map((u, i) => (
            <p key={`undo-${i}`} className="text-[12px] leading-4 text-muted">
              {u}
            </p>
          ))}
          {card.state !== "prepared" && (
            <p className="text-[12px] leading-4" data-testid="prepared-state">
              {STATES[card.state] ??
                (card.outcome ?? [])
                  .map((o) => DONE[o.status ?? ""] ?? o.status)
                  .join(" ")}
            </p>
          )}
          <div className="mt-1.5 flex flex-wrap items-center gap-2">
            {blockedExternalHref ? (
              <a
                href={blockedExternalHref}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex h-8 items-center gap-1 rounded-md border border-border-strong bg-surface px-3 text-[12.5px] font-medium text-fg hover:bg-hover"
                data-testid="prepared-open-external"
              >
                Open in Mission Control ↗
              </a>
            ) : open &&
              (armed ? (
                <Button
                  size="sm"
                  disabled={busy || hasMissing}
                  onClick={() =>
                    void run(() =>
                      preparedStep(cur, "confirm", card.preview_hash ?? ""),
                    )
                  }
                >
                  {card.live ? "Confirm: do it now" : "Confirm"}
                </Button>
              ) : (
                <Button
                  size="sm"
                  variant="outline"
                  disabled={hasMissing}
                  title={hasMissing ? "Missing required details before this change can run" : undefined}
                  onClick={() => setArmed(true)}
                >
                  Approve
                </Button>
              ))}
            {open && (
              <Button
                size="sm"
                variant="ghost"
                disabled={busy}
                onClick={() => void run(() => preparedStep(cur, "dismiss"))}
              >
                Dismiss
              </Button>
            )}
            {retry && (
              <Button
                size="sm"
                variant="outline"
                disabled={busy}
                onClick={() =>
                  void run(() =>
                    preparedStep(cur, "retry").then((c) =>
                      getPrepared(c.prepared_id),
                    ),
                  )
                }
              >
                Prepare again
              </Button>
            )}
            {card.state === "confirmed" && written && (
              <Button
                size="sm"
                variant="ghost"
                disabled={busy}
                onClick={() => void run(() => preparedStep(cur, "undo"))}
              >
                Undo
              </Button>
            )}
          </div>
        </div>
      )}
      {error && (
        <p className="text-[12px] leading-4 text-late" role="alert">
          {error}
        </p>
      )}
    </li>
  );
}

export function PreparedChanges({ ids }: { ids: string[] }) {
  if (ids.length === 0) return null;
  return (
    <ul className="space-y-3" aria-label="Prepared changes">
      {ids.map((id) => (
        <PreparedChange key={id} id={id} />
      ))}
    </ul>
  );
}
