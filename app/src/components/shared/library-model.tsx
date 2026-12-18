"use client";
// The library's model, shared by the Artifacts page (library.tsx) and the sidebar's list of the
// person's artifacts: a file's kind and type word from its extension, the two sections the
// server's listings make, the thumbnail read that decides a made file before anything of it is
// shown, and a made file as Ask's side panel opens one. No UI and no co-editing here, so the
// sidebar loads none of the library's weight.
import { useCallback, useEffect, useState } from "react";
import { fetchApiFile } from "@/lib/api";
import type { CanvasArtifact } from "@/components/ask-answer-helpers";
import { plainError } from "@/lib/errors";
import type { MadeFile, SharedItem } from "@/lib/shared/api";

export type Kind = "doc" | "sheet" | "page" | "slides" | "pdf" | "other";
/** A file's kind from its extension (what program opens it), never from its name's words. */
export function kindOf(ext: string): Kind {
  const e = ext.toLowerCase();
  if (["docx", "doc", "md", "txt", "rtf", "odt"].includes(e)) return "doc";
  if (["xlsx", "xls", "csv", "ods"].includes(e)) return "sheet";
  if (["html", "htm"].includes(e)) return "page";
  if (["pptx", "ppt", "odp"].includes(e)) return "slides";
  if (e === "pdf") return "pdf";
  return "other";
}
export const ITEM_KIND: Record<string, Kind> = { doc: "doc", sheet: "sheet", page: "page", file: "other" };

/** What a file is, in a word, from its extension (what program opens it). */
export function typeWord(ext: string): string {
  const e = ext.toLowerCase();
  if (e === "docx" || e === "doc" || e === "odt" || e === "rtf") return "Word document";
  if (e === "md" || e === "txt") return "Text document";
  const k = kindOf(e);
  return k === "sheet" ? "Spreadsheet" : k === "page" ? "Page" : k === "slides" ? "Slides" : k === "pdf" ? "PDF" : "File";
}
export const ext = (name: string | null | undefined) => (name ?? "").split(".").pop() ?? "";
/** A shared item's kind: a co-edited doc or sheet, a page, or a file by its own extension. */
export function itemKind(i: SharedItem): Kind {
  return i.kind === "file" ? kindOf(ext(i.file_name)) : ITEM_KIND[i.kind ?? "file"] ?? "other";
}
export function itemType(i: SharedItem): string {
  return i.kind === "doc" ? "Document" : i.kind === "sheet" ? "Spreadsheet" : i.kind === "page" ? "Page" : typeWord(ext(i.file_name));
}

/** The filter chips, in order: only the kinds that are in the library show. */
export const FILTERS: readonly (readonly [Kind, string])[] = [["page", "Pages"], ["doc", "Documents"], ["sheet", "Spreadsheets"], ["pdf", "PDFs"], ["slides", "Slides"], ["other", "Other files"]];

