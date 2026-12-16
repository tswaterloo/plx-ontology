"use client";
// Which editor shows a co-edited item: the document editor registers itself for "doc", the
// spreadsheet grid for "sheet" (each in editors.ts). An editor registered `full` draws the
// whole item (its comments, the people here, Share) and the page adds nothing around it.
import type { ComponentType } from "react";
import type { SharedItem, SharedKind } from "@/lib/shared/api";
import type { SharedConn } from "@/lib/shared/sync";

export type SharedEditorProps = {
  conn: SharedConn;
  item: SharedItem;
  readOnly: boolean;
  /** Open the share dialog (its owner), and the version history. */
  onShare?: () => void;
  onVersions: () => void;
  /** The editor calls this with the text people selected, to start a comment on it. */
  onComment?: (anchor: { quote: string; rel?: unknown }) => void;
};
type Entry = { editor: ComponentType<SharedEditorProps>; full: boolean };
const editors = new Map<SharedKind, Entry>();

export function registerSharedEditor(kind: SharedKind, editor: ComponentType<SharedEditorProps>, opts: { full?: boolean } = {}): void {
  editors.set(kind, { editor, full: !!opts.full });
}

export function sharedEditor(kind: SharedKind): Entry | undefined {
  return editors.get(kind);
}
