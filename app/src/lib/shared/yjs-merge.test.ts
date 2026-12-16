// @vitest-environment node
import { spawnSync } from "node:child_process";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import * as Y from "yjs";

// vitest runs in the app directory
const APP = process.cwd();
const SCRIPT = join(APP, "scripts", "yjs-merge.mjs");

describe("the server's merge of stored updates (scripts/yjs-merge.mjs)", () => {
  it("is one update that rebuilds the same document, deletions included", () => {
    const doc = new Y.Doc();
    const updates: Uint8Array[] = [];
    doc.on("update", (u: Uint8Array) => updates.push(u));
    const t = doc.getText("t");
    t.insert(0, "hello world");
    t.delete(0, 6);
    doc.getXmlFragment("default").insert(0, [new Y.XmlElement("plxFigure")]);
    const framed = Buffer.concat(
      updates.flatMap((u) => {
        const len = Buffer.alloc(4);
        len.writeUInt32BE(u.length);
        return [len, Buffer.from(u)];
      }),
    );
    const run = spawnSync("node", [SCRIPT], { input: framed, cwd: APP });
    expect(run.status).toBe(0);
    const rebuilt = new Y.Doc();
    Y.applyUpdate(rebuilt, new Uint8Array(run.stdout));
    expect(rebuilt.getText("t").toString()).toBe("world");
    expect(rebuilt.getXmlFragment("default").toArray().map((n) => (n as Y.XmlElement).nodeName)).toEqual(["plxFigure"]);
    expect(Y.equalSnapshots(Y.snapshot(rebuilt), Y.snapshot(doc))).toBe(true);
  });

  it("refuses a cut-short input instead of merging part of it", () => {
    const run = spawnSync("node", [SCRIPT], { input: Buffer.from([0, 0, 0, 9, 1, 2]), cwd: APP });
    expect(run.status).toBe(2);
  });
});
