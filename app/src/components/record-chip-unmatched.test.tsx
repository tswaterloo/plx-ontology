import { render, screen } from "@testing-library/react";
import { act } from "react";
import { describe, expect, it, vi } from "vitest";
import { isUnmatched, markUnmatched, RecordCell } from "./answer-format";
import { RichText } from "./rich-text";
import { parseMarkdown } from "@/lib/markdown";

describe("a record number that matches no record is never a dead link (owner 12-09)", () => {
  it("opens the record by its number until the shell finds none, then is plain text everywhere", () => {
    const opened = vi.fn();
    window.addEventListener("workbench:open-record", opened);
    render(<><RecordCell value="PO99001" kind="PO" /><RichText blocks={parseMarkdown("See PO99001 and PO99002.")} linkRecords /></>);
    const links = screen.getAllByRole("button", { name: "PO99001" });
    expect(links).toHaveLength(2);
    links[0].click();
    expect(opened).toHaveBeenCalledTimes(1);
    expect(isUnmatched("PO99001")).toBe(false);
    act(() => markUnmatched("po99001"));
    expect(screen.queryByRole("button", { name: "PO99001" })).toBeNull();
    expect(screen.getAllByText(/PO99001/).length).toBeGreaterThan(0);
    // another number is untouched
    expect(screen.getByRole("button", { name: "PO99002" })).toBeInTheDocument();
    window.removeEventListener("workbench:open-record", opened);
  });
});

describe("a number one reader could not open is still a link for another (view-as)", () => {
  it("keeps the plain-text mark per reader", async () => {
    const { setViewingAs } = await import("@/lib/view-as");
    act(() => setViewingAs({ key: "0123456789abcdef0123", name: "Staff" }));
    act(() => markUnmatched("PO99003"));
    expect(isUnmatched("PO99003")).toBe(true);
    act(() => setViewingAs(null));
    expect(isUnmatched("PO99003")).toBe(false);
    render(<RecordCell value="PO99003" kind="PO" />);
    expect(screen.getByRole("button", { name: "PO99003" })).toBeInTheDocument();
  });
});
