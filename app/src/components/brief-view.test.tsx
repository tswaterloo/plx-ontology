import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { clearAskPort, peekAskPort } from "@/lib/ask-port";
import type { Brief } from "@/lib/types";
import { BriefView, deltaText, figureText, isGenericBriefTitle, mondayBefore, resolveBriefTitle, signedDelta } from "./brief-view";

const brief = (over: Partial<Brief> = {}): Brief => ({
  kind: "weekly",
  title: "Weekly review, week of 2099-01-05",
  as_of: "2099-01-12",
  basis: "Counted from the records you may read.",
  sections: [
    { key: "figures", title: "This week", state: "shown", rows: [], more: 0, figures: [
      { label: "Orders booked", value: "12", unit: "records", previous: "9", delta: "+3", sources: [] },
      { label: "Invoiced (CAD)", value: "1200.50", unit: "money", currency: "CAD", sources: [] },
      { label: "Shipped on time", value: null, unit: "percent", sources: [] },
    ] },
    { key: "cash", title: "Cash position", state: "finance_marked", rows: [], more: 0, figures: [] },
    { key: "late_pos", title: "Late purchase orders", state: "shown", more: 4, figures: [], rows: [
      { label: "Late purchase order", detail: "PO 1 is 3 days late", sources: [] },
    ] },
  ],
  ...over,
});

