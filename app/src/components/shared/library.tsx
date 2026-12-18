"use client";
// The one library of what people make in Ask, as Claude's own artifact gallery: "Created or
// edited" is every file the person made in any chat (shared or not), every item they own and
// every shared item they wrote to; "Referenced" is what colleagues shared with them that they
// only read. Each card is the file's real first screen or page (the server draws it once,
// ``operator_api/thumbs.py``), its name and when it changed. Search, sort, open in Ask's own
// side-panel viewer, share, rename, download, remove. A person sees only their own files and
// what is shared with them, each decided against their access now: a made file the listing
// did not decide stays closed until its thumbnail read decides it.
import dynamic from "next/dynamic";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Sheet } from "@/components/ui/sheet";
import { SkeletonRows } from "@/components/ui/skeleton";
import { fetchApiFile } from "@/lib/api";
import { openApiFile } from "@/lib/api-links";
import type { CanvasArtifact } from "@/components/ask-answer-helpers";
import { plainError } from "@/lib/errors";
import { formatDateTime } from "@/lib/format";
import { versionDoc } from "@/lib/shared/roots";
import * as Y from "yjs";
import { Ellipsis, Search } from "@/lib/icons";
import {
  createSharedItem,
  deleteSharedItem,
  getNotices,
  listMadeFiles,
  listSharedItems,
  markMadeFile,
  patchSharedItem,
  readNotices,
  type GoneFile,
  type MadeFile,
  type SharedItem,
  type SharedNotice,
} from "@/lib/shared/api";

const AskSidePanelContent = dynamic(() => import("@/components/ask-side-panel").then((m) => m.AskSidePanelContent), { ssr: false });

type Kind = "doc" | "sheet" | "page" | "slides" | "pdf" | "other";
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
const ITEM_KIND: Record<string, Kind> = { doc: "doc", sheet: "sheet", page: "page", file: "other" };

/** What a file is, in a word, from its extension (what program opens it). */
export function typeWord(ext: string): string {
  const e = ext.toLowerCase();
  if (e === "docx" || e === "doc" || e === "odt" || e === "rtf") return "Word document";
  if (e === "md" || e === "txt") return "Text document";
  const k = kindOf(e);
  return k === "sheet" ? "Spreadsheet" : k === "page" ? "Page" : k === "slides" ? "Slides" : k === "pdf" ? "PDF" : "File";
}
const ext = (name: string | null | undefined) => (name ?? "").split(".").pop() ?? "";
/** A shared item's kind: a co-edited doc or sheet, a page, or a file by its own extension. */
export function itemKind(i: SharedItem): Kind {
  return i.kind === "file" ? kindOf(ext(i.file_name)) : ITEM_KIND[i.kind ?? "file"] ?? "other";
}
function itemType(i: SharedItem): string {
  return i.kind === "doc" ? "Document" : i.kind === "sheet" ? "Spreadsheet" : i.kind === "page" ? "Page" : typeWord(ext(i.file_name));
}

/** The filter chips, in order: only the kinds that are in the library show. */
const FILTERS: readonly (readonly [Kind, string])[] = [["page", "Pages"], ["doc", "Documents"], ["sheet", "Spreadsheets"], ["pdf", "PDFs"], ["slides", "Slides"], ["other", "Other files"]];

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

/** The server's thumbnail through the session's own identity (a Microsoft reader's token: a
 * bare image request carries none and was refused, so every real person saw placeholders). */
export function useThumb(url: string | null): { state: ThumbState; retry: () => void } {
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
          timer = setTimeout(ask, nextAsk(tries++));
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
  }, [url, round]);
  return { state, retry: useCallback(() => setRound((n) => n + 1), []) };
}

type CardMenu = { label: string; onSelect: () => void; danger?: boolean }[];

/** The card's picture, as Claude's gallery draws it (measured from the owner's reference: the
 * band is half as tall as the card is wide; the sheet starts 22% down it, 76% of its width,
 * centred, rounded at the top and cut by the band's foot). The band is its kind's own colour,
 * deep and full as Claude's are (12-16 owner: the pale mixes read washed out), so no card
 * sits on white, grey or a pastel; the sheet a light surface of it. Every
 * kind shows its own first page, slide or sheet the same way once the server has drawn it
 * (its top, cut to the sheet, softened); quiet skeleton lines only while it is drawn or when
 * it cannot be drawn. */
