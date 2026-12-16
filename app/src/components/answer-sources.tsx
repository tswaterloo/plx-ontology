"use client";

// The sources an answer used, under it, numbered as the markers in its text: for each, what it
// is (its title, the link that opens it), why it was used (the claim of the answer it backs, in
// a short plain sentence) and where it was read (system, table, step, when the data was read;
// for a message, whose mailbox it was captured from). The backing, the reads and an email's
// thread come from the server (``operator_api/ask_backs``); nothing here decides what a source
// holds.

import { clockET, formatDate, safeHref } from "@/lib/format";
import { outsideCodeFences } from "@/lib/markdown";
import { citeToken, FIGURE_CLOSE, FIGURE_OPEN } from "@/lib/citations";
import { listed } from "@/lib/plain-working";
import type { Answer, EvidenceItem } from "@/lib/types";
import { deduplicateEvidence, groupLabelFor } from "./evidence-list";
import { colLabel } from "./answer-format";

type Cited = NonNullable<Answer["cited"]>[number];
export type Source = EvidenceItem & { messages?: number; records?: EvidenceItem[] };

/** About how long the "why" line runs, cut at a word boundary. */
const WHY_CHARS = 90;


/** Cut ``s`` at a word boundary near ``n`` characters, saying so with "…". */
function cut(s: string, n: number): string {
  if (s.length <= n) return s;
  const sp = s.lastIndexOf(" ", n);
  return `${s.slice(0, sp > n / 2 ? sp : n).replace(/[\s,;:·(]+$/, "")}…`;
}

