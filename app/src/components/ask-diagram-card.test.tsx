import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { parseMarkdown, splitTables } from "@/lib/markdown";
import { AskDiagramCard } from "./ask-diagram-card";
import { AnswerText } from "./simple-answer";

const ORG_SVG = `<svg viewBox="0 0 960 540" xmlns="http://www.w3.org/2000/svg">
  <title>Operations Org Map</title>
  <rect x="340" y="20" width="280" height="60" rx="8" fill="#f1f5f9" stroke="#334155" stroke-width="1.5" />
  <text x="480" y="55" text-anchor="middle" font-size="14" fill="#0f172a">Operations Leadership</text>
  <script>window.__xss = true;</script>
</svg>`;

describe("fenced code blocks & diagrams in markdown", () => {
  it("keeps pipe-bordered ASCII diagrams inside fenced code blocks intact instead of splitting as tables", () => {
    const md = [
      "Here is the layout:",
      "",
      "```",
      "+---------------+     +---------------+",
      "|   Receiving   | --> |   Warehouse   |",
      "|---------------|     |---------------|",
      "|  Dock A / B   |     |   Bay 1 - 4   |",
      "+---------------+     +---------------+",
      "```",
      "",
      "| Dept | Headcount |",
      "| --- | --- |",
      "| Ops | 12 |",
    ].join("\n");

    const segments = splitTables(md);
    expect(segments.map((s) => s.kind)).toEqual(["text", "table"]);
    if (segments[0].kind === "text") {
      const blocks = parseMarkdown(segments[0].text);
      expect(blocks.map((b) => b.kind)).toEqual(["p", "code"]);
      if (blocks[1].kind === "code") {
        expect(blocks[1].closed).toBe(true);
        expect(blocks[1].code).toContain("|   Receiving   | --> |   Warehouse   |");
      }
    }
  });

  it("parses unclosed trailing fences while streaming as closed: false", () => {
    const partial = "Drawing map:\n\n```svg\n<svg viewBox=\"0 0 400 200\">\n  <rect x=\"10\"";
    const blocks = parseMarkdown(partial);
    expect(blocks).toHaveLength(2);
    expect(blocks[1]).toMatchObject({ kind: "code", lang: "svg", closed: false });
  });
});

describe("AskDiagramCard", () => {
  it("renders sanitized SVG, toggles source, and opens/closes fullscreen modal", async () => {
    render(<AskDiagramCard lang="svg" source={ORG_SVG} />);

    const card = screen.getByTestId("ask-diagram-card");
    expect(card).toBeInTheDocument();
    expect(card.querySelector("figcaption")).toHaveTextContent("Operations Org Map");
    const canvas = screen.getByTestId("diagram-svg-canvas");
    expect(canvas.innerHTML).toContain("<svg");
    expect(canvas.innerHTML).toContain("Operations Leadership");
    expect(canvas.innerHTML).not.toContain("<script");

    // Toggle source view
    await userEvent.click(screen.getByTestId("diagram-toggle-source"));
    expect(screen.getByTestId("diagram-source-view")).toHaveTextContent("<svg viewBox=");
    await userEvent.click(screen.getByTestId("diagram-toggle-source"));
    expect(screen.getByTestId("diagram-svg-canvas")).toBeInTheDocument();

    // Expand modal and close with button
    await userEvent.click(screen.getByTestId("diagram-expand"));
    expect(screen.getByTestId("diagram-fullscreen-modal")).toBeInTheDocument();
    await userEvent.click(screen.getByTestId("diagram-modal-close"));
    expect(screen.queryByTestId("diagram-fullscreen-modal")).not.toBeInTheDocument();
  });

  it("renders clean fallback cards for mermaid and invalid SVG", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });

    const { rerender } = render(<AskDiagramCard lang="mermaid" source={"graph TD\n  A[Sales] --> B[Fulfillment]"} />);
    expect(screen.getByTestId("diagram-fallback-code")).toHaveTextContent("Mermaid diagram");
    await userEvent.click(screen.getByTestId("diagram-copy-source"));
    expect(writeText).toHaveBeenCalledWith("graph TD\n  A[Sales] --> B[Fulfillment]");

    rerender(<AskDiagramCard lang="svg" source="<svg><script>alert(1)</script></svg>" />);
    expect(screen.getByTestId("diagram-fallback-code")).toHaveTextContent("SVG source");
    // Fallback download for unsanitized/rejected SVG must use .txt, never .svg
    const origCreate = URL.createObjectURL;
    const origRevoke = URL.revokeObjectURL;
    URL.createObjectURL = vi.fn(() => "blob:mock-fallback");
    URL.revokeObjectURL = vi.fn();
    const clicks: string[] = [];
    const origCreateEl = document.createElement.bind(document);
    const createSpy = vi.spyOn(document, "createElement").mockImplementation(((tag: string) => {
      const el = origCreateEl(tag);
      if (tag === "a") {
        vi.spyOn(el as HTMLAnchorElement, "click").mockImplementation(() => {
          clicks.push((el as HTMLAnchorElement).download);
        });
      }
      return el;
    }) as typeof document.createElement);
    try {
      await userEvent.click(screen.getByTestId("diagram-download-source"));
      expect(clicks).toEqual(["svg-source.txt"]);
    } finally {
      createSpy.mockRestore();
      URL.createObjectURL = origCreate;
      URL.revokeObjectURL = origRevoke;
    }
  });
});

describe("AnswerText fenced code & diagram rendering", () => {
  it("renders ASCII code blocks in monospace <pre><code> and streaming svg as a skeleton", () => {
    const asciiAnswer = [
      "Structure overview:",
      "",
      "```text",
      "+--------+   +--------+",
      "| Sales  |-->| Ops    |",
      "+--------+   +--------+",
      "```",
    ].join("\n");

    const { rerender } = render(<AnswerText text={asciiAnswer} />);
    const codeBlock = screen.getByTestId("ask-code-block");
    expect(codeBlock.querySelector("pre code")?.textContent).toContain("| Sales  |-->| Ops    |");
    expect(screen.queryByText(/```/)).not.toBeInTheDocument();

    // Unclosed streaming SVG shows skeleton rather than raw XML
    rerender(<AnswerText text={"Org map:\n\n```svg\n<svg viewBox=\"0 0 800 400\"><rect x=\"10\""} />);
    expect(screen.getByTestId("diagram-streaming")).toHaveTextContent("Drawing diagram...");
    expect(screen.queryByText(/viewBox/)).not.toBeInTheDocument();
  });

  it("lazy-renders a completed fenced svg block as an interactive diagram card", async () => {
    const text = `Org structure:\n\n\`\`\`svg\n${ORG_SVG}\n\`\`\``;
    render(<AnswerText text={text} />);
    await waitFor(() => {
      expect(screen.getByTestId("ask-diagram-card")).toBeInTheDocument();
    });
    expect(screen.getByTestId("diagram-svg-canvas").innerHTML).not.toContain("<script");
  });
});