function Preview({ state, tone, note, content }: { state: ThumbState | null; tone: string; note?: string | null; content?: React.ReactNode }) {
  const ready = state?.k === "ready" ? state : null;
  const t = tone;
  const band = `color-mix(in srgb, ${t} 86%, #0d0d0d)`;
  const sheet = `color-mix(in srgb, ${t} 4%, #ffffff)`;
  const ink = `color-mix(in srgb, ${t} 30%, #e6e5e0)`;
  return (
    <span className="relative block aspect-[2/1] overflow-hidden" style={{ background: band }} data-tone={t ?? ""} data-testid="library-band">
      {!ready && !note && !content && (
        <span aria-hidden className="absolute inset-x-[14%] top-[17%] bottom-0 rotate-[1.2deg] rounded-t-[10px]" style={{ background: sheet, opacity: 0.55 }} />
      )}
      <span className="absolute inset-x-[12%] top-[22%] bottom-0 overflow-hidden rounded-t-[10px] shadow-[0_0_0_1px_rgb(0_0_0/0.05)]" style={{ background: sheet }}>
        {note ? (
          <SheetNote text={note} />
        ) : content ? (
          <span className="block h-full">{content}</span>
        ) : ready ? (
          // its own first page, slide or sheet: the top, as drawn
          // eslint-disable-next-line @next/next/no-img-element
          <img alt="" src={ready.src} className="block h-full w-full object-cover object-left-top" data-testid="library-thumb" />
        ) : (
          <span className="block px-[9%] pt-[9%]" data-testid="library-skeleton">
            <span className="block h-[11px] w-[38%] rounded-full" style={{ background: ink }} />
            {[86, 64, 78, 52].map((w, i) => (
              <span key={i} className={`block h-[6px] rounded-full ${i === 0 ? "mt-[9%]" : "mt-[5%]"}`} style={{ width: `${w}%`, background: ink }} />
            ))}
          </span>
        )}
      </span>
    </span>
  );
}

/** Each kind's colour, as its program marks its files (Word, Excel, PowerPoint, a PDF reader;
 * a page and any other file their own): every card's band, by its kind. */
const KIND_TONE: Record<Kind, string> = { doc: "#2b579a", sheet: "#217346", slides: "#c43e1c", pdf: "#a8251c", page: "#5b4bb7", other: "#7a5c2e" };

