import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { forgetKeptReads } from "@/lib/use-read";
import { askPanel, getInsight, getTeamPerson } from "@/lib/api";
import type { TeamPerson, TeamView } from "@/lib/types";
import { rankNeedsSupport, standingFor, TeamDashboard, WeekTracker, busiest, minutes } from "./dashboard";

const planner = vi.hoisted(() => ({ rows: [] as string[][], people: [] as (string | null)[] }));
vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  getInsight: vi.fn(async () => ({ columns: ["person", "department", "open_tasks", "overdue", "overdue_90_days", "person_id"], rows: planner.rows, people: planner.people })),
  askPanel: vi.fn(async (panel: string) => ({ panel, title: panel, question: "q", status: "asking" })),
  getTeamPerson: vi.fn(async (key: string) => ({ person: person(key, "Avery Lindqvist"), items: [], withheld: 0, truncated: false, timeline: [], partners: [] })),
}));

const hours = Array.from({ length: 24 }, (_, h) => (h === 9 ? 30 : h === 14 ? 20 : h === 10 ? 12 : 0));

function person(key: string, name: string, extra: Partial<TeamPerson> = {}): TeamPerson {
  return { key, name, self: false, team: null, roles: [], d7: {}, d28: {}, awaiting_reply: 0, tasks: 0, alerts: 0,
    alerts_closed: 0, replies_28: 0, trend: Array(28).fill(1), hours, ...extra } as TeamPerson;
}

const view: TeamView = {
  scope: "everyone", state: "ready", as_of: "2026-11-10T08:30:00+00:00", window_to: "2026-11-10",
  note: "Mail, Teams, meetings and the systems that record who did what.",
  coverage: [{ system: "bc", share: 0, actions: 50 }],
  people: [
    person("k1", "Avery Lindqvist", { team: "Purchasing", roles: ["Purchasing"], d7: { mail_sent: 12, teams: 3 }, d28: { mail_sent: 40, teams: 30, planner: 2 }, awaiting_reply: 2, reply_minutes_7: 45 }),
    person("k2", "Bea Okafor", { team: "Customer service", roles: ["Customer service", "Receivables"], d7: { mail_sent: 30 }, d28: { mail_sent: 90 }, reply_minutes_7: 200 }),
    person("k3", "Cal Mendes", { d7: {}, d28: { teams: 4 } }),
  ],
};

const names = () => screen.getAllByTestId("team-row").map((r) => within(r).getAllByRole("button")[0].textContent);

beforeEach(() => forgetKeptReads());

