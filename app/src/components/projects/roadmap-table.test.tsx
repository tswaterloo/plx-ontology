import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { isServiceAccountPerson, partitionProjectPeople, ProjectsRoadmapTable } from "./roadmap-table";
import type { ProjectItem, ProjectRoadmapResponse } from "@/lib/projects-api";

const getProjectsMock = vi.fn();
const getProjectDetailMock = vi.fn();
const getProjectPeopleMock = vi.fn();
const getProjectLedgerMock = vi.fn();
const handoffProjectMock = vi.fn();
const leaseProjectToAgentMock = vi.fn();
const takeUpProjectMock = vi.fn();

vi.mock("@/lib/projects-api", () => ({
  getProjects: (...a: unknown[]) => getProjectsMock(...a),
  getProjectDetail: (...a: unknown[]) => getProjectDetailMock(...a),
  getProjectPeople: (...a: unknown[]) => getProjectPeopleMock(...a),
  getProjectLedger: (...a: unknown[]) => getProjectLedgerMock(...a),
  handoffProject: (...a: unknown[]) => handoffProjectMock(...a),
  leaseProjectToAgent: (...a: unknown[]) => leaseProjectToAgentMock(...a),
  takeUpProject: (...a: unknown[]) => takeUpProjectMock(...a),
  createProject: vi.fn(),
  patchProject: vi.fn(),
  claimProject: vi.fn(),
  addProjectComment: vi.fn(),
  linkProjectThread: vi.fn(),
}));

const lease = { status: "none" as const, job_id: null, objective: "", by: "", at: null, progress: "", summary: "", note: "", mine: false, inspect_url: null };

function item(over: Partial<ProjectItem>): ProjectItem {
  return {
    id: "mc:PRJ-BC", title: "BC Go-Live", source: "mc", scope: "company", stage: "blocked", priority: "normal",
    pool_status: "claimed", owner: "Vince Alton", collaborators: ["Ricardo Savelli Fuzito"], ball_in_court: "Vince Alton",
    ball_mine: false, passed_to_me: false, mine: false, waiting_on: "", progress_pct: 32,
    measure: { total: 37, done: 12, open: 25, cancelled: 0, unknown_state: 0, progress_pct: 32, overdue: 0,
      oldest_overdue_days: null, gates_pending: 2, gated_tasks: 2, closed_7d: 12, opened_7d: null },
    measure_note: "", blockers: [{ kind: "gate", count: 2, oldest_days: null, label: "2 tasks waiting on an approval in Mission Control" }],
    last_activity: "2026-12-02T00:49:23Z", open_url: "https://mc.plxcustomer.io/projects/PRJ-BC", open_label: "Open in Mission Control",
    health: "risk", value_usd: null, value_cad: null, due_date: null, linked_records: [], threads: [], notes: "", workbench_notes: "",
    agent_lease: lease, handoff_log: [], negotiation: null, comments: [], updated_at: "",
    ...over,
  };
}

const RESPONSE: ProjectRoadmapResponse = {
  items: [
    item({}),
    item({ id: "proj-1", title: "Line 2 changeover", source: "user", scope: "cross_team", stage: "active", progress_pct: null,
      measure: null, measure_note: "A Workbench item: nothing counts its work, so it has no progress measure.", blockers: [],
      open_url: null, open_label: "", health: null }),
  ],
  counts: { all: 2, company: 1, cross_team: 1, team_pool: 0, personal: 0, unclaimed_pool: 0 },
  source_counts: { mc: 1, planner: 0, user: 1 },
  summary: { projects: 2, active_projects: 2, blocked: 1, passed_to_me: 0, with_agent_job: 0, tasks_open: 25, tasks_closed_7d: 12,
    tasks_opened_7d: null, tasks_opened_7d_note: "Planner only", overdue_by_age: { under_7d: 0, d7_30: 1, over_30d: 3 },
    gates_pending: 2, people: [{ name: "Ricardo Savelli Fuzito", open: 4, overdue: 1, closed_7d: 2, late_in: [{ project: "BC Go-Live", count: 1 }] }],
    recurring: [{ project: "QA/QC Task Schedule", project_id: "planner:qa", title: "Conductivity calibration", cadence: "weekly", occurrences: 103,
      last_done: "2026-06-08T11:51:31Z", next_due: null, behind: 17, people: ["Ali Torabi"], open_url: null }] },
  parts: [{ source: "mc", status: "ok", note: "893 Mission Control tasks belong to buckets Mission Control does not list, all of them are finished work, so they are in no project's count.",
    projects: 25, tasks: 6046, unplaced_tasks: 893 }],
  as_of: "",
};

