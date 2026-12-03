import { describe, expect, it } from "vitest";
import {
  ALL_MCP_SOURCE_IDS,
  ASK_DEPARTMENTS,
  ASK_MODES,
  DEPARTMENT_SKILLS,
  DISPLAY_FORMATS,
  MCP_SOURCES,
  SLASH_COMMANDS,
  buildAskHref,
  expandCommandPrompt,
  filterSkills,
  filterSlashCommands,
  normalizeAskMode,
  parseSlashInput,
  resolveAskExecution,
} from "./ask-commands";

describe("ask-commands catalog & parser", () => {
  it("exposes the 3 active Ask modes (retiring fast/builder), 14 slash commands, 8 MCP sources, and 6 display formats", () => {
    expect(ASK_MODES.map((m) => m.id)).toEqual(["auto", "deep", "action"]);
    expect(normalizeAskMode("fast")).toBe("auto");
    expect(normalizeAskMode("builder")).toBe("deep");
    expect(normalizeAskMode("deep")).toBe("deep");
    expect(normalizeAskMode("action")).toBe("action");
    expect(SLASH_COMMANDS.find((c) => c.id === "sql")?.mode).toBe("auto");
    expect(SLASH_COMMANDS.find((c) => c.id === "chart")?.mode).toBe("auto");
    expect(DEPARTMENT_SKILLS.find((s) => s.id === "finance-ar-ap-aging")?.mode).toBe("auto");
    expect(DISPLAY_FORMATS.map((f) => f.id)).toEqual([
      "brief",
      "table",
      "chart",
      "cards",
      "timeline",
      "evidence",
    ]);
    expect(MCP_SOURCES.map((s) => s.id)).toEqual([...ALL_MCP_SOURCE_IDS]);
    expect(SLASH_COMMANDS.map((c) => c.command)).toEqual([
      "/brief",
      "/excel",
      "/memo",
      "/compare",
      "/po",
      "/customer",
      "/supplier",
      "/meeting",
      "/chase",
      "/switch",
      "/sql",
      "/chart",
      "/draft",
      "/playbook",
    ]);
    expect(ASK_DEPARTMENTS.map((d) => d.id)).toEqual([
      "all",
      "purchasing",
      "sales",
      "quality",
      "operations",
      "finance",
      "executive",
    ]);
    expect(DEPARTMENT_SKILLS.length).toBeGreaterThanOrEqual(12);
  });

  it("parses leading slash commands, aliases, and trailing arguments", () => {
    const exact = parseSlashInput("/po 90412");
    expect(exact.hasSlash).toBe(true);
    expect(exact.exactCommand?.id).toBe("po");
    expect(exact.args).toBe("90412");
    expect(exact.filterQuery).toBe("");

    const alias = parseSlashInput("/xlsx open POs");
    expect(alias.exactCommand?.id).toBe("excel");
    expect(alias.args).toBe("open POs");

    const partial = parseSlashInput("/com");
    expect(partial.hasSlash).toBe(true);
    expect(partial.exactCommand).toBeNull();
    expect(partial.filterQuery).toBe("com");

    const plain = parseSlashInput("Why is PO 90412 late?");
    expect(plain.hasSlash).toBe(false);
    expect(plain.exactCommand).toBeNull();
  });

  it("filters slash commands and skills with fuzzy matching", () => {
    const excelHits = filterSlashCommands("xl");
    expect(excelHits[0]?.id).toBe("excel");

    const qualitySkills = filterSkills("hold", "quality");
    expect(qualitySkills.some((s) => s.id === "quality-hold-release")).toBe(true);
    expect(qualitySkills.every((s) => s.department === "quality")).toBe(true);
  });

  it("expands command prompts and resolves Ask options + hrefs", () => {
    const excelCmd = SLASH_COMMANDS.find((c) => c.id === "excel")!;
    expect(expandCommandPrompt(excelCmd, "overdue POs")).toContain("overdue POs");

    const resolved = resolveAskExecution("/compare Maple vs Cedar pricing", {
      mode: "auto",
      format: "brief",
      sources: ["erp", "genie_mcp"],
      skillId: null,
    });
    expect(resolved.mode).toBe("deep");
    expect(resolved.deep).toBe(true);
    expect(resolved.format).toBe("table");
    expect(resolved.sources).toEqual(["erp", "genie_mcp"]);
    expect(resolved.cleanPrompt).toContain("Maple vs Cedar pricing");
    expect(resolved.cleanPrompt).toContain("Sources: Business records]");

    expect(
      buildAskHref({
        q: "late orders",
        mode: "deep",
        format: "cards",
        sources: ["erp", "mail"],
        skill: "sales-customer-at-risk",
      }),
    ).toBe("/ask?q=late+orders&mode=deep&format=cards&sources=erp%2Cmail&skill=sales-customer-at-risk");
  });
});

describe("Sources picker choices (walk 12-01: entries that restricted nothing)", () => {
  it("offers one choice per store the search keeps apart, covering every source id once, with no internal names", async () => {
    const { SOURCE_CHOICES } = await import("./ask-commands");
    const ids = SOURCE_CHOICES.flatMap((c) => [...c.ids]);
    expect(new Set(ids).size).toBe(ids.length);
    expect([...ids].sort()).toEqual([...ALL_MCP_SOURCE_IDS].sort());
    const copy = SOURCE_CHOICES.map((c) => `${c.label} ${c.description}`).join(" ");
    expect(copy).not.toMatch(/MCP|Genie|Databricks|transcript|governed/i);
    expect(SLASH_COMMANDS.map((c) => `${c.label} ${c.description}`).join(" ")).not.toMatch(/MCP|Genie|governed/);
  });
});
