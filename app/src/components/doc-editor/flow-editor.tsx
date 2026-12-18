"use client";

// A Word document, a deck's slides or a text file edited in place (TipTap, the editor the
// living documents already use): every paragraph as the file has it (its own fonts, sizes,
// colours, alignment and spacing), tables as their style draws them, the header and footer,
// the slides at their own size and background with every shape, table, chart, picture and line
// where the slide puts it. The text of every paragraph is edited, a link's text too; a kept
// piece (a field, a tracked change, a picture or chart, a break) is shown as the file has it,
// can be selected (its sentence is said) but not removed or moved; the structure (tables,
// slides, shapes, read-only parts) cannot be removed or moved here, so a save writes back text
// into the file's own structure. A change that would remove either is not made, and said.
import { useEffect, useImperativeHandle, useRef, type Ref } from "react";
import { EditorContent, Extension, Mark, Node as TNode, useEditor, type Editor } from "@tiptap/react";
import StarterKit from "@tiptap/starter-kit";
import { NodeSelection, Plugin, PluginKey } from "@tiptap/pm/state";
import { Fragment, Slice, type Node as PMNodeType } from "@tiptap/pm/model";
import { toEditorDoc, toFlowEdit, type Chart, type DocModel, type FlowEdit, type ParaModel, type ShownRun } from "./model";
import { chartSvg } from "./chart-svg";

export interface FlowHandle {
  edit(): FlowEdit;
  undo(): void;
  redo(): void;
  toggle(mark: "bold" | "italic" | "underline"): void;
  /** The marks at the cursor (the toolbar shows them pressed) and whether undo and redo can run. */
  active(): { bold: boolean; italic: boolean; underline: boolean; undo: boolean; redo: boolean };
  focus(): void;
}

// The app's content security policy refuses style attributes (styles by nonce only); a style set
// through the element's style object is allowed, so every look here is set that way.
const el = (tag: string, attrs: Record<string, string> = {}, ...kids: (Node | string)[]): HTMLElement => {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "style") e.style.cssText = v;
    else e.setAttribute(k, v);
  }
  for (const k of kids) e.append(k);
  return e;
};

/** A chart in a `w` x `h` point box (a Word chart at its own size, a slide's in its frame). */
function chartBox(chart: Chart, w: number, h: number, cls: string): HTMLElement {
  const box = el("span", { class: cls, contenteditable: "false", title: chart.title ? `Chart: ${chart.title}` : "Chart" });
  box.append(chartSvg(chart, w, h));
  return box;
}

/** A run drawn as the file has it: its text, its look, its pictures and chart. */
function runDom(r: ShownRun): HTMLElement {
  const span = el("span", { style: [r.css, r.b ? "font-weight:bold" : "", r.i ? "font-style:italic" : "", r.u ? "text-decoration-line:underline" : ""].filter(Boolean).join(";") });
  if (r.text) span.append(r.text);
  for (const pic of r.pictures ?? []) {
    const img = el("img", { src: pic.src, alt: "", draggable: "false" }) as HTMLImageElement;
    if (pic.w) img.style.width = `${pic.w}pt`;
    if (pic.h) img.style.height = `${pic.h}pt`;
    span.append(img);
  }
  if (r.chart) {
    const w = r.chart.w ?? 360, h = r.chart.h ?? 220;
    const box = chartBox(r.chart, w, h, "de-chart");
    box.style.width = `${w}pt`;
    box.style.height = `${h}pt`;
    span.append(box);
  }
  return span;
}

/** A read-only paragraph drawn as the file has it, with the sentence that says why it is read-only. */
function fixedDom(p: ParaModel, marker: string | null): HTMLElement {
  const para = el("p", { style: `${p.mark_css ?? ""};${p.css}`, class: "de-fixed", contenteditable: "false" });
  if (marker) para.setAttribute("data-marker", marker);
  if (p.why) {
    para.setAttribute("data-why", p.why);
    para.setAttribute("title", p.why);
  }
  for (const r of p.runs) {
    if ("keep" in r) r.runs.forEach((x) => para.append(runDom(x)));
    else para.append(runDom(r));
  }
  if (!para.textContent && !para.querySelector("img, svg")) para.append("​");
  return para;
}