describe("Team dashboard", () => {
  it("lists people by name, sorts by any column and leaves out columns nobody has a figure in", () => {
    render(<TeamDashboard data={view} />);
    // owner 12-02: by name, never ranked by how much each person sends
    expect(names()).toEqual(["Avery Lindqvist", "Bea Okafor", "Cal Mendes"]);
    const table = screen.getByTestId("team-table");
    expect(within(table).queryByTitle(/Planner tasks/)).toBeNull();              // nobody in 7 days
    expect(within(table).queryByTitle(/Business Central/)).toBeNull();
    // nobody has an open task or alert: no columns of zeros for them
    expect(within(table).queryByTitle("Open tasks")).toBeNull();
    expect(within(table).queryByTitle("Other open alerts")).toBeNull();
    expect(within(table).getByTitle("Threads awaiting their reply")).toBeTruthy();
    // single crisp header row: every row has as many cells as the header has columns
    expect(table.querySelectorAll("thead tr")).toHaveLength(1);
    const cols = within(table).getAllByRole("columnheader").length;
    for (const r of screen.getAllByTestId("team-row")) expect(r.querySelectorAll("td")).toHaveLength(cols);
    // the page title line says what the table is for: the dashboard does not say it again
    expect(screen.queryByTestId("team-intro")).toBeNull();
    fireEvent.click(within(table).getByText(/^Person/));
    // Cal has nothing in the last 7 days: below the active people in every order (12-15)
    expect(names()).toEqual(["Bea Okafor", "Avery Lindqvist", "Cal Mendes"]);
    fireEvent.click(within(table).getByText("Median"));
    expect(names()[0]).toBe("Bea Okafor");
    fireEvent.click(screen.getByTestId("period-28"));
    // a system's own columns are one System filter away, not 17 columns wide by default
    expect(within(table).queryByTitle(/Planner tasks created/)).toBeNull();
    fireEvent.change(screen.getByTestId("filter-system"), { target: { value: "planner" } });
    expect(within(table).getByTitle(/Planner tasks created/)).toBeTruthy();
    expect(within(table).queryByTitle("Mail sent")).toBeNull();
    fireEvent.change(screen.getByTestId("filter-system"), { target: { value: "" } });
    // no disclaimer: only the count time, on one short line
    const note = screen.getByTestId("team-note");
    expect(note.textContent?.length).toBeLessThan(40);
    expect(note.getAttribute("title")).toBeNull();
    expect(screen.queryByText(/What is counted/)).toBeNull();
  });

  it("keeps people with nothing in the period below everyone active, by name and in every order", () => {
    // 12-15: the first rows by name were people with dashes in every column
    const idle = person("k0", "Aaron Idle", { d7: {}, d28: {}, trend: Array(28).fill(0) });
    render(<TeamDashboard data={{ ...view, people: [idle, ...view.people!] }} />);
    // Cal has nothing in the last 7 days (the page's default period) either
    expect(names()).toEqual(["Avery Lindqvist", "Bea Okafor", "Aaron Idle", "Cal Mendes"]);
    fireEvent.click(within(screen.getByTestId("team-table")).getByText(/^Person/));
    expect(names()).toEqual(["Bea Okafor", "Avery Lindqvist", "Cal Mendes", "Aaron Idle"]);
  });

  it("reads no fixed Planner built-in: no planner_open request and no Planner figure", async () => {
    vi.mocked(getInsight).mockClear();
    render(<TeamDashboard data={view} />);
    await waitFor(() => expect(screen.getByTestId("team-table")).toBeTruthy());
    expect(getInsight).not.toHaveBeenCalled();
    expect(screen.queryByTestId("team-planner-total")).toBeNull();
  });

  it("standings are the model's: not asked says so with Ask, and Ask asks that panel once", async () => {
    vi.mocked(askPanel).mockClear();
    const onAsked = vi.fn();
    const panels = [
      { panel: "team_most_output", title: "Most output", question: "Who has done the most?", status: "not_asked", note: "Not asked yet. Press Ask to have it worked out from the data." },
      { panel: "team_needs_support", title: "Needs support", question: "Who needs support?", status: "ready", asked_at: "2026-12-09T15:00:00+00:00", left_out: ["Someone Else"] },
    ] as TeamView["panels"];
    render(<TeamDashboard data={{ ...view, panels }} onAsked={onAsked} />);
    const out = screen.getByTestId("team-panel-team_most_output");
    expect(out).toHaveTextContent("Not asked yet");
    expect(screen.getByTestId("team-panel-team_needs_support")).toHaveTextContent("could not be placed on this page: Someone Else");
    fireEvent.click(within(out).getByRole("button", { name: "Ask" }));
    await waitFor(() => expect(onAsked).toHaveBeenCalledTimes(1));
    expect(askPanel).toHaveBeenCalledTimes(1);
    expect(askPanel).toHaveBeenCalledWith("team_most_output");
    // nobody placed by the model: no one is ranked
    expect(screen.queryByTestId("team-top-output")).toBeNull();
  });

  it("/team?person= opens that person by Team key or by a name only one row has, else narrows the list", async () => {
    const { unmount } = render(<TeamDashboard data={view} person="k3" />);
    await waitFor(() => expect(vi.mocked(getTeamPerson).mock.calls.at(-1)?.[0]).toBe("k3"));
    unmount();
    const { unmount: again } = render(<TeamDashboard data={view} person="bea okafor" />);
    await waitFor(() => expect(vi.mocked(getTeamPerson).mock.calls.at(-1)?.[0]).toBe("k2"));
    again();
    vi.mocked(getTeamPerson).mockClear();
    render(<TeamDashboard data={view} person="Nobody Here" />);
    expect(screen.queryAllByTestId("team-row")).toHaveLength(0);
    expect(getTeamPerson).not.toHaveBeenCalled();
  });

  it("filters by team, role and system", () => {
    render(<TeamDashboard data={view} />);
    fireEvent.change(screen.getByTestId("filter-team"), { target: { value: "Purchasing" } });
    expect(names()).toEqual(["Avery Lindqvist"]);
    fireEvent.change(screen.getByTestId("filter-team"), { target: { value: "-" } });
    expect(names()).toEqual(["Cal Mendes"]);
    fireEvent.change(screen.getByTestId("filter-team"), { target: { value: "" } });
    fireEvent.change(screen.getByTestId("filter-role"), { target: { value: "Receivables" } });
    expect(names()).toEqual(["Bea Okafor"]);
    fireEvent.change(screen.getByTestId("filter-role"), { target: { value: "" } });
    fireEvent.change(screen.getByTestId("filter-system"), { target: { value: "teams" } });
    expect(names()).toEqual(["Avery Lindqvist"]);
  });

  it("updates department count, avoids false calendar-disconnected copy on empty filter, and formats closed counts with commas", () => {
    const rich: TeamView = {
      ...view,
      people: [
        person("k1", "Avery Lindqvist", { team: "Purchasing", alerts_closed: 1200, d7: { mail_sent: 12, meetings: 3 } }),
        person("k2", "Bea Okafor", { team: "Finance", alerts_closed: 823, d7: { mail_sent: 30 } }),
      ],
    };
    render(<TeamDashboard data={rich} />);
    const totals = screen.getByTestId("team-totals");
    expect(totals).toHaveTextContent("2 departments represented");
    expect(totals).toHaveTextContent("2,023 closed");

    fireEvent.change(screen.getByTestId("filter-team"), { target: { value: "Purchasing" } });
    expect(totals).toHaveTextContent("1 department represented");

    fireEvent.change(screen.getByLabelText("Find a person"), { target: { value: "zzzz-no-match" } });
    expect(totals).toHaveTextContent("0 departments represented");
    expect(totals).not.toHaveTextContent("Calendar meetings not connected");
  });

  it("each tile's second line says what its number is made of", () => {
    // 12-15: "Median reply 1.1h" sat over "261 meetings recorded"; "Backlog 5,661" in alarm orange
    const rich: TeamView = { ...view, people: [
      person("k1", "Avery Lindqvist", { d7: { mail_sent: 12 }, awaiting_reply: 20, alerts: 3, tasks: 2, reply_minutes_7: 45 }),
      person("k2", "Bea Okafor", { d7: { mail_sent: 30 }, awaiting_reply: 1, reply_minutes_7: 200 }),
    ] };
    render(<TeamDashboard data={rich} />);
    const totals = screen.getByTestId("team-totals");
    expect(totals).toHaveTextContent("Open work");
    expect(totals).toHaveTextContent("26");
    expect(screen.getByTestId("team-open-parts")).toHaveTextContent("Replies owed 21");
    expect(screen.getByTestId("team-open-parts")).toHaveTextContent("Alerts 5");
    expect(totals.querySelector(".text-risk")).toBeNull();
    expect(screen.getByTestId("team-reply-basis")).toHaveTextContent("The middle of 2 people's usual reply time, last 7 days");
    expect(totals).not.toHaveTextContent("meetings recorded");
  });

  it("with no team or role on record for anyone, the Team column and the Team and Role filters are left out", () => {
    render(<TeamDashboard data={{ ...view, people: (view.people ?? []).map((p) => ({ ...p, team: null, roles: [] })) }} />);
    const table = screen.getByTestId("team-table");
    expect(within(table).queryByText("Team")).toBeNull();
    expect(screen.queryByTestId("filter-team")).toBeNull();
    expect(screen.queryByTestId("filter-role")).toBeNull();
    expect(screen.getByTestId("filter-system")).toBeTruthy();
    expect(names()).toHaveLength(3);
  });

  it("a reader who sees only their own row gets no filters; an unbuilt count says so", () => {
    const { rerender } = render(<TeamDashboard data={{ ...view, scope: "self", people: [person("k9", "Jo Pemberton", { self: true })] }} />);
    expect(screen.queryByTestId("filter-team")).toBeNull();
    expect(screen.getByText("you")).toBeTruthy();
    rerender(<TeamDashboard data={{ ...view, state: "not_built", people: [] }} />);
    expect(screen.getByTestId("team-not-ready").textContent).toMatch(/every night/);
  });

  it("says a role under the name only when it is not the team already shown", () => {
    render(<TeamDashboard data={view} />);
    const [avery, bea] = ["Avery Lindqvist", "Bea Okafor"].map((n) => screen.getAllByTestId("team-row").find((r) => r.textContent?.includes(n))!);
    expect(within(avery).queryByTestId("team-roles")).toBeNull();
    expect(within(bea).getByTestId("team-roles")).toHaveTextContent(/^Receivables$/);
  });

  it("formats comma-separated roles with spaces and deduplicates against team case-insensitively", () => {
    const mixed: TeamView = {
      ...view,
      people: [
        person("k-v", "Venessa Bandiera", { team: "IT", roles: ["Customer service,Purchasing,Receivables"] }),
        person("k-m", "Maria Hooper", { team: "Customer Service", roles: ["Customer service", "Purchasing", "Receivables"] }),
      ],
    };
    render(<TeamDashboard data={mixed} />);
    const [venessa, maria] = ["Venessa Bandiera", "Maria Hooper"].map((n) => screen.getAllByTestId("team-row").find((r) => r.textContent?.includes(n))!);
    expect(within(venessa).getByTestId("team-roles")).toHaveTextContent("Customer service, Purchasing, Receivables");
    expect(within(maria).getByTestId("team-roles")).toHaveTextContent("Purchasing, Receivables");
  });

  it("formats reply times and busiest hours", () => {
    expect([minutes(0.2), minutes(45), minutes(200), minutes(3000), minutes(null)]).toEqual(["1m", "45m", "3.3h", "2.1d", ""]);
    expect(busiest(hours)).toBe("9a, 10a, 2p");
  });

  it("the person sheet says when the open items could not be read, and does not call them hidden", async () => {
    (getTeamPerson as unknown as { mockResolvedValueOnce: (v: unknown) => void }).mockResolvedValueOnce({ person: person("k1", "Avery Lindqvist"), items: [], withheld: 0, truncated: false, timeline: [], partners: [], items_unread: true });
    render(<TeamDashboard data={view} />);
    fireEvent.click(screen.getAllByTestId("team-row")[0]);
    expect(await screen.findByTestId("team-items-unread")).toHaveTextContent("could not be read just now");
    expect(screen.queryByTestId("team-withheld")).toBeNull();
  });

  it("the person sheet labels the busiest-hours chart under its own bars", async () => {
    render(<TeamDashboard data={view} />);
    fireEvent.click(screen.getAllByTestId("team-row")[0]);
    const chart = await screen.findByTestId("team-hours");
    const bars = chart.querySelectorAll("rect");
    const labels = [...chart.querySelectorAll("text")];
    expect(labels.map((t) => t.textContent)).toEqual(["12a", "6a", "12p", "6p", "11p"]);
    expect(screen.getByTestId("team-person")).toHaveTextContent("Busiest: 9a, 10a, 2p");
    expect(screen.getByTestId("team-window")).toHaveTextContent("Counts for the last 28 days");
    for (const [i, h] of [[1, 6], [2, 12], [3, 18]]) {
      const bar = bars[h];
      expect(Number(labels[i].getAttribute("x"))).toBe(Number(bar.getAttribute("x")) + Number(bar.getAttribute("width")) / 2);
    }
  });
});

