import { act, fireEvent, render, renderHook, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Answer, EvidenceItem, SourceView as SourceViewType } from "@/lib/types";

const shellMocks = vi.hoisted(() => ({
  openRecord: vi.fn(),
  search: vi.fn(),
  tell: vi.fn(),
}));

vi.mock("@/app/(w)/shell", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/app/(w)/shell")>();
  return {
    ...actual,
    useW: () => shellMocks,
  };
});

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  usePathname: () => "/ask",
  useSearchParams: () => new URLSearchParams(),
}));

import { artifactsFromAnswer } from "./ask-answer-helpers";
import { EvidenceList, resolveInternalRecordTarget } from "./evidence-list";
import { SourceDocument } from "./source-view";
import { exactRecordHref } from "./source-view-helpers";
import { RichText } from "./rich-text";
import { normalizeRecordKindToType } from "@/app/(w)/shell";
import { kindFrom, objectIdFromHandle } from "./biz-page";
import { NotFoundBody } from "./not-found-body";
import { MissingActions } from "./object-view";
import { FileViewer, safeFileUrl } from "./files";
import WorkspaceRouteError from "@/app/(w)/error";
import { MAX_INACTIVE_THREADS, resetThreadStoreForTests, useThread } from "@/lib/thread";
import { parseMarkdown } from "@/lib/markdown";

