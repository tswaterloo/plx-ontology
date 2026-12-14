import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { PoDocument } from "./po-document";
import type { BizPage } from "@/lib/types";
import type { LifecyclePo } from "@/lib/po-lifecycle";

const c = (x: object) => ({ text: null, day: null, number: null, money: null, href: null, hidden: false, why: null, ...x });
const door = {
  kind: "purchase_order", title: "PO5482", subtitle: "Purchase order", sources: "Sources: FileMaker, Portal",
  facts: [
    { label: "Supplier", value: c({ text: "Atlas Containers", href: "/account?kind=supplier&h=x" }) }, { label: "Status", value: c({ text: "Open" }) },
    { label: "Ordered", value: c({ day: "2026-09-24" }) }, { label: "Needed by", value: c({ day: "2026-10-09" }) },
    { label: "Total (sum of lines)", value: c({ money: { amount: "3169.40", currency: "CAD" } }) },
  ],
  sections: [{ key: "lines", title: "Lines", total: 1, columns: ["Item", "Description", "Ordered", "Received", "Invoiced", "Unit", "Unit price", "Line total", "Expected"],
    rows: [[c({ text: "P-02066" }), c({ text: "Pallet Corner Protector" }), c({ number: "2990" }), c({ number: "0" }), c({}), c({ text: "ea" }), c({ money: { amount: "1.06", currency: "CAD" } }), c({ money: { amount: "3169.4", currency: "CAD" } }), c({})]] }],
} as unknown as BizPage;

const ready = { loading: false, error: null, retry: () => {} };
const step = (k: string, citations: object[]) => ({ step: k, state: citations.length ? "recorded" : "missing", detail: "", citations });
const lifecycle = (invoices: object[], receipts: object[] = []) =>
  ({ po_number: "PO5482", po_handle: "h", open_url: "/po/PO5482", supplier: "Atlas", status: "Open", stage: "open", mine: false, updates: [],
     steps: [step("received", receipts), step("invoiced", invoices)] }) as unknown as LifecyclePo;
const inv = (values: object | null, snippet: string) => ({ kind: "supplier_invoice", handle: `sage:${snippet}`, label: "Supplier Invoice 88101", date: "2026-10-02", snippet, system: "sage", open_url: "/source?handle=x", values });

