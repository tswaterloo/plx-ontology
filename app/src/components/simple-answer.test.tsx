import { render as renderEmbedded, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AskWorkspace } from "@/lib/ask-workspace";

function render(ui: React.ReactElement) {
  return renderEmbedded(ui, { wrapper: ({ children }) => <AskWorkspace.Provider value>{children}</AskWorkspace.Provider> });
}

const readStatement = vi.fn();
const exportXlsx = vi.fn();
const saveInsight = vi.fn();
const saveMemory = vi.fn();
const createAssistWorkflow = vi.fn();
const getSource = vi.fn();
const prepareEmailDraft = vi.fn();
// who reads: an ops reader sees a statement's filters (to change them); staff read words only
const reader = vi.hoisted(() => ({ ops: false }));
vi.mock("@/components/auth", async (orig) => ({
  ...(await orig<typeof import("@/components/auth")>()),
  useAuth: () => ({ state: { status: "signed-in", config: { mode: "local" }, me: { ops_reader: reader.ops } }, refresh: () => undefined, signOut: async () => true, signOutError: null, redirectNext: null }),
}));
vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  getSource: (...a: unknown[]) => getSource(...a),
  prepareEmailDraft: (...a: unknown[]) => prepareEmailDraft(...a),
  readStatement: (...a: unknown[]) => readStatement(...a),
  exportXlsx: (...a: unknown[]) => exportXlsx(...a),
  saveInsight: (...a: unknown[]) => saveInsight(...a),
  saveMemory: (...a: unknown[]) => saveMemory(...a),
  createAssistWorkflow: (...a: unknown[]) => createAssistWorkflow(...a),
}));
afterEach(() => {
  reader.ops = false;
});
// a source opened in the answer's panel reads its record through the reader's door
getSource.mockResolvedValue({ custody: [], text: "" });
/** The answer's one panel, opened from the action row's How I got this. */
const openHow = async (user = userEvent.setup()) => user.click(screen.getByTestId("answer-how-open"));
import { peekAssistPort, peekInsightsPort, clearAssistPort, clearInsightsPort } from "@/lib/ask-port";
import { applyEvent } from "@/lib/thread";
import { readSidebarPins } from "@/lib/sidebar-pins";
import type { Answer } from "@/lib/types";
import { TurnSections } from "./turn-sections";
import { AnswerCard, type Turn } from "./answer-card";
import { withoutFigureMarks } from "@/lib/citations";
import { AnswerContextPanel, figureSources } from "./answer-context";
import { AskReader } from "./ask-reader";
import { Proof } from "./answer-format";
import { answerMarks, clickedSources, orderSources, whyLines } from "./answer-sources";
import { deduplicateEvidence } from "./evidence-list";
import { AnswerText, calculationSteps, gapLine, sameAsChart, splitTables, stepsOf } from "./simple-answer";

const simple: Answer = {
  answer_id: "a1",
  question: "What do we owe our top suppliers?",
  conversation_id: "c1",
  outcome: "partial",
  latency_ms: 9000,
  access_label: null,
  direct_answer: "Two suppliers hold most of it, as of Nov 17.\n\n| Supplier | Owed |\n|---|---|\n| North Co | 12,400.00 CAD |\n| South Ltd | 9 (unverified) USD |\n\nThe credit notes could not be checked.",
  facts: [],
  not_found: [{ what: "credit notes", where_it_would_live: "Sage" }],
  hidden: { count: 0 },
  conflicts: [],
  freshness: { as_of: "2026-11-17T22:00:00Z" },
  cited: [
    { about: "supplier balances", columns: ["supplier", "owed", "currency"], rows: [["North Co", "12400.00", "CAD"], ["South Ltd", "9", "USD"]], records: 2, as_of: "2026-11-17" },
    { about: "mail, Teams and documents", columns: ["citation", "snippet"], rows: [["original://m/1", "Statement attached"]], records: 1, as_of: null },
  ],
};

describe("source identity and backed figures", () => {
  const text = "Received 18 of 25 units.";
  const receipt = (id: string, figure: string) => ({
    handle: `record://receipts/${id}`, open_url: `/source?handle=receipts/${id}`,
    system: "Portal" as const, kind: "Receipt", title: "Delivery", read_in: [0],
    backs: [{ text, sentence: text, figures: [figure] }],
  });

  it("keeps the server's exact identifiers and cites each record for its own figure", () => {
    const items = [receipt("Ab", "18"), receipt("ab", "25")];
    const sources = orderSources(items);
    expect(sources.map((s) => s.handle)).toEqual(items.map((s) => s.handle));
    expect(figureSources(sources, "18")).toEqual([1]);
    expect(figureSources(sources, "25")).toEqual([2]);
    expect(answerMarks(text, sources, () => true)).toBe("Received ⟪18⟫ of ⟪25⟫ units.⟦1,2⟧");
  });

  it("leaves the shared card evidence grouping unchanged outside numbered answers", () => {
    const records = [receipt("Ab", "18"), receipt("ab", "25")];
    const cards = deduplicateEvidence(records);
    expect(cards).toHaveLength(1);
    expect(cards[0].handle).toBe(records[0].handle);
    expect(cards[0].backs).toEqual(records[0].backs);
    expect(orderSources(records)).toHaveLength(2);
  });

  it("keeps same-title records separate when their facts, reads or result handles differ", () => {
    const first = receipt("A", "18");
    const second = receipt("B", "18");
    expect(orderSources([first, { ...second, read_in: [1] }])).toHaveLength(2);
    expect(orderSources([first, { ...second, facts: [{ column: "lot", value: "B", label: "", figure: false }] }])).toHaveLength(2);
    expect(orderSources([{ ...first, handle: "sql://one" }, { ...second, handle: "sql://two" }])).toHaveLength(2);
  });

  it("merges duplicate captures without losing figures, distinct anchors, facts or reads", () => {
    const first = { ...receipt("A", "18"), facts: [{ column: "received", value: "18", label: "", figure: true }] };
    const next = { ...receipt("A", "25"), read_in: [1], facts: [{ column: "ordered", value: "25", label: "", figure: true }] };
    const extra = { ...next, backs: [{ text, sentence: "Received **18** of 25 units.", figures: ["25"] }] };
    const sources = orderSources([first, next, extra, next]);
    expect(sources).toHaveLength(1);
    expect(sources[0].backs).toEqual([{ text, sentence: text, figures: ["18", "25"] }, ...extra.backs]);
    expect(sources[0].facts).toEqual([...first.facts, ...next.facts]);
    expect(sources[0].read_in).toEqual([0, 1]);
    expect(answerMarks(text + " " + extra.backs[0].sentence, sources)).toBe(text + "⟦1⟧ " + extra.backs[0].sentence + "⟦1⟧");
    expect(first.backs[0].figures).toEqual(["18"]);
  });

  it("retains each message's contribution to the same sentence in one thread", () => {
    const mail = (id: string, figure: string) => ({
      ...receipt(id, figure), system: "Email" as const, handle: "graph-mail://example/" + id, thread: "conversation",
    });
    const messages = [mail("one", "18"), mail("two", "25")];
    const sources = orderSources(messages);
    expect(sources).toHaveLength(1);
    expect(sources[0].records).toEqual(messages);
    expect(answerMarks(text, sources, () => true)).toBe("Received ⟪18⟫ of ⟪25⟫ units.⟦1⟧");
  });
});

describe("answer tables", () => {
  it("keep a code, number or date on one line and let longer words wrap", () => {
    render(<AnswerText text={"| PO | Note |\n|---|---|\n| PO100415 | waiting on the carrier for two weeks |"} />);
    const code = screen.getByText("PO100415").closest("td");
    const note = screen.getByText("waiting on the carrier for two weeks").closest("td");
    expect(code?.className).toContain("whitespace-nowrap");
    expect(note?.className).not.toContain("whitespace-nowrap");
  });

  it("uses compact density and wrapping headers/text cells for wide 8-column PO tables so rightmost columns stay visible", () => {
    const md = [
      "| PO | Supplier | Buyer | Ordered | Requested by | Days overdue | Open value | PO total |",
      "|---|---|---|---|---|---|---|---|",
      "| PO100414 | Actera Ingredients & Specialty Chemicals Corp. | Taylor Valton | 2026-10-01 | 2026-10-20 | 44 | 19,662.00 USD | 19,662.00 USD |",
    ].join("\n");
    render(<AnswerText text={md} />);
    const table = screen.getByRole("table");
    expect(table).toHaveAttribute("data-dense", "true");
    const poTotalHeader = screen.getByText("PO total").closest("th");
    expect(poTotalHeader?.className).toContain("whitespace-normal");
    expect(poTotalHeader?.className).toContain("px-2");
    const supplierCell = screen.getByText("Actera Ingredients & Specialty Chemicals Corp.").closest("td");
    expect(supplierCell?.className).toContain("break-words");
    expect(supplierCell?.className).toContain("min-w-[140px]");
    expect(supplierCell?.className).toContain("max-w-[260px]");
    expect(screen.getAllByText("19,662.00 USD")).toHaveLength(2);
    // Quiet hover-only Copy icon button sits top-right (zero ugly bordered footer bar)
    const copyBtn = screen.getByTestId("table-copy-md-btn");
    expect(copyBtn.className).toContain("opacity-0");
    expect(copyBtn.className).toContain("group-hover/table:opacity-100");
  });
});

describe("answer table type", () => {
  it("uses the page font (never the monospace data font) and right-aligns number columns only", () => {
    render(<AnswerText text={"| Person | Replies |\n|---|---|\n| Ana | 12 |\n| Bo | 3.5% |"} />);
    const name = screen.getByText("Ana").closest("td");
    const count = screen.getByText("12").closest("td");
    expect(name?.className).not.toMatch(/\bnum\b|font-mono/);
    expect(count?.className).not.toMatch(/\bnum\b|font-mono/);
    expect(count?.className).toContain("text-right");
    expect(name?.className).not.toContain("text-right");
    expect(screen.getByText("Replies").closest("th")?.className).toContain("text-right");
  });

  it("right-aligns numeric columns containing currency prefixes, unverified figures before currency, or placeholder dashes", () => {
    render(<AnswerText text={"| Supplier | Owed |\n|---|---|\n| North Co | CA$12,400.00 |\n| South Ltd | 9 (unverified) USD |\n| East Inc | – |"} />);
    expect(screen.getByText("Owed").closest("th")?.className).toContain("text-right");
    expect(screen.getByText("CA$12,400.00").closest("td")?.className).toContain("text-right");
    expect(screen.getByText("–").closest("td")?.className).toContain("text-right");
  });
});

describe("splitTables", () => {
  it("takes Markdown tables out of the prose, keeps the rest in order", () => {
    const parts = splitTables(simple.direct_answer);
    expect(parts.map((p) => p.kind)).toEqual(["text", "table", "text"]);
    expect(parts[1]).toEqual({ kind: "table", head: ["Supplier", "Owed"], rows: [["North Co", "12,400.00 CAD"], ["South Ltd", "9 (unverified) USD"]] });
  });
  it("leaves a lone pipe line without a rule row as prose", () => {
    expect(splitTables("a | b\nnext").map((p) => p.kind)).toEqual(["text"]);
  });
});

