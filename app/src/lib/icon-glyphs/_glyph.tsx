"use client";

// One Phosphor glyph (bold and regular weights, as compiled into lib/icons.tsx before the split)
// under the Lucide name the code uses: regular when asked for a light weight or a stroke under
// 1.9, else bold. One module per glyph so a page ships only the icons it draws.
import { forwardRef, type ComponentType, type CSSProperties, type SVGProps } from "react";

export type IconWeight = "thin" | "light" | "regular" | "bold" | "fill" | "duotone";
export type IconProps = Omit<SVGProps<SVGSVGElement>, "ref"> & { size?: number | string; strokeWidth?: number | string; absoluteStrokeWidth?: boolean; weight?: IconWeight; style?: CSSProperties };
export type LucideIcon = ComponentType<IconProps>;
export type LucideProps = IconProps;

export type PathSpec = string | readonly string[];

function renderPaths(p: PathSpec) {
  if (typeof p === "string") return <path d={p} />;
  return p.map((d, i) => <path key={i} d={d} />);
}

export function glyph(name: string, bold: PathSpec, regular: PathSpec): LucideIcon {
  const I = forwardRef<SVGSVGElement, IconProps>(function Icon({ size = 24, strokeWidth, absoluteStrokeWidth: _a, weight, ...rest }, ref) {
    const thin = weight === "regular" || weight === "light" || weight === "thin" || (weight == null && strokeWidth != null && Number(strokeWidth) < 1.9);
    return (
      <svg ref={ref} xmlns="http://www.w3.org/2000/svg" width={size} height={size} fill="currentColor" viewBox="0 0 256 256" {...rest}>
        {renderPaths(thin ? regular : bold)}
      </svg>
    );
  });
  I.displayName = name;
  return I as unknown as LucideIcon;
}
