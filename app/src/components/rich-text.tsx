"use client";

import dynamic from "next/dynamic";
import { Fragment, useState, type ReactNode } from "react";
import { Check, Copy, Workflow } from "@/lib/icons";
import { inlines, type Block, type Inline } from "@/lib/markdown";
import { RecordChip } from "@/components/answer-format";
import { recordIndexKeys } from "@/lib/record-match";
import { CITE_RE, FIGURE_MARK_RE, withCites, withFigures } from "@/lib/citations";
import { useLater } from "@/lib/use-later";

function DiagramSkeleton() {
  return (
    <div
      data-testid="diagram-streaming"
      aria-busy="true"
      className="flex min-h-[168px] flex-col items-center justify-center gap-2 rounded-xl border border-border/80 bg-[var(--w-canvas,var(--bg))] p-6 text-muted"
    >
      <div className="flex items-center gap-2 text-[13px] font-medium text-fg">
        <Workflow className="size-4 shrink-0 text-muted" strokeWidth={2} aria-hidden />
        <span>Drawing diagram...</span>
      </div>
      <div className="h-2 w-48 rounded bg-surface-2 skeleton-shimmer" />
      <div className="h-2 w-32 rounded bg-surface-2/80 skeleton-shimmer" />
    </div>
  );
}

import { fastLazy } from "@/lib/fast-lazy";
const AskDiagramCard = fastLazy(
  () => import("./ask-diagram-card").then((m) => m.AskDiagramCard),
  () => <DiagramSkeleton />,
);

function diagramKind(lang: string, code: string): "svg" | "mermaid" | null {
  const norm = lang.trim().toLowerCase();
  if (norm === "svg") return "svg";
  if (norm === "mermaid") return "mermaid";
  if (norm === "xml" && code.trimStart().startsWith("<svg")) return "svg";
  return null;
}

function CodeBlockCard({ lang, code }: { lang: string; code: string }) {
  const later = useLater();
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(code);
        setCopied(true);
        later(() => setCopied(false), 1800);
        return;
      }
    } catch {
      // ignore clipboard errors
    }
  };
  const label = lang ? lang.toUpperCase() : "TEXT";
  return (
    <div
      data-testid="ask-code-block"
      data-lang={lang || "text"}
      className="min-w-0 max-w-full overflow-hidden rounded-xl border border-border/80 bg-[var(--w-canvas,var(--bg))] shadow-2xs"
    >
      <div className="flex items-center justify-between gap-2 border-b border-border/70 bg-surface/50 px-3 py-1">
        <span className="font-mono text-[10.5px] font-medium uppercase tracking-[0.04em] text-muted">
          {label}
        </span>
        <button
          type="button"
          onClick={() => void copy()}
          data-testid="code-block-copy"
          className="inline-flex h-6 items-center gap-1 rounded-md border border-transparent px-1.5 text-[11.5px] font-medium text-muted transition-colors hover:border-border hover:bg-surface-2 hover:text-fg cursor-pointer"
        >
          {copied ? (
            <Check className="size-3 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
          ) : (
            <Copy className="size-3 shrink-0" strokeWidth={2} aria-hidden />
          )}
          <span>{copied ? "Copied" : "Copy"}</span>
        </button>
      </div>
      <pre className="max-w-full overflow-x-auto p-3.5 font-mono text-[12.5px] leading-[1.45] text-fg whitespace-pre">
        <code>{code}</code>
      </pre>
    </div>
  );
}

function FencedBlock({ lang, code, closed }: { lang: string; code: string; closed: boolean }) {
  const kind = diagramKind(lang, code);
  if (kind) {
    if (!closed) return <DiagramSkeleton />;
    return <AskDiagramCard lang={kind} source={code} />;
  }
  return <CodeBlockCard lang={lang} code={code} />;
}

