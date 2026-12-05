import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ObjectView } from "./object-view";
import type { BizPage } from "@/lib/types";

vi.mock("next/navigation", () => ({
  useParams: () => ({}),
  useSearchParams: () => null,
  usePathname: () => "/",
  useRouter: () => ({ push: vi.fn() }),
}));
afterEach(() => vi.unstubAllGlobals());

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const H = "graph-mail://mb1/MSG1@CQ1";
const src = (handle: string) => ({ system: "Email", handle, label: "Email message" });
const email = {
  object_id: 'Email:graph_mail.messages:{"id":"MSG1","mailbox":"mb1"}', type: "Email", label: "RE: Update on PO # 5482", summary: "",
  status: { state: "not_established", text: "Not known yet", sources: [] }, freshness: {}, complete: true,
  facts: [{ text: "From: tom@atlas.example", sources: [src(H)] }, { text: "Subject: RE: Update on PO # 5482", sources: [src(H), src(`${H}#attachment=a1`)] }],
  links: [{ kind: "mentions", label: "Mentions", records: [{ object_id: "Supplier:s1", type: "Supplier", label: "Atlas Containers", open_url: "/object/Supplier/s1" }] }],
  access_label: "Viewing with full-read access",
};
const view = {
  handle: H, system: "Email", label: "Email message", kind: "record", title: "RE: Update on PO # 5482", text: "Hi, the order ships Friday.",
  as_of: "2026-10-08T17:41:57Z", access_label: "Viewing with full-read access", copy_note: null, opens_copy: false,
  fields: { "row.subject": "RE: Update on PO # 5482", "row.from": "tom@atlas.example", "row.to": '["buyer@plx.example"]', "row.sent_at": "2026-10-08T17:41:57Z" },
};
const records = { handle: H, served: true, truncated: false, records: [
  { record: { object_id: "Supplier:s1", type: "Supplier", label: "Atlas Containers", open_url: "/object/Supplier/s1" }, how: "linked", link: "Email mentions", system_link: false, repeats: 1 },
] };

describe("an email record opened from any link", () => {
  it("renders the mail page (subject, sender, body) under the record's own Save / Follow / Open in Ask, not the record layout", async () => {
    vi.stubGlobal("fetch", vi.fn((url: string) => {
      const u = String(url);
      if (u.includes("/api/source/records")) return Promise.resolve(json(records));
      if (u.includes("/api/source")) return Promise.resolve(json(view));
      if (u.includes("/api/object/")) return Promise.resolve(json(email));
      return Promise.resolve(json({}, 404));
    }));
    render(<ObjectView type="Email" id={email.object_id} />);
    const page = await screen.findByTestId("email-page", {}, { timeout: 4000 });
    expect(screen.getByTestId("source-title")).toHaveTextContent("RE: Update on PO # 5482");
    expect(screen.getByTestId("email-header")).toHaveTextContent("tom@atlas.example");
    await waitFor(() => expect(page).toHaveTextContent("Hi, the order ships Friday."));
    expect(screen.getByRole("button", { name: /Save/ })).toBeInTheDocument();
    expect(screen.getByTestId("record-open-in-ask")).toBeInTheDocument();
    expect(screen.queryByText(/Technical details/)).toBeNull();
    expect(screen.queryByRole("button", { name: /Load people/ })).toBeNull();
    await waitFor(() => expect(screen.getAllByText("Atlas Containers")).toHaveLength(1));
    expect(screen.queryByText(/full-read access/)).toBeNull(); // no access talk on the page
    expect(screen.getByTestId("record-page")).toHaveAttribute("data-solid-bar");
  });
});

describe("a purchase order opened with its business page", () => {
  const door = {
    kind: "purchase_order", title: "PO5482", subtitle: "Purchase order", sources: "Sources: Portal",
    facts: [{ label: "Supplier", value: { text: "Atlas Containers" } }],
    sections: [{ key: "lines", title: "Lines", columns: ["Item", "Description", "Ordered"], total: 1, rows: [[{ text: "P-02066" }, { text: "Pallet Corner Protector" }, { number: "2990" }]] }],
  } as unknown as BizPage;

  it("paints the PO document from the first frame, its receipts and invoices reading, never the old fact card", async () => {
    const calls: string[] = [];
    vi.stubGlobal("fetch", vi.fn((url: string) => {
      calls.push(String(url));
      return new Promise<Response>(() => {}); // the record's own read and the lifecycle still pending
    }));
    render(<ObjectView type="PurchaseOrder" id="PurchaseOrder:p1" door={door} />);
    expect(screen.getByTestId("po-document")).toBeInTheDocument();
    expect(screen.getByTestId("po-lines")).toHaveTextContent("Pallet Corner Protector");
    expect(screen.getByTestId("po-receipts")).toHaveTextContent("Reading receipts…");
    expect(screen.getByTestId("po-invoices")).toHaveTextContent("Reading invoices…");
    expect(screen.queryByText(/Loading linked messages/)).toBeNull();
    expect(screen.queryByText(/No receipt is posted|No supplier invoice/)).toBeNull();
    await waitFor(() => expect(calls.some((u) => u.includes("/api/po/lifecycle?") && u.includes("po=PO5482") && u.includes("record=PurchaseOrder%3Ap1"))).toBe(true));
  });

  it("says the receipts and invoices could not be read when the record's own read fails before the lifecycle could start", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(json({ error: { code: "internal", message: "boom" } }, 500))));
    render(<ObjectView type="PurchaseOrder" id="PO5482" door={door} />);
    await waitFor(() => expect(screen.getByTestId("po-receipts")).toHaveTextContent("Couldn't read receipts"), { timeout: 6000 });
    expect(screen.queryByText(/No receipt is posted|No supplier invoice/)).toBeNull();
  });
});
