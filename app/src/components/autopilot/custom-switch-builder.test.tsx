import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CustomSwitchesSection, localParseSwitch, payloadFromBlueprint, summarizeBlueprint } from "@/components/autopilot/custom-switch-builder";
import type { AssistWorkflow } from "@/lib/api";

function makeWf(overrides: Partial<AssistWorkflow> = {}): AssistWorkflow {
  return {
    workflow_id: "wf_1",
    name: "Follow up on POs over 3 days late",
    instruction: "Follow up on any PO more than 3 days late",
    trigger_kind: "event",
    trigger: {
      event: "po_late",
      days_late: 3,
      active_window: {
        days: ["monday", "tuesday", "wednesday", "thursday", "friday"],
        start: "08:00",
        end: "17:00",
        start_hour: 8,
        end_hour: 17,
      },
      cooldown_minutes: 240,
    },
    trigger_summary: "When any PO is over 3d late · Mon-Fri 8:00 AM to 5:00 PM ET · max once per 4h",
    source_kind: "plain_language",
    source_ref: "",
    status: "active",
    autonomy_mode: "confirm",
    pause_reason: "",
    created_at: "2026-11-28T14:00:00Z",
    updated_at: "2026-11-28T14:00:00Z",
    next_run_at: null,
    last_fired_at: null,
    consecutive_failures: 0,
    backoff_until: null,
    last_error: "",
    runs: [],
    ...overrides,
  };
}

function mockFetch(handlers: Record<string, (method: string, body: unknown) => unknown>) {
  const calls: { method: string; path: string; body: unknown }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      const path = new URL(url, "http://x").pathname;
      const method = (init?.method || "GET").toUpperCase();
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;
      calls.push({ method, path, body });
      const key = `${method} ${path}`;
      const h = handlers[key] ?? handlers[path];
      if (!h) {
        return new Response(JSON.stringify({ message: "Not found" }), {
          status: 404,
          headers: { "content-type": "application/json" },
        });
      }
      return new Response(JSON.stringify(h(method, body)), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }),
  );
  return calls;
}