describe("Wave 21C frontend P0/P1 & Pass-E verification", () => {
  beforeEach(() => {
    shellMocks.openRecord.mockReset();
    shellMocks.search.mockReset();
    shellMocks.tell.mockReset();
    resetThreadStoreForTests();
  });

  it("opens internal records in-place via RecordSheet in EvidenceList while keeping secondary page link", () => {
    const items: EvidenceItem[] = [
      {
        handle: "PurchaseOrder:bc.purchase_orders:{\"id\":\"po-1\"}",
        system: "BC",
        kind: "Purchase order",
        title: "PO100414 · Actera",
        who: "Actera",
        when: "2026-11-12",
        excerpt: null,
        opened: true,
        open_url: "/object/PurchaseOrder/PurchaseOrder%3Abc.purchase_orders%3A%7B%22id%22%3A%22po-1%22%7D",
        external_url: null,
        external_label: null,
      },
    ];
    render(<EvidenceList items={items} />);

    fireEvent.click(screen.getByTestId("evidence-open-record-sheet"));
    expect(shellMocks.openRecord).toHaveBeenCalledWith(
      "PurchaseOrder:bc.purchase_orders:{\"id\":\"po-1\"}",
      "/object/PurchaseOrder/PurchaseOrder%3Abc.purchase_orders%3A%7B%22id%22%3A%22po-1%22%7D",
    );
    expect(screen.getByTestId("evidence-open-page")).toHaveAttribute(
      "href",
      "/object/PurchaseOrder/PurchaseOrder%3Abc.purchase_orders%3A%7B%22id%22%3A%22po-1%22%7D",
    );
  });

  it("respects link honesty in SourceDocument when opens_copy is true or external_url is null on Teams", () => {
    const teamsCopy: SourceViewType = {
      handle: "teams://chan-1/msg-9@v1",
      system: "Teams",
      label: "Teams message",
      kind: "text",
      title: "Ops escalation",
      text: "Check batch BC-10421",
      text_offset: 0,
      changed_since: false,
      opens_copy: true,
      external_url: null,
      fields: {
        web_url: "https://teams.microsoft.com/l/message/private-restricted",
      },
    };
    render(<SourceDocument view={teamsCopy} text={teamsCopy.text ?? ""} />);
    expect(screen.queryByTestId("source-open-external")).toBeNull();
  });

  it("exactRecordHref prefers canonical object_id/record_type and disambiguates ERP PO handles", () => {
    expect(
      exactRecordHref("sage://AROBL/CUST01|IN00000366", {
        docRef: "IN00000366",
        poRef: null,
        kindLabel: "Invoice",
        object_id: "SalesInvoice:sage.arobl:IN00000366",
        record_type: "SalesInvoice",
      }),
    ).toBe("/object/SalesInvoice/SalesInvoice%3Asage.arobl%3AIN00000366");

    expect(exactRecordHref("PurchaseOrder:bc.purchase_orders:{\"id\":\"1\"}")).toBe(
      "/object/PurchaseOrder/PurchaseOrder%3Abc.purchase_orders%3A%7B%22id%22%3A%221%22%7D",
    );

    expect(
      exactRecordHref("bc://prod/co-1/purchaseOrders/uuid-1", {
        docRef: "PO100432",
        poRef: "PO100432",
        kindLabel: "PO",
      }),
    ).toBe("/po/PO100432?handle=bc%3A%2F%2Fprod%2Fco-1%2FpurchaseOrders%2Fuuid-1");
  });

  it("unifies table precedence in artifactsFromAnswer to match AskDisplaySwitcher (markdown first, skips lookup metadata)", () => {
    const answer = {
      answer_id: "ans-p1",
      conversation_id: "conv-p1",
      question: "Show late Croda POs",
      direct_answer: "Summary.\n\n| PO | Status |\n|---|---|\n| PO100109 | Open |\n| PO100585 | Open |",
      cited: [
        {
          about: "names",
          columns: ["kind", "status", "kind_total"],
          rows: [["PurchaseOrder", "open", "109"]],
          records: 1,
          query: "",
        },
      ],
    } as unknown as Answer;
    const arts = artifactsFromAnswer(answer, undefined, answer.question, "t1");
    expect(arts).toHaveLength(1);
    expect(arts[0].kind).toBe("table");
    expect(arts[0].table?.head).toEqual(["PO", "Status"]);
    expect(arts[0].table?.rows).toHaveLength(2);
  });

  it("expands inline record tokens in RichText (4-digit PO/SO, AO, BC batches) and normalizes shell KIND_TO_TYPE", () => {
    const received: Array<{ q?: string; kind?: string }> = [];
    const listener = (e: Event) => {
      received.push((e as CustomEvent).detail);
    };
    window.addEventListener("workbench:open-record", listener);

    const text = "Check PO4837, PO100414, SO12345, AO-26253A, and BC-1234A (but not po 1234 or year 2026).";
    render(<RichText blocks={parseMarkdown(text)} linkRecords />);

    for (const token of ["PO4837", "PO100414", "SO12345", "AO-26253A", "BC-1234A"]) {
      const btn = screen.getByRole("button", { name: token });
      fireEvent.click(btn);
    }
    window.removeEventListener("workbench:open-record", listener);

    expect(received).toEqual([
      { q: "PO4837", kind: "Purchase order" },
      { q: "PO100414", kind: "Purchase order" },
      { q: "SO12345", kind: "Sales order" },
      { q: "AO-26253A", kind: "Assembly order" },
      { q: "BC-1234A", kind: "Batch" },
    ]);

    expect(normalizeRecordKindToType("PO number")).toBe("PurchaseOrder");
    expect(normalizeRecordKindToType("PO #")).toBe("PurchaseOrder");
    expect(normalizeRecordKindToType("Order number", "SO12345")).toBe("SalesOrder");
    expect(normalizeRecordKindToType("Order number", "PO4837")).toBe("PurchaseOrder");
    expect(normalizeRecordKindToType("Invoice number")).toBe("SalesInvoice");
    expect(normalizeRecordKindToType("Supplier invoice")).toBe("SupplierInvoice");
    expect(normalizeRecordKindToType("Batch code")).toBe("Batch");
    expect(normalizeRecordKindToType("Customer")).toBe("Customer");
    expect(normalizeRecordKindToType("Supplier")).toBe("Supplier");
  });

  it("supports supplier_invoice in order/page allowed kinds and BC handle resolution", () => {
    expect(kindFrom("supplier_invoice", ["purchase_order", "sales_order", "supplier_invoice"])).toBe(
      "supplier_invoice",
    );
    expect(
      objectIdFromHandle("supplier_invoice", "bc://prod/co-1/purchaseInvoices/inv-uuid-42"),
    ).toBe('SupplierInvoice:bc.purchase_invoices:{"id":"inv-uuid-42"}');
  });

  it("wires NotFoundBody and MissingActions Search buttons to useW().search()", async () => {
    const user = userEvent.setup();
    render(
      <div>
        <NotFoundBody />
        <MissingActions />
      </div>,
    );
    await user.click(screen.getByRole("button", { name: "Search" }));
    await user.click(screen.getByRole("button", { name: "Search for it" }));
    expect(shellMocks.search).toHaveBeenCalledTimes(2);
  });

  it("blocks javascript: and malformed blob: URLs via safeHref/safeFileUrl in FileViewer", () => {
    render(
      <FileViewer
        handle="sharepoint://drv/item"
        name="Spec.pdf"
        original="text_only"
        parentHref="javascript:alert(1)"
      />,
    );
    expect(screen.queryByTestId("file-parent-link")).toBeNull();
    expect(safeFileUrl("blob:https://workbench.example/abc-123")).toBe("blob:https://workbench.example/abc-123");
    expect(safeFileUrl("blob:http://localhost:3000/abc-123")).toBe("blob:http://localhost:3000/abc-123");
    expect(safeFileUrl("blob:null/abc-123")).toBe("blob:null/abc-123");
    expect(safeFileUrl("blob:javascript:alert(1)")).toBeNull();
    expect(safeFileUrl("javascript:alert(1)")).toBeNull();
  });

  it("resolveInternalRecordTarget parses query handles for /order and avoids 404 RecordSheet for bare /po/ without handle", () => {
    expect(
      resolveInternalRecordTarget(
        { handle: "", open_url: "/order?kind=purchase_order&h=bc%3A%2F%2Fprod%2Fco%2FpurchaseOrders%2Fu1" },
        "/order?kind=purchase_order&h=bc%3A%2F%2Fprod%2Fco%2FpurchaseOrders%2Fu1",
        null,
      ),
    ).toEqual({
      handle: "bc://prod/co/purchaseOrders/u1",
      page: "/order?kind=purchase_order&h=bc%3A%2F%2Fprod%2Fco%2FpurchaseOrders%2Fu1",
    });

    // Bare /po/PO100432 with no handle falls back to normal <Link> instead of opening a 404 RecordSheet
    expect(resolveInternalRecordTarget({ handle: "", open_url: "/po/PO100432" }, "/po/PO100432", null)).toBeNull();

    // /po/PO100432?handle=... extracts the real handle
    expect(
      resolveInternalRecordTarget(
        { handle: "", open_url: "/po/PO100432?handle=bc%3A%2F%2Fprod%2Fco%2FpurchaseOrders%2Fu1" },
        "/po/PO100432?handle=bc%3A%2F%2Fprod%2Fco%2FpurchaseOrders%2Fu1",
        null,
      ),
    ).toEqual({
      handle: "bc://prod/co/purchaseOrders/u1",
      page: "/po/PO100432?handle=bc%3A%2F%2Fprod%2Fco%2FpurchaseOrders%2Fu1",
    });
  });

  it("enforces ThreadStore LRU cap (MAX_INACTIVE_THREADS) without evicting active or streaming threads", () => {
    const { result } = renderHook(() => useThread("ask"));
    const mkTurn = (cid: string) => [
      {
        question: `Q for ${cid}`,
        answer: {
          answer_id: `a-${cid}`,
          conversation_id: cid,
          direct_answer: `A for ${cid}`,
        } as unknown as Answer,
      },
    ];

    // Seed 24 inactive threads + 1 active streaming thread + 1 current thread
    act(() => {
      result.current.seed(mkTurn("streaming-1"), {
        conversationId: "streaming-1",
        activeRun: {
          conversation_id: "streaming-1",
          question: "Still running",
          started_at: new Date().toISOString(),
          streamed: "working...",
        } as never,
      });
      for (let i = 1; i <= MAX_INACTIVE_THREADS + 4; i++) {
        result.current.seed(mkTurn(`idle-${i}`), { conversationId: `idle-${i}` });
      }
    });

    // Oldest 3 inactive threads (idle-1..idle-3) evicted while idle-24 (current) and streaming-1 remain!
    expect(result.current.select("idle-1")).toBe(false);
    expect(result.current.select("idle-2")).toBe(false);
    expect(result.current.select("idle-3")).toBe(false);
    expect(result.current.select(`idle-${MAX_INACTIVE_THREADS + 4}`)).toBe(true);
    expect(result.current.select("streaming-1")).toBe(true);
  });

  it("renders WorkspaceRouteError inside the shell slot without leaking raw error.message and calls reset on retry", async () => {
    const errSpy = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const reset = vi.fn();
    const user = userEvent.setup();
    render(<WorkspaceRouteError error={new Error("Boom in panel internal SQL")} reset={reset} />);
    expect(screen.getByTestId("workspace-route-error")).toHaveTextContent("This page could not be displayed");
    expect(screen.queryByText(/Boom in panel/)).toBeNull();
    await user.click(screen.getByTestId("workspace-route-error-retry"));
    expect(reset).toHaveBeenCalledTimes(1);
    errSpy.mockRestore();
  });
});
