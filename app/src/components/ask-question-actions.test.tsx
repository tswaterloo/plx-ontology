import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AskQuestionActions } from "./ask-question-actions";

afterEach(() => vi.restoreAllMocks());

describe("a question in the thread (12-09 walk: no way to copy or change and resend it)", () => {
  it("copies the question as asked and says so", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    render(<AskQuestionActions text="Which 5 suppliers?" onEdit={vi.fn()} />);
    fireEvent.click(screen.getByTestId("question-copy"));
    await waitFor(() => expect(screen.getByTestId("question-copy")).toHaveTextContent("Copied"));
    expect(writeText).toHaveBeenCalledWith("Which 5 suppliers?");
  });

  it("a copy the browser refuses says so, never a silent nothing", async () => {
    Object.defineProperty(navigator, "clipboard", { value: { writeText: vi.fn().mockRejectedValue(new Error("denied")) }, configurable: true });
    document.execCommand = vi.fn().mockReturnValue(false) as never;
    render(<AskQuestionActions text="q" onEdit={vi.fn()} />);
    fireEvent.click(screen.getByTestId("question-copy"));
    await waitFor(() => expect(screen.getByTestId("question-copy")).toHaveTextContent("Couldn't copy"));
  });

  it("Edit hands the question to the box to change and send again", () => {
    const onEdit = vi.fn();
    render(<AskQuestionActions text="Chart it by month" onEdit={onEdit} />);
    fireEvent.click(screen.getByTestId("question-edit"));
    expect(onEdit).toHaveBeenCalledWith("Chart it by month");
  });
});