const INLINE_CODE_RE = /(`[^`\n]+`)/g;
const RECORD_TOKEN_RE = /\b(PO[- ]?\d{4,7}|SO[- ]?\d{4,7}|AO[- ]?\d{4,7}[A-Z]?|BC-\d{4,7}[A-Z]?)\b/g;

/** Ensure currency & comma-grouped decimal amounts never drop a trailing zero (e.g. "522,285.5" -> "522,285.50"). */
export function normalizeCurrencyTrailingZeros(text: string): string {
  return text
    .replace(/\b(CAD|USD|EUR|GBP)\s+(\d{1,3}(?:,\d{3})*\.\d)(?!\d)/g, "$1 $20")
    .replace(/(\$|CA\$|US\$|€|£)(\d{1,3}(?:,\d{3})*\.\d)(?!\d)/g, "$1$20")
    .replace(/(\d{1,3}(?:,\d{3})*\.\d)\s+(CAD|USD|EUR|GBP)\b/g, "$10 $2")
    .replace(/\b(\d{1,3}(?:,\d{3})+\.\d)(?!\d)/g, "$10");
}

function isKnownRecordToken(token: string, knownRecords?: ReadonlySet<string>): boolean {
  if (!knownRecords) return true;
  if (knownRecords.size === 0) return false;
  return recordIndexKeys(token).some((k) => knownRecords.has(k));
}

function renderTextWithRecords(
  text: string,
  linkRecords: boolean,
  keyPrefix: string,
  knownRecords?: ReadonlySet<string>,
): ReactNode {
  if (!linkRecords || !RECORD_TOKEN_RE.test(text)) return checked(text);
  RECORD_TOKEN_RE.lastIndex = 0;
  const out: ReactNode[] = [];
  let last = 0;
  let match: RegExpExecArray | null;
  while ((match = RECORD_TOKEN_RE.exec(text)) !== null) {
    const idx = match.index;
    const token = match[1];
    if (!isKnownRecordToken(token, knownRecords)) {
      continue;
    }
    if (idx > last) out.push(<Fragment key={`${keyPrefix}-t-${last}`}>{checked(text.slice(last, idx))}</Fragment>);
    const kind = token.startsWith("BC-")
      ? "Batch"
      : token.startsWith("AO")
        ? "Assembly order"
        : token.startsWith("SO")
          ? "Sales order"
          : "Purchase order";
    out.push(
      <RecordChip
        key={`${keyPrefix}-r-${idx}`}
        value={token}
        kind={kind}
        className="rec-link inline font-medium underline decoration-border-strong underline-offset-2 hover:decoration-fg cursor-pointer"
      />,
    );
    last = idx + match[0].length;
  }
  if (last === 0) return checked(text);
  if (last < text.length) out.push(<Fragment key={`${keyPrefix}-t-${last}`}>{checked(text.slice(last))}</Fragment>);
  return out;
}

const MD_LINK_RE = /\[([^\]\n]+)\]\(([^)\s]*)\)/g;

/** Where a link target goes: a web link as written; a source handle is a mark the server resolves (``ask_refs.marked``), so one that is still here never resolved: label only. */
function handleHref(target: string): string | null {
  return /^https?:\/\/[^\s]+$/i.test(target) ? target : null;
}

function renderCodeAware(
  text: string,
  linkRecords: boolean,
  keyPrefix: string,
  knownRecords?: ReadonlySet<string>,
): ReactNode {
  // Recursion must consume a complete token. An unmatched delimiter is plain text.
  if (text.search(CITE_RE) >= 0) {
    // the answer's citation numbers, each a small marker pointing at its source
    return withCites(text, (part, key) => renderCodeAware(part, linkRecords, `${keyPrefix}-${key}`, knownRecords));
  }
  if (text.search(FIGURE_MARK_RE) >= 0) {
    // the answer's figures a source holds, each opening where it came from
    return withFigures(text, (part, key) => renderCodeAware(part, linkRecords, `${keyPrefix}-${key}`, knownRecords));
  }
  if (MD_LINK_RE.test(text)) {
    MD_LINK_RE.lastIndex = 0;
    // a Markdown link: a web link opens; any other target (an unresolved handle) shows its label only
    const out: ReactNode[] = [];
    let at = 0;
    for (const m of text.matchAll(MD_LINK_RE)) {
      const i = m.index ?? 0;
      out.push(<Fragment key={`${keyPrefix}-l${i}`}>{renderCodeAware(text.slice(at, i), linkRecords, `${keyPrefix}-l${i}`, knownRecords)}</Fragment>);
      const href = handleHref(m[2]);
      out.push(
        href ? (
          <a key={`${keyPrefix}-a${i}`} href={href} className="rec-link inline font-medium underline decoration-border-strong underline-offset-2 hover:decoration-fg" {...(/^https?:/i.test(m[2]) ? { target: "_blank", rel: "noopener noreferrer" } : {})}>
            {m[1]}
          </a>
        ) : (
          <Fragment key={`${keyPrefix}-a${i}`}>{m[1]}</Fragment>
        ),
      );
      at = i + m[0].length;
    }
    out.push(<Fragment key={`${keyPrefix}-lend`}>{renderCodeAware(text.slice(at), linkRecords, `${keyPrefix}-lend`, knownRecords)}</Fragment>);
    return out;
  }
  const fixed = normalizeCurrencyTrailingZeros(text);
  if (!fixed.includes("`")) return renderTextWithRecords(fixed, linkRecords, keyPrefix, knownRecords);
  const parts = fixed.split(INLINE_CODE_RE);
  return parts.map((part, idx) => {
    if (!part) return null;
    if (part.length >= 2 && part.startsWith("`") && part.endsWith("`")) {
      return (
        <code
          key={`${keyPrefix}-c-${idx}`}
          className="rounded bg-surface-2 px-1 py-0.5 font-mono text-[0.87em] text-fg"
        >
          {part.slice(1, -1)}
        </code>
      );
    }
    return (
      <Fragment key={`${keyPrefix}-p-${idx}`}>
        {renderTextWithRecords(part, linkRecords, `${keyPrefix}-p-${idx}`, knownRecords)}
      </Fragment>
    );
  });
}

