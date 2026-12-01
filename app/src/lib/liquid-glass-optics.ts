"use client";

/**
 * Apple WWDC25 Optical Liquid Glass Physics Engine
 *
 * Physically-inspired Snell's-law refraction + Cauchy RGB chromatic dispersion +
 * Fresnel specular rim lighting for Chromium (`backdrop-filter: url(#...)`) with
 * zero-jank resolution-capped LRU caching and graceful multi-layer CSS fallback
 * for Safari/Firefox and reduced-transparency / high-contrast accessibility modes.
 */

export type GlassOpts = {
  /** Width of the curved convex squircle bezel that bends light, in CSS px. */
  bezel?: number;
  /** Maximum optical pixel displacement at the steep outer rim, in CSS px. */
  depth?: number;
  /** Post-refraction frost blur, in px (keep ultra-low 0.6–3px for clear liquid glass). */
  blur?: number;
  /** Optical colour vibrancy lift through the glass (1.55–1.85 avoids neon clipping). */
  saturate?: number;
  /** Optional adaptive luminance floor (0 to 0.9) for reading surfaces over busy text. */
  legible?: number;
  /** Optical transmittance brightness multiplier (1 = unchanged). */
  bright?: number;
  /** Chromatic dispersion at the curved rim: fractional scale spread between R, G, and B
   *  (0 = achromatic; 0.12–0.16 = crisp Apple WWDC25 prismatic edge dispersion). */
  dispersion?: number;
  /** Subtle convex water-drop dome magnification across the pill interior (0 = flat core, 0.04–0.08 = pill lens). */
  dome?: number;
  /** Refractive index (default 1.52, optical crown/flint glass). */
  ior?: number;
  /** Specular Fresnel rim intensity baked into the SVG filter (0..1, default 0.72). */
  rimStrength?: number;
};

export const GLASS_PRESETS = {
  sidebar: {
    bezel: 28,
    depth: 56,
    blur: 2.2,
    saturate: 1.78,
    legible: 0,
    bright: 1.03,
    dispersion: 0.18,
    dome: 0,
    ior: 1.56,
    rimStrength: 0.82,
  },
  sidebarPill: {
    bezel: 18,
    depth: 48,
    blur: 0.5,
    saturate: 1.82,
    legible: 0,
    bright: 1.04,
    dispersion: 0.22,
    dome: 0.05,
    ior: 1.56,
    rimStrength: 0.90,
  },
  toolbar: {
    bezel: 18,
    depth: 46,
    blur: 1.4,
    saturate: 1.76,
    legible: 0,
    bright: 1.03,
    dispersion: 0.20,
    dome: 0.03,
    ior: 1.56,
    rimStrength: 0.86,
  },
  toolbarPill: {
    bezel: 16,
    depth: 42,
    blur: 0.5,
    saturate: 1.82,
    legible: 0,
    bright: 1.05,
    dispersion: 0.22,
    dome: 0.05,
    ior: 1.56,
    rimStrength: 0.90,
  },
  segTrack: {
    bezel: 16,
    depth: 40,
    blur: 1.4,
    saturate: 1.76,
    legible: 0,
    bright: 1.03,
    dispersion: 0.18,
    dome: 0.02,
    ior: 1.56,
    rimStrength: 0.80,
  },
  segPill: {
    bezel: 15,
    depth: 38,
    blur: 0.6,
    saturate: 1.84,
    legible: 0,
    bright: 1.06,
    dispersion: 0.22,
    dome: 0.05,
    ior: 1.56,
    rimStrength: 0.92,
  },
  composer: {
    bezel: 20,
    depth: 48,
    blur: 2.6,
    saturate: 1.80,
    legible: 0,
    bright: 1.03,
    dispersion: 0.20,
    dome: 0,
    ior: 1.56,
    rimStrength: 0.86,
  },
  panel: {
    bezel: 20,
    depth: 44,
    blur: 4.5,
    saturate: 1.78,
    legible: 0,
    bright: 1.03,
    dispersion: 0.16,
    dome: 0,
    ior: 1.56,
    rimStrength: 0.80,
  },
  sheet: {
    bezel: 20,
    depth: 30,
    blur: 14,
    saturate: 1.68,
    legible: 0,
    bright: 1.01,
    dispersion: 0.09,
    dome: 0,
    ior: 1.52,
    rimStrength: 0.64,
  },
} as const satisfies Record<string, GlassOpts>;

