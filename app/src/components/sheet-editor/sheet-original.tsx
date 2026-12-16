"use client";

// A workbook the person may open (a mail attachment, a SharePoint file) shown as it is, with
// its sheets and print view; "Edit workbook" opens it in the editable grid in place (the
// server opens it through the person's own door, and a save is a new version kept for them,
// never a change to the original). The same offer a Word original has (`WordOriginal`).
import { useState, type ReactNode } from "react";
import { SheetEditor } from "./sheet-editor";

/** The file's own name says it is a workbook the grid edits. */
export function isEditableSheetName(name: string | null | undefined): boolean {
  return /\.(xlsx|xlsm)$/i.test((name ?? "").trim());
}

export function SheetOriginal({ handle, name, children }: { handle: string; name: string; children: ReactNode }) {
  const [editing, setEditing] = useState(false);
  if (!isEditableSheetName(name)) return <>{children}</>;
  const toggle = (
    <button
      type="button"
      onClick={() => setEditing((e) => !e)}
      aria-pressed={editing}
      data-testid="edit-sheet-original"
      className="mb-2 inline-flex items-center gap-1.5 rounded-md border border-border px-2.5 py-1 text-[12.5px] hover:bg-muted"
    >
      {editing ? "Back to the file as it is" : "Edit workbook"}
    </button>
  );
  return (
    <>
      {toggle}
      {editing ? <SheetEditor handle={handle} name={name} height={560} className="flex-none" /> : children}
    </>
  );
}