function Card({ title, sub, preview, menu, onOpen, open, closedWhy, testId, pending = false, hidden = false }: {
  title: string;
  /** left out by the search or filter (kept mounted so its title is still learnt) */
  hidden?: boolean;
  /** its name is not known yet (its access is being checked): a quiet line in its place */
  pending?: boolean;
  sub: string;
  preview: React.ReactNode;
  menu: CardMenu;
  onOpen: () => void;
  open: boolean;
  /** why it cannot be opened now (withheld, still being checked); null: it opens */
  closedWhy: string | null;
  testId?: string;
}) {
  const [menuOpen, setMenuOpen] = useState(false);
  return (
    <li className="group relative" data-testid={testId} hidden={hidden}>
      <button
        type="button"
        onClick={onOpen}
        disabled={!!closedWhy}
        aria-pressed={open}
        title={closedWhy ?? undefined}
        className={`block w-full overflow-hidden rounded-[14px] border bg-bg text-left transition-colors duration-150 hover:border-border-strong disabled:cursor-default ${open ? "border-border-strong" : "border-border"}`}
      >
        {preview}
        <span className="block border-t border-border px-[5%] pb-[5.5%] pt-[5%]">
          {pending ? (
            <span className="block py-[5px]" data-testid="library-title-skeleton">
              <span aria-hidden className="block h-[14px] w-[58%] rounded-[4px] bg-[color-mix(in_srgb,var(--fg)_8%,transparent)]" />
              <span className="sr-only">{title}</span>
            </span>
          ) : (
            <span className={`block truncate text-[18px] leading-6 ${closedWhy ? "text-muted" : "text-fg"}`}>{title}</span>
          )}
          <span className="mt-1 block truncate text-[15.5px] leading-5 text-muted">{sub}</span>
        </span>
      </button>
      {menu.length > 0 && (
        <span className="absolute right-3 top-3">
          <button
            type="button"
            aria-label={`More for ${title}`}
            aria-expanded={menuOpen}
            onClick={() => setMenuOpen((v) => !v)}
            className={`flex size-8 items-center justify-center rounded-lg bg-bg/90 text-muted shadow-[0_0_0_1px_rgb(0_0_0/0.08)] transition-opacity hover:text-fg ${menuOpen ? "opacity-100" : "opacity-100 sm:opacity-0 sm:group-hover:opacity-100 sm:focus:opacity-100"}`}
          >
            <Ellipsis className="size-4" aria-hidden />
          </button>
          {menuOpen && (
            <span role="menu" className="absolute right-0 top-full z-20 mt-1 flex w-48 flex-col rounded-lg border border-border bg-raised p-1 shadow-pop" onMouseLeave={() => setMenuOpen(false)}>
              {menu.map((m) => (
                <button key={m.label} type="button" role="menuitem" onClick={() => (setMenuOpen(false), m.onSelect())} className={`rounded-md px-2.5 py-1.5 text-left text-[13px] hover:bg-hover ${m.danger ? "text-late" : "text-fg"}`}>
                  {m.label}
                </button>
              ))}
            </span>
          )}
        </span>
      )}
    </li>
  );
}

/** What the sheet says when its content is not shown (withheld, could not be checked). */
function SheetNote({ text }: { text: string }) {
  return <span className="flex h-full items-center justify-center px-6 text-center text-[12.5px] text-neutral-500">{text}</span>;
}

/** The text of a node of a co-edited document (its runs joined; nothing of ours added). */
function textOf(n: unknown): string {
  if (n instanceof Y.XmlText) return (n.toDelta() as { insert?: unknown }[]).map((d) => (typeof d.insert === "string" ? d.insert : "")).join("");
  if (n instanceof Y.XmlElement) return n.toArray().map(textOf).join(n.nodeName === "tableRow" ? "   " : n.nodeName.endsWith("List") ? "\n" : "");
  return "";
}

export type DocLine = { heading: number | null; text: string };
/** A co-edited document's first blocks, as it reads (its headings kept as headings). */
export function docLines(doc: Y.Doc, most = 12): DocLine[] {
  const out: DocLine[] = [];
  for (const el of doc.getXmlFragment("default").toArray()) {
    if (out.length >= most) break;
    if (!(el instanceof Y.XmlElement)) continue;
    const level = el.nodeName === "heading" ? Number(el.getAttribute("level")) || 1 : null;
    for (const line of textOf(el).split("\n")) {
      const text = line.trim();
      if (text) out.push({ heading: level, text: el.nodeName.endsWith("List") ? `• ${text}` : text });
    }
  }
  return out.slice(0, most);
}

/** A co-edited document's top, drawn from its own content (the same updates its editor reads). */
function DocPreview({ item }: { item: SharedItem }) {
  const [lines, setLines] = useState<DocLine[] | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  useEffect(() => {
    let gone = false;
    Promise.resolve()
      .then(() => versionDoc(item.id, item.seq))
      .then(
      (doc) => {
        if (gone) return;
        setLines(docLines(doc));
        doc.destroy();
      },
      (e) => !gone && setProblem(plainError(e)),
    );
    return () => {
      gone = true;
    };
  }, [item.id, item.seq]);
  if (problem) return <SheetNote text={`Its preview could not be read: ${problem}`} />;
  if (!lines) return <span className="block px-[9%] pt-[9%]" data-testid="library-skeleton"><span className="block h-[11px] w-[38%] rounded-full bg-[#dddcd6]" /></span>;
  if (!lines.length) return <SheetNote text="Empty so far" />;
  return (
    <span className="block h-full overflow-hidden px-[7%] pt-[6%] text-neutral-900" data-testid="library-doc-preview">
      {lines.map((l, i) =>
        l.heading ? (
          <span key={i} className={`block truncate font-semibold tracking-[-0.01em] ${l.heading <= 1 ? "mb-1 text-[14px]" : "mb-0.5 mt-1 text-[11.5px]"}`}>{l.text}</span>
        ) : (
          <span key={i} className="mb-0.5 block text-[10px] leading-[1.45] text-neutral-700">{l.text}</span>
        ),
      )}
    </span>
  );
}