describe("WeekTracker", () => {
  const weeks = [
    { week: "2026-10-19", to: "2026-10-25", partial: false, done: 120, received: 80, closed: 2, reply_minutes: 45, replies: 9, saved_minutes: 30 },
    { week: "2026-10-26", to: "2026-11-01", partial: false, done: 0, received: 0, closed: 0, reply_minutes: null, replies: 0, saved_minutes: 0 },
    { week: "2026-11-02", to: "2026-11-08", partial: false, done: 1400, received: 300, closed: 0, reply_minutes: 125, replies: 31, saved_minutes: null },
    { week: "2026-11-09", to: "2026-11-11", partial: true, done: 40, received: 12, closed: 1, reply_minutes: 20, replies: 3, saved_minutes: 95 },
  ];

  it("shows each week's work against what came in, the open week marked, and what waits now", () => {
    render(<WeekTracker weeks={weeks} waiting={4} />);
    const rows = screen.getAllByTestId("team-week-row");
    expect(rows).toHaveLength(4);
    expect(within(rows[2]).getByText("1,400")).toBeTruthy();
    expect(rows[3].textContent).toContain("to Nov 11");
    expect(rows[0].textContent).not.toContain("to ");
    expect(rows[3].textContent).toContain(minutes(95));
    expect(rows[3].textContent).toContain("(3)");
    // a week with no replies shows no median, never "0 min"
    expect(rows[1].textContent).not.toContain("min");
    expect(screen.getByTestId("team-waiting").textContent).toBe("4 waiting on them now (replies, tasks and alerts).");
  });

  it("drops the saved column when the reader may see no figure", () => {
    render(<WeekTracker weeks={weeks.map((w) => ({ ...w, saved_minutes: null }))} waiting={0} />);
    expect(screen.queryByTitle(/Workbench saved/)).toBeNull();
    expect(screen.getByTestId("team-waiting").textContent).toBe("Nothing waiting on them now.");
  });
});

