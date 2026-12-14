import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { AskPortCard } from "./ask-port-card";
import type { AskPortPayload } from "@/lib/ask-port";

const SAMPLE: AskPortPayload = {
  id: "ask_test_1",
  kind: "meeting",
  title: "Weekly Operations Review",
  subtitle: "Reviewing supplier capacity and late shipments",
  backHref: "/meetings/mtg_1",
  backLabel: "Meeting",
  metadata: [
    { label: "When", value: "2026-11-30 09:00" },
    { label: "Attendees", value: "Maya Lin, Raj Patel" },
  ],
  linkedRecords: [{ object_id: "po_55", type: "PO", label: "PO-55" }],
  summaryMarkdown: "Three urgent shipments need confirmation.\n\n- Check **PO-55** delivery date.",
  sql: "SELECT id FROM po WHERE status = 'late'",
  suggestedPrompts: [
    "Which supplier deliveries are overdue?",
    "Draft concise talking points",
  ],
  createdAt: "2026-11-28T12:00:00.000Z",
};

describe("AskPortCard", () => {
  it("renders title, kind badge, suggested prompt chips, expandable preview, and detach callback", () => {
    const onDetach = vi.fn();
    const onPickPrompt = vi.fn();

    render(<AskPortCard payload={SAMPLE} onDetach={onDetach} onPickPrompt={onPickPrompt} />);

    expect(screen.getByTestId("ask-ported-context")).toBeInTheDocument();
    expect(screen.getAllByText("Meeting").length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText("Weekly Operations Review")).toBeInTheDocument();

    // Preview starts collapsed
    expect(screen.queryByTestId("ask-ported-preview")).not.toBeInTheDocument();

    // Pick prompt chip
    fireEvent.click(screen.getByRole("button", { name: "Which supplier deliveries are overdue?" }));
    expect(onPickPrompt).toHaveBeenCalledWith("Which supplier deliveries are overdue?");

    // Expand preview and check metadata, linked records, formatted markdown, and SQL toggle
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    const preview = screen.getByTestId("ask-ported-preview");
    expect(preview).toHaveTextContent("2026-11-30 09:00");
    expect(preview).toHaveTextContent("PO-55");
    expect(preview).toHaveTextContent("Check PO-55 delivery date.");
    expect(preview.querySelector("strong")?.textContent).toBe("PO-55");

    // a ported statement is never shown (owner 12-09)
    expect(screen.queryByRole("button", { name: "Show SQL" })).toBeNull();
    expect(preview).not.toHaveTextContent("SELECT id FROM po");

    // Detach context
    fireEvent.click(screen.getByRole("button", { name: "Remove ported context" }));
    expect(onDetach).toHaveBeenCalledTimes(1);
  });

  it("humanizes record type, strips raw internal metadata and @petrasoap.com emails, and wraps metadata values", () => {
    const dirty: AskPortPayload = {
      ...SAMPLE,
      kind: "record",
      metadata: [
        { label: "Record type", value: "PurchaseOrder" },
        { label: "Record ID", value: "PurchaseOrder:bc:106001" },
        { label: "row_count", value: "42" },
        { label: "unread_cells", value: "3" },
        { label: "Owner", value: "Alex Rivera <alex@petrasoap.com>" },
        { label: "Direct email", value: "ops@petrasoap.com" },
        { label: "Read as of", value: "2026-11-28" },
      ],
    };

    render(<AskPortCard payload={dirty} onDetach={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    const preview = screen.getByTestId("ask-ported-preview");

    expect(preview).toHaveTextContent("Purchase order");
    expect(preview).not.toHaveTextContent("PurchaseOrder:bc:106001");
    expect(preview).not.toHaveTextContent("row_count");
    expect(preview).not.toHaveTextContent("unread_cells");
    expect(preview).not.toHaveTextContent("@petrasoap.com");
    expect(preview).toHaveTextContent("Alex Rivera");
    expect(preview).toHaveTextContent("As of");
    const dds = preview.querySelectorAll("dd");
    for (const dd of dds) {
      expect(dd.className).toContain("break-words");
      expect(dd.className).not.toContain("truncate");
    }
  });
});
