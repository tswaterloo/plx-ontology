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

// Per-request CSP nonce (Next.js reads it from the request's CSP header and
// applies it to its scripts). /api never reaches here in production (Caddy
// routes it to operator_api, which gets its own deny-all CSP there).
export function proxy(request: NextRequest) {
  const gone = recordListRedirect(request.nextUrl);
  if (gone) return new NextResponse(null, { status: 307, headers: { Location: gone } });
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
      source: "/((?!api/|_next/static|_next/image|icon.svg).*)",
      missing: [
        { type: "header", key: "next-router-prefetch" },
        { type: "header", key: "purpose", value: "prefetch" },
      ],
    },
  ],
};