describe("Projects from Mission Control and Planner", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    getProjectsMock.mockResolvedValue(RESPONSE);
    getProjectPeopleMock.mockResolvedValue({ people: [{ name: "Jesse Vieira", email: "jesse@petrasoap.com" }] });
    getProjectDetailMock.mockResolvedValue({
      project: RESPONSE.items[0],
      open_tasks: [{ id: "TASK-1", title: "Sign the cutover gate", state: "review", open: true, assignee: "Vince Alton",
        due: null, overdue: false, completed_at: null, gates_pending: 1, bucket: null, open_url: "https://mc.plxcustomer.io/tasks/TASK-1" }],
      done_7d: [], recurring: [],
    });
  });

  it("shows counted progress, says when there is no measure, links to the system, and has no money total", async () => {
    render(<ProjectsRoadmapTable />);
    const row = await screen.findByTestId("project-row-mc:PRJ-BC");
    expect(within(row).getByText("12 of 37 tasks done · 12 this week")).toBeTruthy();
    expect(within(row).getByText("2 tasks waiting on an approval in Mission Control")).toBeTruthy();
    expect(screen.getByTestId("open-in-system-mc:PRJ-BC").getAttribute("href")).toBe("https://mc.plxcustomer.io/projects/PRJ-BC");
    expect(within(screen.getByTestId("project-row-proj-1")).getByText("No measure")).toBeTruthy();
    expect(screen.getByTestId("projects-parts").textContent).toContain("893 Mission Control tasks");
    expect(screen.getByTestId("strip-overdue").textContent).toContain("3 over a month");
    expect(screen.getByTestId("strip-people").textContent).toContain("late in BC Go-Live (1)");
    const rec = screen.getByTestId("strip-recurring").textContent ?? "";
    expect(rec).toContain("Conductivity calibration");
    expect(rec).toContain("weekly, last marked done");
    expect(rec).toContain("17 not closed");
    expect(screen.queryByText(/Value in View/i)).toBeNull();
  });

  it("passes the ball to a person and hands to Assist only after a confirm", async () => {
    handoffProjectMock.mockResolvedValue({ ...RESPONSE.items[0], ball_in_court: "Jesse Vieira" });
    leaseProjectToAgentMock.mockResolvedValue({ ...RESPONSE.items[0], agent_lease: { ...lease, status: "queued", job_id: "j1" } });
    render(<ProjectsRoadmapTable />);
    fireEvent.click(await screen.findByTestId("project-row-mc:PRJ-BC"));
    expect(await screen.findByText("Sign the cutover gate")).toBeTruthy();
    fireEvent.click(screen.getByTestId("drawer-pass-picker"));
    fireEvent.click(screen.getByText("Jesse Vieira"));
    fireEvent.click(screen.getByTestId("drawer-pass-btn"));
    await waitFor(() => expect(handoffProjectMock).toHaveBeenCalledWith("mc:PRJ-BC", { to_email: "jesse@petrasoap.com", note: "" }));

    fireEvent.click(screen.getByTestId("drawer-lease-btn"));
    expect(leaseProjectToAgentMock).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("drawer-lease-confirm"));
    await waitFor(() => expect(leaseProjectToAgentMock).toHaveBeenCalledWith("mc:PRJ-BC", { objective: "", confirmed: true }));
  });

  it("lists agent work with each job's real status", async () => {
    getProjectLedgerMock.mockResolvedValue({ jobs: [{ project_id: "mc:PRJ-BC", project_title: "BC Go-Live", source: "mc", status: "running",
      by: "Vince Alton", at: "2026-12-02T10:00:00Z", objective: "Chase the gate", progress: "Reading tasks", note: "", mine: true,
      inspect_url: "/assist?tab=jobs&job=j1" }] });
    render(<ProjectsRoadmapTable />);
    fireEvent.click(await screen.findByTestId("projects-tab-ledger"));
    const ledger = await screen.findByTestId("projects-ledger");
    expect(within(ledger).getByText("Working")).toBeTruthy();
    expect(within(ledger).getByText("Open in Assist").getAttribute("href")).toBe("/assist?tab=jobs&job=j1");
  });

  it("sorts human teammates first in PersonPicker and separates shared/service mailboxes at the bottom", async () => {
    const directory = [
      { name: "Accounting", email: "accounting@example.com" },
      { name: "Admin Desk", email: "admin@example.com" },
      { name: "Sam Carter", email: "sam@example.com" },
      { name: "Info Mailbox", email: "info@example.com" },
      { name: "Alex Rivera", email: "alex@example.com" },
      { name: "System Bot", email: "noreply@example.com" },
    ];
    expect(isServiceAccountPerson({ name: "Accounting", email: "accounting@example.com" })).toBe(true);
    expect(isServiceAccountPerson({ name: "Alex Rivera", email: "alex@example.com" })).toBe(false);
    const { humans, shared } = partitionProjectPeople(directory);
    expect(humans.map((p) => p.name)).toEqual(["Alex Rivera", "Sam Carter"]);
    expect(shared.map((p) => p.name)).toEqual(["Accounting", "Admin Desk", "Info Mailbox", "System Bot"]);

    getProjectPeopleMock.mockResolvedValue({ people: directory });
    render(<ProjectsRoadmapTable />);
    fireEvent.click(await screen.findByTestId("project-row-mc:PRJ-BC"));
    await screen.findByText("Sign the cutover gate");
    fireEvent.click(screen.getByTestId("drawer-pass-picker"));

    const list = screen.getByTestId("person-picker-list");
    const buttons = within(list).getAllByRole("button");
    expect(buttons[0].textContent).toContain("Alex Rivera");
    expect(buttons[1].textContent).toContain("Sam Carter");
    const sharedGroup = screen.getByTestId("person-picker-shared-group");
    expect(within(sharedGroup).getByText("Shared / Service")).toBeTruthy();
    expect(within(sharedGroup).getByText("Accounting")).toBeTruthy();
  });
});
