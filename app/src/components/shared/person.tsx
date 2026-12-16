"use client";
// A person's initials as the app's account button shows them (quiet grey); a live caret's
// colour only when one is given (the people in a document now).
const COLORS = ["#c2410c", "#1d4ed8", "#15803d", "#7e22ce", "#a16207", "#0e7490", "#be123c", "#4d7c0f"];

export function colorOf(name: string): string {
  let h = 0;
  for (const ch of name) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return COLORS[h % COLORS.length];
}

export function initials(name: string): string {
  const parts = name.trim().split(/\s+/).filter(Boolean);
  return ((parts[0]?.[0] ?? "") + (parts.length > 1 ? parts[parts.length - 1][0] : "")).toUpperCase() || "?";
}

export function Avatar({ name, color, size = 28, ring = false }: { name: string; color?: string; size?: number; ring?: boolean }) {
  return (
    <span
      title={name}
      aria-hidden
      className={`inline-flex shrink-0 select-none items-center justify-center rounded-full font-semibold ${color ? "text-white" : "border border-border bg-surface-2 text-muted"} ${ring ? "ring-2 ring-bg" : ""}`}
      style={{ width: size, height: size, fontSize: Math.round(size * 0.38), ...(color ? { background: color } : {}) }}
    >
      {initials(name)}
    </span>
  );
}
