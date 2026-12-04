import { describe, expect, it } from "vitest";
import { matchesRecordCode, parseRecordCode, recordIndexKeys, suggestionMatchesQuery } from "./record-match";
import { knownAnswerRecords } from "@/components/ask-answer-helpers";
import type { Answer } from "./types";

describe("record-match exact record matching (P0-2)", () => {
  it("normalizes record codes across spaces, dashes, and leading zeros", () => {
    expect(parseRecordCode("PO-00194")).toEqual({ prefix: "po", core: "194", rawNorm: "po00194" });
    expect(parseRecordCode("PO4648")).toEqual({ prefix: "po", core: "4648", rawNorm: "po4648" });
    expect(parseRecordCode("po-4673")).toEqual({ prefix: "po", core: "4673", rawNorm: "po4673" });
    expect(parseRecordCode("5099056")).toEqual({ prefix: "", core: "5099056", rawNorm: "5099056" });
  });

  it("never matches PO4648 to po-4673 even if backend marks match='exact'", () => {
    expect(
      suggestionMatchesQuery(
        { label: "po-4673", type: "PurchaseOrder", object_id: "PurchaseOrder:portal:4673" },
        "PO4648",
        "PurchaseOrder",
      ),
    ).toBe(false);
    expect(
      suggestionMatchesQuery(
        { label: "PO 4648", type: "PurchaseOrder", object_id: "PurchaseOrder:portal:4648" },
        "PO4648",
        "PurchaseOrder",
      ),
    ).toBe(true);
    expect(
      suggestionMatchesQuery(
        { label: "4648", type: "PurchaseOrder", object_id: "PurchaseOrder:bc:4648" },
        "PO4648",
        "PurchaseOrder",
      ),
    ).toBe(true);
    expect(
      suggestionMatchesQuery(
        { label: "SO-4648", type: "SalesOrder", object_id: "SalesOrder:bc:4648" },
        "PO4648",
        "PurchaseOrder",
      ),
    ).toBe(false);
  });

  it("matches leading-zero variants and invoice numbers accurately", () => {
    expect(matchesRecordCode("PO 194", "PO-00194")).toBe(true);
    expect(matchesRecordCode("PO-00194", "PO 194")).toBe(true);
    expect(matchesRecordCode("Invoice 5099056 · ROBE11", "5099056")).toBe(true);
    expect(matchesRecordCode("Invoice 5099057 · ROBE11", "5099056")).toBe(false);
  });

  it("emits cross-prefix keys for so/or and inv/in aliases in recordIndexKeys", () => {
    expect(recordIndexKeys("OR-12345")).toEqual(expect.arrayContaining(["or:12345", "so:12345"]));
    expect(recordIndexKeys("SO-12345")).toEqual(expect.arrayContaining(["so:12345", "or:12345"]));
    expect(recordIndexKeys("IN00000366")).toEqual(expect.arrayContaining(["in:366", "inv:366"]));
    expect(recordIndexKeys("INV-366")).toEqual(expect.arrayContaining(["inv:366", "in:366"]));
  });

  it("extracts snake_case SQL ID columns and carries prior internal ERP records into follow-up turns without leaking email-only POs", () => {
    const turn1 = {
      answer_id: "a1",
      cited: [
        {
          about: "open orders",
          query: "SELECT po_number, so_no, ao_number, batch_no, invoice_no FROM orders",
          columns: ["po_number", "so_no", "ao_number", "batch_no", "invoice_no"],
          rows: [["4673", "12345", "26253", "1042", "5099056"]],
          records: 1,
        },
      ],
      evidence: [],
    } as unknown as Answer;
    const t1Keys = knownAnswerRecords(turn1)!;
    expect(t1Keys.has("po:4673")).toBe(true);
    expect(t1Keys.has("so:12345")).toBe(true);
    expect(t1Keys.has("or:12345")).toBe(true);
    expect(t1Keys.has("ao:26253")).toBe(true);
    expect(t1Keys.has("bc:1042")).toBe(true);
    expect(t1Keys.has("inv:5099056")).toBe(true);
    expect(t1Keys.has("in:5099056")).toBe(true);

    const followUp = {
      answer_id: "a2",
      cited: [],
      evidence: [],
    } as unknown as Answer;
    const priorEvidence = [
      {
        handle: "bc://prod/po/PO4673",
        system: "BC" as const,
        kind: "Purchase order",
        title: "PO 4673",
        opened: true,
      },
      {
        handle: "graph-mail://mbx/m1@v1",
        system: "Email" as const,
        kind: "Email",
        title: "Customer PO-99999 attached",
        opened: true,
      },
    ];
    const followUpKeys = knownAnswerRecords(followUp, priorEvidence, t1Keys)!;
    expect(followUpKeys.has("po:4673")).toBe(true);
    expect(followUpKeys.has("or:12345")).toBe(true);
    // Email-only external PO-99999 must NEVER leak into clickable internal records
    expect(followUpKeys.has("po:99999")).toBe(false);
  });
});
