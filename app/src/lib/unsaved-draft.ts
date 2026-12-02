// Drafts with edits that are not saved yet. A view that swaps the open draft for another
// (J/K, a list click, close) asks `leaveDraftOk()` first, so typed edits are never dropped
// without the person saying so. While any draft is unsaved the browser also asks before a
// reload or tab close.

const dirty = new Set<string>();
let unloadHooked = false;

function onBeforeUnload(e: BeforeUnloadEvent) {
  if (dirty.size === 0) return;
  e.preventDefault();
  e.returnValue = "";
}

/** Marks the draft `key` as holding unsaved edits (`on`) or not. */
export function markDraftDirty(key: string, on: boolean): void {
  if (on) dirty.add(key);
  else dirty.delete(key);
  if (typeof window === "undefined") return;
  if (dirty.size > 0 && !unloadHooked) {
    window.addEventListener("beforeunload", onBeforeUnload);
    unloadHooked = true;
  } else if (dirty.size === 0 && unloadHooked) {
    window.removeEventListener("beforeunload", onBeforeUnload);
    unloadHooked = false;
  }
}

export function hasUnsavedDraft(): boolean {
  return dirty.size > 0;
}

export const LEAVE_DRAFT_PROMPT = "This draft has edits that are not saved. Leave it and lose them?";

/** True when the open draft may be left: nothing unsaved, or the person agreed to drop the edits. */
export function leaveDraftOk(ask: (msg: string) => boolean = (m) => window.confirm(m)): boolean {
  if (dirty.size === 0) return true;
  if (!ask(LEAVE_DRAFT_PROMPT)) return false;
  dirty.clear();
  if (typeof window !== "undefined" && unloadHooked) {
    window.removeEventListener("beforeunload", onBeforeUnload);
    unloadHooked = false;
  }
  return true;
}
