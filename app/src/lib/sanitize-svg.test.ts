import { describe, expect, it } from "vitest";
import { sanitizeSvg } from "./sanitize-svg";

describe("sanitizeSvg", () => {
  it("preserves clean vector org-chart SVG with gradients, shapes, text, and responsive viewBox", () => {
    const raw = `
      <svg viewBox="0 0 960 540" width="960" height="540" xmlns="http://www.w3.org/2000/svg">
        <title>Company Org Structure</title>
        <defs>
          <linearGradient id="hdr" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stop-color="#1e3a8a" />
            <stop offset="100%" stop-color="#2563eb" />
          </linearGradient>
        </defs>
        <g id="root">
          <rect x="340" y="24" width="280" height="64" rx="10" fill="url(#hdr)" stroke="#1d4ed8" stroke-width="1.5" />
          <text x="480" y="62" text-anchor="middle" fill="#ffffff" font-family="sans-serif" font-size="14" font-weight="600">
            Executive Leadership
          </text>
          <path d="M 480 88 L 480 140 L 220 140 L 220 170" fill="none" stroke="#64748b" stroke-width="1.5" />
          <circle cx="220" cy="170" r="4" fill="#64748b" />
        </g>
      </svg>
    `;
    const result = sanitizeSvg(raw);
    expect(result).not.toBeNull();
    expect(result!.title).toBe("Company Org Structure");
    expect(result!.width).toBe(960);
    expect(result!.height).toBe(540);
    expect(result!.svg).toContain('viewBox="0 0 960 540"');
    expect(result!.svg).toContain('fill="url(#hdr)"');
    expect(result!.svg).toContain("<linearGradient");
    expect(result!.svg).toContain("Executive Leadership");
    expect(result!.svg).toContain('role="img"');
    expect(result!.svg).toContain("max-w-full");
  });

  it("derives viewBox from width/height when viewBox is omitted and falls back to 800x480", () => {
    const withDims = sanitizeSvg('<svg width="640" height="320"><rect x="10" y="10" width="100" height="50" /></svg>');
    expect(withDims).not.toBeNull();
    expect(withDims!.width).toBe(640);
    expect(withDims!.height).toBe(320);
    expect(withDims!.svg).toContain('viewBox="0 0 640 320"');

    const bare = sanitizeSvg('<svg><circle cx="40" cy="40" r="20" /></svg>');
    expect(bare).not.toBeNull();
    expect(bare!.width).toBe(800);
    expect(bare!.height).toBe(480);
    expect(bare!.svg).toContain('viewBox="0 0 800 480"');
  });

  it("strips dangerous tags, event handlers, foreignObject, external URLs, and script vectors", () => {
    const hostile = `
      <?xml-stylesheet type="text/xsl" href="https://evil.test/x.xsl"?>
      <svg viewBox="0 0 400 200" onload="alert(1)" xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">
        <script>alert('xss')</script>
        <style>@import url("https://evil.test/steal.css");</style>
        <foreignObject x="0" y="0" width="100" height="100">
          <iframe src="https://evil.test/phish"></iframe>
        </foreignObject>
        <a href="javascript:alert(2)"><rect x="1" y="1" width="10" height="10" /></a>
        <image href="https://evil.test/pixel.png" width="10" height="10" />
        <use xlink:href="https://evil.test/sprite.svg#icon" />
        <animate attributeName="x" from="0" to="100" dur="1s" />
        <set attributeName="fill" to="red" />
        <rect
          x="20"
          y="20"
          width="120"
          height="60"
          onclick="alert(3)"
          OnMouseOver="alert(4)"
          fill="url(https://evil.test/grad#g)"
          stroke="#0f172a"
          style="fill:#e2e8f0;background-image:url(https://evil.test/bg.png);opacity:0.9;filter:url(javascript:alert(5))"
        />
        <text x="80" y="55" style="font-size:13px;behavior:url(xss.htc)">Safe Box</text>
      </svg>
    `;
    const result = sanitizeSvg(hostile);
    expect(result).not.toBeNull();
    const out = result!.svg;
    expect(out).not.toMatch(/<script/i);
    expect(out).not.toMatch(/<style/i);
    expect(out).not.toMatch(/<foreignObject/i);
    expect(out).not.toMatch(/<iframe/i);
    expect(out).not.toMatch(/<a\b/i);
    expect(out).not.toMatch(/<image/i);
    expect(out).not.toMatch(/<use/i);
    expect(out).not.toMatch(/<animate/i);
    expect(out).not.toMatch(/<set\b/i);
    expect(out).not.toMatch(/\bonload\b/i);
    expect(out).not.toMatch(/\bonclick\b/i);
    expect(out).not.toMatch(/\bonmouseover\b/i);
    expect(out).not.toMatch(/javascript:/i);
    expect(out.replaceAll("http://www.w3.org/2000/svg", "")).not.toMatch(/https?:\/\//i);
    expect(out).not.toMatch(/evil\.test/i);
    expect(out).not.toMatch(/behavior/i);
    expect(out).toContain("Safe Box");
    expect(out).toContain('stroke="#0f172a"');
    expect(out).toContain("fill:#e2e8f0");
  });

  it("blocks CSS backslash escapes, comments, image-set/cross-fade, author classes, and child elements inside title/desc", () => {
    const bypass = `
      <svg viewBox="0 0 400 200" class="fixed inset-0 z-50 w-screen h-screen" preserveAspectRatio="xMidYMid /*evil*/" xmlns="http://www.w3.org/2000/svg">
        <title><g><rect x="0" y="0" width="10" height="10"/></g>Safe Title</title>
        <desc><text>Nested</text>Safe Description</desc>
        <rect
          x="10"
          y="10"
          width="80"
          height="40"
          class="fixed inset-0"
          fill="\\75rl('\\68ttps\\3a\\2f\\2fevil.test/track.png')"
          stroke="rgba(37, 99, 235, 0.8)"
          style="fill:\\75rl('\\68ttps\\3a\\2f\\2fevil.test/track.png');opacity:0.9"
        />
        <rect
          x="100"
          y="10"
          width="80"
          height="40"
          fill="image-set('evil.png' 1x)"
          stroke="cross-fade(red, blue)"
          style="fill:image-set(url(#a) 1x);stroke:hsl(220 80% 50%)"
        />
        <rect
          x="190"
          y="10"
          width="80"
          height="40"
          fill="rgba(15, 23, 42, 0.15)"
          style="fill:rgb(241, 245, 249);stroke:hsla(215, 25%, 27%, 0.9)"
        />
      </svg>
    `;
    const result = sanitizeSvg(bypass);
    expect(result).not.toBeNull();
    const out = result!.svg;
    expect(out).not.toContain("fixed inset-0");
    expect(out).not.toContain("z-50");
    expect(out).not.toContain("w-screen");
    expect(out).not.toContain("\\75");
    expect(out).not.toContain("evil.test");
    expect(out).not.toContain("image-set");
    expect(out).not.toContain("cross-fade");
    expect(out).not.toContain("/*");
    expect(out).toContain('preserveAspectRatio="xMidYMid meet"');
    expect(out).toContain('class="block w-full max-w-full h-auto"');
    // Standard color functions remain allowed
    expect(out).toContain('stroke="rgba(37, 99, 235, 0.8)"');
    expect(out).toContain('fill="rgba(15, 23, 42, 0.15)"');
    expect(out).toContain("fill:rgb(241, 245, 249)");
    expect(out).toContain("stroke:hsl(220 80% 50%)");
    // <title> and <desc> copy text nodes only, stripping nested child elements
    expect(result!.title).toBe("Safe Title");
    expect(out).toContain("<title>Safe Title</title>");
    expect(out).toContain("<desc>Safe Description</desc>");
  });

  it("rejects DOCTYPE/ENTITY, invalid XML, and SVGs with no safe drawable primitives", () => {
    expect(sanitizeSvg('<!DOCTYPE svg [<!ENTITY xxe "bad">]><svg><text>&xxe;</text></svg>')).toBeNull();
    expect(sanitizeSvg("<svg><rect></svg>")).toBeNull();
    expect(sanitizeSvg("<svg><script>alert(1)</script></svg>")).toBeNull();
    expect(sanitizeSvg("<div>not svg</div>")).toBeNull();
    expect(sanitizeSvg("")).toBeNull();
  });

  it("escapes bare unescaped ampersands in SVG text nodes instead of failing XML parsing", () => {
    const raw = '<svg viewBox="0 0 200 60"><text x="10" y="30">& packaging & ship</text><text x="10" y="50">R&D &amp; QA</text></svg>';
    const result = sanitizeSvg(raw);
    expect(result).not.toBeNull();
    expect(result!.svg).toContain("&amp; packaging &amp; ship");
    expect(result!.svg).toContain("R&amp;D &amp; QA");
  });
});
