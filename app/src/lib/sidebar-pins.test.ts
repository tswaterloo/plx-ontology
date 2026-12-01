import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import {
  clearSidebarPins,
  isPinnedToSidebar,
  isValidSidebarPinHref,
  pinToSidebar,
  readSidebarPins,
  SIDEBAR_PINS_MAX,
  toggleSidebarPin,
  unpinFromSidebar,
  useSidebarPins,
} from "./sidebar-pins";
import { clearSavedFor, setSavedUser } from "./saved";

beforeEach(() => {
  window.localStorage.clear();
  setSavedUser("reader:alice");
});

afterEach(() => {
  clearSidebarPins("reader:alice");
  clearSidebarPins("reader:bob");
  clearSavedFor("reader:alice");
});

describe("sidebar-pins store", () => {
  it("pins, persists to localStorage, and unpins items per reader", () => {
    expect(readSidebarPins("reader:alice")).toEqual([]);

    const added = pinToSidebar(
      { id: "insight:rev", label: "Monthly revenue", href: "/insights?i=rev", kind: "insight" },
      "reader:alice",
    );
    expect(added.pinned).toBe(true);
    expect(added.items).toHaveLength(1);
    expect(added.items[0]).toMatchObject({
      id: "insight:rev",
      label: "Monthly revenue",
      href: "/insights?i=rev",
      kind: "insight",
    });

    // Scoped strictly to reader:alice — reader:bob sees nothing
    expect(readSidebarPins("reader:bob")).toEqual([]);
    expect(isPinnedToSidebar("insight:rev", readSidebarPins("reader:alice"))).toBe(true);
    expect(isPinnedToSidebar("/insights?i=rev", readSidebarPins("reader:alice"))).toBe(true);

    // Unpin by href or id removes it cleanly
    const afterUnpin = unpinFromSidebar("/insights?i=rev", "reader:alice");
    expect(afterUnpin).toEqual([]);
    expect(readSidebarPins("reader:alice")).toEqual([]);
  });

  it("deduplicates by id or href and toggles cleanly", () => {
    toggleSidebarPin(
      { id: "ask:c1", label: "Supplier lead times", href: "/ask?c=c1", kind: "ask" },
      "reader:alice",
    );
    // Re-pinning same href with updated label updates in place instead of duplicating
    const updated = pinToSidebar(
      { id: "ask:c1-alt", label: "Updated lead times", href: "/ask?c=c1", kind: "ask" },
      "reader:alice",
    );
    expect(updated.pinned).toBe(true);
    expect(updated.items).toHaveLength(1);
    expect(updated.items[0].label).toBe("Updated lead times");

    // Toggle off
    const off = toggleSidebarPin(
      { id: "ask:c1", label: "Updated lead times", href: "/ask?c=c1", kind: "ask" },
      "reader:alice",
    );
    expect(off.pinned).toBe(false);
    expect(off.items).toEqual([]);
  });

  it("enforces the 10-pin cap and rejects unsafe hrefs", () => {
    expect(isValidSidebarPinHref("/insights?i=1")).toBe(true);
    expect(isValidSidebarPinHref("//evil.example")).toBe(false);
    expect(isValidSidebarPinHref("javascript:alert(1)")).toBe(false);
    expect(isValidSidebarPinHref("https://example.com")).toBe(false);

    const rejected = pinToSidebar(
      { id: "bad", label: "Bad", href: "javascript:alert(1)", kind: "view" },
      "reader:alice",
    );
    expect(rejected.pinned).toBe(false);
    expect(rejected.items).toEqual([]);

    for (let i = 0; i < SIDEBAR_PINS_MAX; i++) {
      const res = pinToSidebar(
        { id: `wf:${i}`, label: `Workflow ${i}`, href: `/assist?tab=workflows&workflow=w${i}`, kind: "workflow" },
        "reader:alice",
      );
      expect(res.pinned).toBe(true);
    }

    const overflow = pinToSidebar(
      { id: "wf:overflow", label: "Overflow", href: "/assist?tab=workflows&workflow=extra", kind: "workflow" },
      "reader:alice",
    );
    expect(overflow.pinned).toBe(false);
    expect(overflow.limitReached).toBe(true);
    expect(overflow.items).toHaveLength(SIDEBAR_PINS_MAX);
  });

  it("syncs across mounted useSidebarPins hooks via custom events", () => {
    const a = renderHook(() => useSidebarPins("reader:alice"));
    const b = renderHook(() => useSidebarPins("reader:alice"));

    expect(a.result.current.pins).toEqual([]);
    expect(b.result.current.pins).toEqual([]);

    act(() => {
      a.result.current.toggle({
        id: "view:/?show=late&days=dmore",
        label: "Late POs · > 90 d",
        href: "/?show=late&days=dmore",
        kind: "view",
      });
    });

    expect(a.result.current.pins).toHaveLength(1);
    expect(b.result.current.pins).toHaveLength(1);
    expect(b.result.current.isPinned("view:/?show=late&days=dmore")).toBe(true);

    act(() => {
      b.result.current.unpin("view:/?show=late&days=dmore");
    });

    expect(a.result.current.pins).toEqual([]);
    expect(b.result.current.pins).toEqual([]);
  });
});