describe("simple Ask answer", () => {
  it("shows the answer with its table and nothing between the question and it; How I got this opens the one panel", async () => {
    // a search kept before its own words were (no described): named by the titles it found
    const kept: Answer = { ...simple, cited: [simple.cited![0], { ...simple.cited![1], columns: ["citation", "title", "snippet"], rows: [["original://m/1", "Statement attached", "See the PDF"]] }] };
    const turn: Turn = { id: "t", question: "q", phase: "done", streamed: "", answer: kept };
    render(<AnswerCard turn={turn} />);
    const card = screen.getByTestId("simple-answer");
    expect(card.querySelector("table")).not.toBeNull();
    expect(card).toHaveTextContent("12,400.00 CAD");
    expect(card).toHaveTextContent("could not be checked");
    for (const gone of ["Partly answered", "Still to confirm", "General knowledge", "Show all", "Sources", "Checked"]) expect(card).not.toHaveTextContent(gone);
    // owner 12-09: no tabs, no thought-process line, no sources strip around the answer
    for (const id of ["thought-process", "ask-display-switcher", "chain-of-custody", "simple-sources", "answer-card"]) expect(screen.queryByTestId(id)).toBeNull();
    expect(screen.queryByTestId("answer-context")).toBeNull();
    await openHow();
    const how = await screen.findByTestId("answer-how");
    expect(how).toHaveTextContent("supplier balances");
    expect(screen.getByTestId("how-custody")).toHaveTextContent("Statement attached");
    expect(screen.getByTestId("how-custody")).not.toHaveTextContent("mail, Teams and documents");
  });

  it("says the measure definitions the figures rest on in How I got this, never a statement", async () => {
    const worked: Answer = {
      ...simple,
      cited: [{ ...simple.cited![0], query: "SELECT supplier, owed, currency FROM supplier_balances", measure: null }, simple.cited![1]],
      definitions: [{ id: "payables_open", name: "Payables open", definition: "Open supplier invoices, by currency.", owner: "Finance", version: "v1a2b3c4d", defined_on: "2026-11-23" }],
    };
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: worked }} />);
    expect(screen.queryByTestId("simple-definitions")).toBeNull();
    await openHow();
    const defs = await screen.findByTestId("how-definitions");
    expect(defs).toHaveTextContent("Uses Finance's agreed definition of Payables open");
    expect(defs).not.toHaveTextContent("v1a2b3c4d");
    await userEvent.click(screen.getByTestId("measure-definitions-toggle"));
    expect(screen.getByTestId("measure-definitions")).toHaveTextContent("Open supplier invoices, by currency.");
    // a source's statement is never shown to people (owner 12-09)
    expect(document.body).not.toHaveTextContent("SELECT supplier");
  });

  it("lists what a source's query reads and filters on; a changed or removed filter reads again as the reader and Reset goes back", async () => {
    const sql = "SELECT supplier, owed, currency FROM supplier_balances WHERE owed > 0 AND currency = 'CAD'";
    const worked: Answer = {
      ...simple,
      cited: [{ ...simple.cited![0], query: sql, measure: null, work: { views: ["supplier_balances"], more_filters: 0, filters: [{ index: 0, text: "owed > 0" }, { index: 1, text: "currency = 'CAD'" }] } }],
    };
    readStatement.mockReset().mockResolvedValueOnce({ sql: "x", columns: ["supplier", "owed", "currency"], rows: [["West Inc", "77.00", "USD"]], row_count: 1, truncated: false, read_at: "2026-11-23T17:00:00Z", as_of: null, work: null });
    readStatement.mockRejectedValueOnce(Object.assign(new Error("x"), { code: "filter_unworkable" }));
    reader.ops = true;
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: worked }} />);
    await openHow();
    await userEvent.click(await screen.findByRole("button", { name: "See the rows" }));
    const work = screen.getByTestId("simple-work");
    expect(work).toHaveTextContent("Reads supplier_balances");
    await userEvent.click(screen.getByRole("button", { name: "currency = 'CAD'" }));
    await userEvent.click(screen.getByRole("button", { name: "Take out" }));
    await waitFor(() => expect(screen.getByText("West Inc")).toBeTruthy());
    expect(readStatement).toHaveBeenCalledWith(sql, [{ index: 1, text: null }]);
    // the next change carries every change so far, by the original statement's places
    await userEvent.click(screen.getByRole("button", { name: "owed > 0" }));
    const box = screen.getByLabelText("Filter 1");
    await userEvent.clear(box);
    await userEvent.type(box, "owed > 1000{Enter}");
    await waitFor(() => expect(screen.getByRole("alert")).toBeTruthy());
    expect(readStatement).toHaveBeenLastCalledWith(sql, [{ index: 0, text: "owed > 1000" }, { index: 1, text: null }]);
    expect(screen.getByText("West Inc")).toBeTruthy();   // a refused change leaves the last read shown
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await userEvent.click(screen.getByRole("button", { name: "Reset filters" }));
    await waitFor(() => expect(screen.queryByText("West Inc")).toBeNull());
    expect(screen.getByTestId("answer-read-view")).toHaveTextContent("North Co");
    expect(readStatement).toHaveBeenCalledTimes(2);
    reader.ops = false;
  });

  it("an answer that asks back offers the readings as quick replies, and a declared gap says what is not on record", async () => {
    const onClarify = vi.fn();
    const asked: Answer = { ...simple, outcome: "abstained", direct_answer: "Two Croda accounts match.", cited: [], clarify: { question: "Which Croda account?", options: [{ label: "Croda Inc (US)", detail: null, object: null }, { label: "Croda Canada", detail: null, object: null }], free_text: true }, not_found: [] };
    const { unmount } = render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: asked }} onClarify={onClarify} />);
    expect(screen.getByText("Which Croda account?")).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Croda Canada" }));
    expect(onClarify).toHaveBeenCalled();
    unmount();
    const gap: Answer = { ...simple, outcome: "not_found", direct_answer: "Freight cost per shipment is not kept.", cited: [], not_found: [{ what: "freight cost per shipment", where_it_would_live: "carrier invoices" }] };
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "Freight is not kept.\n```gap\n{\"missing\": \"x\"}\n```", answer: gap }} />);
    // the model's own phrases under one label, no sentence around them (owner 12-09)
    expect(screen.getByTestId("simple-gaps").textContent).toBe("Not on recordFreight cost per shipment: carrier invoices.");
    expect(screen.queryByText(/```gap/)).toBeNull();
  });

  it("a run that failed shows no Correct/Wrong and no Deep research", async () => {
    const ok: Turn = { id: "t", question: "q", phase: "done", streamed: "", answer: simple };
    const { unmount } = render(<AnswerCard turn={ok} onDeeper={() => {}} />);
    expect(screen.queryByRole("button", { name: /this answer was right/i })).not.toBeNull();
    await userEvent.click(screen.getByTestId("answer-more-actions"));
    expect(screen.queryByText("Deep research")).not.toBeNull();
    unmount();
    const failed: Turn = { ...ok, answer: { ...simple, assistant_unavailable: "usage_limit" } };
    render(<AnswerCard turn={failed} onDeeper={() => {}} />);
    expect(screen.queryByRole("button", { name: /this answer was right/i })).toBeNull();
    expect(screen.queryByText("Deep research")).toBeNull();
  });

  it("shows each file the answer made as a card under its opening that opens it in the panel", async () => {
    const doc = { name: "Late POs.docx", kind: "docx" as const, size: 2048, download_url: "/api/instruct/files/f_0123456789abcdef01234567" };
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: { ...simple, documents: [doc] } }} />);
    const card = screen.getByTestId("answer-made-card");
    expect(card).toHaveTextContent("Late POs.docx");
    expect(card).toHaveTextContent("DOCX · 2 KB");
    // under the opening paragraph, before the rest of the answer
    const lead = screen.getByText(/Two suppliers hold most of it/);
    expect(lead.compareDocumentPosition(card) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(card.compareDocumentPosition(screen.getByTestId("simple-answer").querySelector("table")!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.queryByTestId("document-changes")).toBeNull();
    await userEvent.click(card);
    const link = await screen.findByText("Download");
    expect(link.getAttribute("href")).toBe(doc.download_url);
    expect(link.getAttribute("download")).toBe("Late POs.docx");
  });

  it("an edited copy lists every change before and after, to review before it is used", () => {
    const doc = {
      name: "Agreement (edited).docx", kind: "docx" as const, size: 4096,
      download_url: "/api/instruct/files/f_0123456789abcdef01234568",
      changes: [{ field: "paragraph", before: "within thirty (30) days (Net 30)", after: "within forty-five (45) days (Net 45)" },
                { field: "Product", before: "", after: "Rosemary Mint Body Wash" }],
    };
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: { ...simple, documents: [doc] } }} />);
    const changes = screen.getByTestId("document-changes");
    expect(changes).toHaveTextContent("2 changes from the original");
    expect(changes.querySelector("del")?.textContent).toBe("within thirty (30) days (Net 30)");
    expect([...changes.querySelectorAll("ins")].map((n) => n.textContent)).toEqual(
      ["within forty-five (45) days (Net 45)", "Rosemary Mint Body Wash"]);
  });

  it("an answer from the other path keeps the full card", () => {
    const { cited: _gone, ...full } = simple;
    void _gone;
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: full }} />);
    expect(screen.getByTestId("answer-card")).toBeInTheDocument();
    expect(screen.queryByTestId("simple-answer")).toBeNull();
  });

  it("whole tokens replace what was shown and mark the turn simple; plain tokens append", async () => {
    let turn: Turn = { id: "t", question: "q", phase: "thinking", streamed: "" };
    turn = applyEvent(turn, { event: "token", data: { text: "Let me check", whole: true } });
    turn = applyEvent(turn, { event: "token", data: { text: "", whole: true } });
    turn = applyEvent(turn, { event: "token", data: { text: "It was 9 (unverified) USD.", whole: true } });
    expect(turn.streamed).toBe("It was 9 (unverified) USD.");
    expect(turn.simple).toBe(true);
    render(<AnswerCard turn={turn} />);
    // written out from the top while the answer is under way (``useReveal``)
    await waitFor(() => expect(screen.getByTestId("simple-answer")).toHaveTextContent("It was 9 (unverified) USD."));
    let old: Turn = { id: "o", question: "q", phase: "thinking", streamed: "" };
    old = applyEvent(old, { event: "token", data: { text: "PO 1 " } });
    old = applyEvent(old, { event: "token", data: { text: "is late." } });
    expect(old.streamed).toBe("PO 1 is late.");
    expect(old.simple).toBeFalsy();
  });

  it("bold the answer writes inside its table is bold, never asterisks", () => {
    render(<AnswerText text={"| Month | POs |\n|---|---|\n| March | 91 |\n| **Total** | **108 (unverified)** |"} />);
    const shown = screen.getByTestId("simple-answer-text");
    expect(shown.textContent).not.toContain("**");
    expect(screen.getByText("Total").tagName).toBe("STRONG");
    expect(screen.getAllByTitle(/Not found in the records this answer read/).map((m) => m.textContent)).toEqual(["108 (unverified)"]);
  });

  it("an unverified figure is underlined with a tooltip, never words in the middle of the sentence", () => {
    render(<AnswerText text={"On standard 30 (unverified)-day terms, open for 7 (unverified) weeks.\n\n| PO | Total |\n|---|---|\n| 1 | 9 (unverified) USD |"} />);
    const shown = screen.getByTestId("simple-answer-text").cloneNode(true) as HTMLElement;
    shown.querySelectorAll(".sr-only").forEach((n) => n.remove());
    expect(shown.textContent).toContain("On standard 30-day terms, open for 7 weeks.");
    expect(shown.textContent).toContain("9 USD");
    expect(shown.textContent).not.toContain("unverified");
    const marks = screen.getAllByTitle(/Not found in the records this answer read/);
    expect(marks.map((m) => m.textContent)).toEqual(["30 (unverified)", "7 (unverified)", "9 (unverified)"]);
  });

  it("while it works, the steps say what it reads and what came back; narration then a read is reading, not writing", async () => {
    let turn: Turn = { id: "t", question: "q", phase: "thinking", streamed: "" };
    const step = (message: string) => ({ event: "status" as const, data: { step: "reading" as const, message, elapsed_ms: 1 } });
    turn = applyEvent(turn, step("Querying purchase orders"));
    turn = applyEvent(turn, step("2 rows from purchase orders"));
    turn = applyEvent(turn, { event: "token", data: { text: "Let me check the suppliers.", whole: true } });
    turn = applyEvent(turn, step("Querying suppliers"));
    expect(turn.phase).toBe("thinking");
    const { unmount } = render(<AnswerCard turn={turn} />);
    const progress = screen.getByTestId("progress");
    expect(progress).toHaveTextContent("2 rows from purchase orders");
    expect(progress).toHaveTextContent("Querying suppliers");
    expect(progress).not.toHaveTextContent("Writing");
    await waitFor(() => expect(screen.getByTestId("simple-answer")).toHaveTextContent("Let me check the suppliers."));
    unmount();
    turn = applyEvent(turn, { event: "token", data: { text: "", whole: true } });
    turn = applyEvent(turn, { event: "token", data: { text: "Two are open.", whole: true } });
    expect(turn.phase).toBe("streaming");
    render(<AnswerCard turn={turn} />);
    expect(screen.getByTestId("progress")).toHaveTextContent("Writing");
  });
});

describe("simple Ask Excel export", () => {
  it("exports the whole answer from the footer and carries truncation metadata for previewed sources", async () => {
    exportXlsx.mockReset().mockResolvedValue(new Blob(["xlsx"]));
    if (!URL.createObjectURL) Object.defineProperty(URL, "createObjectURL", { value: () => "blob:x", configurable: true });
    if (!URL.revokeObjectURL) Object.defineProperty(URL, "revokeObjectURL", { value: () => {}, configurable: true });
    const preview: Answer = {
      ...simple,
      cited: [{ ...simple.cited![0], records: 250, query: "SELECT supplier, owed, currency FROM supplier_balances" }],
    };
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: preview }} />);
    await userEvent.click(screen.getByTestId("answer-more-actions"));
    const buttons = screen.getAllByTestId("excel-export-btn");
    // Last export button is in the SimpleAnswer footer More menu (answer-level export)
    await userEvent.click(buttons[buttons.length - 1]);
    await waitFor(() => expect(exportXlsx).toHaveBeenCalledTimes(1));
    expect(exportXlsx.mock.calls[0][0]).toMatchObject({
      title: preview.question,
      summary: preview.direct_answer,
      tables: [
        {
          title: "supplier balances",
          total_rows: 250,
          records: 250,
          truncated: true,
        },
      ],
    });
  });
});

describe("Ask chart placement and streaming", () => {
  const monthlyChart = {
    kind: "bar" as const,
    title: "Monthly revenue for 2026 (CAD)",
    x: "month",
    labels: ["Jan", "Feb", "Mar"],
    series: [{ name: "revenue", values: [100000, 120000, 115000] }],
    rows: 3,
    shown: 3,
    currency: "CAD",
  };

  it("retains a written table unless every header, label and value matches the chart table", () => {
    const header = ["Month", "Revenue"];
    const rows = [["Jan", "100,000 CAD"], ["Feb", "120,000 CAD"], ["Mar", "115,000 CAD"]];
    const charts = [monthlyChart];
    expect(sameAsChart(header, rows, charts)).toBe(true);
    expect(sameAsChart(["Month", "Costs"], rows, charts)).toBe(false);
    for (const first of [["Jan 2025", "100,000 CAD"], ["Jan⟦1⟧", "100,000 CAD"], ["Jan", "100,000 USD"], ["Jan", "101,000 CAD"]]) {
      expect(sameAsChart(header, [first, ...rows.slice(1)], charts)).toBe(false);
    }
    expect(sameAsChart(header, rows, [{
      ...monthlyChart, series: [{ name: "revenue", values: [100000.001, 120000, 115000] }],
    }])).toBe(false);
    const changed = ["| Month | Revenue |", "|---|---|", "| Jan | 101,000 CAD |", "| Feb | 120,000 CAD |", "| Mar | 115,000 CAD |"].join("\n");
    render(<AnswerText text={changed} charts={charts} />);
    expect(screen.getByTestId("answer-charts")).toBeVisible();
    expect(screen.getByText("101,000 CAD")).toBeVisible();
  });

  it("renders charts right after the opening summary paragraph and before the Markdown breakdown table", () => {
    const withChart: Answer = {
      ...simple,
      question: "Plot monthly revenue for 2026 in CAD",
      direct_answer: [
        "Monthly invoiced revenue for 2026 totaled 335,000 CAD across three months.",
        "",
        "| Month | Revenue |",
        "|---|---|",
        "| Jan | 100,000 CAD |",
        "| Feb | 120,000 CAD |",
        "| Mar | 115,000 CAD |",
        "",
        "- Peak month was February.",
      ].join("\n"),
      charts: [monthlyChart],
    };
    render(<AnswerCard turn={{ id: "t-chart", question: withChart.question, phase: "done", streamed: "", answer: withChart }} />);

    const summary = screen.getByText(/Monthly invoiced revenue for 2026 totaled/);
    const chart = screen.getByTestId("answer-charts");
    // The chart's own Table view already holds this entire table.
    expect(screen.queryByTestId("table-copy-md-btn")).toBeNull();
    expect(summary.compareDocumentPosition(chart) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(chart.compareDocumentPosition(screen.getByText(/Peak month was February/)) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("renders charts at the top when the answer starts directly with a Markdown table", () => {
    const tableFirst: Answer = {
      ...simple,
      direct_answer: "| Month | Revenue |\n|---|---|\n| Jan | 100,000 CAD |\n| Feb | 120,000 CAD |",
      charts: [monthlyChart],
    };
    render(<AnswerCard turn={{ id: "t-table-first", question: "Plot monthly revenue", phase: "done", streamed: "", answer: tableFirst }} />);

    const chart = screen.getByTestId("answer-charts");
    const table = screen.getByTestId("simple-answer").querySelector("table");
    expect(table).not.toBeNull();
    expect(chart.compareDocumentPosition(table!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("renders early charts SSE event immediately while streaming before the final answer arrives", async () => {
    let turn: Turn = { id: "t-stream-chart", question: "Plot monthly revenue for 2026 in CAD", phase: "thinking", streamed: "" };
    turn = applyEvent(turn, {
      event: "token",
      data: {
        text: "Monthly revenue for 2026 totaled 335,000 CAD.\n\n| Month | Revenue |\n|---|---|\n| Jan | 100,000 CAD |",
        whole: true,
      },
    });
    turn = applyEvent(turn, {
      event: "charts",
      data: { charts: [monthlyChart] },
    });
    expect(turn.phase).toBe("streaming");
    expect(turn.charts).toHaveLength(1);

    render(<AnswerCard turn={turn} />);
    await waitFor(() => expect(screen.getByTestId("answer-charts")).toBeInTheDocument());
    expect(screen.getByTestId("answer-charts")).toHaveTextContent("Monthly revenue for 2026 (CAD)");
    await waitFor(() => expect(screen.getByTestId("simple-answer").querySelector("table")).not.toBeNull());
    const table = screen.getByTestId("simple-answer").querySelector("table")!;
    expect(screen.getByTestId("answer-charts").compareDocumentPosition(table) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("renders Save answer, Pin to Insights, Schedule update, and Save instruction utility actions under finished answers", async () => {
    saveInsight.mockReset().mockResolvedValue({ id: "ins-1" });
    saveMemory.mockReset().mockResolvedValue({ id: 7, kind: "instruction", text: "Show CAD first" });
    const withSqlChart: Answer = {
      ...simple,
      charts: [{ ...monthlyChart, sql: "SELECT month, revenue FROM sales_invoices" }],
    };
    render(<AnswerCard turn={{ id: "t-util", question: simple.question, phase: "done", streamed: "", answer: withSqlChart }} showNote />);

    // Save keeps the chat in the sidebar's Pinned list, where the person finds it again
    window.localStorage.clear();
    expect(screen.queryByTestId("answer-save-btn")).toBeNull();
    await userEvent.click(screen.getByTestId("answer-more-actions"));
    const saveBtn = screen.getByTestId("answer-save-btn");
    expect(saveBtn).toHaveTextContent("Save");
    await userEvent.click(saveBtn);
    expect(saveBtn).toHaveTextContent("Saved");
    expect(readSidebarPins().map((p) => [p.href, p.kind])).toEqual([["/ask?c=c1", "ask"]]);
    await userEvent.click(saveBtn);
    expect(saveBtn).toHaveTextContent("Save");
    expect(readSidebarPins()).toEqual([]);

    // Pin to Insights pins the chart (inside the same More menu)
    await userEvent.click(screen.getByTestId("answer-pin-insights"));
    await waitFor(() => expect(saveInsight).toHaveBeenCalledTimes(1));
    expect(await screen.findByTestId("answer-pin-insights-done")).toHaveAttribute("href", "/insights");

    // Schedule update trigger is present
    expect(screen.getByTestId("schedule-update-trigger")).toHaveTextContent("Schedule");

    // Save instruction with Context note vs Instruction toggle (inside the More menu)
    await userEvent.click(screen.getByTestId("save-instruction-open"));
    expect(screen.getByTestId("save-instruction-kind-fact")).toHaveTextContent("Context note");
    expect(screen.getByTestId("save-instruction-kind-instruction")).toHaveTextContent("Instruction");
    await userEvent.type(screen.getByLabelText(/Standing instruction/i), "Show CAD first");
    await userEvent.click(screen.getByTestId("save-instruction-submit"));
    await waitFor(() => expect(saveMemory).toHaveBeenCalledWith({ kind: "instruction", text: "Show CAD first" }));
    expect(await screen.findByTestId("save-instruction-status")).toHaveTextContent("Instruction saved");
  });

  it("never offers Inspect SQL, even when a cited query exists, and renders a collapsible live progress trace while busy", async () => {
    const withQuery: Answer = {
      ...simple,
      cited: [{ ...simple.cited![0], query: "SELECT supplier, owed FROM supplier_balances ORDER BY owed DESC" }],
    };
    const { unmount } = render(<AnswerCard turn={{ id: "t-sql", question: simple.question, phase: "done", streamed: "", answer: withQuery }} />);
    expect(screen.queryByTestId("footer-sql-panel")).toBeNull();
    await userEvent.click(screen.getByTestId("answer-more-actions"));
    expect(screen.queryByTestId("footer-inspect-sql")).toBeNull();
    expect(document.body).not.toHaveTextContent(/SELECT supplier|SQL/);
    unmount();

    render(<AnswerCard turn={{ id: "t-busy", question: "q", phase: "thinking", streamed: "", simple: true, steps: ["Checking open POs", "Reading supplier emails"] }} />);
    expect(screen.getByTestId("progress-summary")).toHaveTextContent("Reading supplier emails");
    expect(screen.getByTestId("progress-elapsed")).toHaveTextContent(/\d+s/);
  });

  it("shows no thought process over a finished answer, keeps the CSV actions in More, and opens its chart in the side panel", async () => {
    const onOpenArtifact = vi.fn();
    const completed: Answer = { ...simple, charts: [{ ...monthlyChart, sql: "SELECT month, revenue FROM sales_invoices" }] };
    render(
      <AnswerCard
        turn={{ id: "t-done-trace", question: "Show monthly revenue", phase: "done", streamed: "", simple: true, steps: ["Queried sales_invoices by month"], answer: completed }}
        onOpenArtifact={onOpenArtifact}
      />,
    );
    expect(screen.queryByTestId("thought-process")).toBeNull();
    await userEvent.click(screen.getByTestId("answer-more-actions"));
    expect(screen.getByTestId("answer-copy-csv-menu")).toBeInTheDocument();
    expect(screen.getByTestId("answer-download-csv-menu")).toBeInTheDocument();
    await userEvent.click(screen.getByTestId("open-side-panel"));
    expect(onOpenArtifact).toHaveBeenCalledTimes(1);
    expect(onOpenArtifact.mock.calls[0][0]).toMatchObject({ kind: "chart", title: "Monthly revenue for 2026 (CAD)" });
  });

  it("never auto-synthesizes inline charts from intermediate SQL lookup tables, keeps verification copy executive-clean, and renders structured Options A-D cards", async () => {
    const onAsk = vi.fn();
    const decisionAnswer: Answer = {
      ...simple,
      question: "How should we handle late PO 100432?",
      direct_answer: [
        "Two viable paths exist for PO 100432.",
        "",
        "### Option A: Expedite air freight (Recommended)",
        "- Why: Keeps the Dec 10 fill line on schedule.",
        "- Pros: Zero customer SLA penalty.",
        "- Risk: Adds $1,200 air surcharge.",
        "",
        "### Option B: Wait for standard ocean ETA",
        "- Why: Preserves freight budget.",
        "- Cons: Pushes production back 9 days.",
        "",
        "### Why this option",
        "Option A protects $48,000 in scheduled revenue for a $1,200 expedite fee.",
      ].join("\n"),
      charts: [],
      cited: [
        {
          about: "names",
          columns: ["kind", "status", "kind_total"],
          rows: [
            ["PurchaseOrder", "closed", "4"],
            ["PurchaseOrder", "draft", "4"],
            ["PurchaseOrder", "ACTIVE", "2"],
            ["PurchaseOrder", "Active", "2"],
          ],
          records: 4,
          as_of: null,
        },
      ],
      check: { status: "repaired", claims: 2, seconds: 3.1, why: null, disagrees: [] },
      inspect: {
        status: "agrees",
        plain: "Checked: 2 figures tied to the rows read (see each under the answer).",
        detail: [],
        seconds: 0.2,
      },
    };

    render(<AnswerCard turn={{ id: "t-opt", question: decisionAnswer.question, phase: "done", streamed: "", answer: decisionAnswer }} onAsk={onAsk} />);

    // Zero auto-synthesized junk chart from `kind / status / kind_total`
    expect(screen.queryByTestId("answer-charts")).toBeNull();
    expect(screen.queryByTestId("display-tab-chart")).toBeNull();

    // no verification pill or status line around the answer (owner 12-09)
    expect(screen.queryByTestId("simple-verification")).toBeNull();
    expect(screen.queryByTestId("answer-status")).toBeNull();

    // Structured Options A/B cards + Why callout + Choose A action
    const cards = screen.getAllByTestId("ask-option-card");
    expect(cards).toHaveLength(2);
    expect(cards[0]).toHaveAttribute("data-option-id", "A");
    expect(cards[0]).toHaveTextContent("Expedite air freight");
    expect(cards[0]).toHaveTextContent("Recommended");
    expect(cards[1]).toHaveAttribute("data-option-id", "B");
    expect(screen.getByTestId("ask-decision-why")).toHaveTextContent("protects $48,000");

    await userEvent.click(screen.getByTestId("ask-option-choose-A"));
    expect(onAsk).toHaveBeenCalledWith(expect.stringContaining("Option A"));
  });

  it("never drops blocks following a single-newline break after an unpositioned chart", () => {
    const singleNewlineAnswer: Answer = {
      ...simple,
      question: "How did monthly revenue trend?",
      direct_answer: "Revenue climbed 18% this quarter.\n- Jan: $100,000\n- Feb: $118,000",
      charts: [monthlyChart],
    };

    render(
      <AnswerCard
        turn={{
          id: "t-single-nl",
          question: singleNewlineAnswer.question,
          phase: "done",
          streamed: "",
          simple: true,
          answer: singleNewlineAnswer,
        }}
      />,
    );

    const textEl = screen.getByTestId("simple-answer-text");
    expect(textEl).toHaveTextContent("Revenue climbed 18% this quarter.");
    expect(textEl).toHaveTextContent("Jan: $100,000");
    expect(textEl).toHaveTextContent("Feb: $118,000");
    expect(screen.getByTestId("answer-charts")).toBeInTheDocument();
  });

  it("exposes Copy Markdown, Open in charts, and Create switch port-out actions on answers", async () => {
    clearInsightsPort();
    clearAssistPort();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });

    const done: Turn = {
      id: "t-port-out",
      question: "What do we owe our top suppliers?",
      phase: "done",
      streamed: "",
      simple: true,
      answer: {
        ...simple,
        direct_answer: "| Supplier | Open Balance |\n| --- | --- |\n| Apex | $12,000 |",
      },
    };

    render(<AnswerCard turn={done} />);

    await userEvent.click(screen.getByTestId("answer-copy-md"));
    expect(writeText).toHaveBeenCalledTimes(1);
    expect(writeText.mock.calls[0][0]).toContain("What do we owe our top suppliers?");
    expect(writeText.mock.calls[0][0]).toContain("| Apex | $12,000 |");

    await userEvent.click(screen.getAllByTestId("table-copy-md-btn")[0]);
    expect(writeText).toHaveBeenCalledTimes(2);
    expect(writeText.mock.calls[1][0]).toContain("| Supplier | Open Balance |");

    await userEvent.click(screen.getByTestId("answer-more-actions"));
    const portCharts = screen.getByTestId("answer-port-charts");
    expect(portCharts).toHaveAttribute("href", "/insights?port=1");
    await userEvent.click(portCharts);
    expect(peekInsightsPort()?.question).toBe("What do we owe our top suppliers?");

    if (!screen.queryByTestId("answer-port-switch")) {
      await userEvent.click(screen.getByTestId("answer-more-actions"));
    }
    const portSwitch = screen.getByTestId("answer-port-switch");
    expect(portSwitch).toHaveAttribute("href", "/assist?tab=switches&port=1");
    await userEvent.click(portSwitch);
    expect(peekAssistPort()?.mode).toBe("switch");
    expect(peekAssistPort()?.instruction).toContain("What do we owe our top suppliers?");

    clearInsightsPort();
    clearAssistPort();
  });

  it("has no view tabs: the answer's own table is inline whatever format was asked, with Copy and the port-outs", async () => {
    const user = userEvent.setup();
    const structuredTurn: Turn = {
      id: "t-switch-1", question: "Show overdue POs", phase: "done", streamed: "", simple: true,
      request: { files: [], extra: { mode: "fast", display_format: "table" } },
      answer: { ...simple, cited: [], direct_answer: "Here is the breakdown.\n\n| PO | Supplier | Days Late |\n| --- | --- | --- |\n| PO-1001 | Apex | 12 |\n| PO-1002 | West | 5 |" },
    };
    render(<AnswerCard turn={structuredTurn} />);
    expect(screen.queryByTestId("ask-display-switcher")).toBeNull();
    expect(screen.queryByRole("tab")).toBeNull();
    expect(screen.getByTestId("simple-answer").querySelector("table")).toHaveTextContent("PO-1002");
    expect(screen.getByTestId("answer-copy-md")).toBeInTheDocument();
    await user.click(screen.getByTestId("answer-more-actions"));
    expect(screen.getByTestId("answer-port-charts")).toBeInTheDocument();
    expect(screen.getByTestId("answer-port-switch")).toBeInTheDocument();
  });

  it("opens the More menu with viewport-aware placement, bounded scroll height, and all secondary actions reachable", async () => {
    const user = userEvent.setup();
    // a cited table carries its stored result handle (what Pin to Home pins)
    const withQuery: Answer = {
      ...simple,
      cited: [{ ...simple.cited![0], query: "SELECT supplier, owed FROM supplier_balances ORDER BY owed DESC", result: "sql://0123456789abcdef0123" }],
    };
    render(
      <AnswerCard
        turn={{ id: "t-more-pop", question: simple.question, phase: "done", streamed: "", answer: withQuery }}
        onAsk={() => {}}
        onDeeper={() => {}}
        showNote
      />,
    );

    const moreBtn = screen.getByTestId("answer-more-actions");

    // Near top of viewport -> opens downward so items never clip behind the top Ask header
    vi.spyOn(moreBtn, "getBoundingClientRect").mockReturnValue({
      top: 120,
      bottom: 148,
      left: 40,
      right: 110,
      width: 70,
      height: 28,
      x: 40,
      y: 120,
      toJSON: () => ({}),
    });
    await user.click(moreBtn);
    let downMenu = screen.getByTestId("answer-more-menu");
    expect(moreBtn).not.toHaveAttribute("aria-haspopup");
    expect(moreBtn).toHaveAttribute("aria-expanded", "true");
    expect(downMenu).toHaveRole("group");
    expect(downMenu).toHaveAccessibleName("More actions");
    await user.tab();
    expect(screen.getByTestId("email-draft-btn")).toHaveFocus();
    await user.keyboard("{Escape}");
    expect(moreBtn).toHaveFocus();
    expect(moreBtn).toHaveAttribute("aria-expanded", "false");
    await user.keyboard("{Enter}");
    downMenu = screen.getByTestId("answer-more-menu");
    expect(downMenu).toHaveAttribute("data-placement", "down");
    expect(downMenu.className).toContain("top-full");
    expect(downMenu.className).toContain("z-50");
    expect(downMenu.className).toContain("overflow-y-auto");
    expect(downMenu.className).toContain("max-h-[min(340px,calc(100vh-120px))]");

    for (const id of ["email-draft-btn", "answer-save-btn", "answer-share-btn"]) {
      expect(downMenu).toContainElement(screen.getByTestId(id));
    }
    // Verify all key secondary actions are present inside the menu
    expect(screen.getByTestId("answer-copy-md-menu")).toBeInTheDocument();
    expect(screen.getByTestId("make-document-btn")).toBeInTheDocument();
    expect(screen.getByTestId("schedule-update-trigger")).toBeInTheDocument();
    expect(screen.getByTestId("save-insights-page-btn")).toBeInTheDocument();
    expect(screen.getByTestId("answer-port-charts")).toBeInTheDocument();
    expect(screen.getByTestId("answer-pin-home")).toBeInTheDocument();
    expect(screen.getByTestId("answer-port-switch")).toBeInTheDocument();
    expect(screen.getByTestId("answer-hand-assist")).toBeInTheDocument();
    expect(screen.getByTestId("answer-weigh-options")).toBeInTheDocument();
    expect(screen.getByTestId("save-instruction-open")).toBeInTheDocument();
    expect(screen.queryByTestId("footer-inspect-sql")).toBeNull();
    expect(downMenu).toHaveTextContent("Deep research");

    // Close and reopen lower in viewport -> opens upward
    await user.click(moreBtn);
    expect(screen.queryByTestId("answer-more-menu")).toBeNull();
    vi.spyOn(moreBtn, "getBoundingClientRect").mockReturnValue({
      top: 520,
      bottom: 548,
      left: 40,
      right: 110,
      width: 70,
      height: 28,
      x: 40,
      y: 520,
      toJSON: () => ({}),
    });
    await user.click(moreBtn);
    const upMenu = screen.getByTestId("answer-more-menu");
    expect(upMenu).toHaveAttribute("data-placement", "up");
    expect(upMenu.className).toContain("bottom-full");
    expect(upMenu.className).toContain("z-50");
    expect(upMenu.className).toContain("overflow-y-auto");
    screen.getByTestId("email-draft-btn").focus();
    await user.keyboard("{Escape}");
    expect(screen.queryByTestId("answer-more-menu")).toBeNull();
    expect(moreBtn).toHaveFocus();
  });

  it("keeps the phone actions directly available and offers each only once", async () => {
    const original = window.matchMedia;
    const media = vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
      ...original(query), matches: query === "(max-width: 767px)",
    }));
    try {
      render(<AnswerCard turn={{ id: "t-phone", question: simple.question, phase: "done", streamed: "", answer: simple }} />);
      const ids = ["email-draft-btn", "answer-save-btn", "answer-share-btn"];
      for (const id of ids) expect(screen.getByTestId(id)).toBeInTheDocument();
      await userEvent.click(screen.getByTestId("answer-more-actions"));
      for (const id of ids) expect(screen.getAllByTestId(id)).toHaveLength(1);
    } finally {
      media.mockRestore();
    }
  });

  it("gives every file made one card, each opening its own view in the answer's panel", async () => {
    const doc1 = { name: "Robertet Sage AP and Stork Freight - Sidia fragrance 2025-2026.xlsx", kind: "xlsx" as const, size: 8192, download_url: "/api/instruct/files/f_0123456789abcdef01234567" };
    const doc2 = { name: "Freight Summary.docx", kind: "docx" as const, size: 4096, download_url: "/api/instruct/files/f_0123456789abcdef01234568" };
    const onOpenArtifact = vi.fn();
    render(<AnswerCard turn={{ id: "t-multi", question: "Build files", phase: "done", streamed: "", answer: { ...simple, documents: [doc1, doc2] } }} onOpenArtifact={onOpenArtifact} />);
    const cards = screen.getAllByTestId("answer-made-card");
    expect(cards.map((c) => c.textContent)).toEqual([expect.stringContaining(doc1.name), expect.stringContaining(doc2.name)]);
    expect(screen.queryByTestId("simple-documents")).toBeNull();
    await userEvent.click(cards[1]);
    expect(onOpenArtifact.mock.calls[0][0]).toMatchObject({ kind: "context", title: doc2.name, context: { view: { k: "file", i: 1 } } });
  });

  it("keeps the More menu open briefly to display 'Copied CSV' feedback before auto-closing", async () => {
    const user = userEvent.setup();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    render(
      <AnswerCard
        turn={{
          id: "t-csv",
          question: "Show overdue POs",
          phase: "done",
          streamed: "",
          answer: {
            ...simple,
            cited: [
              {
                about: "Overdue POs",
                as_of: "2026-12-03",
                query: "SELECT po, amount FROM pos",
                records: 2,
                columns: ["PO", "Amount"],
                rows: [
                  ["PO1001", "1200"],
                  ["PO1002", "800"],
                ],
              },
            ],
          },
        }}
      />,
    );

    await user.click(screen.getByTestId("answer-more-actions"));
    await user.click(screen.getByTestId("answer-copy-csv-menu"));

    expect(writeText).toHaveBeenCalledTimes(1);
    expect(await screen.findByTestId("answer-copy-csv-menu")).toHaveTextContent("Copied CSV");
    await waitFor(() => expect(screen.queryByTestId("answer-more-menu")).toBeNull(), { timeout: 1500 });
  });
});

describe("answer table amounts", () => {
  it("groups a column of amounts, keeps decimals, right-aligns, and leaves the text the copy uses raw", () => {
    render(<AnswerText text={"| Customer | Owed |\n|---|---|\n| Three Ships (NIU BODY INC.) | 1168912.90 |\n| PHILLIP ADAM INC (NA) | 672270.44 |\n| Small Co | 950.5 |\n| Zero Co | – |"} />);
    expect(screen.getByText("1,168,912.90").closest("td")?.className).toContain("text-right");
    expect(screen.getByText("1,168,912.90").closest("td")?.className).toContain("tabular-nums");
    expect(screen.getByText("672,270.44")).toBeTruthy();
    expect(screen.getByText("950.5")).toBeTruthy();
  });

  it("never groups identifiers: PO numbers, 6-digit codes, years, even beside an amount column", () => {
    render(<AnswerText text={"| PO | Item | Year | Amount |\n|---|---|---|---|\n| PO5482 | 106001 | 2026 | 12345.60 |\n| PO5483 | 106002 | 2025 | 9000.00 |"} />);
    expect(screen.getByText("PO5482")).toBeTruthy();
    expect(screen.getByText("106001")).toBeTruthy();
    expect(screen.getByText("2026")).toBeTruthy();
    expect(screen.getByText("12,345.60")).toBeTruthy();
    expect(screen.getByText("9,000.00")).toBeTruthy();
  });

  it("does not group a column of whole numbers, or a mixed column where amounts are not the majority", () => {
    render(<AnswerText text={"| Order | Ref |\n|---|---|\n| 1 | 1234567 |\n| 2 | 7654321 |\n| 3 | 12.50 |"} />);
    expect(screen.getByText("1234567")).toBeTruthy();
    expect(screen.getByText("7654321")).toBeTruthy();
  });
});

describe("Wave 31A calm provenance & verification cleanup", () => {
  it("consolidates provenance when evidence exists, strips raw Postgres SQL and internal window filler, and deduplicates untraced notices", async () => {
    const user = userEvent.setup();
    const messyAnswer: Answer = {
      ...simple,
      evidence: [
        {
          handle: "graph-mail://mbx-1/m1@v1",
          system: "Email",
          kind: "Email",
          title: "Freight quote",
          who: "Alice",
          when: "2026-10-01T10:00:00Z",
          excerpt: "On Wed, Oct 1 wrote:\nFrom: Bob\nSent: Tuesday\nAttached is the quote.",
          opened: true,
          open_url: "/source?handle=graph-mail%3A%2F%2Fmbx-1%2Fm1%40v1",
          external_url: null,
          external_label: null,
        },
      ],
      cited: [
        {
          about: "sales_invoice_lines",
          columns: ["customer", "amount"],
          rows: [["North Co", "12400.00"]],
          records: 282,
          as_of: "2026-11-17",
          query: "SELECT customer, amount FROM sales_invoice_lines WHERE sil.invoice_date >= date_trunc('month', now()) + interval '-12 months'",
          work: {
            views: ["sales_invoice_lines"],
            more_filters: 1,
            filters: [
              { index: 0, text: "coalesce(to_jsonb(sil) ->> 'is_test', 'false') <> 'true'" },
              { index: 1, text: "(pilot) IS NOT TRUE" },
              { index: 2, text: "sil.invoice_date >= date_trunc('month', (now() AT TIME ZONE 'America/New_York')) + interval '-12 months'::date" },
            ],
            // the server's words for them (ask_queries.worded): two said, one only counted
            said: [
              "a further condition on sales invoice lines (the exact rule is in the statement)",
              "Business Central records left out",
              "invoice date in the last 12 months",
            ],
          },
        },
      ],
      coverage: [
        { part: "sales_invoice_lines", period: "(no window recorded by the read)", reads: 1, found: 282 },
        { part: "graph_mail", period: "since 2025-01-01; no window recorded by the read", reads: 1, found: 1 },
      ],
      inspect: {
        status: "agrees",
        plain: "Checked: 2 figures not tied to any read (282, 2026).",
        detail: [],
        seconds: 0.2,
      },
      working: [
        "not in any result read: 282, 2026",
      ],
      untraced: ["282", "2026"],
    };

    render(<AnswerCard turn={{ id: "t-calm", question: "q", phase: "done", streamed: "", answer: messyAnswer }} />);
    await openHow(user);
    // the chain of custody in plain English: zero raw SQL in steps, zero filler, no untraced note
    const stepsEl = screen.getByTestId("how-custody");
    const covEl = screen.getByTestId("simple-coverage");
    expect(stepsEl).toHaveTextContent("Read sales invoice lines where Business Central records left out, invoice date in the last 12 months and one more condition (282 rows).");
    expect(stepsEl).not.toHaveTextContent(/further condition|exact rule|sales_invoice_lines/);
    expect(stepsEl).not.toHaveTextContent(/to_jsonb|IS NOT TRUE|AT TIME ZONE/i);
    expect(covEl).not.toHaveTextContent(/no window recorded by the read/i);
    expect(covEl).toHaveTextContent("Also read Outlook mail (since 2025-01-01): 1 found.");
    // a part a step reads is said once, in its step, with the step's own count
    expect(covEl).not.toHaveTextContent("Sales invoice lines");
    // no figure no read holds is listed (owner 12-09), and no statement anywhere
    expect(document.body).not.toHaveTextContent(/not in any result read|to_jsonb|SELECT/);
  });

  it("humanizes compound sql://#row= sums, subtraction/division formulas, and other fallback lines in Proof with zero raw sql:// URIs or | 2 markers", () => {
    const sql = "SELECT invoice_no, amount_due, revenue, cost FROM ar_open";
    render(
      <Proof
        testId="proof-humanized"
        lines={[
          `sql://8f3446ef0b03a7bf7dd0#row=0.amount_due + sql://8f3446ef0b03a7bf7dd0#row=1.amount_due + sql://8f3446ef0b03a7bf7dd0#row=2.amount_due + sql://8f3446ef0b03a7bf7dd0#row=3.amount_due | 2 = 281,812.10, from the statement ${sql}`,
          `sql://8f3446ef0b03a7bf7dd0#row=0.amount_due + sql://8f3446ef0b03a7bf7dd0#row=2.amount_due + sql://8f3446ef0b03a7bf7dd0#row=4.amount_due | 2 = 91,200.00, from the statement ${sql}`,
          `(sql://8f3446ef0b03a7bf7dd0#row=0.revenue - sql://8f3446ef0b03a7bf7dd0#row=0.cost) / sql://8f3446ef0b03a7bf7dd0#row=0.revenue | 2 = 0.42, from the statement ${sql}`,
          "sql://8f3446ef0b03a7bf7dd0#row=0.amount_due + sql://8f3446ef0b03a7bf7dd0#row=1.amount_due | 2 = 120,500.00",
        ]}
      />,
    );
    const el = screen.getByTestId("proof-humanized");
    expect(el).toHaveTextContent("Sum of rows 1\u20134 (amount due)");
    expect(el).toHaveTextContent("281,812.10");
    expect(el).toHaveTextContent("Sum of rows 1, 3, 5 (amount due)");
    expect(el).toHaveTextContent("91,200.00");
    expect(el).toHaveTextContent("(Row 1 revenue - Row 1 cost) / Row 1 revenue = 0.42");
    expect(el).toHaveTextContent("Sum of rows 1\u20132 (amount due): 120,500.00");
    expect(el).not.toHaveTextContent(/sql:\/\//i);
    expect(el).not.toHaveTextContent(/\|\s*2/);
  });
});