type Fact = NonNullable<EvidenceItem["facts"]>[number];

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
    if (back && s.can_open !== false && s.handle.startsWith("sql://")) return "Read for the answer; open its rows to see what it holds.";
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
export function custody(item: Source, cited: Cited[], stepOf: ReadonlyMap<number, number>, viewNames: (t: Cited) => string, label = groupLabelFor): string {
  const reads = (item.read_in ?? []).map((k) => ({ t: cited[k], step: stepOf.get(k) })).filter((r) => !!r.t);
  const steps = [...new Set(reads.map((r) => r.step).filter((s): s is number => !!s))].sort((a, b) => a - b);
  const parts: string[] = [];
  const copy = mailCopy(item.no_link);
  if (copy) return copy;
  // a query result: the system its rows were read from (the item's), never "calculation"
  const system = item.handle.startsWith("sql://") ? (item.system === "Query" ? "" : item.system) : label(item);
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

type Back = NonNullable<EvidenceItem["backs"]>[number];

function factKey(f: Fact): string {
  return JSON.stringify([f.column, f.label, f.value, f.phrase ?? ""]);
}

/** Duplicate captures of one handle and messages in one thread may contribute
 * different cells or figures. The same display text can have different anchors. */
function mergeEvidenceDetails(a: EvidenceItem, b: EvidenceItem) {
  const backs = new Map<string, Back>();
  for (const back of [...(a.backs ?? []), ...(b.backs ?? [])]) {
    const key = JSON.stringify([back.text, back.sentence]);
    const previous = backs.get(key);
    backs.set(key, previous
      ? { ...previous, figures: [...new Set([...(previous.figures ?? []), ...(back.figures ?? [])])] }
      : back);
  }
  const facts = new Map<string, Fact>();
  for (const fact of [...(a.facts ?? []), ...(b.facts ?? [])]) {
    const key = factKey(fact);
    if (!facts.has(key) || fact.figure) facts.set(key, fact);
  }
  return {
    backs: [...backs.values()],
    facts: [...facts.values()],
    read_in: [...new Set([...(a.read_in ?? []), ...(b.read_in ?? [])])],
  };
}

/** Keep exact identity local to the answer's numbered citations. Card evidence
 * has its own display rules for combining repeated captures. */
function exactEvidence(items: EvidenceItem[]): EvidenceItem[] {
  const sources = new Map<string, EvidenceItem>();
  for (const item of items) {
    const key = item.handle ? JSON.stringify(["handle", item.handle])
      : item.external_url ? JSON.stringify(["url", item.system, item.external_url])
      : JSON.stringify(["unidentified", sources.size]);
    const previous = sources.get(key);
    if (!previous) {
      sources.set(key, item);
      continue;
    }
    // Reuse the existing choice of links, title and metadata only after identity matches.
    const [merged] = deduplicateEvidence([previous, item]);
    sources.set(key, { ...merged, ...mergeEvidenceDetails(previous, item) });
  }
  return [...sources.values()];
}

/** Only identical contributions with their own record links can share a number.
 * A calculation needs its exact result handle. Email threads are grouped by the server ID. */
function sourceGroup(item: EvidenceItem): string | null {
  if (item.thread) return JSON.stringify(["thread", item.system, item.thread]);
  if (item.handle.startsWith("sql://") || !item.backs?.length || !safeHref(item.open_url)) return null;
  return JSON.stringify(["record", item.system, item.kind, item.title, item.who, item.when, item.opened,
    item.excerpt, item.no_link, item.why, item.external_label, item.opens_copy, item.copy_label,
    item.read_in, item.backs, item.facts]);
}

export function orderSources(items: EvidenceItem[]): Source[] {
  const out: Source[] = [];
  const byKey = new Map<string, Source>();
  for (const it of exactEvidence(items)) {
    const key = sourceGroup(it);
    const had = key === null ? undefined : byKey.get(key);
    if (!had) {
      const fresh: Source = { ...it, messages: 1, records: [it] };
      out.push(fresh);
      if (key !== null) byKey.set(key, fresh);
      continue;
    }
    if (it.thread) Object.assign(had, mergeEvidenceDetails(had, it));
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
  return answerMarks(text, sources, false);
}

export type FigureLinks = Map<string, number[][]>;

/** Resolve within one rendered answer. An omitted mark or a changed label
 * makes occurrence order ambiguous, so keep all of the figure's sources. */
export function clickedSources(links: FigureLinks, figure: string, button?: HTMLButtonElement) {
  const groups = links.get(figure);
  const body = button?.closest("[data-answer-complete]");
  if (!groups || groups.length < 2 || !body || !button) return;
  const marks = Array.from(body.querySelectorAll("button.ans-fig")).filter((b) => b.textContent === figure);
  if (marks.length !== groups.length) return;
  return groups[marks.indexOf(button)];
}

/** Match a server anchor as written, without accepting a partial word,
 * a numeric suffix or the front of a decimal amount. */
function sentencePositions(prose: string, sentence: string) {
  const found: number[] = [];
  if (!sentence) return found;
  for (let at = prose.indexOf(sentence); at >= 0; at = prose.indexOf(sentence, at + sentence.length)) {
    const before = prose[at - 1] ?? "";
    const after = prose.slice(at + sentence.length, at + sentence.length + 2);
    if (/^\w/.test(sentence) && /\w/.test(before)) continue;
    if (/\w$/.test(sentence) && /^\w/.test(after)) continue;
    if (/^\d/.test(sentence) && /[.,+−-]/.test(before)) continue;
    if (/\d$/.test(sentence) && /^[.,]\d/.test(after)) continue;
    if (/\d[.,]$/.test(sentence) && /^\d/.test(after)) continue;
    found.push(at);
  }
  return found;
}

/** ``citationMarks`` and, with ``figures``, each figure a source holds (``backs[].figures``, as
 * the server matched them) marked where its backed sentence says it, so the figure opens where
 * it came from; ``figures`` leaves out what the answer already links (its record numbers).
 * Only prose: a table row's figures open from the row's source number. */
export function answerMarks(text: string, sources: Source[], figures: false | ((f: string) => boolean) = false,
                            links?: FigureLinks): string {
  const at = new Map<number, Set<number>>();
  const wraps: { start: number; end: number; f: string; group: Set<number> }[] = [];
  const unplaced = new Set<string>();
  const prose = outsideCodeFences(text);
  // Wrapping any part of a Markdown link would split the link before parsing.
  const literals = [...prose.matchAll(/\[[^\]\n]*\]\([^\s)]*\)|`[^`\r\n]+`|(?:\w[\w+.-]*:\/\/)\S+/g)]
    .map((m) => ({ start: m.index, end: m.index + m[0].length }));
  const protectedSpan = (start: number, end: number) =>
    literals.some((literal) => start < literal.end && end > literal.start);
  const positions = new Map<string, number[]>();
  sources.forEach((s, i) => {
    for (const b of s.backs ?? []) {
      const sentence = (b.sentence ?? "").trim();
      const copies = positions.get(sentence) ?? sentencePositions(prose, sentence);
      positions.set(sentence, copies);
      const start = copies[0];
      // Older answers may have partial or repeated sentence anchors. Keep all
      // evidence choices if any source of the figure cannot be placed uniquely.
      if (copies.length !== 1 || sentence.startsWith("|")) {
        for (const f of b.figures ?? []) unplaced.add(f);
      }
      if (start === undefined) continue;
      let pos = start + sentence.length;
      if (sentence.startsWith("|")) {
        const second = sentence.indexOf("|", 1);
        if (second < 0) continue;
        pos = start + second;
        while (pos > start && text[pos - 1] === " ") pos -= 1;
      } else if (figures) {
        for (const f of b.figures ?? []) {
          if (!figures(f)) continue;
          const rx = new RegExp(`(?<![\\w.,+\u27ea−-])${f.replace(/[.*+?^${}()|[\]\\$]/g, "\\$&")}(?![\\d\u27eb]|[.,]\\d)`, "g");
          const hits = [...sentence.matchAll(rx)];
          if (!hits.length) { unplaced.add(f); continue; }
          // Each exact occurrence is clickable. When the same sentence occurs
          // twice its back has no position, so both keep the full chooser.
          for (const pos of copies) {
            for (const m of hits) {
              const from = pos + m.index;
              const end = from + f.length;
              if (protectedSpan(from, end)) { unplaced.add(f); continue; }
              const previous = wraps.find((o) => o.start < end && from < o.end);
              if (!previous) wraps.push({ start: from, end, f, group: new Set([i + 1]) });
              else if (previous.start === from && previous.f === f) previous.group.add(i + 1);
              else unplaced.add(f);
            }
          }
        }
      }
      if (protectedSpan(pos, pos)) continue;
      if (!at.has(pos)) at.set(pos, new Set());
      at.get(pos)!.add(i + 1);
    }
  });
  if (at.size === 0 && wraps.length === 0) return text;
  // each place's inserts in order: a figure closes, the numbers follow, the next figure opens
  const ins = new Map<number, { close: string; cite: string; open: string }>();
  const slot = (p: number) => ins.get(p) ?? (ins.set(p, { close: "", cite: "", open: "" }), ins.get(p)!);
  for (const w of wraps) { slot(w.start).open += FIGURE_OPEN; slot(w.end).close += FIGURE_CLOSE; }
  if (links && !text.includes(FIGURE_OPEN)) {
    // Sources are ranked independently of where each figure occurs.
    for (const w of wraps.sort((a, b) => a.start - b.start)) {
      if (unplaced.has(w.f)) continue;
      const groups = links.get(w.f) ?? [];
      groups.push([...w.group]);
      links.set(w.f, groups);
    }
  }
  // one mark after the claims it backs (12-15 walk A2: "[1–2, 4] … [1–2, 4]" back to back): a
  // mark whose next one in the same paragraph names the same sources is left to that one
  const order = [...at.keys()].sort((a, b) => a - b);
  const same = (x: Set<number>, y: Set<number>) => x.size === y.size && [...x].every((n) => y.has(n));
  for (let k = 0; k < order.length - 1; k++) {
    const here = order[k];
    const next = order[k + 1];
    if (!text.slice(here, next).includes("\n") && same(at.get(here)!, at.get(next)!)) at.delete(here);
  }
  for (const [p, ns] of at) slot(p).cite = citeToken([...ns].sort((a, b) => a - b));
  let out = "";
  let last = 0;
  for (const p of [...ins.keys()].sort((a, b) => a - b)) {
    const x = ins.get(p)!;
    out += text.slice(last, p) + x.close + x.cite + x.open;
    last = p;
  }
  return out + text.slice(last);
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