const SVG_NS = "http://www.w3.org/2000/svg";
const LUT_STEPS = 128;
const MAP_CACHE_MAX = 96;
const MAX_CANVAS_PIXELS = 28_000;

const SNELL_LUT_CACHE = new Map<number, Float32Array>();
const LENS_CACHE = new Map<string, string>();
const RIM_CACHE = new Map<string, string>();

let refractCapable: boolean | null = null;
let filterListCapable: boolean | null = null;
let globalFiltersMounted = false;

/** Reset cached capability flags (useful in tests). */
export function _resetOpticsCapabilityCache(): void {
  refractCapable = null;
  filterListCapable = null;
  globalFiltersMounted = false;
}

export function prefersReducedMotion(): boolean {
  return (
    typeof window !== "undefined" &&
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches
  );
}

export function prefersReducedTransparency(): boolean {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") return false;
  return [
    "(prefers-reduced-transparency: reduce)",
    "(prefers-contrast: more)",
    "(forced-colors: active)",
  ].some((q) => window.matchMedia(q).matches);
}

/**
 * True on Chromium engines where `backdrop-filter: url(#svg-filter)` refracts live content
 * behind the element and the user has not opted into reduced transparency or high contrast.
 */
export function canRefract(): boolean {
  if (refractCapable !== null) return refractCapable;
  if (typeof window === "undefined" || typeof CSS === "undefined") return false;
  const brands =
    (navigator as Navigator & { userAgentData?: { brands?: { brand: string }[] } }).userAgentData?.brands ?? [];
  const chromium =
    brands.some((b) => /Chromium|Google Chrome|Microsoft Edge/i.test(b.brand)) ||
    (/\bChrome\/\d+/.test(navigator.userAgent) && !/\bCriOS\//.test(navigator.userAgent));
  refractCapable =
    chromium && CSS.supports("backdrop-filter", "blur(1px)") && !prefersReducedTransparency();
  return refractCapable;
}

/** True when CSS supports combining `url(#...)` with `blur()`/`saturate()`/`brightness()` in one backdrop-filter list. */
export function supportsBackdropFilterList(): boolean {
  if (filterListCapable === null) {
    filterListCapable =
      typeof CSS !== "undefined" &&
      CSS.supports("backdrop-filter", "url(#lg-probe) blur(1px) saturate(1.5)");
  }
  return filterListCapable;
}

/**
 * Snell-Descartes optical displacement profile for Apple's thick convex squircle bezel:
 *   height profile: h(t) = (1 - (1 - t)^4)^(1/4)   for t in [0, 1] (0 = rim, 1 = flat core)
 *   slope:          h'(t) = (1 - t)^3 * (1 - (1 - t)^4)^(-3/4)
 *   refraction:     alpha1 = atan(slope * 1.60), alpha2 = asin(sin(alpha1) / ior)
 *   lateral shift:  Delta(t) = (0.72 + h(t)) * tan(alpha1 - alpha2) blended with steep meniscus curve pow(1-t, 2.6)
 * Normalized to [0, 1] so `<feDisplacementMap scale>` directly sets maximum rim shift in px while
 * fading smoothly to 0 in the flat reading center so interior text stays razor-sharp.
 */
export function getSnellProfile(ior = 1.56): Float32Array {
  const key = Math.round(ior * 100);
  const hit = SNELL_LUT_CACHE.get(key);
  if (hit) return hit;

  const arr = new Float32Array(LUT_STEPS + 1);
  let maxV = 0;
  const n = Math.max(1.05, Math.min(2.4, ior));
  for (let i = 0; i <= LUT_STEPS; i++) {
    const t = Math.min(0.9995, Math.max(0.002, i / LUT_STEPS));
    const omt = 1 - t;
    const oneMinus = Math.max(1e-6, 1 - Math.pow(omt, 4));
    const h = Math.pow(oneMinus, 0.25);
    const slope = Math.pow(omt, 3) * Math.pow(oneMinus, -0.75);
    const a1 = Math.atan(Math.min(slope * 1.6, 22));
    const a2 = Math.asin(Math.min(0.999, Math.sin(a1) / n));
    const snell = (0.72 + h) * Math.tan(a1 - a2);
    // Steep convex squircle meniscus lift keeps thick curved lens refraction dramatic along the
    // outer bevel band (matching Apple WWDC25 & thick-bevel crystal lens refs) while decaying cleanly to 0.
    const meniscus = Math.pow(omt, 2.6) * ((n - 1) / 0.56);
    const v = snell * 0.72 + meniscus * 0.42;
    arr[i] = v;
    if (v > maxV) maxV = v;
  }
  if (maxV > 0) {
    for (let i = 0; i <= LUT_STEPS; i++) arr[i] /= maxV;
  }
  SNELL_LUT_CACHE.set(key, arr);
  return arr;
}

function lruSet(cache: Map<string, string>, key: string, val: string): string {
  if (!val) return val;
  if (cache.size >= MAP_CACHE_MAX) {
    const oldest = cache.keys().next().value;
    if (oldest !== undefined) cache.delete(oldest);
  }
  cache.set(key, val);
  return val;
}

/**
 * Compute optimal downsampled canvas dimensions preserving aspect ratio and ensuring
 * the curved bezel has enough texels (>= 7px where possible) for silky GPU bilinear sampling.
 */
function computeCanvasDims(w: number, h: number, bezel: number, maxDim: number): { cw: number; ch: number; scale: number } {
  const maxSide = Math.max(w, h);
  let scale = maxSide > maxDim ? maxDim / maxSide : 1;
  if (bezel > 0 && bezel * scale < 7 && scale < 1) {
    scale = Math.min(1, 7 / bezel);
  }
  const area = w * scale * (h * scale);
  if (area > MAX_CANVAS_PIXELS) {
    scale *= Math.sqrt(MAX_CANVAS_PIXELS / area);
  }
  return {
    cw: Math.max(16, Math.round(w * scale)),
    ch: Math.max(16, Math.round(h * scale)),
    scale,
  };
}

/**
 * Generates (and LRU-caches) an 8-bit RG displacement map PNG data URI representing
 * Snell's-law inward refraction around a rounded-rect / capsule bevel plus optional
 * subtle water-drop convex dome magnification.
 *
 * Neutral gray (128, 128) = zero shift; R encodes X shift, G encodes Y shift.
 */
export function generateLensMap(
  w: number,
  h: number,
  radius: number,
  bezel: number,
  dome = 0,
  ior = 1.56,
  maxDim = 128,
): string {
  if (typeof document === "undefined" || w < 4 || h < 4) return "";
  // Bucket dimensions slightly so similar capsules reuse cached textures cleanly
  const bw = w <= 96 ? Math.round(w / 2) * 2 : Math.round(w / 4) * 4;
  const bh = h <= 96 ? Math.round(h / 2) * 2 : Math.round(h / 4) * 4;
  const br = Math.round(radius * 2) / 2;
  const bb = Math.round(bezel * 2) / 2;
  const bd = Math.round(dome * 100);
  const bi = Math.round(ior * 100);
  const key = `${bw}x${bh}:${br}:${bb}:${bd}:${bi}:${maxDim}`;
  const hit = LENS_CACHE.get(key);
  if (hit) return hit;

  const { cw, ch, scale } = computeCanvasDims(bw, bh, bb, maxDim);
  const c = document.createElement("canvas");
  c.width = cw;
  c.height = ch;
  const ctx = c.getContext("2d");
  if (!ctx) return "";

  const img = ctx.createImageData(cw, ch);
  const d = img.data;
  // Fast neutral fill (R=128, G=128, B=128, A=255)
  new Uint32Array(d.buffer).fill(0xff808080);

  const lut = getSnellProfile(ior);
  const cr = Math.max(0, Math.min(br * scale, cw / 2, ch / 2));
  const cb = Math.max(0, Math.min(bb * scale, cw / 2, ch / 2));
  const hw = cw / 2;
  const hh = ch / 2;
  const invBezel = cb > 0 ? LUT_STEPS / cb : 0;
  const hasDome = dome > 0.001;

  // When there is no interior dome, skip the flat reading interior completely for speed
  const band = hasDome ? cw : Math.ceil(cb + cr) + 1;
  const xMidStart = Math.min(cw, band);
  const xMidEnd = Math.max(xMidStart, cw - band);
  const yMidStart = Math.min(ch, band);
  const yMidEnd = Math.max(yMidStart, ch - band);

  for (let y = 0; y < ch; y++) {
    const inMidY = !hasDome && y >= yMidStart && y < yMidEnd;
    const py = y + 0.5 - hh;
    const qy = Math.abs(py) - (hh - cr);
    const oy = qy > 0 ? qy : 0;
    const sy = py < 0 ? -1 : 1;
    const rowOff = y * cw;

    for (let x = 0; x < cw; x++) {
      if (inMidY && x === xMidStart && xMidEnd > xMidStart) {
        x = xMidEnd - 1;
        continue;
      }
      const px = x + 0.5 - hw;
      const qx = Math.abs(px) - (hw - cr);
      const ox = qx > 0 ? qx : 0;
      const inset = -(Math.hypot(ox, oy) + Math.min(qx > qy ? qx : qy, 0) - cr);
      if (inset <= 0) continue;

      let dx = 0;
      let dy = 0;
      if (inset < cb) {
        let nx = 0;
        let ny = 0;
        if (qx > 0 && qy > 0) {
          const l = Math.hypot(ox, oy) || 1;
          nx = (ox / l) * (px < 0 ? -1 : 1);
          ny = (oy / l) * sy;
        } else if (qx > qy) {
          nx = px < 0 ? -1 : 1;
        } else {
          ny = sy;
        }
        const lutIdx = Math.min(LUT_STEPS, Math.max(0, Math.round(inset * invBezel)));
        const m = lut[lutIdx];
        dx -= nx * m;
        dy -= ny * m;
      }
      if (hasDome) {
        dx -= (px / hw) * dome;
        dy -= (py / hh) * dome;
      }

      const idx = (rowOff + x) * 4;
      d[idx] = Math.max(0, Math.min(255, Math.round(128 + dx * 127)));
      d[idx + 1] = Math.max(0, Math.min(255, Math.round(128 + dy * 127)));
    }
  }

  ctx.putImageData(img, 0, 0);
  return lruSet(LENS_CACHE, key, c.toDataURL("image/png"));
}

/**
 * Generates (and LRU-caches) a Fresnel specular rim PNG data URI:
 * razor-sharp upper-left (-45°) specular catchlight + opposing lower-right (+135°)
 * internal caustic counter-glint + micro grazing meniscus edge.
 */
export function generateSpecularRimMap(
  w: number,
  h: number,
  radius: number,
  bezel: number,
  strength = 0.72,
  maxDim = 128,
): string {
  if (typeof document === "undefined" || w < 4 || h < 4 || strength <= 0) return "";
  const bw = w <= 96 ? Math.round(w / 2) * 2 : Math.round(w / 4) * 4;
  const bh = h <= 96 ? Math.round(h / 2) * 2 : Math.round(h / 4) * 4;
  const br = Math.round(radius * 2) / 2;
  const bb = Math.round(bezel * 2) / 2;
  const bs = Math.round(strength * 100);
  const key = `${bw}x${bh}:${br}:${bb}:${bs}:${maxDim}`;
  const hit = RIM_CACHE.get(key);
  if (hit) return hit;

  const { cw, ch, scale } = computeCanvasDims(bw, bh, bb, maxDim);
  const c = document.createElement("canvas");
  c.width = cw;
  c.height = ch;
  const ctx = c.getContext("2d");
  if (!ctx) return "";

  const img = ctx.createImageData(cw, ch);
  const d = img.data;
  const cr = Math.max(0, Math.min(br * scale, cw / 2, ch / 2));
  const cb = Math.max(0, Math.min(bb * scale, cw / 2, ch / 2));
  const hw = cw / 2;
  const hh = ch / 2;
  const lx = -Math.SQRT1_2;
  const ly = -Math.SQRT1_2;
  const reach = Math.max(1.4, cb * 0.15);
  const maxInset = Math.max(reach * 4.4, cb * 0.88);
  const band = Math.ceil(maxInset + cr) + 1;
  const xMidStart = Math.min(cw, band);
  const xMidEnd = Math.max(xMidStart, cw - band);
  const yMidStart = Math.min(ch, band);
  const yMidEnd = Math.max(yMidStart, ch - band);

  for (let y = 0; y < ch; y++) {
    const inMidY = y >= yMidStart && y < yMidEnd;
    const py = y + 0.5 - hh;
    const qy = Math.abs(py) - (hh - cr);
    const oy = qy > 0 ? qy : 0;
    const sy = py < 0 ? -1 : 1;
    const rowOff = y * cw;

    for (let x = 0; x < cw; x++) {
      if (inMidY && x === xMidStart && xMidEnd > xMidStart) {
        x = xMidEnd - 1;
        continue;
      }
      const px = x + 0.5 - hw;
      const qx = Math.abs(px) - (hw - cr);
      const ox = qx > 0 ? qx : 0;
      const inset = -(Math.hypot(ox, oy) + Math.min(qx > qy ? qx : qy, 0) - cr);
      if (inset <= 0 || inset > maxInset) continue;

      let nx = 0;
      let ny = 0;
      if (qx > 0 && qy > 0) {
        const l = Math.hypot(ox, oy) || 1;
        nx = (ox / l) * (px < 0 ? -1 : 1);
        ny = (oy / l) * sy;
      } else if (qx > qy) {
        nx = px < 0 ? -1 : 1;
      } else {
        ny = sy;
      }
      const dot = nx * lx + ny * ly;
      // Razor-sharp -45° top-left Fresnel catchlight + +135° opposing lower-right caustic +
      // crisp 1.5px crystal outer lip + subtle inner-bevel depth reflection.
      const spec = Math.pow(Math.max(0, dot), 2.0) * 0.96 + Math.pow(Math.max(0, -dot), 2.4) * 0.64;
      const fall = Math.exp(-inset / reach);
      const crispLip = 0.28 * Math.exp(-inset / 0.9);
      const causticSigma = Math.max(1.4, cb * 0.22);
      const innerCaustic =
        cb > 3
          ? 0.14 * Math.pow(Math.max(0, -dot), 1.8) * Math.exp(-Math.pow((inset - cb * 0.44) / causticSigma, 2))
          : 0;
      const alpha = Math.min(1, (spec * fall + crispLip + innerCaustic) * strength);
      const idx = (rowOff + x) * 4;
      d[idx] = d[idx + 1] = d[idx + 2] = 255;
      d[idx + 3] = Math.round(alpha * 255);
    }
  }

  ctx.putImageData(img, 0, 0);
  return lruSet(RIM_CACHE, key, c.toDataURL("image/png"));
}

export function getSvgDefsHost(): SVGSVGElement {
  let host = document.getElementById("lg-defs") as SVGSVGElement | null;
  if (!host) {
    host = document.createElementNS(SVG_NS, "svg");
    host.id = "lg-defs";
    host.setAttribute("aria-hidden", "true");
    host.setAttribute("width", "0");
    host.setAttribute("height", "0");
    host.style.position = "absolute";
    host.style.width = "0";
    host.style.height = "0";
    host.style.overflow = "hidden";
    host.style.pointerEvents = "none";
    document.body.appendChild(host);
  }
  return host;
}

export function svgEl<K extends string>(tag: K, attrs: Record<string, string | number>): SVGElement {
  const el = document.createElementNS(SVG_NS, tag) as SVGElement;
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
  return el;
}

export type OpticalFilterHandle = {
  id: string;
  filter: SVGElement;
  lensImage: SVGElement;
  rimImage: SVGElement | null;
  setSize: (w: number, h: number, radius: number, bezel: number) => void;
};

/**
 * Builds a physically-accurate SVG `<filter>` with Snell's-law `<feDisplacementMap>`,
 * true 3-channel Cauchy RGB chromatic dispersion (`feColorMatrix` + `feBlend mode="screen"`),
 * optional adaptive legibility transfer, and Fresnel specular rim compositing.
 */
export function createOpticalFilter(id: string, opts: GlassOpts, inlineBlurFallback: boolean): OpticalFilterHandle {
  const blurPx = opts.blur ?? 1.4;
  const sat = opts.saturate ?? 1.78;
  const scale = opts.depth ?? 44;
  const dispersion = Math.max(0, Math.min(0.32, opts.dispersion ?? 0.20));
  const dome = opts.dome ?? 0.03;
  const ior = opts.ior ?? 1.56;
  const rimStrength = opts.rimStrength ?? 0.84;
  const k = Math.max(0, Math.min(0.85, opts.legible ?? 0));
  const bright = opts.bright ?? 1.03;

  const filter = svgEl("filter", {
    id,
    filterUnits: "userSpaceOnUse",
    primitiveUnits: "userSpaceOnUse",
    "color-interpolation-filters": "sRGB",
  });

  const lensImage = svgEl("feImage", {
    x: 0,
    y: 0,
    preserveAspectRatio: "none",
    result: "lens",
  });
  filter.appendChild(lensImage);

  let refractedResult = "disp";
  if (dispersion > 0.005) {
    // True 3-channel RGB chromatic dispersion: Blue refracts more strongly than Green > Red
    const sR = (scale * (1 - dispersion)).toFixed(2);
    const sG = scale.toFixed(2);
    const sB = (scale * (1 + dispersion)).toFixed(2);
    filter.append(
      svgEl("feDisplacementMap", { in: "SourceGraphic", in2: "lens", scale: sR, xChannelSelector: "R", yChannelSelector: "G", result: "dR" }),
      svgEl("feColorMatrix", { in: "dR", type: "matrix", values: "1 0 0 0 0  0 0 0 0 0  0 0 0 0 0  0 0 0 1 0", result: "cR" }),
      svgEl("feDisplacementMap", { in: "SourceGraphic", in2: "lens", scale: sG, xChannelSelector: "R", yChannelSelector: "G", result: "dG" }),
      svgEl("feColorMatrix", { in: "dG", type: "matrix", values: "0 0 0 0 0  0 1 0 0 0  0 0 0 0 0  0 0 0 1 0", result: "cG" }),
      svgEl("feDisplacementMap", { in: "SourceGraphic", in2: "lens", scale: sB, xChannelSelector: "R", yChannelSelector: "G", result: "dB" }),
      svgEl("feColorMatrix", { in: "dB", type: "matrix", values: "0 0 0 0 0  0 0 0 0 0  0 0 1 0 0  0 0 0 1 0", result: "cB" }),
      svgEl("feBlend", { in: "cR", in2: "cG", mode: "screen", result: "cRG" }),
      svgEl("feBlend", { in: "cRG", in2: "cB", mode: "screen", result: "disp" }),
    );
  } else {
    filter.appendChild(
      svgEl("feDisplacementMap", {
        in: "SourceGraphic",
        in2: "lens",
        scale: scale.toFixed(2),
        xChannelSelector: "R",
        yChannelSelector: "G",
        result: "disp",
      }),
    );
  }

  // If browser cannot chain CSS blur/saturate after url(#id), run them right after refraction inside SVG
  if (inlineBlurFallback) {
    if (blurPx > 0.05) {
      filter.appendChild(
        svgEl("feGaussianBlur", { in: refractedResult, stdDeviation: blurPx.toFixed(2), edgeMode: "duplicate", result: "frost" }),
      );
      refractedResult = "frost";
    }
    if (Math.abs(sat - 1) > 0.01) {
      filter.appendChild(svgEl("feColorMatrix", { in: refractedResult, type: "saturate", values: sat.toFixed(2), result: "lift" }));
      refractedResult = "lift";
    }
  }

  // Optional legibility / brightness lift (keep k=0 for crystal-clear non-milky glass)
  if (k > 0 || (inlineBlurFallback && Math.abs(bright - 1) > 0.005)) {
    const transfer = svgEl("feComponentTransfer", { in: refractedResult, result: "toned" });
    const slope = ((1 - k) * (inlineBlurFallback ? bright : 1)).toFixed(3);
    for (const ch of ["feFuncR", "feFuncG", "feFuncB"]) {
      transfer.appendChild(svgEl(ch, { type: "linear", slope, intercept: k.toFixed(3) }));
    }
    filter.appendChild(transfer);
    refractedResult = "toned";
  }

  let rimImage: SVGElement | null = null;
  if (rimStrength > 0.01) {
    rimImage = svgEl("feImage", {
      x: 0,
      y: 0,
      preserveAspectRatio: "none",
      result: "rim",
    });
    filter.append(
      rimImage,
      svgEl("feBlend", { in: "rim", in2: refractedResult, mode: "screen" }),
    );
  }

  const setSize = (w: number, h: number, radius: number, bezel: number) => {
    const maxDim = Math.max(w, h) > 360 ? 160 : 128;
    filter.setAttribute("x", "0");
    filter.setAttribute("y", "0");
    filter.setAttribute("width", String(w));
    filter.setAttribute("height", String(h));

    lensImage.setAttribute("width", String(w));
    lensImage.setAttribute("height", String(h));
    lensImage.setAttribute("href", generateLensMap(w, h, radius, bezel, dome, ior, maxDim));

    if (rimImage) {
      rimImage.setAttribute("width", String(w));
      rimImage.setAttribute("height", String(h));
      rimImage.setAttribute("href", generateSpecularRimMap(w, h, radius, bezel, rimStrength, maxDim));
    }
  };

  return { id, filter, lensImage, rimImage, setSize };
}

/**
 * Mounts three shared `objectBoundingBox` optical SVG filters (`#plx-liquid-glass`,
 * `#plx-liquid-lens`, `#plx-liquid-surface`) once into `#lg-defs` so every pure-CSS
 * `.liquid-glass-pill`, `.liquid-glass-active`, `.liquid-glass-dock`, `.liquid-glass-bar`,
 * `.liquid-glass-fab`, and `.liquid-glass-surface` across the app gets true Snell's-law
 * optical refraction + RGB chromatic dispersion automatically!
 */
export function ensureGlobalGlassFilters(): void {
  if (globalFiltersMounted || !canRefract() || typeof document === "undefined") return;
  const host = getSvgDefsHost();
  const specs: Array<{
    id: string;
    w: number;
    h: number;
    radius: number;
    bezel: number;
    scale: number;
    dispersion: number;
    dome: number;
    rimStrength: number;
  }> = [
    { id: "plx-liquid-glass", w: 160, h: 40, radius: 20, bezel: 16, scale: 40, dispersion: 0.20, dome: 0.03, rimStrength: 0.78 },
    { id: "plx-liquid-lens", w: 160, h: 44, radius: 22, bezel: 18, scale: 48, dispersion: 0.22, dome: 0.05, rimStrength: 0.88 },
    { id: "plx-liquid-surface", w: 160, h: 96, radius: 20, bezel: 20, scale: 44, dispersion: 0.18, dome: 0, rimStrength: 0.80 },
  ];

  for (const s of specs) {
    if (document.getElementById(s.id)) continue;
    const href = generateLensMap(s.w, s.h, s.radius, s.bezel, s.dome, 1.56, 160);
    if (!href) continue;
    const rimHref = generateSpecularRimMap(s.w, s.h, s.radius, s.bezel, s.rimStrength, 160);
    const f = svgEl("filter", {
      id: s.id,
      x: "0%",
      y: "0%",
      width: "100%",
      height: "100%",
      filterUnits: "objectBoundingBox",
      "color-interpolation-filters": "sRGB",
    });
    const sR = (s.scale * (1 - s.dispersion)).toFixed(2);
    const sG = s.scale.toFixed(2);
    const sB = (s.scale * (1 + s.dispersion)).toFixed(2);
    f.append(
      svgEl("feImage", { href, x: "0%", y: "0%", width: "100%", height: "100%", preserveAspectRatio: "none", result: "lens" }),
      svgEl("feDisplacementMap", { in: "SourceGraphic", in2: "lens", scale: sR, xChannelSelector: "R", yChannelSelector: "G", result: "dR" }),
      svgEl("feColorMatrix", { in: "dR", type: "matrix", values: "1 0 0 0 0  0 0 0 0 0  0 0 0 0 0  0 0 0 1 0", result: "cR" }),
      svgEl("feDisplacementMap", { in: "SourceGraphic", in2: "lens", scale: sG, xChannelSelector: "R", yChannelSelector: "G", result: "dG" }),
      svgEl("feColorMatrix", { in: "dG", type: "matrix", values: "0 0 0 0 0  0 1 0 0 0  0 0 0 0 0  0 0 0 1 0", result: "cG" }),
      svgEl("feDisplacementMap", { in: "SourceGraphic", in2: "lens", scale: sB, xChannelSelector: "R", yChannelSelector: "G", result: "dB" }),
      svgEl("feColorMatrix", { in: "dB", type: "matrix", values: "0 0 0 0 0  0 0 0 0 0  0 0 1 0 0  0 0 0 1 0", result: "cB" }),
      svgEl("feBlend", { in: "cR", in2: "cG", mode: "screen", result: "cRG" }),
      svgEl("feBlend", { in: "cRG", in2: "cB", mode: "screen", result: "disp" }),
    );
    if (rimHref) {
      f.append(
        svgEl("feImage", { href: rimHref, x: "0%", y: "0%", width: "100%", height: "100%", preserveAspectRatio: "none", result: "rim" }),
        svgEl("feBlend", { in: "rim", in2: "disp", mode: "screen" }),
      );
    }
    host.appendChild(f);
  }
  globalFiltersMounted = true;
}

/**
 * Formats the CSS `backdrop-filter` string placing `url(#id)` FIRST so the SVG
 * `<feDisplacementMap>` refracts crisp underlying pixels BEFORE the subtle frost/saturate pass.
 */
export function buildBackdropFilterValue(filterId: string, opts: GlassOpts, useList: boolean): string {
  if (!useList) return `url(#${filterId})`;
  const blurPx = opts.blur ?? 1.8;
  const sat = opts.saturate ?? 1.72;
  const bright = opts.bright ?? 1.02;
  const parts = [`url(#${filterId})`];
  if (blurPx > 0.05) parts.push(`blur(${blurPx}px)`);
  if (Math.abs(sat - 1) > 0.01) parts.push(`saturate(${sat})`);
  if (Math.abs(bright - 1) > 0.005) parts.push(`brightness(${bright})`);
  return parts.join(" ");
}
