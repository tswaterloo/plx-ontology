import { describe, expect, it } from "vitest";
import { decodeCompactWire } from "./wire-codec";

describe("wire data fidelity", () => {
  it("preserves arbitrary field names on objects, shaped rows and repeated rows", () => {
    const row = JSON.parse('{"__proto__":{"source":"raw"},"constructor":null}');
    const decoded = decodeCompactWire<object[]>({
      $w: 1,
      $k: [Object.keys(row)],
      $d: [row, ["~", 0, ...Object.values(row)], ["~r", 0, Object.values(row), Object.values(row)]],
    });
    for (const item of decoded.flat()) {
      expect(Object.getPrototypeOf(item)).toBe(Object.prototype);
      expect(Object.hasOwn(item, "__proto__")).toBe(true);
      expect(JSON.stringify(item)).toEqual(JSON.stringify(row));
    }
  });
});
