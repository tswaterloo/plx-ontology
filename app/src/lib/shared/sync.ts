// The live connection to a co-edited item (operator_api/shared_routes.py): one Y.Doc and
// Awareness over the item's sync socket.
//
// Nothing typed is lost: a second document (`shadow`) holds exactly what the server has sent
// back (every stored update is relayed to everyone, its sender too). Whatever the person's
// document holds beyond it is not yet stored, so each (re)sync sends that difference
// (Y.encodeStateAsUpdate against the shadow's state vector): edits sent into a socket that
// was already dead, or made offline, go again until the server has them. Local edits are
// gathered for a moment and sent as one update; one past the server's bound for a change is
// not sent, and the person is told in plain words (`notice`).
import * as Y from "yjs";
import { Awareness, applyAwarenessUpdate, encodeAwarenessUpdate, removeAwarenessStates } from "y-protocols/awareness";
import { headers, usesBearerToken } from "@/lib/api-core";
import type { SharedRole } from "./api";

export const SUBPROTOCOL = "plx.v1";
export const BEARER_PROTOCOL = "plx.bearer.";

export type SyncStatus = "connecting" | "synced" | "offline" | "withheld" | "refused";
const MSG_UPDATE = 1;
const MSG_AWARENESS = 2;
const REMOTE = "remote";
const GATHER_MS = 60;
/** Until the server says its bound (hello), the socket's frame limit with room to spare. */
const DEFAULT_MAX = 8 * 1024 * 1024;

export type SharedConn = {
  doc: Y.Doc;
  awareness: Awareness;
  /** What TipTap's CollaborationCaret takes as `provider`. */
  provider: { doc: Y.Doc; awareness: Awareness };
  role: SharedRole | null;
  status: SyncStatus;
  reason: string | null;
  /** A plain sentence for the person when a change could not be shared (too large). */
  notice: string | null;
  seq: number;
  /** Whether everything typed here is stored on the server (copies its state: not per keystroke). */
  saved(): boolean;
  on(event: "status", fn: () => void): () => void;
  destroy(): void;
};

