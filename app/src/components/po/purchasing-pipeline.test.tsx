import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  PurchasingPipeline,
  type PurchasingPipelineResponse,
} from "./purchasing-pipeline";

const pushMock = vi.fn();
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: pushMock }),
}));

const readPathMock = vi.fn();
const prepareEmailDraftMock = vi.fn();
const requestAssistJobMock = vi.fn();
vi.mock("@/lib/api", () => ({
  readPath: (...args: unknown[]) => readPathMock(...args),
  prepareEmailDraft: (...args: unknown[]) => prepareEmailDraftMock(...args),
  requestAssistJob: (...args: unknown[]) => requestAssistJobMock(...args),
}));

const portToAskMock = vi.fn();
vi.mock("@/lib/ask-port", () => ({
  portToAsk: (...args: unknown[]) => portToAskMock(...args),
  askPortHref: (id: string) => `/ask?port=${id}`,
}));

const FIXTURE_RESPONSE: PurchasingPipelineResponse = {
  summary: {
    as_of: "2026-10-29",
    total_evaluated: 6,
    stages: {
      created: 1,
      sent: 1,
      eta_confirmed: 1,
      shipped_bol: 1,
      pod_received: 1,
      receipt_posted: 1,
    },
    exceptions: {
      missing_eta: 1,
      overdue_eta: 2,
      shipped_no_pod: 1,
      pod_missing_erp_receipt: 1,
      receipt_missing_invoice: 1,
    },
  },
  items: [
    {
      po_number: "90455",
      po_handle: "bc://demo/purchaseOrders/90455",
      open_url: "/po/90455",
      supplier: "Ridgeway Labels",
      status: "open",
      stage: "shipped_bol",
      stage_index: 3,
      stage_timestamps: {
        created: "2026-10-14",
        sent: "2026-10-14",
        eta_confirmed: "2026-10-26",
        shipped_bol: "2026-10-21",
        pod_received: null,
        receipt_posted: null,
      },
      order_date: "2026-10-14",
      requested_date: "2026-10-25",
      eta_date: "2026-10-26",
      days_overdue: 3,
      carrier: "FedEx",
      tracking_number: "1Z999AA10123456784",
      bol_number: "BOL-7712",
      pod_status: "missing",
      receipt_status: "pending",
      receipt_numbers: [],
      invoice_numbers: [],
      exceptions: ["overdue_eta", "shipped_no_pod"],
      why: "PO 90455 (Ridgeway Labels) has confirmed ETA 2026-10-26 (3 day(s) overdue) with no POD or ERP receipt.",
      citations: [
        {
          kind: "purchase_order",
          handle: "bc://demo/purchaseOrders/90455",
          label: "PO 90455 (Ridgeway Labels)",
          open_url: "/po/90455",
        },
        {
          kind: "attachment",
          handle: "sp://demo/attachments/BOL-7712.pdf",
          label: "BOL-7712.pdf",
          open_url: "/source?handle=sp%3A%2F%2Fdemo%2Fattachments%2FBOL-7712.pdf",
        },
      ],
      recommended_next_step: "follow_up_supplier_for_eta",
      draft_followup: {
        action_kind: "email_draft",
        recommended_step: "follow_up_supplier_for_eta",
        requires_confirmation: true,
        editable_fields: {
          to: "shipping@ridgeway.example",
          subject: "Overdue ETA Follow-Up - PO 90455",
          body: "Hello Ridgeway Labels Team,\nPlease share signed POD or updated ETA for PO 90455.",
        },
        missing_fields: [],
      },
    },
    {
      po_number: "90460",
      po_handle: "bc://demo/purchaseOrders/90460",
      open_url: "/po/90460",
      supplier: "Cedar Creek Containers",
      status: "open",
      stage: "pod_received",
      stage_index: 4,
      stage_timestamps: {
        created: "2026-10-12",
        sent: "2026-10-12",
        eta_confirmed: "2026-10-23",
        shipped_bol: "2026-10-22",
        pod_received: "2026-10-24",
        receipt_posted: null,
      },
      order_date: "2026-10-12",
      requested_date: "2026-10-22",
      eta_date: "2026-10-23",
      days_overdue: null,
      carrier: "Old Dominion",
      tracking_number: null,
      bol_number: null,
      pod_status: "received",
      receipt_status: "missing",
      receipt_numbers: [],
      invoice_numbers: [],
      exceptions: ["pod_missing_erp_receipt"],
      why: "PO 90460 (Cedar Creek Containers) has POD evidence dated 2026-10-24 with zero ERP receipts posted.",
      citations: [
        {
          kind: "attachment",
          handle: "sp://demo/attachments/POD-90460-signed.pdf",
          label: "POD-90460-signed.pdf",
          open_url: "/source?handle=sp%3A%2F%2Fdemo%2Fattachments%2FPOD-90460-signed.pdf",
        },
      ],
      recommended_next_step: "post_erp_receipt",
      draft_followup: {
        action_kind: "erp_entry_sheet",
        recommended_step: "post_erp_receipt",
        requires_confirmation: true,
        editable_fields: {
          erp_system: "bc",
          operation: "post_purchase_receipt",
          po_number: "90460",
        },
        missing_fields: [],
      },
    },
  ],
  total: 2,
  limit: 50,
  offset: 0,
  has_more: false,
};

