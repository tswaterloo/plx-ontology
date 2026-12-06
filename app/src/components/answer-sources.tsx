"use client";

// The sources an answer used, under it, numbered as the markers in its text: for each, what it
// is (its title, the link that opens it), why it was used (the claim of the answer it backs, in
// a short plain sentence) and where it was read (system, table, step, when the data was read;
// for a message, whose mailbox it was captured from). The backing, the reads and an email's
// thread come from the server (``operator_api/ask_backs``); nothing here decides what a source
// holds.

import Link from "next/link";
import { Fragment, useEffect, useRef, useState } from "react";
import { clockET, formatDate, formatDateTime, safeHref } from "@/lib/format";
import { getSource } from "@/lib/api";
import { plainError } from "@/lib/errors";
import { citeToken } from "@/lib/citations";
import { cn } from "@/lib/cn";
import { listed } from "@/lib/plain-working";
import type { Answer, EvidenceItem } from "@/lib/types";
import { cleanEvidenceTitle, groupLabelFor } from "./evidence-list";
import { colLabel } from "./answer-format";

type Cited = NonNullable<Answer["cited"]>[number];
type Back = NonNullable<EvidenceItem["backs"]>[number];
export type Source = EvidenceItem & { messages?: number; records?: EvidenceItem[] };

/** Sources first shown; "Show all N sources" lists every one. */
export const SOURCES_FIRST = 10;
/** About how long the "why" line runs, cut at a word boundary. */
const WHY_CHARS = 90;


/** Cut ``s`` at a word boundary near ``n`` characters, saying so with "…". */
function cut(s: string, n: number): string {
  if (s.length <= n) return s;
  const sp = s.lastIndexOf(" ", n);
  return `${s.slice(0, sp > n / 2 ? sp : n).replace(/[\s,;:·(]+$/, "")}…`;
}

type Fact = NonNullable<EvidenceItem["facts"]>[number];
const factKey = (f: Fact) => `${f.label}|${f.column}|${f.value}|${f.phrase ?? ""}`;

/** One fact as people read it: its column's own label (or, for a grouped result's row, the
 * row's name) and the value as the answer writes it. */
export function factText(f: Fact): string {
  // a name the query made up is said in the answer's own words
  if (f.phrase) return f.phrase.charAt(0).toUpperCase() + f.phrase.slice(1);
  const value = f.value.replace(/^-(?=\d)/, "\u2212");
  return f.label ? `${f.label} ${value}` : `${colLabel(f.column)} ${value}`;
}

/** Whether ``parts`` already say the figure ``value`` as a whole number ("29" in "29–33%",
 * never in "290" or "2.29"). */
function saysFigure(parts: string[], value: string): boolean {
  const v = value.trim().replace(/^[-\u2212](?=\d)/, "");
  if (!/^\d[\d,]*(?:\.\d+)?$/.test(v)) return false;
  const rx = new RegExp(`(?<![\\d.,])${v.replace(/[.,]/g, (c) => `\\${c}`)}(?![\\d]|[.,]\\d)`);
  return parts.some((p) => rx.test(p));
}

/** The why line of each source, in the list's order: the source's own facts the answer uses
 * (figures first, then the fields the answer says), joined with " · " to about WHY_CHARS;
 * a fact an earlier source already showed is left out (the later one says what it adds, or
 * that it holds the same as that source). A source with no facts of its own says the part of
 * the answer it backs, cut short (an email); one that backs nothing says so. */
