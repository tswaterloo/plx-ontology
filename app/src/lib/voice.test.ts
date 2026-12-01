import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanTextForSpeech,
  createVoiceSession,
  isSpeechRecognitionSupported,
  isSpeechSynthesisSupported,
  mapSpeechRecognitionError,
  speakText,
  stopSpeaking,
  type SpeechRecognitionErrorEventLike,
  type SpeechRecognitionEventLike,
  type SpeechRecognitionLike,
} from "./voice";

class FakeSpeechRecognition implements SpeechRecognitionLike {
  static instances: FakeSpeechRecognition[] = [];
  lang = "en-US";
  continuous = false;
  interimResults = true;
  onstart: (() => void) | null = null;
  onend: (() => void) | null = null;
  onerror: ((event: SpeechRecognitionErrorEventLike) => void) | null = null;
  onresult: ((event: SpeechRecognitionEventLike) => void) | null = null;
  started = false;
  stopped = false;
  aborted = false;

  constructor() {
    FakeSpeechRecognition.instances.push(this);
  }

  start() {
    this.started = true;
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

  emitResult(transcript: string, isFinal: boolean) {
    const result = {
      isFinal,
      length: 1,
      0: { transcript, confidence: 0.95 },
    };
    this.onresult?.({
      resultIndex: 0,
      results: {
        length: 1,
        0: result,
      },
    });
  }

  emitError(error: string) {
    this.onerror?.({ error });
  }
}

class FakeUtterance {
  text: string;
  lang = "en-US";
  rate = 1;
  pitch = 1;
  volume = 1;
  onstart: (() => void) | null = null;
  onend: (() => void) | null = null;
  onerror: ((ev: { error?: string }) => void) | null = null;
  constructor(text: string) {
    this.text = text;
  }
}

describe("voice.ts", () => {
  beforeEach(() => {
    FakeSpeechRecognition.instances = [];
    delete (window as unknown as Record<string, unknown>).SpeechRecognition;
    delete (window as unknown as Record<string, unknown>).webkitSpeechRecognition;
  });

  afterEach(() => {
    vi.restoreAllMocks();
    delete (window as unknown as Record<string, unknown>).SpeechRecognition;
    delete (window as unknown as Record<string, unknown>).webkitSpeechRecognition;
  });

  describe("SpeechRecognition detection and error mapping", () => {
    it("detects unsupported vs webkitSpeechRecognition vs SpeechRecognition", () => {
      expect(isSpeechRecognitionSupported()).toBe(false);
      (window as unknown as Record<string, unknown>).webkitSpeechRecognition = FakeSpeechRecognition;
      expect(isSpeechRecognitionSupported()).toBe(true);
      delete (window as unknown as Record<string, unknown>).webkitSpeechRecognition;
      (window as unknown as Record<string, unknown>).SpeechRecognition = FakeSpeechRecognition;
      expect(isSpeechRecognitionSupported()).toBe(true);
    });

    it("maps permission-denied and other errors to clear user messages", () => {
      const denied = mapSpeechRecognitionError("not-allowed");
      expect(denied.code).toBe("permission-denied");
      expect(denied.message.toLowerCase()).toContain("microphone");

      const noMic = mapSpeechRecognitionError("audio-capture");
      expect(noMic.code).toBe("audio-capture");

      const noSpeech = mapSpeechRecognitionError("no-speech");
      expect(noSpeech.code).toBe("no-speech");

      const unknown = mapSpeechRecognitionError("weird-error");
      expect(unknown.code).toBe("unknown");
    });
  });

  describe("createVoiceSession", () => {
    it("reports unsupported error cleanly when SpeechRecognition is missing", () => {
      const onError = vi.fn();
      const session = createVoiceSession({ onError });
      expect(session.start()).toBe(false);
      expect(session.isListening()).toBe(false);
      expect(onError).toHaveBeenCalledWith(expect.objectContaining({ code: "unsupported" }));
    });

    it("streams interim and final transcripts and cleans up on stop", () => {
      (window as unknown as Record<string, unknown>).SpeechRecognition = FakeSpeechRecognition;
      const onStart = vi.fn();
      const onInterim = vi.fn();
      const onFinal = vi.fn();
      const onTranscript = vi.fn();
      const onEnd = vi.fn();

      const session = createVoiceSession({
        continuous: true,
        onStart,
        onInterim,
        onFinal,
        onTranscript,
        onEnd,
      });

      expect(session.start()).toBe(true);
      expect(session.isListening()).toBe(true);
      expect(onStart).toHaveBeenCalledTimes(1);

      const rec = FakeSpeechRecognition.instances[0];
      expect(rec.continuous).toBe(true);
      expect(rec.interimResults).toBe(true);

      rec.emitResult("show late", false);
      expect(onInterim).toHaveBeenCalledWith("show late");
      expect(onTranscript).toHaveBeenLastCalledWith({
        finalText: "",
        interimText: "show late",
        combined: "show late",
      });

      rec.emitResult("show late purchase orders", true);
      expect(onFinal).toHaveBeenCalledWith("show late purchase orders");
      expect(onTranscript).toHaveBeenLastCalledWith({
        finalText: "show late purchase orders",
        interimText: "",
        combined: "show late purchase orders",
      });

      session.stop();
      expect(rec.stopped).toBe(true);
      expect(session.isListening()).toBe(false);
      expect(onEnd).toHaveBeenCalledTimes(1);
    });

    it("suppresses spurious aborted error when abort() is called intentionally", () => {
      (window as unknown as Record<string, unknown>).SpeechRecognition = FakeSpeechRecognition;
      const onError = vi.fn();
      const session = createVoiceSession({ onError });
      session.start();
      const rec = FakeSpeechRecognition.instances[0];
      session.abort();
      rec.emitError("aborted");
      expect(rec.aborted).toBe(true);
      expect(onError).not.toHaveBeenCalled();
    });
  });

  describe("cleanTextForSpeech & TTS", () => {
    it("strips markdown symbols, code blocks, links, and raw URLs", () => {
      const md = [
        "## Late PO Summary",
        "",
        "- **PO-106001** is overdue by `5 days` — see [Portal](https://example.com/po/106001).",
        "- Details at https://internal.example.org/docs/abc?x=1",
        "",
        "```sql",
        "SELECT * FROM purchase_orders;",
        "```",
        "",
        "| PO | Days |",
        "| --- | --- |",
        "| PO-106001 | 5 |",
      ].join("\n");

      const cleaned = cleanTextForSpeech(md);
      expect(cleaned).not.toContain("##");
      expect(cleaned).not.toContain("**");
      expect(cleaned).not.toContain("`");
      expect(cleaned).not.toContain("https://");
      expect(cleaned).not.toContain("SELECT *");
      expect(cleaned).not.toContain("|");
      expect(cleaned).toContain("Late PO Summary");
      expect(cleaned).toContain("PO-106001 is overdue by 5 days");
      expect(cleaned).toContain("Portal");
    });

    it("speaks cleaned text and stops via speechSynthesis", () => {
      const speak = vi.fn();
      const cancel = vi.fn();
      Object.defineProperty(window, "speechSynthesis", {
        configurable: true,
        value: { speak, cancel, speaking: false },
      });
      vi.stubGlobal("SpeechSynthesisUtterance", FakeUtterance);

      expect(isSpeechSynthesisSupported()).toBe(true);
      const ok = speakText("**Hello** from `Petra` https://petra.example.com");
      expect(ok).toBe(true);
      expect(cancel).toHaveBeenCalledTimes(1);
      expect(speak).toHaveBeenCalledTimes(1);
      const utt = speak.mock.calls[0][0] as FakeUtterance;
      expect(utt.text).toBe("Hello from Petra");

      stopSpeaking();
      expect(cancel).toHaveBeenCalledTimes(2);
    });
  });
});
