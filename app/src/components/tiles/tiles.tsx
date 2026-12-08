"use client";

// Home and Insights tiles as saved questions (operator_api/tiles.py). A tile is a question in
// plain words; its answer is the Ask model's, reasoned over what the reader may read and pinned
// with how it was worked out. The pinned answer shows at once; the server asks it again in the
// background only when the data it read has changed (and it was looked at), so this side only
// says which tiles are on screen and reads the board again while any is being worked out.
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { AnswerCharts } from "@/components/answer-chart";
import { RichText } from "@/components/rich-text";
import { addTile, askTileAgain, getTiles, openTile, removeTile, shareTile, tilesSeen, type TileBoard, type TileFace, type TileOpened } from "@/lib/api";
import { plainError } from "@/lib/errors";
import { formatDateTime } from "@/lib/format";
import { cn } from "@/lib/cn";
import { checkedLine } from "@/lib/checked";

// ---- one board per page, shared by every tile on it ---------------------------------------------

type BoardState = { board: TileBoard | null; error: unknown };
let state: BoardState = { board: null, error: null };
const listeners = new Set<() => void>();
let loading: Promise<void> | null = null;
let timer: ReturnType<typeof setTimeout> | null = null;
let waits = 0;
const pendingSeen = new Set<string>();
let seenTimer: ReturnType<typeof setTimeout> | null = null;

function emit(next: BoardState) {
  state = next;
  listeners.forEach((l) => l());
}

const WORKING: ReadonlySet<string> = new Set(["new", "wanted", "asking", "withheld"]);

/** Read the board again; while a tile on it is being worked out, read it again after a wait that
 *  grows (4 s, then up to 30 s), so a long answer never keeps a request going every few seconds. */
export function reloadTiles(): Promise<void> {
  if (loading) return loading;
  loading = getTiles()
    .then((board) => emit({ board, error: null }), (error) => emit({ ...state, error }))
    .finally(() => {
      loading = null;
      if (timer) clearTimeout(timer);
      timer = null;
      const working = state.board?.tiles.some((t) => WORKING.has(t.status) && seenOnce.has(t.id));
      if (working && listeners.size > 0) {
        waits += 1;
        timer = setTimeout(() => void reloadTiles(), Math.min(30_000, 4_000 * waits));
      } else {
        waits = 0;
      }
    });
  return loading;
}

const seenOnce = new Set<string>();

/** A tile came on screen (scrolled into view) or was opened: the server asks one never answered
 *  and checks one answered against the data it read. Sent together, a moment after the screen
 *  settles. The only caller of ``tilesSeen``: reading the board again (``reloadTiles``, its
 *  timer) never says a tile was seen. */
function markSeen(id: string) {
  seenOnce.add(id);
  pendingSeen.add(id);
  if (seenTimer) return;
  seenTimer = setTimeout(() => {
    const ids = [...pendingSeen];
    pendingSeen.clear();
    seenTimer = null;
    tilesSeen(ids).then(() => {
      waits = 0;
      void reloadTiles();
    }, (error) => emit({ ...state, error }));
  }, 400);
}

export function useTiles(): BoardState & { reload: () => Promise<void> } {
  const snap = useSyncExternalStore(
    (l) => {
      listeners.add(l);
      return () => listeners.delete(l);
    },
    () => state,
    () => state,
  );
  useEffect(() => {
    if (!state.board && !loading) void reloadTiles();
  }, []);
  return { ...snap, reload: reloadTiles };
}

// ---- one tile ---------------------------------------------------------------------------------

function asOfLine(t: TileFace): string | null {
  if (t.as_of) return `Data as of ${formatDateTime(t.as_of)}`;
  if (t.asked_at) return `Worked out ${formatDateTime(new Date(t.asked_at * 1000).toISOString())}`;
  return null;
}

function changedLine(t: TileFace): string | null {
  const c = t.changed;
  if (!c) return null;
  if (c.why === "data") return c.moved.length ? `Updated because ${c.moved.join(", ")} changed` : "Updated because its data changed";
  if (c.why === "access") return "Worked out again for your current access";
  return "Asked again";
}

