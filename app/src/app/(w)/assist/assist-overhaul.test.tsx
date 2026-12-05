import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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
  publishAssistReady: vi.fn(),
  ASSIST_FOCUS_NEEDS_EVENT: "workbench:assist-focus-needs",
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

import WAssist, { formatAssistStaleBanner, jobStatusLabel, ListStatusNote, resolveAssistTabParam } from "./page";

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
    expect(resolveAssistTabParam("messages")).toEqual({ tab: "ready" });
    expect(resolveAssistTabParam("replies")).toEqual({ tab: "ready" });
    expect(resolveAssistTabParam("tasks")).toEqual({ tab: "ready" });
    expect(resolveAssistTabParam("inbox")).toEqual({ tab: "ready" });
    expect(resolveAssistTabParam("waiting")).toEqual({ tab: "waiting" });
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

  it("defaults to Needs you with 4 primary tabs, renders desktop split pane, clickable chips, controlled checkboxes, and closes New job composer on submit", async () => {
    render(<WAssist />);

    await screen.findByTestId("assist-split-pane");

    // 4 primary tabs + 2 secondary controls
    const readyTab = screen.getByRole("tab", { name: /Needs you/i });
    expect(readyTab).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("tab", { name: /Waiting on others/i })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /Assist is working/i })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /^Done/i })).toBeInTheDocument();
    // Automations and Memory sit under one explained menu
    expect(screen.getByTestId("assist-how-menu")).toHaveTextContent("How Assist works for you");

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
    fireEvent.click(screen.getByRole("button", { name: /Ask Assist to do something/i }));
    expect(screen.getByTestId("assist-new-job-form")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Give Assist a job"), { target: { value: "Check late PO-346" } });
    fireEvent.click(screen.getByRole("button", { name: /Start job/i }));

    await waitFor(() => expect(mocks.requestAssistJob).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.queryByTestId("assist-new-job-form")).toBeNull());
  });

  it("moves acted-on items from Needs you into Done with Undo toast and allows reopening", async () => {
    render(<WAssist />);
    await screen.findByTestId("assist-split-pane");

    // The to-do is in Needs you beside the job (one list): open it
    fireEvent.click(screen.getByText("Check AO-26334E schedule"));
    await waitFor(() => expect(screen.getByTestId("assist-detail-title")).toHaveTextContent("Check AO-26334E schedule"));

    // Click Tomorrow -> sends valid ISO `until`, fires Undo toast, moves to History
    fireEvent.click(screen.getByRole("button", { name: /^Tomorrow$/i }));
    await waitFor(() => expect(mocks.decideAutopilotItem).toHaveBeenCalledTimes(1));
    const [, body] = mocks.decideAutopilotItem.mock.calls[0];
    expect(body.decision).toBe("snooze");
    expect(typeof body.until).toBe("string");

    expect(mocks.tell).toHaveBeenCalledWith(
      expect.objectContaining({
        text: expect.stringContaining("in Done"),
        undo: expect.any(Function),
      }),
    );

    // Switch to History -> Snoozed sub-filter shows the snoozed item with Un-snooze button
    fireEvent.click(screen.getByRole("tab", { name: /^Done/i }));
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

describe("Assist from use (walk 12-02): honest list states, one row per conversation, asks as sentences", () => {
  const item = (over: Partial<PreparedItem>): PreparedItem => ({
    item_id: "x",
    sender: "Maria Hooper",
    channel: "mail",
    subject: "",
    message: "",
    kind: "todo",
    to: [],
    cc: [],
    body: "",
    edited: false,
    ask: "",
    facts: [],
    created_at: "2026-12-01T15:54:00Z",
    ...over,
  });

  beforeEach(() => {
    Object.defineProperty(window, "matchMedia", {
      writable: true,
      value: vi.fn().mockImplementation((query: string) => ({
        matches: query.includes("1024"), media: query, onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
        addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
      })),
    });
    mocks.searchParams = new URLSearchParams();
    mocks.viewingAs = null;
    window.sessionStorage.clear();
    mocks.getAssistJobs.mockResolvedValue({ status: "ok", reason: "", jobs: [] });
    mocks.getSuggestions.mockResolvedValue({ status: "read", total: 0, more: 0, items: [] });
    mocks.getActionStates.mockResolvedValue({ cards: {} });
    mocks.getAssistWorkflows.mockResolvedValue({ status: "ok", workflows: [], templates: [], routines: [] });
    mocks.getAutopilot.mockResolvedValue({ my_drafts: [], my_opt_ins: [] });
  });
  afterEach(() => cleanup());

  it("never says nothing needs you while the list is still being read, or when the read failed", async () => {
    let release: (v: unknown) => void = () => undefined;
    mocks.getAutopilotDrafts.mockReturnValue(new Promise((r) => (release = r)));
    render(<WAssist />);
    // jobs answered (empty) but the list is still being read: no empty-state sentence
    await waitFor(() => expect(mocks.getAssistJobs).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByText("Nothing needs you right now.")).toBeNull();
    release({ status: "ok", items: [] });
    expect(await screen.findByText("Nothing needs you right now.")).toBeInTheDocument();
    cleanup();

    // a failed read (a 502) is said, with Retry, never shown as an empty list
    mocks.getAutopilotDrafts.mockRejectedValue(new ApiError(502, "bad_gateway"));
    render(<WAssist />);
    expect(await screen.findByText(/could not be read right now/i)).toBeInTheDocument();
    expect(screen.queryByText("Nothing needs you right now.")).toBeNull();
    expect(screen.getByRole("button", { name: /retry|try again/i })).toBeInTheDocument();
  });

  it("says how many older open items are not listed and lists every age on request", async () => {
    mocks.getAutopilotDrafts.mockResolvedValue({ status: "ok", older: 3, items: [item({ item_id: "d".repeat(24), summary: "Shannel asks Ross for an update on wipe MC7093-bio.", thread: "d".repeat(24) })] });
    render(<WAssist />);
    const note = await screen.findByTestId("assist-older-note");
    // the count stays in sight as one short control (12-05: no explanatory sentence), never a hidden limit
    expect(note).toHaveTextContent("Show 3 older");
    fireEvent.click(within(note).getByRole("button", { name: /show 3 older/i }));
    await waitFor(() => expect(mocks.getAutopilotDrafts.mock.calls.some((c) => c[1] === true)).toBe(true));
  });

  it("says when the list is off for this person instead of an empty list", async () => {
    mocks.getAutopilotDrafts.mockResolvedValue({ status: "off", reason: "not_opted_in", items: [] });
    render(<WAssist />);
    expect(await screen.findByTestId("assist-list-off")).toHaveTextContent("isn't switched on for this person");
  });

  it("lists one row per conversation, the ask as a sentence with its next move and due date, and waits apart", async () => {
    const hgl = "operation-vip@hgl-china.com";
    mocks.getAutopilotDrafts.mockResolvedValue({
      status: "ok",
      items: [
        item({ item_id: "ap_1", sender: hgl, kind: "reply", subject: "Re: Re: URGENT – Please pay OL032 invoices", message: "The second shipment will deliver around 12/7.", body: "Thanks, noted.", thread: "ap_1", created_at: "2026-12-02T05:03:00Z" }),
        item({ item_id: "ap_2", sender: hgl, kind: "reply", subject: "RE: Re:Re: URGENT – Please pay OL032 invoices", message: "Please pay OL032.", body: "Will do.", thread: "ap_1", created_at: "2026-12-01T14:13:00Z" }),
        item({ item_id: "a".repeat(24), sender: "Gia", subject: "URGENT – Please pay OL032 invoices", summary: "Gia asks Vince to pay the OL032 invoices to release the container.", thread: "ap_1", next_act: "forward", matter_kind: "conversation", created_at: "2026-12-01T16:03:00Z" }),
        item({ item_id: "b".repeat(24), subject: "PO10005702 ETA?", message: "Good Morning,\nCan I please get the ETA for this PO?", summary: "Maria Hooper asks for the estimated arrival date of PO10005702.", next_act: "reply", matter_kind: "conversation", due_at: "2020-01-01T00:00:00Z", thread: "b".repeat(24), created_at: "2026-11-30T15:54:00Z" }),
        item({ item_id: "c".repeat(24), sender: "Erin (CRS)", summary: "Waiting for holiday shutdown answer and January schedule from Erin (CRS)", matter_kind: "wait", next_act: "new_message", thread: "c".repeat(24) }),
      ],
    });
    render(<WAssist />);
    await screen.findByTestId("assist-split-pane");
    const pane = screen.getByTestId("assist-split-pane");
    // the HGL thread is one row (two more folded under it), titled by its ask, not its subject
    expect(within(pane).getAllByTestId("assist-row-thread")).toHaveLength(1);
    expect(within(pane).getByTestId("assist-row-thread")).toHaveTextContent("+2 in thread");
    expect(pane).toHaveTextContent("Gia asks Vince to pay the OL032 invoices to release the container.");
    expect(pane.textContent).not.toContain("Re: Re: URGENT");
    // overdue first, with what they wrote (not the greeting) and the next move as a verb
    const titles = [...pane.querySelectorAll("li span.line-clamp-2")].map((e) => e.textContent);
    expect(titles[0]).toBe("Maria Hooper asks for the estimated arrival date of PO10005702.");
    expect(within(pane).getAllByTestId("assist-row-due")[0]).toHaveTextContent(/^Overdue \d+ d$/);
    expect(within(pane).getAllByTestId("assist-row-why")[0]).toHaveTextContent("“Can I please get the ETA for this PO?”");
    expect(within(pane).getAllByTestId("assist-row-action").map((e) => e.textContent)).toEqual(["Reply", "Reply"]);
    // the wait is not in Needs you; it is under Waiting on others, as something to chase
    expect(pane.textContent).not.toContain("Waiting for holiday shutdown");
    fireEvent.click(screen.getByRole("tab", { name: /Waiting on others/i }));
    await waitFor(() => expect(screen.getByTestId("assist-split-pane")).toHaveTextContent("Waiting for holiday shutdown answer"));
    expect(within(screen.getByTestId("assist-split-pane")).getByTestId("assist-row-action")).toHaveTextContent("Chase");
  });

  it("humanizes ISO timestamps and strips double periods in Assist stale status banners (P1-3)", () => {
    const raw = "the matters were last re-checked 2026-12-02T06:25:43.630546+00:00.";
    const formatted = formatAssistStaleBanner(raw, "2026-12-02T06:25:43.630546+00:00");
    expect(formatted).not.toMatch(/\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/);
    expect(formatted).not.toContain("..");
    expect(formatted).toContain("Not fully up to date:");
    expect(formatted).toContain("Last checked");

    render(<ListStatusNote list={{ status: "stale", reason: raw, stale_since: "2026-12-02T06:25:43.630546+00:00", items: [] }} />);
    const el = screen.getByTestId("assist-list-stale");
    expect(el.textContent).not.toMatch(/\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/);
    expect(el.textContent).not.toContain("..");
  });

  it("renders How Assist works for you menu with solid bg-surface and keeps detail action bar sticky (P0-2, P1-1)", async () => {
    mocks.getAssistJobs.mockResolvedValue({ status: "ok", reason: "", jobs: [makeJob()] });
    mocks.getAutopilotDrafts.mockResolvedValue({ status: "ok", items: [] });
    render(<WAssist />);

    const detailPane = await screen.findByTestId("assist-detail-pane");
    expect(detailPane.className).toContain("lg:sticky");
    const actionBar = await screen.findByTestId("piece-action-bar");
    expect(actionBar.className).toContain("sticky");
    expect(actionBar.className).toContain("bg-surface");
    expect(actionBar.className).toContain("border-border");

    const trigger = screen.getByTestId("assist-how-menu");
    fireEvent.pointerDown(trigger, { button: 0, ctrlKey: false });
    const menu = await screen.findByTestId("assist-how-menu-content");
    expect(menu.className).toContain("bg-surface");
    expect(menu.className).toContain("border-border");
    expect(menu.className).toContain("shadow-lg");
    expect(menu.className).not.toContain("tri-menu");
  });

  it("humanizes short ISO timestamps without seconds/timezone (e.g. 2026-11-26T14:55) in Assist rows and surfaces undo-reopen failures (Wave 26C)", async () => {
    const { humanizeIsoTimestamps } = await import("@/lib/format");
    const { rowOf } = await import("./triage");
    const shortIso = "Follow up from 2026-11-26T14:55 about PO10005702";
    const humanized = humanizeIsoTimestamps(shortIso);
    expect(humanized).not.toMatch(/\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/);
    expect(humanized).toContain("Nov");
    for (const variant of [
      "Checked 2026-11-26T14:55+0000",
      "Checked 2026-11-26T14:55:00-0500",
      "Checked 2026-11-26T14:55 UTC",
      "Checked 2026-11-26T14:55:12 UTC",
    ]) {
      const out = humanizeIsoTimestamps(variant);
      expect(out).not.toMatch(/\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/);
      expect(out).toContain("Nov");
    }

    const row = rowOf(
      {
        item: {
          ...makeTodo(),
          item_id: "ap_iso_1",
          kind: "reply",
          ask: "",
          summary: "Shipment update captured at 2026-11-26T14:55 for PO10005702",
          message: "Confirmed dock slot 2026-11-26T14:55 on carrier portal",
          subject: "Slot 2026-11-26T14:55",
        },
      },
      "reply",
    );
    expect(row.title).not.toMatch(/\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/);
    expect(row.sub).not.toMatch(/\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/);

    // Undo reopen failure surfaces an inline error toast via tell() instead of silently succeeding
    mocks.getAssistJobs.mockResolvedValue({ status: "ok", reason: "", jobs: [] });
    mocks.getAutopilotDrafts.mockResolvedValue({
      status: "ok",
      items: [{ ...makeTodo(), item_id: "ap_undo_fail", ask: "Confirm pallet count" }],
    });
    mocks.decideAutopilotItem.mockResolvedValue({ ok: true });
    mocks.reopenAutopilotItem.mockRejectedValueOnce(new Error("server unavailable"));

    render(<WAssist />);
    await screen.findByTestId("assist-split-pane");
    const tomorrowBtn = screen.getByRole("button", { name: /^Tomorrow$/i });
    fireEvent.click(tomorrowBtn);
    await waitFor(() => {
      expect(mocks.decideAutopilotItem).toHaveBeenCalled();
      expect(mocks.tell).toHaveBeenCalled();
    });
    const lastToast = mocks.tell.mock.calls.at(-1)?.[0] as { text: string; undo?: () => Promise<void> };
    expect(typeof lastToast?.undo).toBe("function");
    mocks.tell.mockClear();
    await lastToast.undo!();
    expect(mocks.tell).toHaveBeenCalledWith(
      expect.objectContaining({ text: expect.stringMatching(/Could not undo that change/i) }),
    );
  });
});
