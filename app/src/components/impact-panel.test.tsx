import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ImpactCard, impactApplies } from "./impact-panel";

afterEach(() => vi.unstubAllGlobals());
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

describe("the Why panel on a record page", () => {
  it("is on customer orders only: no what-if box on a PO, supplier, item or customer", () => {
    expect(impactApplies("SalesOrder")).toBe(true);
    for (const t of ["PurchaseOrder", "Supplier", "Product", "Customer", "Email"]) expect(impactApplies(t)).toBe(false);
    const f = vi.fn();
    vi.stubGlobal("fetch", f);
    const { container } = render(<ImpactCard type="PurchaseOrder" id="PurchaseOrder:1" />);
    expect(container).toBeEmptyDOMElement();
    expect(f).not.toHaveBeenCalled();
  });

  it("an order reads why on click and says every cause and unknown", async () => {
    const f = vi.fn(() => Promise.resolve(json({ object_id: "SalesOrder:1", mode: "why", orders: [], orders_total: 0, customers: [], money: [], causes: [], unknown: ["a", "b", "c", "d", "e", "no PO is linked to this order"], partial: false, applies: true })));
    vi.stubGlobal("fetch", f);
    render(<ImpactCard type="SalesOrder" id="SalesOrder:1" />);
    expect(f).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Find causes" }));
    await waitFor(() => expect(screen.getByText(/no PO is linked/)).toBeInTheDocument());
    expect(String((f.mock.calls[0] as unknown[])[0])).toContain("/api/object-impact/why/SalesOrder/");
  });
});