describe("a person's panel is read once the pointer rests on their row", () => {
  it("rests: one read for that person; passing over a row reads nothing", async () => {
    vi.useFakeTimers();
    try {
      (getTeamPerson as unknown as { mockClear: () => void }).mockClear();
      render(<TeamDashboard data={view} />);
      const rows = screen.getAllByTestId("team-row");
      fireEvent.pointerEnter(rows[0]);
      fireEvent.pointerLeave(rows[0]);
      fireEvent.pointerEnter(rows[1]);
      await vi.advanceTimersByTimeAsync(400);
      expect(getTeamPerson).toHaveBeenCalledTimes(1);
      fireEvent.pointerEnter(rows[1]);
      await vi.advanceTimersByTimeAsync(400);
      expect(getTeamPerson).toHaveBeenCalledTimes(1);   // once per person
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("shared mailboxes and accounts are listed apart from the people", () => {
  it("out of the People count and the people table, in their own section", () => {
    const withAccount: TeamView = { ...view, people: [...(view.people ?? []), person("acct", "info", { shared: true, d7: { mail_sent: 40 }, d28: { mail_sent: 90 } })] };
    render(<TeamDashboard data={withAccount} />);
    expect(within(screen.getByTestId("team-table")).queryByText("info")).toBeNull();
    const section = screen.getByTestId("team-accounts");
    expect(within(section).getByText("info")).toBeTruthy();
    expect(section).toHaveTextContent("Shared mailboxes and accounts 1");
    expect(within(screen.getByTestId("team-totals")).getByText("People").parentElement).toHaveTextContent(String((view.people ?? []).length));
  });

  it("normalizes missing comma spaces in team/roles and right-aligns single-column numeric group headers", () => {
    const tight: TeamView = {
      ...view,
      people: [
        person("k1", "Avery Lindqvist", {
          team: "Customer service,Purchasing,Receivables",
          roles: ["Customer service,Purchasing"],
          d7: { mail_sent: 12, teams: 3 },
          d28: { mail_sent: 40, teams: 30 },
          awaiting_reply: 2,
        }),
      ],
    };
    render(<TeamDashboard data={tight} />);
    const table = screen.getByTestId("team-table");
    expect(table).toHaveTextContent("Customer service, Purchasing, Receivables");
    expect(table).not.toHaveTextContent("service,Purchasing");
    // Single crisp numeric column header aligns right over its numeric column
    const mailHeader = within(table).getByRole("columnheader", { name: "Mail sent" });
    expect(mailHeader.className).toContain("text-right");
  });

  it("ranks most output and needs support inside each role by contribution, each row saying why, and opens the person", async () => {
    vi.mocked(getTeamPerson).mockClear();
    const st = (output_rank: number, need_rank: number, why: string) => ({ role: "Purchasing", compared_with: "Purchasing", of: 2, output_rank, need_rank, need_of: 2, why, need_why: why });
    const ranked: TeamView = {
      ...view,
      people: [
        person("k1", "Avery Lindqvist", { team: "Purchasing", roles: ["Purchasing"], d28: { mail_sent: 400 }, awaiting_reply: 9, standing: st(2, 1, "Closed 3 asks, 9 waiting on them now") }),
        person("k2", "Bea Okafor", { team: "Purchasing", roles: ["Purchasing"], d28: { mail_sent: 2 }, standing: st(1, 2, "Closed 23 asks, median reply 2.1 h") }),
      ],
    };
    render(<TeamDashboard data={ranked} />);
    const panel = screen.getByTestId("team-monitoring-panel");
    const output = within(panel).getByTestId("team-top-output");
    // Bea sent far fewer messages but closed more: she leads output; message volume never ranks
    expect(within(output).getAllByRole("button").map((b) => b.textContent?.split(" ")[0])).toEqual(["Bea", "Avery"]);
    expect(output).toHaveTextContent("1 of 2 in Purchasing");
    expect(output).toHaveTextContent("Closed 23 asks, median reply 2.1 h");
    const need = within(panel).getByTestId("team-watchlist");
    expect(within(need).getAllByRole("button")[0]).toHaveTextContent("Avery Lindqvist");
    expect(need).toHaveTextContent("9 waiting on them now");
    fireEvent.click(within(need).getByRole("button", { name: /Avery Lindqvist/ }));
    await waitFor(() => expect(getTeamPerson).toHaveBeenCalledWith("k1", expect.anything()));
  });

  it("paints PersonSheet immediately from fallbackPerson while getTeamPerson is still pending", async () => {
    let resolveDetail!: (v: unknown) => void;
    vi.mocked(getTeamPerson).mockImplementationOnce(
      () => new Promise((r) => {
        resolveDetail = r;
      }) as never,
    );
    render(<TeamDashboard data={view} />);
    const averyRow = screen.getAllByTestId("team-row").find((r) => r.textContent?.includes("Avery Lindqvist"))!;
    fireEvent.click(averyRow);

    // Immediately painted on frame 0 — no full-drawer Pending spinner blocking known metrics
    const sheet = screen.getByTestId("team-person");
    expect(sheet).toHaveTextContent("Avery Lindqvist");
    expect(sheet).toHaveTextContent("Purchasing");
    expect(screen.getByTestId("team-window")).toHaveTextContent("Counts for the last 28 days");
    expect(screen.getByTestId("team-hours")).toBeTruthy();
    expect(sheet).toHaveTextContent("Reading open items...");

    resolveDetail({ person: person("k1", "Avery Lindqvist", { team: "Purchasing" }), items: [], withheld: 0, truncated: false, timeline: [], partners: [] });
    await waitFor(() => expect(sheet).not.toHaveTextContent("Reading open items..."));
  });

  it("Needs support lists only the people the model placed there, in its order within their role", () => {
    const st = (role: string, need_rank: number | null, need_of: number | null, why: string) => ({
      role, compared_with: role, of: null, output_rank: null, need_rank, need_of, why: "", need_why: why,
    });
    const first = person("k-first", "Morgan Active", { standing: st("No role", 1, 2, "Most waiting on them") });
    const second = person("k-second", "Casey Idle", { standing: st("No role", 2, 2, "Slow to reply") });
    const unplaced = person("k-none", "Ari Unplaced", { awaiting_reply: 30 });
    const rankedList = rankNeedsSupport([second, unplaced, first]);
    expect(rankedList.map((p) => p.key)).toEqual(["k-first", "k-second"]);

    render(<TeamDashboard data={{ ...view, people: [second, unplaced, first] }} />);
    const watchlist = screen.getByTestId("team-watchlist");
    const rows = within(watchlist).getAllByRole("button");
    expect(rows[0]).toHaveTextContent("Morgan Active");
    expect(rows[0]).toHaveTextContent("1 of 2 · Unassigned");
    expect(watchlist).not.toHaveTextContent("Ari Unplaced");
    expect(watchlist).toHaveTextContent("Most waiting on them");
    expect(screen.queryByTestId("team-channel-legend")).toBeNull();
    expect(screen.getByTestId("team-monitoring-panel")).toHaveTextContent("last 7 days");
    fireEvent.click(screen.getByRole("radio", { name: "28 days" }));
    expect(screen.getByTestId("team-monitoring-panel")).toHaveTextContent("last 28 days");
  });

  it("replaces MC steps jargon with Tasks in the person drilldown drawer and pads Busiest hours", async () => {
    const withMc = person("k1", "Avery Lindqvist", {
      team: "Quality",
      d7: { mail_sent: 10 },
      d28: { mail_sent: 20, mc_tasks: 3 },
    });
    vi.mocked(getTeamPerson).mockResolvedValueOnce({
      person: withMc,
      items: [],
      withheld: 0,
      truncated: false,
      timeline: [],
      partners: [],
    } as never);
    render(<TeamDashboard data={{ ...view, people: [withMc] }} />);

    const hoursHeader = within(screen.getByTestId("team-table")).getByRole("columnheader", { name: "Busiest hours" });
    expect(hoursHeader.className).toContain("pr-4");

    fireEvent.click(screen.getAllByTestId("team-row")[0]);
    const sheet = await screen.findByTestId("team-person");
    expect(sheet).toHaveTextContent("Tasks");
    expect(sheet).not.toHaveTextContent("MC steps");
  });

  it("switches per-person standing prose between 7 days and 28 days and never prints among No role", () => {
    const mkSt = (compared: string, of: number, outRank: number, needRank: number, why: string) => ({
      role: compared,
      compared_with: compared,
      of,
      output_rank: outRank,
      need_rank: needRank,
      need_of: of,
      need_why: why,
      closed: 4,
      replies: 6,
      handled: 5,
      reply_minutes: 45,
      waiting: 2,
      why,
    });
    const p1 = person("k1", "Avery Lindqvist", {
      d7: { mail_sent: 12 },
      d28: { mail_sent: 40 },
      awaiting_reply: 2,
      standing: mkSt(
        "No role",
        2,
        1,
        1,
        "Closed 18 asks in 28 days, replied to 25, median reply 3.0 h, 2 currently waiting (1 of 2 for output and 1 of 2 for support among No role).",
      ),
      standing_7: mkSt(
        "Unassigned",
        2,
        1,
        1,
        "Closed 4 asks in 7 days, replied to 6, median reply 45 min, 2 currently waiting (1 of 2 for output and 1 of 2 for support among unassigned staff).",
      ),
    });

    render(<TeamDashboard data={{ ...view, people: [p1] }} />);
    const panel = screen.getByTestId("team-monitoring-panel");

    // Default 7-day toggle shows 7-day standing prose and never "in 28 days" or "No role"
    expect(panel).toHaveTextContent("Closed 4 asks in 7 days");
    expect(panel).not.toHaveTextContent("in 28 days");
    expect(panel).not.toHaveTextContent("No role");
    expect(panel).toHaveTextContent("among unassigned staff");

    // Switching to 28 days displays 28-day standing prose and still sanitizes any legacy "among No role"
    fireEvent.click(screen.getByRole("radio", { name: "28 days" }));
    expect(panel).toHaveTextContent("Closed 18 asks in 28 days");
    expect(panel).not.toHaveTextContent("among No role");
    expect(panel).toHaveTextContent("among unassigned staff");

    // When standing_7 is absent on a legacy payload, fallback stays truthful about 28 days (never fabricates "in 7 days")
    const legacyOnly = person("k2", "Jordan Legacy", {
      d7: { mail_sent: 5 },
      d28: { mail_sent: 20 },
      standing: mkSt(
        "No role",
        2,
        2,
        2,
        "Closed 12 asks in 28 days, replied to 10, median reply 1.5 h, none currently waiting (2 of 2 for output and 2 of 2 for support among No role).",
      ),
    });
    const fallback7 = standingFor(legacyOnly, 7);
    expect(fallback7?.why).toContain("in 28 days");
    expect(fallback7?.why).not.toContain("in 7 days");
    expect(fallback7?.why).toContain("among unassigned staff");
    expect(fallback7?.why).not.toContain("No role");
  });
});
