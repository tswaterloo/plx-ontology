import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AssistJob } from "@/lib/api";
import type { MalleableDraftModel } from "./malleable-draft-editor";

const mocks = vi.hoisted(() => ({
  exportXlsx: vi.fn(),
  requestAssistJob: vi.fn(),
  prepareEmailDraft: vi.fn(),
}));

vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  exportXlsx: (...a: unknown[]) => mocks.exportXlsx(...a),
  requestAssistJob: (...a: unknown[]) => mocks.requestAssistJob(...a),
  prepareEmailDraft: (...a: unknown[]) => mocks.prepareEmailDraft(...a),
}));

vi.mock("@/components/card-actions", () => ({
  ActionDialog: ({
    card,
    offer,
    onClose,
    onDone,
  }: {
    card: { id: string; subject: { label: string } };
    offer: { kind: string; label: string };
    onClose: () => void;
    onDone: (r: { status: string }) => void;
  }) => (
    <div data-testid="mock-action-dialog" data-card-id={card.id} data-offer-kind={offer.kind}>
      <span>{card.subject.label}</span>
      <button type="button" onClick={() => onDone({ status: "dry_run" })}>
        Confirm dry run
      </button>
      <button type="button" onClick={onClose}>
        Close dialog
      </button>
    </div>
  ),
}));

import {
  QuoteScenarioStudio,
  buildAssistQuoteHandoffPrompt,
  buildCustomerQuoteEmailRequest,
  buildQuoteWorkbookRequest,
  computeScenarioMetrics,
  scenarioToDraftModel,
  type QuoteScenario,
} from "./quote-scenario-studio";

function makeScenario(overrides: Partial<QuoteScenario> = {}): QuoteScenario {
  return {
    id: "sc-1",
    name: "Option A",
    skuItem: "SKU-250-WASH",
    packagingNote: "250ml PET bottle, 12/case",
    rawMaterialCostCad: 2.0,
    packagingCostCad: 1.5,
    quantity: 1000,
    sellPrice: 5.0,
    priceCurrency: "USD",
    ...overrides,
  };
}

