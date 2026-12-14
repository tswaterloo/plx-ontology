import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { Inlines, RichText } from "./rich-text";
import { inlines } from "@/lib/markdown";

const show = (s: string) => render(<p data-testid="p"><Inlines xs={inlines(s)} /></p>);

describe("Markdown links in an answer", () => {
  it.each(["graph-mail://r.afjvvp34q6", "sql://35049ab06daf78241fb6", "sharepoint://x/y"])(
    "an unresolved source handle %s shows only the label, never a link that 404s",
    (h) => {
      show(`See [Azelis invoice 375653 (PO 5064)](${h}) now.`);
      expect(screen.queryByRole("link")).toBeNull();
      expect(screen.getByTestId("p").textContent).toBe("See Azelis invoice 375653 (PO 5064) now.");
    },
  );
  it("a target that cannot be resolved shows its label as plain text", () => {
    show("Read [the note](nothing-here) ok");
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.getByTestId("p").textContent).toBe("Read the note ok");
  });
  it("a web link opens in a new tab", () => {
    show("[Site](https://example.com/a)");
    expect(screen.getByRole("link", { name: "Site" }).getAttribute("target")).toBe("_blank");
  });
});

describe("Answer typography", () => {
  it("distinguishes complete bold lead sentences from inline emphasis without rewriting the markdown", () => {
    const { container } = render(<RichText rawText={[
      "**Overview**", "", "- **Stock fell.** Read the order.", "- **Why?** A late delivery.",
      "", "**Some** days", "", "- **Other** items", "- Plain text",
    ].join("\n")} />);
    expect(container.querySelector("[data-standalone-bold]")).toHaveTextContent(/^Overview$/);
    const lists = screen.getAllByRole("list");
    expect(lists[0]).toHaveAttribute("data-sentence-leads");
    expect(lists[0]).toHaveTextContent("Stock fell. Read the order.");
    expect(lists[1]).not.toHaveAttribute("data-sentence-leads");
    expect(container.querySelectorAll("[data-standalone-bold]")).toHaveLength(1);
  });
});