type Rendered = { dom: HTMLElement; contentDOM: HTMLElement };
type Mutation = MutationRecord | { type: "selection"; target: Node };
/** A node drawn from its own `render`, whose DOM is its own: a change to its attributes or to
 * anything outside its content (a slide's footer, a table's columns), made by something other
 * than the editor (a browser extension, a tool taking a screenshot), is not read back as an edit.
 * ProseMirror would read such a node back through parse rules it does not have and garble it. */
function ownView(render: (node: PMNodeType) => Rendered) {
  return () => ({ node }: { node: PMNodeType }) => {
    const { dom, contentDOM } = render(node);
    let current = node;
    return {
      dom,
      contentDOM,
      ignoreMutation: (m: Mutation) => m.type !== "selection" && (m.type === "attributes" || !contentDOM.contains(m.target)),
      update: (next: PMNodeType) => {
        if (next.type !== current.type || JSON.stringify(next.attrs) !== JSON.stringify(current.attrs)) return false;
        current = next;
        return true;
      },
    };
  };
}

function shapeDom(attrs: Record<string, unknown>, empty: boolean): HTMLElement {
  const dom = el("div", { class: "de-shape", "data-anchor": attrs.anchor as string, style: `${at(attrs)};${attrs.css}` });
  if (attrs.fit) dom.setAttribute("data-fit", "");
  if (empty) dom.setAttribute("contenteditable", "false");
  return dom;
}

const at = (a: Record<string, unknown>) => `left:${(a.x as number) * 100}%;top:${(a.y as number) * 100}%;width:${(a.w as number) * 100}%;height:${(a.h as number) * 100}%`;
const same = (dom: HTMLElement): Rendered => ({ dom, contentDOM: dom });

/** How each node with content is drawn (its `renderHTML` and its own view draw the same). */
const ownDom = {
  region: (n: PMNodeType) => same(el("div", { class: "de-region", "data-region": n.attrs.kind, "data-label": n.attrs.kind === "header" ? "Header" : "Footer" })),
  dpara: (n: PMNodeType) => same(el("p", {
    "data-dp": "",
    style: `${n.attrs.markCss};${n.attrs.css}`,
    ...(n.attrs.marker ? { "data-marker": n.attrs.marker, "data-level": String(n.attrs.level) } : {}),
  })),
  box: (n: PMNodeType) => same(el("div", { "data-box": String(n.attrs.id), class: "de-box" })),
  dtable: (n: PMNodeType): Rendered => {
    const widths = n.attrs.widths as number[] | null;
    const table = el("table", { class: "de-table", style: n.attrs.css as string });
    if (widths?.length) {
      table.style.tableLayout = "fixed";
      table.style.width = `${widths.reduce((a, b) => a + b, 0)}pt`;
      const cols = el("colgroup");
      for (const w of widths) cols.append(el("col", { style: `width:${w}pt` }));
      table.append(cols);
    }
    const body = el("tbody");
    table.append(body);
    return { dom: table, contentDOM: body };
  },
  drow: (n: PMNodeType) => same(el("tr", { style: n.attrs.css as string })),
  dcell: (n: PMNodeType) => same(el("td", { colspan: String(n.attrs.span ?? 1), rowspan: String(n.attrs.rowspan ?? 1), style: n.attrs.css as string })),
  slide: (n: PMNodeType): Rendered => {
    // the frame takes the slide's fitted size; the slide inside is drawn at its own size and
    // scaled (a transform, which the editor maps clicks through; CSS zoom it does not)
    const dom = el("section", { class: "de-slide-frame", "data-slide": String(n.attrs.n), "aria-label": `Slide ${n.attrs.n} of ${n.attrs.of}` });
    const fitBox = el("div", { class: "de-slide-fit" });
    const slide = el("div", { class: "de-slide", style: (n.attrs.bg as string | null) ?? "" });
    fitBox.append(slide);
    dom.append(fitBox);
    const contentDOM = el("div", { class: "de-slide-items" });
    slide.append(contentDOM);
    const kept = n.attrs.kept as string[];
    const foot = el("div", { class: "de-slide-foot", contenteditable: "false" }, el("span", {}, `Slide ${n.attrs.n} of ${n.attrs.of}`));
    if (kept.length) {
      const said = kept.length === 1 ? kept[0] : `${kept.slice(0, -1).join(", ")} and ${kept[kept.length - 1]}`;
      foot.append(el("span", { class: "de-slide-kept", "data-testid": "doc-slide-kept" }, `Not drawn here, kept in the file: ${said}`));
    }
    dom.append(foot);
    return { dom, contentDOM };
  },
  shape: (n: PMNodeType) => same(shapeDom(n.attrs, !n.content.size)),
  sframe: (n: PMNodeType) => same(el("div", { class: "de-sframe", style: at(n.attrs) })),
};

