"use client";

// An email as mail apps show it: the subject as the title, a header (sender, To, Cc, date), the body in a
// reading column, attachments as file chips, the thread's other messages folded, and a clean side panel
// (details, people, records). Read-only; every figure comes from the captured message.
import Link from "next/link";
import { useEffect, useState } from "react";
import { FileText, Mail, User, ExternalLink, ChevronRight, Box } from "@/lib/icons";
import { searchFiles } from "@/lib/api";
import { fieldLabel, formatDateTime, recordLabel, safeHref, typeLabel } from "@/lib/format";
import { cleanSenderName } from "@/components/comms/clean-message";
import { fileSize, isInlineSignatureImage, parentEmailHandle } from "@/components/files";
import type { FileHit, SourceRecords, SourceView } from "@/lib/types";

/** The message an email record was read from: the one mail handle its facts cite (an attachment's
 *  `#attachment=` handle is the file, not the message). None when they cite no message or several. */
export function ownMessageHandle(sources: { handle: string }[]): string | null {
  const got = new Set(sources.map((x) => x.handle).filter((h) => h.startsWith("graph-mail://") && !h.includes("#")));
  return got.size === 1 ? [...got][0] : null;
}

type Row = NonNullable<SourceRecords["records"]>[number];
type Thread = { sender?: string; at?: string; body: string };

function addrs(raw: string | undefined): string[] {
  if (!raw) return [];
  try {
    const v = JSON.parse(raw) as unknown;
    return Array.isArray(v) ? v.filter((x): x is string => typeof x === "string" && x.trim() !== "") : [];
  } catch {
    return [raw];
  }
}

const field = (f: Record<string, string> | null | undefined, k: string) => f?.[`row.${k}`] ?? f?.[k];
const norm = (s: string) => s.trim().toLowerCase();

/** A file's kind as a mail app names it: the extension, upper case. */
function fileKind(name: string, contentType?: string | null): string {
  const m = /\.([A-Za-z0-9]{1,5})$/.exec(name);
  if (m) return m[1].toUpperCase();
  const t = (contentType ?? "").split("/")[1];
  return t ? t.toUpperCase() : "File";
}

function Names({ list }: { list: string[] }) {
  return (
    <>
      {list.map((a, i) => (
        <span key={a} title={a}>
          {cleanSenderName(a)}
          {i < list.length - 1 ? ", " : ""}
        </span>
      ))}
    </>
  );
}

