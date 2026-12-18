import { describe, expect, it } from "vitest";
import { docEditable, toEditorDoc, toFlowEdit, toMarkdownDoc, toMdEdit, type DocModel, type PMNode } from "./model";
import { formatValue } from "./chart-svg";

const run = (r: number, text: string, b = false) => ({ r, text, b, i: false, u: false, css: "font-size:11pt" });
const field = { keep: "k1", what: "field", label: "A field Word fills in (PAGE); it is kept as it is.", runs: [{ text: "3", b: false, i: false, u: false, css: "" }] };
const word: DocModel = {
  kind: "docx",
  page: {},
  header: [{ t: "box", id: "b9", paras: [{ id: "p9", css: "", runs: [run(0, "Letterhead")] }] }],
  footer: [],
  body: [
    { t: "box", id: "b1", paras: [{ id: "p1", css: "", runs: [run(0, "Hello "), run(1, "world", true), field] }, { id: "p2", css: "", runs: [run(2, "Page two")] }] },
    { t: "table", css: "", widths: [100], rows: [{ cells: [{ css: "background-color:#F1F5F9", flow: [{ t: "box", id: "b2", paras: [{ id: "p3", css: "", runs: [run(0, "$12.50")] }] }] }] }] },
  ],
};

describe("the document editor's model", () => {
  it("gives back every box's paragraphs, runs and kept pieces as opened, so an untouched document saves nothing new", () => {
    const edit = toFlowEdit(toEditorDoc(word));
    expect(edit.boxes).toEqual({
      b9: [{ id: "p9", like: null, runs: [{ r: 0, text: "Letterhead", b: false, i: false, u: false }] }],
      b1: [
        { id: "p1", like: null, runs: [{ r: 0, text: "Hello ", b: false, i: false, u: false }, { r: 1, text: "world", b: true, i: false, u: false }, { keep: "k1" }] },
        { id: "p2", like: null, runs: [{ r: 2, text: "Page two", b: false, i: false, u: false }] },
      ],
      b2: [{ id: "p3", like: null, runs: [{ r: 0, text: "$12.50", b: false, i: false, u: false }] }],
    });
  });

  it("says a paragraph split from another (its id repeated) or pasted in (no id) is new, made from the one before", () => {
    const doc = toEditorDoc(word);
    const box = doc.content!.find((n) => n.type === "box")!;
    const p1 = box.content![0];
    box.content = [p1, { ...p1, content: [{ type: "text", text: "split", marks: [{ type: "run", attrs: { r: 1, box: "b1" } }] }] }, { type: "dpara", attrs: { id: null } }, ...box.content!.slice(1)];
    const edit = toFlowEdit(doc).boxes.b1;
    expect(edit.map((p) => [p.id, p.like])).toEqual([["p1", null], [null, "p1"], [null, "p1"], ["p2", null]]);
    expect(edit[1].runs).toEqual([{ r: 1, text: "split", b: false, i: false, u: false }]);
  });

  it("keeps a run joined into another paragraph of its box by its own formatting, and makes a run copied from another box new", () => {
    const doc = toEditorDoc(word);
    const box = doc.content!.find((n) => n.type === "box")!;
    const [p1, p2] = box.content!;
    const fromCell: PMNode = { type: "text", text: " $12.50", marks: [{ type: "run", attrs: { r: 0, box: "b2" } }] };
    box.content = [{ ...p1, content: [...p1.content!, ...p2.content!, fromCell] }];
    const runs = toFlowEdit(doc).boxes.b1[0].runs;
    expect(runs).toEqual([
      { r: 0, text: "Hello ", b: false, i: false, u: false },
      { r: 1, text: "world", b: true, i: false, u: false },
      { keep: "k1" },
      { r: 2, text: "Page two", b: false, i: false, u: false },
      { r: null, text: " $12.50", b: false, i: false, u: false },
    ]);
  });

  it("draws a deck's tables, charts and pictures as slide items and its cell text as boxes", () => {
    const chart = { kind: "bar", drawn: true, title: "", categories: ["A"], series: [{ name: "CAD", color: "#1F6F78", values: [1] }], dir: "bar", grouping: "clustered", labels: true, format: null, legend: false, axis: {} };
    const deck: DocModel = {
      kind: "pptx", width_pt: 960, height_pt: 540,
      slides: [{ part: "ppt/slides/slide1.xml", kept: ["a SmartArt diagram"], bg: "background-color:#FFFFFF", items: [
        { kind: "text", x: 0, y: 0, w: 1, h: 0.2, anchor: "t", css: "", flow: [{ t: "box", id: "b1", paras: [{ id: "p1", css: "", runs: [run(0, "Title")] }] }] },
        { kind: "table", x: 0, y: 0.3, w: 0.5, h: 0.5, table: { t: "table", widths: [100], rows: [{ cells: [{ css: "", flow: [{ t: "box", id: "b2", paras: [{ id: "p2", css: "", runs: [run(0, "Cell")] }] }] }] }] } },
        { kind: "chart", x: 0.5, y: 0.3, w: 0.5, h: 0.5, chart },
      ] }],
    };
    const doc = toEditorDoc(deck);
    expect(doc.content![0].content!.map((n) => n.type)).toEqual(["shape", "sframe", "schart"]);
    expect(doc.content![0].content![2].attrs).toMatchObject({ wPt: 480, hPt: 270 });
    expect(Object.keys(toFlowEdit(doc).boxes)).toEqual(["b1", "b2"]);
  });

  it("gives back a Markdown document's blocks by the ids they opened with: a split-off block is new, raw text stays text", () => {
    const doc = toMarkdownDoc([
      { id: "m1", node: { type: "heading", attrs: { level: 1 }, content: [{ type: "text", text: "Notes" }] } },
      { id: "m2", raw: "<div>kept</div>", why: "HTML" },
      { id: "m3", node: { type: "paragraph", content: [{ type: "text", text: "first" }] } },
    ]);
    const third = doc.content![2];
    doc.content!.push({ ...third, content: [{ type: "text", text: "split off" }] });
    expect(toMdEdit(doc).blocks).toEqual([
      { id: "m1", node: { type: "heading", attrs: { level: 1 }, content: [{ type: "text", text: "Notes" }] } },
      { id: "m2", raw: "<div>kept</div>" },
      { id: "m3", node: { type: "paragraph", content: [{ type: "text", text: "first" }] } },
      { id: null, node: { type: "paragraph", content: [{ type: "text", text: "split off" }] } },
    ]);
    expect(toMarkdownDoc([]).content).toEqual([{ type: "paragraph" }]);
  });

  it("opens every kind Ask makes or opens but a workbook (the grid's)", () => {
    for (const name of ["a.docx", "b.pptx", "c.pdf", "d.md", "e.txt"]) expect(docEditable(name)).toBe(true);
    for (const name of ["f.xlsx", "g.html", "h.csv", "", null]) expect(docEditable(name)).toBe(false);
  });
});

describe("a chart's number format", () => {
  it("writes values as the chart's format says: literal text, grouping, decimals, percent", () => {
    expect(formatValue(1694331, '"CAD "#,##0')).toBe("CAD 1,694,331");
    expect(formatValue(0.125, "0.0%")).toBe("12.5%");
    expect(formatValue(-2500.5, "$#,##0.00")).toBe("-$2,500.50");
    expect(formatValue(12, "#,##0\\ \"units\"")).toBe("12 units");
    expect(formatValue(3.14159, null)).toBe("3.14");
    expect(formatValue(42, "General")).toBe("42");
  });
});
