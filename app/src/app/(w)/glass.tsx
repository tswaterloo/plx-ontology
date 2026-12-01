"use client";

// Apple Liquid Glass for Petra Workbench powered by Glisse (`glisse`) + locked 120Hz GPU
// spring-physics gliding highlights:
//  - `Glass`, `Switch`, `SegmentedControl`, `Button` come directly from `glisse` (real Apple
//    iOS 26 / macOS Tahoe bevel refraction over `data-glisse-backdrop`, crisp white resting
//    thumbs that lift into refracting crystal lenses on press/drag, zero muddy gray).
//  - `useGlass` and `useLiquidGlide` / `LiquidGlidePill` run strictly on the GPU compositor
//    (`transform: translate3d + scale3d` & `opacity` ONLY — never stacking nested SVG
//    `<feDisplacementMap>` filters or forcing per-frame paint invalidations during fast cursor
//    sweeps across the sidebar, Home, or Needs You lists).
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type RefObject } from "react";
import { createPortal } from "react-dom";
import { Check, ChevronDown } from "@/lib/icons";
import {
  Button as GlisseButton,
  Glass,
  SegmentedControl,
  Switch,
} from "glisse";
import {
  canRefract,
  ensureGlobalGlassFilters,
  generateLensMap,
  generateSpecularRimMap,
  GLASS_PRESETS,
  prefersReducedMotion,
  type GlassOpts,
} from "@/lib/liquid-glass-optics";

export {
  canRefract,
  ensureGlobalGlassFilters,
  Glass,
  GLASS_PRESETS,
  GlisseButton,
  SegmentedControl,
  Switch,
  type GlassOpts,
};

/** Backwards-compatible wrapper around generateLensMap. */
export function lensMap(w: number, h: number, radius: number, bezel: number): string {
  return generateLensMap(w, h, radius, bezel, 0.04, 1.56, Math.max(w, h) > 360 ? 160 : 128);
}

/** Backwards-compatible wrapper around generateSpecularRimMap. */
export function rimMap(w: number, h: number, radius: number, bezel: number): string {
  return generateSpecularRimMap(w, h, radius, bezel, 0.86, Math.max(w, h) > 360 ? 160 : 128);
}

function attach(el: HTMLElement, _o: GlassOpts): () => void {
  el.setAttribute("data-lg-surface", "1");

  // Pure GPU hover/press marker: NEVER attaches custom SVG <feDisplacementMap> filters or
  // mutates radial-gradient CSS variables on large backdrop-filter surfaces (which caused
  // muddy gray artifacts and dropped Chromium from 120Hz to ~20fps). Real optical bevel
  // refraction is handled cleanly by Glisse (<Glass>, <SegmentedControl>, <Switch>).
  const reducedMotion = prefersReducedMotion();
  const isStaticPane = el.classList.contains("side") || el.classList.contains("sheet");
  let moveRaf = 0;
  let lastX = 0;
  let lastY = 0;
  let hovered = false;
  let cachedRect: DOMRect | null = null;
  const dropRect = () => { cachedRect = null; };

  const onPointerMove = (e: PointerEvent) => {
    if (reducedMotion || isStaticPane) return;
    const b = cachedRect ?? (cachedRect = el.getBoundingClientRect());
    lastX = e.clientX - b.left;
    lastY = e.clientY - b.top;
    if (moveRaf) return;
    moveRaf = requestAnimationFrame(() => {
      moveRaf = 0;
      el.style.setProperty("--lg-x", `${lastX.toFixed(1)}px`);
      el.style.setProperty("--lg-y", `${lastY.toFixed(1)}px`);
      if (!hovered) {
        hovered = true;
        el.setAttribute("data-lg-hover", "1");
      }
    });
  };
  const onPointerLeave = () => {
    if (moveRaf) { cancelAnimationFrame(moveRaf); moveRaf = 0; }
    cachedRect = null;
    if (hovered) {
      hovered = false;
      el.removeAttribute("data-lg-hover");
    }
    el.removeAttribute("data-lg-pressed");
  };
  const onPointerDown = () => {
    if (!reducedMotion) el.setAttribute("data-lg-pressed", "1");
  };
  const onPointerUp = () => {
    el.removeAttribute("data-lg-pressed");
  };

  if (!isStaticPane) {
    el.addEventListener("pointermove", onPointerMove, { passive: true });
    el.addEventListener("pointerleave", onPointerLeave, { passive: true });
    el.addEventListener("pointerdown", onPointerDown, { passive: true });
    el.addEventListener("pointerup", onPointerUp, { passive: true });
    el.addEventListener("pointercancel", onPointerUp, { passive: true });
    window.addEventListener("scroll", dropRect, { passive: true });
    window.addEventListener("resize", dropRect, { passive: true });
  }

  return () => {
    if (!isStaticPane) {
      el.removeEventListener("pointermove", onPointerMove);
      el.removeEventListener("pointerleave", onPointerLeave);
      el.removeEventListener("pointerdown", onPointerDown);
      el.removeEventListener("pointerup", onPointerUp);
      el.removeEventListener("pointercancel", onPointerUp);
      window.removeEventListener("scroll", dropRect);
      window.removeEventListener("resize", dropRect);
    }
    if (moveRaf) cancelAnimationFrame(moveRaf);
    cachedRect = null;
    hovered = false;
    el.style.removeProperty("--lg-x");
    el.style.removeProperty("--lg-y");
    el.removeAttribute("data-lg-hover");
    el.removeAttribute("data-lg-pressed");
    el.removeAttribute("data-lg-surface");
  };
}

