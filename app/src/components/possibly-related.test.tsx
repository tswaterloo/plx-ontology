import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { LinkedItem } from "@/lib/types";
import { PossiblyRelated } from "./object-view";

const item = (n: number, basis: string): LinkedItem => ({
  kind: "document",
  label: `screenshot-${n}.png`,
  at: "2026-11-03T12:00:00Z",
  source: { system: "File", handle: `sharepoint://d/${n}`, label: `f${n}` },
  basis,
});

describe("possibly related, unconfirmed", () => {
  it("folds what only mentions the record, each with why, and counts system files without naming them", () => {
    render(<PossiblyRelated items={[item(1, "cites PO100439, a number more than one record holds")]} leftOut={6} />);
    expect(screen.getByText(/Possibly related, unconfirmed \(1\)/)).toBeInTheDocument();
    expect(screen.getByText(/a number more than one record holds/)).toBeInTheDocument();
    expect(screen.getByTestId("system-files-left-out")).toHaveTextContent("6 other files mention it (logs and program files, hidden)");
    expect(screen.getByRole("group")).not.toHaveAttribute("open");
  });

  it("says when none of the newest is confirmed and older ones were not checked, and offers them", () => {
    render(<PossiblyRelated items={[]} leftOut={0} olderUnchecked label="PO5508" />);
    expect(screen.getByTestId("older-unchecked")).toHaveTextContent("older ones were not checked");
    expect(screen.getByRole("link", { name: "Show older" }).getAttribute("href")).toContain("PO5508");
  });

  it("every possible item is listed (N=1/10/60) and nothing shows when there is none", () => {
    for (const n of [1, 10, 60]) {
      const { unmount } = render(<PossiblyRelated items={Array.from({ length: n }, (_, i) => item(i, "only cites the number"))} leftOut={0} />);
      expect(screen.getByTestId("possibly-related-rows").children).toHaveLength(n);
      unmount();
    }
    const { container } = render(<PossiblyRelated items={[]} leftOut={0} />);
    expect(container.querySelector("details")).toBeNull();
  });
});