describe("CustomSwitchesSection", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
  });
  afterEach(cleanup);

  it("localParseSwitch parses hybrid PO late window, schedule, QC hold, and metric threshold prompts", () => {
    const po = localParseSwitch("Follow up on any PO more than 3 days late, weekdays 8am-5pm");
    expect(po.timingTab).toBe("hybrid");
    expect(po.eventKind).toBe("po_late");
    expect(po.daysLate).toBe("3");
    expect(po.windowStart).toBe("08:00");
    expect(po.windowEnd).toBe("17:00");
    expect(summarizeBlueprint(po)).toContain("When PO > 3d late");
    expect(summarizeBlueprint(po)).toContain("Mon-Fri");

    const sched = localParseSwitch("Draft Monday 7:30am overdue receivables briefing");
    expect(sched.timingTab).toBe("schedule");
    expect(sched.cadence).toBe("weekly");
    expect(sched.weekday).toBe("monday");
    expect(sched.timeOfDay).toBe("07:30");

    const qc = localParseSwitch("Watch Teams & mail for QC hold escalations and prepare a summary right away");
    expect(qc.eventKind).toBe("qc_hold");

    const metric = localParseSwitch("Alert me when a top customer's 90-day orders drop over 20%");
    expect(metric.eventKind).toBe("metric_threshold");
    expect(metric.threshold).toBe("20%");

    const payload = payloadFromBlueprint({ ...po, cooldownMinutes: 240, autonomyMode: "auto" });
    expect(payload.autonomy_mode).toBe("auto");
    expect(payload.trigger.cooldown_minutes).toBe(240);
    expect(payload.trigger.days_late).toBe(3);
  });

  it("builds a blueprint from an example chip, runs a dry-run preview, and saves a custom switch", async () => {
    const saved = makeWf();
    const calls = mockFetch({
      "GET /api/assist/workflows": () => ({ status: "ok", reason: "", workflows: [], routines: [], templates: [] }),
      "POST /api/assist/workflows/parse": () => ({
        name: "Follow up on POs more than 3 days late",
        instruction: "Follow up on any PO more than 3 days late",
        trigger_kind: "event",
        trigger: {
          event: "po_late",
          days_late: 3,
          active_window: {
            days: ["monday", "tuesday", "wednesday", "thursday", "friday"],
            start: "08:00",
            end: "17:00",
            start_hour: 8,
            end_hour: 17,
          },
        },
        trigger_summary: "When any PO is over 3d late · Mon-Fri 8:00 AM to 5:00 PM ET",
        autonomy_mode: "confirm",
      }),
      "POST /api/assist/workflows/dry-run": () => ({
        ok: true,
        trigger_kind: "event",
        trigger: { event: "po_late", days_late: 3 },
        trigger_summary: "When any PO is over 3d late · Mon-Fri 8:00 AM to 5:00 PM ET",
        autonomy_mode: "confirm",
        next_run_at: null,
        in_active_window: true,
        matched_count: 1,
        matches: [{ note: "PO 1042 from Croda is 5 days late", detail: "Follow up on any PO more than 3 days late" }],
        summary: "Found 1 recent matching item in the last 14 days. Inside active window right now.",
      }),
      "POST /api/assist/workflows": () => saved,
    });

    render(<CustomSwitchesSection />);
    await userEvent.click(screen.getByRole("button", { name: /Follow up on any PO more than 3 days late/i }));

    expect(await screen.findByTestId("switch-blueprint")).toBeTruthy();
    expect(screen.getByTestId("hybrid-active-window")).toBeTruthy();

    // Test / Dry run inside blueprint before saving
    await userEvent.click(screen.getByTestId("blueprint-dry-run-btn"));
    expect(await screen.findByTestId("blueprint-dry-run-result")).toBeTruthy();
    expect(screen.getByText(/PO 1042 from Croda is 5 days late/)).toBeTruthy();

    // Save switch
    await userEvent.click(screen.getByTestId("save-switch-btn"));
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.path === "/api/assist/workflows")).toBe(true));
    expect(await screen.findByTestId("custom-switch-row")).toBeTruthy();
  });

  it("toggles live autonomy mode, edits timing inline, tests, and deletes a saved switch", async () => {
    let current = makeWf();
    const calls = mockFetch({
      "GET /api/assist/workflows": () => ({ status: "ok", reason: "", workflows: [current], routines: [], templates: [] }),
      "PATCH /api/assist/workflows/wf_1": (_m, body) => {
        const b = body as Record<string, unknown>;
        current = {
          ...current,
          ...(typeof b.autonomy_mode === "string" ? { autonomy_mode: b.autonomy_mode as AssistWorkflow["autonomy_mode"] } : {}),
          ...(typeof b.trigger_kind === "string" ? { trigger_kind: b.trigger_kind as AssistWorkflow["trigger_kind"] } : {}),
        };
        return current;
      },
      "POST /api/assist/workflows/wf_1/pause": () => {
        current = { ...current, status: "paused" };
        return current;
      },
      "POST /api/assist/workflows/wf_1/resume": () => {
        current = { ...current, status: "active" };
        return current;
      },
      "DELETE /api/assist/workflows/wf_1": () => ({ ...current, status: "stopped" }),
    });

    render(<CustomSwitchesSection />);
    await screen.findByTestId("custom-switch-row");

    // Toggle Off
    await userEvent.click(screen.getByRole("radio", { name: "Off" }));
    await waitFor(() => expect(calls.some((c) => c.path === "/api/assist/workflows/wf_1/pause")).toBe(true));

    // Toggle Confirm
    await userEvent.click(screen.getByRole("radio", { name: "Confirm" }));
    await waitFor(() => expect(calls.some((c) => c.path === "/api/assist/workflows/wf_1/resume")).toBe(true));

    // Expand Timing & triggers panel and save
    await userEvent.click(screen.getByTestId("custom-switch-timing-toggle"));
    expect(screen.getByTestId("custom-switch-timing-panel")).toBeTruthy();
    await userEvent.click(screen.getByRole("tab", { name: /On a schedule/i }));
    await userEvent.click(screen.getByRole("button", { name: "Save timing" }));
    await waitFor(() =>
      expect(
        calls.some(
          (c) =>
            c.method === "PATCH" &&
            c.path === "/api/assist/workflows/wf_1" &&
            (c.body as { trigger_kind?: string })?.trigger_kind === "schedule",
        ),
      ).toBe(true),
    );

    // Delete switch
    await userEvent.click(screen.getByRole("button", { name: /Delete Follow up on POs/i }));
    await waitFor(() => expect(screen.queryByTestId("custom-switch-row")).toBeNull());
  });
});