// Claude's gallery: big cards, two to a row at about 1000 px of content, three from about 1250 px
const GRID = "grid grid-cols-1 gap-x-7 gap-y-8 sm:grid-cols-[repeat(auto-fill,minmax(320px,1fr))]";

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

type Act = {
  open: (f: MadeFile) => void;
  rename: (title: string, save: (name: string) => Promise<void>) => void;
  changed: () => void;
  tell: (text: string, undo?: () => Promise<void>) => void;
  /** what a card shows of itself once known (its title, file name): what search matches */
  shows: (key: string, words: string) => void;
};

/** An entry's words a search matches: everything its card says (its title as shown, file name,
 * type word, chat, owner), lower-cased. Every word of the search must be among them. */
export function matches(query: string, words: (string | null | undefined)[]): boolean {
  const hay = words.filter(Boolean).join(" ").toLowerCase();
  return query.toLowerCase().split(/\s+/).filter(Boolean).every((w) => hay.includes(w));
}

function MadeCard({ file, chosen, act, hidden }: { file: MadeFile; chosen: boolean; act: Act; hidden: boolean }) {
  const router = useRouter();
  const { state, retry } = useThumb(file.withheld ? null : madeThumb(file));
  const shown: ThumbState = file.withheld ? { k: "withheld", reason: file.withheld } : state;
  const name = knownName(file, shown) ?? "";
  const closed = madeClosed(file, shown);
  const share = async () => {
    if (file.shared_item) return router.push(file.shared_item);
    if (!file.answer_id) return;
    try {
      const it = await createSharedItem({ kind: kindOf(file.kind) === "page" ? "page" : "file", title: name, answer_id: file.answer_id, file_id: file.file_id });
      router.push(`${it.url}?share=1`);
    } catch (e) {
      act.tell(`It could not be shared: ${plainError(e)}`);
    }
  };
  const remove = async () => {
    try {
      await markMadeFile(file.file_id, { removed: true });
      act.changed();
      act.tell(`Removed ${name} from your library. Its chat still has it.`, async () => {
        await markMadeFile(file.file_id, { removed: false });
        act.changed();
      });
    } catch (e) {
      act.tell(`It could not be removed: ${plainError(e)}`);
    }
  };
  const menu: CardMenu = closed
    ? shown.k === "failed" ? [{ label: "Check again", onSelect: retry }] : []
    : [
        ...(file.conversation_id ? [{ label: "Open chat", onSelect: () => router.push(`/ask?c=${encodeURIComponent(file.conversation_id!)}`) }] : []),
        { label: file.shared_item ? "Open shared copy" : "Share", onSelect: () => void share() },
        { label: "Rename", onSelect: () => act.rename(name, async (next) => { await markMadeFile(file.file_id, { name: next }); act.changed(); }) },
        { label: "Download", onSelect: () => void openApiFile(`/api/instruct/files/${encodeURIComponent(file.file_id)}`, { download: "" }) },
        { label: "Remove from library", onSelect: () => void remove(), danger: true },
      ];
  // its own title (the page's title, the document's first line) unless the person named it
  const label = !name ? "Checking your access to this file" : file.made_name ? name : (shown.k === "ready" && shown.title) || stem(name);
  const { shows } = act;
  useEffect(() => {
    if (name) shows(`f:${file.file_id}`, `${label} ${name}`);
  }, [shows, file.file_id, label, name]);
  return (
    <Card
      testId="library-card"
      hidden={hidden}
      title={label}
      pending={!name}
      sub={closed && shown.k === "withheld" ? "Hidden from you now" : `${typeWord(file.kind)}${name && label !== stem(name) && label !== name ? ` · ${stem(name)}` : ""} · Edited ${ago(file.at)}`}
      preview={<Preview state={shown} tone={KIND_TONE[kindOf(file.kind)]} note={shown.k === "withheld" ? "Hidden from you now" : shown.k === "failed" ? shown.message : null} />}
      menu={menu}
      onOpen={() => act.open({ ...file, name })}
      open={chosen}
      closedWhy={closed}
    />
  );
}