export function whyLines(sources: Source[]): string[] {
  const shownBy = new Map<string, number>();
  return sources.map((s, i) => {
    const facts = s.facts ?? [];
    if (facts.length > 0) {
      const fresh = facts.filter((f) => !shownBy.has(factKey(f)));
      if (fresh.length === 0) return `Holds the same figures as source ${shownBy.get(factKey(facts[0]))}.`;
      const parts: string[] = [];
      for (const f of fresh) {
        const t = factText(f);
        // a figure the line already says (in a phrase: "29–33% of the formula") is not said again
        if (f.figure && saysFigure(parts, f.value)) { shownBy.set(factKey(f), i + 1); continue; }
        if (parts.length > 0 && [...parts, t].join(" \u00b7 ").length > WHY_CHARS) continue;
        parts.push(t);
        shownBy.set(factKey(f), i + 1);
      }
      return parts.join(" \u00b7 ");
    }
    const back = (s.backs ?? [])[0];
    // a query result is said by its own figures; when none can be said plainly, its rows do
    if (back && s.handle.startsWith("sql://")) return "Read for the answer; open its rows to see what it holds.";
    if (back) {
      const plain = back.text.replace(/\*\*|__|`/g, "").replace(/\s+/g, " ").trim();
      return cut(plain, WHY_CHARS);
    }
    return "Read while answering; nothing in the answer is taken from it.";
  });
}

/** "read 5 Dec, 4:23–6:12 AM": when the reads' data was read, one day said once. */
function readTimes(asOf: string[]): string {
  const times = asOf.map((s) => ({ s, d: new Date(s) })).filter((t) => !Number.isNaN(t.d.getTime())).sort((a, b) => a.d.getTime() - b.d.getTime());
  if (times.length === 0) return "";
  const dated = times.filter((t) => !/^\d{4}-\d{2}-\d{2}$/.test(t.s));
  if (dated.length === 0) return `read ${formatDate(times[times.length - 1].s)}`;
  const day = formatDate(dated[dated.length - 1].s, { short: true });
  const a = clockET(dated[0].d), b = clockET(dated[dated.length - 1].d);
  if (a === b) return `read ${day}, ${b}`;
  return `read ${day}, ${a.slice(-2) === b.slice(-2) ? a.slice(0, -3) : a}\u2013${b}`;
}

/** "Giulia's Outlook · 4 Dec · not in your mailbox" from the server's copy note. */
export function mailCopy(note: string | null | undefined): string | null {
  const m = /^Copy from ([^\s']+?)(?:@[^\s']+)?'s (Outlook|Teams)[^,]*, captured ([^;.]+?)(?:\s+\d{4})?(?=[;.]|$)(;\s*not in your mailbox)?/i.exec(note ?? "");
  if (!m) return null;
  const who = m[1].charAt(0).toUpperCase() + m[1].slice(1);
  return `${who}'s ${m[2]} \u00b7 captured ${m[3]}${m[4] ? " \u00b7 not in your mailbox" : ""}`;
}

/** Where the source was read, in one grey line: system · table · step · when. */
export function custody(item: Source, cited: Cited[], stepOf: ReadonlyMap<number, number>, viewNames: (t: Cited) => string): string {
  const reads = (item.read_in ?? []).map((k) => ({ t: cited[k], step: stepOf.get(k) })).filter((r) => !!r.t);
  const steps = [...new Set(reads.map((r) => r.step).filter((s): s is number => !!s))].sort((a, b) => a - b);
  const parts: string[] = [];
  const copy = mailCopy(item.no_link);
  if (copy) return copy;
  // a query result: the system its rows were read from (the item's), never "calculation"
  const system = item.handle.startsWith("sql://") ? (item.system === "Query" ? "" : item.system) : groupLabelFor(item);
  if (system) parts.push(system);
  const first = reads.find((r) => r.step === steps[0]) ?? reads[0];
  const table = first ? viewNames(first.t) : "";
  if (table) parts.push(table);
  if (steps.length) parts.push(`${steps.length === 1 ? "step" : "steps"} ${listed(steps.map(String))}`);
  else if (first && !first.t.query) parts.push(`read in ${first.t.about}`);
  const when = readTimes(reads.map((r) => r.t.as_of ?? "").filter(Boolean));
  if (when) parts.push(when);
  if (reads.length === 0) {
    parts.push(item.opened ? "opened while answering" : "named in the answer, not opened");
    if (item.when) parts.push(formatDate(item.when, { short: true }));
  }
  return parts.join(" \u00b7 ");
}

/** 2 → "2nd", 3 → "3rd", 11 → "11th". */
export function ordinal(n: number): string {
  const t = n % 100;
  const suffix = t >= 11 && t <= 13 ? "th" : ({ 1: "st", 2: "nd", 3: "rd" } as Record<number, string>)[n % 10] ?? "th";
  return `${n}${suffix}`;
}

/** One entry per email thread (the server's ``thread``), and one per set of records that
 * read the same (same system, title and sentences backed: the receipts of one lot), each
 * record keeping its own link; then the sources that back most of the answer first. */
export function orderSources(items: EvidenceItem[]): Source[] {
  const out: Source[] = [];
  const byKey = new Map<string, Source>();
  for (const it of items) {
    const same = `${it.system}|${cleanEvidenceTitle(it)}|${(it.backs ?? []).map((b) => b.text).join("\u0001")}`;
    const key = it.thread ? `thread:${it.system}:${it.thread}` : `same:${same}`;
    const had = byKey.get(key);
    if (!had) {
      const fresh: Source = { ...it, messages: 1, records: [it] };
      out.push(fresh);
      byKey.set(key, fresh);
      continue;
    }
    const texts = new Set((had.backs ?? []).map((b) => b.text));
    had.backs = [...(had.backs ?? []), ...(it.backs ?? []).filter((b) => !texts.has(b.text))];
    had.read_in = [...new Set([...(had.read_in ?? []), ...(it.read_in ?? [])])];
    const factKeys = new Set((had.facts ?? []).map(factKey));
    had.facts = [...(had.facts ?? []), ...(it.facts ?? []).filter((f) => !factKeys.has(factKey(f)))];
    had.messages = (had.messages ?? 1) + 1;
    had.records = [...(had.records ?? []), it];
  }
  const weight = (s: Source) => new Set((s.backs ?? []).flatMap((b) => b.figures ?? [])).size + (s.backs ?? []).length;
  return out.map((s, i) => ({ s, i })).sort((a, b) => weight(b.s) - weight(a.s) || a.i - b.i).map((x) => x.s);
}

/** ``text`` with each backed sentence followed by the numbers of the sources backing it (a
 * table row: after its first cell, so the table stays a table). A sentence the text no longer
 * holds as written gets no number. */
export function citationMarks(text: string, sources: Source[]): string {
  const at = new Map<number, Set<number>>();
  sources.forEach((s, i) => {
    for (const b of s.backs ?? []) {
      const sentence = (b.sentence ?? "").trim();
      if (!sentence) continue;
      const start = text.indexOf(sentence);
      if (start < 0) continue;
      let pos = start + sentence.length;
      if (sentence.startsWith("|")) {
        const second = sentence.indexOf("|", 1);
        if (second < 0) continue;
        pos = start + second;
        while (pos > start && text[pos - 1] === " ") pos -= 1;
      }
      if (!at.has(pos)) at.set(pos, new Set());
      at.get(pos)!.add(i + 1);
    }
  });
  if (at.size === 0) return text;
  let out = "";
  let last = 0;
  for (const pos of [...at.keys()].sort((a, b) => a - b)) {
    out += text.slice(last, pos) + citeToken([...at.get(pos)!].sort((a, b) => a - b));
    last = pos;
  }
  return out + text.slice(last);
}

/** The app's own readable view of a source (record page, mail view, a query's rows). */
function Opens({ item, className, children }: { item: EvidenceItem; className: string; children: React.ReactNode }) {
  const inApp = safeHref(item.open_url);
  if (!inApp) return <span className={className}>{children}</span>;
  return <Link href={inApp} className={className} data-testid="answer-source-open">{children}</Link>;
}

/** "Portal ↗": the record in its own system, when it has a page there (the server's
 * ``external_url``, from the link its own capture holds); else what it is, why there is no
 * link on hover and in the panel's text (``noLinkReason``). */
function InSystem({ item, label }: { item: EvidenceItem; label: string }) {
  const ext = safeHref(item.external_url);
  const cls = "ml-1.5 text-[13px] font-normal text-faint";
  return ext ? (
    <a href={ext} target="_blank" rel="noreferrer" className={cn(cls, "hover:underline")} data-testid="answer-source-system">{label} {"\u2197"}</a>
  ) : <span className={cls} title={item.no_link ?? undefined} data-testid="answer-source-system">{label}</span>;
}

/** Why a source has no link to its own system, as the server says it (Sage 300 has no web
 * page; a Teams chat the reader is not in), shown as text; none when it has a link, or when
 * the custody line already says it (a message opened from another person's mailbox). */
export function noLinkReason(item: EvidenceItem): string | null {
  if (safeHref(item.external_url)) return null;
  const why = (item.no_link ?? "").trim();
  if (!why || mailCopy(why)) return null;
  return why;
}

type LeftOut = NonNullable<Answer["sources_left_out"]>;
const LEFT_OUT_WORDS: Record<LeftOut["kinds"][number], string> = {
  cache: "cache", hidden: "hidden-folder", database: "database", log: "log", temp: "temp",
};

/** "2 machine files were read and aren't listed (cache and log files)": the files a system
 * keeps for itself the answer read, said once, never left out silently. */
export function leftOutLine(left: LeftOut | null | undefined): string | null {
  if (!left || left.count < 1) return null;
  const kinds = listed(left.kinds.map((k) => LEFT_OUT_WORDS[k] ?? k));
  const one = left.count === 1;
  return `${left.count} machine ${one ? "file was" : "files were"} read and ${one ? "isn't" : "aren't"} listed (${kinds} ${one ? "file" : "files"})`;
}

/** A source's trail, opened under it: what its system and Workbench hold on record (the
 * server's ``custody``, read when opened, through the reader's door), then when the answer
 * read it and, for a calculated figure, what it was worked out from. */
function Trail({ item, cited, stepOf, steps }: { item: Source; cited: Cited[]; stepOf: ReadonlyMap<number, number>; steps: string[] }) {
  const [lines, setLines] = useState<string[] | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const sql = item.handle.startsWith("sql://");
  useEffect(() => {
    if (sql) { setLines([]); return; }
    const ctl = new AbortController();
    getSource(item.handle, 0, ctl.signal).then((v) => setLines(v.custody ?? [])).catch((e) => {
      if (!ctl.signal.aborted) setErr(plainError(e));
    });
    return () => ctl.abort();
  }, [item.handle, sql]);
  const read = (item.read_in ?? []).map((k) => ({ t: cited[k], n: stepOf.get(k) })).filter((r) => r.t);
  const ours: string[] = [];
  for (const r of read) {
    if (!r.n) continue;
    ours.push(`Read for this answer${r.t.as_of ? ` on ${formatDateTime(r.t.as_of)}` : ""} (step ${r.n})`);
  }
  if (sql) for (const r of read) if (r.n) ours.push(`Worked out by step ${r.n}: ${steps[r.n - 1]?.replace(/\.$/, "") ?? ""}`);
  return (
    <ol className="mt-1.5 space-y-1 border-l-2 border-border pl-3 text-[13.5px] leading-5 text-muted" data-testid="answer-source-trail">
      {lines === null && !err && <li className="text-faint">Reading its history</li>}
      {err && <li>Its history could not be read: {err}</li>}
      {(lines ?? []).map((l, i) => <li key={`s${i}`}>{l}</li>)}
      {[...new Set(ours)].map((l, i) => <li key={`a${i}`}>{l}</li>)}
    </ol>
  );
}

/** A title for a query result: what it read, as its step says it, short; else its tables. */
function resultTitle(item: Source, cited: Cited[], stepOf: ReadonlyMap<number, number>, steps: string[], viewNames: (t: Cited) => string): string {
  const k = (item.read_in ?? [])[0];
  const t = k !== undefined ? cited[k] : undefined;
  const n = k !== undefined ? stepOf.get(k) : undefined;
  const said = n ? steps[n - 1] : "";
  const words = said.replace(/^(?:Read|Looked across|Looked for)\s+/, "").replace(/\s*\([^()]*\)\.?$/, "").replace(/\.$/, "");
  const name = words && words.length <= 60 ? words : t ? viewNames(t) : cleanEvidenceTitle(item);
  return name.charAt(0).toUpperCase() + name.slice(1);
}

export function AnswerSources({ sources, cited, stepOf, steps, viewNames, scope, leftOut }: {
  sources: Source[];
  leftOut?: Answer["sources_left_out"];
  cited: Cited[];
  stepOf: ReadonlyMap<number, number>;
  steps: string[];
  viewNames: (t: Cited) => string;
  scope: string;
}) {
  const [all, setAll] = useState(false);
  const [lit, setLit] = useState<number | null>(null);
  const [open, setOpen] = useState<Record<number, boolean>>({});
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    // a marker in the answer was clicked: show that source
    const on = (e: Event) => {
      const d = (e as CustomEvent<{ scope: string; n: number }>).detail;
      if (!d || d.scope !== scope) return;
      if (d.n > SOURCES_FIRST) setAll(true);
      setLit(d.n);
      requestAnimationFrame(() => box.current?.querySelector(`[data-n="${d.n}"]`)?.scrollIntoView({ block: "center", behavior: "smooth" }));
    };
    window.addEventListener("workbench:show-source", on);
    return () => window.removeEventListener("workbench:show-source", on);
  }, [scope]);
  const machine = leftOutLine(leftOut);
  if (sources.length === 0 && !machine) return null;
  const whys = whyLines(sources);
  const shown = all ? sources : sources.slice(0, SOURCES_FIRST);
  return (
    <div ref={box} data-testid="answer-sources">
      <p className="text-meta font-semibold uppercase tracking-[0.02em] text-faint">Sources</p>
      <ol className="mt-1.5">
        {shown.map((item, i) => {
          const n = i + 1;
          const sql = item.handle.startsWith("sql://");
          const k = (item.read_in ?? [])[0];
          const rows = sql && k !== undefined ? cited[k]?.records : undefined;
          const title = sql ? resultTitle(item, cited, stepOf, steps, viewNames) : cleanEvidenceTitle(item);
          const kind = sql ? (rows !== undefined ? `${rows.toLocaleString("en-US")} ${rows === 1 ? "row" : "rows"}` : "rows") : groupLabelFor(item);
          const others = !item.thread ? (item.records ?? []).slice(1) : [];
          return (
            <li key={`${item.handle}-${i}`} data-n={n}
              className={cn("grid grid-cols-[28px_1fr] gap-x-2.5 border-b border-border py-3.5 last:border-0", lit === n && "bg-accent-soft/60")}
              data-testid="answer-source">
              <span className="mt-px flex h-[22px] items-center justify-center rounded-[5px] bg-accent-soft text-[12px] font-semibold text-accent">{n}</span>
              <div className="min-w-0">
                <Opens item={item} className="text-[15.5px] font-semibold leading-snug text-fg hover:underline">{title}</Opens>
                <InSystem item={item} label={kind} />
                {(item.messages ?? 1) > 1 && (
                  <span className="ml-1.5 text-[13px] text-faint">
                    {item.thread ? `${item.messages} messages in the thread` : <>
                      {/* the records read alike (same title, same sentences): each opens as the 2nd, 3rd… */}
                      {`${others.length} more ${others.length === 1 ? "record reads" : "records read"} the same: `}
                      {others.map((r, j) => (
                        <Fragment key={j}>{j > 0 && " \u00b7 "}<Opens item={r} className="hover:underline">{ordinal(j + 2)}</Opens></Fragment>
                      ))}
                    </>}
                  </span>
                )}
                <p className="mt-1 text-[15px] leading-[1.55] text-muted" data-testid="answer-source-why">
                  {whys[i]}
                </p>
                {noLinkReason(item) && (
                  <p className="mt-1 text-[13px] text-faint" data-testid="answer-source-no-link">{noLinkReason(item)}</p>
                )}
                <p className="mt-1 text-[13px] text-faint" data-testid="answer-source-custody">
                  {custody(item, cited, stepOf, viewNames)}
                  {" \u00b7 "}
                  <button type="button" onClick={() => setOpen((o) => ({ ...o, [n]: !o[n] }))} aria-expanded={!!open[n]}
                    className="cursor-pointer text-faint underline-offset-2 hover:text-fg hover:underline" data-testid="answer-source-trail-toggle">
                    {open[n] ? "Hide trail" : "Trail"}
                  </button>
                </p>
                {open[n] && <Trail item={item} cited={cited} stepOf={stepOf} steps={steps} />}
              </div>
            </li>
          );
        })}
      </ol>
      {!all && sources.length > SOURCES_FIRST && (
        <button type="button" onClick={() => setAll(true)}
          className="mt-3 cursor-pointer rounded-lg border border-border px-3.5 py-2 text-[14px] text-accent hover:bg-accent-soft"
          data-testid="answer-sources-all">
          Show all {sources.length} sources
        </button>
      )}
      {machine && <p className="mt-3 text-[13px] text-faint" data-testid="answer-sources-left-out">{machine}</p>}
    </div>
  );
}

type Tone = "ok" | "warn" | "bad" | "none";

/** The one status line at the top of the panel, only when something is wrong (amber, red) or
 * unchecked (grey); none when all checks out, the numbered sources being the proof. */
export function statusOf(chk: Answer["check"] | null | undefined, inspect: Answer["inspect"] | null | undefined, checkLine: (c: NonNullable<Answer["check"]>) => string): { tone: Tone; lead: string; rest: string } {
  const notFound = inspect?.not_found ?? [];
  const body = (p: string) => p.replace(/^(?:Checked|Check found a problem|Not checked):\s*/, "").replace(/\.$/, "");
  if (inspect?.status === "disagrees") return { tone: "bad", lead: "", rest: `The check found a conflict: ${body(inspect.plain)}.` };
  if (notFound.length > 0) {
    return { tone: "warn", lead: "", rest: `${notFound.length} ${notFound.length === 1 ? "number isn't" : "numbers aren't"} in any record read: ${notFound.join(", ")}` };
  }
  if (chk && (chk.status === "flagged" || chk.status === "disagrees")) {
    return { tone: chk.status === "disagrees" ? "bad" : "warn", lead: "", rest: checkLine(chk) };
  }
  if (inspect && Array.isArray(inspect.not_found) && inspect.status !== "not_checked") return { tone: "ok", lead: "", rest: "" };
  if (chk && (chk.status === "checked" || chk.status === "repaired")) return { tone: "ok", lead: "", rest: "" };
  return { tone: "none", lead: "", rest: "Numbers not checked" };
}

export function StatusLine({ tone, lead, rest }: { tone: Tone; lead: string; rest: string }) {
  if (tone === "ok" || (!lead && !rest)) return null;
  const dot = { ok: "bg-ok", warn: "bg-risk", bad: "bg-late", none: "bg-faint" }[tone];
  return (
    <p className={cn("flex items-baseline gap-2.5 border-b border-border pb-4 text-[15px]", { warn: "text-risk", bad: "text-late", ok: "text-muted", none: "text-muted" }[tone])} data-testid="answer-status" data-tone={tone}>
      <span className={cn("size-2 shrink-0 -translate-y-px rounded-full", dot)} aria-hidden />
      <span>{lead && <span className="font-semibold text-fg">{lead}</span>}{lead && rest ? " " : ""}{rest}</span>
    </p>
  );
}