/** A callback ref that marks a glass surface cleanly on the GPU compositor with zero
 *  custom SVG filter overhead or muddy gray discoloration. */
export function useGlass<T extends HTMLElement = HTMLElement>(o: GlassOpts = {}) {
  const stop = useRef<(() => void) | null>(null);
  const opts = useRef(o);
  return useCallback((el: T | null) => {
    stop.current?.();
    stop.current = el ? attach(el, opts.current) : null;
  }, []);
}

/* ---------- locked-120Hz GPU spring-physics cursor-following Liquid Glass pill ---------- */
export type LiquidGlideVariant = "sidebar" | "toolbar" | "tabs" | "row" | "seg-hover" | "seg-active";

export type LiquidGlideOpts = {
  /** Selector for interactive items inside the container (e.g. ".nav-a", "li.need", "button, a"). */
  itemSelector: string;
  /** Selector for the currently active item to settle back onto when the pointer leaves. */
  activeSelector?: string;
  /** Primary motion axis for gap bridging and velocity stretch. */
  axis?: "vertical" | "horizontal" | "both";
  /** Whether pointer movement pulls the pill across items (default true). */
  hoverFollow?: boolean;
  /** Hide pill when pointer leaves and there is no active target (default true). */
  fadeWhenIdle?: boolean;
  /** Uniform inset in px relative to the target item's box. */
  inset?: number;
  /** Dependency key that triggers re-measuring the active target (route, tab, rail toggle, etc.). */
  activeKey?: string | number | boolean;
  /** Spring stiffness (default 520 for snappy 120Hz tracking). */
  stiffness?: number;
  /** Spring damping (default 38, critically-damped fluid settle). */
  damping?: number;
  /** Retained for backwards-compatible callers; gliding pills stay 100% GPU-composited. */
  optics?: GlassOpts;
};

type RectBox = { x: number; y: number; w: number; h: number };
type CachedGlideItem = { el: HTMLElement; box: RectBox; left: number; top: number; right: number; bottom: number };

function clampNum(v: number, lo: number, hi: number): number {
  return v < lo ? lo : v > hi ? hi : v;
}

function measureInContainer(container: HTMLElement, target: HTMLElement, inset: number, premeasuredCR?: DOMRect): RectBox | null {
  const cr = premeasuredCR ?? container.getBoundingClientRect();
  const tr = target.getBoundingClientRect();
  if (tr.width <= 0 || tr.height <= 0) return null;
  return {
    x: tr.left - cr.left - container.clientLeft + container.scrollLeft + inset,
    y: tr.top - cr.top - container.clientTop + container.scrollTop + inset,
    w: Math.max(0, tr.width - inset * 2),
    h: Math.max(0, tr.height - inset * 2),
  };
}

