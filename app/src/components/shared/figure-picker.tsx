"use client";
// Put a figure from one of your Ask chats into a shared item: pick the chat, then the table,
// chart or answer. The server keeps it; each person sees it as their access allows.
import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { getAskChats } from "@/lib/api";
import { getJson } from "@/lib/api-core";
import { plainError } from "@/lib/errors";
import { insertFigure } from "@/lib/shared/api";

type Part = { answer_id: string; part: string; label: string };
type Loose = Record<string, unknown>;

export function partsOf(answer: Loose | null | undefined): Part[] {
  const id = typeof answer?.answer_id === "string" ? answer.answer_id : "";
  if (!id || !answer) return [];
  const out: Part[] = [];
  const list = (k: string) => (Array.isArray(answer[k]) ? (answer[k] as Loose[]) : []);
  list("charts").forEach((c, i) => out.push({ answer_id: id, part: `chart:${i}`, label: `Chart: ${String(c.title ?? i + 1)}` }));
  list("blocks").forEach((b, i) => out.push({ answer_id: id, part: `block:${i}`, label: `Table: ${String(b.caption ?? i + 1)}` }));
  list("cited").forEach((t, i) => out.push({ answer_id: id, part: `table:${i}`, label: `Result: ${String(t.about ?? i + 1)}` }));
  if (typeof answer.direct_answer === "string" && answer.direct_answer) out.push({ answer_id: id, part: "answer", label: "The answer" });
  return out;
}

export function FigurePicker({ itemId, onClose }: { itemId: string; onClose: () => void }) {
  const [chats, setChats] = useState<{ conversation_id: string; title?: string | null }[]>([]);
  const [chat, setChat] = useState("");
  const [parts, setParts] = useState<Part[]>([]);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    getAskChats().then((c) => setChats((c.chats ?? []) as { conversation_id: string; title?: string | null }[]), (e) => setError(plainError(e)));
  }, []);
  useEffect(() => {
    if (!chat) return;
    getJson<{ resume?: { turns?: { answer?: Loose | null }[] } }>(`/api/work-log/threads/ask:${encodeURIComponent(chat)}`).then(
      (t) => setParts((t.resume?.turns ?? []).flatMap((x) => partsOf(x.answer))),
      (e) => setError(plainError(e)),
    );
  }, [chat]);
  const pick = async (p: Part) => {
    try {
      const { figure_id } = await insertFigure(itemId, { answer_id: p.answer_id, part: p.part });
      window.dispatchEvent(new CustomEvent("plx-shared-insert-figure", { detail: { figure: figure_id } }));
      onClose();
    } catch (e) {
      setError(plainError(e));
    }
  };
  return (
    <div className="space-y-2 rounded-md border border-border bg-bg p-3" data-testid="shared-figure-picker">
      <select value={chat} onChange={(e) => setChat(e.target.value)} className="h-8 w-full rounded-md border border-border-strong bg-bg px-2 text-[13px]">
        <option value="">Choose one of your chats</option>
        {chats.map((c) => (
          <option key={c.conversation_id} value={c.conversation_id}>
            {c.title || c.conversation_id}
          </option>
        ))}
      </select>
      <ul className="max-h-48 space-y-1 overflow-y-auto">
        {parts.map((p) => (
          <li key={`${p.answer_id}-${p.part}`}>
            <button type="button" onClick={() => void pick(p)} className="w-full rounded px-2 py-1 text-left text-[12.5px] text-fg hover:bg-hover">
              {p.label}
            </button>
          </li>
        ))}
      </ul>
      {error && <p className="text-[12px] text-late">{error}</p>}
      <div className="flex justify-end">
        <Button size="sm" variant="secondary" onClick={onClose}>
          Close
        </Button>
      </div>
    </div>
  );
}
