import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AssistWorkflow } from "@/lib/api";

const m = vi.hoisted(() => ({
  getAssistWorkflows: vi.fn(),
  updateAssistWorkflow: vi.fn(),
  pauseAssistWorkflow: vi.fn(),
  resumeAssistWorkflow: vi.fn(),
  createAssistWorkflow: vi.fn(),
}));
vi.mock("@/lib/api", () => ({
  getAssistWorkflows: (...a: unknown[]) => m.getAssistWorkflows(...a),
  updateAssistWorkflow: (...a: unknown[]) => m.updateAssistWorkflow(...a),
  pauseAssistWorkflow: (...a: unknown[]) => m.pauseAssistWorkflow(...a),
  resumeAssistWorkflow: (...a: unknown[]) => m.resumeAssistWorkflow(...a),
  createAssistWorkflow: (...a: unknown[]) => m.createAssistWorkflow(...a),
  deleteAssistWorkflow: vi.fn(),
  parseAssistWorkflow: vi.fn(),
  runAssistWorkflow: vi.fn(),
  stopAssistWorkflow: vi.fn(),
  peekFresh: () => undefined,
  peekSessionFresh: () => undefined,
}));
vi.mock("../shell", () => ({ useW: () => ({ tell: vi.fn(), openRecord: vi.fn(), search: vi.fn() }) }));
vi.mock("@/components/autopilot/assist-workflows", () => ({ AssistWorkflowsView: () => null }));
vi.mock("@/components/ui/sidebar-pin-button", () => ({ SidebarPinButton: () => null }));

import { WorkflowStudio } from "./studio";

const wf = (over: Partial<AssistWorkflow> = {}): AssistWorkflow => ({
  workflow_id: "wf1", name: "Chase late POs", instruction: "Draft a chase to each late supplier.",
  trigger_kind: "event", trigger: { event: "po_late", cooldown_minutes: 240, active_window: { days: ["monday"], start: "08:00", end: "17:00", start_hour: 8, end_hour: 17 } },
  trigger_summary: "When any PO goes late", source_kind: "plain_language", source_ref: "", status: "active", autonomy_mode: "auto",
  pause_reason: "", created_at: "2026-11-30T12:00:00Z", updated_at: "2026-11-30T12:00:00Z", consecutive_failures: 0, last_error: "", runs: [],
  ...over,
});

beforeEach(() => {
  vi.clearAllMocks();
  m.getAssistWorkflows.mockResolvedValue({ status: "ok", workflows: [wf()], templates: [], routines: [] });
});

describe("Your routines: one place for Off / Confirm / Auto, how often and active hours", () => {
  it("an existing Auto workflow reads Auto (never 'you confirm every change') and Off turns it off and pauses it", async () => {
    m.updateAssistWorkflow.mockResolvedValue(wf({ autonomy_mode: "off" }));
    m.pauseAssistWorkflow.mockResolvedValue(wf({ autonomy_mode: "off", status: "paused" }));
    render(<WorkflowStudio />);
    expect(await screen.findByText(/Auto: goes out without your click/)).toBeTruthy();
    expect(screen.queryByText("You confirm every change")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Who approves/ }));
    expect(screen.getByTestId("studio-approval")).toHaveTextContent("Auto");
    fireEvent.click(screen.getByRole("radio", { name: "Off" }));
    await waitFor(() => expect(m.updateAssistWorkflow).toHaveBeenCalledWith("wf1", { autonomy_mode: "off" }));
    await waitFor(() => expect(m.pauseAssistWorkflow).toHaveBeenCalledWith("wf1"));
    await waitFor(() => expect(screen.getByTestId("studio-approval")).toHaveTextContent("Off"));
  });

  it("shows the stored limit and active hours, and a save sends them back with the trigger (never resetting Auto)", async () => {
    m.updateAssistWorkflow.mockImplementation(async (_id: string, body: Partial<AssistWorkflow>) => wf({ ...body }));
    render(<WorkflowStudio />);
    await screen.findByTestId("studio-limits");
    expect(screen.getByTestId("studio-window-toggle")).toBeChecked();
    fireEvent.change(screen.getByDisplayValue("Chase late POs"), { target: { value: "Chase late POs daily" } });
    fireEvent.click(screen.getByRole("button", { name: /Save changes/ }));
    await waitFor(() => expect(m.updateAssistWorkflow).toHaveBeenCalledTimes(1));
    const body = m.updateAssistWorkflow.mock.calls[0][1] as Record<string, unknown>;
    expect(body).not.toHaveProperty("autonomy_mode");
    expect(body.trigger).toMatchObject({ cooldown_minutes: 240, active_window: { days: ["monday"], start: "08:00", end: "17:00" } });
  });
});
