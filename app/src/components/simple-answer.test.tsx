import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

const readStatement = vi.fn();
const exportXlsx = vi.fn();
const saveInsight = vi.fn();
const saveMemory = vi.fn();
const createAssistWorkflow = vi.fn();
const getSource = vi.fn();
const checkNote = vi.fn();
vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  getSource: (...a: unknown[]) => getSource(...a),
  readStatement: (...a: unknown[]) => readStatement(...a),
  exportXlsx: (...a: unknown[]) => exportXlsx(...a),
  saveInsight: (...a: unknown[]) => saveInsight(...a),
  saveMemory: (...a: unknown[]) => saveMemory(...a),
  createAssistWorkflow: (...a: unknown[]) => createAssistWorkflow(...a),
  checkNote: (...a: unknown[]) => checkNote(...a),
}));
import { peekAssistPort, peekInsightsPort, clearAssistPort, clearInsightsPort } from "@/lib/ask-port";
import { applyEvent } from "@/lib/thread";
import type { Answer } from "@/lib/types";
import { AnswerCard, type Turn } from "./answer-card";
import { Proof } from "./answer-format";
import { whyLines } from "./answer-sources";
import { AnswerText, calculationSteps, checkLine, partLine, sourceCount, splitTables } from "./simple-answer";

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
  it("shows the answer with its table and one collapsed Sources line, none of the full card's boilerplate", async () => {
    const turn: Turn = { id: "t", question: "q", phase: "done", streamed: "", answer: simple };
    render(<AnswerCard turn={turn} />);
    const card = screen.getByTestId("simple-answer");
    expect(card.querySelector("table")).not.toBeNull();
    expect(card).toHaveTextContent("12,400.00 CAD");
    expect(card).toHaveTextContent("could not be checked");
    for (const gone of ["Partly answered", "Still to confirm", "General knowledge", "Show all"]) expect(card).not.toHaveTextContent(gone);
    expect(screen.getByTestId("thought-process-summary")).toHaveTextContent("Checked 2 sources");
    expect(screen.queryByTestId("answer-card")).toBeNull();
    const sources = screen.getByTestId("simple-sources");
    expect(sources).toHaveTextContent("Sources (3 records)");
    expect(sources).not.toHaveAttribute("open");
    await userEvent.click(screen.getByText("Sources (3 records)"));
    expect(sources).toHaveAttribute("open");
    expect(sources).toHaveTextContent("Statement attached");
    expect(sourceCount(simple.cited)).toBe(3);
  });

  it("shows the work under Sources: each read's query and the measure definitions the figures rest on", async () => {
    const worked: Answer = {
      ...simple,
      cited: [{ ...simple.cited![0], query: "SELECT supplier, owed, currency FROM supplier_balances", measure: null }, simple.cited![1]],
      definitions: [{ id: "payables_open", name: "Payables open", definition: "Open supplier invoices, by currency.", owner: "Finance", version: "v1a2b3c4d", defined_on: "2026-11-23" }],
    };
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: worked }} />);
    // the definition the figures rest on is beside the answer, not folded into Sources
    // one quiet line under the answer; the definition in plain words opens on a click; no version hash
    const defs = screen.getByTestId("simple-definitions");
    expect(defs).toHaveTextContent("Uses Finance's agreed definition of Payables open");
    expect(defs).not.toHaveTextContent("v1a2b3c4d");
    expect(screen.queryByTestId("measure-definitions")).toBeNull();
    await userEvent.click(screen.getByTestId("measure-definitions-toggle"));
    expect(screen.getByTestId("measure-definitions")).toHaveTextContent("Payables open · Finance · agreed 23 Nov 2026");
    expect(screen.getByTestId("measure-definitions")).toHaveTextContent("Open supplier invoices, by currency.");
    await userEvent.click(screen.getByText("Sources (3 records)"));
    const queries = screen.getAllByTestId("simple-query");
    expect(queries).toHaveLength(1);   // the search hit list ran no statement
    expect(queries[0]).toHaveTextContent("SELECT supplier, owed, currency FROM supplier_balances");
  });

  it("lists what a source's query reads and filters on; a changed or removed filter reads again as the reader and Reset goes back", async () => {
    const sql = "SELECT supplier, owed, currency FROM supplier_balances WHERE owed > 0 AND currency = 'CAD'";
    const worked: Answer = {
      ...simple,
      cited: [{ ...simple.cited![0], query: sql, measure: null, work: { views: ["supplier_balances"], more_filters: 0, filters: [{ index: 0, text: "owed > 0" }, { index: 1, text: "currency = 'CAD'" }] } }],
    };
    readStatement.mockReset().mockResolvedValueOnce({ sql: "x", columns: ["supplier", "owed", "currency"], rows: [["West Inc", "77.00", "USD"]], row_count: 1, truncated: false, read_at: "2026-11-23T17:00:00Z", as_of: null, work: null });
    readStatement.mockRejectedValueOnce(Object.assign(new Error("x"), { code: "filter_unworkable" }));
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: worked }} />);
    await userEvent.click(screen.getByText("Sources (2 records)"));
    const work = screen.getByTestId("simple-work");
    expect(work).toHaveTextContent("Reads supplier_balances");
    await userEvent.click(screen.getByRole("button", { name: "currency = 'CAD'" }));
    await userEvent.click(screen.getByRole("button", { name: "Take out" }));
    await waitFor(() => expect(screen.getByText("West Inc")).toBeTruthy());
    expect(readStatement).toHaveBeenCalledWith(sql, [{ index: 1, text: null }]);
    expect(screen.getByText(/Read again with your filters: 1 row/)).toBeTruthy();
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
    expect(screen.getByText(/^supplier balances, as of/)).toBeTruthy();
    expect(readStatement).toHaveBeenCalledTimes(2);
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
    expect(screen.getByTestId("simple-gaps")).toHaveTextContent("Not on record: freight cost per shipment (would be kept in carrier invoices).");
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

  it("links each file the answer made for download under its own name", () => {
    const doc = { name: "Late POs.docx", kind: "docx" as const, size: 2048, download_url: "/api/instruct/files/f_0123456789abcdef01234567" };
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer: { ...simple, documents: [doc] } }} />);
    const link = screen.getByText("Late POs.docx");
    expect(link.getAttribute("href")).toBe(doc.download_url);
    expect(link.getAttribute("download")).toBe("Late POs.docx");
    expect(screen.getByTestId("simple-documents")).toHaveTextContent("2 KB");
    expect(screen.queryByTestId("document-changes")).toBeNull();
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

