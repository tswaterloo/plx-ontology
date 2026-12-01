import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { LabelChanges } from "@/lib/types";
import { LabelChangesView } from "./label-changes";

describe("label changes", () => {
  it("lists an item's label changes with stale and no-approval marks, and hides none", () => {
    const data: LabelChanges = {
      object_id: "Product:x",
      total: 2,
      stale: 1,
      no_approval: 1,
      by_state: {},
      changes: [
        { id: "a", kind: "label_change_stale", state: "requested", requested_on: "2026-10-01", stale: true, no_approval: false },
        { id: "b", kind: "label_change_unapproved", state: "done", requested_on: "2026-10-02", done_on: "2026-10-05", done_by: "file", stale: false, no_approval: true },
      ],
    };
    const { container, rerender } = render(<LabelChangesView data={data} />);
    expect(screen.getAllByTestId("label-change")).toHaveLength(2);
    expect(screen.getByText(/no approval recorded/)).toBeTruthy();
    rerender(<LabelChangesView data={{ ...data, total: 0, changes: [] }} />);
    expect(container.querySelector("[data-testid=label-changes]")).toBeNull();
  });
});