const Doc = TNode.create({ name: "doc", topNode: true, content: "(region|box|fixed|dtable|slide)*" });

const Region = TNode.create({
  name: "region",
  content: "(box|fixed|dtable)+",
  isolating: true,
  addAttributes: () => ({ kind: { default: "header" } }),
  renderHTML: ({ node }) => ownDom.region(node),
  addNodeView: ownView(ownDom.region),
});

const DPara = TNode.create({
  name: "dpara",
  content: "(text|kept)*",
  marks: "_",
  addAttributes: () => ({ id: { default: null }, css: { default: "" }, markCss: { default: "" }, marker: { default: null }, level: { default: 0 } }),
  parseHTML: () => [{ tag: "p[data-dp]" }],
  renderHTML: ({ node }) => ownDom.dpara(node),
  addNodeView: ownView(ownDom.dpara),
});

/** A kept piece: an inline atom drawn as the file has it, selectable (its sentence is said),
 * never removed, moved or copied (`KeepStructure`). */
const Kept = TNode.create({
  name: "kept",
  inline: true,
  group: "inline",
  atom: true,
  selectable: true,
  draggable: false,
  addAttributes: () => ({ kid: { default: null }, what: { default: "kept" }, label: { default: "" }, runs: { default: [] } }),
  renderHTML: ({ node }) => {
    const dom = el("span", { class: "de-kept", "data-what": node.attrs.what, title: node.attrs.label, "aria-label": node.attrs.label, contenteditable: "false" });
    for (const r of node.attrs.runs as ShownRun[]) dom.append(runDom(r));
    if (!dom.textContent && !dom.querySelector("img, svg")) dom.append(el("span", { class: "de-kept-mark" }, node.attrs.what === "break" ? "↵" : "⁎"));
    return dom;
  },
});

const Box = TNode.create({
  name: "box",
  content: "dpara+",
  addAttributes: () => ({ id: { default: null } }),
  parseHTML: () => [{ tag: "div[data-box]" }],
  renderHTML: ({ node }) => ownDom.box(node),
  addNodeView: ownView(ownDom.box),
});

const Fixed = TNode.create({
  name: "fixed",
  atom: true,
  selectable: false,
  addAttributes: () => ({ para: { default: { css: "", runs: [] } }, marker: { default: null } }),
  renderHTML: ({ node }) => fixedDom(node.attrs.para as ParaModel, node.attrs.marker as string | null),
});

const DTable = TNode.create({
  name: "dtable",
  content: "drow+",
  isolating: true,
  addAttributes: () => ({ css: { default: "" }, widths: { default: null } }),
  renderHTML: ({ node }) => ownDom.dtable(node),
  addNodeView: ownView(ownDom.dtable),
});
const DRow = TNode.create({
  name: "drow",
  content: "dcell+",
  addAttributes: () => ({ css: { default: "" } }),
  renderHTML: ({ node }) => ownDom.drow(node),
  addNodeView: ownView(ownDom.drow),
});
const DCell = TNode.create({
  name: "dcell",
  content: "(box|fixed|dtable)+",
  isolating: true,
  addAttributes: () => ({ span: { default: 1 }, rowspan: { default: 1 }, css: { default: "" } }),
  renderHTML: ({ node }) => ownDom.dcell(node),
  addNodeView: ownView(ownDom.dcell),
});


