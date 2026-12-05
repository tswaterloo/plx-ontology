import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Answer, MeasureInfo } from "@/lib/types";

const saveInsight = vi.fn(async (body: unknown) => ({ id: "s1", ...(body as object) }));
vi.mock("@/lib/api", () => ({ saveInsight: (b: unknown) => saveInsight(b) }));

import { AnswerBasis, answerBasis, pinOfAnswer } from "./answer-basis";
import { GenieOneBar } from "./genie-one-bar";
import { DEEP_QUESTIONS, SAMPLE_GROUPS, firstGroup } from "./sample-questions";

type Cited = NonNullable<Answer["cited"]>[number];
const revenue = { id: "revenue", name: "Revenue invoiced", definition: "Net line revenue on posted sales invoices.", owner: "Finance", version: "v1", period: "2026-11 (2026-11-01 to 2026-11-30) by invoice_date" };
const measureTable: Cited = {
  about: "sales invoice lines",
  columns: ["revenue_currency", "value", "row_count", "unread_cells"],
  rows: [["CAD", "821661.03", "900", "0"], ["USD", "490964.95", "100", "0"]],
  records: 2,
  as_of: null,
  query: "SELECT revenue_currency, sum(revenue) AS value FROM sales_invoice_lines GROUP BY 1",
  measure: revenue,
};
const customTable: Cited = {
  about: "purchase order lines",
  columns: ["po_number", "supplier", "unit_price"],
  rows: [["PO1", "Supplier A", "1945.75"]],
  records: 1,
  as_of: null,
  query: "SELECT po_number, supplier, unit_price FROM purchase_order_lines",
  work: { views: ["purchase_order_lines"], filters: [], more_filters: 0 },
};
const searchHits: Cited = { about: "mail, Teams and documents", columns: ["subject"], rows: [["Re: PO"]], records: 1, as_of: null };
const info = (id: string, checked?: MeasureInfo["checked"]): MeasureInfo =>
  ({ id, name: id, definition: "", owner: "", unit: "money", source: "", dimensions: [], period: "", checked }) as MeasureInfo;
const trusted = { status: "trusted" as const, why: "Matched the database in the last nightly check.", checked_at: "2026-12-02T06:20:00Z" };
const differs = { status: "not_verified" as const, why: "In the last nightly check 1 of 2 of its figures differed from the database; it is marked trusted again once a check matches.", checked_at: "2026-12-02T06:20:00Z" };

afterEach(() => {
  saveInsight.mockClear();
  localStorage.clear();
});

describe("answerBasis: Trusted only on a governed measure the nightly check vouches for", () => {
  it("is trusted when every figure table is a measure whose check matched", () => {
    const b = answerBasis({ cited: [measureTable, searchHits] }, [info("revenue", trusted)]);
    expect(b).toMatchObject({ kind: "measure", trusted: true });
    expect(b.measures[0].period).toContain("2026-11");
  });

  it("is not verified when the measure's check differed, is missing, or the catalogue lacks it", () => {
    expect(answerBasis({ cited: [measureTable] }, [info("revenue", differs)])).toMatchObject({ trusted: false, why: expect.stringContaining("differed") });
    expect(answerBasis({ cited: [measureTable] }, [info("revenue")])).toMatchObject({ trusted: false, why: expect.stringContaining("not available") });
    expect(answerBasis({ cited: [measureTable] }, [])).toMatchObject({ trusted: false });
  });

  it("says a custom query is a fallback, and a mix of measure and custom query is not trusted", () => {
    expect(answerBasis({ cited: [customTable] }, [info("revenue", trusted)])).toMatchObject({ kind: "custom", trusted: false, why: expect.stringContaining("custom query") });
    expect(answerBasis({ cited: [measureTable, customTable] }, [info("revenue", trusted)])).toMatchObject({ kind: "mixed", trusted: false });
  });

  it("has nothing to say for an answer that read no figures (mail or documents only)", () => {
    expect(answerBasis({ cited: [searchHits] }, []).kind).toBe("none");
    expect(answerBasis({ cited: null }, []).kind).toBe("none");
  });
});

describe("pinOfAnswer: a sensible default chart from the answer's own table", () => {
  it("a measure split by currency is a figure tile per currency, never added up", () => {
    expect(pinOfAnswer({ cited: [customTable, measureTable] })).toMatchObject({ table: measureTable, spec: { kind: "kpi", y: ["value"], facet: "revenue_currency" } });
  });

  it("a month column gives a line, a name column a bar; internal columns are never drawn", () => {
    const byMonth = { ...measureTable, columns: ["month", "revenue_currency", "value", "row_count"], rows: [["2026-10-01", "CAD", "1", "3"], ["2026-11-01", "CAD", "2", "4"]] };
    expect(pinOfAnswer({ cited: [byMonth] })?.spec).toEqual({ kind: "line", x: "month", y: ["value"], split: "revenue_currency" });
    expect(pinOfAnswer({ cited: [customTable] })?.spec).toEqual({ kind: "bar", x: "po_number", y: ["unit_price"] });
  });

  it("nothing to pin without a statement or a number", () => {
    expect(pinOfAnswer({ cited: [searchHits] })).toBeNull();
    expect(pinOfAnswer({ cited: [{ ...customTable, columns: ["po_number"], rows: [["PO1"]] }] })).toBeNull();
  });
});

