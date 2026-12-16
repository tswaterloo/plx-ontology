import { act, renderHook } from "@testing-library/react";
import { StrictMode, useEffect, useRef } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AskEvent } from "./types";

const seen: AbortSignal[] = [];
const sentReqs: Record<string, unknown>[] = [];
const stoppedIds: string[] = [];
const stoppedRuns: (string | undefined)[] = [];
const attachedIds: string[] = [];
const fetchedThreads: { thread: string; fresh?: boolean }[] = [];
let pushEvent: ((ev: AskEvent) => void) | null = null;
let finishStream: (() => void) | null = null;
let attachOverride: ((conversationId: string) => AsyncGenerator<AskEvent>) | null = null;
let workThreadOverride: ((thread: string, fresh?: boolean) => Promise<Record<string, unknown>>) | null = null;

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
    if (attachOverride) return attachOverride(conversationId);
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
  getWorkThread: (thread: string, _signal?: AbortSignal, fresh?: boolean) => {
    fetchedThreads.push({ thread, fresh });
    if (workThreadOverride) return workThreadOverride(thread, fresh);
    return Promise.resolve({ resume: { turns: [] } });
  },
  stopAskRun: (conversationId: string, clientRun?: string) => {
    stoppedIds.push(conversationId);
    stoppedRuns.push(clientRun);
    return Promise.resolve({ stopped: true, conversation_id: conversationId });
  },
}));

import { ApiError } from "./errors";
import { RUN_INTERRUPTED_ERROR, STOPPED_ERROR, resetThreadStoreForTests, useAskRunning, useThread } from "./thread";
import { resetSessionCaches } from "./session-cache";

