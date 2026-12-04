import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { OrdersPanel, RecordLink } from "./production-panels";
import type { ScheduleOpenBacklog, ScheduleOrderAtRisk } from "./types";

afterEach(() => {
  cleanup();
});

const BACKLOG: ScheduleOpenBacklog = {
  open_orders_count: 2,
  live_orders_count: 2,
  stale_orders_count: 0,
  nothing_outstanding_count: 0,
  past_required_date_count: 2,
  missing_required_date_count: 0,
  usd_amount: null,
  usd_order_count: 0,
  cad_amount: "8400.00",
  cad_order_count: 2,
  other_currency_order_count: 0,
  missing_value_or_currency_count: 0,
  functional_currency: "CAD",
  functional_cad_amount: "8400.00",
  applied_usd_to_cad_rate: null,
  fx_rate_as_of: null,
  fx_rate_source: null,
  missing_fx_rate_order_count: 0,
  to_ship_count: 2,
  active_count: 2,
  due_soon_count: 0,
  undated_reason: null,
};

function makeOrder(orderNumber: string, externalUrl: string | null): ScheduleOrderAtRisk {
  return {
    order_number: orderNumber,
    customer: "Harbor Naturals",
    risk: "late",
    why: "3 days past ship date",
    value: "4200.00",
    currency: "CAD",
    salesperson: "Maya Patel",
    stale: false,
    open_url: `/so/${orderNumber}`,
    external_url: externalUrl,
  };
}

describe("OrdersPanel safeHref guard", () => {
  it("omits unsafe javascript: external_url anchors while keeping safe https: links", () => {
    const orders = [
      makeOrder("SO-BAD", "javascript:alert(document.domain)"),
      makeOrder("SO-GOOD", "https://portal.example.com/orders/SO-GOOD"),
    ];
    const { container } = render(
      <OrdersPanel orders={orders} total={2} backlog={BACKLOG} onAsk={vi.fn()} />,
    );

    const badRow = screen.getByTestId("order-row-SO-BAD");
    expect(badRow.querySelector('a[target="_blank"]')).toBeNull();

    const goodRow = screen.getByTestId("order-row-SO-GOOD");
    const goodAnchor = goodRow.querySelector('a[target="_blank"]');
    expect(goodAnchor?.getAttribute("href")).toBe("https://portal.example.com/orders/SO-GOOD");

    for (const a of Array.from(container.querySelectorAll("a"))) {
      expect(a.getAttribute("href") ?? "").not.toMatch(/^\s*javascript:/i);
    }
  });

  it("RecordLink guards href via safeHref, blocking javascript:/http: while rendering safe https and relative links", () => {
    const { container, rerender } = render(<RecordLink href="javascript:alert(1)" />);
    expect(container.querySelector("a")).toBeNull();

    rerender(<RecordLink href="http://insecure.example.com/po/1" />);
    expect(container.querySelector("a")).toBeNull();

    rerender(<RecordLink href="https://portal.example.com/po/1" label="Portal" />);
    const ext = container.querySelector("a");
    expect(ext?.getAttribute("href")).toBe("https://portal.example.com/po/1");
    expect(ext?.getAttribute("target")).toBe("_blank");
    expect(ext?.getAttribute("rel")).toBe("noopener noreferrer");

    rerender(<RecordLink href="/so/SO-123" label="Open SO" />);
    const rel = container.querySelector("a");
    expect(rel?.getAttribute("href")).toBe("/so/SO-123");
    expect(rel?.getAttribute("target")).toBeNull();
  });
});
