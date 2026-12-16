import type { Turn } from "@/components/answer-card";
import { readable, recordLabel, scrubProgressUuids } from "./format";

/** One step of a running answer as the progress shows it. */
export interface ProgressStep {
  label: string;
  state: "done" | "active";
  tiles?: boolean;
}

/** The steps a running answer shows: one definition for the progress list, its "N steps"
 * and the composer's "Step N" (12-15: the pill said Step 8 while the list said 9 steps).
 * Every step the run said is here, in order; the last is the one in progress. */
export function progressSteps(turn: Turn): ProgressStep[] {
  const understood = (turn.understanding?.entities ?? []).filter((e) => e.resolved && !e.ambiguous).map((e) => recordLabel(e.resolved!.type, e.resolved!.label));
  // the work's own steps, in plain words, each once; the latest is the one in progress
  const work = (turn.steps ?? [])
    .filter((t) => t !== "Reading your question" && t !== "Writing the answer")
    .map((t) => scrubProgressUuids(readable(t).replace(/…$/, "")));
  const writing = (turn.phase === "streaming" && !!turn.streamed) || !!turn.verdict;
  return [
    ...(understood.length && !work.length ? [{ label: `Found ${understood.slice(0, 2).join(", ")}`, state: "done" as const }] : []),
    ...(work.length
      ? work.map((label, i) => ({ label, state: (i < work.length - 1 || writing ? "done" : "active") as "done" | "active" }))
      : [{ label: "Searching", state: (writing ? "done" : "active") as "done" | "active", tiles: true }]),
    ...(writing ? [{ label: "Writing", state: "active" as const }] : []),
  ];
}