const Slide = TNode.create({
  name: "slide",
  content: "(shape|sframe|schart|spic|sline)*",
  isolating: true,
  addAttributes: () => ({ n: { default: 1 }, of: { default: 1 }, kept: { default: [] }, bg: { default: null } }),
  renderHTML: ({ node }) => ownDom.slide(node),
  addNodeView: ownView(ownDom.slide),
});
const Shape = TNode.create({
  name: "shape",
  content: "(box|fixed)*",
  isolating: true,
  addAttributes: () => ({ x: { default: 0 }, y: { default: 0 }, w: { default: 1 }, h: { default: 1 }, anchor: { default: "t" }, css: { default: "" }, fit: { default: false } }),
  renderHTML: ({ node }) => ownDom.shape(node),
  // its own element: the fit factor the editor sets on it (--de-fs) is not the document's
  addNodeView: ownView(ownDom.shape),
});
const SFrame = TNode.create({
  name: "sframe",
  content: "dtable",
  isolating: true,
  addAttributes: () => ({ x: { default: 0 }, y: { default: 0 }, w: { default: 1 }, h: { default: 1 } }),
  renderHTML: ({ node }) => ownDom.sframe(node),
  addNodeView: ownView(ownDom.sframe),
});
const SChart = TNode.create({
  name: "schart",
  atom: true,
  selectable: false,
  addAttributes: () => ({ x: { default: 0 }, y: { default: 0 }, w: { default: 1 }, h: { default: 1 }, chart: { default: null }, wPt: { default: 360 }, hPt: { default: 220 } }),
  renderHTML: ({ node }) => {
    const dom = el("div", { class: "de-schart", style: at(node.attrs), contenteditable: "false" });
    const chart = node.attrs.chart as Chart;
    // drawn in the frame's own size in points (text sizes then read as on the slide)
    dom.append(chartBox(chart, Math.max(40, node.attrs.wPt as number), Math.max(30, node.attrs.hPt as number), "de-chart-fill"));
    return dom;
  },
});
const SPic = TNode.create({
  name: "spic",
  atom: true,
  selectable: false,
  addAttributes: () => ({ x: { default: 0 }, y: { default: 0 }, w: { default: 1 }, h: { default: 1 }, src: { default: "" } }),
  renderHTML: ({ node }) => {
    const img = el("img", { class: "de-spic", src: node.attrs.src as string, alt: "", draggable: "false", contenteditable: "false" }) as HTMLImageElement;
    img.style.cssText = at(node.attrs);
    return img;
  },
});
const SLine = TNode.create({
  name: "sline",
  atom: true,
  selectable: false,
  addAttributes: () => ({ x: { default: 0 }, y: { default: 0 }, w: { default: 1 }, h: { default: 1 }, flipH: { default: false }, flipV: { default: false }, stroke: { default: "#000" }, width: { default: "1pt" } }),
  renderHTML: ({ node }) => {
    const NS = "http://www.w3.org/2000/svg";
    const box = el("div", { class: "de-sline", style: at(node.attrs), contenteditable: "false" });
    const svg = document.createElementNS(NS, "svg");
    svg.setAttribute("viewBox", "0 0 100 100");
    svg.setAttribute("preserveAspectRatio", "none");
    svg.setAttribute("width", "100%");
    svg.setAttribute("height", "100%");
    const line = document.createElementNS(NS, "line");
    const [x1, x2] = node.attrs.flipH ? [100, 0] : [0, 100];
    const [y1, y2] = node.attrs.flipV ? [100, 0] : [0, 100];
    for (const [k, v] of Object.entries({ x1, x2, y1, y2, stroke: node.attrs.stroke as string, "stroke-width": String(parseFloat(node.attrs.width as string) || 1), "vector-effect": "non-scaling-stroke" })) line.setAttribute(k, String(v));
    svg.append(line);
    box.append(svg);
    return box;
  },
});

