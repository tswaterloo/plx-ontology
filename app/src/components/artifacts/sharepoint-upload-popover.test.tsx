import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({
  browseSharePoint: vi.fn(),
  checkSharePointSave: vi.fn(),
  uploadArtifactToSharePoint: vi.fn(),
  fetchMadeFile: vi.fn(),
}));

vi.mock("@/lib/api", async (orig) => ({ ...(await orig<object>()), ...api }));

import { SharePointUploadPopover, saveName } from "./sharepoint-upload-popover";

const SIGN_IN = "Needs your Microsoft sign-in (pending admin approval)";
const LIB = { drive_id: "b!ops", folder_id: "01ROOT", site: "Operations", library: "Documents", personal: false, folders: 2, note: SIGN_IN };
const ONEDRIVE = { drive_id: "b!ana", folder_id: "01AROOT", site: "OneDrive", library: "OneDrive", personal: true, folders: 1, note: "" };
const SCRATCH = {
  drive_id: "b!ana", folder_id: "01ATEST", path: "/Workbench test", name: "Workbench test", depth: 1, children: 0,
  site: "OneDrive", library: "OneDrive", personal: true, location: "OneDrive › Workbench test",
};
const QUOTES = {
  drive_id: "b!ops", folder_id: "01QUOTES", path: "/Quotes", name: "Quotes", depth: 1, children: 1,
  site: "Operations", library: "Documents", location: "Operations › Documents › Quotes",
};
const Y2026 = { ...QUOTES, folder_id: "01Q2026", path: "/Quotes/2026", name: "2026", depth: 2, children: 0, location: "Operations › Documents › Quotes › 2026" };
const ROOT = { ...QUOTES, folder_id: "01ROOT", path: "/", name: "Documents", depth: 0, children: 1, location: "Operations › Documents" };

const ARTIFACT = {
  id: "f_0123456789abcdef01234567",
  title: "Vendor AP Ledger.xlsx",
  subtitle: "Excel workbook",
  subtitleParts: ["Excel workbook"],
  type: "Sheet" as const,
  date: "2026-12-03T10:00:00Z",
  href: "/api/instruct/files/f_0123456789abcdef01234567",
  openLabel: "Download",
  sourceKind: "chat" as const,
};

const OK = { status: "ok", reason: "", message: "", retry: false, taken: false, free_name: "Vendor AP Ledger.xlsx", acknowledge: "Your confirm approves this one upload." };

function browseAnswers() {
  api.browseSharePoint.mockImplementation(async (where: { drive_id?: string; folder_id?: string; q?: string }) => {
    if (where.q) return { kind: "search", total: 1, next_offset: null, folders: [Y2026] };
    if (!where.drive_id) return { kind: "libraries", total: 2, next_offset: null, libraries: [ONEDRIVE, LIB] };
    if (where.drive_id === "b!ana")
      return { kind: "folder", total: 0, next_offset: null, folders: [], folder: SCRATCH, library: ONEDRIVE,
               trail: [{ folder_id: "01AROOT", name: "OneDrive" }, { folder_id: "01ATEST", name: "Workbench test" }] };
    if (where.folder_id === "01QUOTES")
      return { kind: "folder", total: 1, next_offset: null, folders: [Y2026], folder: QUOTES, library: LIB,
               trail: [{ folder_id: "01ROOT", name: "Documents" }, { folder_id: "01QUOTES", name: "Quotes" }] };
    if (where.folder_id === "01Q2026")
      return { kind: "folder", total: 0, next_offset: null, folders: [], folder: Y2026, library: LIB,
               trail: [{ folder_id: "01ROOT", name: "Documents" }, { folder_id: "01QUOTES", name: "Quotes" }, { folder_id: "01Q2026", name: "2026" }] };
    return { kind: "folder", total: 1, next_offset: null, folders: [QUOTES], folder: ROOT, library: LIB,
             trail: [{ folder_id: "01ROOT", name: "Documents" }] };
  });
}

