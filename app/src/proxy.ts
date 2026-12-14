import { NextResponse, type NextRequest } from "next/server";
import { buildCsp } from "@/lib/csp";

/** The old record-list addresses (owner 12-02: Records is not a page; it duplicated the Portal and
 *  Mission Control). Each opens Ask with search open (?find=1), or on the text the old address
 *  searched for (?q=). Only that text is carried: any other query (kind, list, status, and above all
 *  a q that Ask would run as a question) is dropped, so it is done here and not in next.config. A
 *  single record (/po/<ref>, /object/..., /source?handle=...) is never matched. */
export const RECORD_LIST_ADDRESSES: readonly string[] = [
  "/records", "/files", "/projects", "/po", "/schedule",
  "/orders", "/customers", "/suppliers", "/products", "/more", "/rd-projects",
];

export function recordListRedirect(url: URL): string | null {
  const path = url.pathname.length > 1 ? url.pathname.replace(/\/+$/, "") : url.pathname;
  if (!RECORD_LIST_ADDRESSES.includes(path)) return null;
  const to = new URL("/ask", "https://x.invalid");
  const text = (url.searchParams.get("q") ?? "").trim().slice(0, 200);
  to.searchParams.set("find", text || "1");
  return `${to.pathname}${to.search}`;   // a relative address: behind the proxy the request's own host is internal
}

const LOOPBACK_HOST = /^(?:localhost|127(?:\.\d+){3}|\[::1\]|::1)(?::\d+)?$/i;

function explicitPortOf(host: string): string | null {
  const withoutIpv6 = host.startsWith("[") ? host.replace(/^\[[^\]]+\]/, "") : host;
  const match = /:(\d+)$/.exec(withoutIpv6);
  return match ? match[1] : null;
}

function forwardedProto(headers: Headers): "http" | "https" | null {
  const tokens = (headers.get("x-forwarded-proto") ?? "")
    .split(",")
    .map((s) => s.trim().toLowerCase())
    .filter((s): s is "http" | "https" => s === "http" || s === "https");
  if (tokens.includes("https")) return "https";

  const fwd = headers.get("forwarded") ?? "";
  const fwdMatches = [...fwd.matchAll(/\bproto=(?:"?)(https?)(?:"?)\b/gi)].map((m) => m[1].toLowerCase());
  if (fwdMatches.includes("https")) return "https";

  if ((headers.get("x-forwarded-ssl") ?? "").trim().toLowerCase() === "on") return "https";
  const xfPort = (headers.get("x-forwarded-port") ?? "").split(",")[0]?.trim();
  if (xfPort === "443") return "https";

  if (tokens.includes("http") || fwdMatches.includes("http")) return "http";
  return null;
}

/** Derive the public origin from reverse-proxy headers (Caddy sets X-Forwarded-Proto/Host),
 *  never leaking the internal upstream host (127.0.0.1:3000) and rejecting malformed Host values. */
export function publicOrigin(request: Pick<NextRequest, "headers" | "nextUrl">): string {
  const rawHost = (request.headers.get("x-forwarded-host") ?? request.headers.get("host") ?? "")
    .split(",")[0]
    ?.trim();
  const host = rawHost && /^[^\s/@\\]+$/.test(rawHost) ? rawHost : request.nextUrl.host;

  let proto = forwardedProto(request.headers);
  const reqProto = request.nextUrl.protocol.replace(/:$/, "").toLowerCase();
  const refOrOrigin = request.headers.get("origin") ?? request.headers.get("referer") ?? "";
  const httpsRef = /^https:\/\//i.test(refOrOrigin);
  const isLoopback = LOOPBACK_HOST.test(host);
  const explicitPort = explicitPortOf(host);
  // Behind TLS-terminating Caddy, Next.js runs on loopback HTTP and its server synthesizes
  // `x-forwarded-proto: http` when an upstream hop omits it. Any non-loopback public host on
  // the standard HTTPS port (no explicit dev port like :3000 or :80) must redirect to https.
  const standardPublicHost = !isLoopback && (!explicitPort || explicitPort === "443");

  if (proto !== "https") {
    if (reqProto === "https" || httpsRef || standardPublicHost) {
      proto = "https";
    } else if (!proto) {
      proto = "http";
    }
  }

  try {
    return new URL(`${proto}://${host}`).origin;
  } catch {
    return request.nextUrl.origin;
  }
}

// Per-request CSP nonce (Next.js reads it from the request's CSP header and
// applies it to its scripts). /api never reaches here in production (Caddy
// routes it to operator_api, which gets its own deny-all CSP there).
export function proxy(request: NextRequest) {
  const gone = recordListRedirect(request.nextUrl);
  if (gone) return NextResponse.redirect(new URL(gone, publicOrigin(request)), 307);
  const bytes = new Uint8Array(18);
  crypto.getRandomValues(bytes);
  const nonce = btoa(String.fromCharCode(...bytes));
  const csp = buildCsp(nonce, { dev: process.env.NODE_ENV === "development" });

  const headers = new Headers(request.headers);
  headers.set("x-nonce", nonce);
  headers.set("Content-Security-Policy", csp);
  const response = NextResponse.next({ request: { headers } });
  response.headers.set("Content-Security-Policy", csp);
  return response;
}

export const config = {
  matcher: [
    {
      source: "/((?!api/|_next/static|_next/image|icon.svg|favicon.ico|apple-icon.png|manifest.webmanifest|robots.txt).*)",
      missing: [
        { type: "header", key: "next-router-prefetch" },
        { type: "header", key: "purpose", value: "prefetch" },
      ],
    },
  ],
};