/** The files this message carries: the file index holds size and type, matched by name to this message. */
function useAttachments(handle: string, names: string[]): Record<string, FileHit | null> {
  const [byName, setByName] = useState<Record<string, FileHit | null>>({});
  const key = names.join("\u0001");
  useEffect(() => {
    const c = new AbortController();
    setByName({});
    names.forEach((n) => {
      searchFiles(n, "", 25, c.signal)
        .then((l) => {
          const hit = (l.items ?? []).find((f) => f.name === n && parentEmailHandle(f.handle) === handle) ?? null;
          if (!c.signal.aborted) setByName((p) => ({ ...p, [n]: hit }));
        })
        .catch(() => !c.signal.aborted && setByName((p) => ({ ...p, [n]: null })));
    });
    return () => c.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [handle, key]);
  return byName;
}

const ADDRESS = /^[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+$/;

/** An address out of a header entry ("Joe Tabone <joe@x.com>" or "joe@x.com"), lower case. */
function addressOf(entry: string): string {
  const m = /<([^>]+@[^>]+)>/.exec(entry);
  return norm(m ? m[1] : entry);
}

export type Person = { address: string; name: string; roles: string[]; href: string | null };

/**
 * The people on a message, one row each with every role they have on it ("Sent it", "To",
 * "Cc"), from its own header (12-05 walk: an outside sender listed twice, as their company's
 * domain). A person record linked to the message opens from their row; a linked record that is
 * a whole email domain is no person and is not listed.
 */
export function messagePeople(from: string, to: string[], cc: string[], rows: Row[]): Person[] {
  const byAddress = new Map<string, Person>();
  const add = (entry: string, role: string | null) => {
    const address = addressOf(entry);
    if (!ADDRESS.test(address)) return;
    let p = byAddress.get(address);
    if (!p) {
      p = { address, name: cleanSenderName(entry) || address, roles: [], href: null };
      byAddress.set(address, p);
    }
    if (role && !p.roles.includes(role)) p.roles.push(role);
  };
  if (from) add(from, "Sent it");
  to.forEach((a) => add(a, "To"));
  cc.forEach((a) => add(a, "Cc"));
  for (const r of rows) {
    const label = (r.record.label ?? "").trim();
    if (!ADDRESS.test(label)) continue; // a domain ("atlascontainers.com") or a name alone: no person row
    const role = /sent by/i.test(r.link ?? "") ? "Sent it" : /addressed to/i.test(r.link ?? "") ? "To" : null;
    add(label, byAddress.has(norm(label)) ? null : role);
    const p = byAddress.get(norm(label));
    if (p && !p.href) p.href = safeHref(r.record.open_url) ?? null;
  }
  return [...byAddress.values()];
}

function PanelRow({ href, icon, name, role, title }: { href?: string | null; icon: React.ReactNode; name: string; role?: string; title?: string }) {
  // the name wraps rather than being cut ("PO10…" said nothing); the role sits under it
  const inner = (
    <>
      <span className="flex size-5 shrink-0 items-center justify-center text-muted" aria-hidden>{icon}</span>
      <span className="min-w-0 flex-1">
        <span className="block break-words [overflow-wrap:anywhere] text-[15px] leading-5 text-fg" title={title ?? name}>{name}</span>
        {role ? <span className="block text-[13px] leading-5 text-muted">{role}</span> : null}
      </span>
    </>
  );
  const cls = "flex min-h-8 items-start gap-2.5 rounded-md px-2 -mx-2 py-1";
  return href ? (
    <Link href={href} className={`${cls} hover:bg-hover`}>{inner}</Link>
  ) : (
    <div className={cls}>{inner}</div>
  );
}

function Section({ title, children, count }: { title: string; children: React.ReactNode; count?: number }) {
  return (
    <section>
      <h2 className="mb-1.5 text-[14px] leading-5 font-semibold text-ink-2">
        {title}
        {count ? <span className="ml-1.5 font-normal text-muted">{count}</span> : null}
      </h2>
      <div>{children}</div>
    </section>
  );
}

export function EmailPage({
  view,
  body,
  recordsGot,
  thread,
  extUrl,
  extLabel,
  actions,
  context,
  cited = [],
  below,
}: {
  cited?: string[];
  /** the foot of the message column (the page's "Ask about this"): its left edge and width */
  below?: React.ReactNode;
  view: SourceView;
  body: React.ReactNode;
  recordsGot: SourceRecords | null | "failed" | undefined;
  thread: Thread[];
  extUrl: string | null;
  extLabel: string;
  actions?: React.ReactNode;
  context?: string | null;
}) {
  const f = view.fields;
  const subject = (field(f, "subject") ?? view.title ?? "").trim() || "(no subject)";
  const from = field(f, "from") ?? "";
  const to = addrs(field(f, "to"));
  const cc = addrs(field(f, "cc"));
  const sentAt = field(f, "sent_at") ?? field(f, "received_at") ?? view.as_of ?? null;
  const mailbox = field(f, "mailbox_upn") ?? "";
  const records = recordsGot && recordsGot !== "failed" && recordsGot.served ? (recordsGot.records ?? []).filter((r) => !r.system_link) : [];
  const attRows = records.filter((r) => /attachment/i.test(r.record.type));
  const attNames = attRows.map((r) => r.record.label).filter((n): n is string => !!n);
  const hits = useAttachments(view.handle, attNames);
  // the attachments show once, as chips under the header; a file the index has not matched opens its record
  const chips = attRows
    .filter((r) => !!r.record.label)
    .map((r) => ({ name: r.record.label as string, hit: hits[r.record.label as string] ?? null, recordUrl: r.record.open_url }))
    .filter((c) => !(isInlineSignatureImage({ name: c.name, size: c.hit?.size ?? null, content_type: c.hit?.content_type ?? null }) && attNames.length > 1));
  const people = messagePeople(from, to, cc, records.filter((r) => r.record.type === "Person"));
  const others = records.filter((r) => !/attachment|person/i.test(r.record.type) && !(r.record.type === "Email" && norm(r.record.label ?? "") === norm(subject)));
  const captured = view.as_of ? formatDateTime(view.as_of) : null;

  return (
    <div className="@container flex min-w-0 flex-1 flex-col" data-testid="email-page">
      <div className="grid min-w-0 flex-1 @min-[880px]:grid-cols-[minmax(0,1fr)_320px]">
        <article className="min-w-0 px-5 pt-8 pb-14 sm:px-10">
          <div className="mx-auto max-w-[760px] space-y-6">
            <header>
              <h1 className="break-words text-[26px] leading-8 font-bold tracking-[-0.015em] text-fg" data-testid="source-title">{subject}</h1>
              {context ? <p className="mt-1 text-[14px] text-muted" data-testid="source-context">{context}</p> : null}
              {actions}
            </header>

            <div className="flex flex-wrap items-start justify-between gap-x-6 gap-y-2 border-y border-border py-3.5" data-testid="email-header">
              <div className="flex min-w-0 items-center gap-3">
                <span className="flex size-9 shrink-0 items-center justify-center rounded-full bg-hover text-[14px] font-semibold text-ink-2" aria-hidden>
                  {(cleanSenderName(from)[0] ?? "?").toUpperCase()}
                </span>
                <p className="min-w-0 text-[16px] leading-6">
                  <span className="font-semibold text-fg">{cleanSenderName(from) || "Unknown sender"}</span>{" "}
                  {from ? <span className="text-muted">&lt;{from}&gt;</span> : null}
                </p>
              </div>
              <p className="min-w-0 max-w-full text-right text-[14px] leading-6 text-muted" data-testid="email-recipients">
                {to.length > 0 && (<><span className="text-ink-2">To</span> <Names list={to} /></>)}
                {cc.length > 0 && (<>{to.length > 0 ? "  ·  " : ""}<span className="text-ink-2">Cc</span> <Names list={cc} /></>)}
                {sentAt && (<>{to.length + cc.length > 0 ? "  ·  " : ""}<time dateTime={sentAt}>{formatDateTime(sentAt)}</time></>)}
              </p>
            </div>

            {chips.length > 0 && (
              <ul className="flex flex-wrap gap-2" aria-label="Attachments" data-testid="email-attachments">
                {chips.map((c) => {
                  const href = c.hit ? safeHref(c.hit.open_url) : safeHref(c.recordUrl);
                  const kind = fileKind(c.name, c.hit?.content_type);
                  const size = c.hit ? fileSize(c.hit.size) : "";
                  const body = (
                    <>
                      <FileText className="size-4 shrink-0 text-muted" aria-hidden />
                      <span className="max-w-[240px] truncate text-[14px] font-medium text-fg">{c.name}</span>
                      <span className="shrink-0 text-[13px] text-muted">{[kind, size].filter(Boolean).join(" · ")}</span>
                    </>
                  );
                  const cls = "inline-flex h-9 items-center gap-2 rounded-lg border border-[var(--w-line-2)] px-3";
                  return (
                    <li key={c.name}>
                      {href ? <Link href={href} className={`${cls} hover:bg-hover`} title={`Open ${c.name}`}>{body}</Link> : <span className={cls}>{body}</span>}
                    </li>
                  );
                })}
              </ul>
            )}

            <div className="max-w-[72ch]" data-testid="email-body">{body}</div>

            {thread.length > 0 && (
              <section className="border-t border-border pt-4" data-testid="source-thread-context">
                <h2 className="mb-2 text-[14px] font-semibold text-ink-2">Earlier in this thread <span className="font-normal text-muted">{thread.length}</span></h2>
                <ul className="divide-y divide-border">
                  {thread.map((m, i) => (
                    <li key={i}>
                      <details className="group py-2">
                        <summary className="flex cursor-pointer list-none items-baseline gap-3 [&::-webkit-details-marker]:hidden">
                          <ChevronRight className="size-4 shrink-0 translate-y-0.5 text-muted transition-transform group-open:rotate-90" aria-hidden />
                          <span className="shrink-0 text-[15px] font-medium text-fg">{cleanSenderName(m.sender) || "Participant"}</span>
                          <span className="min-w-0 flex-1 truncate text-[14px] text-muted">{m.body.replace(/\s+/g, " ")}</span>
                          {m.at && <span className="shrink-0 text-[14px] text-muted">{formatDateTime(m.at)}</span>}
                        </summary>
                        <p className="mt-2 max-w-[72ch] whitespace-pre-wrap pl-7 text-[16px] leading-[1.6] text-fg">{m.body}</p>
                      </details>
                    </li>
                  ))}
                </ul>
              </section>
            )}
            {below}
          </div>
        </article>

        <aside className="min-w-0 space-y-6 border-t border-border px-5 py-7 @min-[880px]:border-t-0 @min-[880px]:border-l @min-[880px]:px-6" aria-label="Details" data-testid="email-details">
          <Section title="Details">
            <div className="space-y-1.5 text-[15px] leading-6">
              {extUrl ? (
                <a href={extUrl} target="_blank" rel="noopener noreferrer" data-testid="source-open-external" className="inline-flex items-center gap-1.5 font-medium text-accent hover:underline">
                  {extLabel || "Open in Outlook"} <ExternalLink className="size-3.5" aria-hidden />
                </a>
              ) : null}
              {/* the record's own note on whose copy this is; the generic line only when it has none */}
              {view.copy_note ? (
                <p className="text-fg" data-testid="source-copy-of-mailbox">{view.copy_note}</p>
              ) : !extUrl ? (
                <p className="text-fg" data-testid="source-copy-of-mailbox">{mailbox ? `Copy from ${mailbox}'s mailbox` : "Copy of the message"}</p>
              ) : null}
              {captured ? <p className="text-muted">Captured {captured}</p> : null}
              {cited.length > 0 ? <p className="text-muted" data-testid="email-cited">Cited: <span className="text-fg">{cited.map((c) => fieldLabel(c)).join(", ")}</span></p> : null}
            </div>
          </Section>

          {recordsGot === null && <p className="text-[14px] text-muted" aria-busy="true">Reading what it links to</p>}
          {recordsGot === "failed" && <p className="text-[14px] text-muted">What it links to couldn&apos;t be read just now.</p>}

          {people.length > 0 && (
            <Section title="People" count={people.length}>
              {people.map((p) => (
                <PanelRow key={p.address} href={p.href} icon={<User className="size-4" />} name={p.name} title={p.address} role={p.roles.join(", ")} />
              ))}
            </Section>
          )}

          {others.length > 0 && (
            <Section title="Records" count={others.length}>
              {others.map((r) => (
                <PanelRow key={r.record.object_id} href={safeHref(r.record.open_url)} icon={r.record.type === "Email" ? <Mail className="size-4" /> : <Box className="size-4" />} name={r.record.label ? recordLabel(r.record.type, r.record.label) : (r.type_label ?? typeLabel(r.record.type))} role={r.how === "from" ? "Read into" : (r.link ?? "").replace(/^\w+ /, "") || r.type_label || typeLabel(r.record.type)} />
              ))}
            </Section>
          )}
          {recordsGot && recordsGot !== "failed" && recordsGot.truncated ? <p className="text-[14px] text-muted">More records cite it; the first 40 are listed.</p> : null}
        </aside>
      </div>
    </div>
  );
}