describe("PurchasingPipeline", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    readPathMock.mockResolvedValue(FIXTURE_RESPONSE);
    prepareEmailDraftMock.mockResolvedValue({
      card_id: "draft_po_90455",
      kind: "send_email",
      subject: "Overdue ETA Follow-Up - PO 90455",
      body: "Hello Ridgeway Labels Team",
      to: "shipping@ridgeway.example",
      attachment_name: null,
      upload_id: null,
    });
    requestAssistJobMock.mockResolvedValue({
      job_id: "job_po_90455",
      text: "Purchasing agent task",
      status: "queued",
      reason: "",
      message: "",
      progress: "",
      requested_at: "2026-10-29T12:00:00Z",
      summary: "",
      checklist: [],
      found: "",
      not_found: "",
      nothing: "",
      planned: 0,
      unread: [],
      fallbacks: [],
      plan_reads: [],
      unread_reads: [],
      pieces: [],
    });
    portToAskMock.mockReturnValue({ id: "ask_po_test_1" });
  });

  it("renders the 6-stage funnel bar and filters by stage on click", async () => {
    const user = userEvent.setup();
    render(<PurchasingPipeline />);

    await waitFor(() => {
      expect(screen.getByTestId("stage-count-shipped_bol")).toHaveTextContent("1");
    });

    for (const stage of [
      "created",
      "sent",
      "eta_confirmed",
      "shipped_bol",
      "pod_received",
      "receipt_posted",
    ]) {
      expect(screen.getByTestId(`stage-btn-${stage}`)).toBeInTheDocument();
    }

    await user.click(screen.getByTestId("stage-btn-shipped_bol"));
    await waitFor(() => {
      expect(readPathMock).toHaveBeenCalledWith(
        expect.stringContaining("stage=shipped_bol"),
        expect.any(AbortSignal),
      );
    });
    expect(screen.getByTestId("stage-btn-shipped_bol")).toHaveAttribute("aria-pressed", "true");
  });

  it("renders all 5 exception pills and applies exception filtering", async () => {
    const user = userEvent.setup();
    render(<PurchasingPipeline />);

    await waitFor(() => {
      expect(screen.getByTestId("po-row-90455")).toBeInTheDocument();
    });

    for (const exc of [
      "missing_eta",
      "overdue_eta",
      "shipped_no_pod",
      "pod_missing_erp_receipt",
      "receipt_missing_invoice",
    ]) {
      expect(screen.getByTestId(`exception-pill-${exc}`)).toBeInTheDocument();
    }

    await user.click(screen.getByTestId("exception-pill-overdue_eta"));
    await waitFor(() => {
      expect(readPathMock).toHaveBeenCalledWith(
        expect.stringContaining("exception=overdue_eta"),
        expect.any(AbortSignal),
      );
    });
  });

  it("renders why-flagged rationale, Chain of Custody links, editable draft, and Refine in Ask port", async () => {
    const user = userEvent.setup();
    render(<PurchasingPipeline />);

    await waitFor(() => {
      expect(screen.getByTestId("po-why-90455")).toHaveTextContent(
        "PO 90455 (Ridgeway Labels) has confirmed ETA 2026-10-26",
      );
    });

    const citations = screen.getByTestId("po-citations-90455");
    const bolLink = citations.querySelector('a[href*="/source?handle="]');
    expect(bolLink).not.toBeNull();
    expect(bolLink).toHaveTextContent("BOL-7712.pdf");

    // Open inline editable draft
    await user.click(screen.getByTestId("po-draft-btn-90455"));
    const draftPanel = screen.getByTestId("po-draft-panel-90455");
    expect(draftPanel).toHaveTextContent("Draft only - requires confirmation");
    expect(draftPanel.querySelector('input[value="shipping@ridgeway.example"]')).not.toBeNull();

    // Refine in Ask ports context and navigates to /ask?port=...
    await user.click(screen.getByTestId("po-refine-ask-90455"));
    expect(portToAskMock).toHaveBeenCalledWith(
      expect.objectContaining({
        kind: "followup",
        title: "PO 90455 (Ridgeway Labels)",
        backHref: "/assist",
      }),
    );
    expect(pushMock).toHaveBeenCalledWith("/ask?port=ask_po_test_1");
  });

  it("renders the 6-stage progress stepper and wires Save Draft, Lease Agent, Copy, and Refresh", async () => {
    const user = userEvent.setup();
    const writeTextMock = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: writeTextMock },
      configurable: true,
    });

    render(<PurchasingPipeline />);

    await waitFor(() => {
      expect(screen.getByTestId("po-row-90455")).toBeInTheDocument();
    });

    // Expand PO 90455 draft drawer
    await user.click(screen.getByTestId("po-draft-btn-90455"));

    // Verify 6-stage progress stepper with timestamps and missing POD gap
    const stepper = screen.getByTestId("po-stage-stepper-90455");
    expect(stepper).toHaveTextContent("1. Created");
    expect(stepper).toHaveTextContent("2. Sent");
    expect(stepper).toHaveTextContent("3. ETA");
    expect(stepper).toHaveTextContent("4. BOL");
    expect(stepper).toHaveTextContent("5. POD");
    expect(stepper).toHaveTextContent("6. Receipt");
    expect(screen.getByTestId("po-step-90455-pod_received")).toHaveTextContent("Missing");
    expect(screen.getByTestId("po-step-90455-eta_confirmed")).toHaveTextContent("(overdue)");

    // 1. Copy Follow-Up copies To + Subject + Body to clipboard
    await user.click(screen.getByTestId("po-copy-followup-90455"));
    await waitFor(() => {
      expect(writeTextMock).toHaveBeenCalledWith(
        expect.stringContaining("Subject: Overdue ETA Follow-Up - PO 90455"),
      );
    });
    expect(screen.getByTestId("po-copy-followup-90455")).toHaveTextContent("Copied");

    // 2. Save as Assist Email Draft calls prepareEmailDraft (draft-only, never sends) and links to /assist
    await user.click(screen.getByTestId("po-save-draft-90455"));
    await waitFor(() => {
      expect(prepareEmailDraftMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: "Overdue ETA Follow-Up - PO 90455",
          to: "shipping@ridgeway.example",
          attach_file: false,
        }),
      );
    });
    const savedBadge = screen.getByTestId("po-draft-saved-90455");
    expect(savedBadge).toHaveTextContent("not sent");
    expect(savedBadge.querySelector('a[href="/assist"]')).not.toBeNull();

    // 3. Lease to Purchasing Agent calls requestAssistJob and shows live job ID + /assist?tab=working link
    await user.click(screen.getByTestId("po-lease-agent-90455"));
    await waitFor(() => {
      expect(requestAssistJobMock).toHaveBeenCalledWith(
        expect.stringContaining("PO 90455 (Ridgeway Labels"),
      );
    });
    const leasedBadge = screen.getByTestId("po-leased-job-90455");
    expect(leasedBadge).toHaveTextContent("job_po_90455");
    expect(leasedBadge.querySelector('a[href="/assist?tab=working"]')).not.toBeNull();

    // 4. Refresh button bypasses TTL cache via refresh=1
    await user.click(screen.getByRole("button", { name: "Refresh purchasing pipeline" }));
    await waitFor(() => {
      expect(readPathMock).toHaveBeenCalledWith(
        expect.stringContaining("refresh=1"),
        expect.any(AbortSignal),
      );
    });
  });
});
