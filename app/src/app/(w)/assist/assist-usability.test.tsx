import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AssistJob, AssistPiece, PreparedItem } from "@/lib/api";
import { clearAskPort, readAskPort } from "@/lib/ask-port";
import type { HomeNeedItem, ProactiveSuggestion } from "@/lib/types";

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
  decideAssistPiece: vi.fn(),
  reopenAutopilotItem: vi.fn(),
  refineAssistItem: vi.fn(),
  prepareAssistChange: vi.fn(),
  getPrepared: vi.fn(),
  getAutopilot: vi.fn(),
  getSource: vi.fn(),
  getPieceEvidence: vi.fn(),
  viewingAs: null as { key: string; name: string } | null,
  searchParams: new URLSearchParams(),
}));

vi.mock("next/navigation", () => ({
  useSearchParams: () => mocks.searchParams,
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn() }),
}));

vi.mock("../shell", () => ({
  Avatar: ({ name }: { name: string }) => <span>{name}</span>,
  Who: ({ name }: { name?: string | null }) => <span>{name ?? "System"}</span>,
  publishHomeDecisions: vi.fn(),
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
  decideAssistPiece: (...a: unknown[]) => mocks.decideAssistPiece(...a),
  reopenAutopilotItem: (...a: unknown[]) => mocks.reopenAutopilotItem(...a),
  refineAssistItem: (...a: unknown[]) => mocks.refineAssistItem(...a),
  prepareAssistChange: (...a: unknown[]) => mocks.prepareAssistChange(...a),
  getPrepared: (...a: unknown[]) => mocks.getPrepared(...a),
  getAutopilot: (...a: unknown[]) => mocks.getAutopilot(...a),
  getSource: (...a: unknown[]) => mocks.getSource(...a),
  getPieceEvidence: (...a: unknown[]) => mocks.getPieceEvidence(...a),
}));

import { dedupeAssistQueues, isEmptyNeedShell, isEmptyPreparedShell, itemTitle, jobTitle } from "../../_core/data";
import { presentNeedItem } from "../page";
import { Item, Piece, Trail } from "../parts";
import WAssist from "./page";
import { rowOf } from "./triage";

