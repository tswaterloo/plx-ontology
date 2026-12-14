import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/errors";
import { formatDate } from "@/lib/format";
import { forgetKeptReads, keepRead } from "@/lib/use-read";

const navMocks = vi.hoisted(() => ({
  pathname: "/records",
  params: new URLSearchParams(),
  push: vi.fn(),
  replace: vi.fn(),
}));

const authState = vi.hoisted(() => ({
  status: "signed-in" as const,
  me: {
    principal: "staff:ana",
    display_name: "Ana Example",
    feedback_admin: true,
    owner: true,
    team_grants: ["SALES"],
  },
}));

const apiMocks = vi.hoisted(() => ({
  getOpsAlarms: vi.fn(),
  getTrust: vi.fn(),
  getFeedback: vi.fn(),
  getAllFeedback: vi.fn(),
  getGaps: vi.fn(),
  getObserved: vi.fn(),
  getMeasureCandidates: vi.fn(),
  setFeedbackStatus: vi.fn(),
  getTemplates: vi.fn(),
  getLearnedTemplates: vi.fn(),
  getAnswerBank: vi.fn(),
  deleteTemplate: vi.fn(),
  fillTemplate: vi.fn(),
  getAskChats: vi.fn(),
  getInsights: vi.fn(),
  getAssistJobs: vi.fn(),
  getSharePointFolders: vi.fn(),
  uploadArtifactToSharePoint: vi.fn(),
  getTeam: vi.fn(),
  getLabour: vi.fn(),
  getRecordList: vi.fn(),
  requestAssistJob: vi.fn(),
  getHistory: vi.fn(),
  getAsOf: vi.fn(),
  getSourceRecords: vi.fn(),
}));

vi.mock("next/navigation", () => ({
  usePathname: () => navMocks.pathname,
  useSearchParams: () => navMocks.params,
  useRouter: () => ({ push: navMocks.push, replace: navMocks.replace }),
}));

vi.mock("@/components/auth", () => ({
  useAuth: () => ({ state: authState }),
  RequireAuth: ({ children }: { children: React.ReactNode }) => children,
}));

vi.mock("@/components/feedback-dialog", () => ({
  useFeedbackDialog: () => ({ open: vi.fn() }),
}));

vi.mock("@/components/ui/toolbar", () => ({
  Toolbar: ({ title, actions }: { title: React.ReactNode; actions?: React.ReactNode }) => (
    <header data-toolbar="">
      <div><h1>{title}</h1></div>
      <div>{actions}</div>
    </header>
  ),
  ToolbarButton: ({ children, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) => (
    <button type="button" {...props}>
      {children}
    </button>
  ),
}));

vi.mock("@/components/shell", async (orig) => {
  const actual = await orig<typeof import("@/components/shell")>();
  return {
    ...actual,
    SectionTabs: () => <nav aria-label="Admin tabs" />,
  };
});

vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  getOpsAlarms: apiMocks.getOpsAlarms,
  getTrust: apiMocks.getTrust,
  getFeedback: apiMocks.getFeedback,
  getAllFeedback: apiMocks.getAllFeedback,
  getGaps: apiMocks.getGaps,
  getObserved: apiMocks.getObserved,
  getMeasureCandidates: apiMocks.getMeasureCandidates,
  setFeedbackStatus: apiMocks.setFeedbackStatus,
  getTemplates: apiMocks.getTemplates,
  getLearnedTemplates: apiMocks.getLearnedTemplates,
  getAnswerBank: apiMocks.getAnswerBank,
  deleteTemplate: apiMocks.deleteTemplate,
  fillTemplate: apiMocks.fillTemplate,
  getAskChats: apiMocks.getAskChats,
  getInsights: apiMocks.getInsights,
  getAssistJobs: apiMocks.getAssistJobs,
  getSharePointFolders: apiMocks.getSharePointFolders,
  uploadArtifactToSharePoint: apiMocks.uploadArtifactToSharePoint,
  getTeam: apiMocks.getTeam,
  getLabour: apiMocks.getLabour,
  getRecordList: apiMocks.getRecordList,
  requestAssistJob: apiMocks.requestAssistJob,
  getHistory: apiMocks.getHistory,
  getAsOf: apiMocks.getAsOf,
  getSourceRecords: apiMocks.getSourceRecords,
}));

