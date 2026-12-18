import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { renderToString } from "react-dom/server";
import { hydrateRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MadeFile, SharedItem } from "@/lib/shared/api";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn(), replace: vi.fn() }) }));
vi.mock("next/dynamic", () => ({
  default: () =>
    function Panel({ artifact }: { artifact: { title: string; documents: { artifact_url?: string; download_url: string }[] } }) {
      return <div data-testid="side-panel">{`${artifact.title}|${artifact.documents[0].artifact_url ?? artifact.documents[0].download_url}`}</div>;
    },
}));

const api = vi.hoisted(() => ({
  listMadeFiles: vi.fn(),
  listSharedItems: vi.fn(),
  getNotices: vi.fn(),
  readNotices: vi.fn(),
  markMadeFile: vi.fn(),
  patchSharedItem: vi.fn(),
  deleteSharedItem: vi.fn(),
  createSharedItem: vi.fn(),
  fetchApiFile: vi.fn(),
}));
vi.mock("@/lib/shared/api", () => ({
  listMadeFiles: api.listMadeFiles,
  listSharedItems: api.listSharedItems,
  getNotices: api.getNotices,
  readNotices: api.readNotices,
  markMadeFile: api.markMadeFile,
  patchSharedItem: api.patchSharedItem,
  deleteSharedItem: api.deleteSharedItem,
  createSharedItem: api.createSharedItem,
}));
vi.mock("@/lib/api", () => ({ fetchApiFile: api.fetchApiFile }));

vi.mock("@/lib/api-links", () => ({ openApiFile: vi.fn() }));
const roots = vi.hoisted(() => ({ versionDoc: vi.fn() }));
vi.mock("@/lib/shared/roots", () => ({ versionDoc: roots.versionDoc }));

import * as Y from "yjs";
import { docLines, Library, madeClosed, sections } from "./library";

const hour = (h: number) => new Date(Date.now() - h * 3_600_000).toISOString();
// every made file is made at one moment unless a test says otherwise: each call reading the clock
// put files made a millisecond apart in a different order (the list is newest first), and tests that
// take the first card as the first file failed on a loaded runner (12-17)
const MADE_AT = hour(3);
const made = (id: string, over: Partial<MadeFile> = {}): MadeFile => ({
  file_id: `f_${id}`, name: `${id}.xlsx`, kind: "xlsx", at: MADE_AT, answer_id: `a_${id}`, conversation_id: `c_${id}`, chat_title: "chat", decided: true, ...over,
});
const item = (id: string, over: Partial<SharedItem> = {}): SharedItem => ({
  id: `s_${id}`, kind: "doc", title: `Item ${id}`, role: "view", url: `/shared/s_${id}`, updated_at: hour(1), access: [], seq: 1, ...over,
});
const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const png = (headers: Record<string, string> = {}) =>
  new Response(new Blob([new Uint8Array([137, 80, 78, 71])], { type: "image/png" }), { status: 200, headers: { "content-type": "image/png", ...headers } });

beforeEach(() => {
  vi.clearAllMocks();
  window.history.replaceState(null, "", "/artifacts");
  api.getNotices.mockResolvedValue({ notices: [], unread: 0 });
  roots.versionDoc.mockImplementation(() => Promise.resolve(new Y.Doc()));
  globalThis.URL.createObjectURL = vi.fn(() => "blob:thumb");
  globalThis.URL.revokeObjectURL = vi.fn();
});
afterEach(() => vi.useRealTimers());

function serve(madeFiles: MadeFile[], mine: SharedItem[] = [], shared: SharedItem[] = []) {
  api.listMadeFiles.mockResolvedValue({ items: madeFiles, total: madeFiles.length });
  api.listSharedItems.mockImplementation((scope: string) => Promise.resolve({ items: scope === "mine" ? mine : shared, total: 0 }));
}

const visibleCards = (el: HTMLElement) => within(el).getAllByTestId("library-card").filter((c) => !c.hidden);

