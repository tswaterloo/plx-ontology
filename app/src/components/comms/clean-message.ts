/**
 * Shared Mail & Teams message sanitizer, parser, and tokenizer.
 * Display-only: never mutates server-stored citation text.
 */

const RULE = /^\s*([_\-=*~])\1{9,}\s*$/;
const SIGN_OFF =
  /^\s*(?:regards|kind regards|best regards|warm regards|thanks|thank you|many thanks|best|cheers|sincerely|--)\b[ ,!.]*$/i;
const CONTACTISH = /@[\w.-]+\.\w|\+?\d[\d ().-]{7,}\d|^\s*[etmpfw]:\s|www\./i;
const SIGNATURE_MAX_LINES = 12;
const proseLine = (l: string) => l.trim().split(/\s+/).length >= 9;

const TRACKING_OR_BADGE_URL =
  /\.(?:png|jpe?g|gif|svg|ico|webp)(?:[?#]|$)|(?:\/(?:track|tracking|pixel|beacon|open|unsubscribe|optout|click)\b|\b(?:exclaimer|codetwo|wisestamp|sigsync|mandrillapp|hubspotlinks|sendgrid\.net\/ls\/click)\b)/i;

const SAFELINK_HOST = /(?:^|\.)safelinks\.protection\.outlook\.com$/i;

/**
 * Unwrap an Outlook SafeLinks URL into its real destination.
 * Returns `{ url, drop }` where `drop: true` means it's an empty/invalid or bare tracking/badge link.
 */
export function unwrapSafeLink(raw: string): { url: string; drop: boolean } {
  const trimmed = raw.trim().replace(/^<|>$/g, "");
  try {
    const u = new URL(trimmed);
    if (!SAFELINK_HOST.test(u.hostname)) {
      return { url: trimmed, drop: false };
    }
    const inner = u.searchParams.get("url");
    if (!inner) return { url: "", drop: true };
    let decoded = inner;
    try {
      decoded = decodeURIComponent(inner);
    } catch {
      decoded = inner;
    }
    const target = new URL(decoded);
    if (target.protocol !== "http:" && target.protocol !== "https:") {
      return { url: "", drop: true };
    }
    if (TRACKING_OR_BADGE_URL.test(target.href)) {
      return { url: "", drop: true };
    }
    return { url: target.href, drop: false };
  } catch {
    return { url: "", drop: true };
  }
}

/** Short, readable display label for a URL (e.g. `portal.blulabs.com/orders/123`). */
export function formatLinkLabel(rawUrl: string): string {
  try {
    const u = new URL(rawUrl);
    const host = u.hostname.replace(/^www\./i, "");
    const path = u.pathname === "/" ? "" : u.pathname.replace(/\/+$/, "");
    const full = `${host}${path}`;
    if (full.length <= 52) return full;
    return `${full.slice(0, 49)}…`;
  } catch {
    return rawUrl.length > 52 ? `${rawUrl.slice(0, 49)}…` : rawUrl;
  }
}

function decodeHtmlEntities(s: string): string {
  return s
    .replace(/&nbsp;/gi, " ")
    .replace(/&amp;/gi, "&")
    .replace(/&lt;/gi, "<")
    .replace(/&gt;/gi, ">")
    .replace(/&quot;/gi, '"')
    .replace(/&#39;|&apos;/gi, "'")
    .replace(/&#x([0-9a-f]+);/gi, (_m, hex: string) => {
      const code = parseInt(hex, 16);
      return Number.isFinite(code) && code > 0 ? String.fromCodePoint(code) : "";
    })
    .replace(/&#(\d+);/g, (_m, dec: string) => {
      const code = parseInt(dec, 10);
      return Number.isFinite(code) && code > 0 ? String.fromCodePoint(code) : "";
    });
}

/**
 * Clean a raw Mail or Teams body for human reading:
 * - Strips HTML tags, styles, scripts, entities, zero-width chars
 * - Strips BOTH complete AND server-truncated CID image markers (`[cid:...]`, `[cid:abc-`)
 * - Strips `<mailto:...>` duplicates
 * - Unwraps Outlook SafeLinks into real URLs (or drops tracking/signature image links); NEVER emits `(link)`
 */
export function cleanMessageText(text: string): string {
  if (!text) return "";
  let out = text
    .replace(/\r\n?/g, "\n")
    .replace(/<(?:style|script)\b[^>]*>[\s\S]*?<\/(?:style|script)>/gi, "")
    // Preserve href from <a href="...">label</a> when helpful before tag stripping
    .replace(
      /<a\b[^>]*\bhref=["']([^"']+)["'][^>]*>([\s\S]*?)<\/a>/gi,
      (_m, href: string, inner: string) => {
        const cleanInner = inner.replace(/<[^>]+>/g, "").trim();
        const unwrapped = unwrapSafeLink(href);
        if (unwrapped.drop) return cleanInner;
        if (!cleanInner) return unwrapped.url;
        if (cleanInner.includes(unwrapped.url) || unwrapped.url.includes(cleanInner)) return unwrapped.url;
        return `${cleanInner} (${unwrapped.url})`;
      },
    )
    .replace(/<br\s*\/?>/gi, "\n")
    .replace(/<\/(?:p|div|tr|li|h[1-6]|blockquote)>/gi, "\n")
    // Strip HTML tags but keep angle-bracketed URLs/mailto/cid for dedicated handling below
    .replace(
      /<\/?(?:p|div|span|font|b|strong|i|em|u|s|strike|table|tbody|thead|tfoot|tr|td|th|ul|ol|li|html|head|body|meta|img|hr|h[1-6]|blockquote|pre|code|small|center|section|article|header|footer|o:p)\b[^>]*>/gi,
      "",
    );

  out = decodeHtmlEntities(out);

  // Strip both complete (`[cid:img@01D]`) AND server-truncated (`[cid:c86b90ec-cbc4-`) CID inline-image markers
  // without eating prose after a space when a closing bracket was truncated off.
  out = out
    .replace(/\[cid:[^\]]*\]/gi, "")
    .replace(/\[cid:[^\s\]]*/gi, "")
    .replace(/<cid:[^>]*>/gi, "")
    .replace(/<cid:[^\s>]*/gi, "")
    .replace(/<mailto:[^>\s]+>/gi, "");

  // Deduplicate "https://example.com<https://...>": the bracketed copy (often a SafeLink) goes,
  // also when the stored text ends inside it with no closing bracket (12-05: a run link printed twice)
  out = out.replace(/(\bhttps?:\/\/\S+?|\bwww\.\S+?)\s*<https?:\/\/[^>\s]*(?:>|(?=\s|$))/gi, (_m, shown: string) => shown);

  // Unwrap angle-bracketed Outlook SafeLinks
  out = out.replace(
    /<(https?:\/\/[^>\s]*safelinks\.protection\.outlook\.com[^>\s]*)>/gi,
    (_m, url: string) => {
      const { url: real, drop } = unwrapSafeLink(url);
      return drop ? "" : ` ${real}`;
    },
  );

  // Unwrap bare Outlook SafeLinks
  out = out.replace(
    /\bhttps?:\/\/[^\s<>()]*safelinks\.protection\.outlook\.com[^\s<>()]*/gi,
    (url: string) => {
      const { url: real, drop } = unwrapSafeLink(url);
      return drop ? "" : real;
    },
  );

  // Remove angle brackets around plain remaining URLs: <https://example.com> -> https://example.com
  out = out.replace(/<(https?:\/\/[^>\s]+)>/gi, "$1");

  // Clean empty parens/brackets left behind after stripping CIDs or dropped SafeLinks
  out = out
    .replace(/\(\s*\)/g, "")
    .replace(/\[\s*\]/g, "")
    .replace(/[\u200B-\u200D\uFEFF\u00AD]/g, "");

  return out
    .split("\n")
    .map((l) => (RULE.test(l) ? "–" : l.replace(/[ \t]{2,}/g, " ").replace(/[ \t]+$/, "")))
    .join("\n")
    .replace(/^\s*$\n(?=\s*$)/gm, "")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

function signatureLike(tail: string[]): boolean {
  const filled = tail.filter((l) => l.trim());
  return filled.length > 0 && filled.length <= SIGNATURE_MAX_LINES && !filled.some(proseLine);
}

/**
 * Split body into main content and trailing signature while preserving business instructions.
 */
export function splitSignatureBlock(body: string): { main: string; signature: string } {
  const lines = body.split("\n");
  let cut = -1;
  for (let i = lines.length - 1; i > 0; i--) {
    if (SIGN_OFF.test(lines[i]) && signatureLike(lines.slice(i + 1))) {
      cut = i;
      break;
    }
  }
  if (cut < 0) {
    for (let i = 1; i + 2 < lines.length; i++) {
      if (lines[i - 1].trim() !== "" || lines[i].trim() === "") continue;
      const tail = lines.slice(i);
      if (
        tail.filter((l) => CONTACTISH.test(l)).length >= 2 &&
        signatureLike(tail) &&
        tail.filter((l) => l.trim()).every((l) => l.trim().length < 60)
      ) {
        cut = i;
        break;
      }
    }
  }
  if (cut < 0) return { main: body, signature: "" };
  return { main: lines.slice(0, cut).join("\n").trim(), signature: lines.slice(cut).join("\n").trim() };
}

const EXTERNAL_BANNER_START =
  /^\s*(?:\[?EXTERNAL(?:\s+EMAIL)?\]?\s*:?|CAUTION:\s*This\s+e-?mail\s+originated\s+(?:from\s+)?outside|WARNING:\s*This\s+e-?mail\s+originated\s+(?:from\s+)?outside|EXTERNAL\s+SENDER\b)/i;

const LEGAL_DISCLAIMER_START =
  /^\s*(?:CONFIDENTIALITY\s+NOTICE|LEGAL\s+DISCLAIMER|PRIVILEGED\s+(?:AND|&)\s+CONFIDENTIAL|IMPORTANT\s+NOTICE\s*:|DISCLAIMER\s*:|This\s+(?:e-?mail|message|communication)\s+(?:and\s+any\s+(?:attachments?|files?)\s+)?(?:is|are|may\s+be)\s+(?:intended\s+(?:solely|only)|confidential|privileged)|The\s+information\s+contained\s+in\s+this\s+(?:e-?mail|message|transmission)|If\s+you\s+(?:are\s+not\s+the\s+intended\s+recipient|have\s+received\s+this\s+(?:e-?mail|message)\s+in\s+error)|Please\s+consider\s+the\s+environment\s+before\s+printing)/i;

/**
 * Extract leading external-sender warning banners and trailing legal/confidentiality disclaimers.
 */
export function splitDisclaimers(body: string): { main: string; disclaimer: string } {
  if (!body) return { main: "", disclaimer: "" };
  const lines = body.split("\n");
  const disclaimers: string[] = [];

  // 1. Leading external warning banner (first paragraph)
  let start = 0;
  while (start < lines.length && !lines[start].trim()) start++;
  if (start < lines.length && EXTERNAL_BANNER_START.test(lines[start])) {
    let end = start + 1;
    while (end < lines.length && lines[end].trim() !== "") {
      // Stop if the banner was only one line followed immediately by a greeting
      if (/^(?:hi|hello|dear|good\s+(?:morning|afternoon|evening))\b/i.test(lines[end].trim())) break;
      end++;
    }
    const remaining = lines.slice(end).join("\n").trim();
    if (remaining) {
      disclaimers.push(lines.slice(start, end).join("\n").trim());
      lines.splice(0, end);
    }
  }

  // 2. Trailing confidentiality / legal notice
  let legalCut = -1;
  for (let i = 0; i < lines.length; i++) {
    if (LEGAL_DISCLAIMER_START.test(lines[i])) {
      const before = lines.slice(0, i).join("\n").trim();
      if (before.length > 0) {
        legalCut = i;
        break;
      }
    }
  }
  if (legalCut >= 0) {
    disclaimers.push(lines.slice(legalCut).join("\n").trim());
    lines.splice(legalCut);
  }

  return {
    main: lines.join("\n").trim(),
    disclaimer: disclaimers.filter(Boolean).join("\n\n"),
  };
}

const ON_WROTE_SINGLE = /^\s*On\s+.{6,160}\bwrote:\s*$/i;
const ON_START = /^\s*On\s+(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun|[A-Z][a-z]{2,8}\s+\d|\d{1,2}\s+[A-Z][a-z]{2,8}|\d{4}-\d{2}-\d{2})/i;
const ORIGINAL_MSG_SEP = /^\s*-{2,}\s*(?:Original Message|Forwarded message)\s*-{2,}\s*$/i;
const OUTLOOK_FROM = /^\s*From:\s+\S+/i;
const OUTLOOK_SENT = /^\s*(?:Sent|Date):\s+\S+/i;
const OUTLOOK_TO_SUBJ = /^\s*(?:To|Cc|Subject):\s+\S+/i;

/**
 * Fold quoted reply chains (`On ... wrote:`, `-----Original Message-----`, Outlook `From:/Sent:/To:/Subject:`,
 * or consecutive `> ` quoted lines) behind a collapsible toggle.
 */
export function splitQuotedChain(body: string): { main: string; quoted: string } {
  if (!body) return { main: "", quoted: "" };
  const lines = body.split("\n");
  let cut = -1;

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const hasMainAbove = lines.slice(0, i).some((l) => l.trim().length > 0 && l.trim() !== "–");
    if (!hasMainAbove) continue;

    // 1. "-----Original Message-----" / "---------- Forwarded message ----------"
    if (ORIGINAL_MSG_SEP.test(line)) {
      cut = i;
      break;
    }

    // 2. "On Mon, Oct 5, 2026 at 2:30 PM Jane <j@x.com> wrote:" (single or wrapped across 2 lines)
    if (ON_WROTE_SINGLE.test(line)) {
      cut = i;
      break;
    }
    if (ON_START.test(line) && i + 1 < lines.length && /\bwrote:\s*$/i.test(lines[i + 1])) {
      cut = i;
      break;
    }

    // 3. Outlook reply header block: From: ... followed closely by Sent:/Date: (and optional To:/Subject:)
    if (OUTLOOK_FROM.test(line)) {
      const lookahead = lines.slice(i + 1, i + 6).filter((l) => l.trim().length > 0);
      if (lookahead.some((l) => OUTLOOK_SENT.test(l)) && lookahead.some((l) => OUTLOOK_TO_SUBJ.test(l))) {
        // Include a preceding separator line ("–") in the cut so no stray rule remains
        cut = i > 0 && lines[i - 1].trim() === "–" ? i - 1 : i;
        break;
      }
    }

    // 4. Consecutive "> " quoted lines (2+ lines, or at end after blank line)
    if (/^\s*>\s?/.test(line)) {
      let run = 0;
      for (let j = i; j < lines.length && (/^\s*>\s?/.test(lines[j]) || lines[j].trim() === ""); j++) {
        if (/^\s*>\s?/.test(lines[j])) run++;
      }
      if (run >= 2) {
        cut = i;
        break;
      }
    }
  }

  if (cut < 0) return { main: body, quoted: "" };
  const main = lines
    .slice(0, cut)
    .join("\n")
    .replace(/\n+[\u2013\u2014]\s*$/, "")
    .trim();
  const quoted = lines.slice(cut).join("\n").trim();
  if (!main) return { main: body, quoted: "" };
  return { main, quoted };
}

