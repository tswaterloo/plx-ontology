// A small, safe reading of the markdown the assistant writes: paragraphs, "- " / "* " /
// "1. " bullets and **bold**. It returns plain data (never HTML); components render it as
// React text, so nothing in an answer can inject markup.

export interface Inline {
  text: string;
  bold?: boolean;
}

export type Block =
  | { kind: "p"; inlines: Inline[] }
  | { kind: "ul"; items: Inline[][] }
  | { kind: "code"; lang: string; code: string; closed: boolean };

/** "a **b** c" -> [{a }, {b, bold}, { c}]; an unpaired ** is dropped, never shown. */
export function inlines(text: string): Inline[] {
  const out: Inline[] = [];
  const parts = text.split(/(\*\*[^*]+?\*\*|__[^_]+?__)/g);
  for (const part of parts) {
    if (!part) continue;
    const m = /^(\*\*|__)([\s\S]+)\1$/.exec(part);
    if (m) out.push({ text: m[2], bold: true });
    else out.push({ text: part.replace(/\*\*|(^|\s)__|__(?=\s|$)/g, "$1").replace(/(^|\s)[*_](\S[^*_]*?\S|\S)[*_](?=[\s.,;:!?)]|$)/g, "$1$2") });
  }
  // a run of the same weight reads as one
  return out.reduce<Inline[]>((acc, x) => {
    const last = acc[acc.length - 1];
    if (last && !!last.bold === !!x.bold) last.text += x.text;
    else acc.push({ ...x });
    return acc;
  }, []);
}

const BULLET = /^\s*(?:[-*•]|\d{1,2}[.)])\s+/;
const HEADING = /^\s{0,3}#{1,6}\s+/;
const FENCE_OPEN = /^\s*(`{3,})\s*([A-Za-z0-9_+-]*)\s*$/;

/** A same-length search view. Offsets point into the original text, even
 * through CRLF or an unfinished code block. Never insert markers into code. */
export function outsideCodeFences(text: string): string {
  if (!text.includes("```")) return text;
  let fence = 0;
  return text.replace(/[^\r\n]+/g, (line) => {
    const match = FENCE_OPEN.exec(line);
    if (fence) {
      if (match && !match[2] && match[1].length >= fence) fence = 0;
    } else if (match) fence = match[1].length;
    else return line;
    return "\0".repeat(line.length);
  });
}

/** Blank-line paragraphs, bullet lists, and fenced code/diagram blocks; a "# heading" line reads as a bold paragraph. */
export function parseMarkdown(text: string | null | undefined): Block[] {
  if (!text) return [];
  const blocks: Block[] = [];
  let para: string[] = [];
  let list: Inline[][] | null = null;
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
  for (const raw of text.replace(/\r\n?/g, "\n").split("\n")) {
    if (fenceLen > 0) {
      const closeRe = new RegExp(`^\\s*\`{${fenceLen},}\\s*$`);
      if (closeRe.test(raw)) {
        blocks.push({ kind: "code", lang: fenceLang, code: fenceLines.join("\n"), closed: true });
        fenceLen = 0;
        fenceLang = "";
        fenceLines = [];
      } else {
        fenceLines.push(raw);
      }
      continue;
    }
    const fm = FENCE_OPEN.exec(raw);
    if (fm) {
      flushPara();
      flushList();
      fenceLen = fm[1].length;
      fenceLang = (fm[2] ?? "").toLowerCase();
      fenceLines = [];
      continue;
    }
    const line = raw.trimEnd();
    if (!line.trim()) {
      flushPara();
      flushList();
      continue;
    }
    if (BULLET.test(line)) {
      flushPara();
      (list ??= []).push(inlines(line.replace(BULLET, "").trim()));
      continue;
    }
    if (HEADING.test(line)) {
      flushPara();
      flushList();
      blocks.push({ kind: "p", inlines: [{ text: line.replace(HEADING, "").replace(/\*\*/g, "").trim(), bold: true }] });
      continue;
    }
    if (list) {
      // a wrapped bullet line continues its item
      const items: Inline[][] = list;
      const last = items[items.length - 1];
      items[items.length - 1] = inlines(last.map((i) => (i.bold ? `**${i.text}**` : i.text)).join("") + " " + line.trim());
      continue;
    }
    para.push(line.trim());
  }
  if (fenceLen > 0) {
    blocks.push({ kind: "code", lang: fenceLang, code: fenceLines.join("\n"), closed: false });
  }
  flushPara();
  flushList();
  return blocks.filter((b) =>
    b.kind === "p"
      ? b.inlines.some((i) => i.text.trim())
      : b.kind === "code"
        ? b.code.length > 0 || !b.closed
        : b.items.length > 0,
  );
}

/** The plain text of inlines (for tests and aria). */
export function plainText(xs: Inline[]): string {
  return xs.map((x) => x.text).join("");
}

/** "Label: value" lines only (2 or more): a field dump, not an answer. */
export function fieldPairs(text: string | null | undefined): [string, string][] | null {
  if (!text) return null;
  const lines = text
    .split("\n")
    .map((l) => l.replace(BULLET, "").replace(/\*\*/g, "").trim())
    .filter(Boolean);
  if (lines.length < 2) return null;
  const pairs: [string, string][] = [];
  for (const l of lines) {
    const m = /^([A-Za-z][\w ()/.-]{0,40}):\s+(.{1,80})$/.exec(l);
    if (!m || /[.!?]\s+\S/.test(m[2])) return null;
    pairs.push([m[1].trim(), m[2].trim()]);
  }
  return pairs;
}

/** One piece of an answer: prose, or a Markdown table the answer wrote. */
export type Segment = { kind: "text"; text: string } | { kind: "table"; head: string[]; rows: string[][] };

const MD_TABLE_ROW = /^\s*\|.*\|\s*$/;
const MD_TABLE_RULE = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/;

// a line break the answer wrote inside a cell as HTML (<br>, <br/>) is a line break, never shown as text
function tableCells(line: string): string[] {
  return line
    .trim()
    .replace(/^\|/, "")
    .replace(/\|$/, "")
    .split("|")
    .map((c) => c.replace(/\s*<br\s*\/?>\s*/gi, "\n").trim());
}

/** Pure: the answer's text with each Markdown table (header row, rule row, body rows) taken out as a table,
 *  ignoring lines inside fenced code/diagram blocks. */
export function splitTables(text: string): Segment[] {
  const lines = text.replace(/\r\n?/g, "\n").split("\n");
  const out: Segment[] = [];
  let prose: string[] = [];
  let fenceLen = 0;
  const flush = () => {
    if (prose.join("\n").trim()) out.push({ kind: "text", text: prose.join("\n").trim() });
    prose = [];
  };
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (fenceLen > 0) {
      prose.push(line);
      if (new RegExp(`^\\s*\`{${fenceLen},}\\s*$`).test(line)) fenceLen = 0;
      continue;
    }
    const fm = FENCE_OPEN.exec(line);
    if (fm) {
      fenceLen = fm[1].length;
      prose.push(line);
      continue;
    }
    if (MD_TABLE_ROW.test(line) && i + 1 < lines.length && MD_TABLE_RULE.test(lines[i + 1])) {
      flush();
      const head = tableCells(line);
      const rows: string[][] = [];
      i += 2;
      while (i < lines.length && MD_TABLE_ROW.test(lines[i])) rows.push(tableCells(lines[i++]));
      i--;
      out.push({ kind: "table", head, rows });
    } else prose.push(line);
  }
  flush();
  return out;
}