/** A run of the file: which run of its box it is (`r`, its own properties on save), the box,
 * its look and the link it sits in. */
const RunMark = Mark.create({
  name: "run",
  addAttributes: () => ({
    r: { default: null, parseHTML: (e) => (e.getAttribute("data-r") === null ? null : Number(e.getAttribute("data-r"))) },
    box: { default: null, parseHTML: (e) => e.getAttribute("data-box-of") },
    css: { default: "", parseHTML: (e) => (e as HTMLElement).style.cssText },
    link: { default: null, parseHTML: (e) => e.getAttribute("data-link") },
  }),
  parseHTML: () => [{ tag: "span[data-run]" }],
  renderHTML: ({ mark }) => {
    const attrs: Record<string, string> = { "data-run": "", style: mark.attrs.css };
    if (mark.attrs.r !== null) attrs["data-r"] = String(mark.attrs.r);
    if (mark.attrs.box) attrs["data-box-of"] = mark.attrs.box;
    if (mark.attrs.link) {
      attrs["data-link"] = mark.attrs.link;
      attrs.title = `Link to ${mark.attrs.link}`;
      attrs.class = "de-link";
    }
    const dom = el("span", attrs);
    return { dom, contentDOM: dom };
  },
});

/** What the file's structure is: its regions, boxes, tables, cells, slides, items and read-only parts in order. */
function structure(doc: PMNodeType): string {
  const out: string[] = [];
  doc.descendants((n) => {
    if (n.type.name === "dpara") return false;
    if (n.type.name === "box") out.push(`b:${n.attrs.id}`);
    else if (n.type.name !== "doc") out.push(n.type.name);
    return true;
  });
  return out.join("|");
}

/** Every kept piece, in order. */
function keptOrder(doc: PMNodeType): string {
  const out: string[] = [];
  doc.descendants((n) => {
    if (n.type.name === "kept") out.push(n.attrs.kid as string);
    return true;
  });
  return out.join("|");
}

/** The kept pieces taken out of pasted content (a copy of one would be a second one). */
function withoutKept(f: Fragment): Fragment {
  const kids: PMNodeType[] = [];
  f.forEach((n) => {
    if (n.type.name === "kept") return;
    kids.push(n.isLeaf ? n : n.copy(withoutKept(n.content)));
  });
  return Fragment.fromArray(kids);
}

export type Refusal = "kept" | "structure";

/** Every text box that shrinks its text to fit (PowerPoint's "shrink text on overflow") drawn
 * at the largest size, in steps of 5%, at which its text fits its height. */
function fitShapes(root: HTMLElement | null | undefined) {
  if (!root) return;
  for (const shape of Array.from(root.querySelectorAll<HTMLElement>(".de-shape[data-fit]"))) {
    let fs = 1;
    shape.style.setProperty("--de-fs", "1");
    while (shape.scrollHeight > shape.clientHeight + 1 && fs > 0.3) {
      fs = Math.round((fs - 0.05) * 100) / 100;
      shape.style.setProperty("--de-fs", String(fs));
    }
  }
}

/** A change that would remove, add or move a part of the structure or a kept piece is not made
 * (only text changes), and said (`onRefused`). */
const KeepStructure = Extension.create<{ onRefused: (why: Refusal) => void }>({
  name: "keepStructure",
  addOptions: () => ({ onRefused: () => {} }),
  addProseMirrorPlugins() {
    const refused = this.options.onRefused;
    return [
      new Plugin({
        key: new PluginKey("keepStructure"),
        filterTransaction: (tr, state) => {
          if (!tr.docChanged) return true;
          if (keptOrder(tr.doc) !== keptOrder(state.doc)) {
            refused("kept");
            return false;
          }
          if (structure(tr.doc) !== structure(state.doc)) {
            refused("structure");
            return false;
          }
          return true;
        },
        props: {
          transformPasted: (slice) => new Slice(withoutKept(slice.content), slice.openStart, slice.openEnd),
        },
      }),
    ];
  },
  addKeyboardShortcuts() {
    // a line break inside the paragraph (Word's Shift+Enter), kept as the file's own break
    return { "Shift-Enter": () => this.editor.commands.insertContent("\n") };
  },
});

