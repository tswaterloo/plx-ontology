import { act, renderHook } from "@testing-library/react";
import { StrictMode, useEffect, useRef } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AskEvent } from "./types";

const seen: AbortSignal[] = [];
const sentReqs: Record<string, unknown>[] = [];
const stoppedIds: string[] = [];
const attachedIds: string[] = [];
let pushEvent: ((ev: AskEvent) => void) | null = null;
let finishStream: (() => void) | null = null;

vi.mock("./api", () => ({
  ask: (req: Record<string, unknown>, signal: AbortSignal) => {
    seen.push(signal);
    sentReqs.push(req);
    return (async function* () {
      const queue: AskEvent[] = [];
      let wake: (() => void) | null = null;
      let done = false;
      pushEvent = (ev) => {
        queue.push(ev);
        wake?.();
      };
      finishStream = () => {
        done = true;
        wake?.();
      };
      signal.addEventListener("abort", () => {
        done = true;
        wake?.();
      });
      while (!done || queue.length > 0) {
        if (queue.length > 0) {
          yield queue.shift()!;
        } else {
          await new Promise<void>((r) => {
            wake = r;
          });
          wake = null;
        }
      }
    })();
  },
  attachAskRun: (conversationId: string) => {
    attachedIds.push(conversationId);
    return (async function* () {
      yield { event: "status" as const, data: { step: "reading", message: "Still reading", elapsed_ms: 5 } };
      yield {
        event: "answer" as const,
        data: {
          answer_id: "a_resumed",
          question: "Soapbox shipments",
          conversation_id: conversationId,
          outcome: "answered",
          latency_ms: 10,
          access_label: null,
          direct_answer: "Resumed answer after reload.",
          facts: [],
          not_found: [],
          hidden: { count: 0, by_owner: [] },
          conflicts: [],
          freshness: {},
        },
      };
    })();
  },
  stopAskRun: (conversationId: string) => {
    stoppedIds.push(conversationId);
    return Promise.resolve({ stopped: true, conversation_id: conversationId });
  },
}));

import { resetThreadStoreForTests, useAskRunning, useThread } from "./thread";
import { resetSessionCaches } from "./session-cache";

