// Browser SpeechRecognition (STT) and SpeechSynthesis (TTS) helpers.
// SSR-safe, zero external dependencies, graceful degradation when unsupported.

export interface SpeechRecognitionAlternativeLike {
  readonly transcript: string;
  readonly confidence: number;
}

export interface SpeechRecognitionResultLike {
  readonly isFinal: boolean;
  readonly length: number;
  [index: number]: SpeechRecognitionAlternativeLike;
}

export interface SpeechRecognitionResultListLike {
  readonly length: number;
  [index: number]: SpeechRecognitionResultLike;
}

export interface SpeechRecognitionEventLike {
  readonly resultIndex: number;
  readonly results: SpeechRecognitionResultListLike;
}

export interface SpeechRecognitionErrorEventLike {
  readonly error: string;
  readonly message?: string;
}

export interface SpeechRecognitionLike {
  lang: string;
  continuous: boolean;
  interimResults: boolean;
  maxAlternatives?: number;
  onstart: (() => void) | null;
  onend: (() => void) | null;
  onerror: ((event: SpeechRecognitionErrorEventLike) => void) | null;
  onresult: ((event: SpeechRecognitionEventLike) => void) | null;
  start(): void;
  stop(): void;
  abort(): void;
}

export type SpeechRecognitionCtor = new () => SpeechRecognitionLike;

type WindowWithSpeech = Window & {
  SpeechRecognition?: SpeechRecognitionCtor;
  webkitSpeechRecognition?: SpeechRecognitionCtor;
};

export type VoiceErrorCode =
  | "unsupported"
  | "permission-denied"
  | "no-speech"
  | "audio-capture"
  | "network"
  | "aborted"
  | "unknown";

export interface VoiceError {
  code: VoiceErrorCode;
  message: string;
  raw?: string;
}

export interface VoiceTranscriptUpdate {
  finalText: string;
  interimText: string;
  combined: string;
}

export interface VoiceSessionOptions {
  lang?: string;
  continuous?: boolean;
  interimResults?: boolean;
  onStart?: () => void;
  onInterim?: (transcript: string) => void;
  onFinal?: (transcript: string) => void;
  onTranscript?: (update: VoiceTranscriptUpdate) => void;
  onError?: (error: VoiceError) => void;
  onEnd?: () => void;
}

export interface VoiceSession {
  start(): boolean;
  stop(): void;
  abort(): void;
  isListening(): boolean;
}

/** Return the browser's SpeechRecognition constructor, or null if unsupported / SSR. */
export function getSpeechRecognitionConstructor(): SpeechRecognitionCtor | null {
  if (typeof window === "undefined") return null;
  const w = window as WindowWithSpeech;
  return w.SpeechRecognition ?? w.webkitSpeechRecognition ?? null;
}

/** True when browser SpeechRecognition (or webkitSpeechRecognition) is available. */
export function isSpeechRecognitionSupported(): boolean {
  return getSpeechRecognitionConstructor() !== null;
}

/** Map a raw SpeechRecognition error string to a structured, user-friendly VoiceError. */
export function mapSpeechRecognitionError(rawError: string): VoiceError {
  const normalized = (rawError || "").trim().toLowerCase();
  if (normalized === "not-allowed" || normalized === "service-not-allowed") {
    return {
      code: "permission-denied",
      message: "Microphone access was blocked. Allow microphone permission in your browser settings to speak.",
      raw: rawError,
    };
  }
  if (normalized === "audio-capture") {
    return {
      code: "audio-capture",
      message: "No microphone was found. Connect or enable a microphone and try again.",
      raw: rawError,
    };
  }
  if (normalized === "no-speech") {
    return {
      code: "no-speech",
      message: "No speech detected. Tap the microphone and try speaking again.",
      raw: rawError,
    };
  }
  if (normalized === "network") {
    return {
      code: "network",
      message: "Voice recognition hit a network error. Check your connection and try again.",
      raw: rawError,
    };
  }
  if (normalized === "aborted") {
    return {
      code: "aborted",
      message: "Voice input stopped.",
      raw: rawError,
    };
  }
  return {
    code: "unknown",
    message: "Voice input couldn't start. Please try again.",
    raw: rawError,
  };
}

