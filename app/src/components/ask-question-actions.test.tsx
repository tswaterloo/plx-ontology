import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AskQuestionActions, QuestionEditor } from "./ask-question-actions";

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

  it("Edit opens the question for editing where it stands; none while an answer runs", () => {
    const onEdit = vi.fn();
    const { rerender } = render(<AskQuestionActions text="Chart it by month" onEdit={onEdit} />);
    fireEvent.click(screen.getByTestId("question-edit"));
    expect(onEdit).toHaveBeenCalledTimes(1);
    rerender(<AskQuestionActions text="Chart it by month" />);
    expect(screen.queryByTestId("question-edit")).toBeNull();
  });
});

// 12-15: Edit put the question in the composer, where it stayed as a draft across reloads
describe("editing a question in place", () => {
  it("sends the changed question (button or Enter) and nothing else; Cancel or Esc puts it back", () => {
    const onSave = vi.fn();
    const onCancel = vi.fn();
    render(<QuestionEditor text="Chart it by month" onSave={onSave} onCancel={onCancel} />);
    const box = screen.getByRole("textbox", { name: "Edit your question" }) as HTMLTextAreaElement;
    expect(box.value).toBe("Chart it by month");
    expect(document.activeElement).toBe(box);
    fireEvent.change(box, { target: { value: "Chart it by week " } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(onSave).toHaveBeenLastCalledWith("Chart it by week");
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onSave).toHaveBeenCalledTimes(2);
    fireEvent.keyDown(box, { key: "Enter", shiftKey: true });
    expect(onSave).toHaveBeenCalledTimes(2);
    fireEvent.keyDown(box, { key: "Escape" });
    expect(onCancel).toHaveBeenCalledTimes(1);
    fireEvent.change(box, { target: { value: "   " } });
    expect(screen.getByRole("button", { name: "Send" })).toBeDisabled();
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onSave).toHaveBeenCalledTimes(2);
  });
});
