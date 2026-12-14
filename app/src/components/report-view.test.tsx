import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

vi.mock("@/components/answer-chart", () => ({
  AnswerCharts: ({ charts }: { charts: { title: string }[] }) => (
    <div data-testid="answer-charts">{charts.map((c) => c.title).join(",")}</div>
  ),
}));

import { DesignedReport, REPORT_FIRST_ROWS, ReportView, fixed, shownCell } from "./report-view";
import type { InstructReport } from "@/lib/api";

function report(rows: number): InstructReport {
  return {
    file_id: "f_" + "a".repeat(24),
    name: "Robertet AP.xlsx",
    kind: "xlsx",
    download_url: "/api/instruct/files/f_" + "a".repeat(24),
    title: "Robertet AP",
    subtitle: "",
    as_of: "2026-12-04",
    figures: [{ label: "Total paid", value: "5677.75", type: "money", currency: "USD", note: "All paid" }],
    notes: [{ text: "Two invoices are Sidia's own.", heading: false }],
    sections: [
      {
        name: "Invoices",
        title: "Robertet invoices",
        note: "From Sage",
        columns: [
          { name: "Invoice", type: "id" },
          { name: "Date", type: "date" },
          { name: "Amount", type: "money", currency: "USD" },
          { name: "Original", type: "link" },
        ],
        rows: Array.from({ length: rows }, (_, i) => [
          `50990${i}`,
          "2025-07-16",
          "1234567.5",
          i === 0 ? { text: "PDF", url: "https://example.sharepoint.com/a.pdf" } : null,
        ]),
        totals: { "2": "1234567.50" },
        totals_note: "",
      },
    ],
    charts: [{ title: "Amount by invoice" }],
    sources: [{ item: "Robertet invoices", records: String(rows), as_of: "2026-12-04", measure: "", statement: "SELECT 1" }],
  };
}

describe("report page formatting", () => {
  it("formats decimal text exactly, without a float", () => {
    expect(fixed("1234567.5", 2)).toBe("1,234,567.50");
    expect(fixed("0.125", 2)).toBe("0.13");
    expect(fixed("-9999.995", 2)).toBe("-10,000.00");
    expect(fixed("12345678901234567.89", 2)).toBe("12,345,678,901,234,567.89");
    expect(fixed("0.001", 2)).toBe("0.00");
  });

  it("shows a cell from its column's type: ids as written, dates as 16 Jul 2025", () => {
    expect(shownCell("0042", { type: "id" })).toBe("0042");
    expect(shownCell("2025-07-16", { type: "date" })).toBe("16 Jul 2025");
    expect(shownCell("0.125", { type: "percent" })).toBe("12.5%");
    expect(shownCell("11000", { type: "integer" })).toBe("11,000");
    expect(shownCell(null, { type: "money" })).toBe("");
    expect(shownCell("not a number", { type: "money" })).toBe("not a number");
  });
});

