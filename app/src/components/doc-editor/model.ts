// The document editor's model (`/api/files/doc`, operator_api/doc_api.py over
// operating/office_edit.py and operating/md_edit.py): what the server opens a Word file, a deck,
// a Markdown or text file or a PDF as, the edit it saves, and the conversions between it and the
// editor's own document.
import { apiJson, decodeCompactWire } from "@/lib/api-core";

export type Picture = { src: string; w: number | null; h: number | null };
/** A run of text as the file draws it (a kept piece's or a read-only paragraph's: no `r`). */
export type ShownRun = { text: string; b: boolean; i: boolean; u: boolean; css: string; pictures?: Picture[]; chart?: Chart };
/** An editable run: `r` names its own formatting in its box (sent back on save); `link`: the link it sits in. */
export type TextRun = ShownRun & { r?: number | null; link?: string };
/** A piece of a paragraph kept as the file has it (a field, a tracked change, a picture or chart, a
 * break ...): shown, said in `label`, written back as it is. */
export type KeptRun = { keep: string; what: string; label: string; runs: ShownRun[] };
export type Run = TextRun | KeptRun;
export type ParaModel = { id?: string; css: string; mark_css?: string; runs: Run[]; list?: { kind: "bullet" | "number"; id: string; level: number }; why?: string };
export type Cell = { flow: FlowItem[]; span?: number; rowspan?: number; css?: string };
export type TableModel = { t: "table"; css?: string; widths?: number[]; rows: { css?: string; cells: Cell[] }[] };
export type FlowItem = { t: "box"; id: string; paras: ParaModel[] } | { t: "fixed"; para: ParaModel } | TableModel;

export type Chart = {
  kind: string;
  drawn: boolean;
  title: string;
  categories: string[];
  series: { name: string; color: string | null; values: (number | null)[]; points?: { i: number; color: string }[] }[];
  dir: "bar" | "col" | string;
  grouping: string;
  labels: boolean;
  format: string | null;
  legend: boolean;
  axis: { cat?: { reverse?: boolean; hidden?: boolean }; val?: { min?: number; max?: number; reverse?: boolean; hidden?: boolean } };
  w?: number | null;
  h?: number | null;
};
type Spot = { x: number; y: number; w: number; h: number };
export type SlideItem =
  | (Spot & { kind: "text"; anchor: string; css: string; flow: FlowItem[]; fit?: boolean })
  | (Spot & { kind: "table"; table: TableModel })
  | (Spot & { kind: "chart"; chart: Chart })
  | (Spot & { kind: "picture"; src: string })
  | (Spot & { kind: "line"; flipH: boolean; flipV: boolean; stroke: string; width: string });
export type Slide = { part: string; items: SlideItem[]; kept: string[]; bg: string | null };
export type PdfField = { name: string; page: number; rect: number[]; type: "text" | "check" | "choice" | "other"; value: string; options: string[] };
export type MdBlock = { id: string; node: PMNode } | { id: string; raw: string; why: string };
export type DocModel =
  | { kind: "docx"; page: { width?: number; left?: number; right?: number; top?: number; bottom?: number }; header: FlowItem[]; footer: FlowItem[]; body: FlowItem[] }
  | { kind: "pptx"; width_pt: number; height_pt: number; slides: Slide[] }
  | { kind: "text"; body: FlowItem[] }
  | { kind: "markdown"; blocks: MdBlock[] }
  | { kind: "pdf"; pages: { w: number; h: number; x0: number; y0: number }[]; fields: PdfField[]; notes: { page: number; rect: number[]; text: string }[] };

export type DocVersion = { handle: string; at: string | null; saved: boolean; download_url?: string; restored?: string };
export interface EditableDoc {
  handle: string;
  head: string;
  name: string;
  kind: string;
  editable: boolean;
  download_url: string | null;
  versions: DocVersion[];
  doc: DocModel;
}
export interface DocSaved {
  handle: string;
  file_id: string;
  download_url: string;
  notes: string[];
  versions: DocVersion[];
}

/** One run of a save: text with its own formatting (`r`, none: a new run), or a kept piece by its id. */
export type EditRun = { r: number | null; text: string; b: boolean; i: boolean; u: boolean } | { keep: string };
/** One paragraph of a save: its own id (none: a new one), the one it was made from, its runs. */
export type EditPara = { id: string | null; like: string | null; runs: EditRun[] };
export type FlowEdit = { boxes: Record<string, EditPara[]> };
export type MdEdit = { blocks: ({ id: string | null; node: PMNode } | { id: string | null; raw: string })[] };
export type PdfNote = { page: number; x: number; y: number; w: number; h: number; text: string; size?: number };
export type PdfEdit = { notes: PdfNote[]; fields: Record<string, string> };

/** The kinds the editor opens (a workbook is the grid's, `sheet-editor`). */
const EDITABLE = new Set(["docx", "pptx", "md", "markdown", "txt", "pdf"]);
export function docEditable(name: string | null | undefined, kind?: string | null): boolean {
  const ext = (kind || (name ?? "").split(".").pop() || "").toLowerCase();
  return EDITABLE.has(ext);
}

