"use client";

// Pinned pages: the places a person keeps on My work and in the sidebar. They live in the
// saved list (one per signed-in person in this browser, deleted on sign-out) as kind
// "page". Until the person pins or unpins anything, their role's defaults show; the first
// change writes those defaults down as real pins, so unpinning a default sticks.

import { PINS_MAX, setSavedNotice, useSaved, writePages, type SavedItem } from "./saved";

export interface PinnedPage {
  href: string;
  label: string;
}

/** Written once the person has changed their pins: from then on only their own list shows. */
const SET = "p:#set";

/** Who the defaults are for: the owner, and the reader's work roles (team snapshot keys). */
export interface PinReader {
  owner?: boolean;
  roles?: string[] | null;
}

/**
 * Per-role default pins. Left empty so the Pinned section only holds destinations
 * the reader explicitly chooses to pin, avoiding unsolicited mid-page jumps.
 */
export const ROLE_PINS: Record<string, PinnedPage[]> = {
  owner: [],
  purchasing: [],
  customer_service: [],
  quality: [],
  production_planning: [],
  receivables: [],
  payables: [],
  finance: [],
  rnd: [],
};
const FALLBACK: PinnedPage[] = [];

/** The defaults for this reader, owner first, then each role in order, no href twice. */
export function defaultPins(reader: PinReader | null | undefined): PinnedPage[] {
  const keys = [...(reader?.owner ? ["owner"] : []), ...(reader?.roles ?? []).filter((r) => r in ROLE_PINS)];
  const out: PinnedPage[] = [];
  for (const k of keys) for (const p of ROLE_PINS[k]) if (!out.some((o) => o.href === p.href)) out.push(p);
  return out.length ? out : FALLBACK;
}

/** Pages taken out of the app (R&D projects, Quality): an old pin to one is not shown. */
const GONE = /^\/(qc|rd-projects)(?:[/?#]|$)/;

const PINS_MAX_HREF = 1024;

/** A page href that may be pinned: this app's own path, never another origin or unsafe scheme. */
export function pinnable(href: string): boolean {
  if (!href || href.length > PINS_MAX_HREF) return false;
  if (/[\u0000-\u001F\u007F]/.test(href)) return false;
  if (/^\/?javascript:/i.test(href)) return false;
  return !GONE.test(href) && href.startsWith("/") && !href.startsWith("//") && !href.includes("\\");
}

function pagesOf(items: SavedItem[]): SavedItem[] {
  return items.filter((s) => s.kind === "page");
}

/** The person's pinned pages (their own list once they changed it, else their role's defaults). */
export function pinsFrom(items: SavedItem[], reader: PinReader | null | undefined): { pins: PinnedPage[]; defaults: boolean } {
  const pages = pagesOf(items);
  if (!pages.some((p) => p.key === SET)) return { pins: defaultPins(reader), defaults: true };
  return { pins: pages.filter((p) => p.key !== SET && pinnable(p.href)).map((p) => ({ href: p.href, label: p.label })), defaults: false };
}

export function usePins(reader: PinReader | null | undefined) {
  return pinsFrom(useSaved(), reader);
}

/** Pin or unpin a page. Returns whether it is now pinned; false (and no change) when nobody is signed in. */
export function togglePin(page: PinnedPage, items: SavedItem[], reader: PinReader | null | undefined): boolean {
  if (!pinnable(page.href)) return false;
  const { pins } = pinsFrom(items, reader);
  const on = !pins.some((p) => p.href === page.href);
  if (on && pins.length >= PINS_MAX) {
    setSavedNotice(`You have ${PINS_MAX} pinned pages, the most kept. Unpin one to pin another.`);
    return false;
  }
  setSavedNotice(null);
  const next = on ? [...pins, { href: page.href, label: page.label.trim().slice(0, 80) || "Page" }] : pins.filter((p) => p.href !== page.href);
  const at = new Date().toISOString();
  const wrote = writePages([
    { key: SET, kind: "page", label: "", href: "/", at },
    ...next.slice(0, PINS_MAX).map((p) => ({ key: `p:${p.href}`, kind: "page" as const, label: p.label, href: p.href, at })),
  ]);
  return wrote && on;
}

/** Remove one pinned page by href. No-op when nobody is signed in. */
export function unpinPage(href: string, items: SavedItem[], reader: PinReader | null | undefined): boolean {
  const { pins } = pinsFrom(items, reader);
  if (!pins.some((p) => p.href === href)) return false;
  setSavedNotice(null);
  const next = pins.filter((p) => p.href !== href);
  const at = new Date().toISOString();
  return writePages([
    { key: SET, kind: "page", label: "", href: "/", at },
    ...next.slice(0, PINS_MAX).map((p) => ({ key: `p:${p.href}`, kind: "page" as const, label: p.label, href: p.href, at })),
  ]);
}
