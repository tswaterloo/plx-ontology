import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { SharePointFolderInfo } from "@/lib/api";
import {
  SharePointUploadPopover,
  filterBusinessSharePointFolders,
  isSystemSharePointFolder,
} from "./sharepoint-upload-popover";

function folder(path: string, label: string, file_count: number): SharePointFolderInfo {
  return {
    path,
    label,
    file_count,
    drive_id: "b!drive-1",
    parent_id: "root",
    site: "Company Library",
    source: "postgres",
  };
}

const MIXED_FOLDERS: SharePointFolderInfo[] = [
  folder("$RECYCLE.BIN", "$RECYCLE.BIN", 12),
  folder(".BIN", ".BIN", 3),
  folder(".BIN-VTA", ".BIN-VTA", 2),
  folder(".claude", ".claude", 8),
  folder(".clawdbot", ".clawdbot", 4),
  folder(".codex", ".codex", 5),
  folder("Shared Documents/.git/objects", "objects", 9),
  folder("Shared Documents/Forms", "Forms", 1),
  folder("Shared Documents/_vti_cnf", "_vti_cnf", 1),
  folder("Shared Documents/__MACOSX", "__MACOSX", 1),
  folder("Shared Documents/Finance", "Finance", 14),
  folder("CM Operations Files/2026 Reports", "2026 Reports", 24),
];

describe("SharePointUploadPopover folder hygiene", () => {
  it("filters out hidden and system folder paths while keeping real business folders", () => {
    expect(isSystemSharePointFolder("$RECYCLE.BIN")).toBe(true);
    expect(isSystemSharePointFolder("Shared Documents/$RECYCLE.BIN")).toBe(true);
    expect(isSystemSharePointFolder(".BIN")).toBe(true);
    expect(isSystemSharePointFolder(".BIN-VTA")).toBe(true);
    expect(isSystemSharePointFolder(".claude")).toBe(true);
    expect(isSystemSharePointFolder(".clawdbot")).toBe(true);
    expect(isSystemSharePointFolder(".codex")).toBe(true);
    expect(isSystemSharePointFolder(".git")).toBe(true);
    expect(isSystemSharePointFolder("Shared Documents/Forms")).toBe(true);
    expect(isSystemSharePointFolder("Documents/Forms")).toBe(true);
    expect(isSystemSharePointFolder("Forms")).toBe(true);
    // Deep/business Forms folders (not library-root Forms) are preserved
    expect(isSystemSharePointFolder("QA/Forms")).toBe(false);
    expect(isSystemSharePointFolder("Shared Documents/QA/Forms")).toBe(false);
    expect(isSystemSharePointFolder("Operations/QA/Forms")).toBe(false);
    expect(isSystemSharePointFolder("Shared Documents/Finance")).toBe(false);
    expect(isSystemSharePointFolder("CM Operations Files/2026 Reports")).toBe(false);

    const filtered = filterBusinessSharePointFolders(MIXED_FOLDERS);
    expect(filtered.map((f) => f.path)).toEqual([
      "Shared Documents/Finance",
      "CM Operations Files/2026 Reports",
    ]);
  });

  it("renders only real business folders in the destination list and defaults to the first business folder", async () => {
    render(
      <SharePointUploadPopover
        artifact={{
          id: "f_0123456789abcdef01234567",
          title: "Vendor AP Ledger.xlsx",
          subtitle: "Excel workbook",
          subtitleParts: ["Excel workbook"],
          type: "Sheet",
          date: "2026-12-03T10:00:00Z",
          href: "/api/instruct/files/f_0123456789abcdef01234567",
          openLabel: "Download",
          sourceKind: "chat",
        }}
        folders={MIXED_FOLDERS}
        defaultFormat="xlsx"
        onClose={vi.fn()}
      />,
    );

    const dialog = await screen.findByTestId("sharepoint-upload-popover");
    expect(screen.getByTestId("sp-upload-folder-input")).toHaveValue("Shared Documents/Finance");
    expect(dialog).toHaveTextContent("Shared Documents/Finance");
    expect(dialog).toHaveTextContent("CM Operations Files/2026 Reports");

    for (const hidden of [
      "$RECYCLE.BIN",
      ".BIN",
      ".BIN-VTA",
      ".claude",
      ".clawdbot",
      ".codex",
      ".git",
      "Forms",
      "_vti_cnf",
      "__MACOSX",
    ]) {
      expect(dialog).not.toHaveTextContent(hidden);
    }
  });

  it("ranks active business folders ahead of bulk instrument, media, backup, archive, and temp directories", () => {
    const noisy: SharePointFolderInfo[] = [
      folder("Shared Documents/Bruker/OPUS/DATA/MEAS", "MEAS", 950),
      folder("Shared Documents/Pictures/Screenshots", "Screenshots", 420),
      folder("Shared Documents/Backups/Old", "Old", 310),
      folder("Shared Documents/Archive/2023", "2023", 120),
      folder("Shared Documents/Temp", "Temp", 55),
      folder("Shared Documents/01_Clients", "01_Clients", 18),
      folder("Shared Documents/Operations", "Operations", 44),
      folder("Shared Documents/Purchasing", "Purchasing", 30),
    ];

    const ranked = filterBusinessSharePointFolders(noisy).map((f) => f.path);
    expect(ranked.slice(0, 3)).toEqual([
      "Shared Documents/01_Clients",
      "Shared Documents/Operations",
      "Shared Documents/Purchasing",
    ]);
    // Bulk/archive folders remain accessible at the bottom rather than dominating the default pick
    expect(ranked.slice(3)).toEqual([
      "Shared Documents/Bruker/OPUS/DATA/MEAS",
      "Shared Documents/Pictures/Screenshots",
      "Shared Documents/Backups/Old",
      "Shared Documents/Archive/2023",
      "Shared Documents/Temp",
    ]);
  });

  it("syncs folderPath when folders load asynchronously unless the user already edited it", async () => {
    const artifact = {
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
    const { rerender } = render(
      <SharePointUploadPopover artifact={artifact} folders={[]} defaultFormat="xlsx" onClose={vi.fn()} />,
    );
    expect(await screen.findByTestId("sp-upload-folder-input")).toHaveValue("Shared Documents/Operations");

    // Folders arrive asynchronously -> defaultFolder updates and syncs into input
    rerender(
      <SharePointUploadPopover artifact={artifact} folders={MIXED_FOLDERS} defaultFormat="xlsx" onClose={vi.fn()} />,
    );
    expect(screen.getByTestId("sp-upload-folder-input")).toHaveValue("Shared Documents/Finance");

    // User edits manually -> later folder prop updates must NOT clobber their path
    fireEvent.change(screen.getByTestId("sp-upload-folder-input"), {
      target: { value: "Shared Documents/Custom" },
    });
    rerender(
      <SharePointUploadPopover
        artifact={artifact}
        folders={[folder("Shared Documents/Purchasing", "Purchasing", 10)]}
        defaultFormat="xlsx"
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByTestId("sp-upload-folder-input")).toHaveValue("Shared Documents/Custom");
  });
});