async function json<T>(path: string, init: Parameters<typeof apiJson>[1] = {}): Promise<T> {
  return decodeCompactWire<T>(await apiJson<unknown>(path, init));
}
export const openEditableDoc = (handle: string, signal?: AbortSignal) =>
  json<EditableDoc>(`/api/files/doc?handle=${encodeURIComponent(handle)}`, { signal });
export const saveEditableDoc = (handle: string, base: string, edit: FlowEdit | MdEdit | PdfEdit) =>
  json<DocSaved>("/api/files/doc/save", { method: "POST", json: { handle, base, edit } });
/** A file's newest version the reader saved (grid or editor) and every version. */
export const getFileVersions = (handle: string, signal?: AbortSignal) =>
  json<{ handle: string; head: string; versions: DocVersion[] }>(`/api/files/versions?handle=${encodeURIComponent(handle)}`, { signal });
/** Said on the window when an editor saved a new version (`detail`: the file first opened, the new head). */
export const FILE_SAVED_EVENT = "plx:file-saved";
export const restoreEditableDoc = (handle: string, base: string, version: string) =>
  json<DocSaved>("/api/files/doc/restore", { method: "POST", json: { handle, base, version } });

// ------------------------------------------------------------------ the editor's document

export type PMNode = { type: string; attrs?: Record<string, unknown>; content?: PMNode[]; text?: string; marks?: { type: string; attrs?: Record<string, unknown> }[] };

export const isKept = (r: Run): r is KeptRun => "keep" in r;

/** Each numbered list's paragraphs numbered in order (a bullet is a bullet). */
function markerOf(p: ParaModel, counts: Map<string, number>): string | null {
  if (!p.list) return null;
  if (p.list.kind === "bullet") return "•";
  const key = p.list.id;
  const n = (counts.get(key) ?? 0) + 1;
  counts.set(key, n);
  return `${n}.`;
}

function paraNode(p: ParaModel, counts: Map<string, number>, box: string): PMNode {
  const content: PMNode[] = [];
  for (const r of p.runs) {
    if (isKept(r)) {
      content.push({ type: "kept", attrs: { kid: r.keep, what: r.what, label: r.label, runs: r.runs } });
      continue;
    }
    if (!r.text) continue;
    const marks: PMNode["marks"] = [{ type: "run", attrs: { r: r.r ?? null, box, css: r.css, link: r.link ?? null } }];
    if (r.b) marks.push({ type: "bold" });
    if (r.i) marks.push({ type: "italic" });
    if (r.u) marks.push({ type: "underline" });
    content.push({ type: "text", text: r.text, marks });
  }
  return {
    type: "dpara",
    attrs: { id: p.id ?? null, css: p.css, markCss: p.mark_css ?? "", marker: markerOf(p, counts), level: p.list?.level ?? 0 },
    ...(content.length ? { content } : {}),
  };
}

const EMPTY_FIXED: PMNode = { type: "fixed", attrs: { para: { css: "", runs: [] }, marker: null } };

function tableNode(it: TableModel, counts: Map<string, number>): PMNode {
  return {
    type: "dtable",
    attrs: { css: it.css ?? "", widths: it.widths ?? null },
    content: it.rows.map((row) => ({
      type: "drow",
      attrs: { css: row.css ?? "" },
      content: row.cells.map((c) => ({
        type: "dcell",
        attrs: { span: c.span ?? 1, rowspan: c.rowspan ?? 1, css: c.css ?? "" },
        content: c.flow.length ? flowNodes(c.flow, counts) : [EMPTY_FIXED],
      })),
    })),
  };
}

function flowNodes(flow: FlowItem[], counts: Map<string, number>): PMNode[] {
  const out: PMNode[] = [];
  for (const it of flow) {
    if (it.t === "box") out.push({ type: "box", attrs: { id: it.id }, content: it.paras.map((p) => paraNode(p, counts, it.id)) });
    else if (it.t === "fixed") out.push({ type: "fixed", attrs: { para: it.para, marker: markerOf(it.para, counts) } });
    else out.push(tableNode(it, counts));
  }
  return out;
}

function slideItem(it: SlideItem, counts: Map<string, number>, slidePt: { w: number; h: number }): PMNode | null {
  const spot = { x: it.x, y: it.y, w: it.w, h: it.h };
  if (it.kind === "text") return { type: "shape", attrs: { ...spot, anchor: it.anchor, css: it.css, fit: !!it.fit }, ...(it.flow.length ? { content: flowNodes(it.flow, counts) } : {}) };
  if (it.kind === "table") return { type: "sframe", attrs: spot, content: [tableNode(it.table, counts)] };
  if (it.kind === "chart") return { type: "schart", attrs: { ...spot, chart: it.chart, wPt: it.w * slidePt.w, hPt: it.h * slidePt.h } };
  if (it.kind === "picture") return { type: "spic", attrs: { ...spot, src: it.src } };
  if (it.kind === "line") return { type: "sline", attrs: { ...spot, flipH: it.flipH, flipV: it.flipV, stroke: it.stroke, width: it.width } };
  return null;
}

