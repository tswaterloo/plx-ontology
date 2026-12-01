import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { Answer, EvidenceItem, SourceView as SourceViewType } from "@/lib/types";
import { EvidenceList } from "./evidence-list";
import { AskDisplaySwitcher } from "./ask-display-switcher";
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
  it("renders exact original items with 1-click external links and system filters", () => {
    render(<EvidenceList items={SAMPLE_EVIDENCE} />);

    expect(screen.getAllByTestId("evidence-item")).toHaveLength(3);
    const links = screen.getAllByTestId("evidence-open-external");
    expect(links).toHaveLength(3);
    expect(links[0]).toHaveTextContent("Open in Outlook");
    expect(links[0]).toHaveAttribute("href", "https://outlook.office365.com/owa/?ItemID=MSG1");
    expect(links[1]).toHaveTextContent("Open in SharePoint");
    expect(links[2]).toHaveTextContent("Open in Business Central");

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
    expect(screen.getByText("Open in SharePoint")).toBeInTheDocument();
    expect(screen.getByText("Open in Outlook")).toBeInTheDocument();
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
});