describe("useThread persistent lifecycle", () => {
  beforeEach(() => {
    seen.length = 0;
    sentReqs.length = 0;
    stoppedIds.length = 0;
    stoppedRuns.length = 0;
    attachedIds.length = 0;
    fetchedThreads.length = 0;
    pushEvent = null;
    finishStream = null;
    attachOverride = null;
    workThreadOverride = null;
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
    // the stop names the ask it stops (its own id, sent with the ask): it stops it even when
    // it reaches the API first (12-15)
    expect(stoppedRuns).toEqual([sentReqs[0].client_run]);
    expect(String(sentReqs[0].client_run)).toMatch(/^run-[0-9a-f]{16}$/);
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

  it("a question the run waits on is shown again after a reload, then answered and gone on from", async () => {
    const asked = {
      question_id: "q1",
      question: "Which Croda account do you mean?",
      options: [{ label: "Croda Inc (US)" }, { label: "Croda Canada" }],
      allow_other: true,
    };
    const gate: { open?: () => void } = {};
    attachOverride = (conversationId: string) =>
      (async function* () {
        // the run's snapshot holds the pending question (operator_api.ask_runs)
        yield { event: "ask_person" as const, data: { ...asked, state: "pending" as const } };
        await new Promise<void>((r) => {
          gate.open = r;
        });
        yield { event: "ask_person" as const, data: { ...asked, state: "answered" as const, answer: "Croda Canada", option: "Croda Canada" } };
        yield {
          event: "answer" as const,
          data: {
            answer_id: "a_after_pick",
            question: "Open orders for Croda?",
            conversation_id: conversationId,
            outcome: "answered",
            latency_ms: 10,
            direct_answer: "Croda Canada has two open orders.",
            hidden: { count: 0 },
            freshness: {},
          },
        } as AskEvent;
      })();
    const { result } = renderHook(() => useThread());
    await act(async () => {
      result.current.seed([], {
        conversationId: "reload_ask1",
        activeRun: {
          run_id: "run_ask",
          conversation_id: "reload_ask1",
          question: "Open orders for Croda?",
          started_at: new Date().toISOString(),
          status: "Asking you",
          steps: ["Asking you"],
          streamed: "",
          simple: true,
        },
      });
      await new Promise((r) => setTimeout(r, 20));
    });
    expect(result.current.busy).toBe(true);
    expect(result.current.turns[0].asks?.map((a) => [a.question_id, a.state])).toEqual([["q1", "pending"]]);
    await act(async () => {
      gate.open?.();
      await new Promise((r) => setTimeout(r, 20));
    });
    expect(result.current.turns[0].asks?.map((a) => [a.state, a.answer])).toEqual([["answered", "Croda Canada"]]);
    expect(result.current.turns[0].answer?.direct_answer).toBe("Croda Canada has two open orders.");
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
    expect(result.current.turns[1].stopped).toBe(true);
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

  it("recovers a just-saved answer fresh when /api/ask/runs/{id}/stream returns 404 after a restart", async () => {
    attachOverride = () =>
      (async function* () {
        throw new ApiError(404, "not_found");
        yield undefined as never;
      })();
    workThreadOverride = async () => ({
      resume: {
        turns: [
          {
            question: "How many open POs?",
            answer: {
              answer_id: "a_saved_1156",
              question: "How many open POs?",
              conversation_id: "restart_saved_c1",
              outcome: "answered",
              latency_ms: 15,
              access_label: null,
              direct_answer: "There are 133 open POs.",
              facts: [],
              not_found: [],
              hidden: { count: 0, by_owner: [] },
              conflicts: [],
              freshness: {},
            },
          },
        ],
      },
    });

    const { result } = renderHook(() => useThread());
    await act(async () => {
      result.current.seed([], {
        conversationId: "restart_saved_c1",
        activeRun: {
          run_id: "run_saved",
          conversation_id: "restart_saved_c1",
          question: "How many open POs?",
          started_at: new Date().toISOString(),
          status: "Writing answer",
          steps: ["Writing answer"],
          streamed: "",
          simple: true,
        },
      });
      await new Promise((r) => setTimeout(r, 30));
    });

    expect(fetchedThreads).toEqual([{ thread: "ask:restart_saved_c1", fresh: true }]);
    expect(result.current.turns).toHaveLength(1);
    expect(result.current.turns[0].phase).toBe("done");
    expect(result.current.turns[0].answer?.direct_answer).toBe("There are 133 open POs.");
  });

  it("shows an honest interrupted-restart message with Resend when SSE 404 has no saved answer", async () => {
    attachOverride = () =>
      (async function* () {
        throw new ApiError(404, "not_found");
        yield undefined as never;
      })();
    workThreadOverride = async () => ({ resume: { turns: [] } });

    const { result } = renderHook(() => useThread());
    await act(async () => {
      result.current.seed([], {
        conversationId: "restart_lost_c2",
        activeRun: {
          run_id: "run_lost",
          conversation_id: "restart_lost_c2",
          question: "Summarize today's late POs",
          started_at: new Date().toISOString(),
          status: "Reading records",
          steps: ["Reading records"],
          streamed: "",
          simple: true,
        },
      });
      await new Promise((r) => setTimeout(r, 30));
    });

    expect(fetchedThreads).toEqual([{ thread: "ask:restart_lost_c2", fresh: true }]);
    expect(result.current.turns).toHaveLength(1);
    expect(result.current.turns[0].phase).toBe("error");
    expect(result.current.turns[0].error).toBe(RUN_INTERRUPTED_ERROR);
    expect(result.current.turns[0].retryLabel).toBe("Resend");
  });

  it("a reload after a restart cut the answer off shows the question, says so and offers Resend", async () => {
    // pilot 12-04: the run lived only in the old process; the reload showed nothing
    const { result } = renderHook(() => useThread());
    await act(async () => {
      result.current.seed(
        [{ question: "Earlier question", answer: { direct_answer: "Earlier answer." } as never }],
        {
          conversationId: "restart_cut_c3",
          interruptedRun: { question: "Find all Sage expenses for Robertet in 2025", started_at: "2026-12-04T16:42:00Z", still_running: false },
        },
      );
      await new Promise((r) => setTimeout(r, 10));
    });
    expect(attachedIds).toEqual([]);   // nothing to reattach to
    expect(result.current.turns).toHaveLength(2);
    const cut = result.current.turns[1];
    expect(cut.question).toBe("Find all Sage expenses for Robertet in 2025");
    expect(cut.phase).toBe("error");
    expect(cut.error).toBe(RUN_INTERRUPTED_ERROR);
    expect(cut.retryLabel).toBe("Resend");
  });

  it("does not overwrite a stopped turn if getWorkThread resolves after Stop during SSE 404 recovery", async () => {
    attachOverride = () =>
      (async function* () {
        throw new ApiError(404, "not_found");
        yield undefined as never;
      })();
    let resolveThread: ((v: Record<string, unknown>) => void) | null = null;
    workThreadOverride = () =>
      new Promise<Record<string, unknown>>((resolve) => {
        resolveThread = resolve;
      });

    const { result } = renderHook(() => useThread());
    await act(async () => {
      result.current.seed([], {
        conversationId: "restart_abort_c3",
        activeRun: {
          run_id: "run_abort",
          conversation_id: "restart_abort_c3",
          question: "Check open shipments",
          started_at: new Date().toISOString(),
          status: "Reading records",
          steps: ["Reading records"],
          streamed: "",
          simple: true,
        },
      });
      await new Promise((r) => setTimeout(r, 15));
    });

    // User clicks Stop while getWorkThread recovery is still in-flight
    act(() => result.current.stop());
    expect(result.current.turns[0].phase).toBe("error");
    expect(result.current.turns[0].error).toBe(STOPPED_ERROR);
    expect(result.current.turns[0].stopped).toBe(true);

    // Late getWorkThread response arrives with an answer — must NOT overwrite the stopped turn
    await act(async () => {
      resolveThread?.({
        resume: {
          turns: [
            {
              question: "Check open shipments",
              answer: {
                answer_id: "a_late_abort",
                question: "Check open shipments",
                conversation_id: "restart_abort_c3",
                outcome: "answered",
                latency_ms: 10,
                access_label: null,
                direct_answer: "Stale answer after stop.",
                facts: [],
                not_found: [],
                hidden: { count: 0, by_owner: [] },
                conflicts: [],
                freshness: {},
              },
            },
          ],
        },
      });
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(result.current.turns[0].phase).toBe("error");
    expect(result.current.turns[0].error).toBe(STOPPED_ERROR);
    expect(result.current.turns[0].stopped).toBe(true);
  });

  it("rejects an already-owned prior turn answer on repeated-question SSE 404 and offers Resend", async () => {
    const priorAnswer = {
      answer_id: "a_turn_1",
      question: "How many open POs?",
      conversation_id: "repeat_q_c4",
      outcome: "answered" as const,
      latency_ms: 10,
      access_label: null,
      direct_answer: "Old count: 120 open POs.",
      facts: [],
      not_found: [],
      hidden: { count: 0, by_owner: [] },
      conflicts: [],
      freshness: {},
    };
    attachOverride = () =>
      (async function* () {
        throw new ApiError(404, "not_found");
        yield undefined as never;
      })();
    workThreadOverride = async () => ({
      resume: {
        turns: [{ question: "How many open POs?", answer: priorAnswer }],
      },
    });

    const { result } = renderHook(() => useThread());
    await act(async () => {
      result.current.seed(
        [{ question: "How many open POs?", answer: priorAnswer }],
        {
          conversationId: "repeat_q_c4",
          activeRun: {
            run_id: "run_repeat_2",
            conversation_id: "repeat_q_c4",
            question: "How many open POs?",
            started_at: new Date().toISOString(),
            status: "Reading records",
            steps: ["Reading records"],
            streamed: "",
            simple: true,
          },
        },
      );
      await new Promise((r) => setTimeout(r, 30));
    });

    expect(result.current.turns).toHaveLength(2);
    expect(result.current.turns[0].phase).toBe("done");
    expect(result.current.turns[0].answer?.answer_id).toBe("a_turn_1");
    // Turn 2 must NOT falsely reuse Turn 1's answer_id — it shows the interrupted Resend error
    expect(result.current.turns[1].phase).toBe("error");
    expect(result.current.turns[1].error).toBe(RUN_INTERRUPTED_ERROR);
    expect(result.current.turns[1].retryLabel).toBe("Resend");
  });
});