describe("useThread persistent lifecycle", () => {
  beforeEach(() => {
    seen.length = 0;
    sentReqs.length = 0;
    stoppedIds.length = 0;
    attachedIds.length = 0;
    pushEvent = null;
    finishStream = null;
    resetThreadStoreForTests();
  });

  it("a moved door or refused-session header keeps a running Ask; a new person ends it", async () => {
    // 12-01: a door blip blanked 3 of 3 long runs mid-answer while the server kept running them
    const h = renderHook(() => useThread());
    await act(async () => {
      void h.result.current.run("Prepare a meeting brief", undefined, undefined, [], {}, {
        promptPrefix: '[Ported context: Meeting - Weekly catchup]\n{"mailbox":"2fa886e4"}',
        spaceLabel: "Meeting: Weekly catchup",
      });
      await new Promise((r) => setTimeout(r, 10));
    });
    // the page's context goes as data; the question is the person's own words
    expect(sentReqs[0].question).toBe("Prepare a meeting brief");
    expect(String(sentReqs[0].ported)).toContain("Weekly catchup");
    act(() => resetSessionCaches("reads"));
    await act(async () => {
      pushEvent?.({ event: "status", data: { step: "reading", message: "Checking mail", elapsed_ms: 20 } });
      await new Promise((r) => setTimeout(r, 10));
    });
    expect(seen[0].aborted).toBe(false);
    expect(h.result.current.busy).toBe(true);
    expect(h.result.current.turns[0].status).toBe("Checking mail");
    act(() => resetSessionCaches());
    expect(seen[0].aborted).toBe(true);
    expect(h.result.current.turns).toHaveLength(0);
  });

  it("keeps an in-flight answer running across route unmount/remount and only stops on explicit Stop", async () => {
    const first = renderHook(
      () => {
        const t = useThread();
        const started = useRef(false);
        useEffect(() => {
          if (started.current) return;
          started.current = true;
          void t.run("Soapbox shipments?");
        }, [t]);
        return t;
      },
      { wrapper: StrictMode },
    );
    const nav = renderHook(() => useAskRunning());

    await act(async () => {
      await new Promise((r) => setTimeout(r, 10));
    });
    expect(seen).toHaveLength(1);
    expect(seen[0].aborted).toBe(false);
    expect(first.result.current.busy).toBe(true);
    expect(nav.result.current.anyRunning).toBe(true);
    const cid = first.result.current.conversationId;
    expect(cid).toBeTruthy();

    // Clicking away from /ask unmounts the page: MUST NOT abort the stream!
    first.unmount();
    await act(async () => {
      await new Promise((r) => setTimeout(r, 10));
    });
    expect(seen[0].aborted).toBe(false);
    expect(nav.result.current.anyRunning).toBe(true);

    // Events arriving while away still update the persistent store.
    await act(async () => {
      pushEvent?.({ event: "status", data: { step: "reading", message: "Checking mail", elapsed_ms: 20 } });
      await new Promise((r) => setTimeout(r, 10));
    });

    // Clicking back to /ask immediately sees the live streaming turn and progress.
    const second = renderHook(() => useThread());
    expect(second.result.current.busy).toBe(true);
    expect(second.result.current.turns).toHaveLength(1);
    expect(second.result.current.turns[0].status).toBe("Checking mail");

    // Clicking New chat (reset) opens a blank composer without cancelling the background run!
    act(() => second.result.current.reset());
    expect(second.result.current.turns).toHaveLength(0);
    expect(seen[0].aborted).toBe(false);
    expect(nav.result.current.anyRunning).toBe(true);

    // Selecting the running chat again and pressing explicit Stop cancels it and notifies server.
    act(() => {
      expect(second.result.current.select(cid!)).toBe(true);
    });
    act(() => second.result.current.stop());
    expect(seen[0].aborted).toBe(true);
    expect(stoppedIds).toEqual([cid]);
    expect(nav.result.current.anyRunning).toBe(false);
    finishStream?.();
    second.unmount();
    nav.unmount();
  });

  it("reattaches to an active server run when seeding after a browser reload", async () => {
    const { result } = renderHook(() => useThread());
    await act(async () => {
      result.current.seed([], {
        conversationId: "reload_c1",
        activeRun: {
          run_id: "run_1",
          conversation_id: "reload_c1",
          question: "Soapbox shipments",
          started_at: new Date().toISOString(),
          status: "Reading mail",
          steps: ["Reading mail"],
          streamed: "",
          simple: false,
        },
      });
      await new Promise((r) => setTimeout(r, 20));
    });
    expect(attachedIds).toEqual(["reload_c1"]);
    expect(result.current.turns).toHaveLength(1);
    expect(result.current.turns[0].phase).toBe("done");
    expect(result.current.turns[0].answer?.direct_answer).toBe("Resumed answer after reload.");
  });

  it("queues follow-ups in the stream, supports removeQueued, and auto-dispatches the next queued follow-up when the current turn finishes", async () => {
    const { result } = renderHook(() => useThread());

    act(() => {
      void result.current.run("Which POs are late?", undefined, undefined, [], {}, {
        promptPrefix: "Focus on Purchasing:",
        spaceLabel: "Purchasing",
      });
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 10));
    });
    expect(result.current.busy).toBe(true);
    expect(result.current.turns[0].question).toBe("Which POs are late?");
    expect(result.current.turns[0].spaceLabel).toBe("Purchasing");
    expect(sentReqs[0].question).toBe("Which POs are late?");
    expect(sentReqs[0].ported).toBe("Focus on Purchasing:");

    // Queue two follow-ups while busy, then remove the second one
    act(() => {
      result.current.queue("Break down by supplier");
      result.current.queue("Discard this one");
    });
    expect(result.current.queued).toHaveLength(2);
    expect(result.current.queued[0].question).toBe("Break down by supplier");

    act(() => {
      result.current.removeQueued(result.current.queued[1].id);
    });
    expect(result.current.queued).toHaveLength(1);

    // Finish the first turn: the queued follow-up automatically starts!
    await act(async () => {
      pushEvent?.({
        event: "answer",
        data: {
          answer_id: "a1",
          question: "Which POs are late?",
          conversation_id: result.current.conversationId!,
          outcome: "answered",
          latency_ms: 10,
          access_label: null,
          direct_answer: "3 POs are late.",
          facts: [],
          not_found: [],
          hidden: { count: 0, by_owner: [] },
          conflicts: [],
          freshness: {},
        },
      });
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(result.current.queued).toHaveLength(0);
    expect(result.current.turns).toHaveLength(2);
    expect(result.current.turns[1].question).toBe("Break down by supplier");
    expect(result.current.turns[1].phase).toBe("thinking");
    expect(seen).toHaveLength(2);

    // Steer immediately stops the active second turn and starts the steering turn
    act(() => {
      void result.current.steer("Actually only show overdue CAD orders");
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 15));
    });
    expect(seen[1].aborted).toBe(true);
    expect(result.current.turns).toHaveLength(3);
    expect(result.current.turns[1].phase).toBe("error");
    expect(result.current.turns[1].error).toContain("Stopped");
    expect(result.current.turns[2].question).toBe("Actually only show overdue CAD orders");
    expect(result.current.turns[2].phase).toBe("thinking");

    // Promote a queued card via sendQueuedNow
    act(() => {
      result.current.queue("Now show top 5 vendors");
    });
    const qid = result.current.queued[0].id;
    act(() => {
      void result.current.sendQueuedNow(qid);
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 15));
    });
    expect(result.current.queued).toHaveLength(0);
    expect(seen[2].aborted).toBe(true);
    expect(result.current.turns[3].question).toBe("Now show top 5 vendors");

    finishStream?.();
  });

  it("strips ported context prefixes when hydrating persisted turns via seed", () => {
    const { result } = renderHook(() => useThread("ask"));
    const wire = [
      "[Ported context: Meeting - Weekly catchup]",
      "Details:",
      "- When: Tomorrow 10:00",
      "---",
      "Use the ported context above together with verified workspace records to answer.",
      "What open orders should we discuss?",
    ].join("\n");

    act(() => {
      result.current.seed(
        [
          {
            question: wire,
            answer: {
              answer_id: "a_port_1",
              question: wire,
              conversation_id: "conv_port_1",
              outcome: "answered",
              latency_ms: 12,
              access_label: null,
              direct_answer: "Two open orders need review.",
              facts: [],
              not_found: [],
              hidden: { count: 0, by_owner: [] },
              conflicts: [],
              freshness: {},
            },
          },
        ],
        { conversationId: "conv_port_1" },
      );
    });

    expect(result.current.turns).toHaveLength(1);
    expect(result.current.turns[0].question).toBe("What open orders should we discuss?");
    expect(result.current.turns[0].spaceLabel).toBe("Meeting · Weekly catchup");
  });

  it("restores a re-checked saved answer with its note and a withheld one as a notice with its reason", () => {
    const { result } = renderHook(() => useThread("ask"));
    const why = "A source of this answer is no longer open to you.";
    act(() => {
      result.current.seed(
        [
          {
            question: "What were our sales last month?",
            answer: {
              answer_id: "a_re_1", question: "What were our sales last month?", conversation_id: "conv_re_1",
              outcome: "answered", latency_ms: 12, access_label: null, direct_answer: "1.31M CAD.",
              facts: [], not_found: [], hidden: { count: 0, by_owner: [] }, conflicts: [], freshness: {},
            },
            rechecked: "Re-checked against your access now.",
          },
          { question: "Where is PO 5598?", answer: null, withheld: why },
        ],
        { conversationId: "conv_re_1" },
      );
    });
    const [kept, held] = result.current.turns;
    expect([kept.phase, kept.rechecked]).toEqual(["done", "Re-checked against your access now."]);
    expect([held.phase, held.error, held.notice]).toEqual(["error", why, "withheld"]);
  });
});
