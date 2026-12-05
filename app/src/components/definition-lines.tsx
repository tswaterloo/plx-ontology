"use client";

import { useState } from "react";
import { formatDate } from "@/lib/format";
import type { MeasureDefinition } from "@/lib/types";

type Definition = MeasureDefinition;

/** What a person reads of a definition: the catalogue's plain wording, else the definition itself. */
export function plainDefinition(d: Definition): string {
  return (d.plain || d.definition || "").trim();
}

function owned(owner: string | null | undefined): string {
  const o = (owner ?? "").trim();
  if (!o) return "the agreed";
  return o.endsWith("s") ? `${o}' agreed` : `${o}'s agreed`;
}

/** The one quiet line under an answer naming the agreed definitions its figures rest on:
 * "Uses Finance's agreed definition of Revenue invoiced." One definition names its owner;
 * several name the measures. The definitions themselves (plain words, owner, the day they
 * were set) open on a click; never a column name, parameter or version hash. */
export function measureLine(defs: readonly Definition[]): string {
  if (defs.length === 0) return "";
  if (defs.length === 1) return `Uses ${owned(defs[0].owner)} definition of ${defs[0].name}`;
  const names = defs.map((d) => d.name);
  // up to three are named; more are counted (each is named when they open)
  if (names.length > 3) return `Uses ${names.length} agreed definitions`;
  return `Uses the agreed definitions of ${names.slice(0, -1).join("; ")} and ${names[names.length - 1]}`;
}

export function DefinitionLines({ definitions, testId }: { definitions: readonly Definition[]; testId: string }) {
  const [open, setOpen] = useState(false);
  const valid = definitions.filter((d): d is Definition => Boolean(d && typeof d === "object" && d.name));
  if (valid.length === 0) return null;
  return (
    <div className="pt-1 text-[12.5px] leading-5 text-muted" data-testid={testId}>
      <p className="flex min-w-0 items-center gap-2">
        <span className="min-w-0 truncate" title={measureLine(valid)}>{measureLine(valid)}</span>
        <button
          type="button"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          data-testid="measure-definitions-toggle"
          className="shrink-0 cursor-pointer text-[12px] font-medium text-muted underline decoration-border underline-offset-2 hover:text-fg"
        >
          {open ? "Hide" : valid.length === 1 ? "What it counts" : "What they count"}
        </button>
      </p>
      {open && (
        <dl className="mt-1.5 space-y-2 border-l border-border pl-3" data-testid="measure-definitions">
          {valid.map((d, idx) => (
            <div key={d.id || d.name || idx}>
              <dt className="text-fg">
                <span className="font-medium">{d.name}</span>
                <span className="text-muted">
                  {d.owner ? ` · ${d.owner}` : ""}
                  {d.defined_on ? ` · agreed ${formatDate(d.defined_on)}` : ""}
                </span>
              </dt>
              <dd className="text-fg/85">{plainDefinition(d)}</dd>
            </div>
          ))}
        </dl>
      )}
    </div>
  );
}
