"use client";

import dynamic from "next/dynamic";
import { Fragment, useState, type ReactNode } from "react";
import { Check, Copy, Workflow } from "@/lib/icons";
import { inlines, type Block, type Inline } from "@/lib/markdown";
import { openRecordByNumber } from "@/components/answer-format";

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

const AskDiagramCard = dynamic(
  () => import("./ask-diagram-card").then((m) => m.AskDiagramCard),
  { loading: () => <DiagramSkeleton /> },
);

function diagramKind(lang: string, code: string): "svg" | "mermaid" | null {
  const norm = lang.trim().toLowerCase();
  if (norm === "svg") return "svg";
  if (norm === "mermaid") return "mermaid";
  if (norm === "xml" && code.trimStart().startsWith("<svg")) return "svg";
  return null;
}

function CodeBlockCard({ lang, code }: { lang: string; code: string }) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(code);
        setCopied(true);
        window.setTimeout(() => setCopied(false), 1800);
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

function renderTextWithRecords(text: string, linkRecords: boolean, keyPrefix: string): ReactNode {
  if (!linkRecords || !RECORD_TOKEN_RE.test(text)) return checked(text);
  RECORD_TOKEN_RE.lastIndex = 0;
  const out: ReactNode[] = [];
  let last = 0;
  let match: RegExpExecArray | null;
  while ((match = RECORD_TOKEN_RE.exec(text)) !== null) {
    const idx = match.index;
    if (idx > last) out.push(<Fragment key={`${keyPrefix}-t-${last}`}>{checked(text.slice(last, idx))}</Fragment>);
    const token = match[1];
    const kind = token.startsWith("BC-")
      ? "Batch"
      : token.startsWith("AO")
        ? "Assembly order"
        : token.startsWith("SO")
          ? "Sales order"
          : "Purchase order";
    out.push(
      <button
        key={`${keyPrefix}-r-${idx}`}
        type="button"
        className="rec-link inline font-medium underline decoration-border-strong underline-offset-2 hover:decoration-fg cursor-pointer"
        title={`Open ${kind} ${token}`}
        onClick={() => openRecordByNumber(token, kind)}
      >
        {token}
      </button>,
    );
    last = idx + match[0].length;
  }
  if (last < text.length) out.push(<Fragment key={`${keyPrefix}-t-${last}`}>{checked(text.slice(last))}</Fragment>);
  return out;
}

function renderCodeAware(text: string, linkRecords: boolean, keyPrefix: string): ReactNode {
  const fixed = normalizeCurrencyTrailingZeros(text);
  if (!fixed.includes("`")) return renderTextWithRecords(fixed, linkRecords, keyPrefix);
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
    return <Fragment key={`${keyPrefix}-p-${idx}`}>{renderTextWithRecords(part, linkRecords, `${keyPrefix}-p-${idx}`)}</Fragment>;
  });
}