/** The server's model as the editor's document (Word, a deck or text; a PDF and Markdown are drawn apart). */
export function toEditorDoc(model: DocModel): PMNode {
  const counts = new Map<string, number>();
  if (model.kind === "docx") {
    const region = (kind: string, flow: FlowItem[]): PMNode[] => (flow.length ? [{ type: "region", attrs: { kind }, content: flowNodes(flow, counts) }] : []);
    return { type: "doc", content: [...region("header", model.header), ...flowNodes(model.body, counts), ...region("footer", model.footer)] };
  }
  if (model.kind === "pptx") {
    return {
      type: "doc",
      content: model.slides.map((s, n) => ({
        type: "slide",
        attrs: { n: n + 1, of: model.slides.length, kept: s.kept, bg: s.bg },
        content: s.items.map((it) => slideItem(it, counts, { w: model.width_pt, h: model.height_pt })).filter((x): x is PMNode => x !== null),
      })),
    };
  }
  if (model.kind === "text") return { type: "doc", content: flowNodes(model.body, counts) };
  return { type: "doc", content: [] };
}

/** The editor's document as the save: every box's paragraphs in order, each with its runs and kept pieces. */
export function toFlowEdit(doc: PMNode): FlowEdit {
  const boxes: Record<string, EditPara[]> = {};
  const walk = (n: PMNode) => {
    if (n.type === "box") {
      const boxId = n.attrs?.id as string;
      const seen = new Set<string>();
      let last: string | null = null;
      const paras: EditPara[] = [];
      for (const p of n.content ?? []) {
        const id = (p.attrs?.id as string | null) ?? null;
        const runs: EditRun[] = [];
        for (const t of p.content ?? []) {
          if (t.type === "kept") {
            runs.push({ keep: t.attrs?.kid as string });
            continue;
          }
          if (t.type !== "text" || !t.text) continue;
          const marks = t.marks ?? [];
          const run = marks.find((m) => m.type === "run");
          // a run copied in from another box names that box's formatting: here it is a new run
          const r = run && run.attrs?.box === boxId ? ((run.attrs?.r as number | null | undefined) ?? null) : null;
          const next = { r, text: t.text, b: marks.some((m) => m.type === "bold"), i: marks.some((m) => m.type === "italic"), u: marks.some((m) => m.type === "underline") };
          const prev = runs[runs.length - 1];
          if (prev && !("keep" in prev) && prev.r === next.r && prev.b === next.b && prev.i === next.i && prev.u === next.u) prev.text += next.text;
          else runs.push(next);
        }
        const fresh = id === null || seen.has(id);
        paras.push(fresh ? { id: null, like: id ?? last, runs } : { id, like: null, runs });
        if (id !== null) {
          seen.add(id);
          last = id;
        }
      }
      boxes[boxId] = paras;
      return;
    }
    for (const c of n.content ?? []) walk(c);
  };
  walk(doc);
  return { boxes };
}

// ------------------------------------------------------------------ Markdown

/** The block types a Markdown document's top level holds (each carries its block's id). */
export const MD_BLOCKS = ["paragraph", "heading", "bulletList", "orderedList", "taskList", "blockquote", "codeBlock", "horizontalRule", "table", "mdRaw"];

/** The server's Markdown blocks as the editor's document: each block formatted, or its own text. */
export function toMarkdownDoc(blocks: MdBlock[]): PMNode {
  const content: PMNode[] = blocks.map((b) =>
    "raw" in b
      ? { type: "mdRaw", attrs: { bid: b.id, why: b.why }, content: [{ type: "text", text: b.raw }] }
      : { ...b.node, attrs: { ...(b.node.attrs ?? {}), bid: b.id } },
  );
  return { type: "doc", content: content.length ? content : [{ type: "paragraph" }] };
}

function withoutIds(n: PMNode): PMNode {
  const out: PMNode = { type: n.type };
  if (n.attrs) {
    const attrs = Object.fromEntries(Object.entries(n.attrs).filter(([k]) => k !== "bid"));
    if (Object.keys(attrs).length) out.attrs = attrs;
  }
  if (n.text !== undefined) out.text = n.text;
  if (n.marks?.length) out.marks = n.marks;
  if (n.content) out.content = n.content.map(withoutIds);
  return out;
}

/** The editor's Markdown document as the save: its blocks in order, each with the id it was
 * opened with (a block split from another, or new, has none). */
export function toMdEdit(doc: PMNode): MdEdit {
  const seen = new Set<string>();
  return {
    blocks: (doc.content ?? []).map((n) => {
      const bid = (n.attrs?.bid as string | null | undefined) ?? null;
      const id = bid !== null && !seen.has(bid) ? bid : null;
      if (id) seen.add(id);
      if (n.type === "mdRaw") return { id, raw: (n.content ?? []).map((t) => t.text ?? "").join("") };
      return { id, node: withoutIds(n) };
    }),
  };
}
