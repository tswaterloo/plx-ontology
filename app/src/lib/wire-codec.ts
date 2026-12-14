/** Transparent lossless decoder for `X-PLX-Wire: 1` shape-table + string-interning payloads (`operator_api/wire_codec.py`):
 *  `{"$w": 1, "$k": [["k0", "k1", ...], ...], "$s"?: ["str0", ...], "$d": <encoded>}`
 *  - `["~", sid, v0, v1, ...]` -> object with keys `$k[sid]`
 *  - `["~r", sid, [v0, ...], ...]` -> array of homogeneous objects with shape `$k[sid]`
 *  - `["~s", strId]` -> interned string `$s[strId]`
 *  - `["~~", e0, ...]` -> escaped literal array whose first element is `"~"`, `"~r"`, `"~s"`, or `"~~"` */
export function decodeCompactWire<T = unknown>(raw: unknown): T {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return raw as T;
  const env = raw as Record<string, unknown>;
  if (env.$w !== 1 || !Array.isArray(env.$k) || !("$d" in env)) return raw as T;
  const shapes = env.$k as string[][];
  const strings = Array.isArray(env.$s) ? (env.$s as string[]) : null;
  function put(obj: Record<string, unknown>, key: string, value: unknown) {
    // Like JSON.parse, keep every source field as an own data property.
    if (key === "__proto__") {
      Object.defineProperty(obj, key, { value, enumerable: true, writable: true, configurable: true });
    } else {
      obj[key] = value;
    }
  }
  const walk = (node: unknown): unknown => {
    if (node === null || typeof node !== "object") return node;
    if (Array.isArray(node)) {
      const len = node.length;
      if (len >= 1) {
        const tag = node[0];
        if (tag === "~" && len >= 2 && typeof node[1] === "number") {
          const keys = shapes[node[1]];
          if (keys) {
            const obj: Record<string, unknown> = {};
            const n = Math.min(keys.length, len - 2);
            for (let i = 0; i < n; i++) put(obj, keys[i], walk(node[i + 2]));
            return obj;
          }
        } else if (tag === "~r" && len >= 2 && typeof node[1] === "number") {
          const keys = shapes[node[1]];
          if (keys) {
            const out = new Array(len - 2);
            const kLen = keys.length;
            for (let r = 2; r < len; r++) {
              const row = node[r] as unknown[];
              const obj: Record<string, unknown> = {};
              const n = Math.min(kLen, row.length);
              for (let c = 0; c < n; c++) put(obj, keys[c], walk(row[c]));
              out[r - 2] = obj;
            }
            return out;
          }
        } else if (tag === "~s" && len === 2 && typeof node[1] === "number" && strings) {
          const str = strings[node[1]];
          if (typeof str === "string") return str;
        } else if (tag === "~~") {
          const out = new Array(len - 1);
          for (let i = 1; i < len; i++) out[i - 1] = walk(node[i]);
          return out;
        }
      }
      const out = new Array(len);
      for (let i = 0; i < len; i++) out[i] = walk(node[i]);
      return out;
    }
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(node as Record<string, unknown>)) {
      put(out, k, walk(v));
    }
    return out;
  };
  return walk(env.$d) as T;
}
