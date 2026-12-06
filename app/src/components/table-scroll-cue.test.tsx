import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { TableScrollCue } from "./table-scroll-cue";

function sized(scrollWidth: number, clientWidth: number) {
  const sw = vi.spyOn(HTMLElement.prototype, "scrollWidth", "get").mockReturnValue(scrollWidth);
  const cw = vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(clientWidth);
  return () => {
    sw.mockRestore();
    cw.mockRestore();
  };
}

describe("a table wider than its column", () => {
  it("shows an edge line on the cut side and a line that moves to the hidden columns", async () => {
    const restore = sized(1200, 800);
    try {
      render(<TableScrollCue testId="scroller"><table><tbody><tr><td>wide</td></tr></tbody></table></TableScrollCue>);
      expect(screen.getByTestId("table-scroll-fade")).toBeInTheDocument();
      const hint = screen.getByTestId("table-scroll-hint");
      expect(hint).toHaveTextContent("More columns: scroll right");
      const scroller = screen.getByTestId("scroller");
      const by = vi.fn();
      scroller.scrollBy = by as unknown as typeof scroller.scrollBy;
      await userEvent.setup().click(hint);
      expect(by).toHaveBeenCalledWith(expect.objectContaining({ left: 640 }));
      // scrolled to the end: the right fade goes and the line offers the way back
      act(() => {
        scroller.scrollLeft = 400;
        scroller.dispatchEvent(new Event("scroll"));
      });
      expect(screen.queryByTestId("table-scroll-fade")).toBeNull();
      expect(screen.getByTestId("table-scroll-hint")).toHaveTextContent("Back to the first columns");
    } finally {
      restore();
    }
  });

  it("says nothing when the whole table fits", () => {
    const restore = sized(800, 800);
    try {
      render(<TableScrollCue><table><tbody><tr><td>fits</td></tr></tbody></table></TableScrollCue>);
      expect(screen.queryByTestId("table-scroll-fade")).toBeNull();
      expect(screen.queryByTestId("table-scroll-hint")).toBeNull();
    } finally {
      restore();
    }
  });
});