import OpsPage from "@/app/(w)/ops/page";
import DataHealthPage from "@/app/(w)/data-health/page";
import FeedbackPage from "@/app/(w)/feedback/page";
import HelpPage from "@/app/(w)/help/page";
import TemplatesPage from "@/app/(w)/templates/page";
import SourcePage from "@/app/(w)/source/page";
import TeamPage from "@/app/(w)/team/page";
import { ArtifactsStudio } from "@/components/artifacts/artifacts-studio";
import { LabourView } from "@/components/labour-view";
import { LabelChangesView } from "@/components/label-changes";
import { LabelRevisionsView } from "@/components/label-revisions";
import { RecordHistory } from "@/components/record-history";
import { RecordList, formatVerdict } from "@/components/record-list";
import { OrderLine, Progress } from "@/components/record/parts";
import { RoleGuide } from "@/components/role-guide";
import { gapWords } from "@/components/watching/answers-right";
import { guideFor } from "@/lib/onboarding";

beforeEach(() => {
  forgetKeptReads();
  navMocks.pathname = "/records";
  navMocks.params = new URLSearchParams();
  navMocks.push.mockReset();
  navMocks.replace.mockReset();
  for (const fn of Object.values(apiMocks)) fn.mockReset();
  window.localStorage.clear();
  window.sessionStorage.clear();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("R4 secondary and record page audit", () => {
  it("keeps the assigned team and its note once, alongside guidance on unassigned checks", async () => {
    const opened_at = "2026-11-28T15:00:00Z";
    const known = { owner: "Example team", why: "Waiting for source records", until: "2026-12-01T15:00:00Z" };
    keepRead("/api/ops/status", {
      configured: true, running: true, checked_at: opened_at, every_minutes: 5,
      open: [
        { key: "unit:refresh.service", line: "Example refresh failed", opened_at, known },
        { key: "pg_vacuum", line: "Cleanup is overdue", opened_at },
      ],
      known: [{ key: "backup", line: "A file is missing", opened_at, known: { ...known, owner: "Backup team" } }],
      paused: [], recovered: [], checks: [],
    }, true, undefined, Date.now() - 120_000);
    apiMocks.getOpsAlarms.mockReturnValue(new Promise(() => undefined));
    const { unmount } = render(<OpsPage />);
    const note = await screen.findByTestId("ops-card-tech-unit:refresh.service");
    expect(note).toHaveTextContent(known.why);
    expect(screen.getAllByText(/With Example team/)).toHaveLength(1);
    expect(screen.getAllByText(/With Backup team/)).toHaveLength(1);
    expect(screen.getByText(/Check for long-running vacuum jobs/)).toBeInTheDocument();
    expect(screen.queryByText(/Check the current status and the last reported failure/)).toBeNull();
    unmount();
    forgetKeptReads();
  });

  it("OpsPage does not spin refresh icon perpetually on stale cache and renders a calm 403 card", async () => {
    keepRead("/api/ops/status", {
      configured: true,
      running: false,
      every_minutes: 5,
      checked_at: "2026-11-28T15:00:00Z",
      open: [],
      known: [],
      paused: [],
      recovered: [],
      checks: [],
    }, true, undefined, Date.now() - 120_000);
    apiMocks.getOpsAlarms.mockReturnValue(new Promise(() => undefined));

    const { unmount } = render(<OpsPage />);
    const btn = await screen.findByLabelText("Refresh reliability status");
    const icon = btn.querySelector("svg");
    expect(icon?.getAttribute("class") ?? "").not.toContain("animate-spin");
    const pausedBtn = await screen.findByTestId("ops-refresh-status");
    expect(pausedBtn.querySelector("svg")?.getAttribute("class") ?? "").not.toContain("animate-spin");
    unmount();

    forgetKeptReads();
    apiMocks.getOpsAlarms.mockRejectedValue(new ApiError(403, "forbidden"));
    render(<OpsPage />);
    const refused = await screen.findByTestId("ops-refused");
    expect(refused).toHaveTextContent(/don't have access/i);
    expect(within(refused).getByRole("link", { name: "Open Home" })).toHaveAttribute("href", "/");
  });

  it("DataHealthPage handles 403 refusal in a structured card and formats percentages cleanly", async () => {
    apiMocks.getTrust.mockRejectedValue(new ApiError(403, "forbidden"));
    const { unmount } = render(<DataHealthPage />);
    const card = await screen.findByTestId("trust-refused");
    expect(card).toHaveTextContent(/don't have access/i);
    expect(screen.getByRole("link", { name: "Open Home" })).toHaveAttribute("href", "/");
    unmount();

    expect(gapWords({ kind: "entity_gap" as unknown as "view", name: "freight_cost", asked: 3, defined: false })).toBe(
      "freight_cost (entity gap): asked 3 times, no definition",
    );
  });

  it("DataHealthPage shows the plaintext meter as a number toward 0, never as something needing attention", async () => {
    const page = {
      checked_at: "2026-12-10T08:00:00Z", freshness: [], answers: [], alert_rule: "", alerts: [], autopilot: [], lines: [], switches: [],
      plaintext: {
        status: "partial", values: 523612427, target: 0, copies: 33, copies_by_host: { box: 26, s7d3d: 3, sb4ec: 4 },
        by_class: [{ data_class: "comms", values: 191858555 }, { data_class: "identity", values: 173611522 }, { data_class: "search", values: 158142350 }],
        as_of: "2026-12-10T05:00:00Z", why: "18 places could not be counted",
      },
    };
    apiMocks.getTrust.mockResolvedValue(page);
    const { unmount } = render(<DataHealthPage />);
    const line = await screen.findByTestId("trust-plaintext");
    expect(line).toHaveTextContent("Plaintext sensitive values: 523,612,427 (message text 191,858,555, personal fields 173,611,522, search copies and indexes 158,142,350), plus 33 plaintext copies on disk (some places not counted yet); target 0");
    expect(screen.queryByText("Needs attention")).not.toBeInTheDocument();
    expect(line.className).toContain("text-muted");
    unmount();
    forgetKeptReads();
    apiMocks.getTrust.mockResolvedValue({ ...page, plaintext: { status: "not_run", values: null, target: 0, by_class: [], copies: null, copies_by_host: {}, as_of: null, why: "not run" } });
    render(<DataHealthPage />);
    expect(await screen.findByTestId("trust-plaintext")).toHaveTextContent("Plaintext sensitive values: not counted yet; target 0.");
  });

  it("FeedbackPage scrubs raw object_id, handles all underscores in withheld tags, and keeps valid dl markup", async () => {
    navMocks.pathname = "/feedback";
    apiMocks.getFeedback.mockResolvedValue({
      all_readers: true,
      total: 1,
      offset: 0,
      counts: { new: 1, accepted: 0, fixed: 0, wont_fix: 0 },
      entries: [
        {
          id: "fb-9",
          at: "2026-11-28T14:00:00Z",
          kind: "record",
          status: "new",
          mine: false,
          reader_name: "Ana Example",
          note: "Missing due date",
          object_type: "PurchaseOrder",
          object_id: 'PurchaseOrder:portal.app_po:{"id":"90412"}',
          withheld: ["bank_details_extra"],
          app_version: "1.0.0",
        },
      ],
    });
    apiMocks.setFeedbackStatus.mockRejectedValue(new ApiError(500, "internal"));

    render(<FeedbackPage />);
    const detail = await screen.findByTestId("feedback-detail");
    expect(detail.textContent).not.toContain('{"id":"90412"}');
    expect(detail.querySelector("dl > p")).toBeNull();
    expect(screen.getByTestId("feedback-withheld")).toHaveTextContent("bank details extra");

    fireEvent.click(within(within(detail).getByTestId("feedback-status")).getByRole("radio", { name: "Accepted" }));
    await waitFor(() => expect(within(detail).getByRole("alert")).toBeInTheDocument());
  });

  it("HelpPage links directly to Ask prompts and RoleGuide points to /assist?tab=automations", () => {
    const { unmount } = render(<HelpPage />);
    const tell = screen.getByTestId("help-tell");
    const tryLinks = within(tell).getAllByRole("link", { name: "Try in Ask" });
    expect(tryLinks.length).toBeGreaterThanOrEqual(5);
    expect(tryLinks[0].getAttribute("href")).toContain("/ask?q=");
    unmount();

    render(<RoleGuide guide={guideFor("receivables")!} />);
    expect(screen.getByRole("link", { name: "Assist" })).toHaveAttribute("href", "/assist?tab=automations");
  });

  it("TemplatesPage confirms deletion inline and formats LearnedRow dates cleanly", async () => {
    apiMocks.getTemplates.mockResolvedValue({
      available: true,
      templates: [
        {
          id: 1,
          name: "Follow-up",
          doc_type: "supplier_email",
          body: "Hello {{supplier_name}}",
          placeholders: [],
          style_notes: "",
          shared_with: [],
          mine: true,
          uses: 0,
          created_at: "2026-11-10T00:00:00Z",
          updated_at: "2026-11-10T00:00:00Z",
        },
      ],
      kinds: ["supplier_email"],
      fields: [],
      share_roles: [],
    });
    apiMocks.getLearnedTemplates.mockResolvedValue({
      status: "read",
      learned_at: "2026-11-28T10:00:00Z",
      templates: [
        { kind: "quote", label: "Quote letter", documents: 4, last_sent: "2026-11-18", ask: "Make quote for " },
      ],
    });
    apiMocks.getAnswerBank.mockResolvedValue({ title: "Answers", rows: [], withheld: 0 });
    apiMocks.deleteTemplate.mockResolvedValue({});

    render(<TemplatesPage />);
    const row = await screen.findByTestId("template-row");
    fireEvent.click(within(row).getByTestId("template-delete"));
    expect(apiMocks.deleteTemplate).not.toHaveBeenCalled();
    fireEvent.click(within(row).getByTestId("template-delete-confirm"));
    await waitFor(() => expect(apiMocks.deleteTemplate).toHaveBeenCalledWith(1));

    const learned = await screen.findByTestId("learned-row");
    expect(learned.textContent).not.toContain("2026-11-18");
    expect(learned.textContent).toContain(formatDate("2026-11-18", { short: true }));
  });

  it("RecordList eliminates em-dash and float noise and Record primitives avoid rounded-full", async () => {
    expect(formatVerdict("neither")?.label).toBe("-");
    apiMocks.getRecordList.mockResolvedValue({
      view: "purchase_orders",
      title: "Purchase orders",
      total: 2,
      offset: 0,
      more: false,
      next_offset: 2,
      table: {
        key: "purchase_orders",
        title: "Purchase orders",
        columns: ["Number", "Amount", "Verdict"],
        rows: [
          [{ text: "PO-1", href: "/po/1" }, { money: { amount: "10.10", currency: "CAD" } }, { text: "neither" }],
          [{ text: "PO-2", href: "/po/2" }, { money: { amount: "20.20", currency: "CAD" } }, { text: "late" }],
        ],
        total: 2,
      },
      column_keys: ["number", "amount", "verdict"],
      sort: "number",
      direction: "desc",
      searchable: false,
      filters: [],
    });

    const { container } = render(<RecordList view="purchase_orders" />);
    const footer = await screen.findByTestId("record-list-footer");
    expect(footer).toHaveTextContent("Amount 30.30 CAD");
    expect(container.textContent).not.toContain("\u2014");
    expect(container.innerHTML).not.toContain("rounded-full");

    const partsDom = render(
      <div>
        <Progress pct={45} />
        <OrderLine ordered={Date.now() - 86_400_000 * 5} needed={Date.now() - 86_400_000} />
      </div>,
    );
    expect(partsDom.container.innerHTML).not.toContain("rounded-full");
  });

  it("ArtifactsStudio surfaces retry error when all sources fail", async () => {
    apiMocks.getSharePointFolders.mockResolvedValue({ folders: [] });
    apiMocks.getAskChats.mockRejectedValue(new ApiError(503, "upstream_unavailable"));
    apiMocks.getInsights.mockRejectedValue(new ApiError(503, "upstream_unavailable"));
    apiMocks.getAssistJobs.mockRejectedValue(new ApiError(503, "upstream_unavailable"));

    render(<ArtifactsStudio />);
    const err = await screen.findByTestId("artifacts-error");
    expect(err).toHaveTextContent(/not answering|try again/i);
    expect(within(err).getByRole("button", { name: /try again|retry/i })).toBeInTheDocument();
    expect(screen.getByTestId("artifacts-empty")).toBeInTheDocument();
  });

  it("SourcePage with empty handle renders friendly empty state without calling getSource", () => {
    navMocks.pathname = "/source";
    navMocks.params = new URLSearchParams();
    const fetchSpy = vi.fn();
    vi.stubGlobal("fetch", fetchSpy);

    render(<SourcePage />);
    expect(screen.getByTestId("source-missing")).toHaveTextContent("No source document selected");
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(apiMocks.getSourceRecords).not.toHaveBeenCalled();
  });

  it("RecordHistory uses arrow icon cleanly with empty state, and LabelChanges/LabelRevisions format dates", async () => {
    apiMocks.getHistory.mockResolvedValueOnce({
      object_id: "so-1",
      type: "SalesOrder",
      label: "SO 1",
      entries: [
        {
          at: "2026-11-28T12:00:00Z",
          kind: "changed",
          title: "Status changed",
          source: "Portal",
          changes: [{ property: "status", label: "Status", before: ["Open"], after: ["Closed"], more: false }],
          more_changes: false,
          link: null,
          link_label: null,
        },
      ],
      next_cursor: null,
      partial: false,
      message: null,
    });

    const { container } = render(<RecordHistory type="SalesOrder" id="so-1" />);
    await screen.findByTestId("history-change");
    expect(container.textContent).not.toContain("\u2192");

    apiMocks.getHistory.mockResolvedValueOnce({
      object_id: "so-2",
      type: "SalesOrder",
      label: "SO 2",
      entries: [],
      next_cursor: null,
      partial: false,
      message: null,
    });
    render(<RecordHistory type="SalesOrder" id="so-2" />);
    expect(await screen.findByTestId("history-empty")).toHaveTextContent("No changes recorded");

    render(
      <LabelChangesView
        data={{
          object_id: "Item:1",
          total: 1,
          stale: 0,
          no_approval: 0,
          changes: [{ id: "lc1", kind: "label_change", state: "approved", requested_on: "2026-11-10", approved_on: "2026-11-12", done_on: null, done_by: null, stale: false, no_approval: false }],
        }}
      />,
    );
    const changeEl = screen.getByTestId("label-change");
    expect(changeEl.textContent).not.toContain("2026-11-10");
    expect(changeEl.textContent).toContain(formatDate("2026-11-10", { short: true }));

    render(
      <LabelRevisionsView
        data={{
          object_id: "Item:1",
          revisions: 1,
          unapproved_current: 0,
          superseded_on_orders: [],
          families: [
            {
              family: "lbl",
              current_approved: true,
              revisions: [
                { id: "r1", rank: 1, name: "Label A", revision: "Rev 2", current: true, first_seen: "2026-11-05", superseded_on: null, approved_on: "2026-11-06", approved_by: "QA" },
              ],
            },
          ],
        }}
      />,
    );
    const revEl = screen.getByTestId("label-revision");
    expect(revEl.textContent).not.toContain("2026-11-05");
    expect(revEl.textContent).toContain(formatDate("2026-11-05", { short: true }));
  });

  it("LabourView formats dates and TeamPage handles 403 cleanly", async () => {
    render(
      <LabourView
        page={{
          state: "ready",
          note: "Hours only.",
          built_at: "2026-11-28T00:00:00Z",
          weeks: [
            {
              department: "production",
              week: "2026-11-16",
              run: null,
              hours: "120.00",
              overtime_hours: null,
              overtime_basis: "fewer_than_3",
              headcount_days: null,
              week_basis: "stated",
              markings: ["hr"],
              sources: [{ handle: "m1", sent: "2026-11-20" }],
            },
          ],
          trend: [{ department: "production", points: [{ week: "2026-11-16", hours: "120.00", overtime_hours: null }] }],
          alerts: [],
          older: false,
        }}
      />,
    );
    const table = screen.getByRole("table", { name: "Latest week by department" });
    expect(table.textContent).not.toContain("2026-11-16");
    expect(table.textContent).toContain(formatDate("2026-11-16", { short: true }));
    expect(table.textContent).toContain("Fewer than 3 people");

    apiMocks.getTeam.mockRejectedValue(new ApiError(403, "forbidden"));
    apiMocks.getLabour.mockRejectedValue(new ApiError(403, "forbidden"));
    // not leadership (owner 12-02): the page says so and never asks for the people
    apiMocks.getTeam.mockClear();
    const { unmount } = render(<TeamPage />);
    expect(await screen.findByTestId("team-leadership-only")).toHaveTextContent(/leadership only/i);
    expect(apiMocks.getTeam).not.toHaveBeenCalled();
    unmount();
    // a leader the server still refuses: said, never an empty page
    (authState.me as Record<string, unknown>).team_leader = true;
    render(<TeamPage />);
    expect(await screen.findByTestId("team-refused")).toHaveTextContent(/don't have access/i);
    delete (authState.me as Record<string, unknown>).team_leader;
  });
});
