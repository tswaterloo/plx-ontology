"use client";

import { useCallback, useEffect, useState } from "react";
import { savedUser } from "./saved";
import { viewingAs } from "./view-as";

export type SidebarPinKind = "insight" | "ask" | "workflow" | "view";

export interface SidebarPin {
  id: string;
  label: string;
  href: string;
  kind: SidebarPinKind;
  pinnedAt: string;
}

export type SidebarPinInput = Omit<SidebarPin, "pinnedAt"> & { pinnedAt?: string };

export const SIDEBAR_PINS_MAX = 10;
export const SIDEBAR_PINS_EVENT = "workbench:sidebar-pins";

const STORAGE_PREFIX = "workbench.sidebar-pins.v1:";
const MAX_HREF_LEN = 1024;
const MAX_LABEL_LEN = 80;
const VALID_KINDS = new Set<SidebarPinKind>(["insight", "ask", "workflow", "view"]);

function resolveScope(readerKey?: string | null): string {
  const va = viewingAs();
  if (va?.key) return `view-as:${va.key}`;
  const explicit = readerKey?.trim();
  if (explicit) return explicit;
  const current = savedUser()?.trim();
  return current || "default";
}

function storageKey(readerKey?: string | null): string {
  return `${STORAGE_PREFIX}${resolveScope(readerKey)}`;
}

export function isValidSidebarPinHref(href: string): boolean {
  if (!href || href.length > MAX_HREF_LEN) return false;
  if (/[\u0000-\u001F\u007F]/.test(href)) return false;
  if (/^\/?javascript:/i.test(href)) return false;
  return href.startsWith("/") && !href.startsWith("//") && !href.includes("\\");
}

function sanitizePin(raw: unknown): SidebarPin | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Record<string, unknown>;
  const id = typeof r.id === "string" ? r.id.trim() : "";
  const href = typeof r.href === "string" ? r.href.trim() : "";
  const label = typeof r.label === "string" ? r.label.trim().slice(0, MAX_LABEL_LEN) : "";
  const kind = typeof r.kind === "string" && VALID_KINDS.has(r.kind as SidebarPinKind)
    ? (r.kind as SidebarPinKind)
    : "view";
  const pinnedAt = typeof r.pinnedAt === "string" && r.pinnedAt ? r.pinnedAt : new Date().toISOString();
  if (!id || !isValidSidebarPinHref(href)) return null;
  return {
    id,
    label: label || "Pinned view",
    href,
    kind,
    pinnedAt,
  };
}

function dedupeAndCap(items: SidebarPin[]): SidebarPin[] {
  const seenIds = new Set<string>();
  const seenHrefs = new Set<string>();
  const out: SidebarPin[] = [];
  for (const item of items) {
    if (seenIds.has(item.id) || seenHrefs.has(item.href)) continue;
    seenIds.add(item.id);
    seenHrefs.add(item.href);
    out.push(item);
    if (out.length >= SIDEBAR_PINS_MAX) break;
  }
  return out;
}

function emitChange(scope: string): void {
  if (typeof window === "undefined") return;
  window.dispatchEvent(new CustomEvent(SIDEBAR_PINS_EVENT, { detail: { scope } }));
}

export function readSidebarPins(readerKey?: string | null): SidebarPin[] {
  if (typeof window === "undefined") return [];
  try {
    const raw = window.localStorage.getItem(storageKey(readerKey));
    if (!raw) return [];
    const parsed = JSON.parse(raw) as unknown;
    if (!Array.isArray(parsed)) return [];
    const clean = parsed.map(sanitizePin).filter((x): x is SidebarPin => x !== null);
    return dedupeAndCap(clean);
  } catch {
    return [];
  }
}

function writeSidebarPins(items: SidebarPin[], readerKey?: string | null): SidebarPin[] {
  const scope = resolveScope(readerKey);
  const clean = dedupeAndCap(items);
  if (typeof window !== "undefined") {
    try {
      window.localStorage.setItem(`${STORAGE_PREFIX}${scope}`, JSON.stringify(clean));
    } catch {
      /* storage blocked or full */
    }
    emitChange(scope);
  }
  return clean;
}

