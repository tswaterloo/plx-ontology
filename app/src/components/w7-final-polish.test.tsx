import { readFileSync } from "node:fs";
import { join } from "node:path";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { hydrateRoot } from "react-dom/client";
import { renderToString } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AskChats, HomeResponse, ObjectPage, ObjectSection } from "@/lib/types";

const mockedApi = vi.hoisted(() => ({
  cachedHome: null as HomeResponse | null,
  cachedChats: null as AskChats | null,
}));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn(), back: vi.fn() }),
  usePathname: () => "/ask",
  useSearchParams: () => new URLSearchParams(),
}));

vi.mock("@/lib/api", async (orig) => {
  const actual = await orig<typeof import("@/lib/api")>();
  return {
    ...actual,
    peekFresh: vi.fn((path: string) => (path === "/api/home" ? mockedApi.cachedHome ?? undefined : undefined)),
    peekSessionFresh: vi.fn((path: string) => (path === "/api/home" ? mockedApi.cachedHome ?? undefined : undefined)),
    peekAskChats: vi.fn(() => mockedApi.cachedChats ?? undefined),
    getAskChats: vi.fn().mockResolvedValue({ available: true, chats: [] }),
    updateAskChat: vi.fn().mockResolvedValue({ available: true, chats: [] }),
    recordFiles: vi.fn().mockResolvedValue({ items: [], total: 0, status: "ok" }),
    documentFiles: vi.fn().mockResolvedValue({ items: [], total: 0, status: "ok" }),
    getSuggestions: vi.fn().mockResolvedValue({ status: "read", items: [] }),
    getActionStates: vi.fn().mockResolvedValue({ cards: {} }),
  };
});

import { AskChatList } from "./ask-chats";
import { AskStart } from "./ask-start";
import { clearObjectViewCache, isSectionTerminalNotRun, ObjectView } from "./object-view";
import { recordHead } from "@/lib/record";

