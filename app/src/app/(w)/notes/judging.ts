import type { NotebookNote } from "@/lib/types";

/** Who may move this note, as the notebook's rules say, and why when it is not this reader. */
export function judging(n: NotebookNote): { may: boolean; why: string | null } {
  if (n.about) {
    if (n.can_check) return { may: true, why: null };
    return { may: false, why: `This note is about ${n.about_name || "a person"}. Only they or their manager can confirm or dispute it; a check from anyone else is kept but changes nothing.` };
  }
  if (n.yours && n.source !== "ask") return { may: false, why: "You wrote this note. Your own check is kept but does not count; someone else has to confirm it." };
  return { may: true, why: null };
}
