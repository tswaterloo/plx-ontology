"use client";

import { useState } from "react";
import { Check, Copy, Pencil } from "@/lib/icons";
import { copyTextSafe } from "./ask-answer-actions";
import { useLater } from "@/lib/use-later";

const BTN =
  "inline-flex h-6 cursor-pointer items-center gap-1.5 rounded-md px-2 text-[12.5px] font-medium text-muted hover:bg-hover hover:text-fg focus-visible:text-fg";

/** Under a question asked in the thread: copy it, or edit it into the box to send again
 * changed (it is asked as a new turn; the answer above stays as it was). Placed in the room
 * under the question (absolute), so the thread's layout is the same with or without them. */
export function AskQuestionActions({ text, onEdit }: { text: string; onEdit: (text: string) => void }) {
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
      <button type="button" className={BTN} data-testid="question-edit" aria-label="Edit question" onClick={() => onEdit(text)}>
        <Pencil className="size-3.5" strokeWidth={2} aria-hidden />
        <span>Edit</span>
      </button>
    </div>
  );
}
