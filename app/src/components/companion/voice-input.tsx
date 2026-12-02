"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { X } from "@/lib/icons";
import { cn } from "@/lib/cn";
import {
  createVoiceSession,
  isSpeechRecognitionSupported,
  type VoiceError,
  type VoiceSession,
} from "@/lib/voice";

export interface UseVoiceInputOptions {
  /** Called when a finalized spoken segment is recognized. */
  onFinal?: (transcript: string) => void;
  /** Called with live interim transcript while speaking. */
  onInterim?: (interim: string) => void;
  /** Called when recognition reports an error (excluding intentional abort). */
  onError?: (error: VoiceError) => void;
  /** Keep listening across pauses until manually stopped (default false). */
  continuous?: boolean;
  /** BCP-47 language tag (default "en-US"). */
  lang?: string;
  /** Prevent starting recognition while disabled. */
  disabled?: boolean;
}

export interface UseVoiceInputResult {
  /** True when the browser exposes SpeechRecognition or webkitSpeechRecognition. */
  supported: boolean;
  /** True while actively capturing speech. */
  listening: boolean;
  /** Live partial transcript before finalization. */
  interimTranscript: string;
  /** Most recent non-aborted recognition error, if any. */
  error: VoiceError | null;
  /** Start speech capture. Returns true if recognition began. */
  start: () => boolean;
  /** Stop active speech capture gracefully. */
  stop: () => void;
  /** Toggle listening on/off. */
  toggle: () => void;
  /** Clear any visible error banner. */
  clearError: () => void;
}

/** Pure: detect Alt+V shortcut (works on macOS where Alt+V produces "√" via KeyboardEvent.code). */
export function isVoiceShortcut(e: {
  altKey?: boolean;
  metaKey?: boolean;
  ctrlKey?: boolean;
  shiftKey?: boolean;
  key?: string;
  code?: string;
}): boolean {
  if (!e.altKey || e.metaKey || e.ctrlKey || e.shiftKey) return false;
  const key = (e.key ?? "").toLowerCase();
  const code = e.code ?? "";
  return key === "v" || code === "KeyV";
}

/**
 * Reusable React hook wrapping browser SpeechRecognition / webkitSpeechRecognition
 * with live interim transcripts, clean error recovery, and SSR-safe support detection.
 */
export function useVoiceInput({
  onFinal,
  onInterim,
  onError,
  continuous = false,
  lang = "en-US",
  disabled = false,
}: UseVoiceInputOptions = {}): UseVoiceInputResult {
  const [supported, setSupported] = useState<boolean>(false);
  const [listening, setListening] = useState<boolean>(false);
  const [interimTranscript, setInterimTranscript] = useState<string>("");
  const [error, setError] = useState<VoiceError | null>(null);

  const sessionRef = useRef<VoiceSession | null>(null);
  const onFinalRef = useRef(onFinal);
  const onInterimRef = useRef(onInterim);
  const onErrorRef = useRef(onError);
  onFinalRef.current = onFinal;
  onInterimRef.current = onInterim;
  onErrorRef.current = onError;

  useEffect(() => {
    setSupported(isSpeechRecognitionSupported());
    return () => {
      sessionRef.current?.abort();
      sessionRef.current = null;
    };
  }, []);

  const clearError = useCallback(() => {
    setError(null);
  }, []);

  const stop = useCallback(() => {
    if (sessionRef.current) {
      sessionRef.current.stop();
    } else {
      setListening(false);
      setInterimTranscript("");
    }
  }, []);

  const start = useCallback((): boolean => {
    if (disabled) return false;
    if (listening && sessionRef.current) return true;

    const currentlySupported = isSpeechRecognitionSupported();
    setSupported(currentlySupported);
    if (!currentlySupported) {
      const unsupportedErr: VoiceError = {
        code: "unsupported",
        message: "Voice input is unavailable in this browser. Type your prompt or use Chrome, Edge, or Safari.",
      };
      setError(unsupportedErr);
      onErrorRef.current?.(unsupportedErr);
      return false;
    }

    setError(null);
    sessionRef.current?.abort();

    const session = createVoiceSession({
      continuous,
      lang,
      interimResults: true,
      onStart: () => {
        setListening(true);
      },
      onInterim: (interim) => {
        setInterimTranscript(interim);
        onInterimRef.current?.(interim);
      },
      onFinal: (finalChunk) => {
        setInterimTranscript("");
        onInterimRef.current?.("");
        onFinalRef.current?.(finalChunk);
      },
      onError: (err) => {
        setListening(false);
        setInterimTranscript("");
        onInterimRef.current?.("");
        if (err.code !== "aborted") {
          setError(err);
          onErrorRef.current?.(err);
        }
      },
      onEnd: () => {
        setListening(false);
        setInterimTranscript("");
        onInterimRef.current?.("");
      },
    });

    sessionRef.current = session;
    const started = session.start();
    if (!started) {
      setListening(false);
    }
    return started;
  }, [continuous, disabled, lang, listening]);

  const toggle = useCallback(() => {
    if (listening) stop();
    else start();
  }, [listening, start, stop]);

  return {
    supported,
    listening,
    interimTranscript,
    error,
    start,
    stop,
    toggle,
    clearError,
  };
}

function MicIcon({ className }: { className?: string }) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={2}
      strokeLinecap="round"
      strokeLinejoin="round"
      className={className}
      aria-hidden="true"
    >
      <path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z" />
      <path d="M19 10v2a7 7 0 0 1-14 0v-2" />
      <line x1="12" x2="12" y1="19" y2="22" />
    </svg>
  );
}

