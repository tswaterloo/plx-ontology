import { render, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/errors";

const seen = vi.hoisted(() => ({ calls: [] as boolean[], errors: [] as (string | null)[], fail: [] as unknown[] }));
vi.mock("next/navigation", () => ({
  notFound: () => { throw new Error("not found"); },
  useParams: () => ({ type: "PurchaseOrder", id: encodeURIComponent('PurchaseOrder:portal.app_purchase_order:{"id":"x"}') }),
}));
vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  peekPane: () => null,
  bizPage: vi.fn((_k: string, _key: object, _s: AbortSignal, reuse: boolean) => {
    seen.calls.push(reuse);
    const f = seen.fail.shift();
    return f ? Promise.reject(f) : Promise.resolve({ kind: "purchase_order", title: "PO1", facts: [], sections: [], sources: "" });
  }),
}));
vi.mock("@/components/object-view", () => ({
  ObjectView: ({ doorError }: { doorError: string | null }) => { seen.errors.push(doorError); return null; },
}));

import ObjectPageRoute from "./[type]/[id]/page";

beforeEach(() => { seen.calls = []; seen.errors = []; seen.fail = []; });

describe("the record page's business-table read", () => {
  it("reads once more on its own only after a 401 on the first read (the early read before the Microsoft token)", async () => {
    seen.fail = [new ApiError(401, "sign_in_required")];
    render(<ObjectPageRoute />);
    await waitFor(() => expect(seen.calls).toEqual([true, false]));
    expect(seen.errors.filter(Boolean)).toEqual([]);
  });

  it("says any other failure at once, never read again by itself", async () => {
    seen.fail = [new ApiError(503, "page_unavailable")];
    render(<ObjectPageRoute />);
    await waitFor(() => expect(seen.errors.some(Boolean)).toBe(true));
    expect(seen.calls).toEqual([true]);
  });
});