export function Inlines({
  xs,
  map = (s) => s,
  linkRecords = false,
}: {
  xs: Inline[];
  map?: (s: string) => string;
  linkRecords?: boolean;
}) {
  return (
    <>
      {xs.map((x, i) =>
        x.bold ? (
          <strong key={i} className="font-semibold">
            {renderCodeAware(map(x.text), linkRecords, `b-${i}`)}
          </strong>
        ) : (
          <Fragment key={i}>{renderCodeAware(map(x.text), linkRecords, `n-${i}`)}</Fragment>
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
  | { kind: "ul"; items: NestedItem[] }
  | { kind: "quote"; lines: Inline[][] }
  | { kind: "code"; lang: string; code: string; closed: boolean };

const BULLET_LINE_RE = /^(\s*)(?:[-*•]|\d{1,2}[.)])\s+(.*)$/;
const HEADING_LINE_RE = /^\s{0,3}#{1,6}\s+(.*)$/;
const BLOCKQUOTE_LINE_RE = /^\s*>\s?(.*)$/;
const FENCE_OPEN_RE = /^\s*(`{3,})\s*([A-Za-z0-9_+-]*)\s*$/;

/** Parse markdown while preserving nested bullet indentation levels (0, 1, 2), blockquotes, and fenced code/diagram blocks. */
export function parseNestedMarkdown(text: string | null | undefined): NestedBlock[] {
  if (!text) return [];
  const blocks: NestedBlock[] = [];
  let para: string[] = [];
  let list: NestedItem[] | null = null;
  let quote: Inline[][] | null = null;
  let fenceLen = 0;
  let fenceLang = "";
  let fenceLines: string[] = [];
  const flushPara = () => {
    if (para.length) blocks.push({ kind: "p", inlines: inlines(para.join(" ").replace(/\s+/g, " ").trim()) });
    para = [];
  };
  const flushList = () => {
    if (list && list.length) blocks.push({ kind: "ul", items: list });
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
    const qm = BLOCKQUOTE_LINE_RE.exec(line);
    if (qm) {
      flushPara();
      flushList();
      const body = qm[1].trim();
      if (body) (quote ??= []).push(inlines(body));
      continue;
    }
    const bm = BULLET_LINE_RE.exec(line);
    if (bm) {
      flushPara();
      flushQuote();
      const spaces = bm[1].replace(/\t/g, "  ").length;
      const level = spaces >= 4 ? 2 : spaces >= 2 ? 1 : 0;
      (list ??= []).push({ inlines: inlines(bm[2].trim()), level });
      continue;
    }
    const hm = HEADING_LINE_RE.exec(line);
    if (hm) {
      flushPara();
      flushList();
      flushQuote();
      blocks.push({ kind: "p", inlines: [{ text: hm[1].replace(/\*\*/g, "").trim(), bold: true }] });
      continue;
    }
    if (quote) {
      quote.push(inlines(line.trim()));
      continue;
    }
    if (list) {
      const last = list[list.length - 1];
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
    b.kind === "p"
      ? b.inlines.some((i) => i.text.trim())
      : b.kind === "quote"
        ? b.lines.length > 0
        : b.kind === "code"
          ? b.code.length > 0 || !b.closed
          : b.items.length > 0,
  );
}

/** Parsed markdown as React elements: paragraphs, blockquotes, and bullet lists (preserving nested indentation), bold and inline code kept, no HTML. */
export function RichText({
  blocks,
  rawText,
  map,
  className,
  linkRecords = false,
}: {
  blocks?: Block[];
  rawText?: string;
  map?: (s: string) => string;
  className?: string;
  linkRecords?: boolean;
}) {
  if (rawText !== undefined) {
    const nested = parseNestedMarkdown(rawText);
    return (
      <div className={className}>
        {nested.map((b, i) =>
          b.kind === "p" ? (
            <p key={i} className={i > 0 ? "mt-3" : undefined}>
              <Inlines xs={b.inlines} map={map} linkRecords={linkRecords} />
            </p>
          ) : b.kind === "code" ? (
            <div key={i} className={i > 0 ? "mt-3" : undefined}>
              <FencedBlock lang={b.lang} code={b.code} closed={b.closed} />
            </div>
          ) : b.kind === "quote" ? (
            <blockquote
              key={i}
              className={`${i > 0 ? "mt-3 " : ""}space-y-1 border-l-2 border-border-strong pl-3 text-muted`}
            >
              {b.lines.map((ln, li) => (
                <p key={li}>
                  <Inlines xs={ln} map={map} linkRecords={linkRecords} />
                </p>
              ))}
            </blockquote>
          ) : (
            <ul key={i} className={`${i > 0 ? "mt-3 " : ""}list-disc space-y-1 pl-5`}>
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
                  <Inlines xs={it.inlines} map={map} linkRecords={linkRecords} />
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
            <div key={i} className={i > 0 ? "mt-3" : undefined}>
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
                className={`${i > 0 ? "mt-3 " : ""}border-l-2 border-border-strong pl-3 text-muted`}
              >
                <p>
                  <Inlines xs={stripped} map={map} linkRecords={linkRecords} />
                </p>
              </blockquote>
            );
          }
          return (
            <p key={i} className={i > 0 ? "mt-3" : undefined}>
              <Inlines xs={b.inlines} map={map} linkRecords={linkRecords} />
            </p>
          );
        }
        return (
          <ul key={i} className={`${i > 0 ? "mt-3 " : ""}list-disc space-y-1 pl-5`}>
            {b.items.map((it, j) => (
              <li key={j}>
                <Inlines xs={it} map={map} linkRecords={linkRecords} />
              </li>
            ))}
          </ul>
        );
      })}
    </div>
  );
}
