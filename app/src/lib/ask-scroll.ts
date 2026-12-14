/** Where a thread following a streaming answer scrolls to: the newest question held at the
 * top while its answer fits below it, then the answer's own last line kept in view as it
 * grows. Never the bottom of the empty room the newest turn keeps under it (12-09 walk: the
 * follow went to the very bottom, so the question scrolled away before a word was written).
 * All in the scroller's own coordinates (px from its content top). ``top`` is the room the
 * question keeps above it (the turn's scroll margin, under the page header); ``bottom`` the
 * room kept under the last line (the composer sits below the scroller, never over it). */
export function followTarget(p: {
  turnTop: number;
  contentEnd: number;
  clientHeight: number;
  scrollHeight: number;
  top?: number;
  bottom?: number;
}): number {
  const max = Math.max(0, p.scrollHeight - p.clientHeight);
  const keepQuestion = p.turnTop - (p.top ?? 0);
  const keepEnd = p.contentEnd + (p.bottom ?? LAST_LINE_ROOM) - p.clientHeight;
  return Math.min(max, Math.max(0, keepQuestion, keepEnd));
}

/** Breathing room under the answer's last line while it is followed (px). */
export const LAST_LINE_ROOM = 24;

const px = (v: string | null | undefined) => {
  const n = Number.parseFloat(v ?? "");
  return Number.isFinite(n) ? n : 0;
};

/** ``followTarget``'s inputs read from the page: the newest turn's top and the bottom of what
 * it holds (its children, never its own min-height), with the turn's own scroll margin (the
 * same place a scroll to the turn puts it). With no turn, the bottom of the thread. */
export function followTargetOf(scroller: HTMLElement, turn: HTMLElement | null): number {
  const { scrollHeight, clientHeight, scrollTop } = scroller;
  if (!turn) return Math.max(0, scrollHeight - clientHeight);
  const base = scroller.getBoundingClientRect().top - scrollTop;
  const turnTop = turn.getBoundingClientRect().top - base;
  let end = turnTop;
  for (const child of Array.from(turn.children)) end = Math.max(end, child.getBoundingClientRect().bottom - base);
  const style = typeof window !== "undefined" && window.getComputedStyle ? window.getComputedStyle : null;
  return followTarget({
    turnTop,
    contentEnd: end,
    clientHeight,
    scrollHeight,
    top: style ? px(style(turn).scrollMarginTop) : 0,
  });
}
