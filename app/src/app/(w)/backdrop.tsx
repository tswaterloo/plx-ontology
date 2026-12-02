"use client";

// Clean neutral backdrop surface (no full-screen aqua/cyan wallpaper gradient).
export function Backdrop() {
  return <div aria-hidden="true" className="w-backdrop" />;
}
