"use client";

import { ChevronRight, ExternalLink, Paperclip } from "@/lib/icons";
import { Fragment, useCallback, useEffect, useRef, useState } from "react";
import { getSource, peekFresh, sourceReadPath } from "@/lib/api";
import { cn } from "@/lib/cn";
import { ApiError, plainError } from "@/lib/errors";
import { fieldLabel, formatDateTime, mailField, plural, recordKind, safeHref, SYSTEM_LABEL } from "@/lib/format";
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
    fieldLookup(fields, ["web_url", "original_url", "web_link", "weblink", "open_url", "message_url", "teams_url"]) ||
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

/** A record's fields as a properties sheet: label over value, two to a row where there is room; the cited ones marked. */
export function FieldGrid({ pairs, testId, highlight = 0, compact = false }: { pairs: [string, string][]; testId?: string; highlight?: number; compact?: boolean }) {
  if (compact)
    return (
      <dl className="space-y-px" data-testid={testId}>
        {pairs.map(([k, v], i) => (
          <div key={`${k}-${i}`} className="grid grid-cols-[minmax(0,124px)_minmax(0,1fr)] items-start gap-3 py-[5px]">
            <dt className="text-[12px] leading-4 text-muted">{k}</dt>
            <dd className="min-w-0 break-words [overflow-wrap:anywhere] text-[12px] leading-4 tabular-nums">{v}</dd>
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
          <dd className="mt-0.5 break-words [overflow-wrap:anywhere] text-[13px] leading-5 font-medium tabular-nums">{v}</dd>
        </div>
      ))}
    </dl>
  );
}

/** A source's title as a reader names it: the subject, "Email from X, date", or "PO 106001 · DSM". */
export function sourceTitle(view: SourceView): string {
  const f = view.fields ?? {};
  const generic = (t: string | null | undefined) => !t || /^(?:email message|teams message|bc production|bc sandbox|record)$/i.test(t.trim());
  if (view.system === "Email") {
    const subject = mailField(f, "subject") || view.title;
    if (!generic(subject)) return subject!;
    const from = cleanSenderName(mailField(f, "from"));
    const at = f["row.sent_at"] ?? f.sent_at ?? view.as_of;
    return [from ? `Email from ${from}` : "Email", at ? formatDateTime(at) : null].filter(Boolean).join(", ");
  }
  if (view.system === "Teams") {
    const topic = fieldLookup(f, ["subject", "chat_topic", "channel_name", "channel", "title"]) || view.title;
    if (!generic(topic)) return topic!.replace(/^Message\s+(?=Teams message\b)/i, "").trim();
    const from = cleanSenderName(mailField(f, "from") || fieldLookup(f, ["sender", "author"]));
    return from ? `Teams from ${from}` : "Teams message";
  }
  if (!generic(view.title)) {
    return view.title!.replace(/^Message\s+(?=Teams message\b)/i, "").trim();
  }
  const pick = (re: RegExp) => Object.entries(f).find(([k, v]) => re.test(k.replace(/^row\./, "")) && v && !/^(?:null|none)$/i.test(v))?.[1];
  const num = pick(/^(?:number|no|po_?number|so_?number|order_?number|document_?number|ao_?code|code)$/i);
  const party = pick(/^(?:vendor_?name|buy_?from_?vendor_?name|supplier_?name|customer_?name|sell_?to_?customer_?name|display_?name|name)$/i);
  const kind = recordKind(view.handle, view.label);
  const prefix = kind === "Purchase order" ? "PO " : kind === "Customer order" ? "SO " : kind ? `${kind} ` : "";
  if (num) return [/^\d/.test(num) ? `${prefix}${num}` : num, party].filter(Boolean).join(" · ");
  if (party) return party;
  return kind ?? SYSTEM_LABEL[view.system] ?? "Source";
}

/** What kind of thing a source is, in a word or two: "Email", "Teams", "Purchase order", "File". */
export function sourceKind(view: SourceView): string {
  if (view.system === "Email") return "Email";
  if (view.system === "Teams") return "Teams";
  const kind = recordKind(view.handle, view.label);
  const raw = kind && kind !== SYSTEM_LABEL[view.system] ? kind : view.kind === "text" ? "Document" : "Record";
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
  const email = view.system === "Email";
  const teams = view.system === "Teams";
  const message = email || teams;
  const curated = curatedFields(view.fields, cited);
  const lead = mergeTotals(curated.lead);
  const more = mergeTotals(curated.more);
  const title = sourceTitle(view);
  const kind = sourceKind(view);
  const system = email ? "Email" : teams ? "Teams" : (SYSTEM_LABEL[view.system] ?? view.system);
  const H = headingLevel === 1 ? "h1" : "h2";
  const citedCount = cited.length > 0 ? lead.filter((_, i) => i < cited.length).length : 0;
  const shownFields = lead.length > 0 ? lead : more.slice(0, 12);
  const rest = lead.length > 0 ? more : more.slice(12);
  const read = view.as_of ? formatDateTime(view.as_of) : "";
  const extUrl = safeHref(view.external_url) ?? externalMessageUrl(view.fields, openUrl);
  const extLabel =
    view.external_label ||
    (email
      ? "Open in Outlook"
      : teams
        ? "Open in Teams"
        : view.system === "Calendar"
          ? "Open in Outlook Calendar"
          : view.system === "BC"
            ? "Open in Business Central"
            : view.system === "File"
              ? "Open in SharePoint"
              : "Open original");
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
                className="inline-flex items-center gap-1 rounded-md px-2 py-0.5 text-[12px] font-medium text-accent hover:bg-hover"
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
          {actions}
        </div>
      </header>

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
          {message ? (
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
      ) : !email && shownFields.length > 0 ? (
        <>
          <FieldGrid pairs={shownFields} testId="source-fields" highlight={citedCount} />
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
