"use client";

// A Word original the person may open (a SharePoint file, a mail attachment) offered as a living
// document: "Edit as document" opens it in the editor (the server reads its bytes through the
// person's own door and refuses anything that is not a Word file); the viewer stays otherwise.
import dynamic from "next/dynamic";
import { useState, type ReactNode } from "react";

const LivingDoc = dynamic(() => import("./living-doc").then((m) => m.LivingDoc), { ssr: false });

/** The file's own name says it is a Word file (the same rule the viewer uses for every kind). */
export function isWordName(name: string | null | undefined): boolean {
  return /\.docx$/i.test((name ?? "").trim());
}

export function WordOriginal({ handle, name, children }: { handle: string; name: string | null | undefined; children: ReactNode }) {
  const [editing, setEditing] = useState(false);
  if (!isWordName(name)) return <>{children}</>;
  if (editing) return <LivingDoc origin={{ source: handle }} name={name ?? "Document"} onClose={() => setEditing(false)} />;
  return (
    <>
      <button
        type="button"
        onClick={() => setEditing(true)}
        data-testid="edit-word-original"
        className="mb-2 inline-flex items-center gap-1.5 rounded-md border border-border px-2.5 py-1 text-[12.5px] hover:bg-muted"
      >
        Edit as document
      </button>
      {children}
    </>
  );
}