export function TileCard({ tile, compact = false, onRemoved }: { tile: TileFace; compact?: boolean; onRemoved?: () => void }) {
  const ref = useRef<HTMLDivElement | null>(null);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  useEffect(() => {
    const el = ref.current;
    if (!el || typeof IntersectionObserver === "undefined") {
      markSeen(tile.id);
      return;
    }
    const io = new IntersectionObserver((entries) => {
      if (entries.some((e) => e.isIntersecting)) {
        markSeen(tile.id);
        io.disconnect();
      }
    });
    io.observe(el);
    return () => io.disconnect();
  }, [tile.id]);
  const act = useCallback(async (run: () => Promise<unknown>, after?: () => void) => {
    setBusy(true);
    setProblem(null);
    try {
      await run();
      after?.();
      waits = 0;
      await reloadTiles();
    } catch (e) {
      setProblem(plainError(e));
    } finally {
      setBusy(false);
    }
  }, []);
  const working = WORKING.has(tile.status) && !tile.text;
  const when = asOfLine(tile);
  const changed = changedLine(tile);
  return (
    <div ref={ref} data-testid="tile" data-tile={tile.id} className="flex min-w-0 flex-col gap-2 border-t border-border pt-3">
      <div className="flex items-start justify-between gap-3">
        <h3 className="min-w-0 text-[13.5px] font-semibold leading-snug text-fg">{tile.question}</h3>
        {tile.kind === "shared" && tile.shared_by ? <span className="shrink-0 text-[11.5px] text-muted">from {tile.shared_by}</span> : null}
      </div>
      {tile.text ? (
        <div className={cn("min-w-0 overflow-auto text-[13px] leading-relaxed text-fg", compact ? "max-h-[260px]" : "max-h-[420px]")} data-testid="tile-answer">
          <RichText rawText={tile.text} />
          {tile.charts.length > 0 ? <div className="mt-3"><AnswerCharts charts={tile.charts} caption={false} hideFooter /></div> : null}
        </div>
      ) : working ? (
        <p className="text-[13px] text-muted" data-testid="tile-working">Being worked out from the data. The answer appears here when it is ready.</p>
      ) : null}
      {tile.note ? <p className="text-[12px] text-muted" data-testid="tile-note">{tile.note}</p> : null}
      {problem ? <p role="alert" className="text-[12px] text-late">{problem}</p> : null}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[12px] text-muted">
        {when ? <span data-testid="tile-as-of">{when}</span> : null}
        {changed ? <span data-testid="tile-changed">{changed}</span> : null}
        {tile.text && checkedLine(tile.checked) ? <span data-testid="tile-checked">{checkedLine(tile.checked)}</span> : null}
        {tile.text ? (
          <button type="button" className="underline-offset-2 hover:text-fg hover:underline" aria-expanded={open} onClick={() => { if (!open) markSeen(tile.id); setOpen((o) => !o); }} data-testid="tile-how">
            How this was worked out
          </button>
        ) : null}
        <button type="button" disabled={busy || tile.status === "asking"} className="underline-offset-2 hover:text-fg hover:underline disabled:opacity-50" onClick={() => void act(() => askTileAgain(tile.id))}>
          Ask again
        </button>
        {tile.kind === "mine" ? <ShareTile id={tile.id} /> : null}
        <button type="button" disabled={busy} className="underline-offset-2 hover:text-fg hover:underline disabled:opacity-50" onClick={() => void act(() => removeTile(tile.id), onRemoved)}>
          Remove
        </button>
      </div>
      {open ? <HowWorkedOut tile={tile} /> : null}
    </div>
  );
}

