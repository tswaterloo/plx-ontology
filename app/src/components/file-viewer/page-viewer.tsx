"use client";

import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { filePageImage, getFilePages, type FilePagesData } from "@/lib/api";
import { cn } from "@/lib/cn";
import { ApiError, plainError } from "@/lib/errors";
import { ChevronDown, ChevronUp, Minus, Plus } from "@/lib/icons";

const ZOOMS = [0.5, 0.75, 1, 1.25, 1.5, 2, 3];
// the resolutions pages are drawn at (a few steps, so a zoom reuses a drawn page)
const DPIS = [72, 96, 128, 160, 200, 288];

/** The resolution a page shown ``cssWidth`` px wide needs on this screen. */
export function dpiFor(cssWidth: number, widthPt: number, ratio: number): number {
  const want = (cssWidth * ratio * 72) / Math.max(1, widthPt);
  return DPIS.find((d) => d >= want) ?? DPIS[DPIS.length - 1];
}

function Page({ handle, n, total, width, aspect, dpi, onSeen }: { handle: string; n: number; total: number; width: number; aspect: number; dpi: number; onSeen: (n: number, el: HTMLElement) => void }) {
  const ref = useRef<HTMLDivElement>(null);
  const [near, setNear] = useState(n <= 2);
  const [url, setUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const [ratio, setRatio] = useState(aspect);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    onSeen(n, el);
    if (near || typeof IntersectionObserver === "undefined") {
      if (typeof IntersectionObserver === "undefined") setNear(true);
      return;
    }
    const io = new IntersectionObserver((es) => es.some((e) => e.isIntersecting) && setNear(true), { rootMargin: "1600px 0px" });
    io.observe(el);
    return () => io.disconnect();
  }, [near, n, onSeen]);
  useEffect(() => {
    if (!near) return;
    const c = new AbortController();
    let made = "";
    setFailed(null);
    filePageImage(handle, n, dpi, c.signal)
      .then((b) => {
        made = URL.createObjectURL(b);
        setUrl((old) => {
          if (old) URL.revokeObjectURL(old);
          return made;
        });
      })
      .catch((e) => !c.signal.aborted && setFailed(e instanceof ApiError && e.detail ? e.detail : plainError(e)));
    return () => c.abort();
  }, [near, handle, n, dpi]);
  useEffect(() => () => void (url && URL.revokeObjectURL(url)), [url]);
  return (
    <figure ref={ref} data-page={n} data-testid="file-page" className="mx-auto space-y-1" style={{ width }}>
      <div className="relative bg-white shadow-sm ring-1 ring-black/10" style={{ width, height: Math.round(width * ratio) }}>
        {url ? (
          // eslint-disable-next-line @next/next/no-img-element
          <img
            src={url}
            alt={`Page ${n} of ${total}`}
            className="block h-full w-full"
            onLoad={(e) => {
              const img = e.currentTarget;
              if (img.naturalWidth) setRatio(img.naturalHeight / img.naturalWidth);
            }}
          />
        ) : failed ? (
          <p className="p-6 text-[13px] text-muted">{failed}</p>
        ) : null}
      </div>
      <figcaption className="text-center text-[11.5px] tabular-nums text-muted">
        {n} / {total}
      </figcaption>
    </figure>
  );
}

/** A file as its pages, as Word, PowerPoint, Excel or a PDF reader prints it: page by page,
 *  drawn when it comes near, with zoom and page navigation. ``fallback`` shows when the
 *  server cannot print it (said, with the reason, above it). */
