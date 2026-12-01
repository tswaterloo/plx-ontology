import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import type { SuggestResponse } from "@/lib/types";

beforeAll(() => {
  if (typeof globalThis.ResizeObserver === "undefined") {
    globalThis.ResizeObserver = class ResizeObserver {
      observe() {}
      unobserve() {}
      disconnect() {}
    };
  }
  if (!Element.prototype.scrollIntoView) {
    Element.prototype.scrollIntoView = () => {};
  }
});

const navPush = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: navPush }) }));

const FIXTURES: Record<string, SuggestResponse["suggestions"]> = {
  vince: [
    {
      object_id: "Person:staff:vince",
      type: "Person",
      label: "Vince Alton",
      sublabel: "VP Operations · IT",
      match: "exact",
      score: 1,
      open_url: "/object/Person/Person%3Astaff%3Avince",
    },
    {
      object_id: "PurchaseOrder:bc:106001",
      type: "PurchaseOrder",
      label: "PO 106001",
      sublabel: "DSM · BC · Open",
      match: "fuzzy",
      score: 0.4,
      open_url: "/order?kind=purchase_order&h=bc%3A%2F%2F106001",
    },
  ],
  invoice: [
    {
      object_id: "SupplierInvoice:bc:960780",
      type: "SupplierInvoice",
      label: "Invoice 960780",
      sublabel: "Supplier invoice · BC · Open",
      match: "prefix",
      score: 0.9,
      open_url: "/object/SupplierInvoice/SupplierInvoice%3Abc%3A960780",
    },
  ],
  po: [
    {
      object_id: "PurchaseOrder:bc:PO100090",
      type: "PurchaseOrder",
      label: "PO100090",
      sublabel: "Ningbo Passen · BC · Open",
      match: "prefix",
      score: 1,
      open_url: "/order?kind=purchase_order&h=bc%3A%2F%2FPO100090",
    },
    {
      object_id: "PurchaseOrder:portal:PO100090",
      type: "PurchaseOrder",
      label: "PO100090",
      sublabel: "Portal · Closed",
      match: "prefix",
      score: 0.9,
      open_url: "/order?kind=purchase_order&h=api%3A%2F%2Fpublic.app_purchase_order%2FPO100090",
    },
  ],
  "960780": [
    {
      object_id: "SupplierInvoice:bc:960780",
      type: "SupplierInvoice",
      label: "960780",
      sublabel: "BC · Posted",
      match: "exact",
      score: 1,
      open_url: "/object/SupplierInvoice/SupplierInvoice%3Abc%3A960780",
    },
  ],
};

vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  suggest: async (q: string): Promise<SuggestResponse> => {
    const key = q.trim().toLowerCase();
    return {
      query: q,
      source: "fixture",
      took_ms: 5,
      suggestions: FIXTURES[key] ?? [],
    };
  },
}));

import { SearchSheet } from "./shell-sheets";

const DummyIcon = () => <span aria-hidden />;
const NAV = [
  { href: "/", label: "Home", icon: DummyIcon },
  { href: "/insights", label: "Insights", icon: DummyIcon },
  { href: "/meetings", label: "Meetings", icon: DummyIcon },
] as const;

afterEach(() => {
  cleanup();
  navPush.mockClear();
});