describe("How this was calculated reads as a clerk would say it (12-05 round 2)", () => {
  it("names a measure and its period, looks across kinds for one state, and says a read's own words", () => {
    const base = { columns: [], rows: [], as_of: null } as const;
    const steps = calculationSteps({
      cited: [
        { ...base, about: "sales orders", records: 1, query: "SELECT 1", work: { views: ["sales_orders"], filters: [], more_filters: 0, said: ["status is open", "of record is filled in", "a further condition on order type (the exact rule is in the statement)"] },
          measure: { id: "open_orders", name: "Open sales orders", owner: "Customer Service", definition: "x", version: "v1" } },
        { ...base, about: "sales invoice lines", records: 28, query: "SELECT 2", work: { views: ["sales_invoice_lines"], filters: [], more_filters: 0, said: ["Business Central records left out", "invoice date from 1 Oct 2026 to 31 Oct 2026"] },
          measure: { id: "revenue", name: "Revenue invoiced", owner: "Finance", definition: "x", version: "v1" } },
        { ...base, about: "x", records: 8, query: "SELECT 3", work: { views: ["sales_orders", "purchase_orders", "batches", "shipments"], filters: [], more_filters: 0, said: ["status is open"] } },
        { ...base, about: "suppliers", records: 3, query: "SELECT 4", work: { views: ["suppliers"], filters: [], more_filters: 0, said: ["name contains “robertet” or “stork”"] } },
      ],
    } as unknown as Answer);
    expect(steps).toEqual([
      "Open sales orders, as Customer Service defines it (1 row).",
      "Revenue invoiced, as Finance defines it, invoice date from 1 Oct 2026 to 31 Oct 2026 (28 rows).",
      "Looked for open items across sales orders, purchase orders, batches and shipments (8 found).",
      "Read suppliers where name contains “robertet” or “stork” (3 rows).",
    ]);
    expect(steps.join(" ")).not.toMatch(/of record|more condition|further condition/);
  });
});

