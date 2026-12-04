// Strict allowlist SVG sanitizer for Ask inline vector diagrams.
// Parses with DOMParser ("image/svg+xml"), rebuilds a clean SVG DOM tree using ONLY
// safe vector primitives/containers/text, strips scripts/events/external URLs/foreignObject,
// and ensures a responsive viewBox. Zero external dependencies, zero network fetches.

export interface SanitizedSvg {
  svg: string;
  title: string | null;
  width: number;
  height: number;
}

const ALLOWED_TAGS: Record<string, string> = {
  svg: "svg",
  g: "g",
  defs: "defs",
  lineargradient: "linearGradient",
  radialgradient: "radialGradient",
  stop: "stop",
  clippath: "clipPath",
  mask: "mask",
  marker: "marker",
  pattern: "pattern",
  rect: "rect",
  circle: "circle",
  ellipse: "ellipse",
  line: "line",
  polyline: "polyline",
  polygon: "polygon",
  path: "path",
  text: "text",
  tspan: "tspan",
  title: "title",
  desc: "desc",
};

const ALLOWED_ATTRS = new Set([
  "viewbox",
  "preserveaspectratio",
  "id",
  "x",
  "y",
  "x1",
  "y1",
  "x2",
  "y2",
  "cx",
  "cy",
  "r",
  "rx",
  "ry",
  "width",
  "height",
  "d",
  "points",
  "dx",
  "dy",
  "rotate",
  "textlength",
  "lengthadjust",
  "transform",
  "fill",
  "fill-opacity",
  "fill-rule",
  "stroke",
  "stroke-width",
  "stroke-opacity",
  "stroke-dasharray",
  "stroke-dashoffset",
  "stroke-linecap",
  "stroke-linejoin",
  "stroke-miterlimit",
  "opacity",
  "font-family",
  "font-size",
  "font-weight",
  "font-style",
  "text-anchor",
  "dominant-baseline",
  "alignment-baseline",
  "letter-spacing",
  "word-spacing",
  "text-decoration",
  "offset",
  "stop-color",
  "stop-opacity",
  "gradientunits",
  "gradienttransform",
  "spreadmethod",
  "fx",
  "fy",
  "fr",
  "markerwidth",
  "markerheight",
  "markerunits",
  "refx",
  "refy",
  "orient",
  "patternunits",
  "patterncontentunits",
  "patterntransform",
  "clippathunits",
  "maskunits",
  "maskcontentunits",
  "clip-path",
  "clip-rule",
  "mask",
  "marker-start",
  "marker-mid",
  "marker-end",
  "role",
  "aria-label",
  "aria-labelledby",
  "aria-hidden",
  "vector-effect",
  "shape-rendering",
  "text-rendering",
  "paint-order",
  "style",
]);

const CANONICAL_ATTRS: Record<string, string> = {
  viewbox: "viewBox",
  preserveaspectratio: "preserveAspectRatio",
  textlength: "textLength",
  lengthadjust: "lengthAdjust",
  gradientunits: "gradientUnits",
  gradienttransform: "gradientTransform",
  spreadmethod: "spreadMethod",
  markerwidth: "markerWidth",
  markerheight: "markerHeight",
  markerunits: "markerUnits",
  refx: "refX",
  refy: "refY",
  patternunits: "patternUnits",
  patterncontentunits: "patternContentUnits",
  patterntransform: "patternTransform",
  clippathunits: "clipPathUnits",
  maskunits: "maskUnits",
  maskcontentunits: "maskContentUnits",
};

const ALLOWED_STYLE_PROPS = new Set([
  "fill",
  "fill-opacity",
  "fill-rule",
  "stroke",
  "stroke-width",
  "stroke-opacity",
  "stroke-dasharray",
  "stroke-dashoffset",
  "stroke-linecap",
  "stroke-linejoin",
  "stroke-miterlimit",
  "opacity",
  "font-family",
  "font-size",
  "font-weight",
  "font-style",
  "text-anchor",
  "dominant-baseline",
  "alignment-baseline",
  "letter-spacing",
  "word-spacing",
  "text-decoration",
  "stop-color",
  "stop-opacity",
  "paint-order",
  "shape-rendering",
  "vector-effect",
  "display",
  "visibility",
  "clip-path",
  "mask",
  "marker-start",
  "marker-mid",
  "marker-end",
]);

const URL_BEARING_ATTRS = new Set([
  "fill",
  "stroke",
  "clip-path",
  "mask",
  "marker-start",
  "marker-mid",
  "marker-end",
]);