describe("the second check of an answer", () => {
  it("says in one line what it found, and why when it did not run", () => {
    expect(checkLine({ status: "checked", claims: 0, seconds: 11.6, why: null, disagrees: [] })).toBe("Checked against what was read: nothing found wrong (12 s).");
    expect(checkLine({ status: "repaired", claims: 1, seconds: 9, why: null, disagrees: [] })).toBe("Checked against what was read: 1 statement sent back for correction.");
    expect(checkLine({ status: "flagged", claims: 2, seconds: 9, why: null, disagrees: [] })).toBe("Checked against what was read: the check found a conflict or could not confirm 2 statements; shown as written.");
    expect(checkLine({ status: "disagrees", claims: 3, seconds: 9, why: null, disagrees: ["Check: x: the reads show y"] })).toMatch(/still disagrees with what is noted under the answer/);
    expect(checkLine({ status: "not_checked", claims: 0, seconds: 40, why: "ran out of time", disagrees: [] })).toBe("Not checked against what was read: ran out of time.");
  });
});

describe("what was read", () => {
  it("says per part: read with what it found, read with nothing found, or not read", () => {
    expect(partLine({ reads: 2, found: 1200 })).toBe("1,200 found");
    expect(partLine({ reads: 1, found: 0 })).toBe("nothing found");
    expect(partLine({ reads: 0, found: 0 })).toBe("not read");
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
    const table = screen.getByTestId("simple-answer").querySelector("table");
    expect(table).not.toBeNull();
    // DOM order: opening summary paragraph -> chart -> breakdown table
    expect(summary.compareDocumentPosition(chart) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(chart.compareDocumentPosition(table!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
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

    // Save answer bookmark toggles
    const saveBtn = screen.getByTestId("answer-save-btn");
    expect(saveBtn).toHaveTextContent("Save");
    await userEvent.click(saveBtn);
    expect(saveBtn).toHaveTextContent("Saved");

    // Pin to Insights pins the chart (inside the consolidated More menu)
    await userEvent.click(screen.getByTestId("answer-more-actions"));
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

  it("offers Inspect SQL in the finished-answer action bar when cited queries exist and renders a collapsible live progress trace while busy", async () => {
    const withQuery: Answer = {
      ...simple,
      cited: [{ ...simple.cited![0], query: "SELECT supplier, owed FROM supplier_balances ORDER BY owed DESC" }],
    };
    const { unmount } = render(<AnswerCard turn={{ id: "t-sql", question: simple.question, phase: "done", streamed: "", answer: withQuery }} />);
    expect(screen.queryByTestId("footer-sql-panel")).toBeNull();
    await userEvent.click(screen.getByTestId("answer-more-actions"));
    await userEvent.click(screen.getByTestId("footer-inspect-sql"));
    expect(screen.getByTestId("footer-sql-panel")).toHaveTextContent("SELECT supplier, owed FROM supplier_balances ORDER BY owed DESC");
    unmount();

    render(<AnswerCard turn={{ id: "t-busy", question: "q", phase: "thinking", streamed: "", simple: true, steps: ["Checking open POs", "Reading supplier emails"] }} />);
    expect(screen.getByTestId("progress-summary")).toHaveTextContent("Reading supplier emails");
    expect(screen.getByTestId("progress-elapsed")).toHaveTextContent(/\d+s/);
  });

  it("keeps Thought process collapsible after completion with steps, consulted tables, governed measures, and zero shimmer dots, and renders Artifact Cards for side panel", async () => {
    const onOpenArtifact = vi.fn();
    const completed: Answer = {
      ...simple,
      charts: [{ ...monthlyChart, sql: "SELECT month, revenue FROM sales_invoices" }],
      definitions: [{ id: "rev_net", name: "Net invoiced revenue", definition: "Posted sales invoices net of credit memos.", owner: "Finance", version: "v1", defined_on: "2026-11-23" }],
    };
    render(
      <AnswerCard
        turn={{
          id: "t-done-trace",
          question: "Show monthly revenue",
          phase: "done",
          streamed: "",
          simple: true,
          steps: ["Queried sales_invoices by month", "Applied governed Finance revenue measure"],
          answer: completed,
        }}
        onOpenArtifact={onOpenArtifact}
      />,
    );

    const thought = screen.getByTestId("thought-process");
    expect(thought).not.toHaveAttribute("open");
    expect(thought.querySelector(".skeleton-shimmer")).toBeNull();
    expect(screen.getByTestId("thought-process-summary")).toHaveTextContent("Checked 2 sources");
    expect(screen.getByTestId("thought-process-summary")).not.toHaveTextContent("Thought process");

    await userEvent.click(screen.getByTestId("thought-process-summary"));
    expect(thought).toHaveAttribute("open");
    expect(screen.getByTestId("thought-process-steps")).toHaveTextContent("Queried sales_invoices by month");
    expect(screen.getByTestId("thought-process-sources")).toHaveTextContent("supplier balances");
    expect(screen.getByTestId("thought-process-measures")).toHaveTextContent("Net invoiced revenue");

    // Copy CSV and Download CSV are tucked cleanly inside the More menu (zero header clutter)
    await userEvent.click(screen.getByTestId("answer-more-actions"));
    expect(screen.getByTestId("answer-copy-csv-menu")).toBeInTheDocument();
    expect(screen.getByTestId("answer-download-csv-menu")).toBeInTheDocument();

    // Inline chart exposes side-panel open right in its header toolbar (never double-rendered as a bottom ArtifactStreamCard)
    expect(screen.queryByTestId("artifact-card")).toBeNull();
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

    // Executive verification pill: "Verified" (never "Verified (corrected)") and inspect tucked inside disclosure
    const verify = screen.getByTestId("simple-verification");
    expect(verify).toHaveTextContent("Verified");
    expect(verify).not.toHaveTextContent("Verified (corrected)");
    expect(verify).not.toHaveAttribute("open");
    await userEvent.click(verify.querySelector("summary")!);
    // one status line: both checks found nothing wrong, so the figure check's line alone
    expect(screen.queryByTestId("simple-check")).toBeNull();
    // one status line with a green dot, its words the check's own, never "see each under the answer"
    // all checks out: no status line at all (the numbered sources are the proof)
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

  it("wires AskDisplaySwitcher onto structured Ask answers and honors requested display_format", async () => {
    const user = userEvent.setup();
    const structuredTurn: Turn = {
      id: "t-switch-1",
      question: "Show overdue POs",
      phase: "done",
      streamed: "",
      simple: true,
      request: {
        files: [],
        extra: { mode: "builder", display_format: "brief" },
      },
      answer: {
        ...simple,
        cited: [],
        direct_answer: "Here is the breakdown.\n\n| PO | Supplier | Days Late |\n| --- | --- | --- |\n| PO-1001 | Apex | 12 |\n| PO-1002 | West | 5 |",
      },
    };

    const { rerender } = render(<AnswerCard turn={structuredTurn} />);
    expect(screen.getByTestId("ask-display-switcher")).toBeInTheDocument();
    expect(screen.getByTestId("display-tab-brief")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("display-panel-brief").querySelector("table")).not.toBeNull();
    expect(screen.getByTestId("answer-copy-md")).toBeInTheDocument();
    await user.click(screen.getByTestId("answer-more-actions"));
    expect(screen.getByTestId("answer-port-charts")).toBeInTheDocument();
    expect(screen.getByTestId("answer-port-switch")).toBeInTheDocument();

    await user.click(screen.getByTestId("display-tab-table"));
    expect(screen.getByTestId("display-panel-table")).toHaveTextContent("PO-1001");
    expect(screen.getByTestId("answer-copy-md")).toBeInTheDocument();

    await user.click(screen.getByTestId("display-tab-cards"));
    expect(screen.getByTestId("display-card-0")).toHaveTextContent("PO-1001");

    const tableDefaultTurn: Turn = {
      ...structuredTurn,
      id: "t-switch-2",
      request: {
        files: [],
        extra: { mode: "fast", display_format: "table" },
      },
    };
    rerender(<AnswerCard turn={tableDefaultTurn} />);
    expect(screen.getByTestId("display-tab-table")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("display-panel-table")).toHaveTextContent("PO-1002");
  });

  it("opens the More menu with viewport-aware placement, bounded scroll height, and all secondary actions reachable", async () => {
    const user = userEvent.setup();
    const withQuery: Answer = {
      ...simple,
      cited: [{ ...simple.cited![0], query: "SELECT supplier, owed FROM supplier_balances ORDER BY owed DESC" }],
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
    const downMenu = screen.getByTestId("answer-more-menu");
    expect(downMenu).toHaveAttribute("data-placement", "down");
    expect(downMenu.className).toContain("top-full");
    expect(downMenu.className).toContain("z-50");
    expect(downMenu.className).toContain("overflow-y-auto");
    expect(downMenu.className).toContain("max-h-[min(340px,calc(100vh-120px))]");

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
    expect(screen.getByTestId("footer-inspect-sql")).toBeInTheDocument();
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
  });

  it("suppresses the duplicate footer document list when a single generated document is already shown in the Open in side panel card, while keeping multi-file downloads", () => {
    const doc1 = {
      name: "Robertet Sage AP and Stork Freight - Sidia fragrance 2025-2026.xlsx",
      kind: "xlsx" as const,
      size: 8192,
      download_url: "/api/instruct/files/f_0123456789abcdef01234567",
    };
    const doc2 = {
      name: "Freight Summary.docx",
      kind: "docx" as const,
      size: 4096,
      download_url: "/api/instruct/files/f_0123456789abcdef01234568",
    };

    const { rerender } = render(
      <AnswerCard
        turn={{ id: "t-single", question: "Build workbook", phase: "done", streamed: "", answer: { ...simple, documents: [doc1] } }}
        onOpenArtifact={() => undefined}
      />,
    );
    expect(screen.getByTestId("artifact-card")).toHaveTextContent("Open in side panel");
    expect(screen.queryByTestId("simple-documents")).toBeNull();

    // Multi-file answers still render individual download rows
    rerender(
      <AnswerCard
        turn={{ id: "t-multi", question: "Build files", phase: "done", streamed: "", answer: { ...simple, documents: [doc1, doc2] } }}
        onOpenArtifact={() => undefined}
      />,
    );
    expect(screen.getByTestId("artifact-card")).toBeInTheDocument();
    expect(screen.getByTestId("simple-documents")).toHaveTextContent(doc1.name);
    expect(screen.getByTestId("simple-documents")).toHaveTextContent(doc2.name);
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
    // Consolidated single provenance bar with calm "Sources & verification" (never amber "Needs review" for benign year/count)
    const coc = screen.getByTestId("chain-of-custody");
    expect(coc).toHaveTextContent("1 source");
    expect(screen.getByTestId("provenance-toggle")).toHaveTextContent("Sources & verification");
    expect(screen.queryByTestId("simple-provenance")).toBeNull();

    // Open consolidated drawer and verify plain English, zero raw SQL in steps, zero filler, and zero 3x duplicate untraced note
    await user.click(screen.getByTestId("provenance-toggle"));
    const stepsEl = screen.getByTestId("how-calculated-steps");
    const covEl = screen.getByTestId("simple-coverage");
    expect(stepsEl).toHaveTextContent("Read sales invoice lines where Business Central records left out, invoice date in the last 12 months and one more condition (282 rows).");
    expect(stepsEl).not.toHaveTextContent(/further condition|exact rule|sales_invoice_lines/);
    expect(stepsEl).not.toHaveTextContent(/to_jsonb|IS NOT TRUE|AT TIME ZONE/i);
    expect(covEl).not.toHaveTextContent(/no window recorded by the read/i);
    expect(covEl).toHaveTextContent("Also read Outlook mail (since 2025-01-01): 1 found.");
    // a part a step reads is said once, in its step, with the step's own count
    expect(covEl).not.toHaveTextContent("Sales invoice lines");
    // Raw SQL/tables remain tucked inside collapsed Data tables & SQL
    expect(screen.getByTestId("simple-sources")).not.toHaveAttribute("open");
    // Untraced note appears once (inside inspect), never repeated in Proof working or bottom simple-untraced
    expect(screen.queryByTestId("simple-working")).toBeNull();
    expect(screen.queryByTestId("simple-untraced")).toBeNull();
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

  it("names each untraced figure once under a warning, keeps one SQL view, says a search page as read, and words each read", async () => {
    const user = userEvent.setup();
    render(<AnswerCard turn={{ id: "t-1205", question: "q", phase: "done", streamed: "", answer }} />);
    expect(screen.getByTestId("provenance-toggle")).toHaveTextContent("Needs review");
    await user.click(screen.getByTestId("provenance-toggle"));
    const panel = screen.getByTestId("simple-verification");
    const text = panel.textContent ?? "";
    // each figure once, the matched ones (a rounded -640.6, 776.9) not listed at all
    expect(text.split("71.9").length - 1).toBe(1);
    expect(text.split("T-7866").length - 1).toBe(1);
    expect(text.split("91").length - 1).toBeLessThanOrEqual(1);
    expect(text).not.toMatch(/640\.6|776\.9/);
    const status = screen.getByTestId("answer-status");
    // one plain factual line, nothing else
    expect(status.textContent).toBe("2 numbers aren't in any record read: 71.9, T-7866");
    expect(screen.queryByTestId("simple-untraced")).toBeNull();
    // a warning (amber dot), never the green of a clean check
    expect(status).toHaveAttribute("data-tone", "warn");
    // one way to the SQL: the data tables (each with its query), no second "Inspect SQL"
    expect(screen.getByTestId("simple-sources")).toHaveTextContent("Data tables & SQL");
    expect(screen.queryByTestId("how-calculated-sql")).toBeNull();
    // a search that read one page of more is said as read, never "40 found"
    const cov = screen.getByTestId("simple-coverage");
    expect(cov).toHaveTextContent("40 read; at least 54 match");
    // the lots part is its two steps' (6 groups, 62 rows), never a third count beside them
    expect(cov).not.toHaveTextContent("68 found");
    // each read in the words of its filters and what it groups by
    const steps = screen.getByTestId("how-calculated-steps");
    expect(steps).toHaveTextContent("Read lots grouped by qc status and on hold (6 groups).");
    expect(steps).toHaveTextContent("Read lots where qc status is Quarantine or Rejected, or on hold (62 rows).");
  });

  it("lists each source numbered as the marker in the answer: its title opening it, why in one plain line, and where and when it was read", async () => {
    const user = userEvent.setup();
    const withSources: Answer = {
      ...answer,
      evidence: [
        { handle: "graph-mail://mbx-1/m1@v1", system: "Email", kind: "Email", title: "Lot on hold", when: "2026-12-04T10:00:00Z",
          opened: true, open_url: "/source?handle=x", external_url: null, no_link: "Copy from luis@petrasoap.com's Outlook, captured 4 Dec 2026; not in your mailbox. It opens here as captured.", backs: [], read_in: [] },
        { handle: "api://public.receipt_raw_material/12", system: "Portal", kind: "Lot", title: "Lot R-0433", opened: false,
          open_url: "/source?handle=lot-12", external_url: "https://www.plxcustomer.io/mrp/lots/12", external_label: "Open in Portal",
          backs: [{ text: "R-0433 SLES stock is −640.6 kg.", figures: ["R-0433", "-640.6"], sentence: "R-0433 SLES stock is **−640.6 kg**." }], read_in: [1] },
      ],
    };
    render(<AnswerCard turn={{ id: "t-src", question: "q", phase: "done", streamed: "", answer: withSources }} />);
    // the backed sentence carries its source's number; the source that backs something is first
    const mark = screen.getByTestId("cite-mark");
    expect(mark).toHaveTextContent("1");
    await user.click(mark);
    // a marker opens the panel
    const [lot, mail] = screen.getAllByTestId("answer-source");
    expect(lot).toHaveAttribute("data-n", "1");
    // the title is the link, with what it is beside it; no other link
    // the title opens the app's own record page; "Portal ↗" opens it in the Portal
    const links = [...lot.querySelectorAll("a")];
    expect(links.map((a) => [a.textContent, a.getAttribute("href")])).toEqual([
      ["Lot R-0433", "/source?handle=lot-12"], ["Portal \u2197", "https://www.plxcustomer.io/mrp/lots/12"]]);
    // why: one plain line, no quote marks, no bold, without the clause that only names it
    const why = lot.querySelector('[data-testid="answer-source-why"]')!;
    expect(why.textContent).toBe("R-0433 SLES stock is −640.6 kg.");
    expect(why.querySelector("strong, b, .font-semibold")).toBeNull();
    expect(lot.querySelector('[data-testid="answer-source-custody"]')).toHaveTextContent(/^Portal · lots · step 2 · read 5 Dec/);
    // a message: whose mailbox it came from, and that it backs nothing directly
    expect(mail.querySelector('[data-testid="answer-source-why"]')).toHaveTextContent("Read while answering; nothing in the answer is taken from it.");
    expect(mail.querySelector('[data-testid="answer-source-custody"]')).toHaveTextContent(/^Luis's Outlook · captured 4 Dec · not in your mailbox · Trail$/);
    expect(mail.querySelector("a")?.getAttribute("href")).toBe("/source?handle=x");
    // no link into Outlook for another person's mailbox: said why, never a dead link
    expect(mail.querySelector('[data-testid="answer-source-system"]')?.getAttribute("title")).toMatch(/^Copy from luis@/);
    expect(mail.querySelector('[data-testid="answer-source-system"]')?.tagName).toBe("SPAN");
    expect(screen.queryByText(/Backs:/)).toBeNull();
    // the mailbox note is the custody line, never said twice; a record with a link has no reason
    expect(mail.querySelector('[data-testid="answer-source-no-link"]')).toBeNull();
    expect(lot.querySelector('[data-testid="answer-source-no-link"]')).toBeNull();
    // its trail, opened: what its system and Workbench hold on record, then this answer's read
    getSource.mockResolvedValueOnce({ custody: ["Created in Portal on 30 Nov 2026", "Copied into Workbench on 30 Nov 2026, 1:33 PM ET; unchanged since"] });
    await user.click(lot.querySelector('[data-testid="answer-source-trail-toggle"]')!);
    const trail = await screen.findByTestId("answer-source-trail");
    await waitFor(() => expect(trail).toHaveTextContent("Copied into Workbench"));
    expect(getSource.mock.calls[0][0]).toBe("api://public.receipt_raw_material/12");
    expect([...trail.querySelectorAll("li")].map((l) => l.textContent)).toEqual([
      "Created in Portal on 30 Nov 2026",
      "Copied into Workbench on 30 Nov 2026, 1:33 PM ET; unchanged since",
      expect.stringMatching(/^Read for this answer on 5 Dec.* \(step 2\)$/),
    ]);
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
    await user.click(screen.getByTestId("provenance-toggle"));
    const [inv, chat] = screen.getAllByTestId("answer-source");
    expect(inv.querySelector('[data-testid="answer-source-no-link"]')?.textContent).toBe(sage);
    expect(chat.querySelector('[data-testid="answer-source-no-link"]')?.textContent).toBe(teams);
    expect(screen.getByTestId("answer-sources-left-out").textContent).toBe("2 machine files were read and aren't listed (cache and log files)");
  });

  it("says the machine files even when they were all it read, one in the singular", async () => {
    const user = userEvent.setup();
    render(<AnswerCard turn={{ id: "t-machine", question: "q", phase: "done", streamed: "", answer: { ...answer, evidence: [], sources_left_out: { count: 1, kinds: ["database"] } } }} />);
    const toggle = screen.queryByTestId("provenance-toggle");
    if (toggle) await user.click(toggle);
    expect(screen.getByTestId("answer-sources-left-out").textContent).toBe("1 machine file was read and isn't listed (database file)");
  });

  it("says one status with its dot, one source per email thread, records that read the same once, and the first 10 until Show all", async () => {
    const user = userEvent.setup();
    const mail = (n: number, title: string) => ({ handle: `graph-mail://mbx/m${n}`, system: "Email" as const, kind: "Email", title, opened: true,
      open_url: `/source?handle=m${n}`, thread: "conv-1", backs: [{ text: "Ross emailed PO#5482 on 24 Sep.", figures: ["PO#5482"] }], read_in: [] });
    const lot = (n: number) => ({ handle: `api://public.receipt_raw_material/${n}`, system: "Portal" as const, kind: "Lot", title: "Lot R-0433",
      opened: false, open_url: `/source?handle=lot-${n}`, external_url: `https://www.plxcustomer.io/mrp/lots/${n}`, external_label: "Open in Portal",
      backs: [{ text: "R-0433 SLES · −640.6 kg", figures: ["R-0433", "-640.6"] }], read_in: [1] });
    const records = Array.from({ length: 12 }, (_, i) => ({ handle: `api://public.lot/${i}`, system: "Portal" as const, kind: "Lot", title: `Lot L-${1000 + i}`, opened: false, backs: [], read_in: [] }));
    const many: Answer = {
      ...answer,
      // PO 5482 live chat: the second check repaired, the figure check still found figures no read holds
      check: { status: "repaired", claims: 1, seconds: 2, why: null, disagrees: [] },
      evidence: [lot(1), lot(2), lot(3), mail(1, "PO#5482"), mail(2, "Re: PO#5482"), ...records],
    };
    render(<AnswerCard turn={{ id: "t-many", question: "q", phase: "done", streamed: "", answer: many }} />);
    // the line under the answer counts the sources as the list does, every system named
    const coc = screen.getByTestId("chain-of-custody");
    expect(coc).toHaveTextContent(/14 sources\s*· Portal 13, Outlook 1\s*· 17 records and messages read/);
    // the summary above the answer counts them the same way (12-05: "Checked 53" over "49 sources")
    expect(document.body.textContent).toMatch(/Checked 14 sources/);
    expect(coc).not.toHaveTextContent(/more/);
    await user.click(screen.getByTestId("provenance-toggle"));
    // one status line, the honest one, with an amber dot
    const status = screen.getByTestId("answer-status");
    expect(status).toHaveAttribute("data-tone", "warn");
    expect(status.textContent).toBe("2 numbers aren't in any record read: 71.9, T-7866");
    expect(status).not.toHaveTextContent(/Verified|reconciled/);
    let shown = screen.getAllByTestId("answer-source");
    // the 3 receipts of one lot: one entry, each still opening
    expect(shown[0]).toHaveTextContent("Lot R-0433");
    expect([...shown[0].querySelectorAll("a")].map((a) => a.getAttribute("href"))).toEqual([
      "/source?handle=lot-1", "https://www.plxcustomer.io/mrp/lots/1", "/source?handle=lot-2", "/source?handle=lot-3"]);
    expect(shown[0]).toHaveTextContent("2 more records read the same: 2nd · 3rd");
    // the two messages of one thread: one entry
    expect(shown.filter((e) => /PO#5482/.test(e.textContent ?? ""))).toHaveLength(1);
    expect(shown[1]).toHaveTextContent("2 messages in the thread");
    // the first 10, then every one on "Show all N sources"
    expect(shown).toHaveLength(10);
    expect(screen.queryByText(/and \d+ more/)).toBeNull();
    await user.click(screen.getByTestId("answer-sources-all"));
    shown = screen.getAllByTestId("answer-source");
    expect(shown).toHaveLength(14);
    expect(screen.queryByTestId("answer-sources-all")).toBeNull();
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

  it("a check that found nothing missing keeps its tick, a worked-out figure is said, and a search not counted says more match", () => {
    expect(partLine({ reads: 1, found: 20, more: true })).toBe("20 read; more match");
    expect(partLine({ reads: 1, found: 20, matched: 20, more: false })).toBe("20 found");
    render(<AnswerCard turn={{ id: "t-ok", question: "q", phase: "done", streamed: "", answer: { ...answer, untraced: [],
      inspect: { status: "agrees", plain: "Checked: 3 figures match the rows read.", detail: [], seconds: 0, worked_out: [], not_found: [] } } }} />);
    expect(screen.getByTestId("provenance-toggle")).toHaveTextContent("Sources & verification");
  });

  it("only figures worked out from two values read: said once under a tick, never Needs review", async () => {
    const user = userEvent.setup();
    render(<AnswerCard turn={{ id: "t-w", question: "q", phase: "done", streamed: "", answer: { ...answer, untraced: ["91"],
      inspect: { status: "partial", plain: "Checked: 19 figures match the rows read; 1 figure worked out from other figures of the answer.", detail: [], seconds: 0, worked_out: ["91 = 150 \u2212 59"], not_found: [] } } }} />);
    expect(screen.getByTestId("provenance-toggle")).toHaveTextContent("Sources & verification");
    await user.click(screen.getByTestId("provenance-toggle"));
    expect(screen.queryByTestId("answer-status")).toBeNull();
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

  it("lists each fact found but not stated, and the form not kept, as needing review", () => {
    const answer: Answer = {
      ...base,
      inspect: {
        ...base.inspect!,
        coverage: "Coverage: 1 of 3 facts found for the 2 parts asked is not stated.",
        not_stated: ["Found but not stated: 701,688.25 (part 2: the USD total).", "Asked for “short” (at most 50 words): the answer is 120 words."],
      },
    };
    render(<AnswerCard turn={{ id: "t-cov", question: "q", phase: "done", streamed: "", answer }} />);
    expect(screen.getByTestId("simple-verification")).toHaveTextContent("Needs review");
    expect(screen.getByTestId("answer-coverage")).toHaveTextContent("Coverage: 1 of 3 facts found for the 2 parts asked is not stated.");
    const items = [...screen.getByTestId("answer-not-stated").querySelectorAll("li")].map((li) => li.textContent);
    expect(items).toEqual(["Found but not stated: 701,688.25 (part 2: the USD total).", "Asked for “short” (at most 50 words): the answer is 120 words."]);
  });

  it("says coverage was not recorded, never silently, and flags nothing for it", () => {
    const answer: Answer = {
      ...base,
      inspect: { ...base.inspect!, coverage: "Coverage not recorded: the answer listed no parts of the question to check.", not_stated: [] },
    };
    render(<AnswerCard turn={{ id: "t-cov2", question: "q", phase: "done", streamed: "", answer }} />);
    const panel = screen.getByTestId("simple-verification");
    expect(panel).not.toHaveTextContent("Needs review");
    expect(screen.getByTestId("answer-coverage")).toHaveTextContent("Coverage not recorded");
    expect(screen.queryByTestId("answer-not-stated")).toBeNull();
  });

  it("shows Why, Options and Also found under the answer, and the count of facts left in the panel", () => {
    const answer: Answer = {
      ...base,
      extras: {
        why: ["Two suppliers hold 80% of the open balance."],
        options: [{ option: "Pay North Co first.", tradeoff: "It clears the larger balance and delays South Ltd.", figures: ["12,400.00 CAD"] }],
        also_found: ["South Ltd has 3 invoices past due.", "No credit note is on record."],
        also_found_more: 2,
      },
    };
    render(<AnswerCard turn={{ id: "t-ex", question: "q", phase: "done", streamed: "", answer }} />);
    const box = screen.getByTestId("answer-extras");
    expect(screen.getByTestId("extras-why")).toHaveTextContent("Two suppliers hold 80% of the open balance.");
    const option = screen.getByTestId("extras-option");
    expect(option).toHaveTextContent("Pay North Co first.");
    expect(option).toHaveTextContent("delays South Ltd.");
    expect(option).toHaveTextContent("12,400.00 CAD");
    expect([...screen.getByTestId("extras-also-found").querySelectorAll("li")].map((li) => li.textContent)).toEqual([
      "South Ltd has 3 invoices past due.",
      "No credit note is on record.",
    ]);
    expect(screen.getByTestId("extras-more")).toHaveTextContent("2 more facts are under Needs review.");
    expect(box.compareDocumentPosition(screen.getByTestId("extras-more")) & Node.DOCUMENT_POSITION_CONTAINED_BY).toBeTruthy();
  });

  it("shows the answer's assumptions under it, even with no ledger", () => {
    const answer: Answer = {
      ...base,
      extras: { why: [], options: [], also_found: [], also_found_more: 0,
        assumptions: ["Revenue is the GL sales accounts' net credits for November (New York time).", "Credit notes are netted, not left out."] },
    };
    render(<AnswerCard turn={{ id: "t-as", question: "q", phase: "done", streamed: "", answer }} />);
    expect([...screen.getByTestId("extras-assumptions").querySelectorAll("li")].map((li) => li.textContent)).toEqual([
      "Revenue is the GL sales accounts' net credits for November (New York time).",
      "Credit notes are netted, not left out.",
    ]);
  });

  it("shows the notebook notes the session used, and a reader may say one holds", async () => {
    checkNote.mockResolvedValueOnce({ id: "nb-2", status: "confirmed" });
    const answer: Answer = {
      ...base,
      extras: { why: [], options: [], also_found: [], also_found_more: 0, notes: [
        { id: "nb-1", text: "Sage keeps only the outstanding amount on a PO header.", status: "confirmed", used: "read", can_check: false },
        { id: "nb-2", text: "Credit notes keyed in AR have no GL posting.", status: "candidate", used: "added", can_check: true },
      ] },
    };
    render(<AnswerCard turn={{ id: "t-nb", question: "q", phase: "done", streamed: "", answer }} />);
    const lines = screen.getAllByTestId("extras-note");
    expect(lines.map((li) => li.querySelector("span")?.textContent)).toEqual([
      "Sage keeps only the outstanding amount on a PO header.", "Credit notes keyed in AR have no GL posting."]);
    expect(lines[0].querySelector("button")).toBeNull();   // confirmed: nothing to say
    await userEvent.click(screen.getByRole("button", { name: "Holds" }));
    expect(checkNote).toHaveBeenCalledWith("nb-2", { holds: true });
    await waitFor(() => expect(screen.getAllByTestId("extras-note-status")[1].textContent).toBe("(confirmed, added)"));
    expect(screen.queryByRole("button", { name: "Holds" })).toBeNull();
  });

  it("shows nothing when the answer has no extras", () => {
    render(<AnswerCard turn={{ id: "t-ex2", question: "q", phase: "done", streamed: "", answer: { ...base, extras: { why: [], options: [], also_found: [], also_found_more: 0 } } }} />);
    expect(screen.queryByTestId("answer-extras")).toBeNull();
  });
});
