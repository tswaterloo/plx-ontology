import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AssistPiece, PreparedItem } from "@/lib/api";
import {
  MalleableDraftEditor,
  computeMalleableDraftTotals,
  extractStructuredDraftFromItem,
  extractStructuredDraftFromPiece,
  serializeMalleableDraftToChange,
  type MalleableDraftModel,
} from "./malleable-draft-editor";

function makeModel(overrides: Partial<MalleableDraftModel> = {}): MalleableDraftModel {
  return {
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
        item: "SKU-100 — Cleansing Balm",
        packagingNote: "250ml matte jar, 12/case",
        quantity: 100,
        unitCostCad: 7.0,
        unitPrice: 10.0,
        priceCurrency: "USD",
      },
    ],
    ...overrides,
  };
}

describe("MalleableDraftEditor", () => {
  afterEach(() => {
    cleanup();
  });

  it("computes Dual USD + CAD extended totals and gross margin % accurately", () => {
    const model = makeModel();
    const totals = computeMalleableDraftTotals(model);
    // 100 * US$10.00 = US$1,000.00; at FX 1.40 => CA$1,400.00; cost = 100 * CA$7.00 = CA$700.00 => 50.0% margin
    expect(totals.totalUsd).toBeCloseTo(1000, 2);
    expect(totals.totalCad).toBeCloseTo(1400, 2);
    expect(totals.totalCostCad).toBeCloseTo(700, 2);
    expect(totals.grossMarginPct).toBeCloseTo(50, 2);
    expect(totals.isNegativeMargin).toBe(false);
    expect(totals.isThinMargin).toBe(false);
    expect(totals.fxUnattributed).toBe(false);
  });

  it("flags negative margin, thin margin (<20%), and unattributed FX warnings live", () => {
    const onChange = vi.fn();
    const { rerender } = render(
      <MalleableDraftEditor
        model={makeModel({
          fxSource: "",
          fxDate: "",
          lines: [
            {
              id: "line-1",
              item: "SKU-200 — Body Wash",
              packagingNote: "500ml pump bottle",
              quantity: 50,
              unitCostCad: 12.0,
              unitPrice: 10.0, // CA$14.00 at 1.40 FX -> margin (14-12)/14 = 14.3% (<20%)
              priceCurrency: "USD",
            },
          ],
        })}
        onChange={onChange}
      />,
    );

    expect(screen.getByTestId("malleable-warning-thin-margin")).toHaveTextContent("Thin margin (<20%)");
    expect(screen.getByTestId("malleable-warning-fx-unattributed")).toHaveTextContent("FX source unattributed");
    expect(screen.queryByTestId("malleable-warning-negative-margin")).toBeNull();
    expect(screen.getByTestId("malleable-total-usd")).toHaveTextContent("US$500.00");
    expect(screen.getByTestId("malleable-total-cad")).toHaveTextContent("CA$700.00");
    expect(screen.getByTestId("malleable-gross-margin")).toHaveTextContent("14.3%");

    // Drop unit price below cost -> negative margin badge
    rerender(
      <MalleableDraftEditor
        model={makeModel({
          lines: [
            {
              id: "line-1",
              item: "SKU-200 — Body Wash",
              packagingNote: "500ml pump bottle",
              quantity: 50,
              unitCostCad: 15.0,
              unitPrice: 10.0, // CA$14.00 vs CA$15.00 cost => -7.1%
              priceCurrency: "USD",
            },
          ],
        })}
        onChange={onChange}
      />,
    );

    expect(screen.getByTestId("malleable-warning-negative-margin")).toHaveTextContent("Negative margin");
    expect(screen.queryByTestId("malleable-warning-fx-unattributed")).toBeNull();
  });

  it("emits updated model and serialized BC payload when editing cells, adding lines, or changing FX", () => {
    const onChange = vi.fn();
    render(<MalleableDraftEditor model={makeModel()} onChange={onChange} />);

    fireEvent.change(screen.getByTestId("malleable-packaging-0"), {
      target: { value: "300ml amber glass jar" },
    });
    expect(onChange).toHaveBeenCalledTimes(1);
    const [nextModel, serialized] = onChange.mock.calls[0] as [MalleableDraftModel, Record<string, unknown>];
    expect(nextModel.lines[0].packagingNote).toBe("300ml amber glass jar");
    expect(serialized.currencyCode).toBe("USD");
    expect(serialized.fx_rate).toBe(1.4);
    expect(serialized.fx_source).toBe("Bank of Canada daily noon rate");
    expect(serialized.fx_date).toBe("2026-12-01");
    const quoteLines = serialized.salesQuoteLines as Array<Record<string, unknown>>;
    expect(quoteLines[0].packaging_note).toBe("300ml amber glass jar");
    expect(quoteLines[0].unitPrice).toBe(10);

    fireEvent.change(screen.getByTestId("malleable-qty-0"), { target: { value: "250" } });
    fireEvent.change(screen.getByTestId("malleable-fx-rate"), { target: { value: "1.42" } });
    fireEvent.click(screen.getByTestId("malleable-add-line"));

    const [afterAdd] = onChange.mock.calls[onChange.mock.calls.length - 1] as [MalleableDraftModel, Record<string, unknown>];
    expect(afterAdd.lines).toHaveLength(2);
  });

  it("extracts structured models from sales_quote_create, purchase_order_create, and PreparedItem payloads", () => {
    const poPiece = {
      n: 1,
      title: "Create PO for Bulk Surfactant",
      instruction: "",
      status: "prepared",
      why: "",
      message: "",
      summary: "",
      reply: "",
      ask: null,
      proposals: [
        {
          tool: "plx.prepare_write",
          arguments: {
            system: "bc",
            operation: "purchase_order_create",
            change: {
              vendorNumber: "V-100",
              currencyCode: "CAD",
              fx_rate: 1.39,
              fx_source: "Bank of Canada",
              fx_date: "2026-12-01",
              purchaseOrderLines: [
                {
                  lineObjectNumber: "RM-440",
                  description: "Plant Surfactant 200kg drum",
                  quantity: 10,
                  directUnitCost: 420,
                },
              ],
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
      planned_records: [],
      decision: "",
      edited_text: "",
      prepared_ids: {},
    } as AssistPiece;

    const extracted = extractStructuredDraftFromPiece(poPiece);
    expect(extracted).not.toBeNull();
    expect(extracted?.proposalIndex).toBe(0);
    expect(extracted?.model.operation).toBe("purchase_order_create");
    expect(extracted?.model.lineKey).toBe("purchaseOrderLines");
    expect(extracted?.model.lines[0].unitCostCad).toBe(420);
    const back = serializeMalleableDraftToChange(extracted!.model);
    expect(Array.isArray(back.purchaseOrderLines)).toBe(true);
    expect((back.purchaseOrderLines as Array<Record<string, unknown>>)[0].directUnitCost).toBe(420);

    const itemWithSalesOrder = {
      item_id: "item-so-1",
      sender: "buyer@customer.example",
      channel: "mail",
      subject: "SO Draft",
      summary: "",
      message: "",
      kind: "todo",
      to: [],
      cc: [],
      body: "",
      edited: false,
      ask: "",
      facts: [],
      created_at: "2026-12-01T09:00:00Z",
      prepared_writes: [
        {
          system: "bc",
          operation: "sales_order_create",
          change: {
            currencyCode: "USD",
            salesOrderLines: [{ item: "FG-901", quantity: 20, unitPrice: 15, unit_cost_cad: 11 }],
          },
        },
      ],
    } as unknown as PreparedItem;

    const fromItem = extractStructuredDraftFromItem(itemWithSalesOrder);
    expect(fromItem?.operation).toBe("sales_order_create");
    expect(fromItem?.lines[0].quantity).toBe(20);
  });

  it("opens Quote Scenario Studio from Compare Options and promotes winning scenario into the draft", () => {
    const onChange = vi.fn();
    render(<MalleableDraftEditor model={makeModel()} onChange={onChange} />);

    expect(screen.queryByTestId("quote-scenario-studio")).toBeNull();
    fireEvent.click(screen.getByTestId("malleable-compare-options"));
    expect(screen.getByTestId("quote-scenario-studio")).toBeInTheDocument();

    fireEvent.change(screen.getByTestId("scenario-packaging-1"), {
      target: { value: "250ml PCR tube, 24/case" },
    });
    fireEvent.change(screen.getByTestId("scenario-pack-cost-1"), { target: { value: "1.20" } });
    fireEvent.click(screen.getByTestId("scenario-promote-1"));

    expect(onChange).toHaveBeenCalledTimes(1);
    const [nextModel, serialized] = onChange.mock.calls[0] as [MalleableDraftModel, Record<string, unknown>];
    expect(nextModel.lines[0].packagingNote).toBe("250ml PCR tube, 24/case");
    expect(serialized.currencyCode).toBe("USD");
    expect(screen.queryByTestId("quote-scenario-studio")).toBeNull();
  });
});
