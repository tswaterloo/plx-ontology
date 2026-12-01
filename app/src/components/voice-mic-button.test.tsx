import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { VoiceMicButton } from "./voice-mic-button";
import type {
  SpeechRecognitionErrorEventLike,
  SpeechRecognitionEventLike,
  SpeechRecognitionLike,
} from "@/lib/voice";

class MockRecognition implements SpeechRecognitionLike {
  static latest: MockRecognition | null = null;
  lang = "en-US";
  continuous = false;
  interimResults = true;
  onstart: (() => void) | null = null;
  onend: (() => void) | null = null;
  onerror: ((event: SpeechRecognitionErrorEventLike) => void) | null = null;
  onresult: ((event: SpeechRecognitionEventLike) => void) | null = null;
  stopped = false;
  aborted = false;

  constructor() {
    MockRecognition.latest = this;
  }

  start() {
    this.onstart?.();
  }

  stop() {
    this.stopped = true;
    this.onend?.();
  }

  abort() {
    this.aborted = true;
    this.onend?.();
  }

  emit(transcript: string, isFinal: boolean) {
    this.onresult?.({
      resultIndex: 0,
      results: {
        length: 1,
        0: { isFinal, length: 1, 0: { transcript, confidence: 0.9 } },
      },
    });
  }

  emitError(error: string) {
    this.onerror?.({ error });
  }
}

describe("VoiceMicButton", () => {
  beforeEach(() => {
    MockRecognition.latest = null;
    delete (window as unknown as Record<string, unknown>).SpeechRecognition;
    delete (window as unknown as Record<string, unknown>).webkitSpeechRecognition;
  });

  afterEach(() => {
    delete (window as unknown as Record<string, unknown>).SpeechRecognition;
    delete (window as unknown as Record<string, unknown>).webkitSpeechRecognition;
  });

  it("renders disabled with clear tooltip when SpeechRecognition is unsupported", () => {
    render(<VoiceMicButton onTranscript={vi.fn()} />);
    const btn = screen.getByTestId("voice-mic-btn");
    expect(btn).toBeDisabled();
    expect(btn.getAttribute("title")).toContain("not supported");
  });

  it("hides completely when unsupported and hideWhenUnsupported is true", () => {
    const { container } = render(<VoiceMicButton onTranscript={vi.fn()} hideWhenUnsupported />);
    expect(container.firstChild).toBeNull();
  });

  it("toggles listening, shows 4-bar waveform, and emits interim + final transcripts", () => {
    (window as unknown as Record<string, unknown>).SpeechRecognition = MockRecognition;
    const onTranscript = vi.fn();
    const onInterim = vi.fn();
    render(<VoiceMicButton onTranscript={onTranscript} onInterim={onInterim} variant="pill" />);

    const btn = screen.getByTestId("voice-mic-btn");
    expect(btn).not.toBeDisabled();
    expect(btn).toHaveAttribute("aria-pressed", "false");

    fireEvent.click(btn);
    expect(btn).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByTestId("voice-waveform")).toBeInTheDocument();

    act(() => {
      MockRecognition.latest?.emit("late purchase", false);
    });
    expect(onInterim).toHaveBeenCalledWith("late purchase");

    act(() => {
      MockRecognition.latest?.emit("late purchase orders", true);
    });
    expect(onTranscript).toHaveBeenCalledWith("late purchase orders");

    fireEvent.click(btn);
    expect(MockRecognition.latest?.stopped).toBe(true);
    expect(btn).toHaveAttribute("aria-pressed", "false");
  });

  it("displays an accessible alert when microphone permission is denied", () => {
    (window as unknown as Record<string, unknown>).SpeechRecognition = MockRecognition;
    const onError = vi.fn();
    render(<VoiceMicButton onTranscript={vi.fn()} onError={onError} />);

    fireEvent.click(screen.getByTestId("voice-mic-btn"));
    act(() => {
      MockRecognition.latest?.emitError("not-allowed");
    });

    expect(onError).toHaveBeenCalledWith(expect.objectContaining({ code: "permission-denied" }));
    expect(screen.getByRole("alert")).toHaveTextContent(/microphone/i);
  });
});