describe("AnswerBasis on an Insights answer", () => {
  const answer = { cited: [measureTable], charts: [] } as unknown as Answer;

  it("shows Trusted, the definition and time window; SQL only for Advanced readers; pins to My charts", async () => {
    const { rerender } = render(<AnswerBasis answer={answer} question="What were our sales last month?" measures={[info("revenue", trusted)]} advanced={false} />);
    expect(screen.getByTestId("answer-trusted")).toBeTruthy();
    expect(screen.getByTestId("answer-how")).toHaveTextContent("Time window: 2026-11");
    expect(screen.queryByTestId("answer-sql")).toBeNull();
    rerender(<AnswerBasis answer={answer} question="What were our sales last month?" measures={[info("revenue", trusted)]} advanced />);
    expect(screen.getByTestId("answer-sql")).toHaveTextContent("SELECT revenue_currency");
    fireEvent.click(screen.getByTestId("answer-pin"));
    await waitFor(() => expect(screen.getByTestId("answer-pinned")).toBeTruthy());
    expect(saveInsight.mock.calls[0][0]).toMatchObject({ sql: measureTable.query, chart: { kind: "kpi", facet: "revenue_currency" } });
  });

  it("shows Not yet checked with the custom-query fallback said", () => {
    render(<AnswerBasis answer={{ cited: [customTable], charts: [] } as unknown as Answer} question="q" measures={[]} advanced={false} />);
    // the same wording as the cards and How it's calculated (owner 12-02: one wording)
    expect(screen.getByTestId("answer-not-verified")).toHaveTextContent("Not yet checked");
    expect(screen.queryByTestId("answer-trusted")).toBeNull();
    expect(screen.getByTestId("answer-custom-query")).toHaveTextContent("purchase order lines");
  });
});

describe("The question box: one box, one Deep switch, sample questions by team", () => {
  it("opens on the reader's team with no filler line, and sends a sample as the plain ask or as Deep", () => {
    const onSubmit = vi.fn();
    const onMode = vi.fn();
    const { unmount } = render(<GenieOneBar mode="chat" onModeChange={onMode} onSubmitPrompt={onSubmit} roles={["quality"]} />);
    // 12-05 owner: no explanatory line under the plain box (the Deep switch says what Deep does)
    expect(screen.queryByTestId("genie-mode-hint")).toBeNull();
    expect(screen.getByTestId("samples-quality")).toHaveAttribute("aria-selected", "true");
    const first = SAMPLE_GROUPS.find((g) => g.id === "quality")!.questions[0];
    fireEvent.click(screen.getByText(first));
    expect(onSubmit).toHaveBeenCalledWith(first, "chat");
    // typed question: sent once, box cleared
    fireEvent.change(screen.getByTestId("genie-one-input"), { target: { value: "  open orders by customer " } });
    fireEvent.click(screen.getByTestId("genie-one-submit"));
    expect(onSubmit).toHaveBeenLastCalledWith("open orders by customer", "chat");
    expect((screen.getByTestId("genie-one-input") as HTMLInputElement).value).toBe("");
    // an empty box sends nothing
    expect(screen.getByTestId("genie-one-submit")).toBeDisabled();
    fireEvent.click(screen.getByTestId("genie-deep-switch"));
    expect(onMode).toHaveBeenCalledWith("agent");
    unmount();
    render(<GenieOneBar mode="agent" onModeChange={onMode} onSubmitPrompt={onSubmit} />);
    expect(screen.queryByTestId("samples-quality")).toBeNull();
    fireEvent.click(screen.getByText(DEEP_QUESTIONS[0]));
    expect(onSubmit).toHaveBeenLastCalledWith(DEEP_QUESTIONS[0], "agent");
  });

  it("text put in from a card's Ask about this lands in the box for the person to finish, not sent", () => {
    const onSubmit = vi.fn();
    const { rerender } = render(<GenieOneBar mode="chat" onModeChange={vi.fn()} onSubmitPrompt={onSubmit} />);
    rerender(<GenieOneBar mode="chat" onModeChange={vi.fn()} onSubmitPrompt={onSubmit} seed={{ id: 1, text: 'About the "Revenue invoiced" chart: ' }} />);
    const box = screen.getByTestId("genie-one-input") as HTMLInputElement;
    expect(box.value).toBe('About the "Revenue invoiced" chart: ');
    expect(document.activeElement).toBe(box);
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("four questions per team; the owner and readers with no known role start on Leadership", () => {
    for (const g of SAMPLE_GROUPS) expect(g.questions).toHaveLength(4);
    expect(firstGroup([], true).id).toBe("leadership");
    expect(firstGroup(undefined, false).id).toBe("leadership");
    expect(firstGroup(["purchasing"], false).id).toBe("purchasing");
    // Non-Finance roles & View-As hints default to the viewer's own department instead of Leadership (P1-4)
    expect(firstGroup(["Operations / Shipping"], false).id).toBe("customer_service");
    expect(firstGroup(undefined, undefined, { homeBasis: "work", itemIds: ["measure_late_purchase_orders", "supplier_lead_time"] }).id).toBe("purchasing");
    expect(firstGroup(undefined, undefined, { homeBasis: "work", itemIds: ["measure_open_orders", "measure_late_orders"] }).id).toBe("customer_service");
    expect(firstGroup(undefined, undefined, { homeBasis: "work", itemIds: ["measure_batches_on_hold", "complaints_latest"] }).id).toBe("quality");
    expect(firstGroup(undefined, undefined, { homeBasis: "company", itemIds: ["measure_revenue"] }).id).toBe("leadership");
  });
});