export function isPinnedToSidebar(idOrHref: string, pins: readonly SidebarPin[]): boolean {
  if (!idOrHref) return false;
  return pins.some((p) => p.id === idOrHref || p.href === idOrHref);
}

export function pinToSidebar(
  input: SidebarPinInput,
  readerKey?: string | null,
): { pinned: boolean; limitReached?: boolean; items: SidebarPin[] } {
  const existing = readSidebarPins(readerKey);
  const candidate = sanitizePin({
    ...input,
    pinnedAt: input.pinnedAt ?? new Date().toISOString(),
  });
  if (!candidate) return { pinned: false, items: existing };

  const alreadyIdx = existing.findIndex((p) => p.id === candidate.id || p.href === candidate.href);
  if (alreadyIdx >= 0) {
    const updated = existing.map((p, i) =>
      i === alreadyIdx ? { ...p, label: candidate.label, href: candidate.href, kind: candidate.kind } : p,
    );
    return { pinned: true, items: writeSidebarPins(updated, readerKey) };
  }

  if (existing.length >= SIDEBAR_PINS_MAX) {
    return { pinned: false, limitReached: true, items: existing };
  }

  const next = writeSidebarPins([...existing, candidate], readerKey);
  return { pinned: true, items: next };
}

export function unpinFromSidebar(idOrHref: string, readerKey?: string | null): SidebarPin[] {
  const existing = readSidebarPins(readerKey);
  if (!idOrHref) return existing;
  const next = existing.filter((p) => p.id !== idOrHref && p.href !== idOrHref);
  if (next.length === existing.length) return existing;
  return writeSidebarPins(next, readerKey);
}

export function toggleSidebarPin(
  input: SidebarPinInput,
  readerKey?: string | null,
): { pinned: boolean; limitReached?: boolean; items: SidebarPin[] } {
  const existing = readSidebarPins(readerKey);
  const match = existing.find((p) => p.id === input.id || p.href === input.href);
  if (match) {
    const items = unpinFromSidebar(match.id, readerKey);
    return { pinned: false, items };
  }
  return pinToSidebar(input, readerKey);
}

export function clearSidebarPins(readerKey?: string | null): void {
  const scope = resolveScope(readerKey);
  if (typeof window !== "undefined") {
    try {
      window.localStorage.removeItem(`${STORAGE_PREFIX}${scope}`);
    } catch {
      /* ignore */
    }
    emitChange(scope);
  }
}

export function useSidebarPins(readerKey?: string | null) {
  const scope = resolveScope(readerKey);
  const [pins, setPins] = useState<SidebarPin[]>(() => readSidebarPins(scope));

  useEffect(() => {
    setPins(readSidebarPins(scope));
    const onCustom = (e: Event) => {
      const detail = (e as CustomEvent<{ scope?: string }>).detail;
      if (!detail?.scope || detail.scope === scope) {
        setPins(readSidebarPins(scope));
      }
    };
    const onStorage = (e: StorageEvent) => {
      if (e.key === null || e.key === `${STORAGE_PREFIX}${scope}`) {
        setPins(readSidebarPins(scope));
      }
    };
    window.addEventListener(SIDEBAR_PINS_EVENT, onCustom);
    window.addEventListener("storage", onStorage);
    return () => {
      window.removeEventListener(SIDEBAR_PINS_EVENT, onCustom);
      window.removeEventListener("storage", onStorage);
    };
  }, [scope]);

  const isPinned = useCallback((idOrHref: string) => isPinnedToSidebar(idOrHref, pins), [pins]);
  const pin = useCallback((input: SidebarPinInput) => pinToSidebar(input, scope), [scope]);
  const unpin = useCallback((idOrHref: string) => unpinFromSidebar(idOrHref, scope), [scope]);
  const toggle = useCallback((input: SidebarPinInput) => toggleSidebarPin(input, scope), [scope]);
  const clear = useCallback(() => clearSidebarPins(scope), [scope]);

  return { pins, isPinned, pin, unpin, toggle, clear };
}