function ItemCard({ item, act, mine, hidden }: { item: SharedItem; act: Act; mine: boolean; hidden: boolean }) {
  const router = useRouter();
  const thumbable = !item.withheld && (item.kind === "page" || item.kind === "file");
  const { state } = useThumb(thumbable ? `/api/shared/items/${encodeURIComponent(item.id)}/thumb` : null);
  const shown: ThumbState = item.withheld ? { k: "withheld", reason: item.withheld } : thumbable ? state : { k: "none" };
  const when = item.edited_at && !mine ? item.edited_at : item.updated_at;
  const menu: CardMenu = item.withheld
    ? []
    : [
        { label: "Open", onSelect: () => router.push(item.url) },
        ...(mine
          ? [
              { label: "Rename", onSelect: () => act.rename(item.title, async (title) => { await patchSharedItem(item.id, { title }); act.changed(); }) },
              {
                label: "Delete",
                danger: true,
                onSelect: () => {
                  if (!window.confirm(`Delete "${item.title}" for everyone it is shared with?`)) return;
                  deleteSharedItem(item.id).then(act.changed, (e) => act.tell(`It could not be deleted: ${plainError(e)}`));
                },
              },
            ]
          : []),
      ];
  const kind = itemKind(item);
  return (
    <Card
      testId="library-card"
      hidden={hidden}
      title={item.title}
      sub={item.withheld ? "Hidden from you now" : `${itemType(item)} · Edited ${ago(when)}${!mine && item.owner_name ? ` · ${item.owner_name}` : ""}`}
      preview={<Preview state={thumbable ? shown : null} tone={KIND_TONE[kind]} note={item.withheld ? "Hidden from you now" : null} content={!item.withheld && item.kind === "doc" ? <DocPreview item={item} /> : undefined} />}
      menu={menu}
      onOpen={() => router.push(item.url)}
      open={false}
      closedWhy={item.withheld ?? null}
    />
  );
}

type Sort = "edited" | "name";
type Entry = { key: string; title: string; at: string | null; made?: MadeFile; item?: SharedItem; mine?: boolean };

