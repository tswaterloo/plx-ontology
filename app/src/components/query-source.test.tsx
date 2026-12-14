import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { SourceView } from "@/lib/types";

const getSource = vi.fn();
vi.mock("@/lib/api", () => ({ getSource: (...a: unknown[]) => getSource(...a) }));
const auth = vi.hoisted(() => ({ advanced: false }));
vi.mock("@/components/auth", () => ({ useAuth: () => ({ state: auth.advanced ? { status: "signed-in", me: { ops_reader: true } } : { status: "signed-out" } }) }));
vi.mock("@/components/shell-access", () => ({ isOpsReader: (me: { ops_reader?: boolean } | null | undefined) => !!me?.ops_reader }));

import { QuerySource } from "./query-source";

const doc = (n: number) => ({
  handle: `api://sage.oe_invoice_header/${n}`,
  label: `IN${n}`,
  cells: [`IN${n}`, "2026-09-01", "Stoney Creek YMCa", "10.00", "CAD", "3"],
  open_url: `/source?handle=api%3A%2F%2Fsage.oe_invoice_header%2F${n}`,
});
const grouped = {
  about: "sales invoice lines",
  reads: ["Sage 300 sales invoice lines"],
  conditions: [],
  grouped_by: [],
  systems: ["Sage"],
  answered_at: "2026-12-02T15:00:00+00:00",
  rows_from: "answer",
  columns: ["revenue_currency", "value"],
  rows: [["CAD", "30.00"]],
  row_count: 1,
  records_columns: ["invoice_number", "invoice_date", "customer", "revenue", "revenue_currency", "lines"],
  records: [doc(1), doc(2), doc(3)],
  records_total: 3,
  records_lines: 9,
  records_group: "invoice",
  records_by_line: false,
  records_next: null,
} as unknown as NonNullable<SourceView["query"]>;
const view = { handle: "sql://x", system: "Sage", label: "How this figure was worked out", kind: "text", query: grouped } as unknown as SourceView;

describe("a calculation's records behind it", () => {
  beforeEach(() => getSource.mockReset());

  it("a saved row shows fields without claiming a calculation, count or underlying records", () => {
    const single = {
      ...view, handle: "sql://" + "ab".repeat(10) + "#saved=0.5." + "c".repeat(64),
      query: { ...grouped, about: "Saved query row", columns: ["item", "amount", "amount_currency", "handle"],
        rows: [["Cartons", "120", "CAD", "internal-only"]], row_count: 1 },
    };
    render(<QuerySource view={single} below={<button>Return</button>} />);
    expect(screen.getByTestId("saved-row-fields")).toHaveTextContent("Cartons");
    expect(screen.getByTestId("saved-row-fields")).toHaveTextContent("CAD");
    expect(screen.queryByText("internal-only")).toBeNull();
    expect(screen.queryByTestId("query-how")).toBeNull();
    expect(screen.queryByTestId("query-records")).toBeNull();
    expect(screen.getByRole("button", { name: "Return" })).toBeInTheDocument();
  });

  it("does not present an ambiguous result as a single row", () => {
    const single = {
      ...view, handle: "sql://" + "ab".repeat(10) + "#saved=0.5." + "c".repeat(64),
      query: { ...grouped, rows: [["CAD", "30"], ["CAD", "200"]] },
    };
    render(<QuerySource view={single} />);
    expect(screen.queryByTestId("saved-row-fields")).toBeNull();
    expect(screen.getByRole("status")).toHaveTextContent("isn’t available");
  });

  it("lists one row per document with its line count, each opening the document, and names both counts", () => {
    render(<QuerySource view={view} />);
    expect(screen.getByRole("heading", { name: "Records behind it (3 invoices, 9 lines)" })).toBeTruthy();
    const rows = screen.getAllByTestId("query-record");
    expect(rows).toHaveLength(3);
    expect(rows[0]).toHaveTextContent("IN1");
    expect(rows[0]).toHaveTextContent("Stoney Creek YMCa");
    expect(screen.getByRole("link", { name: "IN2" }).getAttribute("href")).toContain("sage.oe_invoice_header%2F2");
    expect(screen.getByRole("columnheader", { name: "Lines" })).toBeTruthy();
  });

  it("shows each line on request, reading the lines, and goes back to documents", async () => {
    const lines = { ...grouped, records_by_line: true, records_total: 9, records_columns: ["invoice_number", "revenue"], records: [doc(1), doc(1), doc(1)], records_next: 3 };
    getSource.mockResolvedValueOnce({ ...view, query: lines });
    render(<QuerySource view={view} />);
    fireEvent.click(screen.getByTestId("query-records-mode"));
    await waitFor(() => expect(screen.getByRole("heading", { name: "Records behind it (9 lines)" })).toBeTruthy());
    expect(getSource).toHaveBeenCalledWith("sql://x", 0, undefined, false, true);
    expect(screen.getAllByTestId("query-record")).toHaveLength(3);
    expect(screen.getByTestId("query-records-more")).toHaveTextContent("3 of 9 shown");
    getSource.mockResolvedValueOnce({ ...view, query: { ...lines, records: [doc(4)], records_next: null } });
    fireEvent.click(screen.getByTestId("query-records-more"));
    await waitFor(() => expect(screen.getAllByTestId("query-record")).toHaveLength(4));
    expect(getSource).toHaveBeenLastCalledWith("sql://x", 3, undefined, false, true);
    getSource.mockResolvedValueOnce(view);
    fireEvent.click(screen.getByTestId("query-records-mode"));
    await waitFor(() => expect(screen.getByRole("heading", { name: "Records behind it (3 invoices, 9 lines)" })).toBeTruthy());
  });

  it("a view whose rows are not lines of documents has no grouping to switch", () => {
    const flat = { ...grouped, records_group: undefined, records_lines: 3 } as typeof grouped;
    render(<QuerySource view={{ ...view, query: flat }} />);
    expect(screen.queryByTestId("query-records-mode")).toBeNull();
    expect(screen.getByRole("heading", { name: "Records behind it (3)" })).toBeTruthy();
  });
});

describe("the rows page reads as a page, never raw", () => {
  it("shows flags as yes/no, dates as days, money with its currency, and drops control characters", async () => {
    const { shownCell } = await import("./query-source");
    const cols = ["lot_number", "on_hold", "received_date", "total", "total_currency"];
    const row = ["\u001bNA", "True", "2026-10-30", "4948.93", "CAD"];
    expect(shownCell(row[0], cols[0], row, cols)).toBe("NA");
    expect(shownCell(row[1], cols[1], row, cols)).toBe("Yes");
    expect(shownCell("False", cols[1], row, cols)).toBe("No");
    expect(shownCell(row[2], cols[2], row, cols)).toBe("30 Oct 2026");
    expect(shownCell(row[3], cols[3], row, cols)).toBe("4,948.93 CAD");
  });
});

describe("the statement behind a calculation", () => {
  beforeEach(() => { getSource.mockReset(); auth.advanced = false; });
  const withSql = { ...view, query: { ...grouped, statement: "SELECT sum(revenue) FROM biz.sales_invoice_lines" } } as unknown as SourceView;

  it("is shown to an Advanced reader only, as main had it", () => {
    const { unmount } = render(<QuerySource view={withSql} />);
    expect(screen.queryByTestId("query-sql")).toBeNull();
    unmount();
    auth.advanced = true;
    render(<QuerySource view={withSql} />);
    expect(screen.getByTestId("query-sql").textContent).toContain("SELECT sum(revenue)");
  });
});