function ShareTile({ id }: { id: string }) {
  const [open, setOpen] = useState(false);
  const [to, setTo] = useState("");
  const [said, setSaid] = useState<string | null>(null);
  if (!open) {
    return <button type="button" className="underline-offset-2 hover:text-fg hover:underline" onClick={() => setOpen(true)}>Share</button>;
  }
  return (
    <form
      className="flex items-center gap-1.5"
      onSubmit={(e) => {
        e.preventDefault();
        if (!to.trim()) return;
        shareTile(id, to.trim()).then(
          (got) => setSaid(`Shared with ${got.shares.map((s) => s.recipient_name).join(", ")}. Each sees their own answer, worked out from what they may read.`),
          (err) => setSaid(plainError(err)),
        );
      }}
    >
      <input value={to} onChange={(e) => setTo(e.target.value)} placeholder="Colleague's email" aria-label="Colleague's email" className="h-6 w-44 rounded border border-border bg-surface px-1.5 text-[12px] text-fg" />
      <button type="submit" className="hover:text-fg">Share</button>
      {said ? <span className="text-[12px]">{said}</span> : null}
    </form>
  );
}

function HowWorkedOut({ tile }: { tile: TileFace }) {
  const [got, setGot] = useState<TileOpened | null>(null);
  const [error, setError] = useState<unknown>(null);
  useEffect(() => {
    const ctl = new AbortController();
    openTile(tile.id, ctl.signal).then(setGot, (e) => !ctl.signal.aborted && setError(e));
    return () => ctl.abort();
  }, [tile.id, tile.asked_at]);
  if (error) return <p className="text-[12px] text-late">{plainError(error)}</p>;
  if (!got) return <p className="text-[12px] text-muted">Reading how it was worked out</p>;
  const w = got.working;
  if (!w) return <p className="text-[12px] text-muted">{got.note ?? "Nothing to show yet."}</p>;
  return (
    <div className="space-y-3 border-l-2 border-border pl-3 text-[12.5px] text-fg" data-testid="tile-working-detail">
      {w.reasoning.length > 0 ? (
        <section>
          <h4 className="mb-1 font-semibold">Why</h4>
          <ul className="list-disc space-y-0.5 pl-4">{w.reasoning.map((r, i) => <li key={i}>{r}</li>)}</ul>
        </section>
      ) : null}
      {w.figures.length > 0 ? (
        <section>
          <h4 className="mb-1 font-semibold">Figures</h4>
          <ul className="space-y-0.5">{w.figures.map((f, i) => <li key={i} className="font-mono text-[12px]">{f}</li>)}</ul>
        </section>
      ) : null}
      {w.queries.length > 0 ? (
        <section>
          <h4 className="mb-1 font-semibold">What it read ({w.queries.length + w.queries_more})</h4>
          <ol className="space-y-2">
            {w.queries.map((q, i) => (
              <li key={i}>
                <div>{q.about}{q.records != null ? ` · ${q.records} rows` : ""}{q.as_of ? ` · as of ${formatDateTime(q.as_of)}` : ""}</div>
                {q.query ? <pre className="mt-1 overflow-auto whitespace-pre-wrap rounded bg-[var(--w-well)] p-2 text-[11.5px]">{q.query}</pre> : null}
              </li>
            ))}
          </ol>
          {w.queries_more > 0 ? <p className="mt-1 text-muted">{w.queries_more} more reads are in the full answer in Ask.</p> : null}
        </section>
      ) : null}
      {w.untraced.length > 0 ? (
        <section>
          <h4 className="mb-1 font-semibold">Not traced to a source</h4>
          <ul className="list-disc pl-4">{w.untraced.map((u, i) => <li key={i}>{u}</li>)}</ul>
        </section>
      ) : null}
      {w.sources.length > 0 ? (
        <section>
          <h4 className="mb-1 font-semibold">Data it was worked out from</h4>
          <p className="text-muted">It is worked out again when any of these change: {w.sources.map((s) => s.label).join(", ")}.</p>
        </section>
      ) : null}
      {got.changed?.before_text ? (
        <section>
          <h4 className="mb-1 font-semibold">The answer before{got.changed.before_as_of ? ` (data as of ${formatDateTime(got.changed.before_as_of)})` : ""}</h4>
          <div className="text-muted"><RichText rawText={got.changed.before_text} /></div>
        </section>
      ) : null}
    </div>
  );
}

// ---- adding one -------------------------------------------------------------------------------

