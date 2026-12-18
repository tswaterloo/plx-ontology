"use client";

// The person's artifacts in the sidebar itself (owner 12-18), as Claude's sidebar lists recent
// chats: what they made or edited, newest first, each with its type; a short list that expands to
// every one of them (the sidebar scrolls), then "All artifacts" for the library page. A made file
// opens in Ask's side-panel viewer over the page they are on; a shared item opens its own page.
// The same listings and the same rule as the library (library-model): a made file the listing did
// not decide for the person shows nothing of itself until its own read decides it.
import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import { Sheet } from "@/components/ui/sheet";
import { fastLazy } from "@/lib/fast-lazy";
import { plainError } from "@/lib/errors";
import { decideMadeFiles, listMadeFiles, listSharedItems, type MadeFile } from "@/lib/shared/api";
import {
  KIND_TONE,
  itemKind,
  kindOf,
  knownName,
  madeArtifact,
  madeClosed,
  madeLabel,
  sections,
  sorted,
  type Entry,
  type Kind,
  type ThumbState,
} from "@/components/shared/library-model";

const AskSidePanelContent = fastLazy(() => import("@/components/ask-side-panel").then((m) => m.AskSidePanelContent));

/** How many rows show before "Show more": display paging only; "Show more" lists every one. */
export const SIDEBAR_ARTIFACTS_SHORT = 6;
/** A kind as the sidebar labels it: the program's own short word. */
export const KIND_LABEL: Record<Kind, string> = { doc: "Doc", sheet: "Sheet", page: "Page", slides: "Slides", pdf: "PDF", other: "File" };
/** A list older than this is read again when the person moves to another page. */
const FRESH_MS = 30_000;

type Loaded = { entries: Entry[]; problems: string[] };

/** Every artifact the person made or edited, newest first (the library's "Created or edited"). */
export async function loadSidebarArtifacts(signal?: AbortSignal): Promise<Loaded> {
  const problems: string[] = [];
  const [made, mine, shared] = await Promise.all([
    listMadeFiles(signal).catch((e) => (problems.push(`Your files could not be read: ${plainError(e)}`), null)),
    listSharedItems("mine", signal).catch((e) => (problems.push(`Your shared items could not be read: ${plainError(e)}`), null)),
    listSharedItems("shared", signal).catch((e) => (problems.push(`What is shared with you could not be read: ${plainError(e)}`), null)),
  ]);
  const { created } = sections(made?.items ?? [], mine?.items ?? [], shared?.items ?? []);
  return { entries: sorted(created, "edited"), problems };
}

function TypeTag({ kind }: { kind: Kind }) {
  return (
    <span className="side-art-type shrink-0 text-[11px] font-medium tracking-[0.01em]" style={{ color: KIND_TONE[kind] }} data-testid="sidebar-artifact-type">
      {KIND_LABEL[kind]}
    </span>
  );
}

const ROW = "nav-a !h-auto min-h-[30px] w-full gap-2 py-1 pr-2 pl-2.5 text-left";

/** What the one decision read said of a file the listing left undecided, kept by file id. */
type Decision = { k: "withheld"; reason: string } | { k: "open"; name: string } | { k: "failed"; message: string };

/** Decides every shown file the listing did not decide, in one request (the door state is read
 * once for all, not once per file: one thumbnail read per row took 25 s), asking again only for
 * a file not yet asked. A file left out of the answer is not one of theirs: said, never guessed. */