function findCachedItemAtPointer(
  container: HTMLElement,
  cachedItems: CachedGlideItem[],
  cachedMap: Map<HTMLElement, CachedGlideItem>,
  itemSelector: string,
  axis: "vertical" | "horizontal" | "both",
  clientX: number,
  clientY: number,
  rawTarget: EventTarget | null,
): CachedGlideItem | null {
  const direct = (rawTarget as Element | null)?.closest?.(itemSelector) as HTMLElement | null;
  if (direct && container.contains(direct)) {
    const hit = cachedMap.get(direct);
    if (hit) return hit;
  }
  // Bridge small gaps between adjacent nav links, rows, or toolbar buttons in pure arithmetic (0 DOM reads)
  let best: CachedGlideItem | null = null;
  let bestDist = 20;
  for (let i = 0; i < cachedItems.length; i++) {
    const item = cachedItems[i];
    const dx = clientX < item.left ? item.left - clientX : clientX > item.right ? clientX - item.right : 0;
    const dy = clientY < item.top ? item.top - clientY : clientY > item.bottom ? clientY - item.bottom : 0;
    if (axis === "vertical" && dx > 12) continue;
    if (axis === "horizontal" && dy > 12) continue;
    const d = Math.hypot(dx, dy);
    if (d < bestDist) {
      bestDist = d;
      best = item;
    }
  }
  return best;
}

/**
 * Critically-damped spring physics hook driving a crystal-clear Liquid Glass capsule inside
 * any container (sidebar, Needs You list, triage rail, toolbar). Animates strictly via
 * GPU-composited `translate3d` + `scale3d` + `opacity` with ZERO SVG filter repaints,
 * ZERO per-frame CSS variable invalidations, and ZERO layout thrash — locked at 60–120Hz.
 */
