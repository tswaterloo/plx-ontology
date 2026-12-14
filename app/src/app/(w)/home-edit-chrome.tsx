"use client";

import { ArrowDown, ArrowUp, GripVertical, Minus, Pencil } from "@/lib/icons";
import { useEffect, useMemo, useState } from "react";
import type { InsightInfo } from "@/lib/types";
import {
  MODULES,
  shortInsightTitle as short,
  SIZE_LABEL,
  SPAN,
  useHomeLayout,
  type Mod,
  type Size,
} from "./home-modules";

type LayoutApi = ReturnType<typeof useHomeLayout>;

export function FrameEditChrome({
  m,
  i,
  n,
  lay,
  frameRef,
  renaming,
  setRenaming,
}: {
  m: Mod;
  i: number;
  n: number;
  lay: LayoutApi;
  frameRef: React.RefObject<HTMLDivElement | null>;
  renaming: boolean;
  setRenaming: (v: boolean) => void;
}) {
  const def = MODULES.find((x) => x.type === m.type);
  const sizes: Size[] = def?.sizes ?? ["s", "m", "l", "xl"];
  const defaultName =
    def?.title ??
    (m.type === "kpi"
      ? "Metric"
      : m.type === "workflow"
        ? "Custom switch"
        : m.type === "assist-view"
          ? "Assist view"
          : "Saved view");
  const name = m.title?.trim() || defaultName;
  const cols = m.cols ?? SPAN[m.size];
  const [draftTitle, setDraftTitle] = useState(name);
  useEffect(() => {
    setDraftTitle(name);
  }, [name]);

  const commitRename = () => {
    const cleaned = draftTitle.trim().slice(0, 120);
    lay.update(m.key, { title: cleaned && cleaned !== defaultName ? cleaned : undefined });
    setRenaming(false);
  };

  /** Drag the right edge for width (snaps to columns), the bottom edge for height (snaps to 8px), the corner for both. */
  const resize = (axis: "e" | "s" | "se") => (e: React.PointerEvent) => {
    e.preventDefault();
    e.stopPropagation();
    const el = frameRef.current;
    const body = el?.querySelector<HTMLElement>(":scope > .mod-body");
    const grid = el?.parentElement;
    if (!el || !body || !grid) return;
    const gap = 20;
    const colW = (grid.clientWidth - gap * 11) / 12;
    const x0 = e.clientX;
    const y0 = e.clientY;
    const w0 = el.getBoundingClientRect().width;
    const h0 = body.getBoundingClientRect().height;
    let nc = cols;
    let nh = m.h ?? Math.round(h0);
    el.setAttribute("data-resizing", "");
    const move = (ev: PointerEvent) => {
      if (axis !== "s") {
        nc = Math.max(2, Math.min(12, Math.round((w0 + ev.clientX - x0 + gap) / (colW + gap))));
        el.dataset.span = String(nc);
        el.style.setProperty("--span", String(nc));
      }
      if (axis !== "e") {
        nh = Math.max(96, Math.min(1600, Math.round((h0 + ev.clientY - y0) / 8) * 8));
        body.style.height = `${nh}px`;
      }
      el.dataset.size = `${nc} of 12 columns${axis !== "e" ? `, ${nh}px` : ""}`;
    };
    const up = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      el.removeAttribute("data-resizing");
      delete el.dataset.size;
      lay.shape(m.key, nc, axis === "e" ? m.h : nh);
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  };

  return (
    <>
      <div className="mod-chrome glass" role="toolbar" aria-label={`${name} module`}>
        <span className="mod-grip" title="Drag to move" aria-hidden><GripVertical className="size-4" /></span>
        {renaming ? (
          <input
            autoFocus
            value={draftTitle}
            onChange={(e) => setDraftTitle(e.target.value)}
            onBlur={commitRename}
            onKeyDown={(e) => {
              if (e.key === "Enter") { e.preventDefault(); commitRename(); }
              if (e.key === "Escape") { e.preventDefault(); setDraftTitle(name); setRenaming(false); }
            }}
            aria-label={`Rename ${name}`}
            data-testid={`mod-rename-input-${m.key}`}
            className="h-7 min-w-[110px] max-w-[180px] rounded-md border border-[var(--w-line-2)] bg-[var(--w-canvas)] px-2 text-[13px] font-medium text-[var(--w-ink)] outline-none"
          />
        ) : (
          <>
            <span className="mod-name" title={name}>{name}</span>
            <button
              type="button"
              aria-label={`Rename ${name}`}
              title="Rename module"
              data-testid={`mod-rename-${m.key}`}
              onClick={() => { setDraftTitle(name); setRenaming(true); }}
            >
              <Pencil className="size-3.5" />
            </button>
          </>
        )}
        {sizes.length > 1 && (
          <div role="radiogroup" aria-label="Width" className="mod-sizes">
            {sizes.map((sz) => (
              <button
                key={sz}
                type="button"
                role="radio"
                aria-checked={!m.cols && m.size === sz}
                aria-label={SIZE_LABEL[sz]}
                title={SIZE_LABEL[sz]}
                onClick={() => lay.resize(m.key, sz)}
              >
                {cols <= 4 ? sz.toUpperCase() : SIZE_LABEL[sz]}
              </button>
            ))}
          </div>
        )}
        {m.h && <button type="button" title="Fit the height to the content" onClick={() => lay.shape(m.key, cols, undefined)}>Fit</button>}
        <button type="button" aria-label={`Move ${name} earlier`} title="Earlier" disabled={i === 0} onClick={() => lay.move(m.key, -1)}><ArrowUp className="size-4" /></button>
        <button type="button" aria-label={`Move ${name} later`} title="Later" disabled={i === n - 1} onClick={() => lay.move(m.key, 1)}><ArrowDown className="size-4" /></button>
        <button type="button" aria-label={`Remove ${name}`} title="Remove" className="mod-remove" onClick={() => lay.remove(m.key)}><Minus className="size-4" /></button>
      </div>
      <span className="rz rz-e" aria-hidden onPointerDown={resize("e")} />
      <span className="rz rz-s" aria-hidden onPointerDown={resize("s")} />
      <button type="button" className="rz rz-se" aria-label={`Resize ${name}: drag, or use the width buttons`} title="Drag to resize" onPointerDown={resize("se")} />
    </>
  );
}

export function MetricPick({ value, catalog, onPick }: { value?: string; catalog: InsightInfo[]; onPick: (id: string) => void }) {
  const groups = useMemo(() => {
    const g = new Map<string, InsightInfo[]>();
    for (const it of catalog) {
      const k = (it as InsightInfo & { group?: string }).group ?? "Other";
      g.set(k, [...(g.get(k) ?? []), it]);
    }
    return [...g.entries()];
  }, [catalog]);
  return (
    <label className="block px-5 pt-3">
      <span className="sr-only">Metric</span>
      <select className="pick-select" value={value ?? ""} onChange={(e) => onPick(e.target.value)}>
        {!value && <option value="">Pick a metric</option>}
        {groups.map(([g, its]) => (
          <optgroup key={g} label={short(g)}>
            {its.map((it) => (
              <option key={it.id} value={it.id}>{short(it.title)}</option>
            ))}
          </optgroup>
        ))}
      </select>
    </label>
  );
}