describe("purchase order document", () => {
  it("reads as a document: header facts with Not on record for the missing, the eight line columns, receipts and invoices, no progress bar or lifecycle", () => {
    render(<PoDocument door={door} lifecycle={lifecycle([])} read={ready} custody={null} number="PO5482" />);
    const head = screen.getByTestId("detail-stats");
    for (const t of ["PO5482", "Atlas Containers", "Open", "24 Sep", "9 Oct", "Buyer", "$3,169.40 CAD"]) expect(head).toHaveTextContent(t);
    expect(screen.getByText("Promised").nextElementSibling).toHaveTextContent("Not on record"); // never filled in
    const heads = screen.getAllByRole("columnheader").map((h) => h.textContent);
    expect(heads.slice(0, 8)).toEqual(["Item", "Description", "Qty ordered", "Qty received", "Qty invoiced", "Unit", "Unit price", "Line total"]);
    expect(screen.getByTestId("po-receipts")).toHaveTextContent("No receipt is posted");
    expect(screen.getByTestId("po-invoices")).toHaveTextContent("No supplier invoice");
    expect(screen.queryByText(/Lifecycle/)).toBeNull();
    expect(screen.queryByTestId("custody")).toBeNull();
  });

  it("shows each system's own figures and status word, none chosen (owner 12-10)", () => {
    const sys = { ...door, facts: [
      { label: "Status", value: c({ text: "Closed" }) }, { label: "FileMaker says", value: c({ text: "Cancel" }) },
      { label: "Portal says", value: c({ text: "Cancel" }) },
      { label: "Total (Portal, FileMaker)", value: c({ money: { amount: "317706.55", currency: "CAD" } }) },
      { label: "Before tax (FileMaker)", value: c({ money: { amount: "309711.36", currency: "CAD" } }) },
      { label: "Received (Sage, before tax)", value: c({ money: { amount: "191178", currency: "USD" } }) },
    ] } as unknown as BizPage;
    render(<PoDocument door={sys} lifecycle={lifecycle([])} read={ready} custody={null} number="PO5482" />);
    const head = screen.getByTestId("detail-stats");
    expect(head).toHaveTextContent("Total (Portal, FileMaker)");
    expect(head).toHaveTextContent("$317,706.55 CAD");
    expect(screen.getAllByTestId("po-money").map((x) => x.textContent)).toEqual(
      [expect.stringMatching(/^Before tax \(FileMaker\): \S*309,711\.36 CAD$/), expect.stringMatching(/^Received \(Sage, before tax\): \S*191,178\.00 USD$/)]);
    expect(screen.getAllByTestId("system-status").map((x) => x.textContent)).toEqual(["FileMaker says Cancel", "Portal says Cancel"]);
  });

  it("shows each invoice and receipt as columns from its stored values, never the record's key=value text", () => {
    const invoices = [
      inv({ number: "88101", amount: "3581.420", currency: "CAD", amount_due: "0", due_currency: "CAD", paid: null, due_date: null, payment: "paid" }, "amount=3581.420 CAD; paid in full (amount_due=0)"),
      inv({ number: "88102", amount: "1500", currency: "USD", amount_due: "1200.00", due_currency: "USD", paid: false, due_date: "2026-11-01", payment: "open" }, "amount=1500 USD; open, 1200.00 USD due, due 2026-11-01"),
      inv(null, "amount=9 CAD"), // a citation without stored values (another backend) says nothing it cannot read
    ];
    const receipts = [{ kind: "receipt", handle: "r1", label: "Receipt R-7", date: "2026-10-01", snippet: "qty=2990", system: "erp", open_url: "/source?handle=r1", values: { number: "R-7", quantity: "2990" } }];
    render(<PoDocument door={door} lifecycle={lifecycle(invoices, receipts)} read={ready} custody={null} number="PO5482" />);
    const sec = screen.getByTestId("po-invoices");
    expect(Array.from(sec.querySelectorAll("th")).map((h) => h.textContent)).toEqual(["Invoice", "Date", "Amount", "Paid / amount due"]);
    const rows = Array.from(sec.querySelectorAll("tbody tr")).map((r) => Array.from(r.querySelectorAll("td")).map((d) => d.textContent));
    expect(rows[0]).toEqual(["88101", "2 Oct 2026", "$3,581.42 CAD", "Paid in full"]);
    expect(rows[1][2]).toMatch(/^\S*1,500\.00 USD$/);
    expect(rows[1][3]).toMatch(/^\S*1,200\.00 USD due by 1 Nov/);
    expect(rows[2]).toEqual(["Supplier Invoice 88101", "2 Oct 2026", "—", "—"]);
    expect(screen.getByTestId("po-receipts")).toHaveTextContent(/R-7\s*1 Oct 2026\s*2,990/);
    expect(screen.getByTestId("po-document").textContent).not.toMatch(/\w=\S/);
  });

  it("says Reading while the lifecycle loads, Couldn't read with a retry on error, and missing only once it loaded", () => {
    const { rerender } = render(<PoDocument door={door} lifecycle={null} read={{ loading: true, error: null, retry: () => {} }} custody={null} number="PO5482" />);
    expect(screen.getByTestId("po-receipts")).toHaveTextContent("Reading receipts…");
    expect(screen.getByTestId("po-invoices")).toHaveTextContent("Reading invoices…");
    expect(screen.queryByText(/No receipt is posted|No supplier invoice/)).toBeNull();
    const retry = vi.fn();
    rerender(<PoDocument door={door} lifecycle={null} read={{ loading: false, error: "Network error", retry }} custody={null} number="PO5482" />);
    expect(screen.getByTestId("po-receipts")).toHaveTextContent("Couldn't read receipts");
    expect(screen.getByTestId("po-invoices")).toHaveTextContent("Couldn't read invoices");
    expect(screen.queryByText(/No receipt is posted|No supplier invoice/)).toBeNull();
    fireEvent.click(screen.getAllByRole("button", { name: /retry|try again/i })[0]);
    expect(retry).toHaveBeenCalled();
    rerender(<PoDocument door={door} lifecycle={null} read={ready} custody={null} number="PO5482" />);
    expect(screen.queryByText(/No receipt is posted|No supplier invoice/)).toBeNull(); // loaded but no PO matched: not "none"
    rerender(<PoDocument door={door} lifecycle={lifecycle([])} read={ready} custody={null} number="PO5482" />);
    expect(screen.getByTestId("po-receipts")).toHaveTextContent("No receipt is posted for this order.");
    expect(screen.getByTestId("po-invoices")).toHaveTextContent("No supplier invoice is on record for this order.");
  });
});
