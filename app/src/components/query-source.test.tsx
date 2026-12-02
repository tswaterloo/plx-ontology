import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { SourceView } from "@/lib/types";

const getSource = vi.fn();
vi.mock("@/lib/api", () => ({ getSource: (...a: unknown[]) => getSource(...a) }));
vi.mock("@/components/auth", () => ({ useAuth: () => ({ state: { status: "signed-out" } }) }));
vi.mock("@/components/shell-access", () => ({ isOpsReader: () => false }));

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