describe("ReportView", () => {
  it("draws the figures, the table with its total, the chart and the sources", () => {
    render(<ReportView report={report(3)} />);
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Robertet AP");
    expect(screen.getByText("Data as of 4 Dec 2026")).toBeInTheDocument();
    const fig = screen.getByTestId("report-figure");
    expect(fig).toHaveTextContent("5,677.75");
    expect(fig).toHaveTextContent("USD");
    const section = screen.getByTestId("report-section");
    expect(within(section).getByText("Amount (USD)")).toBeInTheDocument();
    expect(within(section).getAllByText("1,234,567.50")).toHaveLength(4); // 3 rows + total
    expect(within(screen.getByTestId("report-total")).getByText("Total")).toBeInTheDocument();
    expect(within(section).getByRole("link", { name: "PDF" })).toHaveAttribute("href", "https://example.sharepoint.com/a.pdf");
    expect(screen.getByTestId("answer-charts")).toHaveTextContent("Amount by invoice");
    expect(screen.getByTestId("report-sources")).not.toHaveTextContent("SELECT 1");
    expect(screen.getByRole("button", { name: "Print or save as PDF" })).toBeInTheDocument();
  });

  it("reaches every row: the first rows, then all of them on Show all", () => {
    const n = REPORT_FIRST_ROWS + 60;
    render(<ReportView report={report(n)} />);
    const section = screen.getByTestId("report-section");
    expect(section.querySelectorAll("tbody tr")).toHaveLength(REPORT_FIRST_ROWS);
    fireEvent.click(screen.getByRole("button", { name: `Show all ${n} rows` }));
    expect(section.querySelectorAll("tbody tr")).toHaveLength(n);
  });

  it("never links to anything but a web original", () => {
    const r = report(1);
    r.sections[0].rows[0][3] = { text: "bad", url: "javascript:alert(1)" };
    render(<ReportView report={r} />);
    expect(screen.queryByRole("link", { name: "bad" })).toBeNull();
    expect(screen.getByText("bad")).toBeInTheDocument();
  });
});

describe("the answer's link to a file's report page", () => {
  it("opens only a made file's report, under Ask", async () => {
    const { reportHref } = await import("./simple-answer");
    expect(reportHref("/api/instruct/files/f_" + "b".repeat(24))).toBe("/ask/report/f_" + "b".repeat(24));
    expect(reportHref("/api/instruct/files/f_" + "b".repeat(24) + "/preview")).toBeNull();
    expect(reportHref("https://evil.example/api/instruct/files/f_" + "b".repeat(24))).toBeNull();
  });
});

describe("printing the report", () => {
  it("prints the report alone and puts the page back after", () => {
    const { container } = render(
      <div id="shell" style={{ height: "100vh", overflow: "hidden" }}>
        <nav data-testid="side">Menu</nav>
        <main id="pane" style={{ height: "100vh" }}>
          <ReportView report={report(1)} />
        </main>
      </div>,
    );
    const shell = container.querySelector("#shell") as HTMLElement;
    const side = screen.getByTestId("side");
    window.dispatchEvent(new Event("beforeprint"));
    expect(shell.style.getPropertyValue("overflow")).toBe("visible");
    expect(shell.style.getPropertyValue("height")).toBe("auto");
    expect(side.style.getPropertyValue("display")).toBe("none");
    window.dispatchEvent(new Event("afterprint"));
    expect(shell.style.getPropertyValue("overflow")).toBe("hidden");
    expect(shell.style.getPropertyValue("height")).toBe("100vh");
    expect(side.getAttribute("style")).toBeNull();
  });
});

describe("a designed report", () => {
  it("frames the server's page with no script allowed, and only from the app's own address", () => {
    const base = { ...report(1), page_url: "/api/instruct/files/f_0123456789abcdef01234567/report.html" };
    const { container, rerender } = render(<DesignedReport report={base} />);
    const frame = container.querySelector("iframe")!;
    expect(frame.getAttribute("src")).toBe(base.page_url);
    expect(frame.getAttribute("sandbox")).not.toMatch(/allow-scripts/);
    rerender(<DesignedReport report={{ ...base, page_url: "javascript:alert(1)" }} />);
    expect(container.querySelector("iframe")!.getAttribute("src")).toBeNull();
  });

  it("shows the page as paper: A4 wide, centred, with room round it (live 12-06: flush left)", () => {
    const base = { ...report(1), page_url: "/api/instruct/files/f_0123456789abcdef01234567/report.html" };
    render(<DesignedReport report={base} />);
    const paper = screen.getByTestId("report-paper");
    expect(paper.querySelector("iframe")).not.toBeNull();
    expect(paper.className).toMatch(/mx-auto/);
    expect(paper.className).toMatch(/max-w-\[210mm\]/);
    expect(screen.getByTestId("report-desk").className).toMatch(/px-/);
  });
});
