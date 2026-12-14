import { describe, expect, it } from "vitest";
import { followTarget, followTargetOf } from "./ask-scroll";

describe("following a streaming answer (12-09 walk: the question scrolled away before a word came)", () => {
  // a 650 px thread; the newest question starts at 4000 and keeps empty room under it; the
  // page keeps 24 px above a question and 24 px under the last line
  const page = { turnTop: 4000, clientHeight: 650, scrollHeight: 4000 + 650 + 176, top: 24, bottom: 24 };
  it("holds the new question at the top while its answer fits below it, never the empty room's bottom", () => {
    expect(followTarget({ ...page, contentEnd: 4120 })).toBe(3976);
    expect(followTarget({ ...page, contentEnd: 4600 })).toBe(3976);
  });
  it("keeps the answer's last line above the composer once it outgrows the screen, never past the end", () => {
    expect(followTarget({ ...page, contentEnd: 4700 })).toBe(4074);
    expect(followTarget({ ...page, contentEnd: 9000 })).toBe(page.scrollHeight - page.clientHeight);
    // a thread shorter than the screen does not move
    expect(followTarget({ turnTop: 10, contentEnd: 200, clientHeight: 650, scrollHeight: 650 })).toBe(0);
  });
  it("reads the turn's children (never its min-height) and the page's own margins", () => {
    const scroller = document.createElement("div");
    const turn = document.createElement("section");
    const q = document.createElement("div");
    const a = document.createElement("div");
    turn.append(q, a);
    scroller.append(turn);
    document.body.append(scroller);
    const rect = (top: number, bottom: number) => ({ top, bottom, left: 0, right: 0, width: 0, height: bottom - top, x: 0, y: top, toJSON: () => ({}) });
    Object.defineProperty(scroller, "scrollHeight", { value: 5000 });
    Object.defineProperty(scroller, "clientHeight", { value: 650 });
    scroller.scrollTop = 0;
    scroller.getBoundingClientRect = () => rect(0, 650);
    // the turn's own box runs to 5000 (its min-height); what it holds ends at 4200 (4600 below)
    turn.getBoundingClientRect = () => rect(4000, 5000);
    q.getBoundingClientRect = () => rect(4000, 4060);
    a.getBoundingClientRect = () => rect(4070, 4200);
    turn.style.scrollMarginTop = "96px";
    expect(followTargetOf(scroller, turn)).toBe(3904);
    a.getBoundingClientRect = () => rect(4070, 4600);
    // outgrown: the last line 24 px above the bottom, never the room under the turn
    expect(followTargetOf(scroller, turn)).toBe(3974);
    expect(followTargetOf(scroller, null)).toBe(4350);
    scroller.remove();
  });
});
