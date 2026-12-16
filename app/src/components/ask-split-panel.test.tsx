import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { AskSplitPanel, SPLIT_MAX, SPLIT_MIN, clampSplit } from "./ask-split-panel";

describe("the file panel beside the conversation", () => {
  beforeEach(() => window.localStorage.clear());

  it("shows the file beside the chat and is resized from the keyboard, within bounds, remembered", () => {
    render(<AskSplitPanel title="growth.html"><p>the file</p></AskSplitPanel>);
    const panel = screen.getByTestId("ask-split-panel");
    expect(panel).toHaveAccessibleName("File: growth.html");
    expect(screen.getByText("the file")).toBeTruthy();
    const handle = screen.getByRole("separator", { name: "Resize the file panel" });
    const start = Number(handle.getAttribute("aria-valuenow"));
    fireEvent.keyDown(handle, { key: "ArrowLeft" });
    expect(Number(handle.getAttribute("aria-valuenow"))).toBe(start + 2);
    expect(panel.style.width).toBe(`${start + 2}%`);
    fireEvent.keyDown(handle, { key: "Home" });
    expect(Number(handle.getAttribute("aria-valuenow"))).toBe(SPLIT_MAX);
    fireEvent.keyDown(handle, { key: "End" });
    fireEvent.keyDown(handle, { key: "ArrowRight" });
    expect(Number(handle.getAttribute("aria-valuenow"))).toBe(SPLIT_MIN);
    expect(window.localStorage.getItem("plx.ask.split-width")).toBe(String(SPLIT_MIN));
  });

  it("opens at the width the person left it, and a stored value out of bounds is held to them", () => {
    window.localStorage.setItem("plx.ask.split-width", "40");
    const { unmount } = render(<AskSplitPanel title="a"><p>x</p></AskSplitPanel>);
    expect(screen.getByTestId("ask-split-panel").style.width).toBe("40%");
    unmount();
    window.localStorage.setItem("plx.ask.split-width", "99");
    render(<AskSplitPanel title="a"><p>x</p></AskSplitPanel>);
    expect(screen.getByTestId("ask-split-panel").style.width).toBe(`${SPLIT_MAX}%`);
    expect(clampSplit(Number.NaN)).toBeGreaterThanOrEqual(SPLIT_MIN);
    expect(clampSplit(-5)).toBe(SPLIT_MIN);
  });
});
