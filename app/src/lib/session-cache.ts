// Reads the browser keeps for the page's life (Today's /api/home, the late list) belong to
// the person signed in when they were read. Each cache registers how to drop itself; the
// auth layer drops them all when that person signs out or another signs in, so nothing read
// for one person is ever shown to the next in the same tab.

/** Why kept reads are dropped: `person` (signed out, the session ended, another person signed
 * in) or `reads` (the same person, but what was read may no longer be theirs to see as kept: a
 * refused session header or a moved permission door). A cache of reads forgets on both; work
 * the person has under way (a running Ask) is theirs and ends only with the person. */
export type ResetReason = "person" | "reads";

const resets = new Set<(reason: ResetReason) => void>();

/** Register how a module-level cache forgets what it holds. */
export function onSessionReset(reset: (reason: ResetReason) => void): () => void {
  resets.add(reset);
  return () => resets.delete(reset);
}

/** Drop every registered cache (default: sign-out, or a different person signed in). */
export function resetSessionCaches(reason: ResetReason = "person"): void {
  for (const reset of resets) reset(reason);
}
