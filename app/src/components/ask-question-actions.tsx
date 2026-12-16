"use client";

import { useEffect, useRef, useState } from "react";
import { Check, Copy, Pencil } from "@/lib/icons";
import { copyTextSafe } from "./ask-answer-actions";
import { useLater } from "@/lib/use-later";

const BTN =
  "inline-flex h-6 cursor-pointer items-center gap-1.5 rounded-md px-2 text-[12.5px] font-medium text-muted hover:bg-hover hover:text-fg focus-visible:text-fg";

/** Under a question asked in the thread: copy it, or edit it where it stands
 * (``QuestionEditor``; sent as a new turn, the answer above stays as it was). Placed in the room
 * under the question (absolute), so the thread's layout is the same with or without them.
 * No ``onEdit`` (an answer still running): no Edit. */
export function AskQuestionActions({ text, onEdit }: { text: string; onEdit?: () => void }) {
  const later = useLater();
  const [copied, setCopied] = useState<"yes" | "failed" | null>(null);
  return (
    <div
      className="absolute top-full right-0 flex items-center gap-0.5 opacity-0 transition-opacity group-hover/q:opacity-100 focus-within:opacity-100 [@media(hover:none)]:opacity-100"
      data-testid="question-actions"
    >
      <button
        type="button"
        className={BTN}
        data-testid="question-copy"
        aria-label="Copy question"
        onClick={async () => {
          setCopied((await copyTextSafe(text)) ? "yes" : "failed");
          later(() => setCopied(null), 1600);
        }}
      >
        {copied === "yes" ? <Check className="size-3.5 text-ok" strokeWidth={2.2} aria-hidden /> : <Copy className="size-3.5" strokeWidth={2} aria-hidden />}
        <span role={copied ? "status" : undefined}>{copied === "yes" ? "Copied" : copied === "failed" ? "Couldn't copy: select the text instead" : "Copy"}</span>
      </button>
      {onEdit && (
        <button type="button" className={BTN} data-testid="question-edit" aria-label="Edit question" onClick={onEdit}>
          <Pencil className="size-3.5" strokeWidth={2} aria-hidden />
          <span>Edit</span>
        </button>
      )}
    </div>
  );
}

/** A question being edited where it was asked: its text in a box in place of the bubble;
 * Send asks the changed question (Enter; Shift+Enter a new line), Cancel (Esc) puts it back. */
export function QuestionEditor({ text, onSave, onCancel }: { text: string; onSave: (text: string) => void; onCancel: () => void }) {
  const [value, setValue] = useState(text);
  const ref = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.focus();
    el.setSelectionRange(el.value.length, el.value.length);
    el.style.height = "auto";
    el.style.height = `${el.scrollHeight}px`;
  }, []);
  const changed = value.trim().length > 0;
  return (
    <div className="flex flex-col gap-2 rounded-xl border border-border bg-surface p-2.5" data-testid="question-editor">
      <textarea
        ref={ref}
        value={value}
        aria-label="Edit your question"
        rows={1}
        className="min-h-10 w-full resize-none bg-transparent px-1.5 py-1 text-[15px] leading-6 text-fg outline-none"
        onChange={(e) => {
          setValue(e.target.value);
          e.target.style.height = "auto";
          e.target.style.height = `${e.target.scrollHeight}px`;
        }}
        onKeyDown={(e) => {
          if (e.key === "Escape") {
            e.preventDefault();
            onCancel();
          } else if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing && changed) {
            e.preventDefault();
            onSave(value.trim());
          }
        }}
      />
      <div className="flex justify-end gap-1.5">
        <button type="button" className="btn btn-quiet btn-sm" onClick={onCancel}>Cancel</button>
        <button type="button" className="btn btn-primary btn-sm" disabled={!changed} onClick={() => onSave(value.trim())}>Send</button>
      </div>
    </div>
  );
}
