import { plural, typeLabel } from "@/lib/format";
import type { Suggestion } from "@/lib/types";

const SYSTEMS = ["BC", "Portal", "Sage", "FileMaker"];

/** "Purchase order · V06110 · BC" -> facts ("V06110") and systems (["BC"]); the type word goes. */
export function splitSublabel(sub: string | null | undefined, type: string): { facts: string; systems: string[] } {
  const parts = (sub ?? "").split(" · ").map((p) => p.trim()).filter(Boolean);
  const kind = typeLabel(type).toLowerCase();
  const systems: string[] = [];
  const facts: string[] = [];
  for (const p of parts) {
    const sys = p.split(/\s+and\s+/).filter((x) => SYSTEMS.includes(x));
    if (sys.length && sys.length === p.split(/\s+and\s+/).length) systems.push(...sys);
    else if (p.toLowerCase() !== kind && p.toLowerCase() !== type.toLowerCase()) facts.push(p);
  }
  return { facts: facts.join(" · "), systems };
}

export type Arranged = Suggestion & { systems: string[]; facts: string; shared?: number };

/**
 * The list as a reader wants it: one row per entity (same name and type family; the BC
 * record is the target, the other systems become dots; rows merge only on the server's `same_as`), and, when the typed words name a
 * kind ("po 1060"), records of that kind first. Order is otherwise the server's. Records
 * of one name the server kept apart (each with its own code) stay apart, side by side,
 * the first of them carrying how many share the name (`shared`).
 */
export function arrange(list: Suggestion[], query: string): Arranged[] {
  const family = (t: string) => t.replace(/[_\s-]/g, "").toLowerCase().replace(/^vendor$/, "supplier").replace(/^product$/, "item");
  const name = (s: Suggestion) => `${family(s.type)}|${s.label.trim().toLowerCase()}`;
  const rowsOf = new Map<string, Arranged[]>();
  for (const s of list) {
    const { facts, systems } = splitSublabel(s.sublabel, s.type);
    const same = rowsOf.get(name(s)) ?? [];
    rowsOf.set(name(s), same);
    const i = same.findIndex((r) => r.object_id === s.object_id || (r.same_as ?? []).includes(s.object_id) || (s.same_as ?? []).includes(r.object_id));
    if (i < 0) {
      same.push({ ...s, systems, facts });
      continue;
    }
    const have = same[i];
    const merged = [...new Set([...have.systems, ...systems])];
    if (systems.includes("BC") && !have.systems.includes("BC")) same[i] = { ...s, systems: merged, facts: facts || have.facts };
    else have.systems = merged;
  }
  const rows = [...rowsOf.values()].flatMap((same) => (same.length > 1 ? [{ ...same[0], shared: same.length }, ...same.slice(1)] : same));
  const q = query.toLowerCase();
  const wants = /\bpo\b|purchase/.test(q) ? "purchaseorder" : /\bso\b|sales order/.test(q) ? "salesorder" : /\bao\b|assembly/.test(q) ? "assemblyorder" : null;
  if (!wants) return rows;
  return [...rows.filter((r) => family(r.type) === wants), ...rows.filter((r) => family(r.type) !== wants)];
}

/** "2 customers share this name" (the type's plural, lower case). */
export function sharedName(n: number, type: string): string {
  const by = /order$/i.test(typeLabel(type)) ? "number" : "name";
  return `${n} ${plural(n, typeLabel(type).toLowerCase()).replace(/^\d+\s+/, "")} share this ${by}`;
}