describe("Library", () => {
  // 12-15 walk: "robertet" found nothing while four "Robertet Sage" cards showed (the search read
  // only the listing's name, which a file whose access is checked by its card does not have yet)
  it("search matches what each card shows, any case: its own title, file name and type word", async () => {
    serve([
      made("rb", { decided: false, name: null, chat_title: null }),
      made("pg", { name: "growth.html", kind: "html" }),
    ], [], [item("notes", { title: "Croda notes" })]);
    api.fetchApiFile.mockImplementation((url: string) =>
      Promise.resolve(url.includes("f_rb")
        ? png({ "x-thumb-title": encodeURIComponent("Robertet Sage costs 2025"), "x-thumb-name": "q3-costs.xlsx" })
        : png()),
    );
    render(<Library />);
    const created = await screen.findByTestId("library-created");
    await waitFor(() => expect(within(created).getByText("Robertet Sage costs 2025")).toBeInTheDocument(), { timeout: 5000 });
    const search = screen.getByTestId("library-search");
    const shownTitles = () => visibleCards(created).map((c) => c.textContent ?? "");
    for (const [q, want] of [["robertet", 1], ["ROBERTET sage", 1], ["q3-costs", 1], ["spreadsheet", 1], ["page", 1], ["robertet page", 0]] as const) {
      fireEvent.change(search, { target: { value: q } });
      expect(shownTitles().length, q).toBe(want);
    }
    fireEvent.change(search, { target: { value: "robertet" } });
    expect(shownTitles()[0]).toContain("Robertet Sage costs 2025");
    expect(within(screen.getByTestId("library-referenced")).getByText("Nothing here matches that.")).toBeInTheDocument();
    fireEvent.change(search, { target: { value: "croda" } });
    expect(visibleCards(screen.getByTestId("library-referenced"))).toHaveLength(1);
    expect(within(created).getByText("Nothing here matches that.")).toBeInTheDocument();
  });

  it("splits what you created or edited from what you only referenced; a shared copy of a made file is that file's card", () => {
    const f = made("one");
    const copy = item("copy", { role: "owner", file_id: "f_one" });
    const doc = item("doc", { role: "owner" });
    const wrote = item("wrote", { role: "edit", edited_at: hour(2) });
    const read = item("read", { role: "view" });
    const removed = made("gone", { removed: true });
    const s = sections([f, removed], [copy, doc], [wrote, read]);
    expect(s.created.map((e) => e.key)).toEqual(["f:f_one", "i:s_doc", "i:s_wrote"]);
    expect(s.referenced.map((e) => e.key)).toEqual(["i:s_read"]);
  });

  it("hydrates an old 'Shared with me' link without a mismatch (React #418 on /artifacts?view=shared)", async () => {
    serve([]);
    const html = renderToString(<Library />);
    window.history.replaceState(null, "", "/artifacts?view=shared");
    const errors: unknown[] = [];
    const box = document.createElement("div");
    box.innerHTML = html;
    document.body.appendChild(box);
    let root: ReturnType<typeof hydrateRoot> | null = null;
    await act(async () => {
      root = hydrateRoot(box, <Library />, { onRecoverableError: (e) => errors.push(e) });
    });
    expect(errors).toEqual([]);
    await act(async () => root?.unmount());
    box.remove();
  });

  it("reads each thumbnail with the session's own identity and names the answer; every kind shows its own drawn first page, with its type said", async () => {
    serve([made("one"), made("pg", { name: "growth.html", kind: "html" })], [], [item("read")]);
    api.fetchApiFile.mockImplementation(() => Promise.resolve(png()));
    render(<Library />);
    const created = await screen.findByTestId("library-created");
    // two pictures read and decoded: allowed the time a loaded test runner takes
    await waitFor(() => expect(within(created).getAllByTestId("library-thumb")).toHaveLength(2), { timeout: 5000 });
    expect(api.fetchApiFile).toHaveBeenCalledWith("/api/shared/made/f_one/thumb?answer=a_one", expect.anything());
    const [sheet] = within(created).getAllByTestId("library-card");
    expect(within(sheet).queryByTestId("library-skeleton")).toBeNull();               // the real picture, not lines
    expect(within(sheet).getByText("one")).toBeInTheDocument();                       // no ".xlsx" in the label
    expect(within(sheet).getByText("Spreadsheet · Edited 3h ago")).toBeInTheDocument();
    expect(within(created).getByText("Page · Edited 3h ago")).toBeInTheDocument();
    // every card sits on its kind's own colour, a page's too (never white or grey)
    const tones = within(created).getAllByTestId("library-band").map((b) => b.getAttribute("data-tone"));
    expect(tones).toEqual(["#217346", "#5b4bb7"]);
    expect(within(screen.getByTestId("library-referenced")).getByText("Item read")).toBeInTheDocument();
  });

  it("shows quiet lines while a picture is drawn, and filters by kind with only the kinds that exist", async () => {
    serve([made("one"), made("pg", { name: "growth.html", kind: "html" }), made("rv", { name: "review.docx", kind: "docx" })]);
    api.fetchApiFile.mockImplementation(() => Promise.resolve(json(202, { status: "pending", reason: null })));
    render(<Library />);
    const filters = await screen.findByTestId("library-filters");
    await waitFor(() => expect(screen.getAllByTestId("library-skeleton")).toHaveLength(3), { timeout: 5000 });
    expect(within(filters).getAllByRole("button").map((b) => b.textContent)).toEqual(["All", "Pages", "Documents", "Spreadsheets"]);
    expect(within(filters).getByRole("button", { name: "All" })).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(within(filters).getByRole("button", { name: "Spreadsheets" }));
    expect(visibleCards(screen.getByTestId("library-created"))).toHaveLength(1);
    expect(screen.getByText("Spreadsheet · Edited 3h ago")).toBeInTheDocument();
  });

  it("draws a co-edited document's own first lines, headings as headings, on its kind's colour", async () => {
    const doc = new Y.Doc();
    const h = new Y.XmlElement("heading");
    h.setAttribute("level", "1");
    h.insert(0, [new Y.XmlText("Croda follow-up")]);
    const p = new Y.XmlElement("paragraph");
    p.insert(0, [new Y.XmlText("Samples due Friday; ")]);
    doc.getXmlFragment("default").insert(0, [h, p, new Y.XmlElement("paragraph")]);
    expect(docLines(doc)).toEqual([{ heading: 1, text: "Croda follow-up" }, { heading: null, text: "Samples due Friday;" }]);
    roots.versionDoc.mockResolvedValue(doc);
    serve([], [item("doc", { role: "owner", kind: "doc", title: "Croda notes" })]);
    render(<Library />);
    const card = (await screen.findAllByTestId("library-card"))[0];
    expect(await within(card).findByTestId("library-doc-preview")).toHaveTextContent("Croda follow-up");
    expect(within(card).getByText(/^Document · Edited/)).toBeInTheDocument();
    expect(within(card).getByTestId("library-band")).toHaveAttribute("data-tone", "#2b579a");
    expect(roots.versionDoc).toHaveBeenCalledWith("s_doc", 1);
  });

  it("keeps a card the listing did not decide closed until its own read decides: withheld stays closed, a drawing one opens", async () => {
    serve([made("hid", { decided: false, name: null, chat_title: null }), made("drawn", { decided: false, name: null, chat_title: null })]);
    let release: (r: Response) => void = () => {};
    api.fetchApiFile.mockImplementation((url: string) =>
      url.includes("f_hid") ? Promise.resolve(json(200, { status: "withheld", reason: "A source is closed to you now." })) : new Promise<Response>((r) => (release = r)),
    );
    render(<Library />);
    const cards = await screen.findAllByTestId("library-card");
    const [hid, drawn] = cards.map((c) => within(c).getAllByRole("button")[0]);
    expect(drawn).toBeDisabled();                       // still deciding: closed
    await waitFor(() => expect(hid).toBeDisabled());
    expect(within(cards[0]).getAllByText("Hidden from you now").length).toBeGreaterThan(0);
    // no name before the decision, and no words in its place: a quiet line, its type and time kept
    expect(within(cards[1]).getByTestId("library-title-skeleton")).toBeInTheDocument();
    expect(within(cards[1]).getByText("Spreadsheet · Edited 3h ago")).toBeInTheDocument();
    // the drawn card's own read must have been sent before it is answered (on a loaded runner its
    // effect could run after this line, and the answer went to no read)
    await waitFor(() => expect(api.fetchApiFile).toHaveBeenCalledWith(expect.stringContaining("f_drawn"), expect.anything()));
    await act(async () => release(json(202, { status: "pending", reason: null, name: "drawn.xlsx" })));
    await waitFor(() => expect(drawn).toBeEnabled());   // decided, picture still being drawn
    expect(within(cards[1]).getByText("drawn")).toBeInTheDocument();                 // its name, once decided
    expect(within(cards[1]).queryByTestId("library-title-skeleton")).toBeNull();
    expect(madeClosed(made("x", { decided: false }), { k: "failed", message: "offline" })).toMatch(/could not be checked/);
    expect(madeClosed(made("x", { decided: true }), { k: "deciding" })).toBeNull();
  });

  it("opens a made page in Ask's own side-panel viewer, its page frame route given", async () => {
    serve([made("pg", { name: "growth.html", kind: "html", artifact_url: "/api/instruct/files/f_pg/artifact.html" })]);
    api.fetchApiFile.mockImplementation(() => Promise.resolve(json(200, { status: "none", reason: null })));
    render(<Library />);
    const card = (await screen.findAllByTestId("library-card"))[0];
    const open = within(card).getAllByRole("button")[0];
    await waitFor(() => expect(open).toBeEnabled());
    fireEvent.click(open);
    expect(await screen.findByTestId("side-panel")).toHaveTextContent("growth.html|/api/instruct/files/f_pg/artifact.html");
  });

  it("removes a made file with an undo, and a read that fails is said while the others still show", async () => {
    api.listMadeFiles.mockResolvedValue({ items: [made("one")], total: 1 });
    api.listSharedItems.mockRejectedValue(new Error("boom"));
    api.fetchApiFile.mockImplementation(() => Promise.resolve(png()));
    api.markMadeFile.mockResolvedValue({ file_id: "f_one", name: "one.xlsx", made_name: "one.xlsx", removed: true });
    render(<Library />);
    const card = (await screen.findAllByTestId("library-card"))[0];
    expect(screen.getAllByRole("alert").length).toBeGreaterThan(0);
    fireEvent.click(within(card).getByRole("button", { name: "More for one" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Remove from library" }));
    await waitFor(() => expect(api.markMadeFile).toHaveBeenCalledWith("f_one", { removed: true }));
    fireEvent.click(await screen.findByRole("button", { name: "Undo" }));
    await waitFor(() => expect(api.markMadeFile).toHaveBeenCalledWith("f_one", { removed: false }));
  });

  it("says which made files are not kept: each with when and its chat, its name only once decided", async () => {
    api.listMadeFiles.mockResolvedValue({
      items: [], total: 0, not_kept: 2, not_kept_reason: "2 files made in your chats are gone.",
      gone: [
        { at: "2026-11-18T23:44:00Z", conversation_id: "c_late", name: "Late Purchase Orders.docx", chat_title: "late POs" },
        { at: "2026-11-19T00:10:00Z", conversation_id: "c_two", name: null, chat_title: null },
      ],
    });
    api.listSharedItems.mockResolvedValue({ items: [], total: 0 });
    render(<Library />);
    const line = await screen.findByTestId("library-made-not-kept");
    expect(line).toHaveTextContent("2 files made in your chats are gone.");
    fireEvent.click(within(line).getByRole("button", { name: "Which ones" }));
    const rows = within(screen.getByTestId("library-gone")).getAllByRole("listitem");
    expect(rows[0]).toHaveTextContent('Late Purchase Orders.docx · made Nov 18 in "late POs"');
    expect(rows[1]).toHaveTextContent(/^A file · made Nov 1[89]/);
    expect(within(rows[1]).getByRole("link", { name: "Open chat" })).toHaveAttribute("href", "/ask?c=c_two");
  });

  it("names the file under a card whose title is the document's own first line, so like titles are told apart", async () => {
    serve([made("q1", { name: "Quotation - Lake Louise MC3055.pdf", kind: "pdf" }), made("q2", { name: "PLX quote Q0612.pdf", kind: "pdf" })]);
    api.fetchApiFile.mockImplementation(() => Promise.resolve(png({ "x-thumb-title": "QUOTATION" })));
    render(<Library />);
    await waitFor(() => expect(screen.getAllByText("QUOTATION")).toHaveLength(2), { timeout: 5000 });
    expect(screen.getByText("PDF · Quotation - Lake Louise MC3055 · Edited 3h ago")).toBeInTheDocument();
    expect(screen.getByText("PDF · PLX quote Q0612 · Edited 3h ago")).toBeInTheDocument();
  });
});