async function openFolder(label: string) {
  fireEvent.click(await screen.findByText(label));
}

/** The dialog opened on the person's OneDrive: back to every place they may save to. */
async function allLocations() {
  await waitFor(() => expect(api.checkSharePointSave).toHaveBeenCalledWith("b!ana", "01ATEST", expect.any(String), expect.anything()));
  fireEvent.click(within(screen.getByTestId("sp-upload-trail")).getByText("All locations"));
}

describe("SharePointUploadPopover", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    browseAnswers();
    api.checkSharePointSave.mockResolvedValue(OK);
  });

  it("browses libraries into folders, checks access live and saves only on the confirm", async () => {
    render(<SharePointUploadPopover artifact={ARTIFACT} defaultFormat="xlsx" onClose={vi.fn()} />);
    expect(screen.getByTestId("sp-upload-submit")).toBeDisabled();
    await allLocations();
    await openFolder("Operations · Documents");
    await openFolder("Quotes");
    expect(await screen.findByTestId("sp-upload-trail")).toHaveTextContent("Operations · Documents");
    await openFolder("2026");
    await waitFor(() => expect(api.checkSharePointSave).toHaveBeenLastCalledWith("b!ops", "01Q2026", "Vendor AP Ledger.xlsx", expect.anything()));
    expect(await screen.findByTestId("sp-upload-status")).toHaveTextContent("Saves a copy here without replacing anything.");
    expect(screen.getByTestId("sp-upload-status")).toHaveTextContent("Operations › Documents › Quotes › 2026");
    expect(api.uploadArtifactToSharePoint).not.toHaveBeenCalled();
    api.uploadArtifactToSharePoint.mockResolvedValue({
      ...OK, status: "saved", folder: Y2026, filename: "Vendor AP Ledger.xlsx", size_bytes: 10,
      download_url: ARTIFACT.href, web_url: "https://host/sites/ops/Quotes/2026/Vendor%20AP%20Ledger.xlsx",
    });
    fireEvent.click(screen.getByTestId("sp-upload-submit"));
    await waitFor(() => expect(api.uploadArtifactToSharePoint).toHaveBeenCalledWith(expect.objectContaining({
      drive_id: "b!ops", folder_id: "01Q2026", name: "Vendor AP Ledger.xlsx", confirm: true, source_url: ARTIFACT.href,
    })));
    expect(await screen.findByText("Saved to SharePoint")).toBeInTheDocument();
    expect(screen.getByTestId("sp-upload-open")).toHaveAttribute("href", expect.stringContaining("https://host/sites/ops"));
  });

  it("marks team sites as needing the person's own sign-in and says so when one is picked", async () => {
    api.checkSharePointSave.mockResolvedValue({ status: "needs_signin", reason: "needs_signin", retry: false,
      message: "Saving to a team site needs your own Microsoft sign-in, which is pending admin approval. Nothing was saved." });
    render(<SharePointUploadPopover artifact={ARTIFACT} defaultFormat="xlsx" onClose={vi.fn()} />);
    // before any pick: the dialog is on the OneDrive and says plainly why team sites aren't
    expect(await screen.findByTestId("sp-upload-team-sites-note")).toHaveTextContent("waiting on admin approval");
    await allLocations();
    const notes = await screen.findAllByTestId("sp-upload-folder-note");
    // only the team site carries the note; the OneDrive row does not
    expect(notes.map((n) => n.textContent)).toEqual([SIGN_IN]);
    await openFolder("Operations · Documents");
    expect(await screen.findByText(/pending admin approval\. Nothing was saved/)).toBeInTheDocument();
    expect(screen.getByTestId("sp-upload-submit")).toBeDisabled();
    expect(api.uploadArtifactToSharePoint).not.toHaveBeenCalled();
  });

  it("a save to the person's OneDrive shows where it went and the link to the saved file", async () => {
    render(<SharePointUploadPopover artifact={ARTIFACT} defaultFormat="xlsx" onClose={vi.fn()} />);
    // it opens on the OneDrive: nothing to pick to save there
    await waitFor(() => expect(screen.getByTestId("sp-upload-submit")).toBeEnabled());
    expect(screen.getByTestId("sp-upload-status")).toHaveTextContent("OneDrive › Workbench test");
    const link = "https://plx-my.sharepoint.com/personal/ana/Documents/Workbench%20test/Vendor%20AP%20Ledger.xlsx";
    api.uploadArtifactToSharePoint.mockResolvedValue({
      ...OK, status: "saved", folder: SCRATCH, filename: "Vendor AP Ledger.xlsx", size_bytes: 10,
      download_url: ARTIFACT.href, web_url: link,
    });
    fireEvent.click(screen.getByTestId("sp-upload-submit"));
    expect(await screen.findByText("Saved to OneDrive")).toBeInTheDocument();
    expect(screen.getByTestId("sp-upload-link")).toHaveAttribute("href", link);
    expect(screen.getByTestId("sp-upload-link")).toHaveTextContent(link);
    expect(screen.getByTestId("sp-upload-result")).toHaveTextContent("OneDrive › Workbench test");
  });

  it("never says saved for an outcome that is not a read-back save", async () => {
    for (const reason of ["unverified", "writes_closed", "denied"]) {
      const view = render(<SharePointUploadPopover artifact={ARTIFACT} defaultFormat="xlsx" onClose={vi.fn()} />);
      await waitFor(() => expect(screen.getByTestId("sp-upload-submit")).toBeEnabled());
      api.uploadArtifactToSharePoint.mockResolvedValueOnce({ status: reason, reason, retry: false,
        message: `outcome ${reason}`, folder: SCRATCH, filename: "x.xlsx", size_bytes: 1, download_url: ARTIFACT.href });
      fireEvent.click(screen.getByTestId("sp-upload-submit"));
      expect(await screen.findByTestId("sp-upload-error")).toHaveTextContent(`outcome ${reason}`);
      expect(screen.queryByText(/^Saved to/)).toBeNull();
      expect(screen.queryByTestId("sp-upload-result")).toBeNull();
      // the file stays downloadable whatever the outcome
      expect(screen.getByTestId("sp-upload-download")).toBeEnabled();
      view.unmount();
    }
  });

  it("puts the folders the person saved into first: one click opens and picks one, no path typed", async () => {
    const lib = api.browseSharePoint.getMockImplementation()!;
    api.browseSharePoint.mockImplementation(async (where: { drive_id?: string; q?: string }) =>
      !where.drive_id && !where.q ? { ...(await lib(where)), recent: [Y2026] } : lib(where));
    render(<SharePointUploadPopover artifact={ARTIFACT} defaultFormat="xlsx" onClose={vi.fn()} />);
    const recent = await screen.findByTestId("sp-upload-recent");
    expect(recent).toHaveTextContent("Operations › Documents › Quotes › 2026");
    fireEvent.click(screen.getByTestId("sp-upload-recent-place"));
    await waitFor(() => expect(api.checkSharePointSave).toHaveBeenLastCalledWith("b!ops", "01Q2026", "Vendor AP Ledger.xlsx", expect.anything()));
  });

  it("opens at the folder picked when the file was asked for, checked live before saving", async () => {
    render(<SharePointUploadPopover artifact={ARTIFACT} defaultFormat="xlsx" initialFolder={{ drive_id: "b!ops", folder_id: "01Q2026" }} onClose={vi.fn()} />);
    await waitFor(() => expect(api.checkSharePointSave).toHaveBeenLastCalledWith("b!ops", "01Q2026", "Vendor AP Ledger.xlsx", expect.anything()));
    expect(api.browseSharePoint).not.toHaveBeenCalledWith(expect.objectContaining({ offset: 0, drive_id: undefined }), expect.anything());
    expect(api.uploadArtifactToSharePoint).not.toHaveBeenCalled();
  });

  it("finds a folder by search across every library", async () => {
    render(<SharePointUploadPopover artifact={ARTIFACT} defaultFormat="xlsx" onClose={vi.fn()} />);
    fireEvent.change(screen.getByTestId("sp-upload-search"), { target: { value: "2026" } });
    expect(await screen.findByText("Operations › Documents › Quotes › 2026")).toBeInTheDocument();
    expect(api.browseSharePoint).toHaveBeenCalledWith(expect.objectContaining({ q: "2026" }), expect.anything());
  });

  it("never overwrites: a taken name offers the next free one", async () => {
    api.checkSharePointSave.mockImplementation(async (_d: string, _f: string, name: string) =>
      name === "Vendor AP Ledger.xlsx" ? { ...OK, taken: true, free_name: "Vendor AP Ledger (2).xlsx" } : OK);
    render(<SharePointUploadPopover artifact={ARTIFACT} defaultFormat="xlsx" onClose={vi.fn()} />);
    await allLocations();
    await openFolder("Operations · Documents");
    expect(await screen.findByTestId("sp-upload-use-free-name")).toHaveTextContent("Use Vendor AP Ledger (2).xlsx");
    expect(screen.getByTestId("sp-upload-submit")).toBeDisabled();
    fireEvent.click(screen.getByTestId("sp-upload-use-free-name"));
    expect(screen.getByTestId("sp-upload-name")).toHaveValue("Vendor AP Ledger (2).xlsx");
    await waitFor(() => expect(screen.getByTestId("sp-upload-submit")).toBeEnabled());
  });

  it("an answer for a folder no longer chosen is never shown (its check is stopped)", async () => {
    // 12-17: a check left running for the folder the dialog opened at could answer after the
    // person moved on, and a "Use <free name>" shown for one folder blinked away for another
    let late: (v: unknown) => void = () => undefined;
    api.checkSharePointSave.mockImplementation((drive: string) =>
      drive === "b!ana" ? new Promise((r) => (late = r)) : Promise.resolve(OK));
    render(<SharePointUploadPopover artifact={ARTIFACT} defaultFormat="xlsx" onClose={vi.fn()} />);
    await allLocations();
    await openFolder("Operations · Documents");
    await waitFor(() => expect(screen.getByTestId("sp-upload-submit")).toBeEnabled());
    const signal = api.checkSharePointSave.mock.calls.find((c: unknown[]) => c[0] === "b!ana")?.[3] as AbortSignal;
    expect(signal.aborted).toBe(true);
    await act(async () => late({ ...OK, taken: true, free_name: "Vendor AP Ledger (2).xlsx" }));
    expect(screen.queryByTestId("sp-upload-use-free-name")).toBeNull();
    expect(screen.getByTestId("sp-upload-submit")).toBeEnabled();
  });

  it("says it is checking only while a check runs: emptying the name mid-check stops saying so", async () => {
    let pending = false;
    api.checkSharePointSave.mockImplementation((drive: string) => {
      if (drive === "b!ana") return Promise.resolve(OK);
      pending = true;
      return new Promise(() => undefined);   // the folder's check never answers
    });
    render(<SharePointUploadPopover artifact={ARTIFACT} defaultFormat="xlsx" onClose={vi.fn()} />);
    await allLocations();
    await openFolder("Operations · Documents");
    expect(await screen.findByText("Checking your access in SharePoint")).toBeInTheDocument();
    expect(pending).toBe(true);
    fireEvent.change(screen.getByTestId("sp-upload-name"), { target: { value: "" } });
    await waitFor(() => expect(screen.queryByText("Checking your access in SharePoint")).toBeNull());
    expect(screen.getByTestId("sp-upload-submit")).toBeDisabled();
  });

  it("says why a folder cannot take the file and why a save failed, with retry only where safe", async () => {
    api.checkSharePointSave.mockResolvedValue({ status: "write_unconfirmed", reason: "write_unconfirmed", retry: false,
      message: "Your write access to this folder could not be confirmed." });
    render(<SharePointUploadPopover artifact={ARTIFACT} defaultFormat="xlsx" onClose={vi.fn()} />);
    await allLocations();
    await openFolder("Operations · Documents");
    expect(await screen.findByText(/could not be confirmed/)).toBeInTheDocument();
    expect(screen.getByTestId("sp-upload-submit")).toBeDisabled();

    api.checkSharePointSave.mockResolvedValue(OK);
    fireEvent.change(screen.getByTestId("sp-upload-name"), { target: { value: "Ledger.xlsx" } });
    await waitFor(() => expect(screen.getByTestId("sp-upload-submit")).toBeEnabled());
    api.uploadArtifactToSharePoint.mockResolvedValue({ status: "uncertain", reason: "uncertain", retry: true,
      message: "SharePoint did not confirm the save. Try again.", folder: ROOT, filename: "Ledger.xlsx", size_bytes: 1, download_url: ARTIFACT.href });
    fireEvent.click(screen.getByTestId("sp-upload-submit"));
    expect(await screen.findByTestId("sp-upload-error")).toHaveTextContent("did not confirm");
    expect(screen.getByTestId("sp-upload-submit")).toHaveTextContent("Try again");
    expect(screen.getByTestId("sp-upload-submit")).toBeEnabled();
  });

  it("a download that fails says why instead of saving an error page", async () => {
    api.fetchMadeFile.mockRejectedValue(new Error("Your session ended. Sign in again."));
    render(<SharePointUploadPopover artifact={ARTIFACT} defaultFormat="xlsx" onClose={vi.fn()} />);
    await act(async () => {
      fireEvent.click(screen.getByTestId("sp-upload-download"));
    });
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(api.fetchMadeFile).toHaveBeenCalledWith(ARTIFACT.href);
  });

  it("names the file after its title and format", () => {
    expect(saveName("Vendor AP Ledger.xlsx", "xlsx")).toBe("Vendor AP Ledger.xlsx");
    expect(saveName("Q4 plan", "docx")).toBe("Q4 plan.docx");
    // never two extensions (12-15: a page offered as petra-fy-growth.html.docx)
    expect(saveName("petra-fy-growth.html", "html")).toBe("petra-fy-growth.html");
    expect(saveName("petra-fy-growth.html", "pdf")).toBe("petra-fy-growth.pdf");
    expect(saveName("Ledger.xlsx.docx", "xlsx")).toBe("Ledger.xlsx");
    expect(saveName("Q3 v1.2", "docx")).toBe("Q3 v1.2.docx");
  });

  it("saves a made page as the page it is, under one extension, with no format to pick", async () => {
    const page = { ...ARTIFACT, title: "petra-fy-growth.html", type: "Doc" as const };
    render(<SharePointUploadPopover artifact={page} defaultFormat="html" onClose={vi.fn()} />);
    expect(screen.getByTestId("sp-upload-name")).toHaveValue("petra-fy-growth.html");
    expect(screen.getByTestId("sp-upload-kind")).toHaveTextContent("a .html file");
    expect(screen.queryByRole("group", { name: "Export file format" })).toBeNull();
    await waitFor(() => expect(screen.getByTestId("sp-upload-submit")).toBeEnabled());
    api.uploadArtifactToSharePoint.mockResolvedValue({ ...OK, status: "saved", folder: SCRATCH, filename: "petra-fy-growth.html",
      size_bytes: 10, download_url: page.href, web_url: "https://plx-my.sharepoint.com/x/petra-fy-growth.html" });
    fireEvent.click(screen.getByTestId("sp-upload-submit"));
    await waitFor(() => expect(api.uploadArtifactToSharePoint).toHaveBeenCalledWith(expect.objectContaining({
      drive_id: "b!ana", name: "petra-fy-growth.html", format: "html", source_url: page.href })));
  });
});