describe("Wave 7B final V3 audit polish fixes", () => {
  beforeEach(() => {
    clearObjectViewCache();
    mockedApi.cachedHome = null;
    mockedApi.cachedChats = null;
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("P2-3: Supplier page with lazySections never fetches late section or shows Loading late lines spinner", async () => {
    const supplierPage: ObjectPage = {
      object_id: 'Supplier:portal.app_supplier:{"id":"s-1"}',
      type: "Supplier",
      label: "Northstar Containers",
      summary: "Supplier",
      status: { state: "not_established", text: "", sources: [] },
      facts: [{ text: "Code: 68", sources: [{ system: "Portal", handle: "api://s/1", label: "Portal", fields: { code: "68" } }] }],
      timeline: [],
      linked: [],
      late_lines: [],
      related: [],
      complete: false,
      linked_counted_all: true,
      linked_unavailable: 0,
      linked_withheld: 0,
      freshness: { as_of: "2026-12-03T08:00:00Z", sources: [] },
    };

    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        const u = String(url);
        calls.push(u);
        if (u.includes("/api/object/Supplier/")) {
          return new Response(JSON.stringify(supplierPage), { status: 200 });
        }
        if (u.includes("/api/biz/page")) {
          return new Response(JSON.stringify({ code: "not_found" }), { status: 404 });
        }
        return new Response(JSON.stringify({}), { status: 200 });
      }),
    );

    render(<ObjectView type="Supplier" id='Supplier:portal.app_supplier:{"id":"s-1"}' lazySections />);
    expect(await screen.findByTestId("object-title")).toHaveTextContent("Northstar Containers");

    await waitFor(() => {
      expect(screen.queryByTestId("checking")).toBeNull();
    });
    expect(calls.some((u) => u.includes("/api/object-section/late/"))).toBe(false);
    expect(document.body.textContent ?? "").not.toContain("Loading late lines");
  });

  it("P2-3: treats status=not_run (requested=false) as terminal and clears spinner immediately even on non-lazy Supplier", async () => {
    const supplierPage: ObjectPage = {
      object_id: 'Supplier:bc.vendors:{"id":"v-2"}',
      type: "Supplier",
      label: "Acme Packaging",
      summary: "Supplier",
      status: { state: "not_established", text: "", sources: [] },
      facts: [],
      timeline: [],
      linked: [],
      late_lines: [],
      related: [],
      complete: false,
      linked_counted_all: true,
      linked_unavailable: 0,
      linked_withheld: 0,
      freshness: { as_of: "2026-12-03T08:00:00Z", sources: [] },
    };

    const notRunSection: ObjectSection = {
      object_id: supplierPage.object_id,
      section: "late",
      applies: true,
      late_lines: [],
      not_run: { status: "not_run", why: "not_precomputed", requested: false },
    };
    expect(isSectionTerminalNotRun(notRunSection)).toBe(true);
    expect(isSectionTerminalNotRun({ ...notRunSection, not_run: { status: "not_run", why: "no_row", requested: true } })).toBe(false);

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        const u = String(url);
        if (u.includes("/api/object/Supplier/")) {
          return new Response(JSON.stringify(supplierPage), { status: 200 });
        }
        if (u.includes("/api/object-section/late/")) {
          return new Response(JSON.stringify(notRunSection), { status: 200 });
        }
        if (u.includes("/api/object-section/")) {
          const sec = /object-section\/([a-z_]+)\//.exec(u)?.[1] ?? "people";
          return new Response(JSON.stringify({ object_id: supplierPage.object_id, section: sec, applies: false }), { status: 200 });
        }
        if (u.includes("/api/biz/page")) {
          return new Response(JSON.stringify({ code: "not_found" }), { status: 404 });
        }
        return new Response(JSON.stringify({}), { status: 200 });
      }),
    );

    render(<ObjectView type="Supplier" id={supplierPage.object_id} />);
    expect(await screen.findByTestId("object-title")).toHaveTextContent("Acme Packaging");
    await waitFor(() => {
      expect(screen.queryByTestId("checking")).toBeNull();
    });
    expect(document.body.textContent ?? "").not.toContain("Loading late lines");
  });

  it("Polish #5: Lot recordHead surfaces both Product name and Received date alongside Expiry", () => {
    const lotPage: ObjectPage = {
      object_id: 'Lot:portal.fm_receipt_raw_material.lotnoqc:{"id":9001}',
      type: "Lot",
      label: "Lot 1009828033",
      summary: "Lot",
      status: { state: "not_established", text: "", sources: [] },
      facts: [
        {
          text: "Product: Botanical Essence 100 (R-9001)",
          sources: [{ system: "Portal", handle: "api://lot/9001", label: "Portal", fields: { product: "Botanical Essence 100 (R-9001)" } }],
        },
        {
          text: "Received date: Dec 2, 2026",
          sources: [{ system: "Portal", handle: "api://lot/9001", label: "Portal", fields: { received_date: "Dec 2, 2026" } }],
        },
        {
          text: "Expiry date: 2028-04-20",
          sources: [{ system: "Portal", handle: "api://lot/9001", label: "Portal", fields: { expiry_date: "2028-04-20" } }],
        },
        {
          text: "Lot number: 1009828033",
          sources: [{ system: "Portal", handle: "api://lot/9001", label: "Portal", fields: { lot_number: "1009828033" } }],
        },
        {
          text: "QC status: Quarantine",
          sources: [{ system: "Portal", handle: "api://lot/9001", label: "Portal", fields: { qc_status: "Quarantine" } }],
        },
      ],
      timeline: [],
      linked: [],
      late_lines: [],
      related: [
        {
          object_id: "Product:portal.app_product:p1",
          type: "Product",
          label: "Botanical Essence 100 (R-9001)",
          open_url: "/object/Product/Product%3Aportal.app_product%3Ap1",
        },
      ],
      complete: true,
      linked_counted_all: true,
      linked_unavailable: 0,
      linked_withheld: 0,
      freshness: { as_of: "2026-12-03T08:00:00Z", sources: [] },
    };

    const head = recordHead(lotPage);
    expect(head.stats.find((s) => s.label === "Product")?.value).toBe("Botanical Essence 100 (R-9001)");
    expect(head.stats.find((s) => s.label === "Received")?.value).toBe("2 Dec 2026");
    expect(head.stats.find((s) => s.label === "Expires")?.value).toBe("20 Apr 2028");
    expect(head.keyFacts.some((f) => f.label === "Product" && f.value.includes("Botanical Essence 100"))).toBe(true);
    expect(head.keyFacts.some((f) => f.label === "Received date" && f.value === "2 Dec 2026")).toBe(true);
  });

  it("Polish #1: /data-health replaces remaining user-facing autopilot copy with Assist", () => {
    const src = readFileSync(join(process.cwd(), "src/app/(w)/data-health/page.tsx"), "utf8");
    expect(src).toContain("What Assist may do");
    expect(src).toContain("Assist ${parts.join(");
    expect(src).not.toContain("What the autopilot may do");
    expect(src).not.toContain("The autopilot ");
    expect(src).not.toContain("No autopilot workflow");
  });

  it("Hydration (#418): AskStart and AskChatList hydrate cleanly with zero mismatches even when client caches are warm", async () => {
    const ssrStartHtml = renderToString(
      <AskStart onAsk={() => undefined} spaceId="all" onSpaceChange={() => undefined}>
        <div>composer</div>
      </AskStart>,
    );
    const ssrChatsHtml = renderToString(<AskChatList onNew={() => undefined} />);

    // Simulate warm client sessionStorage/memory caches available immediately during client hydration
    mockedApi.cachedHome = {
      needs_attention: {
        late_pos: [{ object_id: "PurchaseOrder:1", label: "PO 90412", supplier: "Northstar", days_late: 5 }],
        at_risk: [],
      },
    } as unknown as HomeResponse;
    mockedApi.cachedChats = {
      available: true,
      chats: [
        {
          conversation_id: "c-hydrated-1",
          title: "Open late purchase orders",
          named: true,
          pinned: false,
          questions: 2,
          last_at: "2026-12-03T08:00:00Z",
          running: false,
        },
      ],
    };

    const recoverableErrors: unknown[] = [];
    const container1 = document.createElement("div");
    container1.innerHTML = ssrStartHtml;
    document.body.appendChild(container1);

    const container2 = document.createElement("div");
    container2.innerHTML = ssrChatsHtml;
    document.body.appendChild(container2);

    let root1: ReturnType<typeof hydrateRoot> | null = null;
    let root2: ReturnType<typeof hydrateRoot> | null = null;
    try {
      await act(async () => {
        root1 = hydrateRoot(
          container1,
          <AskStart onAsk={() => undefined} spaceId="all" onSpaceChange={() => undefined}>
            <div>composer</div>
          </AskStart>,
          { onRecoverableError: (err) => recoverableErrors.push(err) },
        );
        root2 = hydrateRoot(
          container2,
          <AskChatList onNew={() => undefined} />,
          { onRecoverableError: (err) => recoverableErrors.push(err) },
        );
      });

      expect(recoverableErrors).toEqual([]);
      // After hydration effect completes, cached home starter and cached chat both populate cleanly
      expect(container1.textContent).toContain("Why is PO 90412 late?");
      expect(container2.textContent).toContain("Open late purchase orders");
    } finally {
      await act(async () => {
        root1?.unmount();
        root2?.unmount();
      });
      container1.remove();
      container2.remove();
    }
  });
});