const TECH_LINE =
  /^\s*(?:AADSTS\d{4,6}\s*:|(?:Request\s*Id|Correlation\s*Id|Trace\s*Id|Timestamp|Error\s*Code|Flag\s+sign-in\s+errors|Troubleshooting\s+details|Server\s+Error|Stack\s*Trace)\s*:|Traceback\s+\(most recent call last\):|File\s+"[^"]+",\s+line\s+\d+|at\s+\S+\s*\([^)]+:\d+(?::\d+)?\)|(?:TypeError|ReferenceError|ValueError|RuntimeError|NullReferenceException|HttpRequestException|System\.\w+Exception)\s*:)/i;
const TECH_CONTINUATION =
  /^\s*(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|at\s+\S+|Caused by:|Message:|InnerException:|Status\s*Code:|Tenant\s*Id:|App\s*Id:|User\s*Id:|Device\s*Id:|Client\s*Id:|\.\.\.\s*\d+\s*more)/i;

/**
 * Extract pasted stack traces and AADSTS / Entra UUID diagnostic dumps into a collapsible technical block.
 */
export function splitTechnicalDetails(body: string): { main: string; technical: string } {
  if (!body) return { main: "", technical: "" };
  const lines = body.split("\n");
  const mainLines: string[] = [];
  const techBlocks: string[] = [];

  let i = 0;
  while (i < lines.length) {
    if (TECH_LINE.test(lines[i])) {
      let j = i + 1;
      let techCount = 1;
      while (j < lines.length) {
        const l = lines[j];
        if (!l.trim()) {
          // Include blank line only if next non-empty line is still technical
          let k = j + 1;
          while (k < lines.length && !lines[k].trim()) k++;
          if (k < lines.length && (TECH_LINE.test(lines[k]) || TECH_CONTINUATION.test(lines[k]))) {
            j++;
            continue;
          }
          break;
        }
        if (TECH_LINE.test(l) || TECH_CONTINUATION.test(l)) {
          techCount++;
          j++;
          continue;
        }
        break;
      }
      const isAadsts = /^\s*AADSTS\d{4,6}\s*:/i.test(lines[i]);
      if (techCount >= 2 || isAadsts) {
        techBlocks.push(lines.slice(i, j).join("\n").trim());
        i = j;
        continue;
      }
    }
    mainLines.push(lines[i]);
    i++;
  }

  if (techBlocks.length === 0) return { main: body, technical: "" };
  const main = mainLines.join("\n").replace(/\n{3,}/g, "\n\n").trim();
  const technical = techBlocks.join("\n\n").trim();
  if (!main) {
    // Keep a concise summary line if the entire message was an error dump
    return { main: technical.split("\n")[0] ?? "", technical };
  }
  return { main, technical };
}

