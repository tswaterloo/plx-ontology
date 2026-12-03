import { act, renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { HomeNeedItem } from "@/lib/types";

const requestAssistJob = vi.hoisted(() => vi.fn());
vi.mock("@/lib/api", async (orig) => ({ ...(await orig<typeof import("@/lib/api")>()), requestAssistJob }));

import { handConfirmText, nextStep, useNeedActions } from "./run";

const pricing = { id: "a1", kind: "alert", title: "Phillip Adam paid 93% below the usual price", alert_kind: "price_below_typical", object_type: "Customer" } as unknown as HomeNeedItem;

describe("handing a Home item to Assist starts a paid job only after the person says yes (walk 12-01: Review pricing, $0.27, no confirm)", () => {
  it("replaces vague 'Do it' action labels with concrete verb+object copy (NY2)", () => {
    const task = { id: "t1", kind: "task", title: "Check shipment", action_label: "Do it", person: "Cora" } as unknown as HomeNeedItem;
    expect(nextStep(task)).toBe("Confirm with Cora");
    expect(nextStep({ ...task, person: null } as unknown as HomeNeedItem)).toBe("Review task");
    const reply = { id: "r1", kind: "reply", title: "Quote question", action_label: "Do it", person: "Bushbalm" } as unknown as HomeNeedItem;
    expect(nextStep(reply)).toBe("Reply to Bushbalm");
    const concrete = { id: "c1", kind: "task", title: "Send COA", action_label: "Send COA" } as unknown as HomeNeedItem;
    expect(nextStep(concrete)).toBe("Send COA");
  });

  it("says what starts and that it is billed", () => {
    const text = handConfirmText(pricing);
    expect(text).toContain("start an Assist job");
    expect(text).toContain("billed");
    expect(text).not.toMatch(/—/);
  });

  it("starts nothing when declined, and the job when accepted", async () => {
    requestAssistJob.mockResolvedValue({ job_id: "j1" });
    const tell = vi.fn();
    const { result } = renderHook(() => useNeedActions(vi.fn(), vi.fn(), tell));
    let got: unknown;
    await act(async () => { got = await result.current.hand(pricing, () => false); });
    expect(got).toBeNull();
    expect(requestAssistJob).not.toHaveBeenCalled();
    await act(async () => { got = await result.current.hand(pricing, () => true); });
    expect(requestAssistJob).toHaveBeenCalledTimes(1);
    expect(got).toEqual({ job_id: "j1" });
  });
});