export function AddTile({ place, onAdded }: { place: "home" | "insights"; onAdded?: (t: TileFace) => void }) {
  const [q, setQ] = useState("");
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  return (
    <form
      data-testid="add-tile"
      className="flex flex-wrap items-center gap-2"
      onSubmit={(e) => {
        e.preventDefault();
        const question = q.trim();
        if (!question || busy) return;
        setBusy(true);
        setProblem(null);
        addTile(question, place).then(
          (t) => {
            setQ("");
            onAdded?.(t);
            waits = 0;
            void reloadTiles();
          },
          (err) => setProblem(plainError(err)),
        ).finally(() => setBusy(false));
      }}
    >
      <input
        value={q}
        onChange={(e) => setQ(e.target.value)}
        placeholder="Add a tile or a chart: ask a question, for example “How are this quarter's sales tracking against last year? Show it as a chart.”"
        aria-label="Question for a new tile"
        className="h-8 min-w-[240px] flex-1 rounded-md border border-border bg-surface px-2.5 text-[13px] text-fg placeholder:text-muted"
      />
      <button type="submit" disabled={busy || !q.trim()} className="h-8 rounded-md border border-border px-3 text-[13px] text-fg hover:bg-hover disabled:opacity-50">
        Add tile
      </button>
      {problem ? <span role="alert" className="text-[12px] text-late">{problem}</span> : null}
    </form>
  );
}

// ---- the Insights board -----------------------------------------------------------------------

/** Insights: the questions suggested for the reader from what they do (never a department's set),
 *  their own and those shared with them, each with its pinned answer. Every other question is
 *  listed under "More questions" as words only (never asked) until the person adds it. */
export function TilesBoard() {
  const { board, error, reload } = useTiles();
  const [more, setMore] = useState(false);
  if (error && !board) {
    return (
      <div role="alert" className="text-[13px] text-late">
        {plainError(error)} <button type="button" className="underline" onClick={() => void reload()}>Try again</button>
      </div>
    );
  }
  if (!board) return <p className="text-[13px] text-muted">Reading your tiles</p>;
  const own = board.tiles.filter((t) => (t.kind === "mine" || t.kind === "shared") && t.place !== "home");
  const suggested = board.tiles.filter((t) => t.kind === "suggested");
  const asked = new Set([...own, ...suggested].map((t) => t.question));
  const others = board.tiles.filter((t) => t.kind === "default" && !asked.has(t.question));
  const sections: { name: string; tiles: TileFace[] }[] = [
    ...(suggested.length ? [{ name: "Suggested for you", tiles: suggested }] : []),
    ...(own.length ? [{ name: "Your questions", tiles: own }] : []),
  ];
  return (
    <div className="space-y-6" data-testid="tiles-board">
      <AddTile place="insights" />
      {board.note ? <p className="text-[12.5px] text-muted">{board.note}</p> : null}
      {board.suggested_note ? <p className="text-[12.5px] text-muted" data-testid="tiles-suggested-note">{board.suggested_note}</p> : null}
      {sections.map((s) => (
        <section key={s.name}>
          <h2 className="mb-1 text-[12px] font-semibold uppercase tracking-wide text-muted">{s.name}</h2>
          <div className="grid grid-cols-1 gap-x-8 gap-y-5 lg:grid-cols-2">
            {s.tiles.map((t) => <TileCard key={t.id} tile={t} />)}
          </div>
        </section>
      ))}
      {others.length > 0 ? (
        <section data-testid="tiles-more">
          <button type="button" className="text-[12px] font-semibold uppercase tracking-wide text-muted hover:text-fg" aria-expanded={more} onClick={() => setMore((o) => !o)}>
            More questions ({others.length})
          </button>
          {more ? (
            <ul className="mt-2 space-y-1.5">
              {others.map((t) => (
                <li key={t.id} className="flex items-baseline justify-between gap-3 border-t border-border pt-1.5 text-[13px] text-fg">
                  <span className="min-w-0">{t.question}</span>
                  <button type="button" className="shrink-0 text-[12px] text-muted underline-offset-2 hover:text-fg hover:underline" onClick={() => void addTile(t.question, "insights").then(() => reloadTiles(), (error) => emit({ ...state, error }))}>
                    Add as a tile
                  </button>
                </li>
              ))}
            </ul>
          ) : null}
        </section>
      ) : null}
    </div>
  );
}
