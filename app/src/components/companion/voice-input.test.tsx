import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { VoiceInputButton, isVoiceShortcut, useVoiceInput } from "./voice-input";

class MockSpeechRecognition {
  static latest: MockSpeechRecognition | null = null;
  continuous = false;
  interimResults = false;
  lang = "en-US";
  onstart: (() => void) | null = null;
  onresult: ((e: unknown) => void) | null = null;
  onerror: ((e: unknown) => void) | null = null;
  onend: (() => void) | null = null;

  constructor() {
    MockSpeechRecognition.latest = this;
  }

  start() {
    this.onstart?.();
  }

  stop() {
    this.onend?.();
  }

  abort() {
    this.onend?.();
  }

  emitInterim(transcript: string) {
    this.onresult?.({
      resultIndex: 0,
      results: [{ isFinal: false, length: 1, 0: { transcript, confidence: 0.85 } }],
    });
  }

  emitFinal(transcript: string) {
    this.onresult?.({
      resultIndex: 0,
      results: [{ isFinal: true, length: 1, 0: { transcript, confidence: 0.95 } }],
    });
  }

  emitError(error: string) {
    this.onerror?.({ error });
  }
}

function setSpeechApis(std: unknown, webkit: unknown) {
  Object.defineProperty(window, "SpeechRecognition", {
    value: std,
    configurable: true,
    writable: true,
  });
  Object.defineProperty(window, "webkitSpeechRecognition", {
    value: webkit,
    configurable: true,
    writable: true,
  });
}

function VoiceHookHarness({
  onFinal,
  onInterim,
}: {
  onFinal?: (t: string) => void;
  onInterim?: (t: string) => void;
}) {
  const voice = useVoiceInput({ onFinal, onInterim });
  return (
    <div>
      <VoiceInputButton voice={voice} data-testid="harness-mic" />
      <span data-testid="harness-interim">{voice.interimTranscript}</span>
      <span data-testid="harness-listening">{voice.listening ? "yes" : "no"}</span>
    </div>
  );
}

beforeEach(() => {
  MockSpeechRecognition.latest = null;
  setSpeechApis(MockSpeechRecognition, undefined);
});

afterEach(() => {
  cleanup();
});

describe("voice-input hook, tactile mic button & Alt+V shortcut", () => {
  it("detects Alt+V on both standard keyboards and macOS (Option+V -> KeyV)", () => {
    expect(isVoiceShortcut({ altKey: true, key: "v" })).toBe(true);
    expect(isVoiceShortcut({ altKey: true, key: "V" })).toBe(true);
    expect(isVoiceShortcut({ altKey: true, key: "√", code: "KeyV" })).toBe(true);
    expect(isVoiceShortcut({ altKey: false, key: "v" })).toBe(false);
    expect(isVoiceShortcut({ altKey: true, ctrlKey: true, key: "v" })).toBe(false);
    expect(isVoiceShortcut({ altKey: true, metaKey: true, key: "v" })).toBe(false);
    expect(isVoiceShortcut({ altKey: true, shiftKey: true, key: "v" })).toBe(false);
  });

  it("handles start, live interim transcript, final transcript, and manual stop", () => {
    const onFinal = vi.fn();
    const onInterim = vi.fn();
    render(<VoiceHookHarness onFinal={onFinal} onInterim={onInterim} />);

    const btn = screen.getByTestId("harness-mic");
    expect(btn).toHaveAttribute("data-listening", "false");
    expect(btn).toHaveAttribute("data-unsupported", "false");
    expect(btn).not.toBeDisabled();

    // Start listening
    fireEvent.click(btn);
    expect(MockSpeechRecognition.latest).not.toBeNull();
    expect(btn).toHaveAttribute("data-listening", "true");
    expect(screen.getByTestId("harness-mic-pulse")).toBeTruthy();
    expect(screen.getByTestId("voice-input-waveform")).toBeTruthy();
    expect(screen.getByTestId("harness-listening")).toHaveTextContent("yes");

    // Interim transcript updates live
    act(() => {
      MockSpeechRecognition.latest!.emitInterim("check overdue purchase");
    });
    expect(onInterim).toHaveBeenCalledWith("check overdue purchase");
    expect(screen.getByTestId("harness-interim")).toHaveTextContent("check overdue purchase");

    // Final transcript fires callback and clears interim
    act(() => {
      MockSpeechRecognition.latest!.emitFinal("Check overdue purchase orders");
    });
    expect(onFinal).toHaveBeenCalledWith("Check overdue purchase orders");
    expect(screen.getByTestId("harness-interim")).toHaveTextContent("");

    // Clicking again stops cleanly
    fireEvent.click(btn);
    expect(btn).toHaveAttribute("data-listening", "false");
    expect(screen.getByTestId("harness-listening")).toHaveTextContent("no");
  });

  it("supports webkitSpeechRecognition when standard SpeechRecognition is absent", () => {
    setSpeechApis(undefined, MockSpeechRecognition);
    const onFinal = vi.fn();
    render(<VoiceInputButton onTranscript={onFinal} data-testid="webkit-mic" />);

    const btn = screen.getByTestId("webkit-mic");
    expect(btn).not.toBeDisabled();
    fireEvent.click(btn);
    act(() => {
      MockSpeechRecognition.latest!.emitFinal("Draft supplier follow up");
    });
    expect(onFinal).toHaveBeenCalledWith("Draft supplier follow up");
  });

  it("surfaces a clear, dismissible alert when microphone permission is denied", () => {
    render(<VoiceInputButton onTranscript={vi.fn()} data-testid="err-mic" />);

    fireEvent.click(screen.getByTestId("err-mic"));
    act(() => {
      MockSpeechRecognition.latest!.emitError("not-allowed");
    });

    const alert = screen.getByTestId("err-mic-error");
    expect(alert).toHaveAttribute("role", "alert");
    expect(alert.textContent).toMatch(/microphone access was blocked/i);
    expect(screen.getByTestId("err-mic")).toHaveAttribute("data-listening", "false");

    // Dismiss clears the error notice without breaking the button
    fireEvent.click(screen.getByRole("button", { name: "Dismiss voice notice" }));
    expect(screen.queryByTestId("err-mic-error")).toBeNull();
  });

  it("renders a disabled button with clear fallback tooltip when browser lacks SpeechRecognition", () => {
    setSpeechApis(undefined, undefined);
    render(<VoiceInputButton onTranscript={vi.fn()} data-testid="unsupported-mic" />);

    const btn = screen.getByTestId("unsupported-mic");
    expect(btn).toBeDisabled();
    expect(btn).toHaveAttribute("data-unsupported", "true");
    expect(btn.getAttribute("title")).toMatch(/unavailable in this browser/i);
  });
});