export function useLiquidGlide<T extends HTMLElement = HTMLElement>(
  containerRef: RefObject<T | null>,
  opts: LiquidGlideOpts,
) {
  const pillRef = useRef<HTMLSpanElement | null>(null);
  const {
    itemSelector,
    activeSelector,
    axis = "both",
    hoverFollow = true,
    fadeWhenIdle = true,
    inset = 0,
    activeKey,
    stiffness = 520,
    damping = 38,
  } = opts;

  const stateRef = useRef({
    initialized: false,
    gliding: false,
    x: 0, y: 0, w: 0, h: 0,
    baseW: 0, baseH: 0,
    vx: 0, vy: 0, vw: 0, vh: 0,
    opacity: 0, vOpacity: 0,
    tx: 0, ty: 0, tw: 0, th: 0, tOpacity: 0,
    hoveredEl: null as HTMLElement | null,
    raf: 0,
    lastTime: 0,
  });

  const syncActiveRef = useRef<((immediate: boolean) => void) | null>(null);
  const dropCacheRef = useRef<(() => void) | null>(null);

  useEffect(() => {
    const container = containerRef.current;
    const pill = pillRef.current;
    if (!container || !pill) return;

    const s = stateRef.current;
    const reduced = prefersReducedMotion();
    let cachedCR: DOMRect | null = null;
    let cachedItems: CachedGlideItem[] | null = null;
    let cachedMap = new Map<HTMLElement, CachedGlideItem>();
    let lastOpacityStr = "";

    const dropCache = () => {
      cachedCR = null;
      cachedItems = null;
      cachedMap = new Map();
    };
    dropCacheRef.current = dropCache;

    const ensureCache = (): { cr: DOMRect; items: CachedGlideItem[]; map: Map<HTMLElement, CachedGlideItem> } => {
      if (cachedCR && cachedItems) {
        return { cr: cachedCR, items: cachedItems, map: cachedMap };
      }
      const cr = container.getBoundingClientRect();
      const nodes = container.querySelectorAll<HTMLElement>(itemSelector);
      const items: CachedGlideItem[] = [];
      const map = new Map<HTMLElement, CachedGlideItem>();
      const baseLeft = cr.left + container.clientLeft - container.scrollLeft;
      const baseTop = cr.top + container.clientTop - container.scrollTop;
      for (let i = 0; i < nodes.length; i++) {
        const el = nodes[i];
        const tr = el.getBoundingClientRect();
        if (tr.width <= 0 || tr.height <= 0) continue;
        const entry: CachedGlideItem = {
          el,
          left: tr.left,
          top: tr.top,
          right: tr.right,
          bottom: tr.bottom,
          box: {
            x: tr.left - baseLeft + inset,
            y: tr.top - baseTop + inset,
            w: Math.max(0, tr.width - inset * 2),
            h: Math.max(0, tr.height - inset * 2),
          },
        };
        items.push(entry);
        map.set(el, entry);
      }
      if (items.length > 0) {
        cachedCR = cr;
        cachedItems = items;
        cachedMap = map;
      }
      return { cr, items, map };
    };

    const commitBaseSize = (w: number, h: number) => {
      const nw = Math.max(0, w);
      const nh = Math.max(0, h);
      if (nw <= 0 || nh <= 0) return;
      if (Math.abs(nw - s.baseW) > 0.5 || Math.abs(nh - s.baseH) > 0.5) {
        s.baseW = nw;
        s.baseH = nh;
        pill.style.width = `${nw.toFixed(2)}px`;
        pill.style.height = `${nh.toFixed(2)}px`;
      }
    };

    // Strictly GPU-composited frame paint: ONLY transform (translate3d + scale3d) and opacity.
    const paint = (vsx = 1, vsy = 1) => {
      if (s.baseW <= 0 || s.baseH <= 0) {
        commitBaseSize(s.w, s.h);
      }
      const opStr = clampNum(s.opacity, 0, 1).toFixed(3);
      if (opStr !== lastOpacityStr) {
        pill.style.opacity = opStr;
        lastOpacityStr = opStr;
      }
      if (reduced) {
        const sx = s.baseW > 0 ? s.w / s.baseW : 1;
        const sy = s.baseH > 0 ? s.h / s.baseH : 1;
        pill.style.transform =
          Math.abs(sx - 1) < 0.002 && Math.abs(sy - 1) < 0.002
            ? `translate3d(${s.x.toFixed(2)}px, ${s.y.toFixed(2)}px, 0)`
            : `translate3d(${s.x.toFixed(2)}px, ${s.y.toFixed(2)}px, 0) scale3d(${sx.toFixed(4)}, ${sy.toFixed(4)}, 1)`;
        return;
      }
      const effW = s.w * vsx;
      const effH = s.h * vsy;
      const dx = s.x - (effW - s.w) * 0.5;
      const dy = s.y - (effH - s.h) * 0.5;
      const scaleX = s.baseW > 0 ? effW / s.baseW : vsx;
      const scaleY = s.baseH > 0 ? effH / s.baseH : vsy;
      pill.style.transform =
        Math.abs(scaleX - 1) < 0.0008 && Math.abs(scaleY - 1) < 0.0008
          ? `translate3d(${dx.toFixed(2)}px, ${dy.toFixed(2)}px, 0)`
          : `translate3d(${dx.toFixed(2)}px, ${dy.toFixed(2)}px, 0) scale3d(${scaleX.toFixed(4)}, ${scaleY.toFixed(4)}, 1)`;
    };

    const snapTo = (box: RectBox, opacity: number) => {
      s.x = s.tx = box.x;
      s.y = s.ty = box.y;
      s.w = s.tw = box.w;
      s.h = s.th = box.h;
      s.opacity = s.tOpacity = opacity;
      s.vx = s.vy = s.vw = s.vh = s.vOpacity = 0;
      s.initialized = true;
      commitBaseSize(box.w, box.h);
      paint(1, 1);
    };

    const step = (now: number) => {
      s.raf = 0;
      const dt = s.lastTime ? clampNum((now - s.lastTime) / 1000, 0.001, 0.025) : 0.008;
      s.lastTime = now;

      if (reduced) {
        s.x = s.tx; s.y = s.ty; s.w = s.tw; s.h = s.th; s.opacity = s.tOpacity;
        s.vx = s.vy = s.vw = s.vh = s.vOpacity = 0;
        commitBaseSize(s.w, s.h);
        paint(1, 1);
        return;
      }

      const ax = (s.tx - s.x) * stiffness - s.vx * damping;
      const ay = (s.ty - s.y) * stiffness - s.vy * damping;
      const aw = (s.tw - s.w) * stiffness - s.vw * damping;
      const ah = (s.th - s.h) * stiffness - s.vh * damping;
      const ao = (s.tOpacity - s.opacity) * 420 - s.vOpacity * 40;

      s.vx += ax * dt; s.x += s.vx * dt;
      s.vy += ay * dt; s.y += s.vy * dt;
      s.vw += aw * dt; s.w += s.vw * dt;
      s.vh += ah * dt; s.h += s.vh * dt;
      s.vOpacity += ao * dt; s.opacity = clampNum(s.opacity + s.vOpacity * dt, 0, 1);

      // Subtle hydrodynamic stretch along velocity vector (purely GPU scale3d)
      const stretchX = axis === "vertical" ? 0 : clampNum(Math.abs(s.vx) * 0.00018, 0, 0.05);
      const stretchY = axis === "horizontal" ? 0 : clampNum(Math.abs(s.vy) * 0.00018, 0, 0.05);
      const vsx = 1 + stretchX - stretchY * 0.36;
      const vsy = 1 + stretchY - stretchX * 0.36;
      paint(vsx, vsy);

      const settled =
        Math.abs(s.tx - s.x) < 0.18 &&
        Math.abs(s.ty - s.y) < 0.18 &&
        Math.abs(s.tw - s.w) < 0.18 &&
        Math.abs(s.th - s.h) < 0.18 &&
        Math.abs(s.vx) < 0.8 &&
        Math.abs(s.vy) < 0.8 &&
        Math.abs(s.vw) < 0.8 &&
        Math.abs(s.vh) < 0.8 &&
        Math.abs(s.tOpacity - s.opacity) < 0.008;

      if (settled) {
        s.x = s.tx; s.y = s.ty; s.w = s.tw; s.h = s.th; s.opacity = s.tOpacity;
        s.vx = s.vy = s.vw = s.vh = s.vOpacity = 0;
        s.lastTime = 0;
        commitBaseSize(s.w, s.h);
        paint(1, 1);
      } else {
        s.raf = requestAnimationFrame(step);
      }
    };

    const kick = () => {
      if (!s.raf) {
        s.lastTime = 0;
        s.raf = requestAnimationFrame(step);
      }
    };

    const targetRectBox = (box: RectBox | null, immediate = false) => {
      if (!box) {
        if (fadeWhenIdle) {
          s.tOpacity = 0;
          if (immediate || !s.initialized) {
            s.opacity = 0;
            paint(1, 1);
          } else {
            kick();
          }
        }
        return;
      }
      if (immediate || !s.initialized || s.opacity < 0.04) {
        if (!s.initialized || immediate) {
          snapTo(box, 1);
        } else {
          s.x = s.tx = box.x;
          s.y = s.ty = box.y;
          s.w = s.tw = box.w;
          s.h = s.th = box.h;
          s.vx = s.vy = s.vw = s.vh = 0;
          s.tOpacity = 1;
          commitBaseSize(box.w, box.h);
          kick();
        }
        return;
      }
      s.tx = box.x; s.ty = box.y; s.tw = box.w; s.th = box.h; s.tOpacity = 1;
      kick();
    };

    const syncActive = (immediate: boolean) => {
      if (!activeSelector) {
        if (!s.gliding) targetRectBox(null, immediate);
        return;
      }
      const activeEl = container.querySelector<HTMLElement>(activeSelector);
      if (!activeEl) {
        targetRectBox(null, immediate);
        return;
      }
      const cached = cachedMap.get(activeEl);
      const box = cached ? cached.box : measureInContainer(container, activeEl, inset);
      targetRectBox(box, immediate);
    };
    syncActiveRef.current = syncActive;

    syncActive(!s.initialized);
    pill.setAttribute("data-ready", "1");

    const onPointerMove = (e: PointerEvent) => {
      if (!hoverFollow) return;
      const { items, map } = ensureCache();
      let hitEntry: CachedGlideItem | null = s.hoveredEl ? map.get(s.hoveredEl) ?? null : null;
      if (!hitEntry || !container.contains(hitEntry.el) || (e.target && !(hitEntry.el === e.target || hitEntry.el.contains(e.target as Node)))) {
        hitEntry = findCachedItemAtPointer(container, items, map, itemSelector, axis, e.clientX, e.clientY, e.target);
      }
      if (hitEntry) {
        const changed = hitEntry.el !== s.hoveredEl || !s.gliding;
        s.gliding = true;
        s.hoveredEl = hitEntry.el;
        if (changed) {
          pill.setAttribute("data-lg-gliding", "1");
          targetRectBox(hitEntry.box, false);
        }
      } else if (s.gliding) {
        s.gliding = false;
        s.hoveredEl = null;
        pill.removeAttribute("data-lg-gliding");
        syncActive(false);
      }
    };

    const onPointerLeave = () => {
      if (!hoverFollow) return;
      dropCache();
      s.gliding = false;
      s.hoveredEl = null;
      pill.removeAttribute("data-lg-gliding");
      pill.removeAttribute("data-lg-pressed");
      syncActive(false);
    };

    const onPointerDown = () => {
      if (!reduced) pill.setAttribute("data-lg-pressed", "1");
    };
    const onPointerUp = () => {
      pill.removeAttribute("data-lg-pressed");
    };

    const mainEl = typeof document !== "undefined" ? document.getElementById("wmain") : null;
    if (hoverFollow) {
      container.addEventListener("pointermove", onPointerMove, { passive: true });
      container.addEventListener("pointerleave", onPointerLeave, { passive: true });
      container.addEventListener("pointerdown", onPointerDown, { passive: true });
      container.addEventListener("pointerup", onPointerUp, { passive: true });
      container.addEventListener("pointercancel", onPointerUp, { passive: true });
      container.addEventListener("scroll", dropCache, { passive: true });
      mainEl?.addEventListener("scroll", dropCache, { passive: true });
      window.addEventListener("scroll", dropCache, { passive: true });
    }

    const ro =
      typeof ResizeObserver !== "undefined"
        ? new ResizeObserver(() => {
            dropCache();
            const target =
              s.gliding && s.hoveredEl && container.contains(s.hoveredEl)
                ? s.hoveredEl
                : activeSelector
                  ? container.querySelector<HTMLElement>(activeSelector)
                  : null;
            if (target) {
              const box = measureInContainer(container, target, inset);
              if (box) snapTo(box, s.tOpacity || 1);
            }
          })
        : null;
    ro?.observe(container);

    return () => {
      syncActiveRef.current = null;
      dropCacheRef.current = null;
      ro?.disconnect();
      if (hoverFollow) {
        container.removeEventListener("pointermove", onPointerMove);
        container.removeEventListener("pointerleave", onPointerLeave);
        container.removeEventListener("pointerdown", onPointerDown);
        container.removeEventListener("pointerup", onPointerUp);
        container.removeEventListener("pointercancel", onPointerUp);
        container.removeEventListener("scroll", dropCache);
        mainEl?.removeEventListener("scroll", dropCache);
        window.removeEventListener("scroll", dropCache);
      }
      if (s.raf) { cancelAnimationFrame(s.raf); s.raf = 0; }
      pill.removeAttribute("data-lg-pressed");
    };
  }, [containerRef, itemSelector, activeSelector, axis, hoverFollow, fadeWhenIdle, inset, stiffness, damping]);

  useEffect(() => {
    dropCacheRef.current?.();
    if (!stateRef.current.gliding) {
      syncActiveRef.current?.(false);
    }
  }, [activeKey]);

  return pillRef;
}

