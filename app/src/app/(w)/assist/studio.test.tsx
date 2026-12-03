import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AssistWorkflow } from "@/lib/api";
import { setViewingAs } from "@/lib/view-as";

const m = vi.hoisted(() => ({
  getAssistWorkflows: vi.fn(),
  updateAssistWorkflow: vi.fn(),
  pauseAssistWorkflow: vi.fn(),
  resumeAssistWorkflow: vi.fn(),
  createAssistWorkflow: vi.fn(),
  authMe: { principal: "employee:demo-ops", display_name: "Sam Ops", owner: false, ops_reader: false, roles: ["Warehouse"] } as {
    principal: string;
    display_name: string;
    owner: boolean;
    ops_reader?: boolean;
    roles: string[];
  },
}));
vi.mock("@/components/auth", () => ({
  useAuth: () => ({ state: { status: "signed-in", me: m.authMe } }),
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
  setViewingAs(null);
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

  it("hides internal Mission Control templates from non-admin users and ranks Warehouse templates ahead of AP/AR review", async () => {
    m.authMe = { principal: "employee:demo-wh", display_name: "Sam Ops", owner: false, ops_reader: false, roles: ["Warehouse"] };
    m.getAssistWorkflows.mockResolvedValue({
      status: "ok",
      workflows: [],
      routines: [],
      templates: [
        { template_id: "ap-ar-overdue-review", name: "Weekly AP and AR overdue review", description: "AP/AR review", trigger_kind: "schedule", trigger: { cadence: "weekly", weekday: "monday", hour: 9, minute: 0 }, trigger_summary: "Every Monday at 9:00 AM ET", instruction: "Review overdue AR and AP" },
        { template_id: "mc-question-prep", name: "Prepare an answer when a Mission Control question arrives", description: "MC question", trigger_kind: "event", trigger: { event: "mc_question" }, trigger_summary: "When a Mission Control question arrives", instruction: "Answer MC question" },
        { template_id: "customer-order-status-digest", name: "Customer order status and backorder digest", description: "Order digest", trigger_kind: "schedule", trigger: { cadence: "weekdays", hour: 8, minute: 30 }, trigger_summary: "Every weekday at 8:30 AM ET", instruction: "Summarize customer orders" },
        { template_id: "late-pos-weekly", name: "Weekly late POs by supplier", description: "Late POs", trigger_kind: "schedule", trigger: { cadence: "weekly", weekday: "monday", hour: 8, minute: 0 }, trigger_summary: "Every Monday at 8:00 AM ET", instruction: "List late POs" },
      ],
    });
    render(<WorkflowStudio />);
    const tplList = await screen.findByTestId("studio-templates");
    expect(tplList.textContent).not.toContain("Mission Control");
    const items = Array.from(tplList.querySelectorAll("button")).map((b) => b.textContent ?? "");
    expect(items).toHaveLength(3);
    expect(items[0]).toContain("Customer order status and backorder digest");
    expect(items[1]).toContain("Weekly late POs by supplier");
    expect(screen.getByDisplayValue("Customer order status and backorder digest")).toBeInTheDocument();
  });

  it("during View-As, hides internal Mission Control templates and preserves server template order even when signed in as owner", async () => {
    m.authMe = { principal: "employee:demo-owner", display_name: "Demo Owner", owner: true, ops_reader: true, roles: ["Owner"] };
    setViewingAs({ key: "0123456789abcdef0123", name: "Sam Ops" });
    m.getAssistWorkflows.mockResolvedValue({
      status: "ok",
      workflows: [],
      routines: [],
      templates: [
        { template_id: "qc-hold-impact", name: "QC hold impact alert", description: "QC hold", trigger_kind: "event", trigger: { event: "qc_hold" }, trigger_summary: "When a batch goes on QC hold", instruction: "List affected orders" },
        { template_id: "mc-question-prep", name: "Prepare an answer when a Mission Control question arrives", description: "MC question", trigger_kind: "event", trigger: { event: "mc_question" }, trigger_summary: "When a Mission Control question arrives", instruction: "Answer MC question" },
        { template_id: "daily-morning-brief", name: "Daily morning brief", description: "Morning brief", trigger_kind: "schedule", trigger: { cadence: "weekdays", hour: 8, minute: 0 }, trigger_summary: "Every weekday at 8:00 AM ET", instruction: "Summarize priorities" },
      ],
    });
    render(<WorkflowStudio />);
    const tplList = await screen.findByTestId("studio-templates");
    expect(tplList.textContent).not.toContain("Mission Control");
    const items = Array.from(tplList.querySelectorAll("button")).map((b) => b.textContent ?? "");
    expect(items).toHaveLength(2);
    expect(items[0]).toContain("QC hold impact alert");
    expect(items[1]).toContain("Daily morning brief");
  });
});