/**
 * Create a managed SpeechRecognition session with interim + final transcripts,
 * clean stop/abort lifecycle, and graceful error handling.
 */
export function createVoiceSession(options: VoiceSessionOptions = {}): VoiceSession {
  let recognition: SpeechRecognitionLike | null = null;
  let listening = false;
  let intentionalAbort = false;
  let accumulatedFinal = "";

  const detach = (rec: SpeechRecognitionLike | null) => {
    if (!rec) return;
    rec.onstart = null;
    rec.onresult = null;
    rec.onerror = null;
    rec.onend = null;
  };

  return {
    isListening() {
      return listening;
    },

    start() {
      if (listening) return true;
      const Ctor = getSpeechRecognitionConstructor();
      if (!Ctor) {
        options.onError?.({
          code: "unsupported",
          message: "Voice input is not supported in this browser. Try Chrome, Edge, or Safari.",
        });
        return false;
      }

      intentionalAbort = false;
      accumulatedFinal = "";
      const rec = new Ctor();
      rec.lang = options.lang ?? "en-US";
      rec.continuous = options.continuous ?? false;
      rec.interimResults = options.interimResults ?? true;
      recognition = rec;

      rec.onstart = () => {
        listening = true;
        options.onStart?.();
      };

      rec.onresult = (event) => {
        let newFinalChunk = "";
        let interimText = "";
        const startIdx = Math.max(0, event.resultIndex ?? 0);
        for (let i = startIdx; i < event.results.length; i += 1) {
          const result = event.results[i];
          const alt = result?.[0];
          if (!alt?.transcript) continue;
          if (result.isFinal) {
            newFinalChunk += alt.transcript;
          } else {
            interimText += alt.transcript;
          }
        }

        const cleanFinalChunk = newFinalChunk.trim();
        const cleanInterim = interimText.trim();

        if (cleanFinalChunk) {
          accumulatedFinal = accumulatedFinal ? `${accumulatedFinal} ${cleanFinalChunk}` : cleanFinalChunk;
          options.onFinal?.(cleanFinalChunk);
        }
        options.onInterim?.(cleanInterim);

        const combined = [accumulatedFinal, cleanInterim].filter(Boolean).join(" ").trim();
        options.onTranscript?.({
          finalText: accumulatedFinal,
          interimText: cleanInterim,
          combined,
        });
      };

      rec.onerror = (event) => {
        if (intentionalAbort && event.error === "aborted") {
          return;
        }
        const err = mapSpeechRecognitionError(event.error);
        if (err.code !== "no-speech") {
          listening = false;
        }
        options.onError?.(err);
      };

      rec.onend = () => {
        const wasActive = listening || recognition === rec;
        listening = false;
        detach(rec);
        if (recognition === rec) {
          recognition = null;
        }
        if (wasActive) {
          options.onEnd?.();
        }
      };

      try {
        rec.start();
        listening = true;
        return true;
      } catch (err) {
        listening = false;
        detach(rec);
        recognition = null;
        options.onError?.({
          code: "unknown",
          message: err instanceof Error && err.message ? err.message : "Voice input couldn't start.",
        });
        return false;
      }
    },

    stop() {
      if (!recognition) {
        listening = false;
        return;
      }
      try {
        recognition.stop();
      } catch {
        listening = false;
      }
    },

    abort() {
      intentionalAbort = true;
      const rec = recognition;
      recognition = null;
      listening = false;
      if (!rec) return;
      detach(rec);
      try {
        rec.abort();
      } catch {
        // Ignore browser errors when aborting an already-closed recognizer
      }
    },
  };
}

/** True when browser Text-to-Speech (window.speechSynthesis) is available. */
export function isSpeechSynthesisSupported(): boolean {
  return (
    typeof window !== "undefined" &&
    "speechSynthesis" in window &&
    typeof window.speechSynthesis?.speak === "function" &&
    typeof SpeechSynthesisUtterance !== "undefined"
  );
}

/**
 * Strip markdown formatting, fenced code blocks, raw URLs, and table chrome
 * so answers sound natural when read aloud via SpeechSynthesis.
 */