/**
 * A crystal-clear 120Hz GPU-composited Liquid Glass pill driven by critically-damped spring
 * physics. Place as the first child of any `position: relative` container.
 */
export function LiquidGlidePill<T extends HTMLElement = HTMLElement>({
  containerRef,
  variant = "toolbar",
  className,
  ...opts
}: LiquidGlideOpts & {
  containerRef: RefObject<T | null>;
  variant?: LiquidGlideVariant;
  className?: string;
}) {
  const pillRef = useLiquidGlide(containerRef, opts);
  return (
    <span
      ref={pillRef}
      aria-hidden="true"
      data-lg-glide-pill=""
      data-lg-variant={variant}
      className={`lg-glide-pill lg-glide-${variant}${className ? ` ${className}` : ""}`}
    />
  );
}

/**
 * A page's floating toolbar built with Glisse's authentic Apple Liquid Glass `<Glass>`:
 * rides at the top of the window while content scrolls underneath, bending and frosting it
 * cleanly at the rim with zero muddy tint.
 */
export function PageBar({ title, children }: { title: string; children?: React.ReactNode }) {
  const toolsRef = useRef<HTMLDivElement | null>(null);
  const [stuck, setStuck] = useState(false);
  useEffect(() => {
    const main = document.getElementById("wmain");
    let last: boolean | null = null;
    const on = () => {
      const next = Math.max(window.scrollY, main?.scrollTop ?? 0) > 72;
      if (next !== last) {
        last = next;
        setStuck(next);
      }
    };
    on();
    window.addEventListener("scroll", on, { passive: true });
    main?.addEventListener("scroll", on, { passive: true });
    return () => {
      window.removeEventListener("scroll", on);
      main?.removeEventListener("scroll", on);
    };
  }, []);
  return (
    <div className="page-bar" data-stuck={stuck ? "" : undefined}>
      <Glass className="page-bar-title rounded-[22px]" aria-hidden={!stuck}>
        {title}
      </Glass>
      {children && (
        <Glass ref={toolsRef} data-lg-glide-host="" className="page-bar-tools rounded-[22px]">
          <LiquidGlidePill containerRef={toolsRef} itemSelector="button, a" axis="horizontal" variant="toolbar" />
          {children}
        </Glass>
      )}
    </div>
  );
}