export function Inlines({
  xs,
  map = (s) => s,
  linkRecords = false,
  knownRecords,
}: {
  xs: Inline[];
  map?: (s: string) => string;
  linkRecords?: boolean;
  knownRecords?: ReadonlySet<string>;
}) {
  return (
    <>
      {xs.map((x, i) =>
        x.bold ? (
          <strong key={i} className="font-semibold">
            {renderCodeAware(map(x.text), linkRecords, `b-${i}`, knownRecords)}
          </strong>
        ) : (
          <Fragment key={i}>{renderCodeAware(map(x.text), linkRecords, `n-${i}`, knownRecords)}</Fragment>
        ),
      )}
    </>
  );
}

/** A figure the answer check could not tie to a record it read, as the server marks it ("9 (unverified)"). */
const UNVERIFIED = /([^\s(]+) \(unverified\)/g;

/**
 * Text with each "<figure> (unverified)" shown as the figure under a dotted underline whose
 * tooltip says why: the check stays visible without breaking the sentence. The words stay for
 * screen readers (and copy), so nothing the server marked is dropped.
 */
export function checked(text: string): ReactNode {
  if (!text.includes("(unverified)")) return text;
  const out: ReactNode[] = [];
  let at = 0;
  for (const m of text.matchAll(UNVERIFIED)) {
    out.push(text.slice(at, m.index));
    out.push(
      <span key={m.index} className="cursor-help underline decoration-late-line decoration-dotted decoration-[1.5px] underline-offset-[3px]" title="Not found in the records this answer read: check it before you rely on it" data-unverified="">
        {m[1]}
        <span className="sr-only"> (unverified)</span>
      </span>,
    );
    at = (m.index ?? 0) + m[0].length;
  }
  out.push(text.slice(at));
  return out;
}

type NestedItem = { inlines: Inline[]; level: number };
type NestedBlock =
  | { kind: "p"; inlines: Inline[] }
  | { kind: "h"; level: 1 | 2 | 3; inlines: Inline[] }
  | { kind: "hr" }
  | { kind: "ul"; items: NestedItem[] }
  | { kind: "ol"; items: NestedItem[] }
  | { kind: "quote"; lines: Inline[][] }
  | { kind: "code"; lang: string; code: string; closed: boolean };

const UNORDERED_BULLET_RE = /^(\s*)[-*•]\s+(.*)$/;
const ORDERED_BULLET_RE = /^(\s*)\d{1,2}[.)]\s+(.*)$/;
const HEADING_LINE_RE = /^\s{0,3}(#{1,6})\s+(.*)$/;
const HR_LINE_RE = /^\s*(?:---+|\*\*\*+|___+)\s*$/;
const BLOCKQUOTE_LINE_RE = /^\s*>\s?(.*)$/;
const FENCE_OPEN_RE = /^\s*(`{3,})\s*([A-Za-z0-9_+-]*)\s*$/;

/** Parse markdown while preserving headings, dividers, nested bullet/numbered lists, blockquotes, and fenced code/diagram blocks. */
export function parseNestedMarkdown(text: string | null | undefined): NestedBlock[] {
  if (!text) return [];
  const blocks: NestedBlock[] = [];
  let para: string[] = [];
  let list: { kind: "ul" | "ol"; items: NestedItem[] } | null = null;
  let quote: Inline[][] | null = null;
  let fenceLen = 0;
  let fenceLang = "";
  let fenceLines: string[] = [];
  const flushPara = () => {
    if (para.length) blocks.push({ kind: "p", inlines: inlines(para.join(" ").replace(/\s+/g, " ").trim()) });
    para = [];
  };
  const flushList = () => {
    if (list && list.items.length) blocks.push({ kind: list.kind, items: list.items });
    list = null;
  };
  const flushQuote = () => {
    if (quote && quote.length) blocks.push({ kind: "quote", lines: quote });
    quote = null;
  };
  for (const raw of text.replace(/\r\n?/g, "\n").split("\n")) {
    if (fenceLen > 0) {
      if (new RegExp(`^\\s*\`{${fenceLen},}\\s*$`).test(raw)) {
        blocks.push({ kind: "code", lang: fenceLang, code: fenceLines.join("\n"), closed: true });
        fenceLen = 0;
        fenceLang = "";
        fenceLines = [];
      } else {
        fenceLines.push(raw);
      }
      continue;
    }
    const fm = FENCE_OPEN_RE.exec(raw);
    if (fm) {
      flushPara();
      flushList();
      flushQuote();
      fenceLen = fm[1].length;
      fenceLang = (fm[2] ?? "").toLowerCase();
      fenceLines = [];
      continue;
    }
    const line = raw.trimEnd();
    if (!line.trim()) {
      flushPara();
      flushList();
      flushQuote();
      continue;
    }
    if (HR_LINE_RE.test(line)) {
      flushPara();
      flushList();
      flushQuote();
      blocks.push({ kind: "hr" });
      continue;
    }
    const qm = BLOCKQUOTE_LINE_RE.exec(line);
    if (qm) {
      flushPara();
      flushList();
      const body = qm[1].trim();
      if (body) (quote ??= []).push(inlines(body));
      continue;
    }
    const um = UNORDERED_BULLET_RE.exec(line);
    const om = um ? null : ORDERED_BULLET_RE.exec(line);
    if (um || om) {
      flushPara();
      flushQuote();
      const match = (um ?? om)!;
      const nextKind: "ul" | "ol" = um ? "ul" : "ol";
      if (list && list.kind !== nextKind) flushList();
      const spaces = match[1].replace(/\t/g, "  ").length;
      const level = spaces >= 4 ? 2 : spaces >= 2 ? 1 : 0;
      (list ??= { kind: nextKind, items: [] }).items.push({ inlines: inlines(match[2].trim()), level });
      continue;
    }
    const hm = HEADING_LINE_RE.exec(line);
    if (hm) {
      flushPara();
      flushList();
      flushQuote();
      const hashes = hm[1].length;
      const level: 1 | 2 | 3 = hashes <= 1 ? 1 : hashes === 2 ? 2 : 3;
      const headingText = hm[2].replace(/\*\*/g, "").trim();
      if (headingText) {
        blocks.push({ kind: "h", level, inlines: [{ text: headingText }] });
      }
      continue;
    }
    if (quote) {
      quote.push(inlines(line.trim()));
      continue;
    }
    if (list) {
      const last = list.items[list.items.length - 1];
      last.inlines = inlines(last.inlines.map((i) => (i.bold ? `**${i.text}**` : i.text)).join("") + " " + line.trim());
      continue;
    }
    para.push(line.trim());
  }
  if (fenceLen > 0) {
    blocks.push({ kind: "code", lang: fenceLang, code: fenceLines.join("\n"), closed: false });
  }
  flushPara();
  flushList();
  flushQuote();
  return blocks.filter((b) =>
    b.kind === "hr"
      ? true
      : b.kind === "p" || b.kind === "h"
        ? b.inlines.some((i) => i.text.trim())
        : b.kind === "quote"
          ? b.lines.length > 0
          : b.kind === "code"
            ? b.code.length > 0 || !b.closed
            : b.items.length > 0,
  );
}

