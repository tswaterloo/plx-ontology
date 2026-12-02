import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ documentFiles: vi.fn() }));

vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  documentFiles: (...a: unknown[]) => mocks.documentFiles(...a),
}));

import { fileDay } from "./files";
import { SourceDocument } from "./source-view";
import type { SourceView } from "@/lib/types";
import { SentDocuments, copyNote, sentLine } from "./sent-documents";

const SAGE = "api://sage.oe_invoice_header/%7B%22invuniq%22%3A%221635099%22%7D@v1";

function doc(over: Record<string, unknown>) {
  return {
    handle: "graph-mail://box/m1#attachment=a1&sha256=" + "a".repeat(64),
    name: "Inv 180109.pdf",
    kind: "mail_attachment",
    system: "Mail attachment",
    at: "2026-11-12T17:56:06+00:00",
    content_type: "application/pdf",
    sender: "maria@petrasoap.com",
    to: ["lhardwick@mayfairclubs.com"],
    viewable: true,
    original: "held",
    open_url: "/source?handle=x",
    file_url: "/api/files/original?handle=x",
    external_url: null,
    ...over,
  };
}

afterEach(() => {
  cleanup();
  mocks.documentFiles.mockReset();
});

describe("the document a record was sent as", () => {
  it("says who sent it to whom and opens the file, Outlook only through the reader's own copy", async () => {
    mocks.documentFiles.mockResolvedValue({
      items: [
        doc({ external_url: "https://outlook.office365.com/owa/?ItemID=M1", external_label: "Open in Outlook" }),
        doc({ handle: "h2", name: "180109 - MAYF03.pdf", sender: "bwalfisz@mayfairclubs.com", to: ["connie@petrasoap.com", "x@y.com"] }),
        doc({ handle: "h3", name: "image014.png", content_type: "image/png", size: 4000 }),
      ],
      total: 3, more: false, status: "ok", searched_for: "IN1000180109", as_of: "2026-12-02T15:05:57+00:00",
    });
    render(<SentDocuments handle={SAGE} onPremSystem="Sage 300" />);
    await waitFor(() => expect(screen.getByTestId("sent-documents-list")).toBeTruthy());
    expect(mocks.documentFiles).toHaveBeenCalledWith(SAGE, "", 10, expect.anything());
    const rows = screen.getByTestId("sent-documents-list").querySelectorAll("li");
    expect(rows).toHaveLength(2);   // the signature image is not a document
    expect(rows[0].textContent).toContain("Inv 180109.pdf");
    expect(rows[0].textContent).toContain(`Sent ${fileDay("2026-11-12T17:56:06+00:00")} by Maria to lhardwick@mayfairclubs.com`);
    expect(rows[1].textContent).toContain("to connie@petrasoap.com and 1 more");
    expect(screen.getAllByTestId("sent-document-outlook")).toHaveLength(1);
    expect(screen.getAllByTestId("sent-document-file")[0].getAttribute("href")).toBe("/api/files/original?handle=x");
    expect(screen.getByTestId("source-copy-note").textContent).toMatch(/^Sage 300 has no web page to open\. This is a copy of the record as read from Sage 300, current as of /);
  });

  it("says when nothing was found, and a record of a system with a web page shows nothing", async () => {
    mocks.documentFiles.mockResolvedValue({ items: [], total: 0, more: false, status: "ok", searched_for: "PO10005714" });
    render(<SentDocuments handle={SAGE} onPremSystem="Sage 300" />);
    await waitFor(() => expect(screen.getByTestId("sent-documents-none").textContent).toBe("No mail attachment you can open holds PO10005714."));
    cleanup();
    const { container } = render(<SentDocuments handle="bc://production/c/purchaseOrders/x" onPremSystem={null} />);
    await waitFor(() => expect(mocks.documentFiles).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(container.querySelector("[data-testid=sent-documents]")).toBeNull());
  });

  it("words its lines plainly", () => {
    expect(sentLine({ at: null, sender: null, to: [] })).toBe("Sent");
    expect(copyNote(null, null)).toBeNull();
    expect(copyNote("Sage 300", null)).toBe("Sage 300 has no web page to open. This is a copy of the record as read from Sage 300.");
  });

  it("a message in another person's mailbox has no Outlook link, even when its stored fields hold one", () => {
    const view = {
      handle: "graph-mail://maria-box/MSG9@v1", system: "Email", label: "Email", kind: "text",
      title: "packing slip/delivery report invoice 1000180109", text: "Hi Larry,", text_offset: 0,
      changed_since: false, external_url: null, external_label: null,
      fields: { web_link: "https://outlook.office365.com/owa/?ItemID=MSG9", from: "maria@petrasoap.com" },
    } as unknown as SourceView;
    render(<SourceDocument view={{ ...view, copy_note: "Copy from maria@petrasoap.com's Outlook, captured 1 Dec 2026; not in your mailbox. It opens here as captured." } as SourceView} text="Hi Larry," />);
    expect(screen.queryByTestId("source-open-external")).toBeNull();
    expect(screen.getByTestId("source-copy-of-mailbox").textContent).toContain("Copy from maria@petrasoap.com's Outlook, captured 1 Dec 2026");
  });
});