/**
 * Authentic Apple Liquid Glass segmented control powered by Glisse (`<SegmentedControl>`):
 * crisp pure white resting thumb on a soft translucent track that springs between options
 * and lifts into an optically refracting crystal glass lens while held or dragged.
 */
export function SlideSeg<T extends string>({
  value,
  options,
  onChange,
  label,
  small,
}: {
  value: T;
  options: readonly (readonly [T, string])[];
  onChange: (v: T) => void;
  label: string;
  small?: boolean;
}) {
  const segRef = useRef<HTMLDivElement | null>(null);
  const maxChars = options.reduce((m, [, text]) => Math.max(m, text.length), 0);
  const idealWidthPx = Math.max(small ? 76 : 92, Math.ceil(maxChars * (small ? 7.2 : 8.2) + (small ? 22 : 28)));

  useLayoutEffect(() => {
    const el = segRef.current;
    if (!el) return;
    const syncWidth = () => {
      const parent = el.parentElement;
      if (!parent) return;
      const cs = typeof window !== "undefined" ? getComputedStyle(parent) : null;
      const padX = cs ? (parseFloat(cs.paddingLeft) || 0) + (parseFloat(cs.paddingRight) || 0) : 0;
      const availW = Math.max(0, parent.clientWidth - padX - 8);
      const maxPerTab = availW > 0 ? Math.floor(availW / Math.max(1, options.length)) : idealWidthPx;
      const widthPx = availW > 0 ? Math.max(56, Math.min(idealWidthPx, maxPerTab)) : idealWidthPx;
      el.style.setProperty("--lg-tab-width", `${widthPx}px`);
    };
    syncWidth();
    if (typeof ResizeObserver === "undefined" || !el.parentElement) return;
    const ro = new ResizeObserver(syncWidth);
    ro.observe(el.parentElement);
    return () => ro.disconnect();
  }, [idealWidthPx, options.length]);

  return (
    <SegmentedControl
      ref={segRef}
      aria-label={label}
      size={small ? "sm" : "md"}
      value={value}
      onValueChange={(next) => onChange(next as T)}
      className={`glisse-slide-seg ${small ? "glisse-slide-seg-sm" : ""}`}
      items={options.map(([v, l]) => ({ value: v, label: l }))}
    />
  );
}

