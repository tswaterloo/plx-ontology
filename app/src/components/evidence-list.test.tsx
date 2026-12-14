import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { AssistJob, PreparedItem } from "@/lib/api";
import type { Answer, EvidenceItem, SourceView as SourceViewType } from "@/lib/types";
import { itemTrail, jobTrail } from "@/app/_core/trail";
import { EvidenceList, readableExcerpt } from "./evidence-list";
import { AskDisplaySwitcher } from "./ask-display-switcher";
import { SimpleAnswer } from "./simple-answer";
import { SourceDocument } from "./source-view";

vi.mock("./source-chip", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./source-chip")>();
  return {
    ...actual,
    SourceChip: ({ source }: { source: { label?: string } }) => <span>{source.label}</span>,
    EvidenceDrawer: ({ open, source }: { open: boolean; source: { label?: string } }) =>
      open ? <div data-testid="mock-evidence-drawer">{source.label}</div> : null,
  };
});

const SAMPLE_EVIDENCE: EvidenceItem[] = [
  {
    handle: "graph-mail://mbx-1/MSG1@v1",
    system: "Email",
    kind: "Email",
    title: "RE: DUTIES/ BROKERAGE FEES IN1000178656",
    who: "Alice Chen",
    when: "2026-05-05T18:38:00Z",
    excerpt: "Attached are the broker invoices for each line.",
    opened: true,
    open_url: "/source?handle=graph-mail%3A%2F%2Fmbx-1%2FMSG1%40v1",
    external_url: "https://outlook.office365.com/owa/?ItemID=MSG1",
    external_label: "Open in Outlook",
  },
  {
    handle: "sharepoint://drv-1/ITEM1@etag1",
    system: "File",
    kind: "SharePoint file",
    title: "Acme_BOL_Nov2025.pdf",
    who: "Ops",
    when: "2025-11-18T12:00:00Z",
    excerpt: null,
    opened: true,
    open_url: "/source?handle=sharepoint%3A%2F%2Fdrv-1%2FITEM1%40etag1",
    external_url: "https://contoso.sharepoint.com/sites/Ops/Acme_BOL_Nov2025.pdf",
    external_label: "Open in SharePoint",
  },
  {
    handle: "bc://production/fbd2ba74-f148-f111-b476-7ced8db443c4/purchaseOrders/u1",
    system: "BC",
    kind: "Purchase order",
    title: "Purchase order PO100432 · Acme Fragrances",
    who: "Acme Fragrances",
    when: "2025-07-15",
    excerpt: null,
    opened: false,
    open_url: "/source?handle=bc%3A%2F%2Fproduction%2F...",
    external_url: "https://businesscentral.dynamics.com/t/Production?company=My%20Company&page=50&filter='Purchase%20Header'.'No.'%20IS%20'PO100432'",
    external_label: "Open in Business Central",
  },
];