export function syncUrl(itemId: string, since: number, loc: Location = window.location): string {
  const proto = loc.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${loc.host}/api/shared/items/${encodeURIComponent(itemId)}/sync?since=${since}`;
}

function frame(kind: number, data: Uint8Array): Uint8Array {
  const out = new Uint8Array(data.length + 1);
  out[0] = kind;
  out.set(data, 1);
  return out;
}

const mb = (n: number) => `${(n / 1024 / 1024).toFixed(1)} MB`;

export function openSharedDoc(
  itemId: string,
  opts: { user: { name: string; color: string }; socket?: (url: string, protocols?: string[]) => WebSocket } = { user: { name: "", color: "#888" } },
): SharedConn {
  const doc = new Y.Doc();
  const shadow = new Y.Doc();
  const awareness = new Awareness(doc);
  awareness.setLocalStateField("user", opts.user);
  const listeners = new Set<() => void>();
  let ws: WebSocket | null = null;
  let closed = false;
  let retry = 500;
  let max = DEFAULT_MAX;
  let gathered: Uint8Array[] = [];
  let timer: ReturnType<typeof setTimeout> | null = null;
  const conn: SharedConn = {
    doc,
    awareness,
    provider: { doc, awareness },
    role: null,
    status: "connecting",
    reason: null,
    notice: null,
    seq: 0,
    saved: () => unsent() === null,
    on(_e, fn) {
      listeners.add(fn);
      return () => listeners.delete(fn);
    },
    destroy() {
      closed = true;
      if (timer) clearTimeout(timer);
      removeAwarenessStates(awareness, [doc.clientID], "local");
      ws?.close();
      awareness.destroy();
      doc.destroy();
      shadow.destroy();
    },
  };
  const emit = () => listeners.forEach((fn) => fn());
  const set = (status: SyncStatus, reason: string | null = conn.reason) => {
    conn.status = status;
    conn.reason = reason;
    emit();
  };
  const open = () => ws !== null && ws.readyState === WebSocket.OPEN;
  const canEdit = () => conn.role === "edit" || conn.role === "owner";

  /** What this document holds that the server has not sent back (structs or deletions);
   * null when nothing. Run on each (re)sync only: it copies the server's state once. */
  function unsent(): Uint8Array | null {
    const diff = Y.encodeStateAsUpdate(doc, Y.encodeStateVector(shadow));
    const probe = new Y.Doc();
    Y.applyUpdate(probe, Y.encodeStateAsUpdate(shadow));
    const before = Y.snapshot(probe);
    Y.applyUpdate(probe, diff);
    const same = Y.equalSnapshots(before, Y.snapshot(probe));
    probe.destroy();
    return same ? null : diff;
  }

  function sendUpdate(update: Uint8Array): void {
    if (!open() || !canEdit() || conn.status !== "synced") return; // sent at the next sync
    if (update.length > max) {
      conn.notice = `That change is ${mb(update.length)}, more than the ${mb(max)} one change can be, so it was not shared. Undo it, or make it in smaller parts.`;
      emit();
      return;
    }
    ws!.send(frame(MSG_UPDATE, update));
    if (conn.notice) {
      conn.notice = null;
      emit();
    }
  }

  const flush = () => {
    timer = null;
    if (!gathered.length) return;
    const merged = gathered.length === 1 ? gathered[0] : Y.mergeUpdates(gathered);
    gathered = [];
    sendUpdate(merged);
  };

  doc.on("update", (update: Uint8Array, origin: unknown) => {
    if (origin === REMOTE) return;
    gathered.push(update);
    if (!timer) timer = setTimeout(flush, GATHER_MS);
  });
  awareness.on("update", ({ added, updated, removed }: { added: number[]; updated: number[]; removed: number[] }, origin: unknown) => {
    if (origin === REMOTE || !open()) return;
    ws!.send(frame(MSG_AWARENESS, encodeAwarenessUpdate(awareness, [...added, ...updated, ...removed])));
  });

  // A browser's socket carries no Authorization header: signed in with Microsoft, the app
  // offers its bearer as a subprotocol beside SUBPROTOCOL (operator_api/shared_routes.py
  // socket_headers); the server answers SUBPROTOCOL alone.
  const connect = () => {
    if (closed) return;
    set("connecting");
    if (!usesBearerToken()) return dial(undefined);
    headers({}).then(
      (h) => {
        const token = (h.Authorization ?? "").replace(/^Bearer /, "");
        if (!closed) dial(token ? [SUBPROTOCOL, BEARER_PROTOCOL + token] : undefined);
      },
      () => { if (!closed) dial(undefined); },
    );
  };
  const dial = (protocols: string[] | undefined) => {
    const sock = (opts.socket ?? ((u, p) => new WebSocket(u, p)))(syncUrl(itemId, conn.seq), protocols);
    sock.binaryType = "arraybuffer";
    ws = sock;
    sock.onmessage = (ev) => {
      if (typeof ev.data === "string") {
        const msg = JSON.parse(ev.data) as { t: string; role?: SharedRole; seq?: number; reason?: string; message?: string; max_update?: number };
        if (msg.t === "hello" || msg.t === "role") {
          conn.role = msg.role ?? conn.role;
          if (typeof msg.max_update === "number") max = msg.max_update;
          emit();
        } else if (msg.t === "synced") {
          retry = 500;
          set("synced", null);
          // everything typed here the server does not have yet, as one update
          const diff = canEdit() ? unsent() : null;
          gathered = [];
          if (diff) sendUpdate(diff);
          sock.send(frame(MSG_AWARENESS, encodeAwarenessUpdate(awareness, [doc.clientID])));
        } else if (msg.t === "too_big") {
          conn.notice = msg.message ?? "That change is too large to share.";
          emit();
        } else if (msg.t === "withheld") {
          closed = true;
          set("withheld", msg.reason ?? null);
        } else if (msg.t === "refused" && msg.reason !== "read_only") {
          closed = true;
          set("refused", msg.reason ?? null);
        }
        return;
      }
      const data = new Uint8Array(ev.data as ArrayBuffer);
      if (data[0] === MSG_UPDATE) {
        const seq = Number(new DataView(data.buffer, data.byteOffset + 1, 8).getBigUint64(0));
        const update = data.subarray(9);
        Y.applyUpdate(shadow, update, REMOTE);
        Y.applyUpdate(doc, update, REMOTE);
        conn.seq = Math.max(conn.seq, seq);
      } else if (data[0] === MSG_AWARENESS) {
        applyAwarenessUpdate(awareness, data.subarray(1), REMOTE);
      }
    };
    sock.onclose = (ev) => {
      ws = null;
      if (closed) return;
      if (ev.code === 4401 || ev.code === 4403 || ev.code === 4404 || ev.code === 4400) {
        closed = true;
        set(conn.status === "withheld" ? "withheld" : "refused");
        return;
      }
      set("offline");
      setTimeout(connect, retry);
      retry = Math.min(retry * 2, 5000);
    };
  };
  connect();
  return conn;
}