export interface ParsedMessage {
  main: string;
  quoted: string;
  signature: string;
  disclaimer: string;
  technical: string;
}

/**
 * Full message pipeline: clean HTML/CID/SafeLinks -> fold quoted reply chain ->
 * fold legal/external disclaimers -> fold technical error dumps -> fold signature.
 */
export function parseMessageParts(
  rawText: string,
  options: { isEmail?: boolean; isTeams?: boolean } = {},
): ParsedMessage {
  const cleaned = cleanMessageText(rawText);
  if (!cleaned) {
    return { main: "", quoted: "", signature: "", disclaimer: "", technical: "" };
  }
  const { main: afterQuote, quoted } = splitQuotedChain(cleaned);
  const { main: afterDisclaimer, disclaimer } = splitDisclaimers(afterQuote);
  const { main: afterTech, technical } = splitTechnicalDetails(afterDisclaimer);
  const sigSplit = options.isEmail ? splitSignatureBlock(afterTech) : { main: afterTech, signature: "" };
  const main = sigSplit.signature
    ? sigSplit.main.replace(/\n+[\u2013\u2014]\s*$/, "").trim()
    : sigSplit.main;

  return {
    main,
    quoted,
    signature: sigSplit.signature,
    disclaimer,
    technical,
  };
}

