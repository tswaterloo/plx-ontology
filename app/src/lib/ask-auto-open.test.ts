import { describe, expect, it } from "vitest";
import type { Answer } from "@/lib/types";
import { autoOpenMemory, madeFileToOpen, notePanelClosed, type WatchedTurn } from "./ask-auto-open";

const f = (n: number) => `/api/instruct/files/f_${String(n).padStart(24, "0")}`;
const doc = (n: number, name: string, kind: string) => ({
  name, kind, size: 2048, download_url: f(n), ...(kind === "html" ? { artifact_url: `${f(n)}/artifact.html` } : {}),
});
const answer = (...docs: ReturnType<typeof doc>[]) => ({ documents: docs }) as unknown as Answer;
const turn = (id: string, phase: string, a?: Answer): WatchedTurn => ({ id, phase, question: "make it", answer: a });

describe("a made file opens on its own when the turn that made it ends", () => {
  it("opens each kind the Ask makes, once, as the deliverable a click opens", () => {
    const kinds = [["growth.html", "html"], ["memo.docx", "docx"], ["ledger.xlsx", "xlsx"], ["report.pdf", "pdf"],
      ["deck.pptx", "pptx"], ["rows.csv", "csv"]] as const;
    const memory = autoOpenMemory();
    kinds.forEach(([name, kind], i) => {
      const id = `t${i}`;
      expect(madeFileToOpen(memory, [turn(id, "thinking")])).toBeNull();
      expect(madeFileToOpen(memory, [turn(id, "streaming")])).toBeNull();
      const open = madeFileToOpen(memory, [turn(id, "done", answer(doc(i + 1, name, kind)))]);
      expect(open?.id).toBe(`doc:${f(i + 1)}`);
      expect(open?.kind).toBe("document");
      expect(open?.documents).toEqual([doc(i + 1, name, kind)]);
      if (kind === "html") expect(open?.documents?.[0].artifact_url).toBe(`${f(i + 1)}/artifact.html`);
      // seen again (any later render): not opened twice
      expect(madeFileToOpen(memory, [turn(id, "done", answer(doc(i + 1, name, kind)))])).toBeNull();
    });
  });

  it("never opens a reopened chat's files: its turns arrive already ended", () => {
    const memory = autoOpenMemory();
    const old = [turn("a", "done", answer(doc(1, "growth.html", "html"))), turn("b", "done", answer(doc(2, "memo.docx", "docx")))];
    expect(madeFileToOpen(memory, old)).toBeNull();
    expect(madeFileToOpen(memory, old)).toBeNull();
    // a new question in that chat still opens its own file
    expect(madeFileToOpen(memory, [...old, turn("c", "thinking")])).toBeNull();
    expect(madeFileToOpen(memory, [...old, turn("c", "done", answer(doc(3, "ledger.xlsx", "xlsx")))])?.id).toBe(`doc:${f(3)}`);
  });

  it("stays closed when the person closed the panel while the turn ran", () => {
    const memory = autoOpenMemory();
    const running = [turn("a", "streaming")];
    madeFileToOpen(memory, running);
    notePanelClosed(memory, running);
    expect(madeFileToOpen(memory, [turn("a", "done", answer(doc(1, "growth.html", "html")))])).toBeNull();
    // the next turn opens again
    madeFileToOpen(memory, [turn("b", "thinking")]);
    expect(madeFileToOpen(memory, [turn("b", "done", answer(doc(2, "memo.docx", "docx")))])?.id).toBe(`doc:${f(2)}`);
  });

  it("opens the turn's latest file, and nothing for a turn that made none or failed", () => {
    const memory = autoOpenMemory();
    madeFileToOpen(memory, [turn("a", "thinking"), turn("b", "thinking"), turn("c", "thinking")]);
    const got = madeFileToOpen(memory, [
      turn("a", "done", answer(doc(1, "draft.html", "html"), doc(2, "final.html", "html"))),
      turn("b", "done", answer()),
      turn("c", "error"),
    ]);
    expect(got?.documents?.[0].name).toBe("final.html");
    // a file opened before is not opened again by a later turn naming it
    madeFileToOpen(memory, [turn("d", "thinking")]);
    expect(madeFileToOpen(memory, [turn("d", "done", answer(doc(2, "final.html", "html")))])).toBeNull();
  });

  it("shows a page as soon as a running turn keeps it, each later version as it lands", () => {
    const memory = autoOpenMemory();
    const live = (phase: string, ...docs: ReturnType<typeof doc>[]): WatchedTurn => ({ ...turn("a", phase), liveDocuments: docs as unknown as Answer["documents"] });
    expect(madeFileToOpen(memory, [turn("a", "thinking")])).toBeNull();
    expect(madeFileToOpen(memory, [live("thinking", doc(1, "growth.html", "html"))])?.id).toBe(`doc:${f(1)}`);
    expect(madeFileToOpen(memory, [live("streaming", doc(1, "growth.html", "html"))])).toBeNull();
    // the fixed page is version 2 of the same file: it takes the panel as it lands
    expect(madeFileToOpen(memory, [live("thinking", doc(2, "growth.html", "html"))])?.id).toBe(`doc:${f(2)}`);
    // the turn ends on that version: shown already, not opened again
    expect(madeFileToOpen(memory, [{ ...turn("a", "done", answer(doc(2, "growth.html", "html"))) }])).toBeNull();
  });

  it("a page kept after the person closed the panel stays out of it", () => {
    const memory = autoOpenMemory();
    madeFileToOpen(memory, [turn("a", "thinking")]);
    notePanelClosed(memory, [turn("a", "thinking")]);
    expect(madeFileToOpen(memory, [{ ...turn("a", "thinking"), liveDocuments: [doc(1, "growth.html", "html")] as unknown as Answer["documents"] }])).toBeNull();
  });
});
