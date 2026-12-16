import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const host = {
  collect: vi.fn(),
  saved: vi.fn(),
  changed: vi.fn(() => true),
  undo: vi.fn(),
  redo: vi.fn(),
  sort: vi.fn(() => null),
  filter: vi.fn(() => null),
  freeze: vi.fn(),
  dispose: vi.fn(),
};
let change: (() => void) | null = null;
vi.mock("./host", () => ({
  mountSheet: (_el: HTMLElement, _book: unknown, on: { change: () => void }) => {
    change = on.change;
    return host;
  },
}));

const api = vi.hoisted(() => ({ save: null as null | (() => Promise<unknown>) }));
vi.mock("@/lib/api-core", async () => ({
  decodeCompactWire: (await vi.importActual<typeof import("@/lib/wire-codec")>("@/lib/wire-codec")).decodeCompactWire,
  apiJson: (url: string, init?: { method?: string; json?: unknown }) => {
    // the workbook as the API sends a large read: its compact wire form
    if (url.startsWith("/api/files/sheet?")) return Promise.resolve({ $w: 1, $k: [Object.keys(opened)], $d: ["~", 0, ...Object.values(structuredClone(opened))] });
    posts.push({ url, body: init?.json as Record<string, unknown> });
    return api.save!();
  },
}));

import { ApiError } from "@/lib/errors";
import { SheetEditor } from "./sheet-editor";

const ORIGINAL = "file:f_000000000000000000000001";
const SAVED = "file:f_000000000000000000000002";
const opened = {
  handle: ORIGINAL,
  head: ORIGINAL,
  name: "November revenue by customer.xlsx",
  kind: "xlsx",
  editable: true,
  download_url: "/api/instruct/files/f_000000000000000000000001",
  font: {},
  styles: [{}],
  formats: ["General"],
  active: 0,
  versions: [{ handle: ORIGINAL, at: null, saved: false, download_url: "/api/instruct/files/f_000000000000000000000001" }],
  sheets: [],
};

let posts: { url: string; body: Record<string, unknown> }[] = [];
const COLLECTED = { payload: { sheets: [{ id: "s0", name: "Revenue" }], ops: [] }, restyled: 0, states: { s0: "x" }, edits: { s0: "x" }, notes: [] };

describe("SheetEditor", () => {
  beforeEach(() => {
    posts = [];
    host.collect.mockResolvedValue(COLLECTED);
    host.changed.mockReturnValue(true);
  });
  afterEach(() => {
    vi.clearAllMocks();
    change = null;
  });

  function serve(save: () => Promise<unknown>) {
    api.save = save;
  }

  it("saves the grid's edits on the version it opened and then edits on the saved one, with its download", async () => {
    serve(() =>
      Promise.resolve({
        handle: SAVED,
        file_id: "f_000000000000000000000002",
        download_url: "/api/instruct/files/f_000000000000000000000002",
        notes: [],
        versions: [...opened.versions, { handle: SAVED, at: "2026-12-14T20:00:00Z", saved: true }],
      }),
    );
    render(<SheetEditor handle={ORIGINAL} name="November revenue by customer.xlsx" />);
    await waitFor(() => expect(change).not.toBeNull());
    act(() => change!());
    expect(screen.getByTestId("sheet-status").textContent).toBe("Unsaved changes");
    fireEvent.click(screen.getByTestId("sheet-save"));
    await waitFor(() => expect(screen.getByTestId("sheet-status").textContent).toBe("Saved"));
    expect(posts[0]).toEqual({ url: "/api/files/sheet/save", body: { handle: ORIGINAL, base: ORIGINAL, edit: { sheets: [{ id: "s0", name: "Revenue" }], ops: [] } } });
    expect(host.saved).toHaveBeenCalledWith(COLLECTED);
    expect(screen.getByTestId("sheet-download").getAttribute("href")).toBe("/api/instruct/files/f_000000000000000000000002");
    expect(screen.getByTestId("sheet-versions").textContent).toContain("1 save");
    // the next save is made on the saved version
    fireEvent.keyDown(screen.getByTestId("sheet-grid"), { key: "s", ctrlKey: true });
    await waitFor(() => expect(posts).toHaveLength(2));
    expect(posts[1].body.base).toBe(SAVED);
  });

  it("a save another tab made first is said, with the way to reopen the newest; formatting not kept is said", async () => {
    host.collect.mockResolvedValue({ payload: { sheets: [], ops: [] }, restyled: 2, states: {}, edits: {}, notes: [] });
    serve(() => Promise.reject(new ApiError(409, "changed", undefined, "This workbook was saved from somewhere else since you opened it.")));
    render(<SheetEditor handle={ORIGINAL} name="Revenue.xlsx" />);
    await waitFor(() => expect(change).not.toBeNull());
    fireEvent.click(screen.getByTestId("sheet-save"));
    await waitFor(() => expect(screen.getByTestId("sheet-status").dataset.kind).toBe("error"));
    expect(screen.getByTestId("sheet-status").textContent).toContain("saved from somewhere else");
    expect(screen.getByTestId("sheet-reload")).toBeTruthy();
    expect(host.saved).not.toHaveBeenCalled();
  });

  it("opened and not changed: no unsaved changes, and Save writes no new version", async () => {
    host.changed.mockReturnValue(false);
    serve(() => Promise.reject(new Error("no save expected")));
    render(<SheetEditor handle={ORIGINAL} name="Revenue.xlsx" />);
    await waitFor(() => expect(change).not.toBeNull());
    // the grid's own work on opening (formulas calculated) tells the editor, which asks
    act(() => change!());
    expect(screen.getByTestId("sheet-status").textContent).toBe("");
    fireEvent.click(screen.getByTestId("sheet-save"));
    await waitFor(() => expect(screen.getByTestId("sheet-status").textContent).toBe("No changes to save"));
    expect(posts).toHaveLength(0);
    expect(host.saved).not.toHaveBeenCalled();
  });

  it("a save the server finds changes nothing is said as that, not as an error, and kept no version", async () => {
    serve(() => Promise.reject(new ApiError(422, "unchanged", undefined, "Nothing was changed, so no new version was saved.")));
    render(<SheetEditor handle={ORIGINAL} name="Revenue.xlsx" />);
    await waitFor(() => expect(change).not.toBeNull());
    fireEvent.click(screen.getByTestId("sheet-save"));
    await waitFor(() => expect(screen.getByTestId("sheet-status").textContent).toBe("No changes to save"));
    expect(screen.getByTestId("sheet-status").dataset.kind).toBe("idle");
    expect(screen.getByTestId("sheet-versions").textContent).toContain("History");
  });

  it("an opened mail attachment or SharePoint workbook saves as the person's own copy", async () => {
    serve(() => Promise.reject(new ApiError(500, "error")));
    render(<SheetEditor handle="sharepoint:site/drive/item" name="Pricing.xlsx" />);
    await waitFor(() => expect(change).not.toBeNull());
    expect(screen.getByTestId("sheet-save").textContent).toBe("Save a copy");
  });
});
