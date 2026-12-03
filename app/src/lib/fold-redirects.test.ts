import { NextRequest } from "next/server";
import { describe, expect, it } from "vitest";
import config from "../../next.config";
import { proxy, publicOrigin, RECORD_LIST_ADDRESSES, recordListRedirect } from "../proxy";

const go = (u: string) => {
  const to = recordListRedirect(new URL(u, "https://wb.example"));
  return to === null ? null : new URL(to, "https://x.invalid");
};

describe("the record list addresses open search on Ask (owner 12-02: no Records pages)", () => {
  it("sends every old list address to Ask with search open", () => {
    for (const p of RECORD_LIST_ADDRESSES) expect(`${go(p)!.pathname}${go(p)!.search}`, p).toBe("/ask?find=1");
    // relative: behind Caddy the request's own host is the internal one
    expect(recordListRedirect(new URL("https://internal:3000/records"))).toBe("/ask?find=1");
    for (const p of ["/records?kind=projects", "/records?kind=orders&list=purchase_orders", "/po/", "/projects?item=PRJ-1"]) {
      expect(go(p)?.search, p).toBe("?find=1");
    }
  });

  it("carries only the text the old address searched for, never a q that Ask would run", () => {
    expect(go("/records?q=PO%205598&kind=orders")?.search).toBe("?find=PO+5598");
    expect(go("/files?q=coa")?.search).toBe("?find=coa");
    const to = go("/records?q=late%20orders&mode=agent&source=x")!;
    expect(to.searchParams.get("q")).toBeNull();
    expect([...to.searchParams.keys()]).toEqual(["find"]);
    expect(go("/records?q=%20%20")?.search).toBe("?find=1");
  });

  it("leaves a single record page and every other page alone", () => {
    for (const p of ["/po/PO100412", "/object/PurchaseOrder/x", "/source?handle=h", "/customer/C1", "/order", "/quality", "/ask", "/recordsx", "/"]) {
      expect(go(p), p).toBeNull();
    }
  });

  it("is not also a next.config redirect (it would pass the whole query on)", async () => {
    const rules = await config.redirects!();
    for (const p of RECORD_LIST_ADDRESSES) expect(rules.some((r) => r.source === p), p).toBe(false);
    expect(rules.some((r) => String(r.destination).startsWith("/records"))).toBe(false);
  });

  it("proxy returns valid absolute 307 redirects for all 11 folded routes without leaking internal upstream host", () => {
    for (const p of RECORD_LIST_ADDRESSES) {
      const req = new NextRequest(`http://127.0.0.1:3000${p}`, {
        headers: {
          "x-forwarded-proto": "https",
          "x-forwarded-host": "app.example.com",
        },
      });
      const res = proxy(req);
      expect(res.status, p).toBe(307);
      const loc = res.headers.get("location");
      expect(loc, p).toBe("https://app.example.com/ask?find=1");
      expect(() => new URL(loc!), p).not.toThrow();
    }

    const withQuery = new NextRequest("http://127.0.0.1:3000/files?q=coa&kind=docs", {
      headers: { "x-forwarded-proto": "https", host: "wb.example.com" },
    });
    const resQuery = proxy(withQuery);
    expect(resQuery.status).toBe(307);
    expect(resQuery.headers.get("location")).toBe("https://wb.example.com/ask?find=coa");

    // Direct request without forwarded headers falls back cleanly to request.nextUrl.origin
    const direct = new NextRequest("http://localhost:3000/po");
    expect(proxy(direct).headers.get("location")).toBe("http://localhost:3000/ask?find=1");

    // Malformed forwarded host is rejected and falls back to request.nextUrl.origin
    const badHost = new NextRequest("http://localhost:3000/files", {
      headers: { "x-forwarded-host": "evil.example/path" },
    });
    expect(publicOrigin(badHost)).toBe("http://localhost:3000");

    // Multi-value X-Forwarded-Proto, RFC 7239 Forwarded, X-Forwarded-Port: 443, and proxied public hosts emit https directly
    const multiProto = new NextRequest("http://127.0.0.1:3000/files", {
      headers: { "x-forwarded-proto": "https, http", "x-forwarded-host": "app.example.com" },
    });
    expect(proxy(multiProto).headers.get("location")).toBe("https://app.example.com/ask?find=1");

    const rfcForwarded = new NextRequest("http://127.0.0.1:3000/po", {
      headers: { forwarded: 'for=10.0.0.1;proto="https";host=app.example.com', host: "app.example.com" },
    });
    expect(proxy(rfcForwarded).headers.get("location")).toBe("https://app.example.com/ask?find=1");

    const port443 = new NextRequest("http://127.0.0.1:3000/orders", {
      headers: { "x-forwarded-port": "443", host: "app.example.com" },
    });
    expect(proxy(port443).headers.get("location")).toBe("https://app.example.com/ask?find=1");

    const proxiedNoProto = new NextRequest("http://127.0.0.1:3000/files?q=coa", {
      headers: { host: "app.example.com" },
    });
    expect(proxy(proxiedNoProto).headers.get("location")).toBe("https://app.example.com/ask?find=coa");

    // Next.js loopback HTTP listener synthesizes x-forwarded-proto: http and nextUrl.host = Host;
    // standard-port public hosts behind TLS-terminating Caddy still redirect directly to https.
    const nextSynthesizedHttp = new NextRequest("http://app.example.com/files", {
      headers: { host: "app.example.com", "x-forwarded-proto": "http", "x-forwarded-port": "3000" },
    });
    expect(proxy(nextSynthesizedHttp).headers.get("location")).toBe("https://app.example.com/ask?find=1");

    const nextHostNoProto = new NextRequest("http://app.example.com/po?q=batch", {
      headers: { host: "app.example.com" },
    });
    expect(proxy(nextHostNoProto).headers.get("location")).toBe("https://app.example.com/ask?find=batch");

    const reverseOrderMultiProto = new NextRequest("http://127.0.0.1:3000/schedule", {
      headers: { "x-forwarded-proto": "http, https", host: "app.example.com" },
    });
    expect(proxy(reverseOrderMultiProto).headers.get("location")).toBe("https://app.example.com/ask?find=1");

    // Explicit non-443 dev port stays plain http when no https signal is present
    const lanDevPort = new NextRequest("http://10.0.0.5:3000/po", {
      headers: { host: "10.0.0.5:3000" },
    });
    expect(proxy(lanDevPort).headers.get("location")).toBe("http://10.0.0.5:3000/ask?find=1");
  });
});
