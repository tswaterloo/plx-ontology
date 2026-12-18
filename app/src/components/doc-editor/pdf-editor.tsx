"use client";

// A PDF edited as a PDF reader lets one: its pages as the server draws them, its fill-in
// fields filled where they sit, and notes (text) placed on a page with a click. A PDF's own
// text is not rewritten (it is not stored as editable text); the save writes the notes as
// annotations and the fields' values into a new version (operating/office_edit.py).
import { useEffect, useImperativeHandle, useRef, useState, type Ref } from "react";
import { filePageImage } from "@/lib/api";
import { plainError } from "@/lib/errors";
import { X } from "@/lib/icons";
import type { DocModel, PdfEdit, PdfNote } from "./model";

type Pdf = Extract<DocModel, { kind: "pdf" }>;
export interface PdfHandle {
  edit(): PdfEdit;
  /** Clicking a page places a note there (until one is placed). */
  placeNote(): void;
}

const NOTE_W = 200;
const NOTE_H = 40;

function PageImage({ handle, n, width }: { handle: string; n: number; width: number }) {
  const [url, setUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  useEffect(() => {
    const c = new AbortController();
    let made = "";
    const dpi = Math.min(288, Math.max(96, Math.round(width * (window.devicePixelRatio || 1) * 0.12)));
    filePageImage(handle, n + 1, dpi, c.signal).then(
      (b) => {
        made = URL.createObjectURL(b);
        setUrl(made);
      },
      (e) => !c.signal.aborted && setFailed(plainError(e)),
    );
    return () => {
      c.abort();
      if (made) URL.revokeObjectURL(made);
    };
  }, [handle, n, width]);
  if (failed) return <p className="p-6 text-[13px] text-muted">This page could not be drawn: {failed}</p>;
  // eslint-disable-next-line @next/next/no-img-element
  return url ? <img src={url} alt={`Page ${n + 1}`} draggable={false} /> : null;
}

export function PdfEditor({ model, head, width, onChange, onReady, handleRef }: { model: Pdf; head: string; width: number; onChange: () => void; onReady: () => void; handleRef: Ref<PdfHandle> }) {
  const [notes, setNotes] = useState<(PdfNote & { key: number })[]>([]);
  const [fields, setFields] = useState<Record<string, string>>({});
  const [placing, setPlacing] = useState(false);
  const nextKey = useRef(1);
  const changed = useRef(onChange);
  changed.current = onChange;
  useEffect(() => {
    setNotes([]);
    setFields({});
  }, [head]);
  useImperativeHandle(handleRef, () => ({
    edit: () => ({ notes: notes.filter((x) => x.text.trim()).map(({ key: _k, ...rest }) => rest), fields }),
    placeNote: () => setPlacing(true),
  }), [notes, fields]);
  const ready = useRef(onReady);
  ready.current = onReady;
  useEffect(() => ready.current(), []);
  useEffect(() => changed.current(), [notes, fields]);
  // a page as wide as the panel allows, up to a reading size
  const pageW = Math.max(300, Math.min(width - 40, 880));
  return (
    <div data-testid="pdf-editor">
      {placing && <p className="sticky top-0 z-10 mx-auto w-fit rounded-b-lg bg-fg px-3 py-1 text-[12px] text-bg">Click on a page where the note goes (Esc to stop)</p>}
      {model.pages.map((pg, n) => {
        const scale = pageW / pg.w;
        return (
          <div
            key={n}
            className="de-pdf-page"
            data-placing={placing || undefined}
            data-testid="pdf-page"
            style={{ width: pageW, height: pg.h * scale }}
            onKeyDown={(e) => e.key === "Escape" && setPlacing(false)}
            onClick={(e) => {
              if (!placing) return;
              const box = e.currentTarget.getBoundingClientRect();
              const x = Math.max(0, Math.min(pg.w - NOTE_W, (e.clientX - box.left) / scale));
              const y = Math.max(0, Math.min(pg.h - NOTE_H, (e.clientY - box.top) / scale));
              setNotes((cur) => [...cur, { key: nextKey.current++, page: n, x, y, w: NOTE_W, h: NOTE_H, text: "" }]);
              setPlacing(false);
            }}
          >
            <PageImage handle={head} n={n} width={pageW} />
            {model.fields.filter((f) => f.page === n && (f.type === "text" || f.type === "choice")).map((f) => {
              const [llx, lly, urx, ury] = f.rect;
              const style = { left: (llx - pg.x0) * scale, top: (pg.y0 + pg.h - ury) * scale, width: (urx - llx) * scale, height: (ury - lly) * scale, fontSize: Math.max(9, (ury - lly) * scale * 0.6) };
              const value = fields[f.name] ?? f.value;
              return f.type === "choice" && f.options.length ? (
                <select key={f.name} className="de-field" style={style} value={value} aria-label={f.name} onChange={(e) => setFields((c) => ({ ...c, [f.name]: e.target.value }))}>
                  {!f.options.includes(value) && <option value={value}>{value}</option>}
                  {f.options.map((o) => <option key={o} value={o}>{o}</option>)}
                </select>
              ) : (
                <input key={f.name} className="de-field" style={style} value={value} aria-label={f.name} data-testid="pdf-field" onChange={(e) => setFields((c) => ({ ...c, [f.name]: e.target.value }))} />
              );
            })}
            {notes.filter((x) => x.page === n).map((x) => (
              <div key={x.key} className="de-note" style={{ left: x.x * scale, top: x.y * scale, width: x.w * scale, height: x.h * scale }} data-testid="pdf-note">
                <textarea
                  autoFocus
                  value={x.text}
                  aria-label="Note"
                  placeholder="Type the note"
                  style={{ fontSize: `${11 * scale}px` }}
                  onClick={(e) => e.stopPropagation()}
                  onChange={(e) => setNotes((cur) => cur.map((o) => (o.key === x.key ? { ...o, text: e.target.value } : o)))}
                />
                <button
                  type="button"
                  aria-label="Remove this note"
                  title="Remove this note"
                  className="absolute -top-2.5 -right-2.5 inline-flex size-5 items-center justify-center rounded-full bg-fg text-bg"
                  onClick={(e) => {
                    e.stopPropagation();
                    setNotes((cur) => cur.filter((o) => o.key !== x.key));
                  }}
                >
                  <X className="size-3" aria-hidden />
                </button>
              </div>
            ))}
          </div>
        );
      })}
    </div>
  );
}