describe("QuoteScenarioStudio", () => {
  beforeEach(() => {
    mocks.exportXlsx.mockResolvedValue(new Blob(["xlsx-bytes"]));
    mocks.requestAssistJob.mockResolvedValue({
      job_id: "job-quote-99",
      text: "Prepare quote",
      status: "running",
      reason: "",
      message: "",
      progress: "",
      requested_at: "2026-12-01T12:00:00Z",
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
    } as AssistJob);
    mocks.prepareEmailDraft.mockResolvedValue({
      card_id: "card-email-42",
      kind: "send_email",
      subject: "Quote for Acme - SKU-250-WASH",
      body: "Summary of selected option.",
      to: "buyer@customer.example",
      attachment_name: null,
      upload_id: null,
    });
    if (typeof URL.createObjectURL !== "function") {
      Object.defineProperty(URL, "createObjectURL", { writable: true, value: vi.fn(() => "blob:quote") });
    } else {
      vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:quote");
    }
    if (typeof URL.revokeObjectURL !== "function") {
      Object.defineProperty(URL, "revokeObjectURL", { writable: true, value: vi.fn() });
    } else {
      vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
    }
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("computes Unit Cost (CAD), Landed Margin %, Dual USD + CAD Revenue & Profit, Delta vs Option A, and Margin Verdict", () => {
    const optA = makeScenario({
      id: "a",
      rawMaterialCostCad: 2.0,
      packagingCostCad: 1.5, // unitCostCad = 3.50
      quantity: 1000,
      sellPrice: 5.0, // at FX 1.40 -> unitPriceCad = 7.00 -> rev CAD 7,000, cost CAD 3,500 -> profit 3,500 -> 50.0%
      priceCurrency: "USD",
    });
    const mA = computeScenarioMetrics(optA, 1.4);
    expect(mA.unitCostCad).toBeCloseTo(3.5, 2);
    expect(mA.totalRevenueUsd).toBeCloseTo(5000, 2);
    expect(mA.totalRevenueCad).toBeCloseTo(7000, 2);
    expect(mA.grossProfitCad).toBeCloseTo(3500, 2);
    expect(mA.grossProfitUsd).toBeCloseTo(2500, 2);
    expect(mA.landedMarginPct).toBeCloseTo(50, 2);
    expect(mA.status).toBe("makes_money");
    expect(mA.statusLabel).toBe("Makes Money");

    // Option B swaps to pricier glass jar -> thin margin (<20%)
    const optB = makeScenario({
      id: "b",
      rawMaterialCostCad: 2.0,
      packagingCostCad: 4.0, // unitCostCad = 6.00 -> rev CAD 7,000, cost CAD 6,000 -> profit 1,000 -> 14.3%
      quantity: 1000,
      sellPrice: 5.0,
      priceCurrency: "USD",
    });
    const mB = computeScenarioMetrics(optB, 1.4, mA);
    expect(mB.unitCostCad).toBeCloseTo(6.0, 2);
    expect(mB.landedMarginPct).toBeCloseTo(14.2857, 2);
    expect(mB.status).toBe("thin_margin");
    expect(mB.statusLabel).toBe("Thin Margin (<20%)");
    expect(mB.deltaProfitCad).toBeCloseTo(-2500, 2);
    expect(mB.deltaMarginPts).toBeCloseTo(-35.7143, 2);

    // Option C costs more than sell price -> negative margin
    const optC = makeScenario({
      id: "c",
      rawMaterialCostCad: 4.0,
      packagingCostCad: 4.0, // unitCostCad = 8.00 vs 7.00 CAD sell -> -14.3%
      quantity: 1000,
      sellPrice: 5.0,
      priceCurrency: "USD",
    });
    const mC = computeScenarioMetrics(optC, 1.4, mA);
    expect(mC.status).toBe("negative_margin");
    expect(mC.statusLabel).toBe("Negative Margin");
    expect(mC.grossProfitCad).toBeCloseTo(-1000, 2);
  });

  it("serializes workbook, Assist handoff prompt (plx.template + bc sales_quote_create), email draft, and draft promotion cleanly", () => {
    const optA = makeScenario();
    const mA = computeScenarioMetrics(optA, 1.38);

    const wb = buildQuoteWorkbookRequest([optA], [mA], 1.38, "Bank of Canada", "2026-12-01", "Northwind Retail");
    expect(wb.title).toContain("Northwind Retail");
    expect(wb.tables?.[0].columns).toEqual(
      expect.arrayContaining([
        "Scenario",
        "SKU / Item",
        "Packaging",
        "Qty",
        "Unit Cost (CAD)",
        "Sell Price",
        "FX Rate (CAD/USD)",
        "Extended USD",
        "Extended CAD",
        "Gross Margin %",
      ]),
    );
    expect(wb.tables?.[0].rows).toHaveLength(1);

    const prompt = buildAssistQuoteHandoffPrompt(optA, mA, 1.38, "Bank of Canada", "2026-12-01", "Northwind Retail");
    expect(prompt).toContain("plx.template");
    expect(prompt).toContain("bc sales_quote_create");
    expect(prompt).toContain("2-step approval only");
    expect(prompt).toContain("do not auto-post");

    const emailReq = buildCustomerQuoteEmailRequest(
      optA,
      mA,
      1.38,
      "Bank of Canada",
      "2026-12-01",
      "Northwind Retail",
      "buyer@northwind.example",
    );
    expect(emailReq.to).toBe("buyer@northwind.example");
    expect(emailReq.title).toContain("Northwind Retail");
    expect(emailReq.summary).toContain("250ml PET bottle, 12/case");

    const draft = scenarioToDraftModel(optA, 1.38, "Bank of Canada", "2026-12-01");
    expect(draft.operation).toBe("sales_quote_create");
    expect(draft.fxRate).toBe(1.38);
    expect(draft.lines[0].unitCostCad).toBeCloseTo(3.5, 2);
    expect(draft.lines[0].packagingNote).toBe("250ml PET bottle, 12/case");
  });

  it("supports live side-by-side editing, Add Option C, verdict flips, Promote to Draft, Export .xlsx, BC Assist handoff, and Customer Email preview", async () => {
    const onPromoteToDraft = vi.fn();
    const onJobCreated = vi.fn();
    const baseDraft: MalleableDraftModel = {
      operation: "sales_quote_create",
      operationLabel: "Preliminary Sales Quote",
      lineKey: "salesQuoteLines",
      currency: "USD",
      fxRate: 1.4,
      fxSource: "Bank of Canada daily noon rate",
      fxDate: "2026-12-01",
      lines: [
        {
          id: "line-1",
          item: "SKU-500 - Oatmeal Lotion",
          packagingNote: "500ml HDPE pump",
          quantity: 1000,
          unitCostCad: 4.0,
          unitPrice: 5.0,
          priceCurrency: "USD",
        },
      ],
    };

    render(
      <QuoteScenarioStudio
        initialDraft={baseDraft}
        onPromoteToDraft={onPromoteToDraft}
        onJobCreated={onJobCreated}
      />,
    );

    // Starts with Option A and Option B
    expect(screen.getByTestId("scenario-card-0")).toBeInTheDocument();
    expect(screen.getByTestId("scenario-card-1")).toBeInTheDocument();
    expect(screen.getByTestId("scenario-verdict-0")).toHaveTextContent("Makes Money");
    expect(screen.getByTestId("scenario-delta-0")).toHaveTextContent("Baseline");

    // Add Option C
    fireEvent.click(screen.getByTestId("studio-add-option"));
    expect(screen.getByTestId("scenario-card-2")).toBeInTheDocument();

    // Raise Option B packaging cost sharply so margin flips to Negative Margin
    fireEvent.change(screen.getByTestId("scenario-pack-cost-1"), { target: { value: "6.50" } });
    expect(screen.getByTestId("scenario-verdict-1")).toHaveTextContent("Negative Margin");

    // Lower Option B packaging cost to beat Option A and check positive Delta
    fireEvent.change(screen.getByTestId("scenario-pack-cost-1"), { target: { value: "0.40" } });
    fireEvent.change(screen.getByTestId("scenario-packaging-1"), { target: { value: "500ml refill pouch, 24/case" } });
    expect(screen.getByTestId("scenario-verdict-1")).toHaveTextContent("Makes Money");
    expect(screen.getByTestId("scenario-delta-1")).toHaveTextContent("+CA$");

    // 1-click Promote Option B to Draft
    fireEvent.click(screen.getByTestId("scenario-promote-1"));
    expect(onPromoteToDraft).toHaveBeenCalledTimes(1);
    const promotedModel = onPromoteToDraft.mock.calls[0][0] as MalleableDraftModel;
    expect(promotedModel.lines[0].packagingNote).toBe("500ml refill pouch, 24/case");
    expect(promotedModel.lines[0].unitCostCad).toBeCloseTo(3.0, 2);
    expect(promotedModel.fxRate).toBe(1.4);

    // 1-click Export Quote Workbook (.xlsx)
    fireEvent.click(screen.getByTestId("quote-export-xlsx"));
    await waitFor(() => expect(mocks.exportXlsx).toHaveBeenCalledTimes(1));
    expect(mocks.exportXlsx.mock.calls[0][0].tables[0].rows).toHaveLength(3);
    expect(await screen.findByTestId("studio-status-message")).toHaveTextContent("Downloaded formatted quote workbook");

    // 1-click Prepare BC Quote & Petra Template in Assist (strictly 2-step confirmation)
    fireEvent.change(screen.getByTestId("studio-customer-ref"), { target: { value: "Aurora Goods" } });
    fireEvent.click(screen.getByTestId("quote-prepare-bc-assist"));
    await waitFor(() => expect(mocks.requestAssistJob).toHaveBeenCalledTimes(1));
    const assistPrompt = mocks.requestAssistJob.mock.calls[0][0] as string;
    expect(assistPrompt).toContain("plx.template");
    expect(assistPrompt).toContain("bc sales_quote_create");
    expect(assistPrompt).toContain("500ml refill pouch, 24/case");
    expect(assistPrompt).toContain("Aurora Goods");
    expect(onJobCreated).toHaveBeenCalledTimes(1);

    // 1-click Draft Customer Quote Email (opens confirm-before-send ActionDialog, never auto-sent)
    fireEvent.change(screen.getByTestId("studio-customer-email"), { target: { value: "buyer@aurora.example" } });
    fireEvent.click(screen.getByTestId("quote-draft-email"));
    await waitFor(() => expect(mocks.prepareEmailDraft).toHaveBeenCalledTimes(1));
    expect(mocks.prepareEmailDraft.mock.calls[0][0]).toMatchObject({
      to: "buyer@aurora.example",
      title: expect.stringContaining("Aurora Goods"),
    });
    const dialog = await screen.findByTestId("mock-action-dialog");
    expect(dialog).toHaveAttribute("data-card-id", "card-email-42");
    expect(dialog).toHaveAttribute("data-offer-kind", "send_email");
  });
});
