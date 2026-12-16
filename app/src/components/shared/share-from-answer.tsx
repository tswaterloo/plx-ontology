"use client";
// Share what an Ask answer made: the answer itself as a shared document (each table, chart and
// the answer as figures, decided per viewer), or a file it built (a page or a file). Once
// shared, the chat offers the shared copy again.
import { useEffect, useState } from "react";
import * as Y from "yjs";
import { plainError } from "@/lib/errors";
import { Users } from "@/lib/icons";
import { createSharedItem, insertFigure, listSharedItems, sendUpdate, type SharedItem } from "@/lib/shared/api";
import { partsOf } from "./figure-picker";

type Doc = { name: string; kind: string; download_url: string };
type AnswerLike = { answer_id?: string | null; conversation_id?: string | null; question?: string | null; documents?: Doc[] | null } & Record<string, unknown>;

const fileId = (d: Doc) => /\/api\/instruct\/files\/([^/?#]+)$/.exec(d.download_url)?.[1] ?? null;

/** The figure nodes of a new shared document: references only, never values. */
export function seedOf(itemId: string, figureIds: string[]): Uint8Array {
  const doc = new Y.Doc();
  const frag = doc.getXmlFragment("default");
  const nodes = figureIds.map((f) => {
    const el = new Y.XmlElement("plxFigure");
    el.setAttribute("item", itemId);
    el.setAttribute("figure", f);
    return el;
  });
  frag.insert(0, [...nodes, new Y.XmlElement("paragraph")]);
  const out = Y.encodeStateAsUpdate(doc);
  doc.destroy();
  return out;
}

export function ShareAnswerItems({ answer, className }: { answer: AnswerLike; className: string }) {
  const [mine, setMine] = useState<SharedItem[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const thread = answer.conversation_id ? `ask:${answer.conversation_id}` : undefined;
  useEffect(() => {
    if (!thread) return;
    const ctl = new AbortController();
    listSharedItems("mine", ctl.signal, thread).then((r) => setMine(r.items), () => setMine([]));
    return () => ctl.abort();
  }, [thread]);
  const aid = answer.answer_id;
  if (!aid) return null;
  const existing = (file: string | null) => mine.find((i) => i.answer_id === aid && (i.file_id ?? null) === file);
  const go = async (make: () => Promise<SharedItem>) => {
    setBusy(true);
    setError(null);
    try {
      const it = await make();
      window.location.assign(`${it.url}?share=1`);
    } catch (e) {
      setError(plainError(e));
      setBusy(false);
    }
  };
  const shareAnswer = () =>
    go(async () => {
      const it = await createSharedItem({ kind: "doc", title: answer.question || "Shared answer", answer_id: aid });
      const figs: string[] = [];
      for (const p of partsOf(answer)) figs.push((await insertFigure(it.id, { answer_id: aid, part: p.part })).figure_id);
      await sendUpdate(it.id, seedOf(it.id, figs));
      return it;
    });
  const docs = (answer.documents ?? []).filter((d) => fileId(d));
  const row = (label: string, key: string, open: SharedItem | undefined, make: () => void) =>
    open ? (
      <button key={key} type="button" className={className} onClick={() => window.location.assign(open.url)} data-testid="answer-open-shared">
        <Users className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
        <span className="min-w-0 truncate">Open shared {label}</span>
      </button>
    ) : (
      <button key={key} type="button" disabled={busy} className={className} onClick={make} data-testid="answer-share-item">
        <Users className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
        <span className="min-w-0 truncate">Share {label}</span>
      </button>
    );
  return (
    <>
      {row("as a document", "answer", existing(null), () => void shareAnswer())}
      {docs.map((d) => {
        const id = fileId(d) as string;
        const kind = /^html?$/i.test(d.kind) ? "page" : "file";
        return row(d.name, id, existing(id), () => void go(() => createSharedItem({ kind, title: d.name, answer_id: aid, file_id: id })));
      })}
      {error && <p className="px-2 py-1 text-[12px] text-late">{error}</p>}
    </>
  );
}
