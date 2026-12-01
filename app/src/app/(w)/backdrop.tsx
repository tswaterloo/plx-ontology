"use client";

// The studio shell's wallpaper: a bright, airy field of light in sunlit aqua, seafoam teal and
// glacial cyan-blue, flowing as soft organic waves over pearl. Served as a same-origin raster PNG
// (`/workbench-backdrop.png`) marked with `data-glisse-backdrop=""` so Glisse uploads it cleanly
// via WebGL `texImage2D` once to GPU VRAM and runs Apple's real Snell's-law 7-tap optical
// refraction shader at locked 120Hz across every browser (zero SVG texture-upload black frames).
export function Backdrop() {
  return (
    <div aria-hidden="true" className="w-backdrop">
      {/* eslint-disable-next-line @next/next/no-img-element */}
      <img
        src="/workbench-backdrop.png"
        width={1440}
        height={900}
        alt=""
        aria-hidden="true"
        decoding="async"
        className="h-full w-full object-cover select-none"
      />
    </div>
  );
}