function useDecisions(files: MadeFile[], listing: unknown): Record<string, Decision> {
  // a decision belongs to the listing it was read for: a listing read again decides again
  const [got, setGot] = useState<{ listing: unknown; by: Record<string, Decision> }>({ listing, by: {} });
  const asked = useRef<{ listing: unknown; ids: Set<string> }>({ listing, ids: new Set() });
  if (asked.current.listing !== listing) asked.current = { listing, ids: new Set() };
  const need = files.filter((f) => f.decided === false && !f.withheld).map((f) => f.file_id);
  const key = need.join(",");
  useEffect(() => {
    const ids = key ? key.split(",").filter((id) => !asked.current.ids.has(id)) : [];
    if (!ids.length) return;
    const c = new AbortController();
    let done = false;
    const mine = asked.current;
    ids.forEach((id) => mine.ids.add(id));
    decideMadeFiles(ids, c.signal).then(
      (items) => {
        done = true;
        if (c.signal.aborted) return;
        const next: Record<string, Decision> = {};
        for (const id of ids) {
          const it = items.find((i) => i.file_id === id);
          next[id] = !it
            ? { k: "failed", message: "It is not one of your files." }
            : it.withheld
              ? { k: "withheld", reason: it.withheld }
              : it.name
                ? { k: "open", name: it.name }
                : { k: "failed", message: "The server gave no name for it." };
        }
        setGot((g) => ({ listing, by: { ...(g.listing === listing ? g.by : {}), ...next } }));
      },
      (e) => {
        done = true;
        if (c.signal.aborted) return;
        ids.forEach((id) => mine.ids.delete(id));
        const message = plainError(e);
        setGot((g) => ({ listing, by: { ...(g.listing === listing ? g.by : {}), ...Object.fromEntries(ids.map((id) => [id, { k: "failed", message } as Decision])) } }));
      },
    );
    return () => {
      c.abort();
      if (!done) ids.forEach((id) => mine.ids.delete(id));   // cut off before it answered: asked again
    };
  }, [key, listing]);
  return got.listing === listing ? got.by : {};
}

function MadeRow({ file, decision, onOpen }: { file: MadeFile; decision?: Decision; onOpen: (f: MadeFile) => void }) {
  const shown: ThumbState = file.withheld
    ? { k: "withheld", reason: file.withheld }
    : !decision
      ? { k: "deciding" }
      : decision.k === "withheld"
        ? { k: "withheld", reason: decision.reason }
        : decision.k === "failed"
          ? { k: "failed", message: decision.message }
          : { k: "none", name: decision.name };
  const name = knownName(file, shown);
  const closed = madeClosed(file, shown);
  // the file's own name as the viewer's header says it, less the extension: never the title
  // written inside the file (three quotations all read "QUOTATION"); a name the person gave it
  // here is theirs as it is
  const label = !name ? null : madeLabel(file, name);
  return (
    <button
      type="button"
      onClick={() => onOpen({ ...file, name })}
      disabled={!!closed}
      title={closed ?? label ?? undefined}
      data-testid="sidebar-artifact"
      className={`${ROW} disabled:cursor-default`}
    >
      {label ? (
        <span className="min-w-0 flex-1 truncate text-[13.5px] leading-snug">{label}</span>
      ) : (
        <span className="min-w-0 flex-1 py-[3px]" aria-label={closed ?? "Checking your access to this file"}>
          <span aria-hidden className="block h-[10px] w-[70%] rounded-[3px] bg-[color-mix(in_srgb,var(--w-ink)_9%,transparent)]" />
        </span>
      )}
      <TypeTag kind={kindOf(file.kind)} />
    </button>
  );
}

/** ``onLayout``: told the list's shape (rows shown, open) whenever it changes, so the sidebar's
 * glide pill re-measures what it highlights below the list. */
