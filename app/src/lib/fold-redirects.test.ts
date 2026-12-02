import { describe, expect, it } from "vitest";
import config from "../../next.config";
import { RECORD_LIST_ADDRESSES, recordListRedirect } from "../proxy";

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
});