/**
 * Clean a Teams/Mail sender display name:
 * strips `(Team chat)`, `(Teams)`, `(Channel)`, `(External)`, `(Guest)`, and angle-bracket emails.
 */
export function cleanSenderName(raw: string | null | undefined): string {
  if (!raw) return "";
  let s = raw
    .replace(/\s*\((?:team\s*chat|teams|channel|group\s*chat|direct\s*message|dm|external|guest)\)\s*/gi, " ")
    .replace(/\s*\([^)]*@[^)]*\)\s*/g, " ")
    .replace(/\s*<[^>]+>\s*/g, " ")
    .replace(/^"+|"+$/g, "")
    .replace(/\s+/g, " ")
    .trim();
  if (!s) {
    const emailMatch = /<([^>]+@[^>]+)>/.exec(raw);
    s = emailMatch ? emailMatch[1] : raw.trim();
  }
  if (/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(s)) {
    const local = s.split("@")[0].replace(/[._-]+/g, " ").trim();
    if (local) {
      return local
        .split(/\s+/)
        .map((w) => (w ? w[0].toUpperCase() + w.slice(1) : ""))
        .join(" ");
    }
  }
  return s;
}

/** Extract clean 1–2 character initials from a sender name (never picking up `(Team chat)`). */
export function senderInitials(raw: string | null | undefined): string {
  const clean = cleanSenderName(raw);
  const parts = clean
    .replace(/@.*/, "")
    .replace(/[^A-Za-z0-9\s._-]+/g, " ")
    .split(/[\s._-]+/)
    .filter(Boolean);
  if (parts.length === 0) return "?";
  if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
  return `${parts[0][0]}${parts[parts.length - 1][0]}`.toUpperCase();
}