export function SidebarArtifacts({ path, open, onNavigate, onLayout }: { path: string; open: boolean; onNavigate: () => void; onLayout?: (shape: string) => void }) {
  const [data, setData] = useState<Loaded | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const [all, setAll] = useState(false);
  const [viewing, setViewing] = useState<MadeFile | null>(null);
  const loadedAt = useRef(0);
  const [round, setRound] = useState(0);
  const load = useCallback(() => {
    loadedAt.current = 0;
    setRound((n) => n + 1);
  }, []);

  // read on first show, and again on a page change once it is older than FRESH_MS (a file just
  // made in Ask shows when the person moves on); a read cut off before it answered is read again
  useEffect(() => {
    if (loadedAt.current && Date.now() - loadedAt.current <= FRESH_MS) return;
    const c = new AbortController();
    let answered = false;
    loadedAt.current = Date.now();
    loadSidebarArtifacts(c.signal).then(
      (got) => {
        answered = true;
        if (c.signal.aborted) return;
        setData(got);
        setFailed(null);
      },
      (e) => {
        answered = true;
        if (!c.signal.aborted) setFailed(plainError(e));
      },
    );
    return () => {
      c.abort();
      if (!answered) loadedAt.current = 0;
    };
  }, [path, round]);

  const entries = data?.entries ?? [];
  const shown = all ? entries : entries.slice(0, SIDEBAR_ARTIFACTS_SHORT);
  const more = entries.length - shown.length;
  const decisions = useDecisions(shown.flatMap((e) => (e.made ? [e.made] : [])), data);
  const onLibrary = path === "/artifacts" || path.startsWith("/shared");
  const shape = `${open ? 1 : 0}:${data ? shown.length : -1}:${failed ? 1 : 0}:${data?.problems.length ?? 0}`;
  useEffect(() => {
    onLayout?.(shape);
  }, [shape, onLayout]);

  return (
    <div data-group="artifacts" data-testid="sidebar-artifacts">
      {open && (
        <ul className="mt-0.5 space-y-0.5 pl-3" data-testid="sidebar-artifacts-list">
          {data === null && !failed && (
            <li className="px-2.5 py-1.5 text-[12.5px] text-[var(--w-ink-3)]" aria-busy>Loading your artifacts</li>
          )}
          {failed && (
            <li role="alert" className="px-2.5 py-1 text-[12.5px] text-[var(--w-ink-2)]">
              Your artifacts could not be read: {failed}{" "}
              <button type="button" className="underline underline-offset-2" onClick={load}>Try again</button>
            </li>
          )}
          {data?.problems.map((p) => (
            <li key={p} role="alert" className="px-2.5 py-1 text-[12.5px] text-[var(--w-ink-2)]">{p}</li>
          ))}
          {data && entries.length === 0 && !data.problems.length && (
            <li className="px-2.5 py-1 text-[12.5px] text-[var(--w-ink-3)]">Nothing yet. What you make in Ask is kept here.</li>
          )}
          {shown.map((e) => (
            <li key={e.key}>
              {e.made ? (
                <MadeRow file={e.made} decision={decisions[e.made.file_id]} onOpen={(f) => { onNavigate(); setViewing(f); }} />
              ) : e.item!.withheld ? (
                <button type="button" disabled title={e.item!.withheld} data-testid="sidebar-artifact" className={`${ROW} disabled:cursor-default`}>
                  <span className="min-w-0 flex-1 truncate text-[13.5px] leading-snug text-[var(--w-ink-3)]">Hidden from you now</span>
                  <TypeTag kind={itemKind(e.item!)} />
                </button>
              ) : (
                <Link
                  href={e.item!.url}
                  prefetch={false}
                  onClick={onNavigate}
                  title={e.title}
                  data-testid="sidebar-artifact"
                  className={ROW}
                >
                  <span className="min-w-0 flex-1 truncate text-[13.5px] leading-snug">{e.title}</span>
                  <TypeTag kind={itemKind(e.item!)} />
                </Link>
              )}
            </li>
          ))}
          {(more > 0 || all) && entries.length > SIDEBAR_ARTIFACTS_SHORT && (
            <li>
              <button
                type="button"
                onClick={() => setAll((v) => !v)}
                aria-expanded={all}
                data-testid="sidebar-artifacts-more"
                className="w-full cursor-pointer rounded-[9px] px-2.5 py-1 text-left text-[12.5px] text-[var(--w-ink-3)] hover:bg-[var(--w-glass-hover)] hover:text-[var(--w-ink)]"
              >
                {all ? "Show fewer" : `Show ${more} more`}
              </button>
            </li>
          )}
          <li>
            <Link
              href="/artifacts"
              prefetch={false}
              onClick={onNavigate}
              data-testid="sidebar-artifacts-all"
              className={`${ROW} ${onLibrary ? "text-[var(--w-ink)]" : "text-[var(--w-ink-2)]"}`}
            >
              <span className="min-w-0 flex-1 truncate text-[13.5px] font-medium leading-snug">All artifacts</span>
            </Link>
          </li>
        </ul>
      )}
      {viewing && (
        <Sheet open onOpenChange={(v) => !v && setViewing(null)} title={viewing.name ?? ""} bodyClassName="p-0 flex min-h-0 flex-col" className="sm:h-[calc(100dvh-16px)] sm:w-[min(1040px,calc(100vw-16px))]">
          <div className="flex min-h-0 flex-1 flex-col" data-testid="sidebar-artifact-viewer">
            <AskSidePanelContent artifact={madeArtifact(viewing)} />
          </div>
        </Sheet>
      )}
    </div>
  );
}