const WAVE_FRAMES: readonly [string, string, string, string][] = [
  ["h-2", "h-3.5", "h-2.5", "h-3"],
  ["h-3.5", "h-2", "h-3.5", "h-1.5"],
  ["h-2.5", "h-3", "h-1.5", "h-3.5"],
  ["h-1.5", "h-3.5", "h-3", "h-2"],
];

function LiveWaveform({ compact = false }: { compact?: boolean }) {
  const [frame, setFrame] = useState(0);
  useEffect(() => {
    const id = window.setInterval(() => setFrame((f) => (f + 1) % WAVE_FRAMES.length), 200);
    return () => window.clearInterval(id);
  }, []);
  const barWidth = compact ? "w-[2px]" : "w-[2.5px]";
  return (
    <span data-testid="voice-input-waveform" aria-hidden="true" className="inline-flex h-4 items-center gap-[2px]">
      {WAVE_FRAMES[frame].map((h, i) => (
        <span key={i} className={cn(barWidth, h, "rounded-full bg-current transition-[height] duration-150")} />
      ))}
    </span>
  );
}

export interface VoiceInputButtonProps {
  /** Controlled hook result from useVoiceInput (recommended when sharing Alt+V shortcut). */
  voice?: UseVoiceInputResult;
  /** Standalone callbacks when `voice` prop is not passed. */
  onTranscript?: (text: string) => void;
  onInterim?: (interim: string) => void;
  onError?: (error: VoiceError) => void;
  continuous?: boolean;
  lang?: string;
  disabled?: boolean;
  size?: "sm" | "md";
  variant?: "icon" | "pill";
  label?: string;
  shortcutHint?: string;
  showInlineError?: boolean;
  className?: string;
  "data-testid"?: string;
}

export function VoiceInputButton({
  voice: externalVoice,
  onTranscript,
  onInterim,
  onError,
  continuous = false,
  lang = "en-US",
  disabled = false,
  size = "sm",
  variant = "pill",
  label = "Speak to Decision Bot",
  shortcutHint = "Alt+V",
  showInlineError = true,
  className,
  "data-testid": testId = "voice-input-btn",
}: VoiceInputButtonProps) {
  const internalVoice = useVoiceInput({
    onFinal: onTranscript,
    onInterim,
    onError,
    continuous,
    lang,
    disabled: disabled || Boolean(externalVoice),
  });
  const voice = externalVoice ?? internalVoice;

  const isUnsupported = !voice.supported;
  const isDisabled = disabled || isUnsupported;
  const sm = size === "sm";
  const pill = variant === "pill";

  const tooltip = isUnsupported
    ? "Voice input unavailable in this browser. Type your question or use Chrome, Edge, or Safari."
    : voice.error
      ? voice.error.message
      : voice.listening
        ? `Listening (click or press ${shortcutHint} to stop)`
        : `${label} (${shortcutHint})`;

  return (
    <span className="relative inline-flex shrink-0 items-center">
      <button
        type="button"
        onClick={voice.toggle}
        disabled={isDisabled}
        aria-pressed={voice.listening}
        aria-label={voice.listening ? "Stop voice dictation" : label}
        title={tooltip}
        data-testid={testId}
        data-listening={voice.listening ? "true" : "false"}
        data-unsupported={isUnsupported ? "true" : "false"}
        className={cn(
          "inline-flex shrink-0 items-center justify-center border transition-colors active:scale-[0.98] cursor-pointer disabled:cursor-not-allowed disabled:opacity-45",
          pill
            ? cn("gap-1.5 rounded-[999px] font-medium", sm ? "h-7 px-2.5 text-[11.5px]" : "h-8 px-3 text-[12px]")
            : cn("rounded-lg", sm ? "size-7" : "size-8"),
          voice.listening
            ? "border-late bg-surface text-late ring-2 ring-late/25"
            : "border-border bg-surface text-muted hover:border-border-strong hover:bg-hover hover:text-fg",
          className,
        )}
      >
        {voice.listening ? (
          <>
            <span
              data-testid={`${testId}-pulse`}
              aria-hidden="true"
              className="size-2 shrink-0 rounded-full bg-late"
            />
            <LiveWaveform compact={sm} />
          </>
        ) : (
          <MicIcon className={sm ? "size-3.5 shrink-0" : "size-4 shrink-0"} />
        )}
        {pill && <span>{voice.listening ? "Listening" : "Speak"}</span>}
        {pill && !voice.listening && shortcutHint && !isUnsupported && (
          <kbd className="hidden rounded border border-border bg-bg px-1 py-0 text-[10px] font-normal text-faint sm:inline-block">
            {shortcutHint}
          </kbd>
        )}
      </button>

      {showInlineError && voice.error && (
        <span
          role="alert"
          data-testid={`${testId}-error`}
          className="absolute right-0 bottom-full z-50 mb-1.5 flex w-64 items-start justify-between gap-2 rounded-lg border border-late/40 bg-surface px-2.5 py-1.5 text-[11.5px] leading-snug text-fg shadow-md"
        >
          <span>{voice.error.message}</span>
          <button
            type="button"
            onClick={voice.clearError}
            aria-label="Dismiss voice notice"
            className="shrink-0 rounded p-0.5 text-muted hover:text-fg cursor-pointer"
          >
            <X className="size-3" aria-hidden />
          </button>
        </span>
      )}
    </span>
  );
}
