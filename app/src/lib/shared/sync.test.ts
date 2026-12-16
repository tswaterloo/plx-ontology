import { describe, expect, it } from "vitest";
import * as Y from "yjs";
import { setTokenProvider } from "@/lib/api-core";
import { openSharedDoc } from "./sync";
import { seedOf } from "@/components/shared/share-from-answer";

class FakeSocket {
  static last: FakeSocket[] = [];
  readyState = 1;
  binaryType = "";
  sent: Uint8Array[] = [];
  onmessage: ((ev: { data: unknown }) => void) | null = null;
  onclose: ((ev: { code: number }) => void) | null = null;
  constructor(public url: string) {
    FakeSocket.last.push(this);
  }
  send(d: Uint8Array) {
    this.sent.push(d);
  }
  close() {}
  text(m: object) {
    this.onmessage?.({ data: JSON.stringify(m) });
  }
  update(seq: number, u: Uint8Array) {
    const f = new Uint8Array(9 + u.length);
    f[0] = 1;
    new DataView(f.buffer).setBigUint64(1, BigInt(seq));
    f.set(u, 9);
    this.onmessage?.({ data: f.buffer });
  }
}
(globalThis as { WebSocket?: unknown }).WebSocket ??= { OPEN: 1 };

function remoteText(text: string): Uint8Array {
  const d = new Y.Doc();
  d.getText("t").insert(0, text);
  return Y.encodeStateAsUpdate(d);
}

describe("shared doc sync", () => {
  it("signed in with Microsoft, the socket is offered the bearer, never in its address", async () => {
    // a browser socket carries no Authorization header (12-15: every real person got 4401)
    setTokenProvider(async () => "tok.abc-1");
    try {
      const seen: { url: string; protocols?: string[] }[] = [];
      const conn = openSharedDoc("s_8", { user: { name: "Ben", color: "#000" }, socket: (url, protocols) => {
        seen.push({ url, protocols });
        return new FakeSocket(url) as unknown as WebSocket;
      } });
      await new Promise((r) => setTimeout(r, 0));
      expect(seen).toHaveLength(1);
      expect(seen[0].protocols).toEqual(["plx.v1", "plx.bearer.tok.abc-1"]);
      expect(seen[0].url).not.toContain("tok");
      conn.destroy();
    } finally {
      setTokenProvider(null);
    }
  });

  it("applies the server's updates, resumes after the last seq, and never sends a reader's edits", () => {
    FakeSocket.last = [];
    const conn = openSharedDoc("s_1", { user: { name: "Ben", color: "#000" }, socket: (u) => new FakeSocket(u) as unknown as WebSocket });
    const s1 = FakeSocket.last[0];
    expect(s1.url).toContain("/api/shared/items/s_1/sync?since=0");
    s1.text({ t: "hello", role: "view", seq: 1 });
    s1.update(1, remoteText("hello"));
    s1.text({ t: "synced", seq: 1 });
    expect(conn.doc.getText("t").toString()).toBe("hello");
    s1.sent = [];
    conn.doc.getText("t").insert(5, "!");
    expect(s1.sent.filter((f) => f[0] === 1)).toHaveLength(0);
    s1.onclose?.({ code: 1006 });
    expect(conn.status).toBe("offline");
    conn.destroy();
  });

  it("an edit sent into a socket that was already dead is sent again at the next sync", async () => {
    FakeSocket.last = [];
    const conn = openSharedDoc("s_2", { user: { name: "Ana", color: "#000" }, socket: (u) => new FakeSocket(u) as unknown as WebSocket });
    const s1 = FakeSocket.last[0];
    const x = remoteText("x");
    s1.text({ t: "hello", role: "edit", seq: 4, max_update: 1000 });
    s1.update(4, x);
    s1.text({ t: "synced", seq: 4 });
    s1.sent = [];
    conn.doc.getText("t").insert(0, "a"); // sent while the socket still reads open, never stored
    await new Promise((r) => setTimeout(r, 100));
    expect(s1.sent.filter((f) => f[0] === 1)).toHaveLength(1);
    s1.onclose?.({ code: 1006 });
    conn.doc.getText("t").insert(1, "b"); // typed offline
    conn.doc.getText("t").delete(2, 1); // and a deletion of the server's text
    await new Promise((r) => setTimeout(r, 600));
    const s2 = FakeSocket.last[1];
    expect(s2.url).toContain("since=4");
    s2.text({ t: "hello", role: "edit", seq: 4, max_update: 1000 });
    s2.text({ t: "synced", seq: 4 });
    const updates = s2.sent.filter((f) => f[0] === 1);
    expect(updates).toHaveLength(1);
    const check = new Y.Doc();
    Y.applyUpdate(check, x);
    Y.applyUpdate(check, updates[0].subarray(1));
    expect(check.getText("t").toString()).toBe("ab");
    expect(conn.saved()).toBe(false);
    // once the server relays it back, nothing is left to send
    s2.update(5, updates[0].subarray(1));
    expect(conn.saved()).toBe(true);
    conn.destroy();
  });

  it("a change past the server's bound is not sent and the person is told why", async () => {
    FakeSocket.last = [];
    const conn = openSharedDoc("s_4", { user: { name: "Ana", color: "#000" }, socket: (u) => new FakeSocket(u) as unknown as WebSocket });
    const s1 = FakeSocket.last[0];
    s1.text({ t: "hello", role: "edit", seq: 0, max_update: 64 });
    s1.text({ t: "synced", seq: 0 });
    s1.sent = [];
    conn.doc.getText("t").insert(0, "x".repeat(500));
    await new Promise((r) => setTimeout(r, 100));
    expect(s1.sent.filter((f) => f[0] === 1)).toHaveLength(0);
    expect(conn.notice).toMatch(/more than the 0\.0 MB one change can be/);
    s1.text({ t: "too_big", message: "This item has reached the 256.0 MB it can keep" });
    expect(conn.notice).toContain("256.0 MB");
    conn.destroy();
  });

  it("a withheld item stops the connection and says why", () => {
    FakeSocket.last = [];
    const conn = openSharedDoc("s_3", { user: { name: "Ben", color: "#000" }, socket: (u) => new FakeSocket(u) as unknown as WebSocket });
    FakeSocket.last[0].text({ t: "withheld", reason: "A source of this answer is no longer open to you." });
    expect([conn.status, conn.reason]).toEqual(["withheld", "A source of this answer is no longer open to you."]);
    conn.destroy();
  });

  it("a document shared from an answer holds figure references only, never the answer's values", () => {
    const d = new Y.Doc();
    Y.applyUpdate(d, seedOf("s_9", ["fig_a", "fig_b"]));
    const nodes = d.getXmlFragment("default").toArray() as Y.XmlElement[];
    expect(nodes.map((n) => [n.nodeName, n.getAttributes(), n.length])).toEqual([
      ["plxFigure", { item: "s_9", figure: "fig_a" }, 0],
      ["plxFigure", { item: "s_9", figure: "fig_b" }, 0],
      ["paragraph", {}, 0],
    ]);
  });
});
