// Merge Yjs updates for the API's shared-item store (operator_api/shared_items.yjs_merge):
// stdin is each update as a 4-byte big-endian length and its bytes; stdout is Y.mergeUpdates
// of them all. The server never interprets an update itself.
import * as Y from "yjs";

const chunks = [];
for await (const c of process.stdin) chunks.push(c);
const buf = Buffer.concat(chunks);
const updates = [];
for (let at = 0; at + 4 <= buf.length; ) {
  const n = buf.readUInt32BE(at);
  if (at + 4 + n > buf.length) {
    process.stderr.write("a framed update is cut short\n");
    process.exit(2);
  }
  updates.push(new Uint8Array(buf.subarray(at + 4, at + 4 + n)));
  at += 4 + n;
}
if (!updates.length) {
  process.stderr.write("no updates\n");
  process.exit(2);
}
process.stdout.write(Y.mergeUpdates(updates));