function makePiece(overrides: Partial<AssistPiece> = {}): AssistPiece {
  return {
    n: 1,
    title: "Follow up on PO100412 packaging option",
    instruction: "Follow up on PO100412",
    status: "prepared",
    why: "PO100412 is 6 days past promised receipt and holds up order OR1000154282.",
    message: "",
    summary: "Prepared supplier follow-up email for PO100412.",
    reply: "Hi Jordan,\n\nCan we swap the packaging on PO100412 and confirm the ship date?\n\nThanks",
    ask: {
      question: "Which approach should go out?",
      options: [
        { label: "Confirm current pack", reply: "Hi Jordan, please confirm delivery for PO100412 as ordered." },
        { label: "Swap packaging & margin check", reply: "Hi Jordan, please quote the alternate packaging for PO100412." },
      ],
    },
    proposals: [
      {
        tool: "send_email",
        arguments: {
          system: "Mail",
          reason: "Supplier has not replied since Monday.",
          change: {
            to: ["jordan@northwind.example"],
            cc: ["ops@example.com"],
            subject: "PO100412 delivery and packaging",
            body: "Hi Jordan,\n\nCan we swap the packaging on PO100412 and confirm the ship date?\n\nThanks",
          },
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
    reads_traced: true,
    records_unread: [],
    unread_reads: [],
    planned_records: ["TASK-5871", "PurchaseOrder:bc:PO100412"],
    decision: "",
    edited_text: "",
    prepared_ids: {},
    ...overrides,
  };
}

function makeJob(pieces: AssistPiece[], overrides: Partial<AssistJob> = {}): AssistJob {
  return {
    job_id: "job-usability-1",
    text: "Chase PO100412 with Northwind",
    status: "finished",
    reason: "",
    message: "",
    progress: "",
    requested_at: "2026-12-01T10:00:00Z",
    summary: "Reviewed PO100412 and drafted options.",
    checklist: [],
    found: "PO100412 promised receipt was Nov 24.",
    not_found: "",
    nothing: "",
    planned: pieces.length,
    unread: [],
    fallbacks: [],
    plan_reads: [],
    unread_reads: [],
    pieces,
    ...overrides,
  };
}

function makeItem(overrides: Partial<PreparedItem> = {}): PreparedItem {
  return {
    item_id: "item-usability-1",
    sender: "jordan@northwind.example",
    channel: "mail",
    subject: "Prepared for you: ",
    summary: "",
    message: "",
    kind: "reply",
    to: ["jordan@northwind.example"],
    cc: [],
    body: "Hi Jordan, thanks for the update.",
    edited: false,
    ask: "",
    facts: ["PO100412 is 6 days overdue in Business Central"],
    links: [
      { label: "Email thread", href: "https://outlook.office365.com/owa/?ItemID=MSG-1" },
      { label: "Cost sheet", href: "https://contoso.sharepoint.com/sites/Ops/CostSheet.xlsx" },
    ],
    created_at: "2026-12-01T09:00:00Z",
    ...overrides,
  };
}

describe("Assist & Home Needs You usability: clean titles, Why + Chain of Custody, editable controls, blocked writes", () => {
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
    clearAskPort();
    mocks.getAssistJobs.mockResolvedValue({ status: "ok", reason: "", jobs: [] });
    mocks.getAutopilotDrafts.mockResolvedValue({ status: "ok", items: [] });
    mocks.getSuggestions.mockResolvedValue({ status: "read", total: 0, more: 0, items: [] });
    mocks.getActionStates.mockResolvedValue({ cards: {} });
    mocks.getAssistWorkflows.mockResolvedValue({ status: "ok", workflows: [], templates: [], routines: [] });
    mocks.getAutopilot.mockResolvedValue({ my_drafts: [], my_opt_ins: [] });
    mocks.getSource.mockRejectedValue(new Error("not needed"));
    mocks.getPieceEvidence.mockRejectedValue(new Error("not needed"));
  });

  afterEach(() => {
    cleanup();
    clearAskPort();
    vi.clearAllMocks();
  });

  it("never renders blank 'Prepared for you: ' titles and hides truly empty dead shells across Assist and Home Needs You", () => {
    // 1. PreparedItem with blank "Prepared for you: " subject synthesizes from summary, todo.what, or happened.subject
    const fromTodo = makeItem({
      item_id: "todo-synth",
      kind: "todo",
      subject: "Prepared for you: ",
      body: "",
      facts: [],
      todos: [{ system: "BC", record: "PO100412", what: "Confirm carton count on PO100412" }],
    });
    expect(itemTitle(fromTodo)).toBe("Confirm carton count on PO100412");
    expect(rowOf({ item: fromTodo }, "task").title).toBe("Confirm carton count on PO100412");

    // Card title/summary record takes precedence over an older record code in the email thread subject
    const poMismatch = makeItem({
      item_id: "po-chip-precedence",
      kind: "todo",
      subject: "RE: M10 Shipment PO 1380",
      summary: "You said: deliver PO 1381 with this order on Monday",
      body: "",
      facts: [],
    });
    expect(rowOf({ item: poMismatch }, "task").record).toBe("PO 1381");

    const fromHappened = makeItem({
      item_id: "hap-synth",
      subject: "Prepared for you:",
      summary: "",
      ask: "",
      body: "Draft text",
      facts: [],
      ...({ happened: { subject: "CAD/USD margin review for Q4" } } as Record<string, unknown>),
    });
    expect(itemTitle(fromHappened)).toBe("CAD/USD margin review for Q4");

    // 2. Truly empty dead shell is detected and filtered out of Assist queues
    const deadShell = makeItem({
      item_id: "dead-shell",
      subject: "Prepared for you: ",
      summary: "",
      ask: "",
      message: "",
      body: "",
      facts: [],
      todos: [],
      jobs: [],
      options: [],
      links: [],
    });
    expect(isEmptyPreparedShell(deadShell)).toBe(true);
    const queues = dedupeAssistQueues({ jobs: [], items: [deadShell, fromTodo] });
    expect(queues.readyItems.map((i) => i.item_id)).toEqual(["todo-synth"]);
    expect(queues.waitingItems).toHaveLength(0);

    // 3. Job with blank "Prepared for you: " text falls back cleanly to summary/piece title
    const jobBlank = makeJob([makePiece()], { text: "Prepared for you: ", summary: "Check late POs for Acme" });
    expect(jobTitle(jobBlank.text, jobBlank)).toBe("Check late POs for Acme");

    // 4. HomeNeedItem with blank "Prepared for you: " title synthesizes cleanly; empty shell is flagged
    const needBlankTitle = {
      id: "need-1",
      kind: "task",
      action: "do",
      action_label: "Review",
      title: "Prepared for you: ",
      line: "Verify CAD/USD margin on quote QT1000012345",
      source: "mail",
      source_label: "Email",
      state: "open",
      rank: 1,
      draft_ready: false,
      still_open: false,
      href: "/assist",
    } as HomeNeedItem;
    expect(presentNeedItem(needBlankTitle).title).toBe("Verify CAD/USD margin on quote QT1000012345");

    const emptyNeed = {
      ...needBlankTitle,
      id: "need-dead",
      title: "Prepared for you: ",
      line: "Only you can see this.",
      ask: "",
      quote: "",
      body: "",
      facts: [],
      links: [],
    } as HomeNeedItem;
    expect(isEmptyNeedShell(emptyNeed)).toBe(true);
  });

  it("surfaces inline 'Why this recommendation', clickable Chain of Custody sources, Swap option, and Refine in Ask on Piece and Item", () => {
    const onShowTrail = vi.fn();
    const piece = makePiece();
    const job = makeJob([piece]);

    render(<Piece job={job} piece={piece} onJob={vi.fn()} onStep={vi.fn()} onShowTrail={onShowTrail} />);

    // Why + Chain of Custody inline
    const whyBox = screen.getByTestId("piece-why-evidence");
    expect(whyBox).toHaveTextContent("Why this recommendation");
    expect(whyBox).toHaveTextContent("PO100412 is 6 days past promised receipt");
    const mcSourceLink = whyBox.querySelector<HTMLAnchorElement>('a[href="https://mc.plxcustomer.io/tasks/TASK-5871"]');
    expect(mcSourceLink).toBeTruthy();
    expect(mcSourceLink).toHaveTextContent("Open in Mission Control");

    fireEvent.click(screen.getByTestId("piece-open-trail"));
    expect(onShowTrail).toHaveBeenCalledTimes(1);

    // Swap option + edit draft + Refine in Ask ports live edited draft
    fireEvent.click(screen.getAllByRole("button", { name: "Use this reply" })[1]);
    fireEvent.change(screen.getByTestId("piece-body-input"), {
      target: { value: "Swap to 250ml jar and recheck CAD/USD margin." },
    });
    fireEvent.click(screen.getByTestId("piece-refine-in-ask"));
    const ported = readAskPort();
    expect(ported).toBeTruthy();
    expect(ported?.summaryMarkdown).toContain("Swap to 250ml jar and recheck CAD/USD margin.");
    expect(ported?.summaryMarkdown).toContain("PO100412 is 6 days past promised receipt");

    cleanup();

    // Item renders inline Why + clickable external Outlook & SharePoint links + Trail href links
    const item = makeItem({ subject: "PO100412 margin check", ask: "Confirm whether to switch packaging" });
    render(<Item item={item} onStep={vi.fn()} onGone={vi.fn()} onShowTrail={onShowTrail} />);
    const itemWhy = screen.getByTestId("item-why-evidence");
    expect(itemWhy).toHaveTextContent("Why this recommendation");
    expect(itemWhy).toHaveTextContent("Confirm whether to switch packaging");
    const linksBox = screen.getByTestId("item-source-links");
    expect(linksBox).toHaveTextContent("Open in Outlook");
    expect(linksBox).toHaveTextContent("Open in SharePoint");
    expect(screen.getByTestId("item-refine-in-ask")).toHaveAttribute("href", "/ask?port=1");

    cleanup();

    render(
      <Trail
        entries={[
          {
            key: "ext-1",
            kind: "linked",
            title: "Original email",
            href: "https://outlook.office365.com/owa/?ItemID=MSG-99",
            tone: "info",
          },
        ]}
      />,
    );
    const trailLink = screen.getByRole("link", { name: /Open in Outlook/i });
    expect(trailLink).toHaveAttribute("href", "https://outlook.office365.com/owa/?ItemID=MSG-99");
    expect(trailLink).toHaveAttribute("target", "_blank");
  });

  it("replaces broken Approve buttons with a clean external 'Open in Mission Control' link when external sign-in is required", () => {
    const blockedPiece = makePiece({
      title: "Approve TASK-5871 in Mission Control",
      summary: "Task TASK-5871 requires human sign-in in Mission Control.",
      reply: "",
      ask: null,
      proposals: [],
      todos: [{ system: "MC", record: "TASK-5871", what: "Approve TASK-5871 in Mission Control" }],
      planned_records: ["TASK-5871"],
    });

    render(<Piece job={makeJob([blockedPiece])} piece={blockedPiece} onJob={vi.fn()} onStep={vi.fn()} />);

    expect(screen.queryByTestId("piece-approve-btn")).toBeNull();
    expect(screen.getByTestId("piece-blocked-write-note")).toBeInTheDocument();
    const extLink = screen.getByTestId("piece-open-external");
    expect(extLink).toHaveTextContent("Open in Mission Control");
    expect(extLink).toHaveAttribute("href", "https://mc.plxcustomer.io/tasks/TASK-5871");
    expect(extLink).toHaveAttribute("target", "_blank");
    expect(screen.getByTestId("piece-mark-done-btn")).toBeInTheDocument();
  });

  it("opens Assist cards when clicking anywhere on the row surface and renders Why + clickable sources on Suggestions", async () => {
    const suggestion: ProactiveSuggestion = {
      id: "sug-1",
      kind: "vendor_chase",
      headline: "PO100777 is 8 days overdue",
      acknowledged: false,
      new: true,
      rank: 1,
      confidence: { level: "high", why: "Verified in Business Central and supplier inbox." },
      impact: { orders_at_risk: 2 },
      subject: { type: "PurchaseOrder", object_id: "PurchaseOrder:bc:PO100777", label: "PO100777", open_url: "/po/PO100777" },
      action: { text: "Email supplier for updated ETA", rule: "vendor_chase", suggestion_only: true },
      draft: {
        audience: "vendor",
        channel: "email",
        sent: false,
        status: "draft_not_sent",
        to: { name: "Beacon", address: "ops@beacon.example", basis: "PO contact" },
        subject: "PO100777 ETA",
        body: "Hi Beacon, please share the revised ETA for PO100777.",
        facts: [],
      },
      actions: [],
      reasoning: [
        {
          text: "Promised receipt date passed 8 days ago with no receipt posted.",
          source: {
            handle: "bc://prod/po/PO100777",
            system: "BC",
            label: "PO100777",
            open_url: "https://businesscentral.dynamics.com/po/PO100777",
          },
        },
      ],
    };

    const job1 = makeJob([makePiece()], { job_id: "job-1", text: "Chase PO100412 with Northwind" });
    mocks.getAssistJobs.mockResolvedValue({ status: "ok", reason: "", jobs: [job1] });
    mocks.getSuggestions.mockResolvedValue({ status: "read", total: 1, more: 0, items: [suggestion] });

    render(<WAssist />);
    await screen.findByTestId("assist-split-pane");
    expect(screen.getByTestId("assist-detail-title")).toHaveTextContent("Chase PO100412 with Northwind");

    // Click the second row's <li> container directly (simulating clicking badge/padding rather than inner button)
    const secondRow = document.querySelector<HTMLLIElement>('li[data-i="1"]');
    expect(secondRow).toBeTruthy();
    fireEvent.click(secondRow!);

    await waitFor(() => expect(screen.getByTestId("assist-suggestion-detail")).toBeInTheDocument());
    // Default Draft & Act tab keeps the draft & Refine-in-Ask immediately visible above the fold
    expect(screen.getByTestId("suggestion-refine-in-ask")).toHaveAttribute("href", "/ask?port=1");
    expect(screen.queryByTestId("suggestion-why-evidence")).toBeNull();

    // Switching to Why & Sources reveals the Glass-Box trace & clickable sources
    fireEvent.click(screen.getByTestId("assist-tab-why"));
    const sugWhy = screen.getByTestId("suggestion-why-evidence");
    expect(sugWhy).toHaveTextContent("Why this recommendation");
    expect(sugWhy).toHaveTextContent("Verified in Business Central and supplier inbox.");
    expect(sugWhy).toHaveTextContent("Open in Business Central");

    // Switching to Chain of Custody shows the suggestion trail cleanly
    fireEvent.click(screen.getByTestId("assist-tab-custody"));
    expect(screen.getByTestId("assist-panel-custody")).toHaveTextContent("PO100777");
  });

  it("refines a Piece draft in-place with Before/After diff toggle, Revert, and Glass-Box Verification gaps", async () => {
    mocks.refineAssistItem.mockResolvedValueOnce({
      item_id: "job-usability-1:1",
      body: "Hi Jordan,\n\nWhen you have a moment, could we update the 250ml jar packaging on PO100412 and confirm the ship date?\n\nThanks",
      subject: "PO100412 delivery and packaging",
      to: ["jordan@northwind.example"],
      cc: ["ops@example.com", "purchasing@example.com"],
      lines: [],
      fx_rate: null,
      fx_source: "",
      fx_date: "",
      changes: [
        { field: "body", summary: "Adjusted draft for packaging (250ml jar)" },
        { field: "cc", summary: "Added CC: purchasing@example.com" },
      ],
      engine: "structured",
      note: "",
    });

    const piece = makePiece({
      records_unread: ["CostSheet_Q4.xlsx"],
      held_back: [{ to: ["warehouse@example.com"], why: "outbound_check_unavailable" }],
    });
    const job = makeJob([piece]);
    render(<Piece job={job} piece={piece} onJob={vi.fn()} onStep={vi.fn()} onShowTrail={vi.fn()} />);

    // Glass-Box Verification displays Sources Checked (N), Alternatives, and explicit amber Unverified/Data Gaps
    expect(screen.getByTestId("glassbox-sources")).toHaveTextContent("Sources Checked (2)");
    expect(screen.getByTestId("glassbox-alternatives")).toHaveTextContent("Confirm current pack");
    expect(screen.getByTestId("glassbox-gaps")).toHaveTextContent("Unverified / Data Gaps");
    expect(screen.getByTestId("glassbox-gaps")).toHaveTextContent("CostSheet_Q4.xlsx");

    // In-Place Refine bar updates live draft & CC and shows Before/After diff + Revert
    const input = screen.getByTestId("in-place-refine-input");
    fireEvent.change(input, {
      target: { value: "swap packaging to 250ml jar, soften paragraph 2, CC purchasing@example.com" },
    });
    fireEvent.click(screen.getByTestId("in-place-refine-submit"));

    await waitFor(() => expect(mocks.refineAssistItem).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId("piece-body-input")).toHaveValue(
      "Hi Jordan,\n\nWhen you have a moment, could we update the 250ml jar packaging on PO100412 and confirm the ship date?\n\nThanks",
    );
    expect(screen.getByTestId("piece-cc-input")).toHaveValue("ops@example.com, purchasing@example.com");
    expect(screen.getByTestId("in-place-refine-diff")).toBeInTheDocument();
    expect(screen.getByTestId("in-place-refine-before")).toHaveTextContent("Can we swap the packaging");
    expect(screen.getByTestId("in-place-refine-after")).toHaveTextContent("250ml jar packaging");

    // Toggle diff closed & open
    fireEvent.click(screen.getByTestId("in-place-refine-diff-toggle"));
    expect(screen.queryByTestId("in-place-refine-diff")).toBeNull();
    fireEvent.click(screen.getByTestId("in-place-refine-diff-toggle"));
    expect(screen.getByTestId("in-place-refine-diff")).toBeInTheDocument();

    // Revert restores exact original draft & CC
    fireEvent.click(screen.getByTestId("in-place-refine-revert"));
    expect(screen.getByTestId("piece-body-input")).toHaveValue(
      "Hi Jordan,\n\nCan we swap the packaging on PO100412 and confirm the ship date?\n\nThanks",
    );
    expect(screen.getByTestId("piece-cc-input")).toHaveValue("ops@example.com");
  });

  it("renders Malleable Quote editor inside Piece and persists edited lines & FX before 2-step Confirm", async () => {
    const quotePiece = makePiece({
      title: "Draft preliminary quote for Northwind",
      summary: "Prepared preliminary sales quote for Northwind.",
      reply: "",
      ask: null,
      proposals: [
        {
          tool: "plx.prepare_write",
          arguments: {
            system: "bc",
            operation: "sales_quote_create",
            reason: "Customer requested 200-unit quote.",
            change: {
              customerNumber: "C-100",
              currencyCode: "USD",
              fx_rate: 1.4,
              fx_source: "Bank of Canada daily noon rate",
              fx_date: "2026-12-01",
              salesQuoteLines: [
                {
                  lineObjectNumber: "FG-500",
                  description: "Mineral Lotion",
                  packaging_note: "200ml tube",
                  quantity: 200,
                  unit_cost_cad: 8.0,
                  unitPrice: 12.0,
                },
              ],
            },
          },
        },
      ],
    });
    const job = makeJob([quotePiece]);
    const onJob = vi.fn();
    mocks.decideAssistPiece.mockResolvedValue(job);
    mocks.prepareAssistChange.mockResolvedValue({ prepared_id: "pw-quote-1", state: "prepared" });
    mocks.getPrepared.mockResolvedValue({ prepared_id: "pw-quote-1", state: "prepared", live: false, missing: [] });

    render(<Piece job={job} piece={quotePiece} onJob={onJob} onStep={vi.fn()} />);

    expect(screen.getByTestId("malleable-draft-editor")).toBeInTheDocument();
    expect(screen.getByTestId("malleable-total-usd")).toHaveTextContent("US$2,400.00");
    expect(screen.getByTestId("malleable-total-cad")).toHaveTextContent("CA$3,360.00");

    // Edit quantity and unit price -> live recalculation
    fireEvent.change(screen.getByTestId("malleable-qty-0"), { target: { value: "250" } });
    fireEvent.change(screen.getByTestId("malleable-price-0"), { target: { value: "10" } });
    expect(screen.getByTestId("malleable-total-usd")).toHaveTextContent("US$2,500.00");
    expect(screen.getByTestId("malleable-total-cad")).toHaveTextContent("CA$3,500.00");

    // Approve & prepare persists edited lines & FX via decideAssistPiece before prepareAssistChange
    fireEvent.click(screen.getByTestId("piece-approve-btn"));
    await waitFor(() => expect(mocks.decideAssistPiece).toHaveBeenCalled());
    const [jobId, pieceN, body] = mocks.decideAssistPiece.mock.calls[0];
    expect(jobId).toBe("job-usability-1");
    expect(pieceN).toBe(1);
    expect(body.decision).toBe("edited");
    expect(body.edits["0"].currencyCode).toBe("USD");
    expect(body.edits["0"].fx_rate).toBe(1.4);
    expect(body.edits["0"].salesQuoteLines[0].quantity).toBe(250);
    expect(body.edits["0"].salesQuoteLines[0].unitPrice).toBe(10);
    await waitFor(() => expect(mocks.prepareAssistChange).toHaveBeenCalledWith("job-usability-1", 1, 0));
  });

  it("Why & Sources on a job piece lists each source with who, when, the exact line and a link that opens (the card evidence)", async () => {
    const job = makeJob([makePiece({ planned_records: ["teams-chat://chat-1/1733011200000"] })], { job_id: "job-evidence" });
    mocks.getAssistJobs.mockResolvedValue({ status: "ok", reason: "", jobs: [job] });
    mocks.getPieceEvidence.mockResolvedValue({
      item_id: "job-evidence:1",
      evidence: [{
        handle: "teams-chat://chat-1/1733011200000", system: "Teams", kind: "Teams message", title: "Chat with Ricardo",
        who: "Ricardo Savelli Fuzito", when: "2026-11-26T16:17:00+00:00",
        excerpt: "Let me know what you two decide and we'll build from there.", opened: true,
        open_url: "/source?handle=x", external_url: "https://teams.example/l/message/1",
        external_label: "Open in Teams", why: "The message this card is about", no_link: null,
      }],
      cited: 1, not_used: 0, repeated: 0, not_opened: 0,
    });
    render(<WAssist />);
    await screen.findByTestId("assist-split-pane");
    fireEvent.click(screen.getByTestId("assist-tab-why"));
    const whyPanel = screen.getByTestId("assist-panel-why");
    await waitFor(() => expect(whyPanel).toHaveTextContent("Ricardo Savelli Fuzito"));
    expect(mocks.getPieceEvidence).toHaveBeenCalledWith("job-evidence", 1, expect.anything());
    expect(whyPanel).toHaveTextContent("Let me know what you two decide");
    expect(within(whyPanel).getByRole("link", { name: /Open in Teams/ })).toHaveAttribute("href", "https://teams.example/l/message/1");
  });

  it("never triggers eager GET /api/source fetches on mount in /assist, Piece, or Trail while still opening records on click", async () => {
    const sixHandles = [
      "graph-mail://mailbox/msg-101",
      "teams-chat://chat-9/1733011200000",
      "sharepoint://sites/ops/Shared%20Documents/QuoteCosting.xlsx",
      "PurchaseOrder:bc:PO100412",
      "bc://tenant/company/salesQuotes/00000000-0000-0000-0000-000000000001",
      "api://public.order_entry/%7B%22id%22%3A42%7D",
    ];
    const richPiece = makePiece({
      planned_records: sixHandles.slice(0, 3),
      reads: sixHandles.slice(3),
    });
    const job = makeJob([richPiece], { job_id: "job-no-404" });
    mocks.getAssistJobs.mockResolvedValue({ status: "ok", reason: "", jobs: [job] });

    render(<WAssist />);
    await screen.findByTestId("assist-split-pane");
    // Default Draft & Act tab surfaces draft immediately with zero eager /api/source fetches
    expect(screen.getByTestId("piece-body-input")).toBeInTheDocument();
    expect(screen.queryByTestId("piece-why-evidence")).toBeNull();
    expect(mocks.getSource).not.toHaveBeenCalled();

    // Switching to Why & Sources shows clickable sources without eager /api/source fetches
    fireEvent.click(screen.getByTestId("assist-tab-why"));
    expect(screen.getByTestId("piece-source-links")).toBeInTheDocument();
    expect(screen.getByTestId("piece-source-links")).toHaveTextContent("QuoteCosting.xlsx");
    expect(screen.getByTestId("piece-source-links")).toHaveTextContent("Purchase order PO100412");
    expect(mocks.getSource).not.toHaveBeenCalled();

    // Clicking an in-app source chip still inspects the record on demand
    fireEvent.click(screen.getByRole("button", { name: /Purchase order PO100412/i }));
    expect(mocks.openRecord).toHaveBeenCalledWith("PurchaseOrder:bc:PO100412");

    // Switching to Chain of Custody (Trail) also avoids eager /api/source fetches
    fireEvent.click(screen.getByTestId("piece-open-trail"));
    await waitFor(() => expect(screen.queryByTestId("piece-why-evidence")).toBeNull());
    expect(screen.getByTestId("assist-panel-custody")).toBeInTheDocument();
    expect(mocks.getSource).not.toHaveBeenCalled();
  });

  it("replaces 4 giant stat boxes with a 1-line metadata strip and puts Draft & Act above the fold with clean horizontal tabs", async () => {
    const piece = makePiece({
      planned_records: [
        "TASK-4929",
        "teams-chat://chat-1/1733011200000",
        "teams-chat://chat-2/1733011200000",
      ],
      records_unread: ["apg_861c65b5005ebf4f"],
    });
    const job = makeJob([piece], {
      job_id: "job-above-fold",
      text: "Follow up on PO100412 packaging",
      summary: "Prepared supplier email for PO100412 packaging swap and updated delivery schedule.",
      checklist: [
        { text: "Verify carton count on PO100412" },
        { text: "Confirm unit price in CAD" },
      ],
    });
    const inboxItem = makeItem({
      item_id: "item-above-fold",
      kind: "reply",
      subject: "Confirm Q4 delivery window",
      message: "Hi team, can you confirm our Q4 delivery window for PO100412 before Friday afternoon?",
      body: "Hi Jordan, confirmed for Friday morning.",
    });
    mocks.getAssistJobs.mockResolvedValue({ status: "ok", reason: "", jobs: [job] });
    mocks.getAutopilotDrafts.mockResolvedValue({ status: "ok", items: [inboxItem] });

    render(<WAssist />);
    await screen.findByTestId("assist-split-pane");

    // 1. Sleek 1-line metadata strip (NO 4 giant stacked <dl>/<dt> stat boxes)
    const metaStrip = screen.getByTestId("assist-detail-meta-strip");
    const jobMeta = screen.getByTestId("assist-job-meta");
    expect(jobMeta.tagName).not.toBe("DL");
    expect(jobMeta.querySelectorAll("dt")).toHaveLength(0);
    expect(jobMeta).toHaveTextContent("Ready for your approval");
    // 12-05 owner: only what a person decides on (when, where it stands); no "1 of 1", no record count
    expect(jobMeta).not.toHaveTextContent("1 of 1");
    expect(jobMeta).not.toHaveTextContent("records read");
    expect(metaStrip).toHaveTextContent("Open in Ask");

    // 2. Default Draft & Act tab surfaces executive summary + editable draft + Approve immediately without checklist/why/custody walls
    const tabList = screen.getByTestId("assist-detail-tabs");
    expect(tabList).toHaveAttribute("role", "tablist");
    expect(screen.getByTestId("assist-tab-act")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("assist-panel-act")).not.toHaveAttribute("hidden");
    expect(screen.getByTestId("assist-exec-summary")).toHaveTextContent("Prepared supplier email for PO100412");
    expect(screen.getByTestId("piece-body-input")).toBeInTheDocument();
    expect(screen.getByTestId("piece-approve-btn")).toBeInTheDocument();

    // Checklist is hidden (not pushing draft down), Why & Sources and Chain of Custody are not rendered
    expect(screen.getByTestId("assist-panel-checklist")).toHaveAttribute("hidden");
    expect(screen.queryByTestId("assist-panel-why")).toBeNull();
    expect(screen.queryByTestId("piece-why-evidence")).toBeNull();
    expect(screen.queryByTestId("assist-panel-custody")).toBeNull();

    // Edit draft on Draft & Act to verify tab switching preserves live unsaved edits
    fireEvent.change(screen.getByTestId("piece-body-input"), { target: { value: "Edited draft text before checking tabs." } });

    // 3. Switch to Why & Sources tab: shows Glass-Box Trace, deduplicated sources, Mission Control kind (not PDF), and strips raw apg_... IDs
    fireEvent.click(screen.getByTestId("assist-tab-why"));
    expect(screen.getByTestId("assist-tab-why")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("assist-panel-act")).toHaveAttribute("hidden");
    const whyPanel = screen.getByTestId("assist-panel-why");
    expect(whyPanel).toHaveTextContent("Why this recommendation");
    expect(whyPanel).toHaveTextContent("TASK-4929");
    expect(whyPanel).toHaveTextContent("Mission Control");
    expect(whyPanel).toHaveTextContent("Message 1");
    expect(whyPanel).toHaveTextContent("Message 2");
    expect(whyPanel.textContent).not.toContain("apg_861c65b5005ebf4f");
    expect(whyPanel).toHaveTextContent("1 referenced record was not read");

    // 4. Switch to Checklist tab: reveals checklist & live badge updates 0/2 -> 1/2
    expect(screen.getByTestId("assist-tab-checklist-badge")).toHaveTextContent("0/2");
    fireEvent.click(screen.getByTestId("assist-tab-checklist"));
    expect(screen.getByTestId("assist-tab-checklist")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("assist-panel-checklist")).not.toHaveAttribute("hidden");
    const cbs = screen.getByTestId("assist-job-checklist").querySelectorAll<HTMLInputElement>('input[type="checkbox"]');
    fireEvent.click(cbs[0]);
    expect(screen.getByTestId("assist-tab-checklist-badge")).toHaveTextContent("1/2");
    expect(screen.getByTestId("checklist-progress")).toHaveTextContent("1 of 2 checked");

    // 5. Switch to Chain of Custody tab: reveals Trail cleanly
    fireEvent.click(screen.getByTestId("assist-tab-custody"));
    expect(screen.getByTestId("assist-tab-custody")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("assist-panel-custody")).toHaveTextContent("Follow up on PO100412 packaging");

    // 6. Returning to Draft & Act preserves the live draft edits
    fireEvent.click(screen.getByTestId("assist-tab-act"));
    expect(screen.getByTestId("assist-panel-act")).not.toHaveAttribute("hidden");
    expect(screen.getByTestId("piece-body-input")).toHaveValue("Edited draft text before checking tabs.");
  });

  it("offers no invented-scenario Quote Studio in the header: a quote is a job in the person's own words", async () => {
    // 12-02: the studio opened one made-up scenario (SKU-250-WASH at CAD 1.95/1.15, FX 1.38)
    render(<WAssist />);
    await screen.findByRole("button", { name: /Ask Assist to do something/i });
    expect(screen.queryByTestId("assist-quote-studio-btn")).toBeNull();
    expect(screen.queryByText(/SKU-250-WASH/)).toBeNull();
  });
});