/** "3h ago" within a day, then "Dec 4" (Eastern, as everywhere in the app). */
export function ago(iso: string | null | undefined, now: Date = new Date()): string {
  if (!iso) return "";
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return "";
  const mins = Math.max(0, Math.round((now.getTime() - t) / 60_000));
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins}m ago`;
  if (mins < 24 * 60) return `${Math.round(mins / 60)}h ago`;
  return new Date(iso).toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "America/New_York" });
}

/** What a card's thumbnail read said: ``deciding`` until it answers (a made file the listing did
 * not decide stays closed meanwhile), then the picture, ``pending`` while it is drawn, ``none``
 * (shown, no picture), ``withheld`` (a source it came from is closed to you now) or ``failed``. */
export type ThumbState =
  | { k: "deciding" }
  | { k: "ready"; src: string; title: string | null; name?: string | null }
  | { k: "pending"; name?: string | null }
  | { k: "none"; reason?: string | null; name?: string | null }
  | { k: "withheld"; reason: string }
  | { k: "failed"; message: string };

/** How long to wait before asking again while a thumbnail is drawn: soon at first, then calmly;
 * it keeps asking while the card is shown (a slow drawing is never given up on). */
export function nextAsk(tries: number): number {
  return tries < 20 ? 3000 : 15000;
}

function titleOf(v: string | null | undefined): string | null {
  if (!v) return null;
  try {
    return decodeURIComponent(v).trim() || null;
  } catch {
    return null;
  }
}
/** The file's name once known: the listing's, else the one its thumbnail read gave when it
 * decided the file for the person (the listing says none for a file it has not decided). */
export function knownName(f: MadeFile, state: ThumbState): string | null {
  if (f.name) return f.name;
  return "name" in state && state.name ? state.name : null;
}

/** A file name as a card's label: without its extension (the kind is said quietly beside it). */
export function stem(name: string): string {
  return name.replace(/\.[a-z0-9]{1,6}$/i, "") || name;
}

/** What a made file is called everywhere (the sidebar, the library card): the name the person
 * gave it in the library as it is, else its own file name less the extension; never the title
 * written inside the file (three quotations all read "QUOTATION"). */
export function madeLabel(f: MadeFile, name: string): string {
  return f.made_name ? name : stem(name);
}

/** The server's thumbnail through the session's own identity (a Microsoft reader's token: a
 * bare image request carries none and was refused, so every real person saw placeholders). */
export function useThumb(url: string | null, opts: { untilNamed?: boolean } = {}): { state: ThumbState; retry: () => void } {
  // untilNamed: only the decision and the name are wanted (the sidebar's list): once a drawing
  // is pending with its name known, nothing more is asked
  const untilNamed = !!opts.untilNamed;
  const [state, setState] = useState<ThumbState>({ k: "deciding" });
  const [round, setRound] = useState(0);
  useEffect(() => {
    if (!url) return;
    const ctl = new AbortController();
    let made: string | null = null;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let tries = 0;
    const ask = async () => {
      try {
        const res = await fetchApiFile(url, ctl.signal);
        if (ctl.signal.aborted) return;
        if (res.status === 200 && (res.headers.get("content-type") ?? "").startsWith("image/")) {
          made = URL.createObjectURL(await res.blob());
          setState({ k: "ready", src: made, title: titleOf(res.headers.get("x-thumb-title")), name: titleOf(res.headers.get("x-thumb-name")) });
          return;
        }
        const body = (await res.json().catch(() => null)) as { status?: string; reason?: string | null; name?: string | null } | null;
        const name = typeof body?.name === "string" ? body.name : null;
        if (ctl.signal.aborted) return;
        if (body?.status === "withheld") setState({ k: "withheld", reason: body.reason || "A source it was made from is closed to you now." });
        else if (res.status === 202 || body?.status === "pending") {
          setState({ k: "pending", name });
          if (!(untilNamed && name)) timer = setTimeout(ask, nextAsk(tries++));
        } else if (body?.status === "none") setState({ k: "none", reason: body.reason, name });
        else setState({ k: "failed", message: "The server's answer about this file was not understood." });
      } catch (err) {
        if (!ctl.signal.aborted) setState({ k: "failed", message: plainError(err) });
      }
    };
    setState({ k: "deciding" });
    void ask();
    return () => {
      ctl.abort();
      if (timer) clearTimeout(timer);
      if (made) URL.revokeObjectURL(made);
    };
  }, [url, round, untilNamed]);
  return { state, retry: useCallback(() => setRound((n) => n + 1), []) };
}

/** Each kind's colour, as its program marks its files (Word, Excel, PowerPoint, a PDF reader;
 * a page and any other file their own): every card's band, by its kind. */
export const KIND_TONE: Record<Kind, string> = { doc: "#2b579a", sheet: "#217346", slides: "#c43e1c", pdf: "#a8251c", page: "#5b4bb7", other: "#7a5c2e" };

/** The thumbnail route of a made file, naming the answer the listing found it under. */
export function madeThumb(f: MadeFile): string {
  const q = f.answer_id ? `?answer=${encodeURIComponent(f.answer_id)}` : "";
  return `/api/shared/made/${encodeURIComponent(f.file_id)}/thumb${q}`;
}

/** Why a made file's card does not open now; null: it opens. Undecided in the listing: closed
 * until its own thumbnail read decides (fail closed). */
export function madeClosed(f: MadeFile, state: ThumbState): string | null {
  if (f.withheld) return f.withheld;
  if (state.k === "withheld") return state.reason;
  if (f.decided === false) {
    if (state.k === "deciding") return "Checking your access to it";
    if (state.k === "failed") return `Your access to it could not be checked just now: ${state.message}`;
  }
  return null;
}

/** A made file as Ask's side panel opens one. */
export function madeArtifact(f: MadeFile): CanvasArtifact {
  return {
    id: `doc:/api/instruct/files/${f.file_id}`,
    kind: "document",
    title: f.name ?? "",
    subtitle: "",
    question: f.chat_title ?? "",
    documents: [{
      name: f.name ?? "",
      kind: f.kind,
      size: f.size ?? 0,
      download_url: `/api/instruct/files/${f.file_id}`,
      ...(f.artifact_url ? { artifact_url: f.artifact_url } : {}),
    }],
  };
}

/** An entry's words a search matches: everything its card says (its title as shown, file name,
 * type word, chat, owner), lower-cased. Every word of the search must be among them. */
export function matches(query: string, words: (string | null | undefined)[]): boolean {
  const hay = words.filter(Boolean).join(" ").toLowerCase();
  return query.toLowerCase().split(/\s+/).filter(Boolean).every((w) => hay.includes(w));
}

export type Sort = "edited" | "name";
export type Entry = { key: string; title: string; at: string | null; made?: MadeFile; item?: SharedItem; mine?: boolean };

export function sorted(list: Entry[], sort: Sort): Entry[] {
  const out = [...list];
  if (sort === "name") out.sort((a, b) => a.title.localeCompare(b.title, "en", { sensitivity: "base" }));
  else out.sort((a, b) => (b.at ? Date.parse(b.at) : 0) - (a.at ? Date.parse(a.at) : 0));
  return out;
}

/** The two sections from what the server listed: made files and owned items (a shared copy of
 * a made file is that file's card), items shared with you that you wrote to; then the rest. */
export function sections(made: MadeFile[], mine: SharedItem[], shared: SharedItem[]): { created: Entry[]; referenced: Entry[] } {
  const madeIds = new Set(made.map((f) => f.file_id));
  const created: Entry[] = [
    ...made.filter((f) => !f.removed).map((f) => ({ key: `f:${f.file_id}`, title: f.name ?? "", at: f.at ?? null, made: f })),
    ...mine.filter((i) => !(i.file_id && madeIds.has(i.file_id))).map((i) => ({ key: `i:${i.id}`, title: i.title, at: i.updated_at ?? null, item: i, mine: true })),
    ...shared.filter((i) => i.edited_at).map((i) => ({ key: `i:${i.id}`, title: i.title, at: i.edited_at ?? null, item: i })),
  ];
  const referenced: Entry[] = shared.filter((i) => !i.edited_at).map((i) => ({ key: `i:${i.id}`, title: i.title, at: i.updated_at ?? null, item: i }));
  return { created, referenced };
}