describe("brief view", () => {
  it("a section with every row elsewhere links them all: Show all N", () => {
    const b = brief();
    const late = b.sections.find((x) => x.key === "late_pos")!;
    render(<BriefView brief={{ ...b, sections: [{ ...late, more_href: "/late" }] }} eyebrow="Weekly review" />);
    const link = screen.getByTestId("brief-more");
    expect(link.getAttribute("href")).toBe("/late");
    expect(link).toHaveTextContent(`Show all ${4 + (late.rows ?? []).length}`);
  });

  it("shows each figure in its unit, a finance-marked section without values, and visible counts only", () => {
    render(<BriefView brief={brief()} eyebrow="Weekly review" />);
    expect(screen.getByText("12")).toBeTruthy();
    expect(screen.getByText("+3 vs 9 the week before")).toBeTruthy();
    expect(screen.getByText("Not read")).toBeTruthy();
    expect(screen.getByText(/Finance-marked/)).toBeTruthy();
    expect(screen.getByText("4 more not listed.")).toBeTruthy();   // a section with nowhere to open them says so
  });

  it("says an unread or finance-only section once, keeping 'may still have items', with dates in words", () => {
    render(
      <BriefView
        brief={brief({
          sections: [
            { key: "slips", title: "Top slips", state: "unread", rows: [], more: 0, figures: [], note: "Your alert list could not be read, so nothing is shown here; this section may still have items." },
            { key: "cash", title: "Cash", state: "finance_marked", rows: [], more: 0, figures: [], note: "Finance-marked: shown only to readers who hold finance." },
            { key: "trend", title: "Trend", state: "unread", rows: [], more: 0, figures: [], note: "Week of 2099-01-05 to 2099-01-11." },
          ],
        })}
      />,
    );
    expect(screen.getAllByText(/may still have items/)).toHaveLength(2); // the slips note once, the trend's empty line
    expect(screen.getAllByText(/Finance-marked/)).toHaveLength(1);
    expect(screen.getByRole("heading", { level: 1 })).not.toHaveTextContent("2099-01-05");
    expect(screen.getByText(/^Week of 5 Jan/)).toBeTruthy();
  });

  it("says a reason shared by sections in a row once, then points at it; a missing figure says so once", () => {
    const why = "Your alert list could not be read, so nothing is shown here; this section may still have items.";
    render(
      <BriefView
        brief={brief({
          when: "2099-01-05",
          title: "Weekly review, week of 2099-01-05",
          sections: [
            { key: "figs", title: "This week", state: "partial", rows: [], more: 0, figures: [{ label: "Orders booked", value: null, unit: "records", note: "could not be read", sources: [] }] },
            { key: "late", title: "Late", state: "unread", rows: [], more: 0, figures: [], note: why },
            { key: "slips", title: "Top slips", state: "unread", rows: [], more: 0, figures: [], note: why },
            { key: "alerts", title: "Top alerts", state: "unread", rows: [], more: 0, figures: [], note: why },
            { key: "cash", title: "Cash", state: "finance_marked", rows: [], more: 0, figures: [], note: "Finance-marked: shown only to readers who hold finance." },
            { key: "margin", title: "Margin", state: "finance_marked", rows: [], more: 0, figures: [], note: "Finance-marked: shown only to readers who hold finance." },
          ],
        })}
      />,
    );
    expect(screen.getAllByText(why)).toHaveLength(1);
    expect(screen.getAllByText("Not read either, for the same reason.")).toHaveLength(2);
    expect(screen.getAllByText(/^Finance-marked/)).toHaveLength(2);
    expect(screen.getByTestId("brief-section-margin")).toHaveTextContent(/^MarginFinance-marked too\.$/);
    expect(screen.getByTestId("brief-figure")).toHaveTextContent(/^Orders bookedNot read$/);
    // the week's date is in the title, so the line under it gives only when it was read
    expect(screen.getByTestId("brief").textContent).not.toMatch(/5 Jan 2099 · read/);
  });

  it("folds every section with nothing in it into one line, keeping every held-back one", () => {
    render(
      <BriefView
        brief={brief({
          sections: [
            { key: "points", title: "Suggested talking points", state: "empty", rows: [], more: 0, figures: [], note: "Drawn from the lines below." },
            { key: "late", title: "Late items and alerts", state: "shown", rows: [], more: 0, figures: [] },
            { key: "cash", title: "Cash", state: "finance_marked", rows: [], more: 0, figures: [], note: "Finance-marked: shown only to readers who hold finance." },
            { key: "quality", title: "Quality issues", state: "empty", rows: [], more: 0, figures: [] },
            { key: "notes", title: "Last meeting", state: "shown", more: 0, figures: [], rows: [{ label: "Action item", detail: "Send the proposal", sources: [] }] },
          ],
        })}
      />,
    );
    // a section with nothing in it folds into the one line even when it has a description
    expect(screen.getByTestId("brief-quiet")).toHaveTextContent("Nothing yet under Suggested talking points, Late items and alerts or Quality issues.");
    expect(screen.queryByTestId("brief-section-late")).toBeNull();
    expect(screen.queryByTestId("brief-section-points")).toBeNull();
    expect(screen.getByTestId("brief-section-cash")).toHaveTextContent(/Finance-marked/);
    expect(screen.getByTestId("brief-section-notes")).toHaveTextContent("Send the proposal");
  });

  it("says a brief with nothing at all in one line", () => {
    render(<BriefView brief={brief({ sections: [{ key: "late", title: "Late items", state: "empty", rows: [], more: 0, figures: [] }] })} />);
    expect(screen.getByTestId("brief-quiet")).toHaveTextContent("Nothing yet under Late items.");
    expect(screen.queryByTestId("brief-section-late")).toBeNull();
  });

  it("shows honest 'Too few dates' instead of 'Not read' when on-time % is gated for low coverage", () => {
    const coverageNote = "Not shown as a percentage: only 30 of 100 shipments have a required date to judge them by (16 on time, 14 late)";
    expect(figureText({ value: null, unit: "percent", currency: null, note: coverageNote })).toBe("Too few dates");
    expect(figureText({ value: null, unit: "percent", currency: null, note: "could not be read" })).toBe("Not read");
    render(
      <BriefView
        brief={brief({
          sections: [
            {
              key: "figures",
              title: "This week",
              state: "shown",
              rows: [],
              more: 0,
              figures: [{ label: "Shipped on time", value: null, unit: "percent", note: coverageNote, sources: [] }],
            },
          ],
        })}
      />,
    );
    expect(screen.getByText("Too few dates")).toBeTruthy();
    expect(screen.queryByText("Not read")).toBeNull();
    expect(screen.getByText(coverageNote)).toBeTruthy();
  });

  it("words percents, money and the week picker's Mondays", () => {
    expect(figureText({ value: "92.5", unit: "percent", currency: null })).toBe("92.5%");
    expect(deltaText({ delta: "-2.5", previous: "95.0", unit: "percent", currency: null })).toBe("-2.5 pts vs 95.0% the week before");
    expect(deltaText({ delta: null, previous: "1", unit: "records", currency: null })).toBeNull();
    // a change is written like its figure: money with its currency and separators, never "+164734.39"
    expect(signedDelta({ delta: "164734.39", unit: "money", currency: "CAD" })).toMatch(/^\+\$164,734\.39/);
    expect(signedDelta({ delta: "-17", unit: "records", currency: null })).toBe("−17");
    expect(signedDelta({ delta: "1200", unit: "records", currency: null })).toBe("+1,200");
    expect(signedDelta({ delta: "-1", unit: "percent", currency: null })).toBe("−1 pts");
    expect(mondayBefore(new Date(2026, 10, 8), 1)).toBe("2026-10-26");
    expect(mondayBefore(new Date(2026, 10, 9), 0)).toBe("2026-11-09");
  });

  it("lists lead-tier parties apart, linking to their own brief", () => {
    render(<BriefView brief={brief({ kind: "meeting", parties: [], possible_parties: [{ object_id: "Supplier:x:1", type: "Supplier", label: "Lead Co", open_url: "/object/Supplier/x" }] })} eyebrow="Meeting prep" />);
    expect(screen.getByText(/matched by email domain only/)).toBeTruthy();
    expect(screen.getByText("Lead Co").getAttribute("href")).toBe("/meetings/brief/Supplier/Supplier%3Ax%3A1");
  });

  it("ports the structured brief context when Open in Ask is clicked", () => {
    clearAskPort();
    render(
      <BriefView
        brief={brief({
          kind: "meeting",
          title: "Q4 Review",
          subject: { object_id: "mtg_99", type: "Meeting", label: "Q4 Review", open_url: "/record/mtg_99" },
        })}
      />,
    );
    const openAsk = screen.getByTestId("brief-open-in-ask");
    expect(openAsk).toHaveAttribute("href", "/ask?port=1");
    fireEvent.click(openAsk);
    const ported = peekAskPort();
    expect(ported?.kind).toBe("meeting");
    expect(ported?.title).toBe("Q4 Review");
    expect(ported?.summaryMarkdown).toContain("Orders booked");
    expect(ported?.summaryMarkdown).toContain("Late purchase order");
    clearAskPort();
  });

  it("replaces generic timeout fallback titles like Customer with the real entity name", () => {
    expect(isGenericBriefTitle("Customer", "Customer")).toBe(true);
    expect(isGenericBriefTitle("Acme Corp", "Customer")).toBe(false);
    expect(
      resolveBriefTitle(
        {
          title: "Customer",
          subject: { object_id: "Customer:bc:ACME01", type: "Customer", label: "Customer", open_url: "/object/Customer/Customer%3Abc%3AACME01" },
          parties: [],
        },
        { type: "Customer", fallbackName: "Acme Corp" },
      ),
    ).toBe("Acme Corp");

    render(
      <BriefView
        brief={brief({
          kind: "meeting",
          title: "Customer",
          subject: { object_id: "Customer:bc:ACME01", type: "Customer", label: "Customer", open_url: "/object/Customer/Customer%3Abc%3AACME01" },
          parties: [],
        })}
        fallbackTitle="Acme Corp"
      />,
    );
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Acme Corp");
  });
});