/** Clean single-line preview snippet for thread rows and compact cards. */
export function cleanSnippet(raw: string | null | undefined, maxLen = 140): string {
  if (!raw) return "";
  const parsed = parseMessageParts(raw, { isEmail: true });
  const text = (parsed.main || cleanMessageText(raw)).replace(/\s+/g, " ").trim();
  if (!text) return "";
  if (text.length <= maxLen) return text;
  return `${text.slice(0, maxLen - 1).trimEnd()}…`;
}

export type MessageToken =
  | { type: "text"; value: string }
  | { type: "link"; value: string; href: string; label: string }
  | { type: "email"; value: string; href: string }
  | { type: "mention"; value: string };

const TOKEN_RE =
  /(https?:\/\/[^\s<>()]+[^\s<>().,;:!?'"])|(\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b)|((?:^|(?<=[\s(\[]))@[A-Z][a-zA-Z'-]+(?:\s+[A-Z][a-zA-Z'-]+)?)/g;

/**
 * Tokenize cleaned message prose into plain text, clickable URLs, mailto links, and optional `@Mention` chips.
 */
export function tokenizeMessageText(text: string, options: { mentions?: boolean } = {}): MessageToken[] {
  if (!text) return [];
  const out: MessageToken[] = [];
  let last = 0;
  for (const m of text.matchAll(TOKEN_RE)) {
    const idx = m.index ?? 0;
    const raw = m[0];
    if (idx > last) {
      out.push({ type: "text", value: text.slice(last, idx) });
    }
    if (m[1]) {
      const unwrapped = unwrapSafeLink(m[1]);
      if (!unwrapped.drop && unwrapped.url) {
        out.push({
          type: "link",
          value: unwrapped.url,
          href: unwrapped.url,
          label: formatLinkLabel(unwrapped.url),
        });
      }
    } else if (m[2]) {
      out.push({ type: "email", value: m[2], href: `mailto:${m[2]}` });
    } else if (m[3] && options.mentions) {
      out.push({ type: "mention", value: m[3] });
    } else {
      out.push({ type: "text", value: raw });
    }
    last = idx + raw.length;
  }
  if (last < text.length) {
    out.push({ type: "text", value: text.slice(last) });
  }
  return out;
}
