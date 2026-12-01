import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AssistJob, PreparedItem } from "@/lib/api";
import { ApiError } from "@/lib/errors";
import type { ProactiveSuggestion } from "@/lib/types";

const mocks = vi.hoisted(() => ({
  tell: vi.fn(),
  openRecord: vi.fn(),
  search: vi.fn(),
  getAssistJobs: vi.fn(),
  getAutopilotDrafts: vi.fn(),
  getSuggestions: vi.fn(),
  getActionStates: vi.fn(),
  getAssistWorkflows: vi.fn(),
  createAssistWorkflow: vi.fn(),
  requestAssistJob: vi.fn(),
  decideAutopilotItem: vi.fn(),
  reopenAutopilotItem: vi.fn(),
  getAutopilot: vi.fn(),
  viewingAs: null as { key: string; name: string } | null,
  searchParams: new URLSearchParams(),
}));

vi.mock("next/navigation", () => ({
  useSearchParams: () => mocks.searchParams,
}));

vi.mock("../shell", () => ({
  Avatar: ({ name }: { name: string }) => <span>{name}</span>,
  Who: ({ name }: { name?: string | null }) => <span>{name ?? "System"}</span>,
  useW: () => ({ tell: mocks.tell, openRecord: mocks.openRecord, search: mocks.search }),
}));

vi.mock("../glass", () => ({
  Glass: ({ children, className }: { children?: React.ReactNode; className?: string }) => <div className={className}>{children}</div>,
  GlassSelect: ({
    options,
    value,
    onChange,
    label,
  }: {
    options: readonly (readonly [string, string])[];
    value: string;
    onChange: (v: string) => void;
    label: string;
  }) => (
    <select aria-label={label} value={value} onChange={(e) => onChange(e.target.value)}>
      {options.map(([k, l]) => (
        <option key={k} value={k}>
          {l}
        </option>
      ))}
    </select>
  ),
  LiquidGlidePill: () => null,
  PageBar: () => null,
  SlideSeg: ({
    options,
    value,
    onChange,
  }: {
    options: readonly (readonly [string, string])[];
    value: string;
    onChange: (v: string) => void;
  }) => (
    <div role="tablist">
      {options.map(([k, l]) => (
        <button key={k} type="button" role="tab" aria-selected={value === k} onClick={() => onChange(k)}>
          {l}
        </button>
      ))}
    </div>
  ),
  useGlass: () => ({ current: null }),
}));

vi.mock("@/components/autopilot/prepared-feedback", () => ({
  PreparedFeedback: () => <div data-testid="prepared-feedback-mock" />,
}));

vi.mock("@/components/auth", () => ({
  useAuth: () => ({ state: { status: "signed-in", me: { display_name: "Alex", email: "alex@example.com", owner: true, roles: [] } } }),
}));

vi.mock("@/lib/view-as", () => ({
  viewingAs: () => mocks.viewingAs,
  onViewingAs: () => () => undefined,
}));

vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  getAssistJobs: (...a: unknown[]) => mocks.getAssistJobs(...a),
  getAutopilotDrafts: (...a: unknown[]) => mocks.getAutopilotDrafts(...a),
  getSuggestions: (...a: unknown[]) => mocks.getSuggestions(...a),
  getActionStates: (...a: unknown[]) => mocks.getActionStates(...a),
  getAssistWorkflows: (...a: unknown[]) => mocks.getAssistWorkflows(...a),
  createAssistWorkflow: (...a: unknown[]) => mocks.createAssistWorkflow(...a),
  requestAssistJob: (...a: unknown[]) => mocks.requestAssistJob(...a),
  decideAutopilotItem: (...a: unknown[]) => mocks.decideAutopilotItem(...a),
  reopenAutopilotItem: (...a: unknown[]) => mocks.reopenAutopilotItem(...a),
  getAutopilot: (...a: unknown[]) => mocks.getAutopilot(...a),
}));

import WAssist, { jobStatusLabel, resolveAssistTabParam } from "./page";