export function FlowEditor({ model, text, onChange, onReady, onRefused, onKept, handleRef }: {
  model: DocModel;
  text: boolean;
  onChange: () => void;
  onReady: () => void;
  /** A change was not made: it would have removed a kept piece or the structure. */
  onRefused: (why: Refusal) => void;
  /** The kept piece selected (its sentence), or none. */
  onKept: (label: string | null) => void;
  handleRef: Ref<FlowHandle>;
}) {
  const changed = useRef(onChange);
  changed.current = onChange;
  const ready = useRef(onReady);
  ready.current = onReady;
  const refusedRef = useRef(onRefused);
  refusedRef.current = onRefused;
  const keptRef = useRef(onKept);
  keptRef.current = onKept;
  const editor: Editor | null = useEditor({
    immediatelyRender: false,
    // TipTap's own stylesheet is an inline <style> the app's content security policy refuses;
    // the rules it needs are in doc-editor.css
    injectCSS: false,
    extensions: [
      StarterKit.configure({
        document: false, paragraph: false, heading: false, blockquote: false, bulletList: false, orderedList: false,
        listItem: false, listKeymap: false, codeBlock: false, code: false, horizontalRule: false, hardBreak: false,
        strike: false, link: false, trailingNode: false, dropcursor: false, gapcursor: false,
        ...(text ? { bold: false, italic: false, underline: false } : {}),
      }),
      Doc, Region, DPara, Kept, Box, Fixed, DTable, DRow, DCell, Slide, Shape, SFrame, SChart, SPic, SLine, RunMark,
      KeepStructure.configure({ onRefused: (why) => refusedRef.current(why) }),
    ],
    content: toEditorDoc(model),
    editorProps: { attributes: { class: "de-content", spellcheck: "true", "data-testid": "doc-editor-content", role: "textbox", "aria-multiline": "true" } },
    onUpdate: ({ editor: ed }) => {
      fitShapes(ed.view.dom as HTMLElement);
      changed.current();
    },
    onSelectionUpdate: ({ editor: ed }) => {
      const sel = ed.state.selection;
      keptRef.current(sel instanceof NodeSelection && sel.node.type.name === "kept" ? (sel.node.attrs.label as string) : null);
      changed.current();
    },
  });
  useImperativeHandle(handleRef, () => ({
    edit: () => toFlowEdit((editor?.getJSON() ?? { type: "doc" }) as Parameters<typeof toFlowEdit>[0]),
    undo: () => void editor?.chain().focus().undo().run(),
    redo: () => void editor?.chain().focus().redo().run(),
    toggle: (mark) => {
      if (!editor) return;
      const chain = editor.chain().focus();
      if (mark === "bold") chain.toggleBold().run();
      else if (mark === "italic") chain.toggleItalic().run();
      else chain.toggleUnderline().run();
    },
    active: () => ({
      bold: !!editor?.isActive("bold"),
      italic: !!editor?.isActive("italic"),
      underline: !!editor?.isActive("underline"),
      undo: !!editor?.can().undo(),
      redo: !!editor?.can().redo(),
    }),
    focus: () => void editor?.commands.focus(),
  }), [editor]);
  // the handle is set once the editor exists: then what it opened is the baseline
  useEffect(() => {
    if (!editor) return;
    ready.current();
    // fitted once drawn and again once the document's fonts have loaded (their sizes differ)
    const dom = editor.view.dom as HTMLElement;
    const frame = requestAnimationFrame(() => fitShapes(dom));
    void document.fonts?.ready.then(() => fitShapes(dom));
    return () => cancelAnimationFrame(frame);
  }, [editor]);
  useEffect(() => () => editor?.destroy(), [editor]);
  return <EditorContent editor={editor} />;
}