describe("EvidenceList & Chain of Custody", () => {
  it("keeps a shared row visible without a drilldown and preserves the original reader's action", () => {
    const item: EvidenceItem = {
      handle: "sql://" + "ab".repeat(10) + "#saved=1.50." + "b".repeat(64),
      system: "Query", kind: "Saved query row", title: "Saved query row · OR9842",
      opened: false, open_url: "/source?handle=saved",
    };
    const { rerender } = render(<EvidenceList items={[{
      ...item, can_open: false, no_link: "Only the original reader can open this saved row.",
    }]} />);
    const card = screen.getByTestId("evidence-item");
    expect(card).toHaveTextContent("OR9842");
    expect(card).toHaveTextContent("Only the original reader");
    expect(within(card).queryByRole("button")).toBeNull();
    expect(within(card).queryByRole("link")).toBeNull();
    rerender(<EvidenceList items={[item]} />);
    fireEvent.click(screen.getByTestId("evidence-open-source"));
    expect(screen.getByTestId("mock-evidence-drawer")).toHaveTextContent("OR9842");
  });

  it("renders exact original items with 1-click external links and system filters", () => {
    render(<EvidenceList items={SAMPLE_EVIDENCE} />);

    expect(screen.getAllByTestId("evidence-item")).toHaveLength(3);
    const links = screen.getAllByTestId("evidence-open-external");
    expect(links).toHaveLength(3);
    expect(links[0]).toHaveAttribute("aria-label", "Open in Outlook");
    expect(links[0]).toHaveAttribute("href", "https://outlook.office365.com/owa/?ItemID=MSG1");
    expect(links[1]).toHaveAttribute("aria-label", "Open in SharePoint");
    expect(links[2]).toHaveAttribute("aria-label", "Open in Business Central");

    // Filter down to SharePoint only
    fireEvent.click(screen.getByRole("button", { name: /SharePoint/i }));
    expect(screen.getAllByTestId("evidence-item")).toHaveLength(1);
    expect(screen.getByText("Acme_BOL_Nov2025.pdf")).toBeInTheDocument();

    // Clicking View opens the in-app original drawer
    fireEvent.click(screen.getByTestId("evidence-inspect"));
    expect(screen.getByTestId("mock-evidence-drawer")).toHaveTextContent("Acme_BOL_Nov2025.pdf");
  });

  it("shows exact Original sources in AskDisplaySwitcher Evidence tab and hides raw search table", () => {
    const answer = {
      answer_id: "a1",
      question: "Acme shipments",
      outcome: "answered",
      direct_answer: "4 shipments found.",
      facts: [],
      not_found: [],
      hidden: { count: 0, by_owner: [] },
      conflicts: [],
      freshness: { as_of: "2026-12-01T21:00:00Z", sources: [] },
      subjects: [],
      did_you_mean: [],
      conversation_id: "c1",
      latency_ms: 500,
      definitions: [],
      evidence: SAMPLE_EVIDENCE,
      cited: [
        {
          about: "mail, Teams and documents",
          columns: ["citation", "title"],
          rows: [["graph-mail://mbx-1/MSG1@v1", "RE: DUTIES"]],
          records: 1,
        },
        {
          about: "purchase orders",
          columns: ["po_number"],
          rows: [["PO100432"]],
          records: 1,
          query: "SELECT po_number FROM purchase_orders",
        },
      ],
    } as unknown as Answer;

    render(<AskDisplaySwitcher answer={answer} defaultView="evidence" />);

    expect(screen.getByText("Original sources")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open in SharePoint" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open in Outlook" })).toBeInTheDocument();
    expect(screen.queryByText(/mail, Teams and documents/i)).not.toBeInTheDocument();
    expect(screen.getByText(/Purchase orders/i)).toBeInTheDocument();
  });

  it("renders external open button in SourceView for SharePoint files", () => {
    const view: SourceViewType = {
      handle: "sharepoint://drv-1/ITEM1@etag1",
      system: "File",
      label: "SharePoint file",
      kind: "text",
      title: "Acme_BOL_Nov2025.pdf",
      text: "Bill of lading contents",
      text_offset: 0,
      changed_since: false,
      external_url: "https://contoso.sharepoint.com/sites/Ops/Acme_BOL_Nov2025.pdf",
      external_label: "Open in SharePoint",
    };

    render(<SourceDocument view={view} text={view.text ?? ""} />);
    const link = screen.getByTestId("source-open-external");
    expect(link).toHaveTextContent("Open in SharePoint");
    expect(link).toHaveAttribute("href", "https://contoso.sharepoint.com/sites/Ops/Acme_BOL_Nov2025.pdf");
  });

  it("lists the sources once each in How I got this, by their own system, nothing strung around the answer", async () => {
    const answer = {
      answer_id: "a-vis",
      question: "Where is PO100432?",
      outcome: "answered",
      direct_answer: "PO100432 is confirmed per email and BOL.",
      facts: [],
      not_found: [],
      hidden: { count: 0, by_owner: [] },
      conflicts: [],
      freshness: { as_of: "2026-12-01T21:00:00Z", sources: [] },
      subjects: [],
      did_you_mean: [],
      conversation_id: "c-vis",
      latency_ms: 400,
      definitions: [],
      evidence: [
        ...SAMPLE_EVIDENCE,
        // a duplicate handle is one source
        { ...SAMPLE_EVIDENCE[0] },
      ],
      cited: [],
    } as unknown as Answer;

    render(<SimpleAnswer answer={answer} streamed="" busy={false} />);
    expect(screen.queryByTestId("chain-of-custody")).toBeNull();
    expect(screen.queryAllByTestId("evidence-item")).toHaveLength(0);
    fireEvent.click(screen.getByTestId("answer-how-open"));
    const listed = await screen.findAllByTestId("how-source");
    expect(listed).toHaveLength(3);
    expect(listed.map((e) => e.textContent)).toEqual([expect.stringContaining("Outlook"), expect.stringContaining("SharePoint"), expect.stringContaining("Business Central")]);
  });

  it("says a captured copy once, on its Open copy action: no repeated disclaimer, badge or legend line (12-05 owner)", () => {
    const capturedItems: EvidenceItem[] = [1, 2, 3].map((n) => ({
      handle: `graph-mail://mbx-other/M${n}@v1`,
      system: "Email",
      kind: "Email",
      title: `Re: Shipment update ${n}`,
      who: "Venessa",
      when: "2026-11-01T14:00:00Z",
      excerpt: null,
      opened: false,
      open_url: `/source?handle=graph-mail%3A%2F%2Fmbx-other%2FM${n}%40v1`,
      external_url: null,
      external_label: null,
      no_link: "Copy from venessa@example.com's Outlook, captured 1 Nov 2026; not in your mailbox. It opens here as captured.",
    }));

    render(<EvidenceList items={capturedItems} />);

    expect(screen.queryAllByTestId("evidence-copy-legend")).toHaveLength(0);
    expect(screen.queryAllByTestId("evidence-no-link")).toHaveLength(0);
    expect(screen.queryAllByTestId("evidence-copy-badge")).toHaveLength(0);
    const opens = screen.getAllByTestId("evidence-open-copy");
    expect(opens).toHaveLength(3);
    expect(opens[0]).toHaveTextContent(/^Open$/);
    expect(opens[0]).toHaveAttribute("aria-label", "Open the captured copy");
    // whose mailbox it was captured from is one hover away, on the action itself
    expect(opens[0]).toHaveAttribute("title", expect.stringContaining("captured 1 Nov 2026"));
  });

  it("reads a spreadsheet row as text and says a reason every item shares only once", () => {
    const rows: EvidenceItem[] = [1, 2].map((n) => ({
      handle: `graph-mail://mbx/A${n}@v1#attachment=x${n}`,
      system: "Email",
      kind: "Email attachment",
      title: `Reconciliation ${n}.xlsx`,
      who: null,
      when: null,
      excerpt: "r5 | 5099056 | 2025-07-16 | | 3468.75 | PY00021663 | Sidia Braless fragrance oil",
      opened: true,
      open_url: null,
      external_url: null,
      external_label: null,
      why: "Named in the answer",
    }));
    rows.push({ ...rows[0], handle: "graph-mail://mbx/A3@v1", title: "Re: PO00212", excerpt: "Shipped today.", why: "Opened while answering; the same passage is in 1 other copy" });
    render(<EvidenceList items={rows} />);
    const quotes = screen.getAllByTestId("evidence-quote").map((q) => q.textContent);
    // no header kept with it (an answer from before 12-05): a few values, not the run
    expect(quotes[0]).toBe("\u201c5099056 \u00b7 16 Jul 2025 \u00b7 3,468.75 \u00b7 PY00021663 \u2026\u201d");
    expect(quotes.join(" ")).not.toMatch(/\||\br5\b|2025-07-16/);
    expect(quotes[2]).toBe("\u201cShipped today.\u201d");   // not a row: as written
    expect(screen.queryAllByText("Named in the answer")).toHaveLength(0);
    expect(screen.queryByText(/same passage/)).toBeNull();
    expect(readableExcerpt("Paid in full on 9 Oct 2026 | ok")).toBe("Paid in full on 9 Oct 2026 | ok");
    // one action per row: every row's primary says "Open"; Inspect is the quiet second
    for (const row of screen.getAllByTestId("evidence-item")) {
      const actions = [...row.querySelectorAll("a, button")].filter((el) => /^Open$/.test(el.textContent ?? ""));
      expect(actions.length).toBeLessThanOrEqual(1);
    }
  });

  it("renders Portal external link, in-app record route View link, and attachment SourceDocument label", () => {
    const extraEvidence: EvidenceItem[] = [
      {
        handle: "portal://purchase-orders/PO100523",
        system: "Portal",
        kind: "Purchase order",
        title: "Purchase order PO100523 · North Co",
        who: "North Co",
        when: "2026-11-12",
        excerpt: null,
        opened: false,
        open_url: "/records?q=PO100523",
        external_url: "https://portal.contoso.example/purchase-orders/PO100523",
        external_label: "Open in Portal",
      },
    ];
    render(<EvidenceList items={extraEvidence} />);
    expect(screen.getByTestId("evidence-open-external")).toHaveAttribute("aria-label", "Open in Portal");
    expect(screen.getByTestId("evidence-inspect-link")).toHaveAttribute("href", "/records?q=PO100523");

    const attView: SourceViewType = {
      handle: "graph-mail://mbx-1/MSG1@v1#attachment=A1&sha256=" + "a".repeat(64),
      system: "Email",
      label: "Email attachment",
      kind: "text",
      title: "Broker_Invoice.pdf",
      text: "Customs duty $420 CAD",
      text_offset: 0,
      changed_since: false,
      external_url: "https://outlook.office365.com/owa/?ItemID=MSG1",
      external_label: "Open in Outlook",
    };
    render(<SourceDocument view={attView} text={attView.text ?? ""} />);
    expect(screen.getByTestId("source-open-external")).toHaveTextContent("Open in Outlook");
  });

  it("surfaces opened tool_reads first in jobTrail and deduplicates links in itemTrail", () => {
    const job = {
      job_id: "j1",
      requested_at: "2026-12-01T10:00:00Z",
      text: "Check vendor quote",
      found: "Found quote PDF.",
      not_found: "",
      pieces: [
        {
          n: 1,
          title: "Read email and attachment",
          status: "prepared",
          planned_records: ["graph-mail://mbx-1/MSG2@v1"],
          prepared_ids: {},
          tool_reads: [
            { tool: "plx.open", failed: false, arguments: { citation: "graph-mail://mbx-1/MSG1@v1" } },
            { tool: "plx.read_document", failed: false, arguments: { citation: "graph-mail://r.aaaaaaaaaa" } },
            { tool: "plx.read_web_link", failed: false, arguments: { url: "https://docs.contoso.example/spec" } },
          ],
        },
      ],
    } as unknown as AssistJob;

    const jEntries = jobTrail(job);
    const planned = jEntries.find((e) => e.kind === "planned");
    expect(planned?.records).toEqual([
      "graph-mail://mbx-1/MSG1@v1",
      "https://docs.contoso.example/spec",
      "graph-mail://mbx-1/MSG2@v1",
    ]);

    const item = {
      item_id: "i1",
      sender: "Ops Monitor",
      channel: "system",
      subject: "Late PO",
      message: "PO late",
      kind: "alert",
      to: [],
      cc: [],
      body: "",
      edited: false,
      ask: "",
      facts: [],
      created_at: "2026-12-01T11:00:00Z",
      links: [
        { label: "Open in Outlook", href: "https://outlook.office365.com/owa/?ItemID=MSG1" },
        { label: "Open in Outlook", href: "https://outlook.office365.com/owa/?ItemID=MSG1" },
      ],
    } as unknown as PreparedItem;

    const iEntries = itemTrail(item);
    expect(iEntries[0].detail).toContain("system event");
    expect(iEntries.filter((e) => e.kind === "linked")).toHaveLength(1);
  });

  it("cleans Sage 300 AROBL SourceDocument title, formats money, tucks zero ERP columns, and shows on-prem actions", () => {
    const sageView: SourceViewType = {
      handle: "sage://AROBL/CUST01|IN00000366",
      system: "Sage",
      label: "Sage Open document",
      kind: "record",
      title: "Open document",
      text: null,
      text_offset: 0,
      next_offset: null,
      changed_since: false,
      external_url: null,
      external_label: null,
      fields: {
        Pk: "CUST01 | IN00000366",
        Amtbase1hc: "56728.640",
        Amtbase1tc: "56728.640",
        Amtbase2hc: "0",
        Amtbase2tc: "0",
        Amtbase3hc: "0",
        Amtbase4hc: "0",
        Amtbase5hc: "0",
        Amtdischc: "0",
        Amtduehc: "64103.360",
        Amtduetc: "64103.360",
        Amtinvhc: "64103.360",
        Amtinvtc: "64103.360",
        Dateinvc: "20260415",
        Audtuser: "ADMIN",
      },
    };

    render(<SourceDocument view={sageView} text="" />);

    expect(screen.getByTestId("source-title")).toHaveTextContent("Invoice IN00000366 · CUST01");
    expect(screen.getByTestId("source-title")).not.toHaveTextContent("Open document");

    const fieldsGrid = screen.getByTestId("source-fields");
    expect(fieldsGrid).toHaveTextContent("Invoice #");
    expect(fieldsGrid).toHaveTextContent("IN00000366");
    expect(fieldsGrid).toHaveTextContent("$64,103.36");
    expect(fieldsGrid).toHaveTextContent("$56,728.64");
    expect(fieldsGrid).toHaveTextContent("2026-04-15");
    expect(fieldsGrid).not.toHaveTextContent(/Amtbase2hc/i);
    expect(fieldsGrid).not.toHaveTextContent(/Audtuser/i);

    const rawDetails = screen.getByTestId("record-raw-fields");
    expect(rawDetails).not.toHaveAttribute("open");
    expect(rawDetails).toHaveTextContent(/All raw ERP fields/);

    expect(screen.getByTestId("source-open-record")).toHaveAttribute("href", "/source?handle=sage%3A%2F%2FAROBL%2FCUST01%7CIN00000366");
    expect(screen.getByTestId("source-copy-ref")).toHaveTextContent("Copy ref");
    expect(screen.getByTestId("source-onprem-badge")).toHaveTextContent("On-prem Sage 300 · Ref IN00000366");
  });

  it("deduplicates Chain of Custody rows, cleans generic Sage titles, and never dead-ends without open_url", () => {
    const sageItems: EvidenceItem[] = [
      {
        handle: "sage://AROBL/CUST01|IN00000366",
        system: "Sage",
        kind: "Open document",
        title: "Open document",
        who: null,
        when: "2026-04-15",
        excerpt: null,
        opened: false,
        open_url: null,
        external_url: null,
        external_label: null,
      },
      {
        handle: "sage://AROBL/CUST01|IN00000366",
        system: "Sage",
        kind: "Open document",
        title: "Open document",
        who: null,
        when: "2026-04-15",
        excerpt: null,
        opened: true,
        open_url: null,
        external_url: null,
        external_label: null,
      },
    ];

    render(<EvidenceList items={sageItems} />);

    // Deduplicated to 1 crisp row
    expect(screen.getAllByTestId("evidence-item")).toHaveLength(1);
    expect(screen.getByText("Invoice IN00000366 · CUST01")).toBeInTheDocument();
    expect(screen.queryByText("Open document")).toBeNull();
    expect(screen.getByTestId("evidence-source-badge")).toHaveTextContent("Sage 300");
    expect(screen.getByTestId("evidence-onprem-badge")).toHaveTextContent("On-prem");

    // Open shows the record itself (never a search back on Ask, owner 12-09) + 1-click Inspect drawer (never dead-ends!)
    expect(screen.queryByTestId("evidence-open-record")).toBeNull();
    expect(document.querySelector('a[href*="/ask?find="]')).toBeNull();
    fireEvent.click(screen.getByTestId("evidence-open-source"));
    expect(screen.getByTestId("mock-evidence-drawer")).toHaveTextContent("Invoice IN00000366 · CUST01");
  });

  it("strips email reply-header noise from snippets and suppresses repetitive Opened while answering boilerplate", () => {
    const noisyMail: EvidenceItem[] = [
      {
        handle: "graph-mail://mbx-1/NOISY@v1",
        system: "Email",
        kind: "Email",
        title: "Stork freight invoice",
        who: "Venessa",
        when: "2026-10-05T12:00:00Z",
        excerpt: "On Wed, Oct 4, 2026 at 3:12 PM Alice wrote:\nFrom: Alice\nSent: Tuesday, Oct 4, 2026\nTo: Venessa\nSubject: Stork freight\nHi Venessa, please find invoice 1752 attached.",
        opened: true,
        why: "Opened while answering",
        open_url: "/source?handle=graph-mail%3A%2F%2Fmbx-1%2FNOISY%40v1",
        external_url: null,
        external_label: null,
      },
    ];
    render(<EvidenceList items={noisyMail} />);
    const quote = screen.getByTestId("evidence-quote");
    expect(quote).toHaveTextContent("Hi Venessa, please find invoice 1752 attached.");
    expect(quote).not.toHaveTextContent(/On Wed,|Sent:|From:/i);
    expect(screen.queryByTestId("evidence-why")).toBeNull();
  });

  it("labels FileMaker records as FileMaker (desktop) and sql:// items as In-app calculation without Copy/broken noise", () => {
    const items: EvidenceItem[] = [
      {
        handle: "fm://batches/10829",
        system: "FileMaker",
        kind: "Production batch",
        title: "Batch BC-26101A",
        who: null,
        when: "2026-12-01",
        excerpt: null,
        opened: true,
        open_url: "/source?handle=fm%3A%2F%2Fbatches%2F10829",
        external_url: null,
        external_label: null,
        opens_copy: true,
        no_link: "FileMaker (desktop) has no web page to link to; this is the FileMaker record as read, opened here.",
      },
      {
        handle: "sql://0123456789abcdef0123",
        system: "Sage",
        kind: "Sales invoice",
        title: "Sales invoices (42 rows)",
        who: null,
        when: "2026-12-04",
        excerpt: "42 rows read from sales_invoices",
        opened: true,
        open_url: "/source?handle=sql%3A%2F%2F0123456789abcdef0123",
        external_url: null,
        external_label: null,
        opens_copy: true,
        no_link: "A calculation over the records, not a record in another system: it opens here.",
      },
    ];

    render(<EvidenceList items={items} />);

    // FileMaker shows clean desktop label, not Copy or broken no-link text
    expect(screen.getByTestId("evidence-onprem-badge")).toHaveTextContent("FileMaker (desktop)");
    expect(screen.queryByTestId("evidence-copy-badge")).toBeNull();
    expect(screen.queryByTestId("evidence-no-link")).toBeNull();

    // sql:// shows In-app calculation badge + View calculation button opening the drawer
    const badges = screen.getAllByTestId("evidence-source-badge").map((el) => el.textContent);
    expect(badges).toContain("In-app calculation");
    fireEvent.click(screen.getByTestId("evidence-open-calculation"));
    expect(screen.getByTestId("mock-evidence-drawer")).toHaveTextContent("Sales invoices (42 rows)");

    // SourceDocument also labels FileMaker as FileMaker (desktop)
    const fmView: SourceViewType = {
      handle: "fm://batches/10829",
      system: "FileMaker",
      label: "Production batch",
      kind: "record",
      title: "Batch BC-26101A",
      text: null,
      text_offset: 0,
      next_offset: null,
      changed_since: false,
      external_url: null,
      external_label: null,
      fields: { batch_code: "BC-26101A" },
    };
    render(<SourceDocument view={fmView} text="" />);
    expect(screen.getByTestId("source-onprem-badge")).toHaveTextContent("FileMaker (desktop)");
  });
});
