// The side panel opens on its own on a file the Ask made, as Claude shows an artifact: as soon
// as a running turn keeps one (its `documents` events: a page shows while the answer still
// works, and each later version of it replaces it as it lands), and when a turn the person
// watched ends with a made file (a page, a document, a workbook, a PDF, slides, a CSV), its
// latest file opens, once. Not for a chat reopened (its turns arrive already ended), not a file
// opened before, and not when the person closed the panel while that turn ran.
import { primaryFileArtifact, type CanvasArtifact } from "@/components/ask-answer-helpers";
import type { Answer } from "@/lib/types";

export interface WatchedTurn {
  id: string;
  phase: string;
  question: string;
  answer?: Answer | null;
  liveDocuments?: Answer["documents"];
}

export interface AutoOpenMemory {
  /** each turn's phase when last seen (a turn first seen already ended was not watched) */
  phases: Map<string, string>;
  /** the files opened on their own already (their download links) */
  opened: Set<string>;
  /** the turns during which the person closed the panel */
  closedDuring: Set<string>;
}

export function autoOpenMemory(): AutoOpenMemory {
  return { phases: new Map(), opened: new Set(), closedDuring: new Set() };
}

const RUNNING = new Set(["thinking", "streaming"]);

/** The person closed the panel: no turn running now opens it on its own. */
export function notePanelClosed(memory: AutoOpenMemory, turns: readonly WatchedTurn[]): void {
  for (const t of turns) if (RUNNING.has(t.phase)) memory.closedDuring.add(t.id);
}

/** The file to open now (the newest turn that ended since last seen with a made file not
 * opened before), or null; `memory` is brought up to date. */
export function madeFileToOpen(memory: AutoOpenMemory, turns: readonly WatchedTurn[]): CanvasArtifact | null {
  let open: CanvasArtifact | null = null;
  for (const t of turns) {
    const before = memory.phases.get(t.id);
    memory.phases.set(t.id, t.phase);
    const live = RUNNING.has(t.phase) && (t.liveDocuments ?? []).length > 0;
    if (!live && (before === undefined || before === "done" || t.phase !== "done")) continue;
    const file = primaryFileArtifact(live ? ({ documents: t.liveDocuments } as Answer) : t.answer, t.question);
    const url = file?.documents?.[0]?.download_url;
    if (!file || !url || memory.opened.has(url) || memory.closedDuring.has(t.id)) continue;
    memory.opened.add(url);
    open = file;
  }
  return open;
}
