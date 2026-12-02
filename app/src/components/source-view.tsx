"use client";

import { SentDocuments } from "@/components/sent-documents";
import { ArrowUpRight, Check, ChevronRight, Copy, ExternalLink, Paperclip } from "@/lib/icons";
import Link from "next/link";
import { Fragment, useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { isIdColumn, RecordCell } from "./answer-format";
import { getSource, peekFresh, sourceReadPath } from "@/lib/api";
import { cn } from "@/lib/cn";
import { ApiError, plainError } from "@/lib/errors";
import { currencyCode, fieldLabel, formatDateTime, isUnsetDate, mailField, plural, recordKind, safeHref, SYSTEM_LABEL } from "@/lib/format";
import { fixBrokenSingular } from "@/lib/record";
import type { SourceView } from "@/lib/types";
import {
  cleanMessageText,
  cleanSenderName,
  parseMessageParts,
  senderInitials,
  splitSignatureBlock,
  tokenizeMessageText,
} from "./comms/clean-message";
import { QuerySource } from "./query-source";
import { curatedFields } from "./source-chip";
import { StatusGlyph, SystemCode } from "./ui/glyphs";
import { ErrorNotice } from "./ui/notice";
import { SkeletonLines } from "./ui/skeleton";

export { mailField };

/** A mail address list as names/addresses ("a@x, b@y" or a JSON list). */
export function mailList(fields: Record<string, string> | null | undefined, name: string): string[] {
  const v = mailField(fields, name);
  return v
    .split(/\s*[,;]\s*/)
    .map((x) => x.trim())
    .filter(Boolean);
}

/**
 * A message body as a person reads it: complete and truncated inline-image placeholders
 * ([cid:...]) go wherever they sit, an address repeated after a name (<mailto:...>) goes,
 * Outlook SafeLinks unwrap to their real URL (or drop if bare tracking/badge links),
 * never emitting "(link)". Display only: the cited text is unchanged on the server.
 */
export function readableBody(text: string): string {
  return cleanMessageText(text);
}

const squash = (t: string) => t.normalize("NFKC").replace(/[‘’]/g, "'").replace(/[“”]/g, '"').replace(/\s+/g, " ").trim().toLowerCase();

/** Does the quote a link carries occur in the source it points at (case and spacing aside)? */
export function quoteOccurs(quote: string, text: string, fields?: Record<string, unknown> | null): boolean {
  const q = squash(quote);
  if (!q) return false;
  const haystack = [text, ...Object.values(fields ?? {}).filter((v) => typeof v === "string" || typeof v === "number").map(String)];
  return haystack.some((h) => squash(h).includes(q));
}

/**
 * The body before the signature, and the signature. Business instructions that merely sit
 * near an email address or phone number stay in the message.
 */
export function splitSignature(body: string): { main: string; signature: string } {
  return splitSignatureBlock(body);
}

function fieldLookup(fields: Record<string, string> | null | undefined, keys: string[]): string {
  if (!fields) return "";
  for (const k of keys) {
    const v = fields[k] ?? fields[`row.${k}`];
    if (v && v.trim() && !/^(?:null|none|undefined|\[\]|\{\})$/i.test(v.trim())) return v.trim();
  }
  const byLower = new Map<string, string>();
  for (const [k, v] of Object.entries(fields)) {
    if (!v || !v.trim()) continue;
    const norm = k.replace(/^row\./i, "").toLowerCase();
    if (!byLower.has(norm)) byLower.set(norm, v.trim());
  }
  for (const k of keys) {
    const hit = byLower.get(k.toLowerCase());
    if (hit && !/^(?:null|none|undefined|\[\]|\{\})$/i.test(hit)) return hit;
  }
  return "";
}

function externalMessageUrl(
  fields: Record<string, string> | null | undefined,
  fallbackUrl?: string | null,
): string | null {
  const raw =
    fieldLookup(fields, [
      "external_url",
      "web_url",
      "original_url",
      "web_link",
      "weblink",
      "open_url",
      "message_url",
      "teams_url",
      "portal_url",
      "mc_url",
    ]) ||
    fallbackUrl ||
    "";
  const href = safeHref(raw);
  if (!href || !/^https?:\/\//i.test(href)) return null;
  return href;
}

interface ThreadContextItem {
  sender?: string;
  at?: string;
  body: string;
}

function extractThreadContext(fields: Record<string, string> | null | undefined): ThreadContextItem[] {
  const raw = fieldLookup(fields, ["thread_messages", "context_messages", "thread_context", "messages"]);
  if (!raw || !raw.startsWith("[")) return [];
  try {
    const arr = JSON.parse(raw) as unknown;
    if (!Array.isArray(arr)) return [];
    const out: ThreadContextItem[] = [];
    for (const entry of arr) {
      if (!entry || typeof entry !== "object") continue;
      const o = entry as Record<string, unknown>;
      const bodyRaw = String(o.body ?? o.text ?? o.body_preview ?? o.snippet ?? o.message ?? "").trim();
      const body = cleanMessageText(bodyRaw);
      if (!body) continue;
      out.push({
        sender: typeof o.sender === "string" ? o.sender : typeof o.from === "string" ? o.from : undefined,
        at: typeof o.sent_at === "string" ? o.sent_at : typeof o.at === "string" ? o.at : typeof o.created_at === "string" ? o.created_at : undefined,
        body,
      });
    }
    return out;
  } catch {
    return [];
  }
}

/** Render cleaned message prose with clickable links, mailto links, and optional Teams `@mention` chips. */
export function FormattedMessageText({
  text,
  mentions = false,
  className,
  testId,
}: {
  text: string;
  mentions?: boolean;
  className?: string;
  testId?: string;
}) {
  const tokens = tokenizeMessageText(text, { mentions });
  return (
    <div className={cn("whitespace-pre-wrap break-words [overflow-wrap:anywhere]", className)} data-testid={testId}>
      {tokens.map((tok, i) => {
        if (tok.type === "link") {
          return (
            <a
              key={i}
              href={tok.href}
              target="_blank"
              rel="noreferrer"
              className="text-accent underline decoration-accent/40 underline-offset-2 hover:decoration-accent"
              title={tok.href}
            >
              {tok.label}
            </a>
          );
        }
        if (tok.type === "email") {
          return (
            <a
              key={i}
              href={tok.href}
              className="text-accent underline decoration-accent/40 underline-offset-2 hover:decoration-accent"
            >
              {tok.value}
            </a>
          );
        }
        if (tok.type === "mention") {
          return (
            <span
              key={i}
              className="inline-flex items-center rounded-md bg-[color-mix(in_srgb,var(--accent)_12%,transparent)] px-1.5 py-px text-[0.92em] font-medium text-accent"
              data-testid="teams-mention"
            >
              {tok.value}
            </span>
          );
        }
        return <Fragment key={i}>{tok.value}</Fragment>;
      })}
    </div>
  );
}

/**
 * Full cleaned Mail/Teams body view with collapsible quoted reply chain, signature,
 * legal/external disclaimer, and technical error dump blocks.
 */
export function CleanMessageBody({
  text,
  isEmail = false,
  isTeams = false,
  wide = false,
  testId = "source-text",
}: {
  text: string;
  isEmail?: boolean;
  isTeams?: boolean;
  wide?: boolean;
  testId?: string;
}) {
  const [showQuoted, setShowQuoted] = useState(false);
  const [showSig, setShowSig] = useState(false);
  const [showDisclaimer, setShowDisclaimer] = useState(false);
  const [showTech, setShowTech] = useState(false);

  const parsed = parseMessageParts(text, { isEmail, isTeams });
  const sigLines = parsed.signature ? parsed.signature.split("\n").filter((l) => l.trim()).length : 0;

  return (
    <div className="space-y-3">
      {parsed.main ? (
        <FormattedMessageText
          text={parsed.main}
          mentions={isTeams}
          className={cn("max-w-[68ch] text-fg/95", wide ? "text-[14px] leading-[23px]" : "text-[13px] leading-[21px]")}
          testId={testId}
        />
      ) : (
        <p className="text-[13px] text-muted" data-testid={testId}>
          No readable text.
        </p>
      )}

      {parsed.technical && (
        <div className="rounded-lg border border-border bg-surface/70" data-testid="message-technical-block">
          <button
            type="button"
            onClick={() => setShowTech((v) => !v)}
            aria-expanded={showTech}
            className="flex w-full items-center gap-1.5 px-3 py-2 text-left text-[12px] font-medium text-muted hover:text-fg cursor-pointer"
          >
            <ChevronRight className={cn("size-3.5 shrink-0 transition-transform", showTech && "rotate-90")} aria-hidden />
            <span>{showTech ? "Hide technical details" : "Technical details"}</span>
          </button>
          {showTech && (
            <pre className="max-h-60 overflow-x-auto border-t border-border px-3 py-2.5 font-mono text-[11.5px] leading-[17px] whitespace-pre-wrap break-all text-muted">
              {parsed.technical}
            </pre>
          )}
        </div>
      )}

      {(parsed.signature || parsed.quoted || parsed.disclaimer) && (
        <div className="space-y-2 pt-0.5">
          <div className="flex flex-wrap items-center gap-2">
            {parsed.quoted && (
              <button
                type="button"
                onClick={() => setShowQuoted((v) => !v)}
                aria-expanded={showQuoted}
                data-testid="toggle-quoted-message"
                className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-surface px-2.5 text-[12px] font-medium text-muted transition-colors hover:border-border-strong hover:text-fg cursor-pointer"
              >
                <ChevronRight className={cn("size-3 transition-transform", showQuoted && "rotate-90")} aria-hidden />
                {showQuoted ? "Hide quoted message" : "Show quoted message"}
              </button>
            )}
            {parsed.signature && (
              <button
                type="button"
                onClick={() => setShowSig((v) => !v)}
                aria-expanded={showSig}
                data-testid="toggle-signature"
                className="inline-flex h-7 items-center rounded-md px-2 text-[12px] text-muted hover:bg-hover hover:text-fg cursor-pointer"
              >
                {showSig ? "Hide signature" : `Show signature (${sigLines} ${sigLines === 1 ? "line" : "lines"})`}
              </button>
            )}
            {parsed.disclaimer && (
              <button
                type="button"
                onClick={() => setShowDisclaimer((v) => !v)}
                aria-expanded={showDisclaimer}
                data-testid="toggle-disclaimer"
                className="inline-flex h-7 items-center rounded-md px-2 text-[12px] text-muted hover:bg-hover hover:text-fg cursor-pointer"
              >
                {showDisclaimer ? "Hide notice" : "Legal / external notice"}
              </button>
            )}
          </div>

          {showSig && parsed.signature && (
            <div className="max-w-[68ch] whitespace-pre-wrap break-words rounded-lg border border-border/70 bg-surface/50 px-3 py-2 text-[12px] leading-[18px] text-muted">
              {parsed.signature}
            </div>
          )}

          {showQuoted && parsed.quoted && (
            <blockquote
              className="max-w-[68ch] border-l-2 border-border-strong pl-3 text-[12.5px] leading-[19px] text-muted"
              data-testid="quoted-message-body"
            >
              <FormattedMessageText text={parsed.quoted} mentions={isTeams} />
            </blockquote>
          )}

          {showDisclaimer && parsed.disclaimer && (
            <div
              className="max-w-[68ch] whitespace-pre-wrap break-words rounded-lg border border-border/60 bg-surface/40 px-3 py-2 text-[11.5px] leading-[17px] text-muted"
              data-testid="disclaimer-body"
            >
              {parsed.disclaimer}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function People({ label, people, fold = 2 }: { label: string; people: string[]; fold?: number }) {
  const [open, setOpen] = useState(false);
  if (people.length === 0) return null;
  const shown = open || people.length <= fold ? people : people.slice(0, fold);
  return (
    <div className="flex gap-1.5 text-[12px] leading-[18px]">
      <dt className="w-8 shrink-0 text-muted">{label}</dt>
      <dd className="min-w-0 break-words text-fg/85">
        {shown.join(", ")}
        {people.length > fold && (
          <button
            type="button"
            onClick={() => setOpen((v) => !v)}
            className="ml-1.5 text-muted underline decoration-border-strong underline-offset-2 hover:text-fg cursor-pointer"
            aria-expanded={open}
          >
            {open ? "fewer" : `${people.length - fold} more`}
          </button>
        )}
      </dd>
    </div>
  );
}

/** "Ross Smith <ross@x.com>" as its name and address; a bare address is both. */
function splitSender(from: string): { name: string; address: string } {
  const m = /^\s*"?([^"<]*?)"?\s*<([^>]+)>\s*$/.exec(from);
  if (m && m[1]) return { name: cleanSenderName(m[1]), address: m[2] };
  const addr = m?.[2] ?? from;
  if (/@/.test(addr)) return { name: cleanSenderName(addr), address: addr };
  return { name: cleanSenderName(from), address: "" };
}

/** A message's header as a mail app draws it: sender avatar and name, date on the right, To, Cc, and Subject under them. */
export function EmailHeader({
  fields,
  asOf,
  subject,
  listedAttachmentsCount = 0,
}: {
  fields: Record<string, string> | null | undefined;
  asOf?: string | null;
  subject?: string | null;
  listedAttachmentsCount?: number;
}) {
  const sentRaw = fields?.["row.sent_at"] ?? fields?.sent_at ?? fields?.["row.received_at"] ?? fields?.received_at ?? asOf ?? "";
  const sent = sentRaw ? formatDateTime(sentRaw) : "";
  const from = mailField(fields, "from");
  const who = from ? splitSender(from) : null;
  const attached = mailField(fields, "has_attachments") === "yes";
  const subj = (subject ?? mailField(fields, "subject")).trim();
  return (
    <div className="flex gap-3" data-testid="email-header">
      <span
        aria-hidden
        className="inline-flex size-8 shrink-0 items-center justify-center rounded-full border border-border bg-surface text-[11px] font-semibold text-muted"
      >
        {who ? senderInitials(who.name || who.address) : "?"}
      </span>
      <dl className="min-w-0 flex-1">
        <div className="flex items-baseline gap-3">
          <dt className="sr-only">From</dt>
          <dd
            className={cn("min-w-0 flex-1 truncate text-[13px] leading-[18px] font-semibold", !who && "font-normal text-muted")}
            title={from || undefined}
          >
            {who ? who.name : "Sender not captured"}
            {who?.address && who.address.toLowerCase() !== who.name.toLowerCase() && (
              <span className="ml-1.5 font-normal text-muted">{who.address}</span>
            )}
          </dd>
          {sent && (
            <>
              <dt className="sr-only">Date</dt>
              <dd className="shrink-0 text-[12px] leading-4 tabular-nums text-muted">{sent}</dd>
            </>
          )}
        </div>
        <div className="mt-1 space-y-0.5">
          <People label="To" people={mailList(fields, "to")} fold={3} />
          <People label="Cc" people={mailList(fields, "cc")} />
          {subj && !/^(?:email message|\(no subject\))$/i.test(subj) && (
            <div className="flex gap-1.5 text-[12px] leading-[18px]">
              <dt className="w-8 shrink-0 text-muted">Subj</dt>
              <dd className="min-w-0 break-words font-medium text-fg/90">{subj}</dd>
            </div>
          )}
          {(attached || listedAttachmentsCount > 0) && (
            <div className="flex items-center gap-1.5 pt-0.5 text-[12px] leading-[18px] text-muted">
              <dt className="sr-only">Attachments</dt>
              <Paperclip className="size-3.5" strokeWidth={1.8} aria-hidden />
              <dd>
                {listedAttachmentsCount > 0
                  ? `${plural(listedAttachmentsCount, "attachment")} listed alongside`
                  : "Attachments are in Outlook"}
              </dd>
            </div>
          )}
        </div>
      </dl>
    </div>
  );
}

/** Clean Teams message header: sender avatar (without "(Team chat)" in initials), channel/chat pill badge, and date. */
export function TeamsHeader({
  fields,
  asOf,
}: {
  fields: Record<string, string> | null | undefined;
  asOf?: string | null;
}) {
  const fromRaw =
    mailField(fields, "from") ||
    fieldLookup(fields, ["sender", "author", "from_name", "sender_name", "user_name"]);
  const sender = cleanSenderName(fromRaw);
  const channel = fieldLookup(fields, ["channel_name", "channel", "chat_topic", "chat_name", "team_name", "chat", "conversation_name"]);
  const sentRaw =
    fieldLookup(fields, ["sent_at", "created_at", "created_date_time", "timestamp", "recorded_at"]) || asOf || "";
  const sent = sentRaw ? formatDateTime(sentRaw) : "";

  return (
    <div className="flex items-center gap-3" data-testid="teams-header">
      <span
        aria-hidden
        className="inline-flex size-8 shrink-0 items-center justify-center rounded-full border border-border bg-surface text-[11px] font-semibold text-muted"
        data-testid="teams-avatar"
      >
        {senderInitials(fromRaw || sender)}
      </span>
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
          <span className="truncate text-[13px] font-semibold text-fg" title={fromRaw || undefined}>
            {sender || "Teams participant"}
          </span>
          {channel && (
            <span
              className="inline-flex max-w-[220px] truncate rounded-md border border-border bg-surface px-1.5 py-0.5 text-[11px] font-medium text-muted"
              data-testid="teams-channel-badge"
              title={channel}
            >
              {channel}
            </span>
          )}
        </div>
        {sent && <p className="text-[12px] tabular-nums text-muted">{sent}</p>}
      </div>
    </div>
  );
}

/** A field naming a record's number ("Order number", "PO number", "Invoice") opens that record
 *  (12-01 walk: "Order number PO100109" was plain text); any other value is its text. */
function fieldValue(label: string, value: string): ReactNode {
  return isIdColumn(label) ? <RecordCell value={value} kind={label.replace(/\s*(?:number|no\.?|#|id)$/i, "")} /> : value;
}

/** A record's fields as a properties sheet: label over value, two to a row where there is room; the cited ones marked. */
export function FieldGrid({ pairs, testId, highlight = 0, compact = false }: { pairs: [string, string][]; testId?: string; highlight?: number; compact?: boolean }) {
  if (compact)
    return (
      <dl className="space-y-px" data-testid={testId}>
        {pairs.map(([k, v], i) => (
          <div key={`${k}-${i}`} className="grid grid-cols-[minmax(0,124px)_minmax(0,1fr)] items-start gap-3 py-[5px]">
            <dt className="text-[12px] leading-4 text-muted">{k}</dt>
            <dd className="min-w-0 break-words [overflow-wrap:anywhere] text-[12px] leading-4 tabular-nums">{fieldValue(k, v)}</dd>
          </div>
        ))}
      </dl>
    );
  return (
    <dl className="grid grid-cols-1 overflow-hidden rounded-xl bg-bg shadow-lift sm:grid-cols-2" data-testid={testId}>
      {pairs.map(([k, v], i) => (
        <div
          key={`${k}-${i}`}
          className={cn(
            "relative min-w-0 border-b border-border px-4 py-2.5 sm:odd:border-r",
            i < highlight && "bg-[color-mix(in_srgb,var(--accent)_7%,transparent)]",
          )}
        >
          {i < highlight && <span className="absolute inset-y-2.5 left-0 w-[3px] rounded-r-[3px] bg-accent" aria-hidden />}
          <dt className="text-[12px] leading-4 text-muted">{k}</dt>
          <dd className="mt-0.5 break-words [overflow-wrap:anywhere] text-[13px] leading-5 font-medium tabular-nums">{fieldValue(k, v)}</dd>
        </div>
      ))}
    </dl>
  );
}

/** The Teams turn a message belongs to (optional until the generated types carry ``turn``). */
type TurnMessage = { handle: string; at?: string; text: string };
function turnOf(view: SourceView): TurnMessage[] {
  const t = (view as SourceView & { turn?: TurnMessage[] }).turn;
  return Array.isArray(t) ? t.filter((m) => m && typeof m.handle === "string" && typeof m.text === "string") : [];
}

/* ---------- Sage 300 / ERP human field dictionary, title synthesis & exact record links ---------- */

const GENERIC_RECORD_TITLE_RE =
  /^(?:email message|teams message|bc production|bc sandbox|open document|document|source|record|arobl|apobl|oeinvh|poporh|arcus|apven|oeordh|oeshih|oecrdh|apibh|aribh|sage open document|sage record|erp record|filemaker record|portal record)$/i;

/** True when a source's raw title is an unhelpful placeholder ("Open document", "AROBL", "Record", etc.). */
export function isGenericRecordTitle(t: string | null | undefined): boolean {
  const s = (t ?? "").trim();
  return !s || GENERIC_RECORD_TITLE_RE.test(s);
}

function safeDecode(raw: string): string {
  let out = raw;
  for (let i = 0; i < 2; i++) {
    try {
      const next = decodeURIComponent(out);
      if (next === out) break;
      out = next;
    } catch {
      break;
    }
  }
  return out;
}

function normErpKey(k: string): string {
  return k
    .replace(/^(?:row|custom_fields)\./i, "")
    .replace(/_x([0-9a-fA-F]{4})_/g, (_m, hex: string) => String.fromCharCode(parseInt(hex, 16)))
    .toLowerCase()
    .replace(/[^a-z0-9]/g, "");
}

/** Parse a composite ERP primary key like `"CUST01 | IN00000366"` into party code + document reference. */
export function parseCompositePk(raw: string | null | undefined): { partyCode: string | null; docRef: string | null } {
  const s = safeDecode(raw ?? "").trim();
  if (!s || !s.includes("|")) return { partyCode: null, docRef: null };
  const parts = s
    .split(/\s*\|\s*/)
    .map((p) => p.trim())
    .filter(Boolean);
  if (parts.length < 2) return { partyCode: null, docRef: null };
  const docIdx = parts.findIndex((p) => /^(?:IN|OR|SO|QT|PO|CN|CM|DN|DM)\d{3,}|^(?:BC|AO)[-_]?\d{4,}/i.test(p));
  if (docIdx >= 0) {
    const partyIdx = docIdx === 0 ? 1 : 0;
    return { partyCode: parts[partyIdx] || null, docRef: parts[docIdx] || null };
  }
  // Sage AROBL / APOBL default order: party code | document number
  return { partyCode: parts[0] || null, docRef: parts[1] || null };
}

const DOC_REF_EXTRACT_RE = /\b((?:IN|OR|SO|QT|PO|CN|CM|DN|DM)\d{4,12}|(?:BC|AO)[-_]?\d{4,7}[A-Z]?|PO[- ]\d{4,8}|SO[- ]\d{5,10}|TASK-\d+)\b/i;

function extractFromHandle(handle: string | null | undefined): {
  docRef: string | null;
  partyCode: string | null;
  tableHint: string | null;
} {
  const h = safeDecode(handle ?? "").trim();
  if (!h) return { docRef: null, partyCode: null, tableHint: null };
  const tableMatch =
    /(?:^|\/\/|\/|\.)(AROBL|APOBL|OEINVH|POPORH|ARCUS|APVEN|OEORDH|OESHIH|OECRDH|purchaseOrders|salesOrders|salesInvoices|purchaseInvoices|customers|vendors|items|app_purchase_order|app_sales_order|app_batch_record)(?:\/|$|\?)/i.exec(
      h,
    );
  const tableHint = tableMatch ? tableMatch[1].toLowerCase() : null;

  // JSON key in api:// handles, e.g. api://sage.arobl/{"idcust":"CUST01","idinvc":"IN00000366"}
  const jsonIdx = h.indexOf("{");
  if (jsonIdx >= 0) {
    const jsonEnd = h.lastIndexOf("}");
    if (jsonEnd > jsonIdx) {
      try {
        const parsed = JSON.parse(h.slice(jsonIdx, jsonEnd + 1)) as Record<string, unknown>;
        const byLow = new Map<string, string>();
        for (const [k, v] of Object.entries(parsed)) {
          if (v != null && String(v).trim()) byLow.set(normErpKey(k), String(v).trim());
        }
        const docRef =
          byLow.get("idinvc") ??
          byLow.get("docnbr") ??
          byLow.get("invnumber") ??
          byLow.get("ponumber") ??
          byLow.get("ordnumber") ??
          byLow.get("number") ??
          null;
        const partyCode = byLow.get("idcust") ?? byLow.get("idvend") ?? null;
        if (docRef || partyCode) return { docRef, partyCode, tableHint };
      } catch {
        // fall through
      }
    }
  }

  // Pipe-delimited composite key in handle, e.g. sage://AROBL/CUST01|IN00000366
  const lastSeg = h.split(/[/?#@]/).filter(Boolean).pop() ?? "";
  if (lastSeg.includes("|")) {
    const { partyCode, docRef } = parseCompositePk(lastSeg);
    if (docRef || partyCode) return { docRef, partyCode, tableHint };
  }

  const m = DOC_REF_EXTRACT_RE.exec(h);
  return { docRef: m ? m[1].replace(/\s+/g, "") : null, partyCode: null, tableHint };
}

export interface RecordIdentity {
  docRef: string | null;
  poRef: string | null;
  party: string | null;
  partyCode: string | null;
  kindLabel: string | null;
  isVendorTable: boolean;
  title: string | null;
  onPremSystem: "Sage 300" | "FileMaker" | null;
}

function cleanScalarField(v: unknown): string {
  if (v == null) return "";
  const s = String(v)
    .replace(/_x([0-9a-fA-F]{4})_/g, (_m, hex: string) => String.fromCharCode(parseInt(hex, 16)))
    .trim();
  if (!s || /^(?:null|none|undefined|\[\s*\]|\{\s*\}|\*+\s*new\s*\*+)$/i.test(s)) return "";
  if (/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(s.replace(/^\{|\}$/g, ""))) return "";
  return s;
}

/** Extract clean document reference, counterparty, record kind, and executive title from fields + handle. */
export function extractRecordIdentity(params: {
  handle?: string | null;
  system?: string | null;
  label?: string | null;
  title?: string | null;
  who?: string | null;
  fields?: Record<string, unknown> | null;
}): RecordIdentity {
  const handle = (params.handle ?? "").trim();
  const sysRaw = (params.system ?? "").trim();
  const lowHandle = handle.toLowerCase();
  const onPremSystem: "Sage 300" | "FileMaker" | null =
    sysRaw === "Sage" || lowHandle.startsWith("sage://") || lowHandle.startsWith("api://sage.")
      ? "Sage 300"
      : sysRaw === "FileMaker" || lowHandle.startsWith("filemaker://") || lowHandle.startsWith("fm://") || lowHandle.startsWith("api://fm.")
        ? "FileMaker"
        : null;

  const byNorm = new Map<string, string>();
  if (params.fields && typeof params.fields === "object") {
    for (const [k, v] of Object.entries(params.fields)) {
      const cleaned = cleanScalarField(v);
      if (!cleaned) continue;
      const nk = normErpKey(k);
      if (nk && !byNorm.has(nk)) byNorm.set(nk, cleaned);
    }
  }

  const pickKeys = (keys: string[]): string | null => {
    for (const k of keys) {
      const hit = byNorm.get(k);
      if (hit) return hit;
    }
    return null;
  };

  const fromHandle = extractFromHandle(handle);
  const pkVal = byNorm.get("pk") ?? "";
  const fromPk = parseCompositePk(pkVal);
  const fromTitlePk = !pkVal && params.title?.includes("|") ? parseCompositePk(params.title) : { partyCode: null, docRef: null };

  const isVendorTable = Boolean(
    fromHandle.tableHint && /^(?:apobl|apven|poporh|purchaseorders|purchaseinvoices|vendors|app_purchase_order)$/.test(fromHandle.tableHint) ||
      byNorm.has("idvend") ||
      byNorm.has("vendname") ||
      byNorm.has("vendorname") ||
      byNorm.has("buyfromvendorname"),
  );

  const invoiceNum = pickKeys(["idinvc", "docnbr", "invnumber", "invoicenumber", "invoiceno"]);
  const poNum = pickKeys(["ponumber", "custpo", "ponum", "fmponumber", "portalponumber", "purchaseordernumber"]);
  const orderNum = pickKeys(["ordnumber", "ordernumber", "orderno", "sonumber", "salesordernumber"]);
  const genericNum = pickKeys(["number", "no", "documentnumber", "documentno", "docnum", "aocode", "batchnumber", "batchname", "lotnumber", "taskid", "code"]);

  const docRef = invoiceNum ?? orderNum ?? poNum ?? genericNum ?? fromPk.docRef ?? fromTitlePk.docRef ?? fromHandle.docRef ?? null;

  const partyName = pickKeys([
    "namcust",
    "customername",
    "selltocustomername",
    "bilname",
    "vendname",
    "vendorname",
    "buyfromvendorname",
    "suppliername",
    "paytoname",
    "displayname",
    "name",
  ]);
  const partyCode =
    pickKeys(["idcust", "customercode", "customernumber", "idvend", "vendorcode", "vendornumber"]) ??
    fromPk.partyCode ??
    fromTitlePk.partyCode ??
    fromHandle.partyCode ??
    null;
  const rawWho = cleanScalarField(params.who);
  const party = partyName ?? (rawWho || null) ?? partyCode ?? null;

  const rawKind = recordKind(handle, params.label ?? undefined);
  const hint = fromHandle.tableHint ?? "";
  let kindLabel: string | null = null;
  if (
    invoiceNum ||
    /^(?:arobl|apobl|oeinvh|salesinvoices|purchaseinvoices)$/.test(hint) ||
    (docRef && /^IN\d/i.test(docRef))
  ) {
    kindLabel = "Invoice";
  } else if (
    /^(?:poporh|purchaseorders|app_purchase_order)$/.test(hint) ||
    (docRef && /^PO[- ]?\d/i.test(docRef)) ||
    rawKind === "Purchase order"
  ) {
    kindLabel = "PO";
  } else if (
    /^(?:oeordh|salesorders|app_sales_order)$/.test(hint) ||
    (docRef && /^(?:OR|SO)[- ]?\d/i.test(docRef)) ||
    rawKind === "Customer order"
  ) {
    kindLabel = "Sales order";
  } else if (docRef && /^QT\d/i.test(docRef)) {
    kindLabel = "Quote";
  } else if (/^(?:oecrdh)$/.test(hint) || (docRef && /^(?:CN|CM)\d/i.test(docRef))) {
    kindLabel = "Credit memo";
  } else if (/^(?:arcus|customers)$/.test(hint)) {
    kindLabel = "Customer";
  } else if (/^(?:apven|vendors)$/.test(hint)) {
    kindLabel = "Supplier";
  } else if (rawKind && !isGenericRecordTitle(rawKind)) {
    kindLabel = fixBrokenSingular(rawKind);
  }

  const poRef =
    kindLabel === "PO" && docRef
      ? docRef
      : poNum && !invoiceNum
        ? poNum
        : docRef && /^PO[- ]?\d/i.test(docRef)
          ? docRef
          : null;

  let synthesizedTitle: string | null = null;
  if (docRef) {
    let head = docRef;
    if (kindLabel === "Invoice") {
      head = /^invoice\b/i.test(docRef) ? docRef : `Invoice ${docRef}`;
    } else if (kindLabel === "PO") {
      head = /^po\b/i.test(docRef) || /^po\d/i.test(docRef) ? docRef : `PO ${docRef}`;
    } else if (kindLabel && !docRef.toLowerCase().startsWith(kindLabel.toLowerCase())) {
      head = `${kindLabel} ${docRef}`;
    }
    const showParty = party && party.toLowerCase() !== docRef.toLowerCase() && !head.toLowerCase().includes(party.toLowerCase());
    synthesizedTitle = showParty ? `${head} · ${party}` : head;
  } else if (party) {
    synthesizedTitle = kindLabel && !party.toLowerCase().includes(kindLabel.toLowerCase()) ? `${kindLabel} · ${party}` : party;
  }

  return {
    docRef,
    poRef,
    party,
    partyCode,
    kindLabel,
    isVendorTable,
    title: synthesizedTitle,
    onPremSystem,
  };
}

/**
 * Compute an ALWAYS-clickable Workbench route for any record handle + extracted identity:
 * - PO records -> `/po/<po>`
 * - Records with an extracted document ref (e.g. `IN00000366`, `OR1000152752`, `QT...`) -> `/ask?find=<ref>` (search opens on it)
 * - Anything else -> `/source?handle=<encoded>`
 */
export function exactRecordHref(
  handle: string | null | undefined,
  identity?: Pick<RecordIdentity, "docRef" | "poRef" | "kindLabel"> | null,
): string | null {
  const h = (handle ?? "").trim();
  if (!h) return null;
  const id = identity ?? extractRecordIdentity({ handle: h });
  if (id.poRef && (id.kindLabel === "PO" || /^PO[- ]?\d/i.test(id.poRef))) {
    return `/po/${encodeURIComponent(id.poRef.replace(/\s+/g, ""))}`;
  }
  if (id.docRef) {
    return `/ask?find=${encodeURIComponent(id.docRef)}`;
  }
  return `/source?handle=${encodeURIComponent(h)}`;
}

/** Plain-English external link label for a source system. */
export function externalLinkLabel(system: string | null | undefined, extUrl?: string | null, override?: string | null): string {
  if (override && override.trim()) return override.trim();
  const isOneDrive = Boolean(extUrl && /-my\.sharepoint\.com/i.test(extUrl));
  if (system === "Email" || system === "Mail") return "Open in Outlook";
  if (system === "Teams") return "Open in Teams";
  if (system === "Calendar") return "Open in Outlook Calendar";
  if (system === "BC" || system === "Business Central") return "Open in Business Central";
  if (system === "Portal") return "Open in Portal";
  if (system === "MC" || system === "Mission Control") return "Open in Mission Control";
  if (system === "Planner") return "Open in Planner";
  if (system === "File" || system === "SharePoint") return isOneDrive ? "Open in OneDrive" : "Open in SharePoint";
  return system ? `Open in ${system}` : "Open original";
}

type ErpFieldKind = "id" | "party" | "party_code" | "money_hc" | "money_tc" | "money" | "date" | "bool_paid" | "currency" | "rate" | "text" | "pk";

interface ErpFieldSpec {
  label: string;
  mergedLabel?: string;
  group?: string;
  side?: "hc" | "tc";
  priority: number;
  kind: ErpFieldKind;
  suppressZero?: boolean;
}

const ERP_FIELD_DICT: Record<string, ErpFieldSpec> = {
  // Document identifiers
  idinvc: { label: "Invoice #", priority: 10, kind: "id" },
  docnbr: { label: "Invoice #", priority: 10, kind: "id" },
  invnumber: { label: "Invoice #", priority: 10, kind: "id" },
  invoicenumber: { label: "Invoice #", priority: 10, kind: "id" },
  invoiceno: { label: "Invoice #", priority: 10, kind: "id" },
  ponumber: { label: "PO #", priority: 12, kind: "id" },
  custpo: { label: "PO #", priority: 12, kind: "id" },
  ponum: { label: "PO #", priority: 12, kind: "id" },
  purchaseordernumber: { label: "PO #", priority: 12, kind: "id" },
  fmponumber: { label: "PO #", priority: 12, kind: "id" },
  portalponumber: { label: "PO #", priority: 12, kind: "id" },
  custpocode: { label: "PO #", priority: 12, kind: "id" },
  ordnumber: { label: "Order #", priority: 14, kind: "id" },
  ordernumber: { label: "Order #", priority: 14, kind: "id" },
  orderno: { label: "Order #", priority: 14, kind: "id" },
  sonumber: { label: "Order #", priority: 14, kind: "id" },
  salesordernumber: { label: "Order #", priority: 14, kind: "id" },

  // Parties
  namcust: { label: "Customer", priority: 20, kind: "party" },
  customername: { label: "Customer", priority: 20, kind: "party" },
  selltocustomername: { label: "Customer", priority: 20, kind: "party" },
  bilname: { label: "Customer", priority: 20, kind: "party" },
  idcust: { label: "Customer code", priority: 22, kind: "party_code" },
  customercode: { label: "Customer code", priority: 22, kind: "party_code" },
  customernumber: { label: "Customer code", priority: 22, kind: "party_code" },
  customerno: { label: "Customer code", priority: 22, kind: "party_code" },
  vendname: { label: "Supplier", priority: 24, kind: "party" },
  vendorname: { label: "Supplier", priority: 24, kind: "party" },
  buyfromvendorname: { label: "Supplier", priority: 24, kind: "party" },
  suppliername: { label: "Supplier", priority: 24, kind: "party" },
  paytoname: { label: "Supplier", priority: 24, kind: "party" },
  idvend: { label: "Supplier code", priority: 26, kind: "party_code" },
  vendorcode: { label: "Supplier code", priority: 26, kind: "party_code" },
  vendornumber: { label: "Supplier code", priority: 26, kind: "party_code" },
  vendorno: { label: "Supplier code", priority: 26, kind: "party_code" },
  suppliercode: { label: "Supplier code", priority: 26, kind: "party_code" },

  // Status / paid
  swpaid: { label: "Paid", priority: 32, kind: "bool_paid" },

  // Primary Sage 300 amounts (functional HC vs document TC)
  amtinvhc: { label: "Invoice total (CAD / functional)", mergedLabel: "Invoice total", group: "amtinv", side: "hc", priority: 40, kind: "money_hc" },
  amtinvtc: { label: "Invoice total (doc currency)", mergedLabel: "Invoice total", group: "amtinv", side: "tc", priority: 41, kind: "money_tc" },
  amtduehc: { label: "Amount due (CAD / functional)", mergedLabel: "Amount due", group: "amtdue", side: "hc", priority: 42, kind: "money_hc" },
  amtduetc: { label: "Amount due (doc currency)", mergedLabel: "Amount due", group: "amtdue", side: "tc", priority: 43, kind: "money_tc" },
  amtbase1hc: { label: "Subtotal (CAD / functional)", mergedLabel: "Subtotal", group: "amtbase1", side: "hc", priority: 44, kind: "money_hc" },
  amtbase1tc: { label: "Subtotal (doc currency)", mergedLabel: "Subtotal", group: "amtbase1", side: "tc", priority: 45, kind: "money_tc" },
  amttax1hc: { label: "Tax (CAD / functional)", mergedLabel: "Tax", group: "amttax1", side: "hc", priority: 46, kind: "money_hc" },
  amttax1tc: { label: "Tax (doc currency)", mergedLabel: "Tax", group: "amttax1", side: "tc", priority: 47, kind: "money_tc" },
  amtdischc: { label: "Discount (CAD / functional)", mergedLabel: "Discount", group: "amtdisc", side: "hc", priority: 48, kind: "money_hc", suppressZero: true },
  amtdisctc: { label: "Discount (doc currency)", mergedLabel: "Discount", group: "amtdisc", side: "tc", priority: 49, kind: "money_tc", suppressZero: true },
  amtadjhc: { label: "Adjustments (CAD / functional)", mergedLabel: "Adjustments", group: "amtadj", side: "hc", priority: 50, kind: "money_hc", suppressZero: true },
  amtadjtc: { label: "Adjustments (doc currency)", mergedLabel: "Adjustments", group: "amtadj", side: "tc", priority: 51, kind: "money_tc", suppressZero: true },
  amtpymhc: { label: "Payments (CAD / functional)", mergedLabel: "Payments", group: "amtpym", side: "hc", priority: 52, kind: "money_hc", suppressZero: true },
  amtpymtc: { label: "Payments (doc currency)", mergedLabel: "Payments", group: "amtpym", side: "tc", priority: 53, kind: "money_tc", suppressZero: true },
  amtrmnghc: { label: "Remaining balance (CAD / functional)", mergedLabel: "Remaining balance", group: "amtrmng", side: "hc", priority: 43, kind: "money_hc" },
  amtrmngtc: { label: "Remaining balance (doc currency)", mergedLabel: "Remaining balance", group: "amtrmng", side: "tc", priority: 43, kind: "money_tc" },
  invnetwtx: { label: "Invoice total", priority: 40, kind: "money" },
  invnetnotx: { label: "Subtotal", priority: 44, kind: "money" },
  invsubtot: { label: "Subtotal", priority: 44, kind: "money" },
  invtaxtot: { label: "Tax", priority: 46, kind: "money" },
  invdisc: { label: "Discount", priority: 48, kind: "money", suppressZero: true },
  invitmtot: { label: "Items total", priority: 50, kind: "money" },
  invmisc: { label: "Misc charges", priority: 51, kind: "money", suppressZero: true },

  // Currency & exchange rate
  codecurn: { label: "Currency", priority: 60, kind: "currency" },
  currcode: { label: "Currency", priority: 60, kind: "currency" },
  currency: { label: "Currency", priority: 60, kind: "currency" },
  currencycode: { label: "Currency", priority: 60, kind: "currency" },
  insourcurr: { label: "Currency", priority: 60, kind: "currency" },
  exchratehc: { label: "Exchange rate", priority: 62, kind: "rate" },
  exchrate: { label: "Exchange rate", priority: 62, kind: "rate" },
  rate: { label: "Exchange rate", priority: 62, kind: "rate" },
  exchangerate: { label: "Exchange rate", priority: 62, kind: "rate" },

  // Dates
  dateinvc: { label: "Invoice date", priority: 70, kind: "date" },
  datedoc: { label: "Invoice date", priority: 70, kind: "date" },
  docdate: { label: "Invoice date", priority: 70, kind: "date" },
  invdate: { label: "Invoice date", priority: 70, kind: "date" },
  invoicedate: { label: "Invoice date", priority: 70, kind: "date" },
  datedue: { label: "Due date", priority: 72, kind: "date" },
  duedate: { label: "Due date", priority: 72, kind: "date" },
  orddate: { label: "Order date", priority: 74, kind: "date" },
  orderdate: { label: "Order date", priority: 74, kind: "date" },
  shipdate: { label: "Ship date", priority: 75, kind: "date" },
  shipmentdate: { label: "Ship date", priority: 75, kind: "date" },
  datebus: { label: "Business date", priority: 76, kind: "date" },
  datepaid: { label: "Paid date", priority: 77, kind: "date" },
  paiddate: { label: "Paid date", priority: 77, kind: "date" },
  datedisc: { label: "Discount date", priority: 78, kind: "date" },
  postingdate: { label: "Posting date", priority: 79, kind: "date" },

  // Description & terms
  textdesc: { label: "Description", priority: 80, kind: "text" },
  desc: { label: "Description", priority: 80, kind: "text" },
  description: { label: "Description", priority: 80, kind: "text" },
  terms: { label: "Terms", priority: 82, kind: "text" },
  termsdesc: { label: "Terms", priority: 82, kind: "text" },
  codeterm: { label: "Terms", priority: 82, kind: "text" },
  paymentterms: { label: "Terms", priority: 82, kind: "text" },
  reference: { label: "Reference", priority: 84, kind: "text" },
  idref: { label: "Reference", priority: 84, kind: "text" },
  shipvia: { label: "Ship via", priority: 86, kind: "text" },
  location: { label: "Location", priority: 87, kind: "text" },

  // Demoted composite primary key
  pk: { label: "Record key", priority: 99, kind: "pk" },
};

function lookupErpSpec(nk: string): ErpFieldSpec | null {
  if (ERP_FIELD_DICT[nk]) return ERP_FIELD_DICT[nk];
  const baseBucket = /^amtbase([2-9])(hc|tc)$/.exec(nk);
  if (baseBucket) {
    const n = baseBucket[1];
    const side = baseBucket[2] as "hc" | "tc";
    return {
      label: side === "hc" ? `Subtotal ${n} (CAD / functional)` : `Subtotal ${n} (doc currency)`,
      mergedLabel: `Subtotal ${n}`,
      group: `amtbase${n}`,
      side,
      priority: 54 + Number(n),
      kind: side === "hc" ? "money_hc" : "money_tc",
      suppressZero: true,
    };
  }
  const taxBucket = /^amttax([2-9])(hc|tc)$/.exec(nk);
  if (taxBucket) {
    const n = taxBucket[1];
    const side = taxBucket[2] as "hc" | "tc";
    return {
      label: side === "hc" ? `Tax ${n} (CAD / functional)` : `Tax ${n} (doc currency)`,
      mergedLabel: `Tax ${n}`,
      group: `amttax${n}`,
      side,
      priority: 56 + Number(n),
      kind: side === "hc" ? "money_hc" : "money_tc",
      suppressZero: true,
    };
  }
  return null;
}

/** Map a raw ERP column name to its plain-English label when known. */
export function humanizeErpColumnLabel(rawKey: string): string | null {
  const spec = lookupErpSpec(normErpKey(rawKey));
  return spec ? spec.label : null;
}

const ALWAYS_RAW_ERP_KEY_RE =
  /^(?:audt|cnt|sw(?!paid$)|versionid$|batchid$|entryid$|rowid$|recordid$|idtrx$|trxtype$|trxtypetxt$|idgrp$|idacctset$|idnatacct$|idtaxauth\d*$|codetaxgrp$|taxclass\d*$|taxstts\d*$|rtgapplyto$|datepost$|fiscyr$|fiscper$|yrfisc$|perfisc$|srceappl$|srcetype$|values$|dayendnum$|autotaxcal$|disamtover$|discavail$|hasrtg$|lastpost$|postinv$|invuniq$|orduniq$|ordlines$|inprgflag$|onhold$|prpttype$|gotolinenu$|sessiondate$|codecurnrc$|ratetype$|ratedate$|rateoper$|ratespread$|origrate$)/;

const TECHNICAL_ERP_KEY_RE =
  /^(?:amt|audt|cnt|sw|idinvc$|docnbr$|invnumber$|idcust$|namcust$|idvend$|vendname$|dateinvc$|datedoc$|datedue$|codecurn$|currcode$|exchrate|textdesc$|pk$|versionid$|batchid$)/;

const ZERO_SUPPRESS_ERP_KEY_RE =
  /^(?:amtbase[2-9]|amttax[2-9]|amtdisc|amtadj|amtpym|amtppd|amtrtg|amtwroff|amtround|amtwht|amttxbl[2-9]|amtntxbl|amttxex|amttaxw|amtbase0|amttax0)/;

function isZeroNumeric(val: string): boolean {
  const s = val.replace(/[,$\s]/g, "").trim();
  return /^-?0(?:\.0+)?$/.test(s);
}

function formatErpDateValue(raw: string): string | null {
  const s = raw.trim();
  if (!s || /^0+$/.test(s) || isUnsetDate(s)) return null;
  const compact = /^(19\d{2}|20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])$/.exec(s);
  if (compact) return `${compact[1]}-${compact[2]}-${compact[3]}`;
  const iso = /^(\d{4}-\d{2}-\d{2})(?:T00:00:00(?:\.0+)?(?:Z|[+-]\d{2}:?\d{2})?)?$/.exec(s);
  if (iso) return iso[1];
  return s;
}

function formatErpMoneyValue(raw: string, currency?: string): string {
  const cleaned = raw.replace(/,/g, "").trim();
  if (!/^-?\d+(?:\.\d+)?$/.test(cleaned)) return raw;
  const num = Number(cleaned);
  if (!Number.isFinite(num)) return raw;
  const neg = num < 0;
  const absFormatted = Math.abs(num).toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
  const cur = currency ? currencyCode(currency) : "";
  const sym =
    cur === "EUR"
      ? "€"
      : cur === "GBP"
        ? "£"
        : !cur || cur === "CAD" || cur === "USD" || cur === "AUD" || cur === "NZD"
          ? "$"
          : "";
  if (cur) return `${cur} ${neg ? "-" : ""}${sym}${absFormatted}`;
  return `${neg ? "-" : ""}$${absFormatted}`;
}

/** Extract clean scalar `[key, value]` entries from a raw `SourceView.fields` map without losing ERP identifiers like `idinvc`. */
export function extractScalarFieldPairs(fields: Record<string, unknown> | null | undefined): [string, string][] {
  if (!fields || typeof fields !== "object" || Array.isArray(fields)) return [];
  const out: [string, string][] = [];
  for (const [k, v] of Object.entries(fields)) {
    if (v == null) continue;
    if (typeof v !== "string" && typeof v !== "number" && typeof v !== "boolean") continue;
    if (/(?:^row\.@|@odata|etag|hash|token|^custom_fields\.source$|^row\.mailbox$|^mailbox$)/i.test(k)) continue;
    const s = cleanScalarField(v);
    if (!s || isUnsetDate(s)) continue;
    if (/^c[a-z0-9]{20,}$/.test(s) || /^[\[{][\s\S]*[\]}]$/.test(s)) continue;
    out.push([k, s]);
  }
  return out;
}

export interface SplitRecordFields {
  summary: [string, string][];
  raw: [string, string][];
}

/**
 * Separate executive human-readable fields from zero-value secondary ERP buckets & internal audit/flag columns:
 * - Maps Sage 300 (`AROBL`/`APOBL`/`OEINVH`/`POPORH`/`ARCUS`/`APVEN`) & ERP columns to plain-English labels in priority order
 * - Formats money cleanly (`$64,103.36` / `CAD $64,103.36`) and collapses identical functional (HC) & document (TC) amounts
 * - Formats 8-digit Sage dates (`20260415` -> `2026-04-15`) and `swpaid` (`1` -> `Yes`, `0` -> `No`)
 * - Extracts `Invoice #` & `Customer code` / `Vendor code` from composite `Pk: CUST01 | IN00000366` and demotes `Record key`
 * - Tucks zero-value secondary buckets (`amtbase2..5*`, `amttax2..5*`, `amtdisc*`, `amtadj*`, `amtpym*`) and internal audit/flag
 *   columns (`audt*`, `cnt*`, `sw*` other than `swpaid`, `version_id`, `batch_id`) into `raw`
 */
export function splitSummaryAndRawFields(
  pairs: [string, string][],
  opts?: { system?: string | null; handle?: string | null },
): SplitRecordFields {
  if (!pairs.length) return { summary: [], raw: [] };

  // Detect document currency and vendor-vs-customer context across all pairs
  let docCurrency = "";
  let isVendor = Boolean(
    opts?.handle && /(?:apobl|apven|poporh|purchaseorders|purchaseinvoices|vendors|app_purchase_order)/i.test(opts.handle),
  );
  for (const [k, v] of pairs) {
    const nk = normErpKey(k);
    const val = cleanScalarField(v);
    if (!val) continue;
    if (/^(?:codecurn|currcode|currency|currencycode|insourcurr)$/.test(nk)) {
      const code = currencyCode(val);
      if (/^[A-Z]{3}$/.test(code)) docCurrency = code;
    }
    if (/^(?:idvend|vendname|vendorname|buyfromvendorname|suppliername)$/.test(nk)) {
      isVendor = true;
    }
  }

  type PendingItem = {
    rawKey: string;
    normKey: string;
    label: string;
    value: string;
    priority: number;
    idx: number;
    spec: ErpFieldSpec | null;
    rawVal: string;
  };

  const pending: PendingItem[] = [];
  const rawBucket: [string, string][] = [];
  let pkValue = "";

  pairs.forEach(([origKey, origVal], idx) => {
    const rawKey = String(origKey).trim();
    const rawVal = cleanScalarField(origVal);
    if (!rawKey || !rawVal) return;

    const nk = normErpKey(rawKey);
    const spec = lookupErpSpec(nk);

    // Always-raw internal ERP columns (audit, counters, non-paid switches, version/batch IDs)
    if (!spec && ALWAYS_RAW_ERP_KEY_RE.test(nk)) {
      rawBucket.push([rawKey, rawVal]);
      return;
    }

    // Zero-value secondary buckets (amtbase2..5*, amttax2..5*, amtdisc*, amtadj*, amtpym*, etc.)
    if ((spec?.suppressZero || ZERO_SUPPRESS_ERP_KEY_RE.test(nk)) && isZeroNumeric(rawVal)) {
      rawBucket.push([rawKey, rawVal]);
      return;
    }

    if (spec) {
      if (spec.kind === "pk") {
        pkValue = rawVal;
        pending.push({ rawKey, normKey: nk, label: spec.label, value: rawVal, priority: spec.priority, idx, spec, rawVal });
        return;
      }
      if (spec.kind === "date") {
        const formatted = formatErpDateValue(rawVal);
        if (!formatted) {
          rawBucket.push([rawKey, rawVal]);
          return;
        }
        pending.push({ rawKey, normKey: nk, label: spec.label, value: formatted, priority: spec.priority, idx, spec, rawVal });
        return;
      }
      if (spec.kind === "bool_paid") {
        const paid = /^(?:1|true|yes|y)$/i.test(rawVal) ? "Yes" : /^(?:0|false|no|n)$/i.test(rawVal) ? "No" : rawVal;
        pending.push({ rawKey, normKey: nk, label: spec.label, value: paid, priority: spec.priority, idx, spec, rawVal });
        return;
      }
      if (spec.kind === "currency") {
        const code = currencyCode(rawVal);
        pending.push({ rawKey, normKey: nk, label: spec.label, value: code || rawVal, priority: spec.priority, idx, spec, rawVal });
        return;
      }
      if (spec.kind === "rate") {
        const cleanedRate = /^-?\d+\.\d+$/.test(rawVal) ? rawVal.replace(/(\.\d*?[1-9])0+$/, "$1").replace(/\.0+$/, "") : rawVal;
        pending.push({ rawKey, normKey: nk, label: spec.label, value: cleanedRate, priority: spec.priority, idx, spec, rawVal });
        return;
      }
      if (spec.kind === "money") {
        const formatted = formatErpMoneyValue(rawVal, docCurrency);
        pending.push({ rawKey, normKey: nk, label: spec.label, value: formatted, priority: spec.priority, idx, spec, rawVal });
        return;
      }
      // money_hc / money_tc handled in HC/TC collapse pass below
      pending.push({ rawKey, normKey: nk, label: spec.label, value: rawVal, priority: spec.priority, idx, spec, rawVal });
      return;
    }

    // Non-dictionary fields: tuck Sage/ERP raw technical columns (amt*, basetax*, arversion,
    // codeslsp*, codetax*, curoper, dateasof*, dateprcs, daterate, zero-valued buckets, etc.)
    // into the collapsed "All raw ERP fields" section so the summary stays crisp and readable.
    const looksRawSageColumn =
      /^(?:amt|basetax|arversion|apversion|oeversion|poversion|icversion|codeslsp|codetax|curoper|curtype|dateasof|dateprcs|daterate|datebus|datelast|idacct|idship|idtax|txbase|taxbase|sw|cnt|audt|fisc|srce|orig|rate|pym|disc|adj|rtg|wht|invuniq|orduniq|shiuniq|porhseq|pordseq|rvhseq)[a-z0-9]*$/.test(
        nk,
      ) ||
      (opts?.system === "Sage" && !/[_\s-]/.test(rawKey) && /^[a-z0-9]+$/i.test(rawKey) && (isZeroNumeric(rawVal) || rawKey === rawKey.toLowerCase()));
    if (looksRawSageColumn) {
      rawBucket.push([rawKey, rawVal]);
      return;
    }
    const cleanNonDictLabel = /[._]|[a-z][A-Z]/.test(rawKey) ? fieldLabel(rawKey) : rawKey;
    pending.push({ rawKey, normKey: nk, label: cleanNonDictLabel, value: rawVal, priority: 90, idx, spec: null, rawVal });
  });

  // Group HC/TC pairs so identical functional & document currency rows collapse into one clean amount
  const hcTcGroups = new Map<string, { hc?: PendingItem; tc?: PendingItem }>();
  for (const item of pending) {
    if (item.spec?.group && item.spec.side) {
      const g = hcTcGroups.get(item.spec.group) ?? {};
      g[item.spec.side] = item;
      hcTcGroups.set(item.spec.group, g);
    }
  }

  const resolved: { label: string; value: string; priority: number; idx: number }[] = [];
  const consumedGroups = new Set<string>();

  for (const item of pending) {
    const group = item.spec?.group;
    if (group && item.spec?.side) {
      if (consumedGroups.has(group)) continue;
      const pair = hcTcGroups.get(group)!;
      if (pair.hc && pair.tc) {
        const hcNum = Number(pair.hc.rawVal.replace(/,/g, ""));
        const tcNum = Number(pair.tc.rawVal.replace(/,/g, ""));
        if (Number.isFinite(hcNum) && Number.isFinite(tcNum) && Math.abs(hcNum - tcNum) < 0.0001) {
          consumedGroups.add(group);
          resolved.push({
            label: pair.hc.spec?.mergedLabel ?? pair.hc.label,
            value: formatErpMoneyValue(pair.hc.rawVal, docCurrency),
            priority: Math.min(pair.hc.priority, pair.tc.priority),
            idx: Math.min(pair.hc.idx, pair.tc.idx),
          });
          // Preserve collapsed TC raw column in raw ERP details for auditability
          rawBucket.push([pair.tc.rawKey, pair.tc.rawVal]);
          continue;
        }
        // Different functional vs document currency amounts: show both with accurate currencies
        consumedGroups.add(group);
        resolved.push({
          label: pair.hc.label,
          value: formatErpMoneyValue(pair.hc.rawVal, "CAD"),
          priority: pair.hc.priority,
          idx: pair.hc.idx,
        });
        resolved.push({
          label: pair.tc.label,
          value: formatErpMoneyValue(pair.tc.rawVal, docCurrency),
          priority: pair.tc.priority,
          idx: pair.tc.idx,
        });
        continue;
      }
      // Single side only (only HC or only TC present)
      consumedGroups.add(group);
      const cur = item.spec.side === "tc" ? docCurrency : docCurrency === "CAD" ? "CAD" : "";
      resolved.push({
        label: item.label,
        value: formatErpMoneyValue(item.rawVal, cur),
        priority: item.priority,
        idx: item.idx,
      });
      continue;
    }
    resolved.push({ label: item.label, value: item.value, priority: item.priority, idx: item.idx });
  }

  // Synthesize Invoice # / PO # / Order # and Customer / Vendor code from composite Pk when not explicitly present
  if (pkValue) {
    const { partyCode, docRef } = parseCompositePk(pkValue);
    const hasDocRow = resolved.some((r) => /^(?:Invoice #|PO #|Order #|Quote #)$/i.test(r.label));
    if (docRef && !hasDocRow) {
      const docLabel = /^PO[- ]?\d/i.test(docRef)
        ? "PO #"
        : /^(?:OR|SO)[- ]?\d/i.test(docRef)
          ? "Order #"
          : /^QT\d/i.test(docRef)
            ? "Quote #"
            : "Invoice #";
      resolved.push({ label: docLabel, value: docRef, priority: 10, idx: -2 });
    }
    const hasPartyCodeRow = resolved.some((r) => /^(?:Customer code|Supplier code)$/i.test(r.label));
    if (partyCode && !hasPartyCodeRow) {
      resolved.push({ label: isVendor ? "Supplier code" : "Customer code", value: partyCode, priority: 22, idx: -1 });
    }
  }

  resolved.sort((a, b) => a.priority - b.priority || a.idx - b.idx);

  // Deduplicate identical label+value pairs
  const seenSummary = new Set<string>();
  const summary: [string, string][] = [];
  for (const r of resolved) {
    const key = `${r.label.toLowerCase()}::${r.value.toLowerCase()}`;
    if (seenSummary.has(key)) continue;
    seenSummary.add(key);
    summary.push([r.label, r.value]);
  }

  const seenRaw = new Set<string>();
  const raw: [string, string][] = [];
  for (const [k, v] of rawBucket) {
    const key = `${k.toLowerCase()}::${v.toLowerCase()}`;
    if (seenRaw.has(key)) continue;
    seenRaw.add(key);
    raw.push([k, v]);
  }

  return { summary, raw };
}

/** A source's title as a reader names it: the subject, "Email from X, date", "Invoice IN00000366 · CUST01", or "PO 106001 · Vendor". */
export function sourceTitle(view: SourceView): string {
  const f = view.fields ?? {};
  if (view.system === "Email") {
    const subject = mailField(f, "subject") || view.title;
    if (!isGenericRecordTitle(subject)) return subject!;
    const from = cleanSenderName(mailField(f, "from"));
    const at = f["row.sent_at"] ?? f.sent_at ?? view.as_of;
    return [from ? `Email from ${from}` : "Email", at ? formatDateTime(at) : null].filter(Boolean).join(", ");
  }
  if (view.system === "Teams") {
    const topic = fieldLookup(f, ["subject", "chat_topic", "channel_name", "channel", "title"]) || view.title;
    if (!isGenericRecordTitle(topic)) return topic!.replace(/^Message\s+(?=Teams message\b)/i, "").trim();
    const from = cleanSenderName(mailField(f, "from") || fieldLookup(f, ["sender", "author"]));
    return from ? `Teams from ${from}` : "Teams message";
  }
  const identity = extractRecordIdentity({
    handle: view.handle,
    system: view.system,
    label: view.label,
    title: view.title,
    fields: f,
  });
  const rawTitle = (view.title ?? "").replace(/^Message\s+(?=Teams message\b)/i, "").trim();
  // Prefer synthesized executive title when rawTitle is generic or a raw pipe-delimited PK
  if (!isGenericRecordTitle(rawTitle) && !rawTitle.includes("|")) {
    return rawTitle;
  }
  if (identity.title) return identity.title;
  const kind = identity.kindLabel ?? recordKind(view.handle, view.label);
  if (kind && !isGenericRecordTitle(kind)) return kind;
  return SYSTEM_LABEL[view.system] ?? "Record";
}

/** What kind of thing a source is, in a word or two: "Email", "Email attachment", "Teams", "Invoice", "Purchase order", "File". */
export function sourceKind(view: SourceView): string {
  if (view.system === "Email") {
    return view.handle?.includes("#attachment=") ? "Email attachment" : "Email";
  }
  if (view.system === "Teams") return "Teams";
  const identity = extractRecordIdentity({
    handle: view.handle,
    system: view.system,
    label: view.label,
    title: view.title,
    fields: view.fields,
  });
  if (identity.kindLabel) return identity.kindLabel === "PO" ? "Purchase order" : identity.kindLabel;
  const kind = recordKind(view.handle, view.label);
  const raw = kind && kind !== SYSTEM_LABEL[view.system] && !isGenericRecordTitle(kind) ? kind : view.kind === "text" ? "Document" : "Record";
  return fixBrokenSingular(raw);
}

/** Fields with equal incl./excl. tax totals read as one "Total". */
function mergeTotals(pairs: [string, string][]): [string, string][] {
  const inc = pairs.find(([k]) => /^Total amount including tax$/i.test(k));
  const exc = pairs.find(([k]) => /^Total amount excluding tax$/i.test(k));
  if (inc && exc && inc[1] === exc[1]) {
    return pairs.filter((p) => p !== exc).map((p) => (p === inc ? (["Total", inc[1]] as [string, string]) : p));
  }
  return pairs;
}

function InspectorTitle({ children }: { children: React.ReactNode }) {
  return <h2 className="mb-2 text-[12px] leading-4 font-medium text-muted">{children}</h2>;
}

function Prop({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="grid grid-cols-[minmax(72px,96px)_minmax(0,1fr)] items-start gap-3 py-1">
      <dt className="text-[12px] leading-5 text-muted">{label}</dt>
      <dd className="min-w-0 text-[13px] leading-5 break-words [overflow-wrap:anywhere]">{children}</dd>
    </div>
  );
}

/**
 * The content of a cited source: its system tile, kind and title, then a message as a mail
 * app lays it out (or a record as a properties sheet), the cited passage marked. `wide` is
 * the full page: the text in a readable column and, with room, an inspector on the right
 * holding the source's details and every other field.
 */
export function SourceDocument({
  view,
  text,
  cited = [],
  quote,
  headingLevel = 1,
  titleId,
  actions,
  wide = false,
  after,
  aside,
  context,
  listedAttachmentsCount = 0,
  openUrl,
}: {
  view: SourceView;
  text: string;
  cited?: string[];
  quote?: string | null;
  headingLevel?: 1 | 2;
  titleId?: string;
  actions?: React.ReactNode;
  wide?: boolean;
  after?: React.ReactNode;
  /** more inspector parts (the full page's records citing it) */
  aside?: React.ReactNode;
  /** one line under the title: where it sits ("Read into PO 90412") */
  context?: string | null;
  /** count of attachment records already listed alongside this email */
  listedAttachmentsCount?: number;
  /** optional external URL (e.g. from Source.open_url) for Outlook / Teams link */
  openUrl?: string | null;
}) {
  const [all, setAll] = useState(false);
  const [rawOpen, setRawOpen] = useState(false);
  const [copiedRef, setCopiedRef] = useState(false);
  const email = view.system === "Email";
  const teams = view.system === "Teams";
  const message = email || teams;
  const identity = extractRecordIdentity({
    handle: view.handle,
    system: view.system,
    label: view.label,
    title: view.title,
    fields: view.fields,
  });
  const scalarPairs = !message ? extractScalarFieldPairs(view.fields) : [];
  const looksErp =
    !message &&
    (view.system === "Sage" ||
      view.system === "FileMaker" ||
      scalarPairs.some(([k]) => TECHNICAL_ERP_KEY_RE.test(normErpKey(k))));
  const erpSplit = looksErp ? splitSummaryAndRawFields(scalarPairs, { system: view.system, handle: view.handle }) : null;
  const curated = curatedFields(view.fields, cited);
  const lead = mergeTotals(curated.lead);
  const more = mergeTotals(curated.more);
  const title = sourceTitle(view);
  const kind = sourceKind(view);
  const system = email ? "Email" : teams ? "Teams" : view.system === "Sage" ? "Sage 300" : (SYSTEM_LABEL[view.system] ?? view.system);
  const H = headingLevel === 1 ? "h1" : "h2";
  const citedCount = !erpSplit && cited.length > 0 ? lead.filter((_, i) => i < cited.length).length : 0;
  const shownFields = erpSplit ? erpSplit.summary : lead.length > 0 ? lead : more.slice(0, 12);
  const rest = erpSplit ? [] : lead.length > 0 ? more : more.slice(12);
  const erpRawFields = erpSplit ? erpSplit.raw : [];
  const read = view.as_of ? formatDateTime(view.as_of) : "";
  // a message's Outlook link is per mailbox: the server gives it only through the reader's own
  // copy, so the stored link of another person's copy (in its fields) is never used here
  const extUrl = safeHref(view.external_url) ?? (view.handle.startsWith("graph-mail://") ? null : externalMessageUrl(view.fields, openUrl));
  const extLabel = externalLinkLabel(view.system, extUrl, view.external_label);
  const workbenchHref = !message ? exactRecordHref(view.handle, identity) : null;
  const copyRefValue = identity.docRef ?? identity.partyCode ?? null;
  const handleCopyRef = () => {
    if (!copyRefValue) return;
    try {
      void navigator.clipboard?.writeText(copyRefValue);
    } catch {
      // ignore clipboard errors in restricted contexts
    }
    setCopiedRef(true);
    window.setTimeout(() => setCopiedRef(false), 1800);
  };
  const threadContext = message ? extractThreadContext(view.fields) : [];

  const content = (
    <>
      <header className="flex min-w-0 gap-3.5">
        <SystemCode system={view.system} size={wide ? 40 : 32} className="mt-0.5" />
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="text-[12px] leading-4 text-muted" data-testid="source-channel-badge">
              {message ? (
                <span className="inline-flex items-center rounded-md border border-border bg-surface px-1.5 py-0.5 text-[11px] font-medium text-fg/85">
                  {email ? "Email" : "Teams"}
                </span>
              ) : (
                <>
                  {system}
                  <span className="px-1.5 text-faint" aria-hidden>
                    ·
                  </span>
                  {kind}
                </>
              )}
            </p>
            {extUrl && (
              <a
                href={extUrl}
                target="_blank"
                rel="noopener noreferrer"
                data-testid="source-open-external"
                className="inline-flex items-center gap-1 rounded-md px-2 py-0.5 text-[12px] font-semibold text-accent hover:bg-hover"
              >
                <span>{extLabel}</span>
                <ExternalLink className="size-3" strokeWidth={2} aria-hidden />
              </a>
            )}
          </div>
          <H
            id={titleId}
            className={cn(
              "mt-1 break-words font-semibold",
              wide ? "text-[22px] leading-7 tracking-[-0.02em]" : "text-[17px] leading-[23px] tracking-[-0.01em]",
            )}
            data-testid="source-title"
          >
            {title}
          </H>
          {!message && read && <p className={cn("mt-1 text-[12px] leading-4 text-muted", wide && "@min-[880px]:hidden")}>Read {read}</p>}
          {context && (
            <p className="mt-1 text-[13px] leading-5 text-fg/85" data-testid="source-context">
              {context}
            </p>
          )}
          {!message && (workbenchHref || copyRefValue || (!extUrl && identity.onPremSystem)) && (
            <div className="mt-2.5 flex flex-wrap items-center gap-2" data-testid="source-record-actions">
              {workbenchHref && (!wide || !workbenchHref.startsWith("/source?")) && (
                <Link
                  href={workbenchHref}
                  data-testid="source-open-record"
                  className={cn(
                    "inline-flex h-7 items-center gap-1 rounded-md border px-2.5 text-[12px] font-medium transition-colors",
                    extUrl
                      ? "border-border bg-bg text-fg hover:border-border-strong"
                      : "border-accent/40 bg-accent/10 text-accent hover:bg-accent/15",
                  )}
                >
                  <span>Open full record</span>
                  <ArrowUpRight className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                </Link>
              )}
              {copyRefValue && (
                <button
                  type="button"
                  onClick={handleCopyRef}
                  data-testid="source-copy-ref"
                  className="inline-flex h-7 cursor-pointer items-center gap-1 rounded-md border border-border bg-bg px-2 text-[12px] font-medium text-muted transition-colors hover:border-border-strong hover:text-fg"
                >
                  {copiedRef ? <Check className="size-3 text-ok" strokeWidth={2} aria-hidden /> : <Copy className="size-3" strokeWidth={2} aria-hidden />}
                  <span>{copiedRef ? "Copied!" : "Copy ref"}</span>
                </button>
              )}
              {!extUrl && identity.onPremSystem && (
                <span
                  data-testid="source-onprem-badge"
                  className="inline-flex h-7 items-center rounded-md border border-border/80 bg-surface px-2 text-[11.5px] font-medium text-muted"
                >
                  On-prem {identity.onPremSystem}
                  {copyRefValue ? ` · Ref ${copyRefValue}` : ""}
                </span>
              )}
            </div>
          )}
          {actions}
        </div>
      </header>

      {view.copy_note && (
        <p className="rounded-md border border-border bg-surface px-3 py-2 text-[12.5px] leading-5 text-muted" data-testid="source-copy-of-mailbox">
          {view.copy_note}
        </p>
      )}

      {view.changed_since && (
        <p className="flex items-center gap-2 text-[13px] leading-5">
          <StatusGlyph status="risk" size={14} />
          Changed since the answer cited it. Reread before acting.
        </p>
      )}

      {email && (
        <div className="border-y border-border py-3.5">
          <EmailHeader
            fields={view.fields}
            asOf={view.as_of}
            subject={mailField(view.fields, "subject")}
            listedAttachmentsCount={listedAttachmentsCount}
          />
        </div>
      )}

      {teams && (
        <div className="border-y border-border py-3.5">
          <TeamsHeader fields={view.fields} asOf={view.as_of} />
        </div>
      )}

      {quote && (
        <figure className="relative rounded-lg bg-[color-mix(in_srgb,var(--accent)_6%,transparent)] py-2.5 pr-3.5 pl-4" data-testid="cited-passage">
          <span className="absolute inset-y-2.5 left-0 w-[3px] rounded-r-[3px] bg-accent" aria-hidden />
          <figcaption className="mb-0.5 text-[12px] leading-4 text-muted">
            {quoteOccurs(quote, text, view.fields) ? "Cited passage" : "Quoted in the link (not found in this source)"}
          </figcaption>
          <blockquote className="text-[13px] leading-5">“{cleanMessageText(quote) || quote}”</blockquote>
        </figure>
      )}

      {text ? (
        <div className="space-y-4">
          {quote && <h3 className="text-[12px] leading-4 font-medium text-muted">{email ? "Full message" : "Full text"}</h3>}
          {teams && turnOf(view).length > 1 ? (
            // the sender's whole turn (nobody between), each with its time
            <div className="space-y-2" data-testid="source-turn">
              <p className="text-[12px] leading-4 text-muted">{turnOf(view).length} messages sent in a row</p>
              <ol className="space-y-3">
              {turnOf(view).map((m) => (
                <li key={m.handle} className={cn(m.handle === view.handle && "rounded-lg bg-[color-mix(in_srgb,var(--accent)_7%,transparent)] px-2 py-1")}>
                  {m.at && <p className="text-[12px] leading-4 tabular-nums text-muted">{formatDateTime(m.at)}</p>}
                  <CleanMessageBody text={m.text} isEmail={false} isTeams wide={wide} />
                </li>
              ))}
              </ol>
            </div>
          ) : message ? (
            <CleanMessageBody text={text} isEmail={email} isTeams={teams} wide={wide} testId="source-text" />
          ) : (
            <div
              className={cn("max-w-[68ch] whitespace-pre-wrap break-words text-fg/95", wide ? "text-[14px] leading-[23px]" : "text-[13px] leading-[21px]")}
              data-testid="source-text"
            >
              {text}
            </div>
          )}
          {threadContext.length > 0 && (
            <section className="space-y-2 border-t border-border pt-4" data-testid="source-thread-context">
              <h3 className="text-[12px] leading-4 font-medium text-muted">
                Thread context <span className="num text-faint">{threadContext.length}</span>
              </h3>
              <ul className="space-y-2">
                {threadContext.map((m, idx) => (
                  <li key={idx} className="rounded-lg border border-border/70 bg-surface/50 px-3 py-2.5 text-[12.5px] leading-[19px]">
                    <div className="flex items-baseline justify-between gap-2 pb-1">
                      <span className="truncate font-medium text-fg">{cleanSenderName(m.sender) || "Participant"}</span>
                      {m.at && <span className="shrink-0 text-[11.5px] tabular-nums text-muted">{formatDateTime(m.at)}</span>}
                    </div>
                    <FormattedMessageText text={m.body} mentions={teams} className="text-fg/85" />
                  </li>
                ))}
              </ul>
            </section>
          )}
          {after}
        </div>
      ) : !email && (shownFields.length > 0 || erpRawFields.length > 0) ? (
        <>
          {shownFields.length > 0 && <FieldGrid pairs={shownFields} testId="source-fields" highlight={citedCount} />}
          {erpRawFields.length > 0 && (
            <details className="group" data-testid="record-raw-fields" open={rawOpen}>
              <summary
                onClick={(e) => {
                  e.preventDefault();
                  setRawOpen((v) => !v);
                }}
                className="inline-flex h-7 cursor-pointer list-none items-center gap-1 rounded-md px-2 -ml-2 text-[12px] text-muted hover:bg-hover hover:text-fg [&::-webkit-details-marker]:hidden"
              >
                <ChevronRight className={cn("size-3.5 transition-transform", rawOpen && "rotate-90")} aria-hidden />
                All raw ERP fields ({erpRawFields.length})
              </summary>
              {rawOpen && (
                <div className="pt-2">
                  <FieldGrid pairs={erpRawFields} compact />
                </div>
              )}
            </details>
          )}
          {!wide && rest.length > 0 && (
            <details className="group" data-testid="source-more-fields">
              <summary className="inline-flex h-7 cursor-pointer list-none items-center gap-1 rounded-md px-2 -ml-2 text-[12px] text-muted hover:bg-hover hover:text-fg [&::-webkit-details-marker]:hidden">
                <ChevronRight className="size-3.5 transition-transform group-open:rotate-90" aria-hidden />
                All fields <span className="num text-faint">{rest.length}</span>
              </summary>
              <div className="pt-2">
                <FieldGrid pairs={rest} compact />
              </div>
            </details>
          )}
        </>
      ) : (
        <p className="text-[13px] text-muted">No readable text.</p>
      )}
      {!message && view.kind === "record" && (view.handle.startsWith("api://") || view.handle.startsWith("bc://")) && (
        <SentDocuments handle={view.handle} onPremSystem={extUrl ? null : identity.onPremSystem} />
      )}
    </>
  );

  if (!wide)
    return (
      <div className="min-w-0 space-y-5" data-testid="source-document">
        {content}
      </div>
    );

  return (
    <div className="@container flex min-w-0 flex-1 flex-col" data-testid="source-document">
      <div className="grid min-w-0 flex-1 @min-[880px]:grid-cols-[minmax(0,1fr)_340px]">
        <article className="min-w-0 px-5 pt-7 pb-14 sm:px-10 sm:pt-9">
          <div className="mx-auto max-w-[760px] space-y-6">{content}</div>
        </article>
        <aside
          className="min-w-0 space-y-7 border-t border-border bg-[color-mix(in_srgb,var(--surface)_70%,var(--bg))] px-5 py-6 sm:px-10 @min-[880px]:border-t-0 @min-[880px]:border-l @min-[880px]:px-6 @min-[880px]:pt-9"
          aria-label="Details"
        >
          <section>
            <InspectorTitle>Details</InspectorTitle>
            <dl>
              <Prop label="Source">
                <span className="inline-flex items-center gap-2">
                  <SystemCode system={view.system} size={16} />
                  {system}
                </span>
              </Prop>
              {!message && <Prop label="Kind">{kind}</Prop>}
              {read && <Prop label={message ? "Captured" : "Read"}>{read}</Prop>}
              {cited.length > 0 && <Prop label="Cited">{cited.map((c) => fieldLabel(c)).join(", ")}</Prop>}
              {view.changed_since && (
                <Prop label="Status">
                  <span className="inline-flex items-center gap-1.5">
                    <StatusGlyph status="risk" size={12} />
                    Changed since cited
                  </span>
                </Prop>
              )}
            </dl>
          </section>
          {aside}
          {!message && rest.length > 0 && (
            <section data-testid="source-more-fields">
              <button
                type="button"
                onClick={() => setAll((v) => !v)}
                aria-expanded={all}
                className="mb-2 flex w-full items-center gap-1 text-left text-[12px] leading-4 font-medium text-muted hover:text-fg cursor-pointer @min-[880px]:hidden"
              >
                <ChevronRight className={cn("size-3.5 transition-transform", all && "rotate-90")} aria-hidden />
                All fields <span className="font-normal num text-faint">{rest.length}</span>
              </button>
              <h3 className="mb-2 hidden text-[12px] leading-4 font-medium text-muted @min-[880px]:block">
                All fields <span className="font-normal num text-faint">{rest.length}</span>
              </h3>
              <div className={cn("hidden @min-[880px]:block", all && "block")}>
                <FieldGrid pairs={rest} compact />
              </div>
            </section>
          )}
        </aside>
      </div>
    </div>
  );
}

/** Loads a source by handle (and its further text on demand) and shows it. */
export function SourceLoader({
  handle,
  cited = [],
  quote,
  headingLevel = 1,
  titleId,
  actions,
  wide = false,
  onView,
  aside,
  context,
  listedAttachmentsCount = 0,
  openUrl,
}: {
  handle: string;
  cited?: string[];
  quote?: string | null;
  headingLevel?: 1 | 2;
  titleId?: string;
  actions?: (view: SourceView) => React.ReactNode;
  wide?: boolean;
  onView?: (view: SourceView) => void;
  aside?: React.ReactNode;
  context?: string | null;
  listedAttachmentsCount?: number;
  openUrl?: string | null;
}) {
  const seeded = peekFresh?.<SourceView>(sourceReadPath(handle, 0)) ?? null;
  const [view, setView] = useState<SourceView | null>(() => seeded);
  const [text, setText] = useState(() => seeded?.text ?? "");
  const [error, setError] = useState<string | null>(null);
  const [missing, setMissing] = useState(false);
  const [more, setMore] = useState(false);
  const seen = useRef(onView);
  seen.current = onView;
  const load = useCallback(() => {
    const c = new AbortController();
    setError(null);
    setMissing(false);
    const cached = peekFresh?.<SourceView>(sourceReadPath(handle, 0)) ?? null;
    if (cached) {
      setView(cached);
      setText(cached.text ?? "");
      seen.current?.(cached);
      return () => c.abort();
    }
    setView(null);
    getSource(handle, 0, c.signal)
      .then((v) => {
        setView(v);
        setText(v.text ?? "");
        seen.current?.(v);
      })
      .catch((e) => {
        if (c.signal.aborted) return;
        setMissing(e instanceof ApiError && e.status === 404);
        setError(plainError(e));
      });
    return () => c.abort();
  }, [handle]);
  useEffect(() => load(), [load]);

  async function loadMore() {
    if (!view?.next_offset) return;
    setMore(true);
    try {
      const next = await getSource(handle, view.next_offset);
      setText((t) => t + (next.text ?? ""));
      setView(next);
    } catch (e) {
      setError(plainError(e));
    } finally {
      setMore(false);
    }
  }
  const pad = wide ? "mx-auto w-full max-w-[760px] px-5 pt-9 sm:px-10" : "";
  if (error && !view) {
    const H = headingLevel === 1 ? "h1" : "h2";
    return (
      <div className={pad}>
        <H className="sr-only" id={titleId}>Source</H>
        {missing ? (
          <p className="text-[13px] text-muted" data-testid="source-missing">
            This source isn&apos;t here, or you don&apos;t have access to it. The link may be old.
          </p>
        ) : (
          <ErrorNotice message={error} onRetry={load} />
        )}
      </div>
    );
  }
  if (!view)
    return (
      <div className={cn(pad, "space-y-3")}>
        <SkeletonLines lines={6} label="Loading the source" />
      </div>
    );
  const pager = view.next_offset ? (
    <div className="flex max-w-[68ch] items-center gap-3 pt-2">
      <span className="h-px flex-1 bg-border" aria-hidden />
      <button
        type="button"
        onClick={loadMore}
        disabled={more}
        className="inline-flex h-8 items-center rounded-lg bg-[color-mix(in_srgb,var(--fg)_6%,transparent)] px-3 text-[13px] font-medium hover:bg-[color-mix(in_srgb,var(--fg)_10%,transparent)] disabled:opacity-60 cursor-pointer"
      >
        {more ? "Loading" : "Show more"}
      </button>
      <span className="h-px flex-1 bg-border" aria-hidden />
    </div>
  ) : null;
  // a calculation an answer cites (sql://): how it was worked out and its records
  if (view.query)
    return (
      <div className={cn("min-w-0", wide && "flex flex-1 flex-col")}>
        <QuerySource view={view} headingLevel={headingLevel} titleId={titleId} />
      </div>
    );
  return (
    <div className={cn("min-w-0", wide && "flex flex-1 flex-col")}>
      <SourceDocument
        view={view}
        text={text}
        cited={cited}
        quote={quote}
        headingLevel={headingLevel}
        titleId={titleId}
        actions={actions?.(view)}
        wide={wide}
        aside={aside}
        context={context}
        listedAttachmentsCount={listedAttachmentsCount}
        openUrl={openUrl}
        after={
          <>
            {pager}
            {error && <ErrorNotice className="mt-3" message={error} />}
          </>
        }
      />
    </div>
  );
}
