import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  _resetOpticsCapabilityCache,
  buildBackdropFilterValue,
  canRefract,
  createOpticalFilter,
  ensureGlobalGlassFilters,
  generateLensMap,
  generateSpecularRimMap,
  getSnellProfile,
  GLASS_PRESETS,
} from "./liquid-glass-optics";

describe("Apple WWDC25 Optical Liquid Glass physics engine", () => {
  const origCSS = globalThis.CSS;
  const origMatchMedia = window.matchMedia;
  const origUA = navigator.userAgent;

  beforeEach(() => {
    _resetOpticsCapabilityCache();
    document.getElementById("lg-defs")?.remove();
  });

  afterEach(() => {
    _resetOpticsCapabilityCache();
    document.getElementById("lg-defs")?.remove();
    Object.defineProperty(globalThis, "CSS", { value: origCSS, configurable: true, writable: true });
    window.matchMedia = origMatchMedia;
    Object.defineProperty(navigator, "userAgent", { value: origUA, configurable: true });
    vi.restoreAllMocks();
  });

  it("computes a normalized Snell-Descartes convex squircle refraction profile from rim to flat core", () => {
    const lut = getSnellProfile(1.52);
    expect(lut.length).toBe(129);
    // Peak optical displacement occurs in the steep outer squircle meniscus (normalized to 1.0),
    // tapering smoothly to ~0 at the flat reading interior (t -> 1).
    expect(Math.max(...lut)).toBeCloseTo(1, 3);
    expect(lut[0]).toBeGreaterThan(0.8);
    expect(lut[lut.length - 1]).toBeLessThan(0.01);
    expect(lut[16]).toBeGreaterThan(lut[64]);
    expect(lut[64]).toBeGreaterThan(lut[112]);
    // Higher IOR refracts more strongly before normalization and remains cached per IOR
    expect(getSnellProfile(1.52)).toBe(lut);
    expect(getSnellProfile(1.62)).not.toBe(lut);
  });

  it("places url(#id) BEFORE blur/saturate/brightness in backdrop-filter for crisp edge bending", () => {
    const val = buildBackdropFilterValue("lg-test", GLASS_PRESETS.sidebarPill, true);
    expect(val).toMatch(/^url\(#lg-test\) blur\(0\.5px\) saturate\(1\.82\) brightness\(1\.04\)$/);
    expect(buildBackdropFilterValue("lg-test", GLASS_PRESETS.sidebarPill, false)).toBe("url(#lg-test)");
    expect(GLASS_PRESETS.composer.bezel).toBeGreaterThanOrEqual(16);
    expect(GLASS_PRESETS.composer.dispersion).toBeGreaterThanOrEqual(0.18);
  });

  it("builds a 3-channel RGB Cauchy chromatic dispersion SVG filter when dispersion > 0, and single-pass when 0", () => {
    const dispHandle = createOpticalFilter("lg-rgb", { depth: 36, dispersion: 0.15, rimStrength: 0.7 }, false);
    const dispMaps = dispHandle.filter.querySelectorAll("feDisplacementMap");
    const colorMatrices = dispHandle.filter.querySelectorAll("feColorMatrix");
    const blends = dispHandle.filter.querySelectorAll("feBlend");
    expect(dispMaps.length).toBe(3);
    expect(colorMatrices.length).toBe(3);
    // 2 screen blends for R+G+B recombination + 1 screen blend for Fresnel rim
    expect(blends.length).toBe(3);
    expect(Number(dispMaps[0].getAttribute("scale"))).toBeLessThan(Number(dispMaps[1].getAttribute("scale")));
    expect(Number(dispMaps[2].getAttribute("scale"))).toBeGreaterThan(Number(dispMaps[1].getAttribute("scale")));

    const monoHandle = createOpticalFilter("lg-mono", { depth: 30, dispersion: 0, rimStrength: 0 }, false);
    expect(monoHandle.filter.querySelectorAll("feDisplacementMap").length).toBe(1);
    expect(monoHandle.filter.querySelectorAll("feColorMatrix").length).toBe(0);
    expect(monoHandle.rimImage).toBeNull();
  });

  it("respects prefers-reduced-transparency and mounts global objectBoundingBox filters on Chromium", () => {
    Object.defineProperty(navigator, "userAgent", {
      value: "Mozilla/5.0 Chrome/136.0.0.0 Safari/537.36",
      configurable: true,
    });
    Object.defineProperty(globalThis, "CSS", {
      value: { supports: () => true },
      configurable: true,
      writable: true,
    });

    // Reduced transparency disables refraction cleanly
    window.matchMedia = vi.fn().mockImplementation((q: string) => ({
      matches: q.includes("prefers-reduced-transparency"),
      media: q,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    })) as unknown as typeof window.matchMedia;
    expect(canRefract()).toBe(false);
    ensureGlobalGlassFilters();
    expect(document.getElementById("plx-liquid-glass")).toBeNull();

    // Standard Chromium enables refraction and mounts all 3 global OBB optical filters
    _resetOpticsCapabilityCache();
    window.matchMedia = vi.fn().mockImplementation((q: string) => ({
      matches: false,
      media: q,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    })) as unknown as typeof window.matchMedia;

    // Mock 2D canvas context in jsdom so PNG data URIs serialize cleanly
    const mockCtx = {
      createImageData: (w: number, h: number) => ({ data: new Uint8ClampedArray(w * h * 4), width: w, height: h }),
      putImageData: vi.fn(),
    };
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(mockCtx as unknown as CanvasRenderingContext2D);
    vi.spyOn(HTMLCanvasElement.prototype, "toDataURL").mockReturnValue("data:image/png;base64,iVBORw0KGgo=");

    expect(canRefract()).toBe(true);
    ensureGlobalGlassFilters();
    expect(document.getElementById("plx-liquid-glass")).toBeTruthy();
    expect(document.getElementById("plx-liquid-lens")).toBeTruthy();
    expect(document.getElementById("plx-liquid-surface")).toBeTruthy();
    expect(document.getElementById("plx-liquid-lens")?.getAttribute("filterUnits")).toBe("objectBoundingBox");

    // Lens & specular rim generators cache bucketed maps
    const a = generateLensMap(212, 36, 18, 16, 0.06, 1.52, 128);
    const b = generateLensMap(212, 36, 18, 16, 0.06, 1.52, 128);
    expect(a).toBe("data:image/png;base64,iVBORw0KGgo=");
    expect(b).toBe(a);
    expect(generateSpecularRimMap(212, 36, 18, 16, 0.78, 128)).toBe("data:image/png;base64,iVBORw0KGgo=");
  });
});
