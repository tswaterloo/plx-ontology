import { act, renderHook } from "@testing-library/react";
import { describe, expect, it, vi, beforeEach } from "vitest";

const calls = vi.hoisted(() => ({ draft: [] as string[], invalidated: 0 }));
vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  requestDraft: (id: string) => (calls.draft.push(id), Promise.resolve({ status: "working" })),
  invalidateAssistCaches: () => void (calls.invalidated += 1),
}));
vi.mock("@/lib/view-as", () => ({ viewingAs: () => null, onViewingAs: () => () => undefined }));

import { useDraftOnOpen, wantsDraftOnOpen } from "./draft-on-open";

const ID = "0123456789abcdef01234567";
function matter(over: Record<string, unknown> = {}) {
  return { item_id: ID, sender: "buyer@customer.example", channel: "mail", subject: "PO P-1", message: "can you confirm", kind: "todo", to: [], cc: [], body: "", edited: false, ask: "", facts: [], summary: "", state: "open", plan_status: "planned", created_at: "2026-12-02T14:00:00Z", ...over } as never;
}

beforeEach(() => { calls.draft.length = 0; calls.invalidated = 0; });

describe("which opened items ask for a draft", () => {
  it("asks for an open conversation with no reply, and for nothing else", () => {
    expect(wantsDraftOnOpen(matter())).toBe(true);
    expect(wantsDraftOnOpen(matter({ plan_status: "none" }))).toBe(true);
    expect(wantsDraftOnOpen(matter({ body: "Hi, yes." }))).toBe(false);          // already drafted
    expect(wantsDraftOnOpen(matter({ plan_status: "working" }))).toBe(false);    // already asked
    expect(wantsDraftOnOpen(matter({ plan_status: "failed" }))).toBe(false);     // the person asks again
    expect(wantsDraftOnOpen(matter({ state: "unverified" }))).toBe(false);
    expect(wantsDraftOnOpen(matter({ channel: "system" }))).toBe(false);
    expect(wantsDraftOnOpen(matter({ item_id: "ap_123" }))).toBe(false);         // a queue item has no draft route
    // ... unless the server withheld its draft as stale (written without what the sender shared): written again on open
    expect(wantsDraftOnOpen(matter({ item_id: "ap_123", plan_status: "stale", state: undefined, channel: "teams", kind: "reply" }))).toBe(true);
    expect(wantsDraftOnOpen(matter({ matter_kind: "promise" }))).toBe(false);
    expect(wantsDraftOnOpen(null)).toBe(false);
  });
});

describe("opening an item", () => {
  it("asks once, says it is preparing, and not again on a re-render", () => {
    const { result, rerender } = renderHook(({ item }) => useDraftOnOpen(item), { initialProps: { item: matter() } });
    expect(calls.draft).toEqual([ID]);
    expect(result.current.state).toBe("preparing");
    rerender({ item: matter() });
    expect(calls.draft).toEqual([ID]);
  });
  it("asks for nothing on an item that has its draft, and shows a failure with the way to ask again", () => {
    renderHook(() => useDraftOnOpen(matter({ body: "Done." })));
    expect(calls.draft).toEqual([]);
    const { result } = renderHook(() => useDraftOnOpen(matter({ plan_status: "failed", plan_reason: "unparsable" })));
    expect(calls.draft).toEqual([]);
    expect(result.current.state).toBe("failed");
    expect(result.current.note).toContain("unparsable");
    act(() => result.current.again());
    expect(calls.draft).toEqual([ID]);
  });
});