/**
 * Crystal Apple Liquid Glass dropdown select built on Glisse `<Glass>`:
 * replaces dark native OS `<select>` popups with a clean, translucent Liquid Glass menu
 * portaled to `document.body` (never clipped by `.card { overflow: hidden }`), supporting
 * keyboard navigation, Escape/click-outside close, and instant selection.
 */
export function GlassSelect<T extends string>({
  value,
  options,
  onChange,
  label,
  disabled,
  dropUp,
  className,
  testId,
}: {
  value: T;
  options: readonly (readonly [T, string])[];
  onChange: (v: T) => void;
  label: string;
  disabled?: boolean;
  dropUp?: boolean;
  className?: string;
  testId?: string;
}) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement | null>(null);
  const menuRef = useRef<HTMLDivElement | null>(null);
  const listId = useId();
  const current = options.find(([v]) => v === value) ?? options[0];

  const placeMenu = useCallback(() => {
    const root = rootRef.current;
    const menu = menuRef.current;
    if (!root || !menu) return;
    const r = root.getBoundingClientRect();
    // Keep menu surface area <= 80,000px² (glisse VAST threshold) so Chromium attaches
    // the live-DOM SVG displacement lens (fitBackdropLens) instead of falling back to plain blur.
    const minW = Math.max(r.width, 248);
    const maxW = Math.min(276, window.innerWidth - 24);
    const w = Math.min(minW, maxW);
    const left = Math.max(12, Math.min(r.left, window.innerWidth - w - 12));
    const spaceBelow = window.innerHeight - r.bottom - 12;
    const spaceAbove = r.top - 12;
    const openUp = Boolean(dropUp) || (spaceBelow < 220 && spaceAbove > spaceBelow);
    const maxH = Math.min(272, Math.max(140, (openUp ? spaceAbove : spaceBelow) - 12));
    menu.style.left = `${left.toFixed(1)}px`;
    menu.style.width = `${w.toFixed(1)}px`;
    menu.style.setProperty("--glisse-menu-max-h", `${maxH.toFixed(0)}px`);
    if (openUp) {
      menu.style.top = "auto";
      menu.style.bottom = `${(window.innerHeight - r.top + 6).toFixed(1)}px`;
    } else {
      menu.style.bottom = "auto";
      menu.style.top = `${(r.bottom + 6).toFixed(1)}px`;
    }
  }, [dropUp]);

  useLayoutEffect(() => {
    if (!open) return;
    placeMenu();
    window.addEventListener("scroll", placeMenu, { passive: true, capture: true });
    window.addEventListener("resize", placeMenu, { passive: true });
    return () => {
      window.removeEventListener("scroll", placeMenu, true);
      window.removeEventListener("resize", placeMenu);
    };
  }, [open, placeMenu]);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (e: PointerEvent) => {
      const t = e.target as Node;
      if (!rootRef.current?.contains(t) && !menuRef.current?.contains(t)) setOpen(false);
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  const move = (delta: number) => {
    const idx = Math.max(0, options.findIndex(([v]) => v === value));
    const next = options[(idx + delta + options.length) % options.length];
    if (next) onChange(next[0]);
  };

  const menuEl = open ? (
    <div ref={menuRef} data-dir="w" className="glisse-select-portal">
      <Glass className="glisse-select-menu rounded-[16px]">
        <ul id={listId} role="listbox" aria-label={label} className="glisse-select-list">
          {options.map(([v, text]) => {
            const selected = v === value;
            return (
              <li key={v} role="option" aria-selected={selected}>
                <button
                  type="button"
                  className={`glisse-select-opt ${selected ? "is-selected" : ""}`}
                  onClick={() => {
                    onChange(v);
                    setOpen(false);
                  }}
                >
                  <span className="glisse-select-check" aria-hidden>
                    {selected ? <Check className="size-3.5 text-[var(--w-accent)]" strokeWidth={2.5} /> : null}
                  </span>
                  <span className="min-w-0 flex-1 text-left">{text}</span>
                </button>
              </li>
            );
          })}
        </ul>
      </Glass>
    </div>
  ) : null;

  return (
    <div ref={rootRef} className={`glisse-select-wrap relative inline-block ${className ?? ""}`}>
      <Glass interactive className="glisse-select-shell rounded-[14px]">
        <button
          type="button"
          role="combobox"
          data-testid={testId}
          aria-label={label}
          aria-expanded={open}
          aria-controls={listId}
          aria-haspopup="listbox"
          disabled={disabled}
          onClick={() => !disabled && setOpen((o) => !o)}
          onKeyDown={(e) => {
            if (e.key === "ArrowDown") { e.preventDefault(); move(1); }
            else if (e.key === "ArrowUp") { e.preventDefault(); move(-1); }
            else if (e.key === "Enter" || e.key === " ") { e.preventDefault(); setOpen((o) => !o); }
          }}
          className="glisse-select-trigger"
        >
          <span className="truncate">{current?.[1] ?? value}</span>
          <ChevronDown className={`size-4 shrink-0 text-[var(--w-ink-3)] transition-transform duration-150 ${open ? "rotate-180" : ""}`} aria-hidden />
        </button>
      </Glass>
      {menuEl && (typeof document !== "undefined" ? createPortal(menuEl, document.body) : menuEl)}
    </div>
  );
}