export function cleanTextForSpeech(raw: string): string {
  if (!raw) return "";
  let text = raw.replace(/\r\n?/g, "\n");
  // Remove fenced code blocks completely
  text = text.replace(/```[\s\S]*?```/g, " ");
  // Remove markdown images, keeping alt text if meaningful
  text = text.replace(/!\[([^\]]*)\]\([^)]*\)/g, (_m, alt: string) => (alt.trim() ? ` ${alt.trim()} ` : " "));
  // Replace markdown links [label](url) with just label
  text = text.replace(/\[([^\]]+)\]\([^)]*\)/g, "$1");
  // Remove raw http(s) and www URLs
  text = text.replace(/\bhttps?:\/\/[^\s)<>]+/gi, " ");
  text = text.replace(/\bwww\.[^\s)<>]+/gi, " ");
  // Remove markdown table separator rows (e.g. | --- | ---: |)
  text = text.replace(/^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$/gm, " ");
  // Replace table pipes with commas for natural pauses
  text = text.replace(/\s*\|\s*/g, ", ");
  // Remove horizontal rules
  text = text.replace(/^\s*([-*_])\1{2,}\s*$/gm, " ");
  // Strip heading prefixes, blockquotes, and list markers
  text = text.replace(/^\s{0,3}#{1,6}\s+/gm, "");
  text = text.replace(/^\s*>\s?/gm, "");
  text = text.replace(/^\s*(?:[-*•+]|\d+[.)])\s+/gm, "");
  // Strip inline code backticks, bold, italic, strikethrough
  text = text.replace(/`([^`]+)`/g, "$1");
  text = text.replace(/(\*\*|__|~~)(.*?)\1/g, "$2");
  text = text.replace(/(?<!\w)\*([^*\n]+)\*(?!\w)/g, "$1");
  text = text.replace(/(?<!\w)_([^_\n]+)_(?!\w)/g, "$1");
  // Remove server unverified annotations
  text = text.replace(/\s*\(unverified\)/gi, "");
  // Turn line breaks into clean pauses and collapse whitespace
  text = text
    .split("\n")
    .map((line) => line.replace(/^,\s*|\s*,$/g, "").trim())
    .filter(Boolean)
    .join(". ");
  // Clean up duplicate punctuation & spaces
  text = text
    .replace(/([.!?])\s*\./g, "$1")
    .replace(/,\s*,+/g, ", ")
    .replace(/\s+/g, " ")
    .trim();
  return text;
}

export interface SpeakOptions {
  lang?: string;
  rate?: number;
  pitch?: number;
  volume?: number;
  onStart?: () => void;
  onEnd?: () => void;
  onError?: (reason: string) => void;
}

/** Speak cleaned text aloud using browser SpeechSynthesis. Cancels any prior speech first. */
export function speakText(text: string, options: SpeakOptions = {}): boolean {
  if (!isSpeechSynthesisSupported()) return false;
  const cleaned = cleanTextForSpeech(text);
  if (!cleaned) return false;
  try {
    window.speechSynthesis.cancel();
    const utterance = new SpeechSynthesisUtterance(cleaned);
    utterance.lang = options.lang ?? "en-US";
    if (typeof options.rate === "number") utterance.rate = options.rate;
    if (typeof options.pitch === "number") utterance.pitch = options.pitch;
    if (typeof options.volume === "number") utterance.volume = options.volume;
    utterance.onstart = () => options.onStart?.();
    utterance.onend = () => options.onEnd?.();
    utterance.onerror = (ev) => {
      const reason = typeof (ev as { error?: string })?.error === "string" ? (ev as { error: string }).error : "speech-error";
      options.onError?.(reason);
    };
    window.speechSynthesis.speak(utterance);
    return true;
  } catch (err) {
    options.onError?.(err instanceof Error ? err.message : "speech-error");
    return false;
  }
}

/** Stop any active SpeechSynthesis playback. */
export function stopSpeaking(): void {
  if (!isSpeechSynthesisSupported()) return;
  try {
    window.speechSynthesis.cancel();
  } catch {
    // Ignore browser speechSynthesis errors
  }
}

/** True when SpeechSynthesis is currently speaking. */
export function isSpeaking(): boolean {
  if (!isSpeechSynthesisSupported()) return false;
  return Boolean(window.speechSynthesis.speaking);
}
