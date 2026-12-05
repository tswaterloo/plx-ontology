import { render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

const read = vi.fn();
vi.mock("@/lib/api", () => ({ readPath: (...a: unknown[]) => read(...a), preparePoUpdates: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));

import { custodyOf } from "@/lib/custody";
import { custodyExtra, formatLifecycleDetail, formatPoRef, type LifecyclePo } from "@/lib/po-lifecycle";
import type { ObjectPage } from "@/lib/types";
import { PoLifecycleCard, usePoLifecycle } from "./po-lifecycle";

const PO: LifecyclePo = {
  po_number: "PO100873", supplier_po_number: "PO5950", po_handle: "api://po/1", open_url: "/po/PO100873",
  supplier: "Harbor Cartons", status: "open", order_date: "2026-11-20", eta_date: "2026-12-01", stage: "shipped_bol", mine: true,
  steps: [
    { step: "ordered", state: "recorded", date: "2026-11-20", detail: "Open in portal", confidence: "record", citations: [] },
    { step: "eta", state: "found", date: "2026-12-01", detail: "Supplier says it ships 2026-12-01", confidence: "high",
      citations: [{ kind: "email", handle: "graph-mail://box/m1@x", label: "Re: PO#5950", date: "2026-11-23", snippet: "now ships Dec 1", open_url: "/source?handle=x" }] },
    { step: "received", state: "missing", date: null, detail: "No receipt is posted", confidence: null, citations: [] },
  ],
  updates: [],
};

function Card({ po }: { po: string }) {
  return <PoLifecycleCard state={usePoLifecycle(po)} />;
}

describe("a PO's lifecycle", () => {
  it("shows each step recorded, found with its words, or missing", async () => {
    read.mockResolvedValueOnce({ as_of: "2026-12-02", events_status: "ok", items: [PO] });
    render(<Card po="PO100873" />);
    const steps = await screen.findAllByTestId("lifecycle-step");
    expect(steps.map((s) => s.getAttribute("data-state"))).toEqual(["recorded", "found", "missing"]);
    expect(steps[1]).toHaveTextContent("“now ships Dec 1”");
    expect(steps[2]).toHaveTextContent("Missing");
  });

  it("says an answer of another shape instead of breaking the record page", async () => {
    read.mockResolvedValueOnce({ unexpected: true });
    render(<Card po="PO100873" />);
    await waitFor(() => expect(screen.getByText(/cannot read/)).toBeInTheDocument());
  });

  it("draws the mail's steps on the custody line, the supplier's date as a promise", () => {
    const obj = { type: "PurchaseOrder", label: "PO100873", facts: [{ text: "Order date: 2026-11-20" }], timeline: [], linked: [] } as unknown as ObjectPage;
    const c = custodyOf(obj, new Date("2026-12-02T12:00:00Z"), custodyExtra([PO]));
    expect(c?.events.map((e) => e.mark)).toEqual(["issued", "promise"]);
    expect(c?.events[1].source?.quote).toBe("now ships Dec 1");
    expect(c?.promises).toHaveLength(1);
  });

  it("draws one shipment once, says its words once, and places the order on the day and system of its record (PO4344, 12-05)", () => {
    const mail = (id: string, date: string) => ({ kind: "email", handle: `graph-mail://box/${id}@x`, label: "RE: PO4344", date, snippet: "BOL 208164", open_url: "/source?handle=x" });
    const po: LifecyclePo = {
      ...PO,
      steps: [
        { step: "shipped", state: "found", date: "2025-04-09", detail: "Shipped: carrier HIGHLIGHT, tracking 2103677, BOL 208164", confidence: "high",
          citations: [mail("s3", "2025-12-03"), mail("s1", "2025-04-09"), mail("s2", "2025-12-03"), mail("s4", "2025-12-03")] },
      ],
    };
    const obj = {
      type: "PurchaseOrder", label: "PO4344", freshness: { as_of: "2025-12-05T12:00:00Z" },
      facts: [{ text: "Order date: 2026-03-28", sources: [{ system: "Portal", handle: "api://public.app_purchase_order/x@1", label: "Portal" }] }],
      timeline: [{ at: "2025-12-03T10:00:00Z", system: "Email", title: "Email RE: PO4344 received" }, { at: "2025-08-18T10:00:00Z", system: "Email", title: "Email: Invoice 1752 due" }], linked: [],
    } as unknown as ObjectPage;
    const c = custodyOf(obj, new Date("2025-12-05T12:00:00Z"), { ...custodyExtra([po]), ordered: { at: "2025-06-11", system: "FileMaker" } });
    const shipped = c!.events.filter((e) => e.mark === "shipped");
    expect(shipped).toHaveLength(1);
    expect(shipped[0].at).toBe("2025-04-09");   // the step's own date (the lifecycle's)
    expect(shipped[0].title).toBe("Shipped: carrier HIGHLIGHT, tracking 2103677, BOL 208164");
    const placed = c!.events.find((e) => e.mark === "issued")!;
    expect([placed.at, placed.track]).toEqual(["2025-06-11", "FileMaker"]);   // never 28 Mar on BC
    expect(c!.events.map((e) => e.title)).toContain("RE: PO4344");   // a mail by its subject
    expect(c!.events.find((e) => e.title === "RE: PO4344")?.mark).toBe("message");
    expect(c!.events.map((e) => e.title)).toContain("Invoice 1752 due");
    expect(c!.tracks).not.toContain("BC");
  });

  it("places a step on its own date and says when the mail mentioned it (PO4344's shipment sat on the email's day, 12-05)", () => {
    const po: LifecyclePo = {
      ...PO,
      steps: [{ step: "shipped", state: "found", date: "2025-07-09", detail: "Shipped", confidence: "high",
        citations: [{ kind: "email", handle: "graph-mail://box/s@x", label: "RE: PO4344", date: "2026-04-09", snippet: "Shipping Date 07/09/25", open_url: "/source?handle=x" }] }],
    };
    const [e] = custodyExtra([po]).events;
    expect(e.at).toBe("2025-07-09");
    expect(e.detail).toContain("mentioned 9 Apr 2026");
  });

  it("avoids double PO prefix and humanizes raw system tokens like Open in filemaker,portal", async () => {
    expect(formatPoRef("PO100610")).toBe("PO100610");
    expect(formatPoRef("100610")).toBe("PO 100610");
    expect(formatLifecycleDetail("Open in filemaker,portal")).toBe("Open in FileMaker, Portal");
    expect(formatLifecycleDetail("Open in portal")).toBe("Open in Portal");
    expect(formatLifecycleDetail("Closed in bc,sage")).toBe("Closed in Business Central, Sage 300");

    const poDouble: LifecyclePo = {
      ...PO,
      po_number: "PO100610",
      supplier_po_number: "PO5685",
      steps: [
        { step: "ordered", state: "recorded", date: "2026-12-02", detail: "Open in filemaker,portal", confidence: "record", citations: [] },
      ],
    };
    read.mockResolvedValueOnce({ as_of: "2026-12-03", events_status: "ok", items: [poDouble] });
    render(<Card po="PO100610" />);
    const item = await screen.findByTestId("po-lifecycle-item");
    expect(item).toHaveTextContent("PO100610 (PO5685)");
    expect(item).not.toHaveTextContent("PO PO100610");
    expect(item).toHaveTextContent("Open in FileMaker, Portal");
    expect(item).not.toHaveTextContent("filemaker,portal");
  });
});
