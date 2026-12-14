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


const job = (id: string, text: string, at: string, status = "finished"): AssistJob => {
  const j = makeJob();
  return { ...j, job_id: id, text, requested_at: at, status, summary: `Prepared ${text}`,
    pieces: j.pieces.map((p) => ({ ...p, title: `Email on ${text}`, instruction: `Email on ${text}` })) } as AssistJob;
};
const todo = (id: string, subject: string, at: string, kind = "todo"): PreparedItem =>
  ({ ...makeTodo(), item_id: id, subject, ask: subject, created_at: at, kind } as PreparedItem);

const ROWS = 'li[data-i]';
const rowTexts = () => [...document.querySelectorAll<HTMLElement>(ROWS)].map((li) => (li.textContent ?? "").replace(/\s+/g, " ").trim().slice(0, 60));
const selected = () => [...document.querySelectorAll<HTMLElement>(ROWS)].findIndex((li) => li.getAttribute("aria-current") === "true");

// Assist's first selection and row order (owner: no Assist behaviour change when its code is
// split for loading): what the person sees selected on opening each list stays as it is today.
describe("Assist opens on the same row, in the same order", () => {
  beforeEach(() => {
    // ages ("2w ago") are read from the clock: fixed, so the rows read the same on any day
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-14T12:00:00Z"));
    Object.defineProperty(window, "matchMedia", {
      writable: true,
      value: vi.fn().mockImplementation((query: string) => ({
        matches: query.includes("1024"), media: query, onchange: null,
        addListener: vi.fn(), removeListener: vi.fn(), addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
      })),
    });
    mocks.searchParams = new URLSearchParams();
    mocks.viewingAs = null;
    window.sessionStorage.clear();
    mocks.getAssistJobs.mockResolvedValue({ status: "ok", reason: "", jobs: [
      job("job-old", "PO100101 old", "2026-11-28T10:00:00Z"),
      job("job-new", "PO100303 new", "2026-12-02T10:00:00Z"),
      job("job-mid", "PO100202 mid", "2026-11-30T10:00:00Z"),
      job("job-run", "PO100404 running", "2026-12-02T11:00:00Z", "running"),
    ] });
    mocks.getAutopilotDrafts.mockResolvedValue({ status: "ok", items: [
      todo("todo-1", "Review AO-1 schedule", "2026-12-01T08:00:00Z"),
      todo("todo-2", "Review AO-2 schedule", "2026-11-29T08:00:00Z"),
      todo("reply-3", "Reply about AO-3", "2026-12-02T09:00:00Z", "reply"),
    ] });
    mocks.getSuggestions.mockResolvedValue({ status: "read", total: 0, more: 0, items: [] });
    mocks.getActionStates.mockResolvedValue({ cards: {} });
    mocks.getAssistWorkflows.mockResolvedValue({ status: "ok", workflows: [], templates: [], routines: [] });
    mocks.getAutopilot.mockResolvedValue({ my_drafts: [], my_opt_ins: [] });
  });
  afterEach(() => { cleanup(); vi.clearAllMocks(); vi.useRealTimers(); });

  it("Needs you: same rows, same order, first row selected", async () => {
    render(<WAssist />);
    await screen.findByTestId("assist-split-pane");
    await waitFor(() => expect(document.querySelectorAll(ROWS).length).toBeGreaterThan(3));
    await waitFor(() => expect(selected()).toBeGreaterThanOrEqual(0));
    expect({ rows: rowTexts(), selected: selected() }).toMatchInlineSnapshot(`
      {
        "rows": [
          "PO100101 oldReadyPO1001012w ago",
          "PO100303 newReadyPO1003032w ago",
          "PO100202 midReadyPO1002022w ago",
          "PO100404 runningWorkingPO1004042w ago",
          "sam@petra.comReply about AO-3“Please check AO-26334E before ",
          "sam@petra.comReview AO-1 schedule“Please check AO-26334E bef",
          "sam@petra.comReview AO-2 schedule“Please check AO-26334E bef",
        ],
        "selected": 0,
      }
    `);
  });

  it("each other list opens on its first row", async () => {
    for (const tab of ["waiting", "working", "done"]) {
      mocks.searchParams = new URLSearchParams({ tab });
      render(<WAssist />);
      await waitFor(() => expect(mocks.getAssistJobs).toHaveBeenCalled());
      await new Promise((r) => setTimeout(r, 400));
      expect({ tab, rows: rowTexts(), selected: selected() }).toMatchSnapshot();
      cleanup();
    }
  });
});