describe("SearchSheet Cmd+K re-query stability & duplicate order subtitles", () => {
  it("rapidly re-querying Vince -> invoice -> PO -> 960780 in one mounted sheet never throws and shows system/status subtitles", async () => {
    const onOpen = vi.fn();
    const onRecord = vi.fn();
    const tell = vi.fn();

    render(
      <SearchSheet open onOpen={onOpen} onRecord={onRecord} tell={tell} nav={NAV} />,
    );

    const input = await screen.findByRole("combobox", { name: "Search or ask" });

    // 1. Type "Vince" -> mounts People + Records groups
    await userEvent.type(input, "Vince");
    expect(await screen.findByText("Vince Alton")).toBeInTheDocument();
    expect(screen.getByText("VP Operations · IT")).toBeInTheDocument();

    // 2. Replace with "invoice" -> unmounts People group, keeps Records group (previously crashed cmdk Set.forEach)
    await userEvent.clear(input);
    await userEvent.type(input, "invoice");
    expect(await screen.findByText("Invoice 960780")).toBeInTheDocument();
    expect(screen.getByText("BC · Open")).toBeInTheDocument();

    // 3. Replace with "PO" -> duplicate PO100090 rows display BC · Open vs Portal · Closed
    await userEvent.clear(input);
    await userEvent.type(input, "PO");
    await waitFor(() => expect(screen.getAllByText("PO100090")).toHaveLength(2));
    expect(screen.getByText("Ningbo Passen · BC · Open")).toBeInTheDocument();
    expect(screen.getByText("Portal · Closed")).toBeInTheDocument();

    // 4. Replace with "960780" -> swaps Records again with zero crash
    await userEvent.clear(input);
    await userEvent.type(input, "960780");
    expect(await screen.findByText("BC · Posted")).toBeInTheDocument();

    // 5. Switch to slash command and back to nav query
    await userEvent.clear(input);
    await userEvent.type(input, "/po");
    expect(screen.queryByText("Go to")).toBeNull();

    await userEvent.clear(input);
    await userEvent.type(input, "Meet");
    expect(screen.getByText("Meetings")).toBeInTheDocument();
    expect(screen.queryByText("Insights")).toBeNull();
  });

  it("defaults Enter selection to the first matching record instead of Ask", async () => {
    const onOpen = vi.fn();
    const onRecord = vi.fn();
    const tell = vi.fn();

    render(
      <SearchSheet open onOpen={onOpen} onRecord={onRecord} tell={tell} nav={NAV} />,
    );

    const input = await screen.findByRole("combobox", { name: "Search or ask" });
    await userEvent.type(input, "960780");
    expect(await screen.findByText("BC · Posted")).toBeInTheDocument();

    await userEvent.keyboard("{Enter}");
    await waitFor(() => {
      expect(onRecord).toHaveBeenCalledWith(
        "SupplierInvoice:bc:960780",
        "/object/SupplierInvoice/SupplierInvoice%3Abc%3A960780",
      );
    });
    expect(navPush).not.toHaveBeenCalledWith(expect.stringContaining("/ask?q="));
  });

  it("shows Browse all records and quick table jumps in the empty default state and navigates on click", async () => {
    const onOpen = vi.fn();
    const onRecord = vi.fn();
    const tell = vi.fn();

    render(
      <SearchSheet open onOpen={onOpen} onRecord={onRecord} tell={tell} nav={NAV} />,
    );

    await screen.findByRole("combobox", { name: "Search or ask" });

    expect(screen.getByText("Browse records")).toBeInTheDocument();
    expect(screen.getByText("Browse all records")).toBeInTheDocument();
    expect(screen.getByText("Orders")).toBeInTheDocument();
    expect(screen.getByText("Customers")).toBeInTheDocument();
    expect(screen.getByText("Suppliers")).toBeInTheDocument();
    expect(screen.getByText("Products")).toBeInTheDocument();
    expect(screen.getByText("Files & Documents")).toBeInTheDocument();

    await userEvent.click(screen.getByText("Browse all records"));
    expect(onOpen).toHaveBeenCalledWith(false);
    expect(navPush).toHaveBeenCalledWith("/records");

    navPush.mockClear();
    await userEvent.click(screen.getByText("Suppliers"));
    expect(navPush).toHaveBeenCalledWith("/records?kind=suppliers");

    navPush.mockClear();
    await userEvent.click(screen.getByText("Files & Documents"));
    expect(navPush).toHaveBeenCalledWith("/records?kind=documents");
  });
});