describe("Needs review panel (live chat 12-05: figures listed twice, green tick, two SQL views, page size as a count)", () => {
  const answer: Answer = {
    ...simple,
    direct_answer: "R-0433 SLES stock is **−640.6 kg**. 91 batches couldn't be checked.",
    evidence: [
      { handle: "graph-mail://mbx-1/m1@v1", system: "Email", kind: "Email", title: "Lot on hold", who: "Luis", when: "2026-12-04T10:00:00Z",
        excerpt: "QC is leaning towards rejecting it.", opened: true, open_url: "/source?handle=x", external_url: null, external_label: null },
    ],
    cited: [
      { about: "lots", columns: ["qc_status", "on_hold", "n"], rows: [["Released", "False", "1648"]], records: 6, as_of: "2026-12-05",
        query: "SELECT qc_status, on_hold, COUNT(*) AS n FROM lots GROUP BY 1,2",
        work: { views: ["lots"], filters: [], more_filters: 0, said: [], grouped: ["qc status", "on hold"] } },
      { about: "lots", columns: ["lot_number", "qc_status"], rows: [["26K0315", "Quarantine"]], records: 62, as_of: "2026-12-05",
        query: "SELECT lot_number, qc_status FROM lots WHERE qc_status IN ('Quarantine','Rejected') OR on_hold",
        work: { views: ["lots"], filters: [{ index: 0, text: "qc_status IN ('Quarantine','Rejected') OR on_hold" }], more_filters: 0,
          said: ["qc status is Quarantine or Rejected, or on hold"] } },
    ],
    coverage: [
      { part: "Read: lots", sources: ["lots"], period: "no window recorded by the read", reads: 2, found: 68 },
      { part: "Read: graph_mail, teams, sharepoint", sources: ["graph_mail", "teams", "sharepoint"], period: "since 2026-11-01", reads: 2, found: 40, matched: 54, more: true },
    ],
    inspect: {
      status: "partial",
      plain: "Checked: 18 figures match the rows read; 1 figure worked out from figures read; 2 figures not found in any read.",
      detail: [],
      seconds: 0,
      worked_out: ["91 = 150 \u2212 59"],
      not_found: ["71.9", "T-7866"],
    },
    working: [],
    untraced: ["-640.6", "71.9", "776.9", "91", "T-7866"],
  };

  it("lists no figure as 'not in any record read' and flags nothing for it (owner 12-09), says a search page as read, and words each read", async () => {
    const user = userEvent.setup();
    render(<AnswerCard turn={{ id: "t-1205", question: "q", phase: "done", streamed: "", answer }} />);
    await openHow(user);
    // figures no read holds are not a flag (owner 12-09)
    const panel = screen.getByTestId("answer-how");
    expect(panel.textContent ?? "").not.toMatch(/in any record read|71\.9|T-7866|776\.9|SQL/);
    // a search that read one page of more is said as read, never "40 found"
    const cov = screen.getByTestId("simple-coverage");
    expect(cov).toHaveTextContent("40 read; at least 54 match");
    // the lots part is its two steps' (6 groups, 62 rows), never a third count beside them
    expect(cov).not.toHaveTextContent("68 found");
    // each read in the words of its filters and what it groups by
    const steps = screen.getByTestId("how-custody");
    expect(steps).toHaveTextContent("Read lots grouped by qc status and on hold (6 groups).");
    expect(steps).toHaveTextContent("Read lots where qc status is Quarantine or Rejected, or on hold (62 rows).");
  });

  describe("desktop answer sections", () => {
    beforeEach(() => {
      const original = window.matchMedia;
      const media = vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
        ...original(query), matches: query === "(min-width: 1024px)",
      }));
      return () => media.mockRestore();
    });

    it("jumps by occurrence inside the chosen turn without changing a table or the URL", async () => {
      const user = userEvent.setup();
      const onJump = vi.fn();
      const before = location.href;
      const text = [
        "Lead.", "## Fees", "**Not a section**", "| Name | Value |\n|---|---|\n| Sample | 8 |",
        "```\n## Not a heading\n```", "### Fees", "See the figures.",
      ].join("\n\n");
      render(
        <div className="ask-thread-scroll">
          {["one", "two"].map((id) => (
            <section className="ask-turn-enter" key={id} style={{ scrollMarginTop: 24 }}>
              <h2>Question</h2>
              <TurnSections onJump={onJump} />
              <AnswerCard turn={{ id, question: "q", phase: "done", streamed: "",
                answer: { ...simple, answer_id: id, direct_answer: text } }} />
            </section>
          ))}
        </div>,
      );
      const thread = document.querySelector<HTMLElement>(".ask-thread-scroll")!;
      Object.defineProperties(thread, { clientHeight: { value: 400 }, scrollHeight: { value: 1700 } });
      thread.scrollTop = 100;
      const second = thread.querySelectorAll<HTMLElement>(".ask-turn-enter")[1]!;
      const heading = second.querySelector<HTMLElement>(".ask-prose > h3")!;
      vi.spyOn(heading, "getBoundingClientRect").mockReturnValue({ top: 500 } as DOMRect);
      const table = within(second).getByRole("table");
      const horizontal = table.closest<HTMLElement>(".table-scroll")!;
      horizontal.scrollLeft = 35;
      const toggle = within(second).getByText("Sections");
      await waitFor(() => expect(toggle).toBeVisible());
      await user.click(toggle);
      const control = toggle.closest("details")!;
      const choices = await within(control).findAllByRole("button");
      expect(choices).toHaveLength(2);
      expect(choices[0]).toHaveAccessibleName("1. Fees");
      expect(choices[1]).toHaveAccessibleName("2. Fees");
      choices[1]!.focus();
      await user.keyboard("{Enter}");
      expect(heading).toHaveFocus();
      expect(control.open).toBe(false);
      expect(thread.scrollTop).toBe(576);
      expect(horizontal.scrollLeft).toBe(35);
      expect(onJump).toHaveBeenCalledTimes(1);
      expect(location.href).toBe(before);
    });

    it("jumps to standalone bold labels when there is no outline, ignoring inline emphasis, lists and tables", async () => {
      const user = userEvent.setup();
      const onJump = vi.fn();
      const text = [
        "**A lead** with more text.", "**First**", "- **List item**", "**Second**",
        "| Name | Amount |\n|---|---|\n| **Total** | 8 |", "A last paragraph.",
      ].join("\n\n");
      render(
        <div className="ask-thread-scroll">
          <section className="ask-turn-enter">
            <TurnSections onJump={onJump} />
            <AnswerCard turn={{ id: "turn", question: "q", phase: "done", streamed: "",
              answer: { ...simple, direct_answer: text } }} />
          </section>
        </div>,
      );
      const toggle = screen.getByText("Sections");
      await waitFor(() => expect(toggle).toBeVisible());
      await user.click(toggle);
      const control = toggle.closest("details")!;
      const choices = await within(control).findAllByRole("button");
      expect(choices.map((item) => item.getAttribute("aria-label"))).toEqual(["1. First", "2. Second"]);
      await user.click(choices[1]!);
      expect(screen.getByText("Second").closest("p")).toHaveFocus();
      expect(control.open).toBe(false);
      expect(onJump).toHaveBeenCalledTimes(1);
    });

    it("updates a mixed outline as final paragraphs gain or lose standalone emphasis", async () => {
      const user = userEvent.setup();
      const card = (label: string, bold: boolean) => (
        <section className="ask-turn-enter">
          <TurnSections onJump={vi.fn()} />
          <div data-answer-complete="">
            <div data-answer-prose="">
              <div className="ask-prose">
                <h2>Overview</h2>
                <p data-standalone-bold={bold || undefined}><strong>{label}</strong></p>
                <p>A paragraph</p>
              </div>
            </div>
          </div>
        </section>
      );
      const { rerender } = render(card("First", false));
      const toggle = screen.getByText("Sections");
      expect(toggle).not.toBeVisible();
      rerender(card("First", true));
      await waitFor(() => expect(toggle).toBeVisible());
      await user.click(toggle);
      expect(await screen.findByRole("button", { name: "2. First" })).toBeVisible();
      rerender(card("Revised", true));
      expect(await screen.findByRole("button", { name: "2. Revised" })).toBeVisible();
      rerender(card("Revised", false));
      await waitFor(() => expect(toggle).not.toBeVisible());
    });

    it("waits for final headings, closes on Escape and forgets replaced headings", async () => {
      const user = userEvent.setup();
      const onJump = vi.fn();
      const card = (text: string, busy = false) => (
        <section className="ask-turn-enter">
          <TurnSections onJump={onJump} />
          <AnswerCard turn={{ id: "turn", question: "q", phase: busy ? "streaming" : "done",
            streamed: text, answer: { ...simple, direct_answer: text } }} />
        </section>
      );
      const text = "## One\n\n## Two";
      const { rerender } = render(card(text, true));
      const toggle = screen.getByText("Sections");
      expect(toggle).not.toBeVisible();
      rerender(card(text));
      await waitFor(() => expect(toggle).toBeVisible());
      await user.click(toggle);
      toggle.focus();
      await user.keyboard("{Escape}");
      expect(toggle).toHaveFocus();
      expect(toggle.closest("details")!.open).toBe(false);
      rerender(card("## One"));
      await waitFor(() => expect(toggle).not.toBeVisible());
      expect(onJump).not.toHaveBeenCalled();
    });

    it("keeps embedded answers on the existing inline actions without desktop Ask controls", () => {
      renderEmbedded(<AnswerCard turn={{ id: "embedded", question: "q", phase: "done", streamed: "", answer }} />);
      const footer = within(screen.getByTestId("simple-answer-footer"));
      expect(footer.getByTestId("answer-save-btn")).toBeVisible();
      expect(footer.getByTestId("answer-more-actions")).toHaveAttribute("aria-haspopup", "menu");
      expect(footer.queryByTestId("answer-sources-open")).toBeNull();
    });

    function renderDesktopAnswer(value: Answer) {
      render(<AnswerCard turn={{ id: "desktop-sections", question: "q", phase: "done", streamed: "", answer: value }} />);
    }

    function expectSection(name: RegExp, visible: string) {
      const tabs = within(screen.getByRole("tablist", { name: "Answer sections" }));
      const active = tabs.getByRole("tab", { selected: true });
      expect(active).toHaveAccessibleName(name);
      expect(screen.getByTestId(visible)).toBeVisible();
      for (const id of ["how-why", "how-custody", "how-sources"]) {
        const other = screen.queryByTestId(id);
        if (id !== visible && other) expect(other).not.toBeVisible();
      }
      return active;
    }

    it("activates only the focused section with arrow keys, Home and End, and returns to Sources after Back", async () => {
      const user = userEvent.setup();
      renderDesktopAnswer({
        ...answer,
        extras: { also_found_more: 0, ...answer.extras, why: ["The counts use the latest available records."] },
      });
      await openHow(user);
      const tabs = await screen.findByRole("tablist", { name: "Answer sections" });
      expect(within(tabs).getAllByRole("tab")).toHaveLength(3);
      expectSection(/^Why/, "how-why").focus();
      await user.keyboard("{ArrowRight}");
      expect(expectSection(/^Chain of custody/, "how-custody")).toHaveFocus();
      await user.keyboard("{Alt>}{ArrowLeft}{/Alt}{Control>}{Home}{/Control}");
      expect(expectSection(/^Chain of custody/, "how-custody")).toHaveFocus();
      await user.keyboard("{ArrowLeft}");
      expect(expectSection(/^Why/, "how-why")).toHaveFocus();
      await user.keyboard("{End}");
      expect(expectSection(/^Sources/, "how-sources")).toHaveFocus();
      await user.keyboard("{Home}");
      expect(expectSection(/^Why/, "how-why")).toHaveFocus();
      await user.click(within(tabs).getByRole("tab", { name: /^Sources/ }));
      await user.click(screen.getByTestId("how-source"));
      expect(await screen.findByTestId("answer-source-view")).toHaveTextContent("Lot on hold");
      await user.click(screen.getByRole("button", { name: "Back" }));
      expectSection(/^Sources/, "how-sources");
    });

    it("numbers source references by displayed custody order even when reads share wording", async () => {
      const user = userEvent.setup();
      const sources = [
        { ...answer.evidence![0], read_in: [0, 2] },
        { ...answer.evidence![0], system: "Portal" as const, handle: "api://demo/transfer", title: "Inventory transfer", read_in: [1] },
      ];
      const [first, second] = answer.cited!;
      const value = { ...answer, evidence: sources, cited: [first, second, first] };
      render(<AskReader onReturn={vi.fn()}><AnswerContextPanel openKey="how" ctx={{
        answer: value, sources, ...stepsOf(value), view: { k: "how" },
      }} /></AskReader>);
      const chains = await screen.findAllByTestId("how-custody-steps");
      expect(chains).toHaveLength(2);
      expect(chains[1].querySelector("li")).toHaveTextContent(/^3/);
      await user.click(screen.getByRole("tab", { name: /^Sources/ }));
      await user.click(screen.getAllByTestId("how-source")[1]);
      expect(screen.getByTestId("answer-source-custody")).toHaveTextContent("step 3");
      expect(screen.getByTestId("answer-source-view")).toHaveTextContent("Quarantine");
      await user.click(screen.getByTestId("answer-context-back"));
      await user.click(screen.getAllByTestId("how-source")[0]);
      expect(screen.getByTestId("answer-source-custody")).toHaveTextContent("steps 1 and 2");
    });

    it("distinguishes matching titles with one shared readable field before filtering", async () => {
      const user = userEvent.setup();
      const sources = ["A-710", "A-711", "A-712"].map((value, i) => ({
        system: "Portal" as const, handle: "record://example/" + i, kind: "Transfer",
        title: i === 2 ? "Dispatch note" : "Transfer note",
        facts: [
          { column: "weight", label: "Weight", value: String(i + 1), figure: true },
          { column: "batch", label: "Batch", value, figure: false },
        ],
      }));
      render(<AskReader onReturn={vi.fn()}><AnswerContextPanel openKey="list" ctx={{
        answer, sources, steps: [], stepOf: new Map(), view: { k: "how", section: "sources" },
      }} /></AskReader>);
      const rows = await screen.findAllByTestId("how-source");
      expect(rows[0]).toHaveTextContent("Transfer note · Batch A-710");
      expect(rows[1]).toHaveTextContent("Transfer note · Batch A-711");
      expect(rows[2]).not.toHaveTextContent("A-712");
      expect(rows[0]).not.toHaveTextContent("Weight");
      await user.type(screen.getByRole("searchbox"), "A-711");
      const row = screen.getByTestId("how-source");
      expect(row).toHaveAttribute("data-n", "2");
      expect(row).not.toHaveTextContent("Match in source details");
      await user.click(row);
      expect(screen.getByTestId("answer-source-fields")).toHaveTextContent("A-711");
      await user.click(screen.getByTestId("answer-context-back"));
      expect(screen.getByTestId("how-source")).toHaveTextContent("Batch A-711");
    });

    it("leaves duplicate titles unchanged for ambiguous, hidden or missing facts and calculations", async () => {
      const sources = ["A", "B"].flatMap((id, i) => {
        const value = id + "-710";
        const field = { column: "batch", label: "Batch", value, figure: false };
        const base = { system: "Portal" as const, handle: "record://example/" + id, kind: "Transfer", excerpt: "Preview" + id };
        return [
          { ...base, title: "Packing list", facts: [
            { ...field, column: "record_id" }, { ...field, column: "snippet" },
            { ...field, column: "ref", label: "Ref", value: base.handle },
            { ...field, column: "notes", label: "Notes", value: base.excerpt },
            { ...field, column: "units", label: "Units", value: "10" },
          ] },
          { ...base, title: "Transfer note", facts: i ? [] : [field] },
          { ...base, title: "Stock check", facts: [field, { ...field, value: id + "-800" }] },
          { ...base, title: "Totals", handle: "sql://" + id, facts: [field] },
        ];
      });
      render(<AskReader onReturn={vi.fn()}><AnswerContextPanel openKey="list" ctx={{
        answer, sources, steps: [], stepOf: new Map(), view: { k: "how", section: "sources" },
      }} /></AskReader>);
      const rows = await screen.findAllByTestId("how-source");
      expect(rows).toHaveLength(sources.length);
      rows.forEach((row) => expect(row).not.toHaveTextContent(/ · |record:\/\/|Preview|710|800|Units/));
    });

    it("filters displayed source labels without renumbering and restores the list after Back", async () => {
      const user = userEvent.setup();
      const onReturn = vi.fn();
      const first = { ...answer.evidence![0], when: null };
      const second = { ...first, handle: "api://demo/unique-hidden-key", title: "Inventory transfer",
        system: "Portal" as const, kind: "Lot", external_label: "Open in Portal",
        backs: [{ text: "Delayed delivery", figures: [] }] };
      render(<AskReader onReturn={onReturn}><AnswerContextPanel openKey="how" ctx={{
        answer, sources: [first, second], steps: ["Read the documents."], stepOf: new Map(), view: { k: "how" },
      }} /></AskReader>);
      await user.click(await screen.findByRole("tab", { name: /^Sources/ }));
      const input = screen.getByRole("searchbox", { name: "Search sources" });
      for (const term of ["2", "pOrTaL", "delayed DELIVERY", "InVenTory"]) {
        await user.clear(input);
        await user.type(input, term);
        expect(screen.getByTestId("how-source")).toHaveAttribute("data-n", "2");
        expect(!!screen.queryByText("Match in source details")).toBe(term === "delayed DELIVERY");
      }
      const panel = screen.getByRole("tabpanel");
      panel.scrollTop = 48;
      await user.click(screen.getByTestId("how-source"));
      expect(screen.getByTestId("answer-source-view")).toHaveTextContent("Inventory transfer");
      await user.click(screen.getByTestId("answer-context-back"));
      expect(screen.getByRole("tabpanel").scrollTop).toBe(48);
      expect(input).toHaveValue("InVenTory");
      expect(screen.getByTestId("how-source")).toHaveFocus();
      await user.keyboard("{Escape}");
      expect(onReturn).not.toHaveBeenCalled();
      expect(input).toHaveFocus();
      expect(screen.getAllByTestId("how-source")).toHaveLength(2);
      await user.type(input, "unique-hidden-key");
      expect(screen.getByText("No matching sources.")).toBeVisible();
      await user.click(screen.getByRole("button", { name: "Clear source search" }));
      expect(input).toHaveValue("");
      await user.keyboard("{Escape}");
      expect(onReturn).toHaveBeenCalledOnce();
    });

    it.each([
      ["Teams", "teams-chat://c1/m1", "Open the message"],
      ["Email", "graph-mail://box/m1", "Open the email"],
    ] as const)("names the desktop %s link and keeps its captured source URL", async (system, handle, label) => {
      const source = {
        handle, system, kind: "Message", title: "Delivery update", opened: true, read_in: [],
        open_url: "/source?handle=" + encodeURIComponent(handle),
      };
      render(<AskReader onReturn={vi.fn()}><AnswerContextPanel openKey="message" ctx={{
        answer, sources: [source], steps: [], stepOf: new Map(), view: { k: "source", n: 1 },
      }} /></AskReader>);
      const link = await screen.findByTestId("answer-source-open");
      expect(link).toHaveAccessibleName(label);
      expect(link).toHaveAttribute("href", source.open_url);
    });

    it("opens a saved row labeled File as a record and keeps its excerpt on demand", async () => {
      const user = userEvent.setup();
      const source = {
        handle: "record://records/item-48", kind: "Order", system: "File" as const,
        title: "Order 48 · Example", opened: true, read_in: [], excerpt: "item_no=AX-831",
        facts: [{ column: "sku", label: "Product code", value: "AX-831", figure: false }],
      };
      render(<AskReader onReturn={vi.fn()}><AnswerContextPanel openKey="row" ctx={{
        answer, sources: [source], steps: [], stepOf: new Map(), view: { k: "source", n: 1 },
      }} /></AskReader>);
      const view = within(await screen.findByTestId("answer-source-view"));
      expect(view.getByTestId("answer-source-custody")).toHaveTextContent(/^Record ·/);
      expect(view.getByTestId("answer-source-fields")).toHaveTextContent("Product codeAX-831");
      expect(view.queryByText("Open the file")).toBeNull();
      const toggle = view.getByText("Original record text");
      expect(toggle.closest("details")).not.toHaveAttribute("open");
      await user.click(toggle);
      expect(toggle.closest("details")).toHaveAttribute("open");
    });

    it("shows what a calculation read without flattening fields or changing citation targets", async () => {
      const user = userEvent.setup();
      const handle = "sql://" + "bc".repeat(10);
      const read = { about: "stock", described: "Stock by product", result: handle, as_of: null,
        columns: ["product"], rows: [["Soap"]], records: 7,
        work: { views: ["stock"], filters: [], more_filters: 0, said: [] } };
      const source = { handle, kind: "Calculation", system: "Query" as const, title: "Business records", opened: true,
        read_in: [0], open_url: "/source?handle=stock", no_link: "This was calculated.",
        facts: [{ column: "sku", label: "Product code", value: "AX-831", figure: false }] };
      const record = { ...source, kind: "Order", system: "Sage" as const, title: "Order 48 · Example",
        handle: "record://orders/48", read_in: [], open_url: "/source?handle=orders-48",
        no_link: "No external page for this record." };
      render(<AskReader onReturn={vi.fn()}><AnswerContextPanel openKey="how" ctx={{
        answer: { ...answer, cited: [read] }, sources: [source, record, { ...source, handle: "sql://different" }],
        steps: [], stepOf: new Map(), view: { k: "how" },
      }} /></AskReader>);
      await user.click(await screen.findByRole("tab", { name: /^Sources/ }));
      const [calculation, order, unmatched] = screen.getAllByTestId("how-source");
      expect(calculation).toHaveTextContent("Stock by product");
      expect(calculation).toHaveTextContent("1 of 7 rows");
      expect(unmatched).toHaveTextContent("Business records");
      expect(unmatched).not.toHaveTextContent("Stock by product");
      expect(screen.getByTestId("how-sources")).not.toHaveTextContent("AX-831");
      await user.click(order);
      expect(screen.getByTestId("answer-source-fields")).toHaveTextContent("AX-831");
      expect(screen.getAllByTestId("answer-source-custody")).toHaveLength(1);
      const note = screen.getByTestId("answer-source-no-link");
      expect(note.closest("details")).not.toHaveAttribute("open");
      await user.click(screen.getByText("About this record"));
      expect(note).toBeVisible();
      await user.click(screen.getByTestId("answer-context-back"));
      await user.click(calculation);
      expect(screen.getByRole("cell")).toHaveTextContent("Soap");
      expect(screen.getByTestId("answer-source-no-link")).not.toBeVisible();
      await user.click(screen.getByText("About this result"));
      expect(screen.getByTestId("answer-source-no-link")).toBeVisible();
      await user.click(screen.getByRole("button", { name: "View calculation details" }));
      expect(screen.getByTestId("answer-read-view")).toHaveTextContent("Soap");
    });

    it("searches the date as rendered and keeps the compact sheet unfiltered", async () => {
      const user = userEvent.setup();
      const panel = <AnswerContextPanel openKey="how" ctx={{
        answer, sources: [answer.evidence![0], { ...answer.evidence![0], handle: "graph-mail://demo/other", when: null }],
        steps: [], stepOf: new Map(), view: { k: "how" },
      }} />;
      const { rerender } = render(<AskReader onReturn={vi.fn()}>{panel}</AskReader>);
      await user.click(await screen.findByRole("tab", { name: /^Sources/ }));
      const input = await screen.findByRole("searchbox", { name: "Search sources" });
      const byline = screen.getAllByTestId("how-source")[0].querySelector(".ans-label")!.textContent!;
      const date = byline.split(" · ")[1];
      expect(date).toBeTruthy();
      await user.type(input, date);
      expect(screen.getByTestId("how-source")).toHaveAttribute("data-n", "1");
      rerender(panel);
      expect(screen.queryByRole("searchbox")).toBeNull();
      expect(screen.getAllByTestId("how-source")).toHaveLength(2);
    });

    it("keeps focus inside the reader for Escape after returning from rows to a directly opened source", async () => {
      const user = userEvent.setup();
      render(<AskReader onReturn={vi.fn()}><AnswerContextPanel openKey="source" ctx={{
        answer, sources: [{ ...answer.evidence![0], read_in: [0] }],
        steps: [], stepOf: new Map(), view: { k: "source", n: 1 },
      }} /></AskReader>);
      await user.click(await screen.findByRole("button", { name: "View 1 of 6 rows" }));
      expect(screen.getByTestId("answer-read-view")).toBeVisible();
      await user.click(screen.getByTestId("answer-context-back"));
      expect(screen.getByTestId("answer-source-view")).toBeVisible();
      expect(screen.getByRole("button", { name: "Back to answer" })).toHaveFocus();
    });

    it("returns to the answer before requesting email preparation for review", async () => {
      const user = userEvent.setup();
      const onReturn = vi.fn();
      const onReviewEmail = vi.fn();
      render(<AskReader onReturn={onReturn}><AnswerContextPanel openKey="email" ctx={{
        answer: { ...answer, email_drafts: [{ to: [], cc: [], subject: "Lot status", body: "Please check the hold." }] },
        sources: [], steps: [], stepOf: new Map(), view: { k: "email", i: 0 }, onReviewEmail,
      }} /></AskReader>);
      await user.click(screen.getByTestId("answer-email-review"));
      expect(onReturn).toHaveBeenCalledTimes(1);
      expect(onReviewEmail).toHaveBeenCalledTimes(1);
      expect(onReviewEmail).toHaveBeenCalledWith(0);
      expect(onReturn.mock.invocationCallOrder[0]).toBeLessThan(onReviewEmail.mock.invocationCallOrder[0]);
    });

    it("keeps each visit to the evidence panel on its own tab and reports partial rows", async () => {
      const user = userEvent.setup();
      const ctx = {
        answer, sources: answer.evidence!, steps: [], stepOf: new Map<number, number>(), view: { k: "how" as const },
      };
      const { rerender } = render(<AnswerContextPanel openKey="one" ctx={ctx} />);
      await user.click(await screen.findByRole("tab", { name: /^Sources/ }));
      await user.click(screen.getByTestId("how-source"));
      rerender(<AnswerContextPanel openKey="two" ctx={ctx} />);
      expectSection(/^Chain of custody/, "how-custody");
      await user.click(screen.getByText("Other steps"));
      expect(screen.getByRole("button", { name: "View 1 of 6 rows" })).toBeVisible();
      await user.click(screen.getByTestId("answer-context-back"));
      await user.click(screen.getByTestId("answer-context-back"));
      expectSection(/^Sources/, "how-sources");
    });

    it("starts with Chain of custody when there is no Why section", async () => {
      const user = userEvent.setup();
      renderDesktopAnswer(answer);
      await openHow(user);
      const tabs = await screen.findByRole("tablist", { name: "Answer sections" });
      expect(within(tabs).queryByRole("tab", { name: /^Why/ })).toBeNull();
      expectSection(/^Chain of custody/, "how-custody");
    });
  });

  it("a source number opens that source in the panel: the record's fields, where it was read, its trail and its links", async () => {
    const user = userEvent.setup();
    const withSources: Answer = {
      ...answer,
      extras: { also_found_more: 0, ...answer.extras, why: ["The counts use the latest available records."] },
      evidence: [
        { handle: "graph-mail://mbx-1/m1@v1", system: "Email", kind: "Email", title: "Lot on hold", when: "2026-12-04T10:00:00Z",
          opened: true, open_url: "/source?handle=x", external_url: null, no_link: "Copy from luis@petrasoap.com's Outlook, captured 4 Dec 2026; not in your mailbox. It opens here as captured.", backs: [], read_in: [] },
        { handle: "api://public.receipt_raw_material/12", system: "Portal", kind: "Lot", title: "Lot R-0433", opened: false,
          open_url: "/source?handle=lot-12", external_url: "https://www.plxcustomer.io/mrp/lots/12", external_label: "Open in Portal",
          facts: [{ column: "on_hand", value: "-640.6", label: "", figure: true }],
          backs: [{ text: "R-0433 SLES stock is −640.6 kg.", figures: ["R-0433", "-640.6"], sentence: "R-0433 SLES stock is **−640.6 kg**." }], read_in: [1] },
      ],
    };
    getSource.mockResolvedValueOnce({ custody: ["Created in Portal on 30 Nov 2026", "Copied into Workbench on 30 Nov 2026, 1:33 PM ET; unchanged since"], text: null });
    render(<AnswerCard turn={{ id: "t-src", question: "q", phase: "done", streamed: "", answer: withSources }} />);
    // the backed sentence carries its source's number; the source that backs something is first
    const mark = screen.getByTestId("cite-mark");
    expect(mark).toHaveTextContent("1");
    expect(mark).toHaveAccessibleName("Source 1");
    expect(mark).toHaveAttribute("title", "Open source 1");
    expect(screen.getByTestId("answer-how-open")).toHaveAccessibleName("How I got this · 2 sources");
    expect(screen.getByTestId("answer-how-open")).toHaveAttribute("title", "How I got this");
    expect(screen.getByTestId("answer-copy-md")).toHaveAccessibleName("Copy");
    expect(screen.getByTestId("answer-more-actions")).toHaveAccessibleName("More");
    expect(screen.queryByTestId("email-draft-btn")).toBeNull();
    expect(screen.queryByTestId("answer-share-btn")).toBeNull();
    await user.click(mark);
    const view = await screen.findByTestId("answer-source-view");
    expect(view).toHaveTextContent("Lot R-0433");
    expect(screen.getByTestId("answer-source-fields")).toHaveTextContent("On hand-640.6");
    expect(view.querySelector('[data-testid="answer-source-custody"]')).toHaveTextContent(/^Portal · Lots · step 1 · read 5 Dec/);
    expect([...view.querySelectorAll("a")].map((a) => [a.textContent, a.getAttribute("href")])).toEqual([
      ["Open the record", "/source?handle=lot-12"], ["Open in Portal", "https://www.plxcustomer.io/mrp/lots/12"]]);
    await waitFor(() => expect(screen.getByTestId("answer-source-trail")).toHaveTextContent("Copied into Workbench"));
    expect(getSource.mock.calls.at(-1)![0]).toBe("api://public.receipt_raw_material/12");
    // the panel's How I got this lists every source, each opening its own view
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByTestId("answer-context")).toBeNull());
    await openHow(user);
    const listed = await screen.findAllByTestId("how-source");
    const index = screen.getByRole("navigation", { name: "Answer sections" });
    const shortcuts = index.querySelectorAll("a");
    expect([...shortcuts].map((link) => link.textContent)).toEqual(["Why1", expect.stringMatching(/^Chain of custody\d+$/), "Sources2"]);
    const trail = screen.getByTestId("how-custody").querySelector("h3")!;
    expect(trail).toHaveTextContent("Chain of custody");
    trail.scrollIntoView = vi.fn();
    shortcuts[1].focus();
    await user.keyboard("{Enter}");
    expect(trail).toHaveFocus();
    expect(trail.scrollIntoView).toHaveBeenCalledWith({ block: "start" });
    const heading = screen.getByTestId("how-sources").querySelector("h3")!;
    heading.scrollIntoView = vi.fn();
    const url = location.href;
    shortcuts[2].focus();
    await user.keyboard("{Enter}");
    expect(heading).toHaveFocus();
    expect(heading.scrollIntoView).toHaveBeenCalledWith({ block: "start" });
    expect(location.href).toBe(url);
    expect(screen.queryByTestId("answer-context-back")).toBeNull();
    expect(listed.map((e) => e.getAttribute("data-n"))).toEqual(["1", "2"]);
    expect(listed[1]).toHaveTextContent("Read while answering; nothing in the answer is taken from it.");
    await user.click(listed[1]);
    // a message from another person's mailbox: whose it was, never a dead link into Outlook
    expect(await screen.findByTestId("answer-source-custody")).toHaveTextContent(/^Luis's Outlook · captured 4 Dec · not in your mailbox$/);
    expect(screen.queryByTestId("answer-source-system")).toBeNull();
    // Back returns to How I got this
    await user.click(screen.getByTestId("answer-context-back"));
    expect(screen.getByTestId("answer-how")).toBeInTheDocument();
  });

  it("says in plain text why a source has no link, and counts the machine files read that aren't listed (12-05 review)", async () => {
    const user = userEvent.setup();
    const sage = "Sage 300 has no web page to link to; this is the Sage record as read, opened here.";
    const teams = "You are not in this Teams chat, so Teams cannot open it for you; it opens here as captured.";
    const withReasons: Answer = {
      ...answer,
      evidence: [
        { handle: "api://sage.oe_invoice_header/7", system: "Sage", kind: "Invoice", title: "Invoice IN1007", opened: true,
          open_url: "/source?handle=in-7", external_url: null, no_link: sage, backs: [], read_in: [] },
        { handle: "teams-chat://c1/m1", system: "Teams", kind: "Teams message", title: "Pickup on Friday", opened: true,
          open_url: "/source?handle=t-1", external_url: null, no_link: teams, backs: [], read_in: [] },
      ],
      sources_left_out: { count: 2, kinds: ["cache", "log"] },
    };
    render(<AnswerCard turn={{ id: "t-why", question: "q", phase: "done", streamed: "", answer: withReasons }} />);
    await openHow(user);
    expect(screen.getByTestId("answer-sources-left-out").textContent).toBe("2 machine files were read and aren't listed (cache and log files)");
    await user.click(screen.getAllByTestId("how-source")[0]);
    expect((await screen.findByTestId("answer-source-no-link")).textContent).toBe(sage);
    await user.click(screen.getByTestId("answer-context-back"));
    await user.click(screen.getAllByTestId("how-source")[1]);
    expect((await screen.findByTestId("answer-source-no-link")).textContent).toBe(teams);
  });

  it("says the machine files even when they were all it read, one in the singular", async () => {
    const user = userEvent.setup();
    render(<AnswerCard turn={{ id: "t-machine", question: "q", phase: "done", streamed: "", answer: { ...answer, evidence: [], sources_left_out: { count: 1, kinds: ["database"] } } }} />);
    await openHow(user);
    expect(screen.getByTestId("answer-sources-left-out").textContent).toBe("1 machine file was read and isn't listed (database file)");
  });

  it("lists one source per email thread and one per set of records read the same, every one of them", async () => {
    const user = userEvent.setup();
    const mail = (n: number, title: string) => ({ handle: `graph-mail://mbx/m${n}`, system: "Email" as const, kind: "Email", title, opened: true,
      open_url: `/source?handle=m${n}`, thread: "conv-1", backs: [{ text: "Ross emailed PO#5482 on 24 Sep.", figures: ["PO#5482"] }], read_in: [] });
    const lot = (n: number) => ({ handle: `api://public.receipt_raw_material/${n}`, system: "Portal" as const, kind: "Lot", title: "Lot R-0433",
      opened: false, open_url: `/source?handle=lot-${n}`, external_url: `https://www.plxcustomer.io/mrp/lots/${n}`, external_label: "Open in Portal",
      backs: [{ text: "R-0433 SLES · −640.6 kg", figures: ["R-0433", "-640.6"] }], read_in: [1] });
    const records = Array.from({ length: 12 }, (_, i) => ({ handle: `api://public.lot/${i}`, system: "Portal" as const, kind: "Lot", title: `Lot L-${1000 + i}`, opened: false, backs: [], read_in: [] }));
    const many: Answer = {
      ...answer,
      check: { status: "repaired", claims: 1, seconds: 2, why: null, disagrees: [] },
      evidence: [lot(1), lot(2), lot(3), mail(1, "PO#5482"), mail(2, "Re: PO#5482"), ...records],
    };
    render(<AnswerCard turn={{ id: "t-many", question: "q", phase: "done", streamed: "", answer: many }} />);
    await openHow(user);
    const shown = screen.getAllByTestId("how-source");
    // every source listed (no first-10 cut), the 3 receipts of one lot once, the thread once
    expect(shown).toHaveLength(14);
    expect(shown.filter((e) => /PO#5482/.test(e.textContent ?? ""))).toHaveLength(1);
    expect(screen.getByTestId("answer-how")).not.toHaveTextContent(/in any record read|Verified|reconciled/);
    await user.click(shown[0]);
    // the receipts read alike: each still opens from the lot's view
    const view = await screen.findByTestId("answer-source-view");
    expect([...view.querySelectorAll("a")].map((a) => a.getAttribute("href"))).toEqual([
      "/source?handle=lot-2", "/source?handle=lot-3", "/source?handle=lot-1", "https://www.plxcustomer.io/mrp/lots/1"]);
  });

  it("why: the source's own facts with their column labels, figures first, about 90 characters; a later source says what it adds", () => {
    const lot = { handle: "api://lot/1", system: "Portal" as const, kind: "Lot", title: "Lot R-0433", opened: false,
      facts: [
        { column: "on_hand", value: "-640.6 kg", figure: true, label: "" },
        { column: "released_unexpired_lots", value: "18", figure: true, label: "" },
        { column: "qc_status", value: "Quarantine", figure: false, label: "" },
        { column: "received_date", value: "30 Nov", figure: false, label: "" },
        { column: "order_list", value: "OR1000154065-66, OR1000154145, OR1000154168/69, OR1000154221-26", figure: false, label: "" },
      ] };
    const batch = { ...lot, handle: "api://batch/1", title: "Production batch BC-26327B",
      facts: [{ column: "on_hand", value: "-640.6 kg", figure: true, label: "" }, { column: "percentage", value: "29", figure: true, label: "" }] };
    const copy = { ...lot, handle: "api://product/1", title: "Product R-0433", facts: [{ column: "on_hand", value: "-640.6 kg", figure: true, label: "" }] };
    const grouped = { ...lot, handle: "sql://aa", title: "Computed from lots", facts: [
      { column: "n", value: "46", figure: true, label: "Quarantine" }, { column: "n", value: "16", figure: true, label: "Rejected" }] };
    const [a, b, c, d] = whyLines([lot, batch, copy, grouped]);
    expect(a).toBe("On hand \u2212640.6 kg · Released unexpired lots 18 · QC status Quarantine");
    expect(a.length).toBeLessThanOrEqual(95);
    expect(b).toBe("Percentage 29");
    expect(c).toBe("Holds the same figures as source 1.");
    expect(d).toBe("Quarantine 46 · Rejected 16");
  });

  it("why: a figure the line already says in a phrase is not said again as a bare column", () => {
    const base = { system: "Portal" as const, kind: "Lot", opened: false };
    const phrase = { column: "batches", value: "18", figure: true, label: "", phrase: "18 active batches at 29–33% of the formula" };
    const [a, b, c] = whyLines([
      { ...base, handle: "api://lot/1", title: "Lot R-0433", facts: [phrase, { column: "percentage", value: "29", figure: true, label: "" }] },
      // a number that only contains the figure's digits (290, 2.29) is a different figure
      { ...base, handle: "api://lot/2", title: "Lot R-1", facts: [{ ...phrase, phrase: "290 kg at 2.29 each" }, { column: "share", value: "29", figure: true, label: "" }] },
      { ...base, handle: "api://lot/3", title: "Lot R-2", facts: [{ ...phrase, phrase: "18 active batches at 29–33% of the formula" }, { column: "percentage", value: "31", figure: true, label: "" }] },
    ]);
    expect(a).toBe("18 active batches at 29–33% of the formula");
    expect(b).toBe("290 kg at 2.29 each · Share 29");
    // the phrase source 1 already showed is left out; its other figure is said
    expect(c).toBe("Percentage 31");
  });

  it("a statement whose parts narrow different reads says each with its table", () => {
    const steps = calculationSteps({ cited: [{ about: "x", columns: [], rows: [], as_of: null, records: 19, query: "WITH ...",
      work: { views: ["lots", "batches", "products"], filters: [], more_filters: 0,
        said: ["qc status is Quarantine or Rejected", "qc status is Released", "no realized date is recorded"],
        parts: ["lots where qc status is Quarantine or Rejected", "lots where qc status is Released", "batches where no realized date is recorded"] } }] } as unknown as Answer);
    expect(steps).toEqual(["Looked across lots, batches and products: lots where qc status is Quarantine or Rejected; lots where qc status is Released; batches where no realized date is recorded (19 found)."]);
  });

  it("only figures worked out from two values read: said once under a tick, never Needs review", async () => {
    const user = userEvent.setup();
    render(<AnswerCard turn={{ id: "t-w", question: "q", phase: "done", streamed: "", answer: { ...answer, untraced: ["91"],
      inspect: { status: "partial", plain: "Checked: 19 figures match the rows read; 1 figure worked out from other figures of the answer.", detail: [], seconds: 0, worked_out: ["91 = 150 \u2212 59"], not_found: [] } } }} />);
    await openHow(user);
    expect(screen.getByTestId("answer-how")).not.toHaveTextContent(/Needs review|not traced|in any record read/);
    expect(screen.queryByTestId("simple-untraced")).toBeNull();
  });
});

