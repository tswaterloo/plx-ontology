import { describe, expect, it } from "vitest";
import type { AssistJob, PreparedItem } from "@/lib/api";
import type { ProactiveSuggestion } from "@/lib/types";
import { foldConversations, orderNeeds, rowOf } from "../(w)/assist/triage";
import { dedupeAssistQueues, needsYouCount } from "./data";

// The sidebar's Assist count and the Assist page's Needs you list are one count (12-18 walk:
// the badge said 5 on Home and 24 on Assist). The page's rows are built here exactly as
// ``assist/page.tsx`` builds them; the count must equal them for every mix of queues.
function pageRows(q: ReturnType<typeof dedupeAssistQueues>) {
  return [
    ...q.readyJobs.map((j) => rowOf({ job: j }, "job")),
    ...orderNeeds(
      foldConversations(
        q.readyItems.map((i) =>
          rowOf({ item: i, linkedJob: q.jobByItem.get(i.item_id) ?? null }, i.kind === "todo" ? "task" : i.kind === "your_call" ? "your call" : "reply"),
        ),
      ),
    ),
    ...q.readySuggestions.map((s) => rowOf({ suggestion: s }, "suggestion")),
  ];
}

const job = (n: number, decided = false) =>
  ({ job_id: `j${n}`, text: `Prepare the plan number ${n} for the warehouse`, status: "finished", pieces: [{ status: "prepared", decision: decided ? "approved" : null, title: `Plan ${n}` }] }) as unknown as AssistJob;
const item = (n: number, kind: string, thread: string | null, extra: Record<string, unknown> = {}) =>
  ({ item_id: `i${n}`, kind, thread, subject: `Matter ${n} about shipment window ${"x".repeat(n % 5)}`, ...extra }) as unknown as PreparedItem;
const suggestion = (n: number) =>
  ({ id: `s${n}`, headline: `Ask supplier ${n} for a confirmed date on their order`, draft: { audience: "internal", to: null } }) as unknown as ProactiveSuggestion;

describe("needsYouCount", () => {
  it("is the number of rows Needs you lists, for 1, 10 and 60 of each queue", () => {
    for (const n of [1, 10, 60]) {
      const jobs = Array.from({ length: n }, (_, k) => job(k, k % 4 === 3));
      const items = Array.from({ length: n * 2 }, (_, k) => {
        const thread = k % 3 === 0 ? null : `th-${k % 7}`;
        if (k % 5 === 0) return item(k, "todo", thread);
        if (k % 5 === 1) return item(k, "your_call", thread, { options: [{ label: "Yes", reply: "Yes." }] });
        if (k % 5 === 2) return item(k, "reply", thread, { body: "Thanks, confirmed." });
        if (k % 5 === 3) return item(k, "reply", thread, { matter_kind: "wait" });
        return item(k, "job", thread);
      });
      const suggestions = Array.from({ length: n }, (_, k) => suggestion(k));
      const q = dedupeAssistQueues({ jobs, items, suggestions });
      expect(needsYouCount(q)).toBe(pageRows(q).length);
      expect(needsYouCount(q)).toBeGreaterThan(0);
    }
  });

  it("counts to-dos and folds a conversation into one row (the old server count did neither)", () => {
    const q = dedupeAssistQueues({
      jobs: [job(1)],
      items: [
        item(1, "reply", "th-a", { body: "Tuesday works." }),
        item(2, "todo", "th-a"),
        item(3, "your_call", "th-b", { options: [{ label: "Yes", reply: "Yes." }] }),
        item(4, "todo", null),
      ],
    });
    expect(needsYouCount(q)).toBe(4);
    expect(pageRows(q).length).toBe(4);
  });
});