function makeJob(): AssistJob {
  return {
    job_id: "job-ready-1",
    text: "Chase PO100109 with Jordan [Prepare all required cross-system writes]",
    status: "finished",
    reason: "",
    message: "",
    progress: "",
    requested_at: "2026-12-01T10:00:00Z",
    summary: "Prepared supplier follow-up for PO100109.",
    checklist: [
      { text: "Verify quantity on PO100109" },
      { text: "Confirm delivery dock" },
    ],
    found: "",
    not_found: "",
    nothing: "",
    planned: 1,
    unread: [],
    fallbacks: [],
    plan_reads: [],
    unread_reads: [],
    pieces: [
      {
        n: 1,
        title: "Email Jordan on PO100109",
        instruction: "Email Jordan on PO100109",
        status: "prepared",
        why: "",
        message: "",
        summary: "Draft ready",
        reply: "Hi Jordan, checking on PO100109.",
        ask: null,
        proposals: [
          {
            tool: "send_email",
            arguments: {
              system: "Mail",
              change: { to: ["jordan@supplier.example"], subject: "PO100109 ETA", body: "Hi Jordan, checking on PO100109." },
            },
          },
        ],
        todos: [],
        note: "",
        warning: "",
        nothing: "",
        held_back: [],
        reads: [],
        tool_reads: [],
        reads_traced: false,
        records_unread: [],
        unread_reads: [],
        planned_records: ["PurchaseOrder:bc:PO100109"],
        decision: "",
        edited_text: "",
        prepared_ids: {},
      },
    ],
  };
}

function makeTodo(): PreparedItem {
  return {
    item_id: "todo-abc",
    sender: "sam@petra.com",
    channel: "teams",
    subject: "Review AO-26334E schedule",
    message: "Please check AO-26334E before Friday",
    kind: "todo",
    to: [],
    cc: [],
    body: "",
    edited: false,
    ask: "Check AO-26334E schedule",
    facts: [],
    created_at: "2026-12-01T08:00:00Z",
  };
}