function sorted(list: Entry[], sort: Sort): Entry[] {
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

function Section({ title, entries, shown, empty, chosen, act, testId }: { title: string; entries: Entry[]; shown: (e: Entry) => boolean; empty: string; chosen: string | null; act: Act; testId: string }) {
  // every card stays mounted (a hidden one still learns its title, so a search can find it)
  const visible = entries.filter(shown).length;
  return (
    <section aria-label={title} className="space-y-4" data-testid={testId}>
      <h2 className="text-[15px] font-normal text-muted">{title}</h2>
      {visible === 0 && <p className="py-2 text-[13px] text-muted">{empty}</p>}
      {entries.length > 0 && (
        <ul className={GRID} hidden={visible === 0}>
          {entries.map((e) =>
            e.made
              ? <MadeCard key={e.key} file={e.made} chosen={chosen === e.made.file_id} act={act} hidden={!shown(e)} />
              : <ItemCard key={e.key} item={e.item!} mine={!!e.mine} act={act} hidden={!shown(e)} />,
          )}
        </ul>
      )}
    </section>
  );
}

function RenameBox({ title, onSave, onClose }: { title: string; onSave: (name: string) => Promise<void>; onClose: () => void }) {
  const [value, setValue] = useState(title);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  return (
    <Sheet open onOpenChange={(v) => !v && onClose()} title="Rename">
      <form
        className="space-y-3"
        onSubmit={async (e) => {
          e.preventDefault();
          setBusy(true);
          setProblem(null);
          try {
            await onSave(value.trim());
            onClose();
          } catch (err) {
            setProblem(plainError(err));
            setBusy(false);
          }
        }}
      >
        <input autoFocus value={value} onChange={(e) => setValue(e.target.value)} aria-label="Name" data-testid="library-rename-input" className="h-9 w-full rounded-lg border border-border bg-bg px-3 text-[13.5px] text-fg outline-none focus:border-border-strong" />
        {problem && <p className="text-[12.5px] text-late">{problem}</p>}
        <div className="flex justify-end gap-2">
          <button type="button" onClick={onClose} className="h-8 rounded-lg px-3 text-[13px] text-muted hover:text-fg">Cancel</button>
          <button type="submit" disabled={busy || !value.trim()} className="h-8 rounded-lg bg-fg px-3 text-[13px] font-medium text-bg disabled:opacity-50">Save</button>
        </div>
      </form>
    </Sheet>
  );
}

function Notices() {
  const [notices, setNotices] = useState<SharedNotice[]>([]);
  const load = useCallback(() => {
    getNotices().then((n) => setNotices(n?.notices ?? []), () => setNotices([]));
  }, []);
  useEffect(load, [load]);
  const unread = notices.filter((n) => !n.read);
  if (!unread.length) return null;
  return (
    <section data-testid="shared-notices">
      <div className="flex items-baseline justify-between pb-1">
        <p className="text-[12px] font-medium text-muted">New for you</p>
        <button type="button" className="text-[12px] text-faint hover:text-fg" onClick={() => void readNotices().then((n) => setNotices(n?.notices ?? []))}>
          Mark all read
        </button>
      </div>
      <ul className="-mx-2.5 space-y-0.5">
        {unread.map((n) => (
          <li key={n.id}>
            <Link href={`/shared/${n.item_id}`} onClick={() => void readNotices([n.id])} className="flex h-9 w-full items-center gap-2.5 rounded-lg px-2.5 text-[13.5px] hover:bg-hover">
              <span className="min-w-0 flex-1 truncate text-fg">{`${n.actor_name} ${n.kind === "mention" ? "mentioned you in" : "shared"} ${n.item_title}`}</span>
              <span className="shrink-0 text-[12px] text-faint tabular-nums">{formatDateTime(n.created_at)}</span>
            </Link>
          </li>
        ))}
      </ul>
    </section>
  );
}

type Loaded = { made: MadeFile[]; mine: SharedItem[]; shared: SharedItem[]; notKept: string | null; gone: GoneFile[] };

export function Library() {
  const [data, setData] = useState<Loaded | null>(null);
  const [problems, setProblems] = useState<string[]>([]);
  const [round, setRound] = useState(0);
  const [query, setQuery] = useState("");
  const [sort, setSort] = useState<Sort>("edited");
  const [only, setOnly] = useState<"all" | Kind>("all");
  const [open, setOpen] = useState<MadeFile | null>(null);
  const [renaming, setRenaming] = useState<{ title: string; save: (name: string) => Promise<void> } | null>(null);
  const [told, setTold] = useState<{ text: string; undo?: () => Promise<void> } | null>(null);
  const [showRemoved, setShowRemoved] = useState(false);
  const [showGone, setShowGone] = useState(false);
  const referencedRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const ctl = new AbortController();
    // each read stands alone: one that fails is said, the others still show
    const said: string[] = [];
    Promise.all([
      listMadeFiles(ctl.signal, true).catch((e) => (said.push(`Your files could not be read: ${plainError(e)}`), null)),
      listSharedItems("mine", ctl.signal).catch((e) => (said.push(`Your shared items could not be read: ${plainError(e)}`), null)),
      listSharedItems("shared", ctl.signal).catch((e) => (said.push(`What is shared with you could not be read: ${plainError(e)}`), null)),
    ]).then(([made, mine, shared]) => {
      if (ctl.signal.aborted) return;
      setProblems(said);
      setData({
        made: made?.items ?? [],
        mine: mine?.items ?? [],
        shared: shared?.items ?? [],
        notKept: made?.not_kept ? (made.not_kept_reason ?? null) : null,
        gone: made?.gone ?? [],
      });
    });
    return () => ctl.abort();
  }, [round]);

  // an old "Shared with me" link (?view=shared) opens at what was shared with you
  useEffect(() => {
    if (data && new URLSearchParams(window.location.search).get("view") === "shared") referencedRef.current?.scrollIntoView?.({ block: "start" });
  }, [data]);

  // what each made file's card shows of itself once its access is checked (the document's own
  // title, its name): 12-15 a search for "robertet" found nothing while four "Robertet Sage"
  // cards showed, because it matched only the name the list had (none until then)
  const [shownWords, setShownWords] = useState<Record<string, string>>({});
  const act: Act = useMemo(() => ({
    open: setOpen,
    rename: (title, save) => setRenaming({ title, save }),
    changed: () => setRound((n) => n + 1),
    tell: (text, undo) => setTold({ text, undo }),
    shows: (key, words) => setShownWords((cur) => (cur[key] === words ? cur : { ...cur, [key]: words })),
  }), []);

  const { created, referenced, shown, removed, kinds } = useMemo(() => {
    const s = sections(data?.made ?? [], data?.mine ?? [], data?.shared ?? []);
    const kindOfEntry = (e: Entry): Kind => (e.made ? kindOf(e.made.kind) : itemKind(e.item!));
    const shown = (e: Entry) =>
      (only === "all" || kindOfEntry(e) === only) &&
      matches(query, [e.title, shownWords[e.key], e.made ? typeWord(e.made.kind) : itemType(e.item!), e.made?.chat_title, e.item?.owner_name]);
    return {
      created: sorted(s.created, sort),
      referenced: sorted(s.referenced, sort),
      shown,
      removed: (data?.made ?? []).filter((f) => f.removed),
      kinds: new Set([...s.created, ...s.referenced].map(kindOfEntry)),
    };
  }, [data, query, sort, only, shownWords]);

  return (
    <div className="mx-auto w-full max-w-[1500px] space-y-9" data-testid="library">
      <Notices />
      <div className="flex flex-wrap items-center gap-3">
        <label className="flex h-9 min-w-0 flex-1 items-center gap-2 rounded-lg border border-border bg-bg px-3 text-[13px] focus-within:border-border-strong">
          <Search className="size-4 shrink-0 text-faint" strokeWidth={2} aria-hidden />
          <input value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Search artifacts" aria-label="Search artifacts" data-testid="library-search" className="min-w-0 flex-1 bg-transparent text-[13px] text-fg outline-none placeholder:text-faint" />
        </label>
        <label className="flex h-9 items-center gap-2 text-[13px] text-muted">
          Sort
          <select value={sort} onChange={(e) => setSort(e.target.value as Sort)} data-testid="library-sort" className="h-9 rounded-lg border border-border bg-bg px-2 text-[13px] text-fg outline-none">
            <option value="edited">Last edited</option>
            <option value="name">Name</option>
          </select>
        </label>
      </div>
      {kinds.size > 1 && (
        <div role="group" aria-label="Show" className="-mt-3 flex flex-wrap gap-2" data-testid="library-filters">
          {([["all", "All"], ...FILTERS.filter(([k]) => kinds.has(k))] as const).map(([k, label]) => (
            <button
              key={k}
              type="button"
              aria-pressed={only === k}
              onClick={() => setOnly(k)}
              className={`h-8 rounded-lg border px-3.5 text-[13px] transition-colors ${only === k ? "border-transparent bg-[color-mix(in_srgb,var(--fg)_8%,transparent)] font-medium text-fg" : "border-border bg-bg text-muted hover:border-border-strong hover:text-fg"}`}
            >
              {label}
            </button>
          ))}
        </div>
      )}
      {told && (
        <p role="status" className="flex items-center gap-3 text-[13px] text-fg" data-testid="library-told">
          <span className="min-w-0 flex-1">{told.text}</span>
          {told.undo && (
            <button type="button" className="text-[13px] font-medium text-fg underline underline-offset-2" onClick={() => void told.undo!().then(() => setTold(null), (e) => setTold({ text: `It could not be undone: ${plainError(e)}` }))}>
              Undo
            </button>
          )}
          <button type="button" className="text-[13px] text-muted hover:text-fg" onClick={() => setTold(null)}>Dismiss</button>
        </p>
      )}
      {problems.map((p) => (
        <p key={p} role="alert" className="text-[12.5px] text-late">{p}</p>
      ))}
      {data === null ? (
        <SkeletonRows label="Loading your artifacts" />
      ) : (
        <>
          <Section
            title="Created or edited"
            testId="library-created"
            entries={created}
            shown={shown}
            chosen={open?.file_id ?? null}
            act={act}
            empty={query.trim() ? "Nothing here matches that." : "Nothing yet. Ask for a document, a spreadsheet or a page in any chat; it is kept here."}
          />
          <div ref={referencedRef} className="scroll-mt-4">
            <Section
              title="Referenced"
              testId="library-referenced"
              entries={referenced}
              shown={shown}
              chosen={null}
              act={act}
              empty={query.trim() ? "Nothing here matches that." : "Nothing shared with you yet. What a colleague shares with you shows here."}
            />
          </div>
          {data.notKept && (
            <section className="space-y-2" data-testid="library-made-not-kept">
              <p className="text-[12.5px] text-muted">
                {data.notKept}
                {data.gone.length > 0 && (
                  <>
                    {" "}
                    <button type="button" className="text-[12.5px] text-muted underline underline-offset-2 hover:text-fg" onClick={() => setShowGone((v) => !v)} aria-expanded={showGone}>
                      {showGone ? "Hide them" : "Which ones"}
                    </button>
                  </>
                )}
              </p>
              {showGone && (
                <ul className="space-y-1" data-testid="library-gone">
                  {data.gone.map((g, i) => (
                    <li key={i} className="flex items-center gap-3 text-[13px]">
                      <span className="min-w-0 flex-1 truncate text-muted">
                        {g.name ?? "A file"}
                        {g.at ? ` · made ${ago(g.at)}` : ""}
                        {g.chat_title ? ` in "${g.chat_title}"` : ""}
                        {g.elsewhere ? " · kept under another account" : ""}
                      </span>
                      {g.conversation_id && (
                        <Link href={`/ask?c=${encodeURIComponent(g.conversation_id)}`} className="shrink-0 text-fg underline underline-offset-2">
                          Open chat
                        </Link>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </section>
          )}
          {removed.length > 0 && (
            <section className="space-y-2" data-testid="library-removed">
              <button type="button" className="text-[12.5px] text-muted hover:text-fg" onClick={() => setShowRemoved((v) => !v)} aria-expanded={showRemoved}>
                {removed.length} removed from your library {showRemoved ? "(hide)" : "(show)"}
              </button>
              {showRemoved && (
                <ul className="space-y-1">
                  {removed.map((f) => (
                    <li key={f.file_id} className="flex items-center gap-3 text-[13px]">
                      <span className="min-w-0 flex-1 truncate text-muted">{f.name ?? "A file of yours (its access is checked when you put it back)"}</span>
                      <button type="button" className="text-fg underline underline-offset-2" onClick={() => markMadeFile(f.file_id, { removed: false }).then(act.changed, (e) => act.tell(`It could not be put back: ${plainError(e)}`))}>
                        Put back
                      </button>
                    </li>
                  ))}
                </ul>
              )}
            </section>
          )}
        </>
      )}
      {open && (
        <Sheet open onOpenChange={(v) => !v && setOpen(null)} title={open.name ?? ""} bodyClassName="p-0 flex min-h-0 flex-col" className="sm:h-[calc(100dvh-16px)] sm:w-[min(1040px,calc(100vw-16px))]">
          <div className="flex min-h-0 flex-1 flex-col" data-testid="library-viewer">
            <AskSidePanelContent artifact={madeArtifact(open)} />
          </div>
        </Sheet>
      )}
      {renaming && <RenameBox title={renaming.title} onSave={renaming.save} onClose={() => setRenaming(null)} />}
    </div>
  );
}