/** Parsed markdown as React elements: headings, paragraphs, dividers, blockquotes, and bullet/numbered lists, bold and inline code kept, no HTML. */
export function RichText({
  blocks,
  rawText,
  map,
  className,
  linkRecords = false,
  knownRecords,
}: {
  blocks?: Block[];
  rawText?: string;
  map?: (s: string) => string;
  className?: string;
  linkRecords?: boolean;
  knownRecords?: ReadonlySet<string>;
}) {
  if (rawText !== undefined) {
    const nested = parseNestedMarkdown(rawText);
    return (
      <div className={className}>
        {nested.map((b, i) =>
          b.kind === "h" ? (
            b.level <= 2 ? (
              <h2
                key={i}
                className="mt-6 mb-2.5 text-[18px] leading-[1.35] font-semibold tracking-[-0.01em] text-fg first:mt-0"
              >
                <Inlines xs={b.inlines} map={map} linkRecords={linkRecords} knownRecords={knownRecords} />
              </h2>
            ) : (
              <h3
                key={i}
                className="mt-5 mb-2 text-[16px] leading-[1.4] font-semibold text-fg first:mt-0"
              >
                <Inlines xs={b.inlines} map={map} linkRecords={linkRecords} knownRecords={knownRecords} />
              </h3>
            )
          ) : b.kind === "hr" ? (
            <hr key={i} className="my-5 border-border/60" />
          ) : b.kind === "p" ? (
            <p key={i} className={i > 0 ? "mt-3.5" : undefined}
              data-standalone-bold={b.inlines.length === 1 && b.inlines[0].bold || undefined}>
              <Inlines xs={b.inlines} map={map} linkRecords={linkRecords} knownRecords={knownRecords} />
            </p>
          ) : b.kind === "code" ? (
            <div key={i} className={i > 0 ? "mt-3.5" : undefined}>
              <FencedBlock lang={b.lang} code={b.code} closed={b.closed} />
            </div>
          ) : b.kind === "quote" ? (
            <blockquote
              key={i}
              className={`${i > 0 ? "mt-3.5 " : ""}space-y-1.5 border-l-2 border-border-strong pl-3.5 text-muted`}
            >
              {b.lines.map((ln, li) => (
                <p key={li}>
                  <Inlines xs={ln} map={map} linkRecords={linkRecords} knownRecords={knownRecords} />
                </p>
              ))}
            </blockquote>
          ) : b.kind === "ol" ? (
            <ol key={i} className={`${i > 0 ? "mt-3 " : ""}list-decimal space-y-1.5 pl-5`}>
              {b.items.map((it, j) => (
                <li
                  key={j}
                  className={it.level === 2 ? "ml-8" : it.level === 1 ? "ml-5" : undefined}
                >
                  <Inlines xs={it.inlines} map={map} linkRecords={linkRecords} knownRecords={knownRecords} />
                </li>
              ))}
            </ol>
          ) : (
            <ul
              key={i}
              className={`${i > 0 ? "mt-3 " : ""}list-disc space-y-1.5 pl-5`}
              data-sentence-leads={b.items.every(({ level, inlines: [lead, body] }) =>
                level === 0 && lead?.bold && body?.text.trim() && /\p{Sentence_Terminal}$/u.test(lead.text.trimEnd())
              ) || undefined}
            >
              {b.items.map((it, j) => (
                <li
                  key={j}
                  className={
                    it.level === 2
                      ? "ml-8 list-[square]"
                      : it.level === 1
                        ? "ml-5 list-[circle]"
                        : undefined
                  }
                >
                  <Inlines xs={it.inlines} map={map} linkRecords={linkRecords} knownRecords={knownRecords} />
                </li>
              ))}
            </ul>
          ),
        )}
      </div>
    );
  }
  return (
    <div className={className}>
      {(blocks ?? []).map((b, i) => {
        if (b.kind === "code") {
          return (
            <div key={i} className={i > 0 ? "mt-3.5" : undefined}>
              <FencedBlock lang={b.lang} code={b.code} closed={b.closed} />
            </div>
          );
        }
        if (b.kind === "p") {
          const first = b.inlines[0];
          if (first && !first.bold && /^\s*>\s+/.test(first.text)) {
            const stripped: Inline[] = [{ ...first, text: first.text.replace(/^\s*>\s+/, "") }, ...b.inlines.slice(1)];
            return (
              <blockquote
                key={i}
                className={`${i > 0 ? "mt-3.5 " : ""}border-l-2 border-border-strong pl-3.5 text-muted`}
              >
                <p>
                  <Inlines xs={stripped} map={map} linkRecords={linkRecords} knownRecords={knownRecords} />
                </p>
              </blockquote>
            );
          }
          return (
            <p key={i} className={i > 0 ? "mt-3.5" : undefined}>
              <Inlines xs={b.inlines} map={map} linkRecords={linkRecords} knownRecords={knownRecords} />
            </p>
          );
        }
        return (
          <ul key={i} className={`${i > 0 ? "mt-3 " : ""}list-disc space-y-1.5 pl-5`}>
            {b.items.map((it, j) => (
              <li key={j}>
                <Inlines xs={it} map={map} linkRecords={linkRecords} knownRecords={knownRecords} />
              </li>
            ))}
          </ul>
        );
      })}
    </div>
  );
}
