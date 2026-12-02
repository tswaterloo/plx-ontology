import { describe, expect, it } from "vitest";
import { itemTrail } from "./trail";
import type { PreparedItem } from "@/lib/api";

const item = (used: unknown) =>
  ({ item_id: "ap_x", sender: "Rishi", channel: "teams", kind: "reply", created_at: "2026-11-27T09:58:33Z", used_for_draft: used }) as unknown as PreparedItem;

describe("the draft's trail names the preferences that changed it, not the ones only read", () => {
  it("lists an applied preference and leaves a read-only one out", () => {
    const rows = itemTrail(item({
      memory: [{ text: "Sign off with Thanks" }],
      related: [{ text: "I prefer answers with the PO number first" }],
    }));
    const mem = rows.find((r) => r.key === "mem");
    expect(mem?.detail).toBe("Sign off with Thanks");
    expect(JSON.stringify(rows)).not.toContain("PO number first");
  });
  it("has no preferences line when nothing was applied", () => {
    const rows = itemTrail(item({ memory: [], related: [{ text: "I prefer answers with the PO number first" }] }));
    expect(rows.find((r) => r.key === "mem")).toBeUndefined();
  });
});