export function PageViewer({ handle, fallback, className }: { handle: string; fallback?: ReactNode; className?: string }) {
  const [info, setInfo] = useState<FilePagesData | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [zoom, setZoom] = useState(1);
  const [fit, setFit] = useState(0);
  const [current, setCurrent] = useState(1);
  const [typed, setTyped] = useState("1");
  const scrollRef = useRef<HTMLDivElement>(null);
  const pagesRef = useRef(new Map<number, HTMLElement>());

  useEffect(() => {
    const c = new AbortController();
    setInfo(null);
    setError(null);
    getFilePages(handle, c.signal)
      .then((d) => !c.signal.aborted && setInfo(d))
      .catch((e) => !c.signal.aborted && setError(e instanceof ApiError && e.detail ? e.detail : plainError(e)));
    return () => c.abort();
  }, [handle]);

  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    const measure = () => setFit(Math.max(240, el.clientWidth - 48));
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, [info]);

  const onSeen = useCallback((n: number, el: HTMLElement) => {
    pagesRef.current.set(n, el);
  }, []);

  const onScroll = () => {
    const box = scrollRef.current;
    if (!box) return;
    const mid = box.scrollTop + box.clientHeight / 3;
    let at = 1;
    for (const [n, el] of pagesRef.current) if (el.offsetTop <= mid && n > at) at = n;
    if (at !== current) {
      setCurrent(at);
      setTyped(String(at));
    }
  };

  const go = (n: number) => {
    if (!info) return;
    const page = Math.max(1, Math.min(info.pages, n));
    const el = pagesRef.current.get(page);
    if (el && scrollRef.current) scrollRef.current.scrollTo({ top: el.offsetTop - 12, behavior: "smooth" });
    setCurrent(page);
    setTyped(String(page));
  };

  if (error)
    return (
      <div className={cn("space-y-3", className)}>
        <p data-testid="page-viewer-error" role="alert" className="px-1 text-[12.5px] text-muted">
          {error}
        </p>
        {fallback}
      </div>
    );
  const widthPt = info?.width_pt ?? 612;
  const aspect = (info?.height_pt ?? 792) / widthPt;
  const width = Math.round((fit || 640) * zoom);
  const dpi = dpiFor(width, widthPt, typeof window !== "undefined" ? window.devicePixelRatio || 1 : 1);
  const step = (d: number) => setZoom((z) => ZOOMS[Math.max(0, Math.min(ZOOMS.length - 1, ZOOMS.indexOf(z) + d))] ?? 1);

  return (
    <div data-testid="page-viewer" className={cn("flex min-h-0 flex-1 flex-col overflow-hidden", className)}>
      <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border px-3 py-1.5 text-[12px] text-muted">
        <div className="flex items-center gap-1">
          <button type="button" aria-label="Previous page" disabled={!info || current <= 1} onClick={() => go(current - 1)} className="inline-flex size-6 items-center justify-center rounded hover:bg-hover disabled:opacity-40 cursor-pointer">
            <ChevronUp className="size-3.5" aria-hidden />
          </button>
          <button type="button" aria-label="Next page" disabled={!info || current >= (info?.pages ?? 1)} onClick={() => go(current + 1)} className="inline-flex size-6 items-center justify-center rounded hover:bg-hover disabled:opacity-40 cursor-pointer">
            <ChevronDown className="size-3.5" aria-hidden />
          </button>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              go(Number(typed) || 1);
            }}
            className="flex items-center gap-1"
          >
            <input
              value={typed}
              onChange={(e) => setTyped(e.target.value.replace(/[^0-9]/g, ""))}
              aria-label="Page"
              data-testid="page-viewer-page"
              className="h-6 w-9 rounded border border-border bg-bg text-center tabular-nums text-fg outline-none focus:border-border-strong"
            />
            <span className="tabular-nums">of {info?.pages ?? "..."}</span>
          </form>
        </div>
        <div className="flex items-center gap-1">
          <button type="button" aria-label="Zoom out" onClick={() => step(-1)} className="inline-flex size-6 items-center justify-center rounded hover:bg-hover cursor-pointer">
            <Minus className="size-3.5" aria-hidden />
          </button>
          <button type="button" onClick={() => setZoom(1)} title="Fit to width" className="w-11 text-center tabular-nums hover:text-fg cursor-pointer">
            {Math.round(zoom * 100)}%
          </button>
          <button type="button" aria-label="Zoom in" onClick={() => step(1)} className="inline-flex size-6 items-center justify-center rounded hover:bg-hover cursor-pointer">
            <Plus className="size-3.5" aria-hidden />
          </button>
        </div>
      </div>
      <div ref={scrollRef} onScroll={onScroll} data-testid="page-viewer-scroll" className="min-h-0 flex-1 space-y-4 overflow-auto overscroll-contain bg-[color-mix(in_srgb,var(--fg)_6%,var(--bg))] px-6 py-5">
        {!info ? (
          <p aria-busy="true" className="text-center text-[12.5px] text-muted">
            Printing the pages
          </p>
        ) : (
          Array.from({ length: info.pages }, (_, i) => (
            <Page key={i + 1} handle={handle} n={i + 1} total={info.pages} width={width} aspect={aspect} dpi={dpi} onSeen={onSeen} />
          ))
        )}
      </div>
    </div>
  );
}