describe("coverage of what was asked (the answer's own ledger, server ask_ledger)", () => {
  const base: Answer = {
    ...simple,
    not_found: [],
    cited: [],
    inspect: { status: "not_checked", plain: "Not checked: the answer was not checked.", detail: [], seconds: 0, worked_out: [], not_found: [] },
  };

  it("lists each fact found but not stated, and the form not kept, in How I got this", async () => {
    const answer: Answer = {
      ...base,
      inspect: {
        ...base.inspect!,
        coverage: "Coverage: 1 of 3 facts found for the 2 parts asked is not stated.",
        not_stated: ["Found but not stated: 701,688.25 (part 2: the USD total).", "Asked for “short” (at most 50 words): the answer is 120 words."],
      },
    };
    render(<AnswerCard turn={{ id: "t-cov", question: "q", phase: "done", streamed: "", answer }} />);
    await openHow();
    const items = [...screen.getByTestId("how-assumptions").querySelectorAll("li")].map((li) => li.textContent);
    expect(items).toEqual(["Coverage: 1 of 3 facts found for the 2 parts asked is not stated.", "Found but not stated: 701,688.25 (part 2: the USD total).", "Asked for “short” (at most 50 words): the answer is 120 words."]);
  });

  it("says coverage was not recorded, never silently", async () => {
    const answer: Answer = {
      ...base,
      inspect: { ...base.inspect!, coverage: "Coverage not recorded: the answer listed no parts of the question to check.", not_stated: [] },
    };
    render(<AnswerCard turn={{ id: "t-cov2", question: "q", phase: "done", streamed: "", answer }} />);
    await openHow();
    expect(screen.getByTestId("how-assumptions")).toHaveTextContent("Coverage not recorded");
  });

  it("shows Options under the answer, and Why and Also found in How I got this, in order", async () => {
    const answer: Answer = {
      ...base,
      extras: {
        why: ["Two suppliers hold 80% of the open balance."],
        options: [{ option: "Pay North Co first.", tradeoff: "It clears the larger balance and delays South Ltd.", figures: ["12,400.00 CAD"] }],
        also_found: ["South Ltd has 3 invoices past due.", "No credit note is on record."],
        also_found_more: 2,
        assumptions: ["Open means unpaid at today's date."],
      },
    };
    render(<AnswerCard turn={{ id: "t-ex", question: "q", phase: "done", streamed: "", answer }} />);
    const option = screen.getByTestId("extras-option");
    expect(option).toHaveTextContent("Pay North Co first.");
    expect(option).toHaveTextContent("delays South Ltd.");
    expect(option).toHaveTextContent("12,400.00 CAD");
    expect(screen.queryByTestId("extras-why")).toBeNull();
    await openHow();
    const why = screen.getByTestId("how-why");
    expect(why).toHaveTextContent("Two suppliers hold 80% of the open balance.");
    const edge = screen.getByTestId("how-assumptions");
    expect([...edge.querySelectorAll("li")].map((li) => li.textContent)).toEqual([
      "Open means unpaid at today's date.", "South Ltd has 3 invoices past due.", "No credit note is on record."]);
    expect(why.compareDocumentPosition(edge) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("shows nothing when the answer has no extras", () => {
    render(<AnswerCard turn={{ id: "t-ex2", question: "q", phase: "done", streamed: "", answer: { ...base, extras: { why: [], options: [], also_found: [], also_found_more: 0 } } }} />);
    expect(screen.queryByTestId("answer-extras")).toBeNull();
  });
});

describe("Ask QoL 2 (owner 12-09)", () => {
  const drafted: Answer = {
    ...simple,
    direct_answer: "Two POs are late. I drafted a chase email.",
    email_drafts: [
      { to: ["dana@north.example", "orders@north.example"], cc: ["buyer@plx.example"], subject: "PO7781: ship date", body: "Hi Dana,\n\nCan you confirm?" },
    ],
  };

  it("keeps words shown as the answer on screen, marked as a draft, while the work reads again", async () => {
    let turn: Turn = { id: "t-d", question: "q", phase: "thinking", streamed: "" };
    turn = applyEvent(turn, { event: "token", data: { text: "Croda bought 412,000.00 CAD this year.", whole: true } });
    turn = applyEvent(turn, { event: "status", data: { step: "reading", message: "Querying customer invoices", elapsed_ms: 1 } });
    expect(turn.phase).toBe("thinking");
    const { rerender } = render(<AnswerCard turn={turn} />);
    await waitFor(() => expect(screen.getByTestId("answer-draft")).toHaveTextContent("Croda bought 412,000.00 CAD this year."));
    expect(screen.getByTestId("answer-draft-note")).toHaveTextContent("this draft may change");
    // said once: not also moved into the steps
    expect(screen.getByTestId("progress")).not.toHaveTextContent("Croda bought");
    turn = applyEvent(turn, { event: "token", data: { text: "Croda bought 415,300.00 CAD this year, up 4%.", whole: true } });
    rerender(<AnswerCard turn={turn} />);
    await waitFor(() => expect(screen.getByTestId("simple-answer")).toHaveTextContent("Croda bought 415,300.00 CAD this year, up 4%."));
    expect(screen.queryByTestId("answer-draft")).toBeNull();
    expect(screen.queryByTestId("answer-draft-note")).toBeNull();
  });

  it("Draft email opens the email the answer drafted: its subject, every recipient and its body", async () => {
    const user = userEvent.setup();
    prepareEmailDraft.mockReset();
    prepareEmailDraft.mockReturnValue(new Promise(() => undefined));
    render(<AnswerCard turn={{ id: "t-e1", question: "Late POs and a chase email", phase: "done", streamed: "", answer: drafted }} />);
    await user.click(screen.getByTestId("answer-more-actions"));
    await user.click(screen.getByTestId("email-draft-btn"));
    expect(prepareEmailDraft).toHaveBeenCalledTimes(1);
    expect(prepareEmailDraft.mock.calls[0][0]).toMatchObject({
      title: "PO7781: ship date", to: "dana@north.example", also_to: ["orders@north.example"],
      cc: ["buyer@plx.example"], body: "Hi Dana,\n\nCan you confirm?",
    });
  });

  it("with two drafted emails, Draft email asks which, and one with no address proposes no recipient", async () => {
    const user = userEvent.setup();
    prepareEmailDraft.mockReset();
    prepareEmailDraft.mockReturnValue(new Promise(() => undefined));
    const two: Answer = { ...drafted, email_drafts: [...drafted.email_drafts!, { to: [], cc: [], subject: "Internal note", body: "Two are late." }] };
    render(<AnswerCard turn={{ id: "t-e2", question: "q", phase: "done", streamed: "", answer: two }} />);
    await user.click(screen.getByTestId("answer-more-actions"));
    await user.click(screen.getByTestId("email-draft-btn"));
    expect(prepareEmailDraft).not.toHaveBeenCalled();
    const items = screen.getAllByRole("menuitem").filter((m) => m.closest('[data-testid="email-draft-menu"]'));
    expect(items.map((m) => m.textContent)).toEqual(["PO7781: ship date (to dana@north.example)", "Internal note"]);
    await user.click(items[1]);
    expect(prepareEmailDraft.mock.calls[0][0]).toMatchObject({ title: "Internal note", to: null, also_to: [], cc: [], body: "Two are late." });
  });

  it("with no drafted email, Draft email still carries the answer itself", async () => {
    const user = userEvent.setup();
    prepareEmailDraft.mockReset();
    prepareEmailDraft.mockReturnValue(new Promise(() => undefined));
    render(<AnswerCard turn={{ id: "t-e3", question: "What do we owe?", phase: "done", streamed: "", answer: simple }} />);
    await user.click(screen.getByTestId("answer-more-actions"));
    await user.click(screen.getByTestId("email-draft-btn"));
    expect(prepareEmailDraft.mock.calls[0][0]).toMatchObject({ title: "What do we owe our top suppliers?" });
    expect(prepareEmailDraft.mock.calls[0][0].summary).toContain("Two suppliers hold most of it");
  });

  it("Pin to Home pins a cited table by its stored result and the answer's words, never a statement", async () => {
    const user = userEvent.setup();
    saveInsight.mockReset();
    saveInsight.mockResolvedValue({ id: "ins-1", title: "t" });
    const pinned: Answer = {
      ...simple,
      cited: [{ about: "Supplier balances owed", described: "What each supplier is owed, from open invoices", columns: ["supplier", "owed"],
        rows: [["North Co", "12400.00"]], records: 1, as_of: "2026-11-17", result: "sql://0123456789abcdef0123", query: null }],
    };
    render(<AnswerCard turn={{ id: "t-p", question: "q", phase: "done", streamed: "", answer: pinned }} />);
    await user.click(screen.getByTestId("answer-more-actions"));
    await user.click(screen.getByTestId("answer-pin-home"));
    await waitFor(() => expect(saveInsight).toHaveBeenCalledTimes(1));
    const body = saveInsight.mock.calls[0][0];
    expect(body).toMatchObject({ result: "sql://0123456789abcdef0123", described: "What each supplier is owed, from open invoices" });
    expect(body.sql).toBeUndefined();
  });

  it("adjacent source numbers are one chip that opens the first and lists them all", async () => {
    const user = userEvent.setup();
    const marked: Answer = {
      ...simple,
      direct_answer: "North Co is owed most. The credit notes are pending.",
      evidence: [1, 2, 3].map((n) => ({ handle: `graph-mail://mbx-1/m${n}@v1`, system: "Email" as const, kind: "Email", title: `Statement ${n}`, opened: true, open_url: `/source?handle=${n}`,
        backs: [{ text: "owed most", figures: [], sentence: "North Co is owed most." }], read_in: [] })),
    };
    render(<AnswerCard turn={{ id: "t-c", question: "q", phase: "done", streamed: "", answer: marked }} />);
    const marks = screen.getAllByTestId("cite-mark");
    expect(marks.map((m) => m.textContent)).toEqual(["1\u20133"]);
    await user.click(marks[0]);
    const view = await screen.findByTestId("answer-source-view");
    expect(view).toHaveTextContent("Statement 1");
    const group = screen.getByTestId("answer-source-group");
    expect([...group.querySelectorAll("button")].map((b) => b.textContent)).toEqual(["1", "2", "3"]);
    await user.click(group.querySelectorAll("button")[2]);
    expect(await screen.findByText("Statement 3")).toBeInTheDocument();
  });

  it("an email source shows its own words cleaned of mail plumbing, the cited passage lit (never the subject)", async () => {
    const user = userEvent.setup();
    const body = "Hi Diane,\n\nWe have the date. [cid:image002.png@01DD] ETA on Salicylic Acid Nat is mid-Jan.\nSee www.azelis.com<https://can01.safelinks.protection.outlook.com/?url=https%3A%2F%2Fwww.azelis.com%2F&data=x>\n\nFrom: Diane\nSent: 25 Nov\nTo: Natalie\nSubject: PO 5483\n\nWhen is the acid coming?";
    getSource.mockResolvedValueOnce({ custody: [], text: body, next_offset: null });
    const mailAnswer: Answer = {
      ...simple,
      direct_answer: "Azelis expects the acid mid-January.",
      evidence: [{ handle: "graph-mail://mbx-1/m9@v1", system: "Email", kind: "Email", title: "PO 5483", opened: true, open_url: "/source?handle=m9",
        excerpt: "ETA on Salicylic Acid Nat is mid-Jan.", backs: [{ text: "mid-January", figures: [], sentence: "Azelis expects the acid mid-January." }], read_in: [] }],
    };
    render(<AnswerCard turn={{ id: "t-mail", question: "q", phase: "done", streamed: "", answer: mailAnswer }} />);
    await user.click(screen.getByTestId("cite-mark"));
    const text = await screen.findByTestId("answer-source-text");
    await waitFor(() => expect(text).toHaveTextContent("We have the date."));
    expect(text).not.toHaveTextContent(/cid:|safelinks/);
    expect(screen.getByTestId("answer-source-cited").textContent).toBe("ETA on Salicylic Acid Nat is mid-Jan.");
    // the quoted earlier message is folded until asked for
    expect(text).not.toHaveTextContent("When is the acid coming?");
  });

  it.each([
    { label: "one verified result", indices: [1], match: true },
    { label: "no visible columns", indices: [1], match: false, hidden: true },
    { label: "no link", indices: [], match: false },
    { label: "a different result with the same row count", indices: [0], match: false },
    { label: "ambiguous links", indices: [0, 1], match: false },
  ])("shows calculation rows only for a unique matching read: $label", async ({ indices, match, hidden = false }) => {
    const handle = "sql://" + "ab".repeat(10);
    const at = "2026-11-01T18:02:07.123Z";
    const read = {
      about: "inventory", columns: hidden ? ["handle"] : ["product", "quantity", "time"], rows: hidden ? [["private"]] : [["Soap", "0.004", at], ["Oil", "7.000", null]],
      records: 3, as_of: null, result: handle, work: { views: ["inventory"], filters: [], more_filters: 0, said: [] },
    };
    const source = {
      handle, system: "Query" as const, kind: "Calculation", title: "Stock by product", opened: true, open_url: "/source?handle=calc",
      read_in: indices, facts: [{ column: "quantity", label: "Old field", value: "11", figure: true }],
    };
    render(<AnswerContextPanel openKey="calc" ctx={{
      answer: { ...simple, cited: [{ ...read, result: "sql://" + "cd".repeat(10), rows: [["Other", "4"], ["Other", "7"]] }, read] },
      sources: [source], steps: [], stepOf: new Map(), view: { k: "source", n: 1 },
    }} />);
    if (!match) {
      expect(screen.queryByRole("table")).toBeNull();
      expect(screen.getByTestId("answer-source-fields")).toHaveTextContent("Old field");
      return;
    }
    expect(screen.queryByTestId("answer-source-fields")).toBeNull();
    expect(screen.getByRole("link", { name: "Open full result" })).toBeInTheDocument();
    expect(screen.getAllByRole("columnheader").map((c) => c.textContent)).toEqual(["Product", "Quantity", "Time"]);
    expect(screen.getAllByRole("cell").map((c) => c.textContent)).toEqual(["Soap", "0.004", at, "Oil", "7.000", ""]);
    expect(screen.getByTestId("source-coverage-note")).toHaveTextContent("2 of 3 rows saved");
    expect(screen.getByTestId("answer-source-custody")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "See the rows" }));
    expect(screen.getByTestId("answer-read-view")).toHaveTextContent("Soap");
    expect(screen.getByTestId("answer-read-view")).toHaveTextContent("0.004");
    expect(screen.getByTestId("answer-read-view")).toHaveTextContent(at);
  });

  it.each([true, false])("the desktop reader loads only its own saved row with no extra click, can_open=%s", async (can_open) => {
    const handle = "sql://" + "ab".repeat(10) + "#saved=1.50." + "b".repeat(64);
    const source = {
      handle, system: "Query" as const, kind: "Saved query row", title: "Saved query row · OR9842",
      opened: false, open_url: "/source?handle=saved", can_open, excerpt: "raw: leaked",
      no_link: can_open ? null : "Only the original reader can open this saved row.",
    };
    getSource.mockClear();
    if (can_open) getSource.mockResolvedValueOnce({ handle, query: {
      columns: ["stock_item", "units"], rows: [["Blue jars", "38"]], row_count: 1,
      answered_at: "2026-12-12T09:30:00Z",
    } });
    render(<AskReader onReturn={vi.fn()}><AnswerContextPanel openKey="saved" ctx={{
      answer: { ...simple, evidence: [source] }, sources: [source], steps: [],
      stepOf: new Map(), view: { k: "source", n: 1 },
    }} /></AskReader>);
    expect(screen.getByRole("heading", { name: "OR9842" })).toBeInTheDocument();
    if (can_open) {
      expect(await screen.findByTestId("saved-row-fields")).toHaveTextContent("Blue jars");
      expect(getSource.mock.calls[0][0]).toBe(handle);
    } else {
      expect(getSource).not.toHaveBeenCalled();
      expect(screen.getByTestId("answer-source-no-link")).toHaveTextContent("Only the original reader");
    }
    expect(screen.queryByTestId("answer-source-open")).toBeNull();
    expect(screen.queryByText(/raw: leaked/)).toBeNull();
    expect(screen.queryByText(/named in the answer/)).toBeNull();
  });

  it.each([true, false])("saved row opens only for its original reader, can_open=%s", (can_open) => {
    const source = {
      handle: "sql://" + "ab".repeat(10) + "#saved=1.50." + "b".repeat(64),
      system: "Query" as const, kind: "Saved query row", title: "Saved query row · OR9842",
      opened: false, open_url: "/source?handle=saved", can_open,
      no_link: can_open ? null : "Only the original reader can open this saved row.",
    };
    render(<AnswerContextPanel openKey="saved" ctx={{
      answer: { ...simple, evidence: [source] }, sources: [source], steps: [],
      stepOf: new Map(), view: { k: "source", n: 1 },
    }} />);
    expect(screen.getByTestId("answer-source-view")).toHaveTextContent("OR9842");
    if (can_open) {
      expect(screen.getByRole("link", { name: "Open saved row" })).toHaveAttribute("href", "/source?handle=saved");
    } else {
      expect(screen.queryByTestId("answer-source-open")).toBeNull();
      expect(screen.getByTestId("answer-source-no-link")).toHaveTextContent("Only the original reader");
    }
  });

  describe("desktop figure navigation", () => {
    const handle = "sql://" + "be".repeat(10);
    const other = "sql://" + "ca".repeat(10);
    const amount = "10,760.00";
    const read = {
      about: "Ordered value by line", result: handle, as_of: null, records: 6,
      columns: ["amount", "handle"], rows: [["10760", "internal"], ["7", "10760"]],
    };
    const source = {
      handle, system: "Query" as const, kind: "Calculation", title: "Order values",
      opened: true, open_url: "/source?handle=example", read_in: [0],
      backs: [{ text: "Value", sentence: "Value", figures: [amount] }],
    };
    function figure(sources: NonNullable<Answer["evidence"]>, cited: NonNullable<Answer["cited"]>, figure = amount) {
      render(<AskReader onReturn={vi.fn()}><AnswerContextPanel openKey="figure" ctx={{
        answer: { ...simple, evidence: sources, cited }, sources, steps: [],
        stepOf: new Map(), view: { k: "figure", figure },
      }} /></AskReader>);
    }
    it("opens a unique matching result, preserves the raw number and discloses saved rows", async () => {
      figure([source], [read]);
      const result = screen.getByTestId("answer-source-view");
      expect(within(result).getByTestId("source-coverage-note")).toHaveTextContent("2 of 6 rows saved");
      expect(within(result).getAllByRole("cell").map((cell) => cell.textContent)).toEqual(["10760"]);
      expect(within(result).getByRole("cell")).toHaveClass("is-hit");
      await userEvent.click(within(result).getByRole("button", { name: "Show 2 saved rows" }));
      expect(within(result).getAllByRole("cell").map((cell) => cell.textContent)).toEqual(["10760", "7"]);
      expect(result).not.toHaveTextContent("internal");
    });
    it.each([
      ["9,007,199,254,740,993.0", "9007199254740993", "9007199254740992"],
      ["−74.200", "-74.2", "74.20"],
      ["1,000.0", "1000", "01000"],
      ["0.020", "0.02", "0,02"],
      ["31", "31.00", "3 1"],
    ])("compares decimal representations exactly for %s", (value, match, miss) => {
      figure([{ ...source, backs: [{ text: value, sentence: value, figures: [value] }] }], [{
        ...read, columns: ["amount"], rows: [[match], [miss]], records: 2,
      }], value);
      expect(screen.getByRole("cell")).toHaveTextContent(match);
      expect(screen.getByRole("cell")).toHaveClass("is-hit");
    });
    it("does not filter on a hidden matching column or reinterpret a code as an amount", () => {
      figure([source], [{ ...read, columns: ["order_number", "amount", "handle"], records: 2,
        rows: [["10760", "17", "10760"], ["ABC", "18", "19"]] }]);
      expect(screen.getAllByRole("cell").map((cell) => cell.textContent)).toEqual(["10760", "17", "ABC", "18"]);
      expect(document.querySelector(".is-hit")).toBeNull();
    });
    it.each([false, true])("keeps partial coverage even with no visible cells (%s)", (first) => {
      figure([source], [{ ...read, columns: ["handle"], rows: first ? [["hidden"]] : [] }]);
      expect(screen.getByTestId("source-coverage-note")).toHaveTextContent(first ? "1 of 6 rows saved" : "0 of 6 rows saved");
      expect(screen.queryByRole("cell")).toBeNull();
    });
    it("keeps separate reads for the same number and distinguishes the two sources", async () => {
      figure([source, { ...source, handle: other, read_in: [1] }], [read,
        { ...read, result: other, about: "Received value by line" }]);
      const root = screen.getByTestId("answer-figure-view");
      expect(root.querySelectorAll("td.is-hit")).toHaveLength(2);
      expect(screen.getAllByTestId("source-coverage-note")).toHaveLength(2);
      await userEvent.click(screen.getByRole("button", { name: /Received value by line/ }));
      expect(screen.getByTestId("answer-source-view").querySelector(".is-hit")).toHaveTextContent("10760");
      await userEvent.click(screen.getByTestId("answer-context-back"));
      expect(screen.getByRole("button", { name: /Ordered value by line/ })).toBeInTheDocument();
    });
    it.each([{ indices: [0], result: other }, { indices: [0, 1], result: handle }])(
      "cannot drill down to a different or ambiguous result ($indices)", async ({ indices, result }) => {
        figure([{ ...source, read_in: indices }], [
          { ...read, result, work: { views: [], filters: [], more_filters: 0, said: [] } },
          { ...read, result: other },
        ]);
        expect(screen.queryByRole("cell")).toBeNull();
        await userEvent.click(screen.getByRole("button", { name: /Order values/ }));
        expect(screen.getByTestId("answer-source-view")).not.toHaveTextContent("Ordered value by line");
        expect(screen.queryByRole("cell")).toBeNull();
        expect(screen.queryByRole("button", { name: /View .*rows|See the rows/ })).toBeNull();
      });
    it("opens the attached record directly and keeps its rows without a query or work log", async () => {
      const record = { ...source, handle: "api://orders/a", system: "Portal" as const,
        kind: "Order", title: "Order A", open_url: "/source?handle=order-a" };
      getSource.mockResolvedValueOnce({ handle: record.handle, custody: ["Recorded"], text: "" });
      figure([record], [read]);
      const result = screen.getByTestId("answer-source-view");
      expect(await within(result).findByText("Recorded")).toBeInTheDocument();
      expect(result).toHaveTextContent("Ordered value by line");
      expect(within(result).getByTestId("answer-source-open")).toHaveAttribute("href", record.open_url);
      await userEvent.click(within(result).getByRole("button", { name: /View .*rows|See the rows/ }));
      const rows = screen.getByTestId("answer-read-view");
      expect(rows.querySelector(".is-hit")).toBeNull();
      expect(within(rows).getAllByRole("cell")).toHaveLength(2);
    });
    it.each([false, true])("checks row identity on a reopened mixed read (SQL result %s)", async (sql) => {
      const a = "graph-mail://box/m@tag#attachment=a";
      const b = "graph-mail://box/m@tag#attachment=b";
      const record = { ...source, handle: a, system: "Email" as const, kind: "File", title: "Original",
        backs: [{ text: "Value", sentence: "Value", figures: ["10.00"] }] };
      getSource.mockResolvedValueOnce({ handle: a, custody: ["Recorded"], text: "" });
      const saved = { ...read, result: sql ? read.result : undefined, records: 2,
        columns: ["citation", "handle", "amount"], rows: [[a, b, "10.004"], [b, a, "10"]] };
      figure([record], [saved], "10.00");
      await userEvent.click(within(screen.getByTestId("answer-figure-view")).getByRole("button", { name: /Original/ }));
      await userEvent.click(screen.getByRole("button", { name: /View .*rows|See the rows/ }));
      const rows = screen.getByTestId("answer-read-view");
      expect(within(rows).getAllByRole("row")).toHaveLength(sql ? 2 : 3);
      expect(rows).not.toHaveTextContent("graph-mail://");
      if (sql) expect(rows.querySelector("td.is-hit mark")).toHaveTextContent(/^10$/);
      else {
        expect(rows).toHaveTextContent("10.004");
        expect(rows.querySelector(".is-hit, mark")).toBeNull();
      }
    });
    it.each(["10.004", "10"])("keeps only the named record in focus for %s even if another amount matches", async (raw) => {
      const record = { ...source, handle: "api://orders/a@0123456789abcdef-2", system: "Portal" as const,
        kind: "Order", title: "Order A", backs: [{ text: "Value", sentence: "Value", figures: ["10.00"] }] };
      getSource.mockResolvedValueOnce({ handle: record.handle, custody: ["Recorded"], text: "" });
      figure([record], [{ ...read, rows: [[raw, "api://orders/a@fedcba9876543210-1"], ["10", "api://orders/b"]] }], "10.00");
      await userEvent.click(screen.getByRole("button", { name: /View .*rows|See the rows/ }));
      const rows = screen.getByTestId("answer-read-view");
      expect(within(rows).getByRole("cell")).toHaveTextContent(raw);
      await userEvent.click(within(rows).getByTestId("answer-rows-all"));
      const cells = within(rows).getAllByRole("cell");
      expect(cells).toHaveLength(2);
      expect(cells[0].classList.contains("is-hit")).toBe(raw === "10");
      expect(cells[1]).not.toHaveClass("is-hit");
    });
    it.each([
      ["a@one.test", "a@two.test", false],
      ["a@v2", "a@v1", false],
      ["a@0123456789abcdef-9#total", "a@0123456789abcdef-9#other", false],
      ["a@0123456789abcdef-2", "a@0123456789abcdef-1", true],
    ])("does not collapse distinct keys or captures when opening %s", async (own, other, exact) => {
      const record = { ...source, handle: "api://orders/" + own, system: "Portal" as const,
        kind: "Order", title: "Order A" };
      getSource.mockResolvedValueOnce({ handle: record.handle, custody: ["Recorded"], text: "" });
      figure([record], [{ ...read, rows: [["7", exact ? record.handle : "api://orders/third"], ["10760", "api://orders/" + other]] }]);
      await userEvent.click(screen.getByRole("button", { name: /View .*rows|See the rows/ }));
      const rows = screen.getByTestId("answer-read-view");
      if (exact) {
        expect(within(rows).getByRole("cell")).toHaveTextContent("7");
        await userEvent.click(within(rows).getByTestId("answer-rows-all"));
      }
      expect(within(rows).getAllByRole("cell")).toHaveLength(2);
      expect(rows.querySelector(".is-hit")).toBeNull();
    });
    it("never selects a different version by value when two older captures exist", async () => {
      const base = "api://orders/a@0123456789abcdef-";
      const record = { ...source, handle: base + "3", system: "Portal" as const, kind: "Order", title: "Order A" };
      getSource.mockResolvedValueOnce({ handle: record.handle, custody: ["Recorded"], text: "" });
      figure([record], [{ ...read, rows: [["7", base + "1"], ["10760", base + "2"]] }]);
      await userEvent.click(screen.getByRole("button", { name: /View .*rows|See the rows/ }));
      const rows = screen.getByTestId("answer-read-view");
      expect(within(rows).getAllByRole("cell")).toHaveLength(2);
      expect(rows.querySelector(".is-hit, mark")).toBeNull();
    });
    it("keeps shared reads behind their record links when more than one record backs the same amount", async () => {
      const first = { ...source, handle: "api://orders/a", system: "Portal" as const, kind: "Order", title: "Order A" };
      const second = { ...first, handle: "api://orders/b", title: "Order B" };
      figure([first, second], [{ ...read, rows: [["10760", first.handle], ["10760", second.handle]] }]);
      const root = screen.getByTestId("answer-figure-view");
      expect(within(root).queryByRole("table")).toBeNull();
      expect(within(root).getAllByRole("button")).toHaveLength(2);
    });
  });

  it.each([["6.44", " kg"], ["25", "kg"]])("ties repeated %s%s to the sentence that was clicked", async (value, unit) => {
    const claims = ["first", "second"].map((name) => "The " + name + " warehouse has " + value + unit + ".");
    const identifiers = ["ab", "cd"].map((id) => "sql://" + id.repeat(10));
    const answer: Answer = {
      ...simple, direct_answer: claims.join("\n\n"),
      cited: identifiers.map((result, i) => ({
        about: "Warehouse availability", result, columns: ["warehouse", "weight"],
        rows: [[i ? "Second warehouse" : "First warehouse", value]], records: 1, as_of: null,
        work: { views: ["lots"], filters: [], more_filters: 0, said: [] },
      })),
      evidence: identifiers.map((handle, i) => ({
        handle, system: "Sage", kind: "Calculation", title: "Inventory", opened: true, read_in: [i],
        backs: [{ text: claims[i], sentence: claims[i], figures: [value] }],
      })),
    };
    const sources = orderSources(answer.evidence ?? []);
    const links = new Map();
    const marked = answerMarks(answer.direct_answer!, sources, () => true, links);
    expect(links.get(value)).toEqual([[1], [2]]);
    expect(withoutFigureMarks(marked)).toBe(answerMarks(answer.direct_answer!, sources));
    expect(figureSources(sources, value)).toEqual([1, 2]);
    for (const i of [0, 1]) {
      const mounted = render(<AnswerCard turn={{ id: "repeat-" + i, question: "q", phase: "done", streamed: "", answer }} />);
      const figures = screen.getAllByTestId("figure-mark");
      expect(figures.map((f) => f.textContent)).toEqual([value, value]);
      await userEvent.click(figures[i]);
      const result = await screen.findByTestId("answer-figure-view");
      expect(result).toHaveTextContent(i ? "Second warehouse" : "First warehouse");
      expect(result).not.toHaveTextContent(i ? "First warehouse" : "Second warehouse");
      expect(result.querySelectorAll("td.is-hit")).toHaveLength(1);
      mounted.unmount();
    }
  });

  it("keeps all choices for incomplete, duplicated, or conflicting evidence anchors", () => {
    const text = "West has 18. East has 18.";
    const receipt = (id: string, sentence?: string) => ({
      handle: "record://receipts/" + id, system: "Portal" as const, kind: "Receipt", title: "Delivery",
      backs: [{ text: sentence ?? "Unknown", sentence, figures: ["18"] }],
    });
    const west = receipt("a", "West has 18.");
    const east = receipt("b", "East has 18.");
    const other = receipt("c", "East has 18.");
    const links = new Map();
    answerMarks(text, orderSources([west, east, other]), () => true, links);
    expect(links.get("18")).toEqual([[1], [2, 3]]);
    for (const [body, originals] of [
      [text + " West has 18.", [west, east]],
      [text, [west, east, receipt("c")]],
      [text, [west, east, receipt("c", "Unknown location has 18.")]],
      [text + " ⟪@9:18⟫", [west, east]],
    ] as const) {
      const fallback = new Map();
      answerMarks(body, orderSources([...originals]), () => true, fallback);
      expect(fallback.size).toBe(0);
    }
  });

  it("does not attach a positive amount to a negative, a URL, or inline code", () => {
    const sentence = "Balance 18 versus -18 and −18. [Ref 18](https://example.test/18) `18`";
    const sources = orderSources([{
      handle: "record://receipts/positive", system: "Portal" as const, kind: "Receipt", title: "West",
      backs: [{ text: sentence, sentence, figures: ["18"] }],
    }]);
    const rendered = answerMarks(sentence, sources, () => true);
    expect(rendered).toBe("Balance ⟪18⟫ versus -18 and −18. [Ref 18](https://example.test/18) `18`⟦1⟧");
  });

  it("preserves fenced copies exactly and never attaches a source inside a different amount", () => {
    const source = (sentence: string) => orderSources([{
      handle: "record://receipts/west", system: "Portal" as const, kind: "Receipt", title: "West",
      backs: [{ text: sentence, sentence, figures: ["18"] }],
    }]);
    const fence = "````text\r\nWest has 18.\r\n```\r\nWest has 18.\r\n````";
    const unfinished = "```\nWest has 18.";
    const mixed = [fence, "West has 18.", unfinished].join("\n");
    expect(answerMarks(mixed, source("West has 18."), () => true))
      .toBe([fence, "West has ⟪18⟫.⟦1⟧", unfinished].join("\n"));
    expect(answerMarks("118.00 or 118.", source("18."), () => true)).toBe("118.00 or 118.");
    expect(answerMarks("18.23", source("18"), () => true)).toBe("18.23");
    expect(answerMarks("0.18.", source("18."), () => true)).toBe("0.18.");
    expect(answerMarks(unfinished, source("West has 18."))).toBe(unfinished);
  });

  it("links repeat mentions and preserves unmatched mathematical delimiters as text", async () => {
    const sentence = "The counts are 18 and 18.";
    const answer = { ...simple, direct_answer: sentence + " " + sentence + " Left open ⟪ and ⟦.",
      evidence: [{ handle: "record://receipts/1", system: "Portal" as const, kind: "Receipt", title: "West",
        backs: [{ text: sentence, sentence, figures: ["18"] }] }] };
    render(<AnswerCard turn={{ id: "repeat", question: "q", phase: "done", streamed: "", answer }} />);
    const buttons = screen.getAllByTestId("figure-mark");
    expect(buttons.map((b) => b.textContent)).toEqual(["18", "18", "18", "18"]);
    expect(screen.getByText(/Left open ⟪ and ⟦/)).toBeInTheDocument();
    // A partial rendering must never be treated as the full ordered sequence.
    const partial = new Map([["18", [[1], [2]]]]);
    expect(clickedSources(partial, "18", buttons[0] as HTMLButtonElement)).toBeUndefined();
    expect(withoutFigureMarks("⟪@9:18⟫")).toBe("@9:18");
  });

  it("a figure a source holds opens where it came from: the read in its own words and the row holding it", async () => {
    const user = userEvent.setup();
    const LOTS = "sql://" + "ab".repeat(10);
    const fig: Answer = {
      ...simple,
      direct_answer: "We have 6.44 kg in one lot.",
      cited: [{ about: "lots", columns: ["kind", "qty"], rows: [["lot", "6.44"], ["lot", "2"]], records: 2, as_of: null, result: LOTS, described: "Salicylic acid on hand by lot",
        work: { views: ["lots"], filters: [], more_filters: 0, said: [] } }],
      evidence: [{ handle: LOTS, system: "Sage", kind: "Calculation", title: "Computed from lots (2 rows)", opened: true, open_url: "/source?handle=q",
        backs: [{ text: "We have 6.44 kg in one lot.", figures: ["6.44"], sentence: "We have 6.44 kg in one lot." }], read_in: [0] }],
    };
    render(<AnswerCard turn={{ id: "t-fig", question: "q", phase: "done", streamed: "", answer: fig }} />);
    const mark = screen.getByTestId("figure-mark");
    expect(mark.textContent).toBe("6.44");
    await user.click(mark);
    const view = await screen.findByTestId("answer-figure-view");
    expect(view).toHaveTextContent("Salicylic acid on hand by lot");
    expect([...view.querySelectorAll("td.is-hit")].map((td) => td.textContent)).toEqual(["6.44"]);
    expect(view).not.toHaveTextContent(/SELECT|sql:\/\//);
  });

  it("a drafted email is a card under the opening that opens in the panel; the review is the confirm-gated one", async () => {
    const user = userEvent.setup();
    prepareEmailDraft.mockReset().mockResolvedValue({ card_id: "c-1", subject: "PO 5680", to: "support@mmp.example" });
    const drafted: Answer = {
      ...simple,
      direct_answer: "Chase PO5680 first.\n\nIt is 6 days late.",
      email_drafts: [{ to: ["support@mmp.example"], cc: ["ross@plx.example"], subject: "PO 5680 not received", body: "Did it ship?" }],
    };
    render(<AnswerCard turn={{ id: "t-mailcard", question: "q", phase: "done", streamed: "", answer: drafted }} />);
    const card = screen.getByTestId("answer-made-card");
    expect(card).toHaveTextContent("PO 5680 not received");
    expect(screen.getByText("Chase PO5680 first.").compareDocumentPosition(card) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    await user.click(card);
    const view = await screen.findByTestId("answer-email-view");
    expect(view).toHaveTextContent("ross@plx.example");
    expect(view).toHaveTextContent("Did it ship?");
    await user.click(screen.getByTestId("answer-email-review"));
    await waitFor(() => expect(prepareEmailDraft).toHaveBeenCalledWith(expect.objectContaining({ to: "support@mmp.example", body: "Did it ship?" })));
  });
});

describe("a run that failed or was stopped after words streamed (owner 12-09 review)", () => {
  it("dims the words as not final, with the turn's error under them", async () => {
    let turn: Turn = { id: "t-f", question: "q", phase: "thinking", streamed: "" };
    turn = applyEvent(turn, { event: "token", data: { text: "Croda bought 412,000.00 CAD this year.", whole: true } });
    turn = applyEvent(turn, { event: "error", data: { code: "stream_interrupted", message: "" } });
    expect(turn.phase).toBe("error");
    render(<AnswerCard turn={turn} />);
    await waitFor(() => expect(screen.getByTestId("answer-draft")).toHaveTextContent("Croda bought 412,000.00 CAD this year."));
    expect(screen.getByTestId("answer-draft").className).toContain("opacity-70");
    // no "still working" note: the run ended; its error is what is said
    expect(screen.queryByTestId("answer-draft-note")).toBeNull();
    const draft = screen.getByTestId("answer-draft");
    const alert = document.querySelector('[role="alert"], [data-testid="server-notice"]')!;
    expect(alert).not.toBeNull();
    expect(draft.compareDocumentPosition(alert) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });
});

describe("Ask quality of life on the 12-08 screen (12-09 walk)", () => {
  it("a missing piece is the model's own phrases, every one kept, never a fixed sentence around them", () => {
    expect(gapLine({ what: "the customer's billing address and contact", where_it_would_live: "its Sage customer card; sales or AR can fill it in" }))
      .toBe("The customer's billing address and contact: its Sage customer card; sales or AR can fill it in.");
    // the model's own stop is not doubled; a piece with no place said stands alone
    expect(gapLine({ what: "Freight cost.", where_it_would_live: "carrier invoices." })).toBe("Freight cost: carrier invoices.");
    expect(gapLine({ what: "freight cost", where_it_would_live: "" })).toBe("Freight cost.");
    const gaps = [
      { what: "freight cost per shipment", where_it_would_live: "carrier invoices" },
      { what: "duty paid", where_it_would_live: "the broker's statements" },
    ];
    render(<AnswerCard turn={{ id: "t-g", question: "q", phase: "done", streamed: "", answer: { ...simple, not_found: gaps } }} />);
    const shown = screen.getByTestId("simple-gaps");
    expect(shown.querySelectorAll("li")).toHaveLength(2);
    expect(shown).toHaveTextContent("Duty paid: the broker's statements.");
    expect(shown.textContent).not.toMatch(/would be|It would|expected in|Not found in the records/);
  });

  it("More > Ask again on a finished answer asks it again as a new turn; never on a run still going or one switched off", async () => {
    const user = userEvent.setup();
    const onRetry = vi.fn();
    const done: Turn = { id: "t-a", question: "q", phase: "done", streamed: "", answer: simple };
    const { unmount } = render(<AnswerCard turn={done} onRetry={onRetry} onAsk={vi.fn()} />);
    await user.click(screen.getByTestId("answer-more-actions"));
    await user.click(screen.getByTestId("answer-ask-again"));
    expect(onRetry).toHaveBeenCalledTimes(1);
    unmount();
    render(<AnswerCard turn={{ ...done, notice: "off" }} onRetry={onRetry} onAsk={vi.fn()} />);
    await user.click(screen.getByTestId("answer-more-actions"));
    expect(screen.queryByTestId("answer-ask-again")).toBeNull();
  });

  it("a run the person stopped says Stopped plainly (never an error) and keeps the steps it had done", async () => {
    const onRetry = vi.fn();
    const stopped: Turn = { id: "t-s", question: "q", phase: "error", streamed: "", simple: true, stopped: true, error: "Stopped.",
      steps: ["Reading your question", "Reading purchase orders", "12 rows from purchase orders"] };
    render(<AnswerCard turn={stopped} onRetry={onRetry} />);
    expect(screen.queryByRole("alert")).toBeNull();
    const notice = screen.getByRole("status");
    expect(notice).toHaveTextContent("Stopped.");
    expect(notice).not.toHaveTextContent("didn't finish");
    const steps = screen.getByTestId("thought-process");
    expect(steps).toHaveAttribute("open");
    expect(screen.getByTestId("thought-process-summary")).toHaveTextContent("2 steps before you stopped");
    // the step it was on when stopped is not ticked as done
    expect(screen.getByLabelText("Stopped here")).toBeTruthy();
    expect(screen.getByTestId("thought-process-steps")).toHaveTextContent("Reading purchase orders");
    expect(screen.getByTestId("thought-process-steps")).toHaveTextContent("12 rows from purchase orders");
    await userEvent.click(screen.getByRole("button", { name: "Ask it again" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it("a run that failed (not stopped) is still the error it was", () => {
    render(<AnswerCard turn={{ id: "t-f", question: "q", phase: "error", streamed: "", simple: true, error: "Stopped.", steps: ["Reading purchase orders"] }} />);
    // the words alone never make it a stop: only the person's own Stop does
    expect(screen.getByRole("alert")).toBeTruthy();
    expect(screen.queryByTestId("thought-process")).toBeNull();
  });
});
