import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { MadeFile, SharedItem } from "@/lib/shared/api";

const api = vi.hoisted(() => ({ listMadeFiles: vi.fn(), listSharedItems: vi.fn(), decideMadeFiles: vi.fn() }));
vi.mock("@/lib/shared/api", () => ({ listMadeFiles: api.listMadeFiles, listSharedItems: api.listSharedItems, decideMadeFiles: api.decideMadeFiles }));
vi.mock("@/components/ask-side-panel", () => ({
  AskSidePanelContent: ({ artifact }: { artifact: { title: string; documents: { download_url: string }[] } }) => (
    <div data-testid="side-panel">{`${artifact.title}|${artifact.documents[0].download_url}`}</div>
  ),
}));

import { SIDEBAR_ARTIFACTS_SHORT, SidebarArtifacts } from "./sidebar-artifacts";

const at = (minutesAgo: number) => new Date(Date.UTC(2026, 11, 18, 12) - minutesAgo * 60_000).toISOString();
const made = (n: number, over: Partial<MadeFile> = {}): MadeFile => ({
  file_id: `f_${n}`, name: `File ${n}.docx`, kind: "docx", at: at(n), answer_id: `a_${n}`, conversation_id: `c_${n}`, chat_title: "chat", decided: true, ...over,
});

function serve(files: MadeFile[], mine: SharedItem[] = []) {
  api.listMadeFiles.mockResolvedValue({ items: files, total: files.length });
  api.listSharedItems.mockImplementation((scope: string) => Promise.resolve({ items: scope === "mine" ? mine : [] }));
  api.decideMadeFiles.mockResolvedValue([]);
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe("the person's artifacts in the sidebar", () => {
  it("lists every artifact newest first, a short list that expands to all of them, at 1, 10 and 60", async () => {
    for (const n of [1, 10, 60]) {
      // made in a shuffled order: the list is by when each was edited, never by the order given
      const files = Array.from({ length: n }, (_, i) => made(i + 1, { kind: i % 3 === 0 ? "xlsx" : i % 3 === 1 ? "docx" : "pdf" })).reverse();
      serve(files);
      const { unmount } = render(<SidebarArtifacts path="/" open onNavigate={() => {}} />);
      const list = await screen.findByTestId("sidebar-artifacts-list");
      await waitFor(() => expect(within(list).getAllByTestId("sidebar-artifact")).toHaveLength(Math.min(n, SIDEBAR_ARTIFACTS_SHORT)));
      expect(within(list).getAllByTestId("sidebar-artifact")[0]).toHaveTextContent("File 1");
      expect(within(list).getAllByTestId("sidebar-artifact-type")[0]).toHaveTextContent("Sheet");
      if (n > SIDEBAR_ARTIFACTS_SHORT) {
        fireEvent.click(within(list).getByTestId("sidebar-artifacts-more"));
        const rows = within(list).getAllByTestId("sidebar-artifact");
        // every one, once: none lost or repeated
        expect(rows).toHaveLength(n);
        expect(new Set(rows.map((r) => r.textContent)).size).toBe(n);
        expect(rows[n - 1]).toHaveTextContent(`File ${n}`);
      } else {
        expect(within(list).queryByTestId("sidebar-artifacts-more")).toBeNull();
      }
      expect(within(list).getByTestId("sidebar-artifacts-all")).toHaveAttribute("href", "/artifacts");
      unmount();
    }
  });

  it("shows nothing of a file its listing did not decide until one decision read decides it, and a withheld one does not open", async () => {
    serve([made(1, { name: null, decided: false }), made(2, { withheld: "A source it was made from is closed to you now." }), made(3, { name: null, decided: false })]);
    let answer!: (r: { file_id: string; name?: string; withheld?: string }[]) => void;
    api.decideMadeFiles.mockImplementation(() => new Promise((r) => (answer = r)));
    render(<SidebarArtifacts path="/" open onNavigate={() => {}} />);
    const rows = await screen.findAllByTestId("sidebar-artifact");
    expect(rows[0]).toBeDisabled();
    expect(rows[0]).not.toHaveTextContent("File 1");
    expect(rows[1]).toBeDisabled();
    answer([{ file_id: "f_1", name: "Decided name.docx" }, { file_id: "f_3", withheld: "Closed now." }]);
    await waitFor(() => expect(screen.getAllByTestId("sidebar-artifact")[0]).toHaveTextContent("Decided name"));
    expect(screen.getAllByTestId("sidebar-artifact")[0]).not.toBeDisabled();
    expect(screen.getAllByTestId("sidebar-artifact")[2]).toBeDisabled();
    expect(screen.getAllByTestId("sidebar-artifact")[2]).not.toHaveTextContent("File 3");
    // every undecided file asked in one read, none twice
    expect(api.decideMadeFiles).toHaveBeenCalledTimes(1);
    expect(api.decideMadeFiles.mock.calls[0][0]).toEqual(["f_1", "f_3"]);
  });

  it("closes a file the decision read does not name, never guessing it open", async () => {
    serve([made(1, { name: null, decided: false })]);
    api.decideMadeFiles.mockResolvedValue([]);
    render(<SidebarArtifacts path="/" open onNavigate={() => {}} />);
    await waitFor(() => expect(screen.getByTestId("sidebar-artifact")).toHaveAttribute("title", expect.stringContaining("could not be checked")));
    expect(screen.getByTestId("sidebar-artifact")).toBeDisabled();
  });

  it("labels each file by its own name without the extension, never the title written inside the file", async () => {
    serve([
      made(1, { name: "Quotation - Fairmont Chateau Lake Louise - MC3055.pdf", kind: "pdf" }),
      made(2, { name: "Quotation - Banff Springs - MC3056.pdf", kind: "pdf" }),
      made(3, { name: "Plan v1.2", made_name: "old.docx" }),
    ]);
    render(<SidebarArtifacts path="/" open onNavigate={() => {}} />);
    const rows = await screen.findAllByTestId("sidebar-artifact");
    expect(rows.map((r) => r.querySelector("span")?.textContent)).toEqual([
      "Quotation - Fairmont Chateau Lake Louise - MC3055",
      "Quotation - Banff Springs - MC3056",
      "Plan v1.2",
    ]);
  });

  it("opens a made file in the side panel over the page, and a shared item on its own page", async () => {
    serve([made(1)], [{ id: "s_1", kind: "doc", title: "Shared plan", role: "owner", url: "/shared/s_1", updated_at: at(30), access: [], seq: 1 }]);
    render(<SidebarArtifacts path="/" open onNavigate={() => {}} />);
    const rows = await screen.findAllByTestId("sidebar-artifact");
    expect(rows[1]).toHaveAttribute("href", "/shared/s_1");
    fireEvent.click(rows[0]);
    expect(await screen.findByTestId("side-panel")).toHaveTextContent("File 1.docx|/api/instruct/files/f_1");
  });

  it("says when the artifacts could not be read, never an empty list", async () => {
    api.listMadeFiles.mockRejectedValue(new Error("network down"));
    api.listSharedItems.mockResolvedValue({ items: [] });
    render(<SidebarArtifacts path="/" open onNavigate={() => {}} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Your files could not be read");
    expect(screen.queryByText(/Nothing yet/)).toBeNull();
  });
});