const LOCAL_URL_REF = /^url\(\s*#[A-Za-z_][A-Za-z0-9_:-]*\s*\)$/i;
const SAFE_COLOR_FUNC = /^(?:rgba?|hsla?)\(\s*[0-9.%\s,/-]+\s*\)$/i;
const DANGEROUS_VALUE_RE =
  /(?:javascript|vbscript|data)\s*:|(?:https?|file|ftp)\s*:|\/\/|@import|expression\s*\(|-moz-binding|behavior\s*:|(?:image-set|-webkit-image-set|cross-fade|element|src)\s*\(/i;

function isSafeAttrValue(attrLower: string, rawValue: string): boolean {
  const value = rawValue.trim();
  if (!value) return true;
  if (attrLower !== "aria-label" && (value.includes("\\") || value.includes("/*"))) {
    return false;
  }
  // Strip ASCII control characters and whitespace when testing for obfuscated protocol schemes.
  const compact = value.replace(/[\u0000-\u0020]+/g, "");
  if (DANGEROUS_VALUE_RE.test(value) || DANGEROUS_VALUE_RE.test(compact)) {
    return false;
  }
  if (/url\s*\(/i.test(value) || /url\s*\(/i.test(compact)) {
    if (!URL_BEARING_ATTRS.has(attrLower)) return false;
    return LOCAL_URL_REF.test(value);
  }
  if (URL_BEARING_ATTRS.has(attrLower) && value.includes("(")) {
    return LOCAL_URL_REF.test(value) || SAFE_COLOR_FUNC.test(value);
  }
  return true;
}

function sanitizeStyleAttr(rawStyle: string): string | null {
  if (rawStyle.includes("\\") || rawStyle.includes("/*")) return null;
  const safeParts: string[] = [];
  for (const decl of rawStyle.split(";")) {
    const idx = decl.indexOf(":");
    if (idx <= 0) continue;
    const prop = decl.slice(0, idx).trim().toLowerCase();
    const val = decl.slice(idx + 1).trim();
    if (!ALLOWED_STYLE_PROPS.has(prop)) continue;
    if (!isSafeAttrValue(prop, val)) continue;
    safeParts.push(`${prop}:${val}`);
  }
  return safeParts.length > 0 ? safeParts.join(";") : null;
}

function parsePositiveNumber(raw: string | null): number | null {
  if (!raw) return null;
  const m = /^\s*([0-9]+(?:\.[0-9]+)?)\s*(?:px)?\s*$/i.exec(raw);
  if (!m) return null;
  const n = Number(m[1]);
  return Number.isFinite(n) && n > 0 && n <= 10000 ? n : null;
}

function parseViewBox(raw: string | null): { minX: number; minY: number; width: number; height: number } | null {
  if (!raw) return null;
  const parts = raw
    .trim()
    .split(/[\s,]+/)
    .map((p) => Number(p));
  if (parts.length !== 4 || parts.some((n) => !Number.isFinite(n))) return null;
  const [minX, minY, width, height] = parts;
  if (width <= 0 || height <= 0 || width > 20000 || height > 20000) return null;
  return { minX, minY, width, height };
}

function stripOuterNoise(raw: string): string {
  // Drop XML prolog / DOCTYPE / processing instructions before parsing so entity expansion or
  // <?xml-stylesheet?> never enters DOMParser.
  return raw
    .replace(/^\uFEFF/, "")
    .replace(/<\?[\s\S]*?\?>/g, "")
    .replace(/<!DOCTYPE[\s\S]*?>/gi, "")
    .trim();
}

const SVG_NS = "http://www.w3.org/2000/svg";

function copySafeChildren(source: Element, target: Element, doc: Document): void {
  const targetTag = target.localName.toLowerCase();
  const textOnly = targetTag === "title" || targetTag === "desc";
  for (const child of Array.from(source.childNodes)) {
    if (child.nodeType === 3) {
      // Text node
      const text = child.textContent ?? "";
      if (text) target.appendChild(doc.createTextNode(text));
      continue;
    }
    if (textOnly || child.nodeType !== 1) {
      // Inside <title>/<desc> (HTML5 integration points), never recurse into child elements.
      // Drop comments, processing instructions, CDATA, etc.
      continue;
    }
    const el = child as Element;
    const canonicalTag = ALLOWED_TAGS[el.localName.toLowerCase()];
    if (!canonicalTag) {
      // Reject non-allowlisted element and its entire subtree.
      continue;
    }
    const clean = doc.createElementNS(SVG_NS, canonicalTag);
    for (const attr of Array.from(el.attributes)) {
      const nameLower = attr.name.toLowerCase();
      if (nameLower.startsWith("on")) continue;
      if (nameLower === "xmlns" || nameLower.startsWith("xmlns:")) continue;
      if (nameLower.includes(":")) continue; // Reject xlink:href and any foreign-namespace attribute
      if (!ALLOWED_ATTRS.has(nameLower)) continue;
      if (nameLower === "style") {
        const cleanStyle = sanitizeStyleAttr(attr.value);
        if (cleanStyle) clean.setAttribute("style", cleanStyle);
        continue;
      }
      if (!isSafeAttrValue(nameLower, attr.value)) continue;
      const outName = CANONICAL_ATTRS[nameLower] ?? nameLower;
      clean.setAttribute(outName, attr.value);
    }
    copySafeChildren(el, clean, doc);
    target.appendChild(clean);
  }
}

/**
 * Strictly sanitize an SVG string using a DOM allowlist.
 * Returns null if the input is not valid SVG XML or lacks an `<svg>` root element.
 */
export function sanitizeSvg(raw: string): SanitizedSvg | null {
  if (!raw || typeof raw !== "string") return null;
  if (typeof DOMParser === "undefined" || typeof XMLSerializer === "undefined") return null;

  const cleaned = stripOuterNoise(raw);
  if (!cleaned || !cleaned.includes("<svg")) return null;

  // Reject DOCTYPE / ENTITY tricks even if nested.
  if (/<!(?:DOCTYPE|ENTITY)\b/i.test(cleaned)) return null;

  // Escape bare ampersands that aren't already valid XML entities (e.g. "<text>& packaging & ship</text>")
  // so strict "image/svg+xml" parsing doesn't fail on ordinary business labels.
  const normalized = cleaned.replace(/&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)/g, "&amp;");

  let parsed: Document;
  try {
    parsed = new DOMParser().parseFromString(normalized, "image/svg+xml");
  } catch {
    return null;
  }

  if (parsed.getElementsByTagName("parsererror").length > 0) {
    return null;
  }

  const root = parsed.documentElement;
  if (!root || root.localName.toLowerCase() !== "svg") {
    return null;
  }

  const outDoc = parsed.implementation.createDocument(SVG_NS, "svg", null);
  const outRoot = outDoc.documentElement;

  const vb = parseViewBox(root.getAttribute("viewBox") ?? root.getAttribute("viewbox"));
  const attrW = parsePositiveNumber(root.getAttribute("width"));
  const attrH = parsePositiveNumber(root.getAttribute("height"));
  const width = vb ? vb.width : (attrW ?? 800);
  const height = vb ? vb.height : (attrH ?? 480);
  const viewBox = vb ? `${vb.minX} ${vb.minY} ${vb.width} ${vb.height}` : `0 0 ${width} ${height}`;

  for (const attr of Array.from(root.attributes)) {
    const nameLower = attr.name.toLowerCase();
    if (nameLower.startsWith("on")) continue;
    if (nameLower === "xmlns" || nameLower.startsWith("xmlns:")) continue;
    if (nameLower.includes(":")) continue;
    if (nameLower === "width" || nameLower === "height" || nameLower === "viewbox") continue;
    if (!ALLOWED_ATTRS.has(nameLower)) continue;
    if (nameLower === "style") {
      const cleanStyle = sanitizeStyleAttr(attr.value);
      if (cleanStyle) outRoot.setAttribute("style", cleanStyle);
      continue;
    }
    if (!isSafeAttrValue(nameLower, attr.value)) continue;
    outRoot.setAttribute(CANONICAL_ATTRS[nameLower] ?? nameLower, attr.value);
  }

  outRoot.setAttribute("xmlns", SVG_NS);
  outRoot.setAttribute("viewBox", viewBox);
  outRoot.setAttribute("preserveAspectRatio", outRoot.getAttribute("preserveAspectRatio") || "xMidYMid meet");
  outRoot.setAttribute("class", "block w-full max-w-full h-auto");
  outRoot.setAttribute("role", "img");

  copySafeChildren(root, outRoot, outDoc);

  // Require at least one graphical or text child so empty/stripped malicious SVGs fail cleanly.
  const hasDrawable = Array.from(outRoot.getElementsByTagName("*")).some((el) => {
    const tag = el.localName.toLowerCase();
    return (
      tag === "rect" ||
      tag === "circle" ||
      tag === "ellipse" ||
      tag === "line" ||
      tag === "polyline" ||
      tag === "polygon" ||
      tag === "path" ||
      tag === "text"
    );
  });
  if (!hasDrawable) return null;

  const titleEl = outRoot.getElementsByTagName("title")[0];
  const titleText = titleEl?.textContent?.trim() || null;
  if (!outRoot.getAttribute("aria-label")) {
    outRoot.setAttribute("aria-label", titleText || "Diagram");
  }

  const serialized = new XMLSerializer().serializeToString(outRoot);
  return {
    svg: serialized,
    title: titleText,
    width,
    height,
  };
}
