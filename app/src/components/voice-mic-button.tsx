"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { cn } from "@/lib/cn";
import {
  createVoiceSession,
  isSpeechRecognitionSupported,
  type VoiceError,
  type VoiceSession,
} from "@/lib/voice";

export interface VoiceMicButtonProps {
  /** Called when a final spoken segment is recognized. */
  onTranscript: (text: string) => void;
  /** Optional live interim transcript preview while the user is speaking. */
  onInterim?: (interim: string) => void;
  /** Optional callback for voice errors (e.g. mic permission denied). */
  onError?: (error: VoiceError) => void;
  /** Keep listening across pauses until clicked again (default false). */
  continuous?: boolean;
  /** BCP-47 language tag (default "en-US"). */
  lang?: string;
  /** Disable the button (e.g. while composer is disabled). */
  disabled?: boolean;
  /** Button size preset. */
  size?: "sm" | "md";
  /** Render as a compact icon button or a pill with "Speak" / "Listening" label. */
  variant?: "icon" | "pill";
  /** Hide completely when the browser lacks SpeechRecognition (default false: renders disabled with tooltip). */
  hideWhenUnsupported?: boolean;
  /** Custom accessible label when idle. */
  label?: string;
  className?: string;
  "data-testid"?: string;
}

function MicGlyph({ className }: { className?: string }) {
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

/** Animated 4-bar audio waveform shown while actively listening. Zero inline style tags (strict CSP). */
function ListeningWaveform({ compact = false }: { compact?: boolean }) {
  const [frame, setFrame] = useState(0);
  useEffect(() => {
    const id = window.setInterval(() => setFrame((f) => (f + 1) % WAVE_FRAMES.length), 220);
    return () => window.clearInterval(id);
  }, []);
  const barW = compact ? "w-[2px]" : "w-[2.5px]";
  const heights = WAVE_FRAMES[frame];
  return (
    <span
      data-testid="voice-waveform"
      aria-hidden="true"
      className="inline-flex h-4 items-center gap-[2px]"
    >
      {heights.map((h, idx) => (
        <span
          key={idx}
          className={cn(barW, h, "rounded-full bg-current transition-[height] duration-150")}
        />
      ))}
    </span>
  );
}

export function VoiceMicButton({
  onTranscript,
  onInterim,
  onError,
  continuous = false,
  lang = "en-US",
  disabled = false,
  size = "md",
  variant = "icon",
  hideWhenUnsupported = false,
  label = "Speak instead of typing",
  className,
  "data-testid": testId = "voice-mic-btn",
}: VoiceMicButtonProps) {
  // Check browser support after mount so SSR and client hydration always match.
  const [supported, setSupported] = useState<boolean | null>(null);
  const [listening, setListening] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const sessionRef = useRef<VoiceSession | null>(null);
  const errorTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const onTranscriptRef = useRef(onTranscript);
  const onInterimRef = useRef(onInterim);
  const onErrorRef = useRef(onError);
  onTranscriptRef.current = onTranscript;
  onInterimRef.current = onInterim;
  onErrorRef.current = onError;

  useEffect(() => {
    setSupported(isSpeechRecognitionSupported());
    return () => {
      sessionRef.current?.abort();
      sessionRef.current = null;
      if (errorTimerRef.current) clearTimeout(errorTimerRef.current);
    };
  }, []);

  const showTransientError = useCallback((msg: string) => {
    setErrorMsg(msg);
    if (errorTimerRef.current) clearTimeout(errorTimerRef.current);
    errorTimerRef.current = setTimeout(() => setErrorMsg(null), 4500);
  }, []);

  const toggle = useCallback(() => {
    if (disabled) return;
    if (listening && sessionRef.current) {
      sessionRef.current.stop();
      return;
    }

    setErrorMsg(null);
    sessionRef.current?.abort();

    const session = createVoiceSession({
      continuous,
      lang,
      interimResults: true,
      onStart: () => {
        setListening(true);
      },
      onInterim: (interim) => {
        onInterimRef.current?.(interim);
      },
      onFinal: (finalChunk) => {
        onTranscriptRef.current(finalChunk);
      },
      onError: (err) => {
        setListening(false);
        onInterimRef.current?.("");
        if (err.code !== "aborted") {
          showTransientError(err.message);
          onErrorRef.current?.(err);
        }
      },
      onEnd: () => {
        setListening(false);
        onInterimRef.current?.("");
      },
    });

    sessionRef.current = session;
    const started = session.start();
    if (!started) {
      setListening(false);
    }
  }, [continuous, disabled, lang, listening, showTransientError]);

  if (supported === false && hideWhenUnsupported) {
    return null;
  }

  const isUnsupported = supported === false;
  const isDisabled = disabled || isUnsupported;
  const sm = size === "sm";
  const pill = variant === "pill";

  const tooltip = isUnsupported
    ? "Voice input is not supported in this browser"
    : errorMsg
      ? errorMsg
      : listening
        ? "Listening (click to stop)"
        : label;

  return (
    <span className="relative inline-flex shrink-0 items-center">
      <button
        type="button"
        onClick={toggle}
        disabled={isDisabled}
        aria-pressed={listening}
        aria-label={listening ? "Stop voice input" : label}
        title={tooltip}
        data-testid={testId}
        data-listening={listening ? "true" : "false"}
        className={cn(
          "inline-flex shrink-0 items-center justify-center border transition-all duration-150 active:scale-[0.97] cursor-pointer disabled:cursor-not-allowed disabled:opacity-45",
          pill
            ? cn(
                "gap-1.5 rounded-[999px] font-medium",
                sm ? "h-7 px-2.5 text-[11.5px]" : "h-8 px-3 text-[12px]",
              )
            : cn(
                "rounded-xl",
                sm ? "size-[30px]" : "size-8",
              ),
          listening
            ? "border-rose-500/45 bg-rose-500/12 text-rose-600 ring-1 ring-rose-500/30 hover:bg-rose-500/18 dark:text-rose-400"
            : "border-transparent bg-transparent text-muted hover:border-border hover:bg-surface-2 hover:text-fg",
          className,
        )}
      >
        {listening ? (
          <ListeningWaveform compact={sm} />
        ) : (
          <MicGlyph className={sm ? "size-3.5" : "size-4"} />
        )}
        {pill && <span>{listening ? "Listening" : "Speak"}</span>}
      </button>
      {errorMsg && (
        <span
          role="alert"
          data-testid={`${testId}-error`}
          className="pointer-events-none absolute right-0 bottom-full z-50 mb-1.5 w-60 rounded-xl border border-rose-500/30 bg-[var(--w-canvas,var(--bg))] px-2.5 py-1.5 text-[11.5px] leading-snug text-fg shadow-lg"
        >
          {errorMsg}
        </span>
      )}
    </span>
  );
}
