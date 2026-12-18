import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { NotebookNote } from "@/lib/types";

const authState = vi.hoisted(() => ({ status: "signed-in" as const, me: { principal: "staff:owner", display_name: "Owner", owner: true } as Record<string, unknown> }));
const api = vi.hoisted(() => ({ getNotebook: vi.fn(), addNote: vi.fn(), checkNote: vi.fn() }));

vi.mock("next/navigation", () => ({ usePathname: () => "/notes", useSearchParams: () => new URLSearchParams(), useRouter: () => ({ push: vi.fn(), replace: vi.fn() }) }));
vi.mock("@/components/auth", () => ({ useAuth: () => ({ state: authState }) }));
vi.mock("@/components/ui/toolbar", () => ({
  Toolbar: ({ title, actions }: { title: React.ReactNode; actions?: React.ReactNode }) => (
    <header>
      <h1>{title}</h1>
      <div>{actions}</div>
    </header>
  ),
}));
vi.mock("@/lib/api", async (orig) => ({ ...(await orig<typeof import("@/lib/api")>()), ...api }));

import NotesPage from "./page";

function note(over: Partial<NotebookNote>): NotebookNote {
  return { id: "nb-1", text: "A fact", status: "candidate", source: "ask", at: "2026-12-10T14:00:00Z", by: "Ana", evidence: [], checks: [], yours: false, can_check: true, faded: false, outranked: false, ...over } as NotebookNote;
}

const NOTES = [
  note({ id: "nb-a", text: "Sage keeps only the outstanding amount on a PO header.", untrusted_by: ["plx.open: graph-mail"] }),
  note({ id: "nb-b", text: "BC is the pilot system.", status: "confirmed", source: "seed", can_check: false }),
  note({ id: "nb-c", text: "My own note.", source: "person", yours: true, can_check: false }),
  note({ id: "nb-d", text: "Ana raises the purchase orders.", source: "activity", about: "oid-ana", about_name: "Ana", can_check: false }),
];

beforeEach(() => {
  vi.clearAllMocks();
  authState.me = { principal: "staff:owner", display_name: "Owner", owner: true };
  api.getNotebook.mockResolvedValue({ notes: NOTES, total: NOTES.length });
  window.matchMedia = vi.fn().mockReturnValue({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() }) as unknown as typeof window.matchMedia;
});

describe("Admin Notes", () => {
  it("filters by status with every note counted", async () => {
    render(<NotesPage />);
    await screen.findAllByTestId("note-row");
    const tabs = within(screen.getByRole("tablist", { name: "Status" }));
    expect(tabs.getByRole("tab", { name: /All/ })).toHaveTextContent("4");
    fireEvent.click(tabs.getByRole("tab", { name: /Confirmed/ }));
    expect(screen.getAllByTestId("note-row").map((r) => r.textContent)).toEqual([expect.stringContaining("BC is the pilot system.")]);
  });

  it("never offers a check the notebook's rules would not count, and says why", async () => {
    render(<NotesPage />);
    const rows = await screen.findAllByTestId("note-row");
    fireEvent.click(rows[2]);
    let detail = screen.getByTestId("note-detail");
    expect(within(detail).queryByRole("radio")).toBeNull();
    expect(within(detail).getByTestId("note-why-not")).toHaveTextContent("Your own check is kept but does not count");
    fireEvent.click(rows[3]);
    detail = screen.getByTestId("note-detail");
    expect(within(detail).queryByRole("radio")).toBeNull();
    expect(within(detail).getByTestId("note-why-not")).toHaveTextContent("Only they or their manager can confirm or dispute it");
  });

  it("marks a note as holding or not, and says so when the server did not count the check", async () => {
    api.checkNote.mockResolvedValueOnce({ ...NOTES[0], status: "disputed", counted: true });
    render(<NotesPage />);
    const detail = await screen.findByTestId("note-detail");
    expect(within(detail).getByTestId("note-untrusted")).toBeInTheDocument();
    fireEvent.change(within(detail).getByPlaceholderText("What you know (optional)"), { target: { value: "two are real" } });
    fireEvent.click(within(detail).getByRole("radio", { name: "Does not hold" }));
    await waitFor(() => expect(api.checkNote).toHaveBeenCalledWith("nb-a", false, "two are real"));
    expect(await within(detail).findByTestId("note-check-result")).toHaveTextContent("Marked as not holding.");
    expect(screen.getAllByTestId("note-row")[0]).toHaveTextContent("Disputed");
    api.checkNote.mockResolvedValueOnce({ ...NOTES[0], status: "disputed", yours: true, counted: false });
    fireEvent.click(within(detail).getByRole("radio", { name: "Holds" }));
    expect(await within(screen.getByTestId("note-detail")).findByTestId("note-check-result")).toHaveTextContent("was kept but did not change the note");
  });

  it("adds a note in plain words, readable by all only when the writer says so", async () => {
    api.addNote.mockResolvedValue(note({ id: "nb-new", text: "Freight bills arrive monthly.", source: "person", yours: true, can_check: false }));
    render(<NotesPage />);
    await screen.findAllByTestId("note-row");
    fireEvent.click(screen.getByRole("button", { name: "Add a note" }));
    const form = screen.getByTestId("note-add");
    fireEvent.change(within(form).getByRole("textbox"), { target: { value: "  Freight bills arrive monthly. " } });
    fireEvent.click(within(form).getByRole("button", { name: "Add note" }));
    await waitFor(() => expect(api.addNote).toHaveBeenCalledWith("Freight bills arrive monthly.", false));
    expect(await screen.findByRole("heading", { level: 2 })).toHaveTextContent("Freight bills arrive monthly.");
    expect(screen.getAllByTestId("note-row")).toHaveLength(5);
  });

  it("is the owner's only: anyone else reads nothing here", async () => {
    authState.me = { principal: "staff:ana", display_name: "Ana", owner: false, feedback_admin: true };
    render(<NotesPage />);
    expect(screen.getByTestId("notes-owner-only")).toBeInTheDocument();
    expect(api.getNotebook).not.toHaveBeenCalled();
  });
});
