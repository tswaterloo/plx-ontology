import { render } from "@testing-library/react";
import { expect, it } from "vitest";
import * as icons from "./icons";

// One module per glyph must draw exactly what the single icons module drew: the regular
// weight for a light stroke (under 1.9) or a light weight, the bold weight otherwise.
it("draws the regular weight for light strokes and the bold weight otherwise, for every icon", () => {
  const names = Object.keys(icons).filter((n) => /^[A-Z]/.test(n));
  expect(names.length).toBeGreaterThan(150);
  for (const name of names) {
    const Icon = (icons as Record<string, React.ComponentType<Record<string, unknown>>>)[name];
    const d = (props: Record<string, unknown>) => {
      const { container } = render(<Icon {...props} />);
      return [...container.querySelectorAll("path")].map((p) => p.getAttribute("d")).join("|");
    };
    const bold = d({});
    expect(bold, name).not.toBe("");
    expect(d({ strokeWidth: 2 }), name).toBe(bold);
    expect(d({ strokeWidth: 1.8 }), name).toBe(d({ weight: "regular" }));
    expect(d({ strokeWidth: 1.8 }), name).not.toBe(bold);
  }
});