describe("Assist overhaul: 4+2 tab consolidation, split pane, checkboxes, composer, and undo/history", () => {
  beforeEach(() => {
    Object.defineProperty(window, "matchMedia", {
      writable: true,
      value: vi.fn().mockImplementation((query: string) => ({
        matches: query.includes("1024"),
        media: query,
        onchange: null,
        addListener: vi.fn(),
        removeListener: vi.fn(),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        dispatchEvent: vi.fn(),
      })),
    });
    mocks.searchParams = new URLSearchParams();
    mocks.viewingAs = null;
    window.sessionStorage.clear();
    mocks.getAssistJobs.mockResolvedValue({ status: "ok", reason: "", jobs: [makeJob()] });
    mocks.getAutopilotDrafts.mockResolvedValue({ status: "ok", items: [makeTodo()] });
    mocks.getSuggestions.mockResolvedValue({ status: "read", total: 0, more: 0, items: [] });
    mocks.getActionStates.mockResolvedValue({ cards: {} });
    mocks.getAssistWorkflows.mockResolvedValue({ status: "ok", workflows: [], templates: [], routines: [] });
    mocks.createAssistWorkflow.mockResolvedValue({ workflow_id: "wf-sug-1", name: "Chase PO100222" });
    mocks.getAutopilot.mockResolvedValue({ my_drafts: [], my_opt_ins: [] });
    mocks.decideAutopilotItem.mockResolvedValue({ item_id: "todo-abc" });
    mocks.reopenAutopilotItem.mockResolvedValue({ ok: true });
    mocks.requestAssistJob.mockResolvedValue({
      ...makeJob(),
      job_id: "job-new-2",
      text: "Check late PO-346",
      status: "running",
      pieces: [],
    });
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("maps all legacy ?tab= query parameters cleanly onto the 4 primary + 2 secondary tabs", () => {
    expect(resolveAssistTabParam(null)).toEqual({ tab: "ready" });
    expect(resolveAssistTabParam("overview")).toEqual({ tab: "ready" });
    expect(resolveAssistTabParam("everything")).toEqual({ tab: "ready" });
    expect(resolveAssistTabParam("suggestions")).toEqual({ tab: "ready", readySub: "suggestions" });
    expect(resolveAssistTabParam("messages")).toEqual({ tab: "inbox" });
    expect(resolveAssistTabParam("replies")).toEqual({ tab: "inbox" });
    expect(resolveAssistTabParam("tasks")).toEqual({ tab: "inbox" });
    expect(resolveAssistTabParam("working")).toEqual({ tab: "working" });
    expect(resolveAssistTabParam("done")).toEqual({ tab: "history" });
    expect(resolveAssistTabParam("log")).toEqual({ tab: "history", historySub: "activity" });
    expect(resolveAssistTabParam("workflows")).toEqual({ tab: "automations", autoSub: "workflows" });
    expect(resolveAssistTabParam("switches")).toEqual({ tab: "automations", autoSub: "switches" });
    expect(resolveAssistTabParam("automations", null, "workflows")).toEqual({ tab: "automations", autoSub: "workflows" });
    expect(resolveAssistTabParam("memory")).toEqual({ tab: "memory" });
  });

  it("never shows 'Finished' when pieces still await approval", () => {
    const job = makeJob();
    expect(jobStatusLabel(job)).toBe("Ready for your approval");
    const completedJob = { ...job, pieces: [{ ...job.pieces[0], decision: "approved" as const }] };
    expect(jobStatusLabel(completedJob)).toBe("Completed");
  });

  it("defaults to Ready for you with 4 primary tabs, renders desktop split pane, clickable chips, controlled checkboxes, and closes New job composer on submit", async () => {
    render(<WAssist />);

    await screen.findByTestId("assist-split-pane");

    // 4 primary tabs + 2 secondary controls
    const readyTab = screen.getByRole("tab", { name: /Ready for you/i });
    expect(readyTab).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("tab", { name: /Inbox & Tasks/i })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /Working/i })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /History/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Automations/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Memory/i })).toBeInTheDocument();

    // Clean stripped job title & non-contradictory status in right detail pane
    expect(screen.getByTestId("assist-detail-title")).toHaveTextContent("Chase PO100109 with Jordan");
    expect(screen.getByTestId("assist-detail-title").textContent).not.toContain("[Prepare all required");
    expect(screen.getByTestId("assist-job-meta")).toHaveTextContent("Ready for your approval");

    // Controlled checklist checkboxes update checked count
    expect(screen.getByTestId("checklist-progress")).toHaveTextContent("0 of 2 checked");
    const cbs = screen.getByTestId("assist-job-checklist").querySelectorAll<HTMLInputElement>('input[type="checkbox"]');
    fireEvent.click(cbs[0]);
    expect(screen.getByTestId("checklist-progress")).toHaveTextContent("1 of 2 checked");

    // Clickable record chips in queue list (no dead spans)
    const poChip = screen.getByTestId("assist-split-pane").querySelector<HTMLButtonElement>("button.chip.k-po");
    expect(poChip?.textContent).toBe("PO100109");

    // New job composer closes cleanly on submit
    fireEvent.click(screen.getByRole("button", { name: /New job/i }));
    expect(screen.getByTestId("assist-new-job-form")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Give Assist a job"), { target: { value: "Check late PO-346" } });
    fireEvent.click(screen.getByRole("button", { name: /Start job/i }));

    await waitFor(() => expect(mocks.requestAssistJob).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.queryByTestId("assist-new-job-form")).toBeNull());
  });

  it("moves acted-on Inbox items into History with Undo toast and allows reopening", async () => {
    render(<WAssist />);
    await screen.findByTestId("assist-split-pane");

    // Switch to Inbox & Tasks
    fireEvent.click(screen.getByRole("tab", { name: /Inbox & Tasks/i }));
    await waitFor(() => expect(screen.getByTestId("assist-detail-title")).toHaveTextContent("Review AO-26334E schedule"));

    // Click Tomorrow -> sends valid ISO `until`, fires Undo toast, moves to History
    fireEvent.click(screen.getByRole("button", { name: /^Tomorrow$/i }));
    await waitFor(() => expect(mocks.decideAutopilotItem).toHaveBeenCalledTimes(1));
    const [, body] = mocks.decideAutopilotItem.mock.calls[0];
    expect(body.decision).toBe("snooze");
    expect(typeof body.until).toBe("string");

    expect(mocks.tell).toHaveBeenCalledWith(
      expect.objectContaining({
        text: expect.stringContaining("in History"),
        undo: expect.any(Function),
      }),
    );

    // Switch to History -> Snoozed sub-filter shows the snoozed item with Un-snooze button
    fireEvent.click(screen.getByRole("tab", { name: /History/i }));
    fireEvent.click(screen.getByRole("button", { name: /^Snoozed/i }));
    await waitFor(() => expect(screen.getByTestId("history-reopen-banner")).toBeInTheDocument());

    fireEvent.click(screen.getAllByRole("button", { name: /Un-snooze/i })[0]);
    await waitFor(() => expect(mocks.reopenAutopilotItem).toHaveBeenCalledWith("todo-abc", "reopen"));
  });

  it("turns a proactive suggestion into a workflow in 1 click with inline link, surfaces errors, and respects readOnly viewingAs", async () => {
    const suggestion: ProactiveSuggestion = {
      id: "sug-po-222",
      kind: "vendor_chase",
      headline: "PO 100222 is 9 days late",
      acknowledged: false,
      new: true,
      rank: 1,
      confidence: { level: "high", why: "Verified in BC" },
      impact: { orders_at_risk: 1 },
      subject: { type: "PurchaseOrder", object_id: "PurchaseOrder:bc:100222", label: "PO 100222", open_url: "/order?kind=purchase_order&h=bc%3A%2F%2F100222" },
      action: { text: "Email supplier for updated delivery date", rule: "vendor_chase", suggestion_only: true },
      draft: {
        audience: "vendor",
        channel: "email",
        sent: false,
        status: "draft_not_sent",
        to: { name: "Acme", address: "sales@acme.example", basis: "PO contact" },
        subject: "ETA on PO 100222",
        body: "Hi Acme, could you confirm delivery for PO 100222?",
        facts: [],
      },
      actions: [],
      reasoning: [],
    };
    mocks.getAssistJobs.mockResolvedValue({ status: "ok", reason: "", jobs: [] });
    mocks.getAutopilotDrafts.mockResolvedValue({ status: "ok", items: [] });
    mocks.getSuggestions.mockResolvedValue({ status: "read", total: 1, more: 0, items: [suggestion] });

    const { unmount } = render(<WAssist />);
    await screen.findByTestId("assist-suggestion-detail");

    const wfBtn = screen.getByTestId("suggestion-turn-into-workflow");
    expect(wfBtn).toHaveTextContent("Turn into workflow");
    expect(wfBtn).not.toBeDisabled();

    // Error path never fails silently
    mocks.createAssistWorkflow.mockRejectedValueOnce(new ApiError(503, "busy"));
    fireEvent.click(wfBtn);
    expect(await screen.findByTestId("suggestion-workflow-error")).toHaveTextContent("The server is busy");
    expect(mocks.tell).toHaveBeenCalledWith(expect.objectContaining({ text: expect.stringContaining("The server is busy") }));

    // Success path shows inline link + toast action to /assist?tab=automations&sub=workflows
    mocks.createAssistWorkflow.mockResolvedValueOnce({ workflow_id: "wf-sug-1", name: "PO 100222 is 9 days late" });
    fireEvent.click(screen.getByTestId("suggestion-turn-into-workflow"));

    await waitFor(() => expect(mocks.createAssistWorkflow).toHaveBeenCalledTimes(2));
    expect(mocks.createAssistWorkflow).toHaveBeenLastCalledWith({
      plain_text: expect.stringContaining("Email supplier for updated delivery date"),
      name: "PO 100222 is 9 days late",
    });

    const created = await screen.findByTestId("suggestion-workflow-created");
    expect(created).toHaveTextContent("Added as workflow");
    const openLink = created.querySelector("a");
    expect(openLink).toHaveAttribute("href", "/assist?tab=automations&sub=workflows");
    expect(mocks.tell).toHaveBeenCalledWith(
      expect.objectContaining({
        text: expect.stringContaining("PO 100222 is 9 days late"),
        action: { label: "Open workflows", href: "/assist?tab=automations&sub=workflows" },
      }),
    );

    unmount();

    // Read-only viewingAs disables Turn into workflow and blocks creation
    mocks.viewingAs = { key: "person:alex", name: "Alex" };
    render(<WAssist />);
    await screen.findByTestId("assist-suggestion-detail");
    const roBtn = screen.getByTestId("suggestion-turn-into-workflow");
    expect(roBtn).toBeDisabled();
    expect(roBtn).toHaveAttribute("title", expect.stringContaining("Read-only"));
  });
});
