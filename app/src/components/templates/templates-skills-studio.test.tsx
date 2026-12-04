import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/errors";
import type { LearnedTemplates, Template, TemplateList } from "@/lib/types";
import { setViewingAs } from "@/lib/view-as";
import { BrandKitPanel } from "./brand-kit-panel";
import type { BrandKit, RepoTemplateListResponse } from "./studio-types";
import {
  composeTemplateStyleNotes,
  isSafeLogoDataUrl,
  parseTemplateStyleMeta,
  validateAndReadLogoFile,
  validateSvgMarkup,
} from "./studio-types";
import { TemplateEditorModal } from "./template-editor-modal";
import { TemplatesSkillsStudio } from "./templates-skills-studio";

const routerPush = vi.fn();

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush, replace: vi.fn() }),
}));

const coreApi = vi.hoisted(() => ({
  getTemplates: vi.fn(),
  getLearnedTemplates: vi.fn(),
  saveTemplate: vi.fn(),
  deleteTemplate: vi.fn(),
  fillTemplate: vi.fn(),
}));

vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  getTemplates: coreApi.getTemplates,
  getLearnedTemplates: coreApi.getLearnedTemplates,
  saveTemplate: coreApi.saveTemplate,
  deleteTemplate: coreApi.deleteTemplate,
  fillTemplate: coreApi.fillTemplate,
}));

const studioApi = vi.hoisted(() => ({
  getRepoTemplates: vi.fn(),
  extractTemplateFile: vi.fn(),
  getBrandKit: vi.fn(),
  saveBrandKit: vi.fn(),
  deleteBrandLogo: vi.fn(),
}));

vi.mock("./studio-api", () => studioApi);

const MOCK_SAVED: TemplateList = {
  available: true,
  kinds: [
    { doc_type: "order_confirmation", label: "Order confirmation" },
    { doc_type: "supplier_email", label: "Supplier email" },
    { doc_type: "other", label: "Other" },
  ],
  fields: [
    { name: "customer_name", type: "text", label: "customer name" },
    { name: "sales_order_number", type: "text", label: "sales order number" },
    { name: "po_number", type: "text", label: "po number" },
  ],
  share_roles: ["purchasing", "operations"],
  templates: [
    {
      id: 11,
      name: "Standard Order Confirmation",
      doc_type: "order_confirmation",
      body: "Hello {{customer_name}}, order {{sales_order_number}} is confirmed.",
      placeholders: [
        { name: "customer_name", type: "text", label: "customer name" },
        { name: "sales_order_number", type: "text", label: "sales order number" },
      ],
      style_notes: "[Format: docx] · Crisp customer tone",
      shared_with: ["role:operations"],
      mine: true,
      uses: 4,
      created_at: "2026-11-20T10:00:00Z",
      updated_at: "2026-11-28T15:00:00Z",
      last_used_at: "2026-11-28T15:00:00Z",
      source_ref: null,
    },
    {
      id: 12,
      name: "Weekly Supplier Triage Playbook",
      doc_type: "other",
      body: "Summarize overdue purchase orders for {{customer_name}} with ETA risks.",
      placeholders: [{ name: "customer_name", type: "text", label: "customer name" }],
      style_notes: "[Skill Playbook] · [Format: md] · Group by delay bucket",
      shared_with: [],
      mine: true,
      uses: 2,
      created_at: "2026-11-22T10:00:00Z",
      updated_at: "2026-11-29T12:00:00Z",
      last_used_at: null,
      source_ref: null,
    },
  ],
};

const MOCK_REPO: RepoTemplateListResponse = {
  templates: [
    {
      repo_id: "repo:gallon_quote_tiers",
      template_id: "gallon_quote_tiers",
      title: "Gallon & Bulk Tier Pricing Quote",
      description: "Multi-tab commercial quote workbook with live dual-currency USD/CAD formulas.",
      doc_type: "quote",
      output_format: "xlsx",
      version: "1.0.0",
      tags: ["quote", "pricing", "xlsx"],
      required_fields: ["quote_number", "customer_name", "fx_rate"],
      placeholders: [],
      tabs: [
        { name: "Summary", purpose: "Header metadata and FX rate reference" },
        { name: "Tier Pricing", purpose: "Volume breaks in USD and CAD" },
      ],
      standard_terms: ["Quote valid 30 calendar days."],
      currency_policy: {
        primary_quote_currency: "USD",
        secondary_currency: "CAD",
        default_functional_currency: "CAD",
      },
      body_preview: "",
      ask_prompt: "Use the Gallon & Bulk Tier Pricing Quote template (repo:gallon_quote_tiers) for ",
      source: "repo",
    },
  ],
};

const MOCK_LEARNED: LearnedTemplates = {
  status: "read",
  learned_at: "2026-12-01T04:00:00Z",
  templates: [
    {
      kind: "spec_sheet",
      label: "Spec sheet",
      documents: 6,
      last_sent: "2026-11-27",
      ask: "make a spec sheet in my usual template for ",
    },
  ],
};

const MOCK_BRAND_KIT: BrandKit = {
  company_name: "Northstar Manufacturing",
  header_text: "Commercial Operations · ISO Quality",
  footer_text: "Confidential — Valid 30 days",
  accent_color: "#0f172a",
  logo_data_url: null,
  logo_filename: null,
  logo_mime: null,
  logo_size_bytes: 0,
  updated_at: "2026-12-01T10:00:00Z",
  updated_by: "ops@example.com",
  can_edit: true,
};

describe("TemplatesSkillsStudio", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    coreApi.getTemplates.mockResolvedValue(MOCK_SAVED);
    coreApi.getLearnedTemplates.mockResolvedValue(MOCK_LEARNED);
    studioApi.getRepoTemplates.mockResolvedValue(MOCK_REPO);
  });

  it("renders structured, learned, personal templates, and custom skills and supports category, format, and search filtering", async () => {
    render(<TemplatesSkillsStudio />);

    await waitFor(() => {
      expect(screen.getAllByTestId("template-gallery-row")).toHaveLength(4);
    });

    // Category filter: My templates matches its badge count (excludes custom skills)
    expect(screen.getByTestId("templates-cat-mine").textContent).toContain("1");
    fireEvent.click(screen.getByTestId("templates-cat-mine"));
    expect(screen.getAllByTestId("template-gallery-row")).toHaveLength(1);
    expect(screen.getByText("Standard Order Confirmation")).toBeTruthy();

    // Category filter: Custom skills
    fireEvent.click(screen.getByTestId("templates-cat-skills"));
    expect(screen.getAllByTestId("template-gallery-row")).toHaveLength(1);
    expect(screen.getByText("Weekly Supplier Triage Playbook")).toBeTruthy();

    // Category filter: Structured
    fireEvent.click(screen.getByTestId("templates-cat-repo"));
    expect(screen.getAllByTestId("template-gallery-row")).toHaveLength(1);
    expect(screen.getByText("Gallon & Bulk Tier Pricing Quote")).toBeTruthy();

    // Reset to All + filter by .xlsx format
    fireEvent.click(screen.getByTestId("templates-cat-all"));
    fireEvent.click(screen.getByTestId("templates-fmt-xlsx"));
    expect(screen.getAllByTestId("template-gallery-row")).toHaveLength(1);
    expect(screen.getByText("Gallon & Bulk Tier Pricing Quote")).toBeTruthy();

    // Search query across all formats
    fireEvent.click(screen.getByTestId("templates-fmt-all"));
    fireEvent.change(screen.getByTestId("templates-search-input"), {
      target: { value: "Spec sheet" },
    });
    expect(screen.getAllByTestId("template-gallery-row")).toHaveLength(1);
    expect(screen.getByText("Spec sheet (Your Usual Layout)")).toBeTruthy();
  });

  it("opens full-size preview modal for structured and personal templates, fills from record, and launches Ask", async () => {
    coreApi.fillTemplate.mockResolvedValue({
      template_id: 11,
      name: "Standard Order Confirmation",
      doc_type: "order_confirmation",
      text: "Hello Acme Corp, order SO-5512 is confirmed.",
      style_notes: "",
      record: {
        object_id: "SalesOrder:1",
        type: "SalesOrder",
        label: "SO-5512",
        open_url: "/object/SalesOrder/1",
      },
      fields: [
        {
          name: "customer_name",
          label: "customer name",
          type: "text",
          status: "filled",
          value: "Acme Corp",
          reason: "",
          citation: {
            record: "Customer:9",
            field: "name",
            source: "api://c/9",
            open_url: "/source?handle=api%3A%2F%2Fc%2F9",
          },
          also: [],
        },
      ],
      checks: 0,
      notes: [],
    });

    render(<TemplatesSkillsStudio />);
    await waitFor(() => expect(screen.getAllByTestId("template-gallery-row")).toHaveLength(4));

    // Preview structured repo template
    fireEvent.click(screen.getByText("Gallon & Bulk Tier Pricing Quote"));
    expect(screen.getByTestId("template-preview-modal")).toBeTruthy();
    expect(screen.getByTestId("preview-tabs-section").textContent).toContain("Tier Pricing");
    expect(screen.getByTestId("preview-fields-section").textContent).toContain("fx rate");
    fireEvent.click(screen.getByTestId("template-preview-close"));

    // Preview saved template & fill from record
    fireEvent.click(screen.getByText("Standard Order Confirmation"));
    fireEvent.change(screen.getByTestId("preview-record-input"), {
      target: { value: "SO 5512" },
    });
    fireEvent.click(screen.getByTestId("preview-fill-btn"));
    await waitFor(() => expect(screen.getByTestId("template-filled")).toBeTruthy());
    expect(coreApi.fillTemplate).toHaveBeenCalledWith(11, "SO 5512");
    expect(screen.getByTestId("template-text").textContent).toContain("Acme Corp");

    // Launch in Ask
    fireEvent.click(screen.getByTestId("preview-use-in-ask"));
    expect(routerPush).toHaveBeenCalledWith(expect.stringContaining("/ask?q="));
  });

  it("creates a custom skill playbook and extracts an uploaded file into a saved template", async () => {
    const created: Template = {
      ...(MOCK_SAVED.templates ?? [])[0],
      id: 99,
      name: "QC Hold Escalation Skill",
    };
    coreApi.saveTemplate.mockResolvedValue(created);
    studioApi.extractTemplateFile.mockResolvedValue({
      suggested_name: "Supplier Followup",
      suggested_doc_type: "supplier_email",
      detected_format: "docx",
      body: "Hello {{customer_name}}, please confirm PO {{po_number}}.",
      sections: ["Header", "Next Steps"],
      replaced: [{ name: "po_number", value: "PO-1234" }],
      record: null,
      truncated: false,
    });

    render(<TemplatesSkillsStudio />);
    await waitFor(() => expect(screen.getAllByTestId("template-gallery-row")).toHaveLength(4));

    // Create custom skill from scratch
    fireEvent.click(screen.getByTestId("studio-new-template-btn"));
    fireEvent.click(screen.getByTestId("editor-kind-skill"));
    fireEvent.change(screen.getByTestId("editor-name"), {
      target: { value: "QC Hold Escalation Skill" },
    });
    fireEvent.change(screen.getByTestId("editor-format"), {
      target: { value: "docx" },
    });
    fireEvent.click(screen.getByTestId("editor-save-btn"));

    await waitFor(() => expect(coreApi.saveTemplate).toHaveBeenCalled());
    expect(coreApi.saveTemplate.mock.calls[0][0]).toMatchObject({
      name: "QC Hold Escalation Skill",
      style_notes: expect.stringContaining("[Skill Playbook]"),
    });

    // Upload existing .docx file path
    fireEvent.click(screen.getByTestId("studio-upload-template-btn"));
    expect(screen.getByTestId("editor-upload-pane")).toBeTruthy();
    const docFile = new File(["mock docx bytes"], "supplier_followup.docx", {
      type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    });
    fireEvent.change(screen.getByTestId("editor-file-input"), {
      target: { files: [docFile] },
    });

    await waitFor(() => expect(screen.getByTestId("editor-extracted-banner")).toBeTruthy());
    expect(studioApi.extractTemplateFile).toHaveBeenCalled();
    expect((screen.getByTestId("editor-name") as HTMLInputElement).value).toBe("Supplier Followup");
  });

  it("edits and deletes an owned template via inline confirmation", async () => {
    coreApi.saveTemplate.mockResolvedValue({
      ...(MOCK_SAVED.templates ?? [])[0],
      name: "Updated Confirmation",
    });
    coreApi.deleteTemplate.mockResolvedValue(undefined);

    render(<TemplatesSkillsStudio />);
    await waitFor(() => expect(screen.getAllByTestId("template-gallery-row")).toHaveLength(4));

    // Edit
    const editButtons = screen.getAllByTestId("template-row-edit");
    fireEvent.click(editButtons[0]);
    expect(screen.getByTestId("template-editor-modal")).toBeTruthy();
    fireEvent.change(screen.getByTestId("editor-name"), {
      target: { value: "Updated Confirmation" },
    });
    fireEvent.click(screen.getByTestId("editor-save-btn"));
    await waitFor(() =>
      expect(coreApi.saveTemplate).toHaveBeenCalledWith(
        expect.objectContaining({ name: "Updated Confirmation" }),
        11,
      ),
    );
    await waitFor(() => expect(screen.queryByTestId("template-editor-modal")).toBeNull());

    // Delete with inline 2-step confirm
    const deleteButtons = await screen.findAllByTestId("template-row-delete");
    fireEvent.click(deleteButtons[0]);
    fireEvent.click(await screen.findByTestId("template-row-delete-confirm"));
    await waitFor(() => expect(coreApi.deleteTemplate).toHaveBeenCalledWith(11));
  });

  it("surfaces API refusal cleanly when saving a template fails", async () => {
    coreApi.saveTemplate.mockRejectedValue(
      new ApiError(422, "template_refused", undefined, "Templates never keep pay or finance."),
    );

    render(<TemplatesSkillsStudio />);
    await waitFor(() => expect(screen.getAllByTestId("template-gallery-row")).toHaveLength(4));

    fireEvent.click(screen.getByTestId("studio-new-template-btn"));
    fireEvent.change(screen.getByTestId("editor-name"), { target: { value: "Bad Template" } });
    fireEvent.click(screen.getByTestId("editor-save-btn"));

    await waitFor(() =>
      expect(screen.getByTestId("editor-problem").textContent).toContain("pay or finance"),
    );
  });
});

describe("BrandKitPanel & Logo Validation", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    setViewingAs(null);
  });

  afterEach(() => {
    setViewingAs(null);
  });

  it("rejects oversized files (> 512 KB), wrong MIME types, and unsafe SVG markup", async () => {
    // Oversized PNG
    const bigBytes = new Uint8Array(513 * 1024);
    const bigFile = new File([bigBytes], "huge.png", { type: "image/png" });
    const bigRes = await validateAndReadLogoFile(bigFile);
    expect(bigRes.ok).toBe(false);
    if (!bigRes.ok) expect(bigRes.error).toContain("512 KB");

    // Disallowed MIME
    const exeFile = new File(["MZ"], "bad.exe", { type: "application/octet-stream" });
    const exeRes = await validateAndReadLogoFile(exeFile);
    expect(exeRes.ok).toBe(false);

    // Unsafe SVGs (including namespace-prefixed tags, animations, unquoted attrs, CSS escapes)
    const unsafeSamples = [
      '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
      '<svg xmlns:svg="http://www.w3.org/2000/svg"><svg:script>alert(1)</svg:script></svg>',
      '<svg xmlns="http://www.w3.org/2000/svg" onload="evil()"><rect/></svg>',
      '<svg xmlns="http://www.w3.org/2000/svg"><animateMotion path="M0 0"/></svg>',
      '<svg xmlns="http://www.w3.org/2000/svg"><animateTransform attributeName="transform"/></svg>',
      '<svg xmlns="http://www.w3.org/2000/svg"><a href="javascript:alert(1)">x</a></svg>',
      '<svg xmlns="http://www.w3.org/2000/svg"><use href=javascript:alert(1) /></svg>',
      '<svg xmlns="http://www.w3.org/2000/svg"><rect formaction="javascript:alert(1)"/></svg>',
      '<svg xmlns="http://www.w3.org/2000/svg"><image href="https://evil.example/a.png"/></svg>',
      '<svg xmlns="http://www.w3.org/2000/svg"><rect fill="url(https://evil.example/a.svg#g)"/></svg>',
      '<svg xmlns="http://www.w3.org/2000/svg"><style>.a{background:\\75rl(https://evil.example/x)}</style></svg>',
      '<svg xmlns="http://www.w3.org/2000/svg"><rect style="fill:image-set(url(#a))"/></svg>',
      '<svg xmlns="http://www.w3.org/2000/svg"><filter id="f"><feImage href="#a"/></filter></svg>',
      '<svg xmlns="http://www.w3.org/2000/svg"><canvas/></svg>',
      '<svg xmlns="http://www.w3.org/2000/svg"><template><rect/></template></svg>',
    ];
    for (const sample of unsafeSamples) {
      expect(validateSvgMarkup(sample), sample).toBeTruthy();
    }

    // Clean SVG with local fragment gradient ref passes
    expect(
      validateSvgMarkup(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><defs><linearGradient id="g1"/></defs><rect width="24" height="24" fill="url(#g1)"/></svg>',
      ),
    ).toBeNull();

    // Safe logo data URL guard
    expect(isSafeLogoDataUrl("data:image/png;base64,iVBORw0KGgo=")).toBe(true);
    expect(isSafeLogoDataUrl("data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=")).toBe(true);
    expect(isSafeLogoDataUrl("javascript:alert(1)")).toBe(false);
    expect(isSafeLogoDataUrl("https://evil.example/logo.png")).toBe(false);
    expect(isSafeLogoDataUrl("data:text/html;base64,PHNjcmlwdD4=")).toBe(false);
  });

  it("fails closed while loading or when non-admin/View-As, and blocks unsafe logo data URLs", () => {
    const onUpdated = vi.fn();

    // Loading state -> disabled
    const { rerender } = render(<BrandKitPanel kit={null} loading onUpdated={onUpdated} />);
    expect((screen.getByTestId("brand-kit-save") as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByTestId("brand-company-name") as HTMLInputElement).disabled).toBe(true);

    // Non-admin employee (can_edit: false) -> disabled with admin copy, unsafe logo URL ignored
    rerender(
      <BrandKitPanel
        kit={{
          ...MOCK_BRAND_KIT,
          can_edit: false,
          logo_data_url: "javascript:alert(1)",
        }}
        loading={false}
        onUpdated={onUpdated}
      />,
    );
    expect((screen.getByTestId("brand-kit-save") as HTMLButtonElement).disabled).toBe(true);
    expect(screen.queryByTestId("brand-kit-thumb")).toBeNull();
    expect(screen.getByTestId("brand-kit-readonly-note").textContent).toContain("owners or admins");

    // View-As active -> disabled with View-As copy even if kit.can_edit were stale true
    setViewingAs({ key: "0123456789abcdef0123", name: "Vince" });
    rerender(<BrandKitPanel kit={{ ...MOCK_BRAND_KIT, can_edit: true }} onUpdated={onUpdated} />);
    expect((screen.getByTestId("brand-kit-save") as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByTestId("brand-kit-readonly-note").textContent).toContain("viewing as");
  });

  it("preserves unsaved form edits when removing an existing logo and guards double-submit", async () => {
    let resolveDelete!: (v: BrandKit) => void;
    studioApi.deleteBrandLogo.mockImplementation(
      () =>
        new Promise<BrandKit>((resolve) => {
          resolveDelete = resolve;
        }),
    );

    const initialKit: BrandKit = {
      ...MOCK_BRAND_KIT,
      logo_data_url: "data:image/png;base64,iVBORw0KGgo=",
      logo_filename: "logo.png",
      logo_size_bytes: 2048,
    };

    const { rerender } = render(<BrandKitPanel kit={initialKit} onUpdated={(next) => {
      rerender(<BrandKitPanel kit={next} onUpdated={() => undefined} />);
    }} />);

    // Make unsaved text edit before removing logo
    fireEvent.change(screen.getByTestId("brand-company-name"), {
      target: { value: "Unsaved Draft Name" },
    });

    // Double-click Remove while request is in flight -> only one call, Save is disabled
    const removeBtn = screen.getByTestId("brand-logo-remove-btn");
    fireEvent.click(removeBtn);
    fireEvent.click(removeBtn);
    expect(studioApi.deleteBrandLogo).toHaveBeenCalledTimes(1);
    expect((screen.getByTestId("brand-kit-save") as HTMLButtonElement).disabled).toBe(true);

    resolveDelete({
      ...initialKit,
      logo_data_url: null,
      logo_filename: null,
      logo_size_bytes: 0,
    });

    await waitFor(() => expect(screen.queryByTestId("brand-logo-remove-btn")).toBeNull());
    expect((screen.getByTestId("brand-company-name") as HTMLInputElement).value).toBe(
      "Unsaved Draft Name",
    );
  });

  it("disables Save in TemplateEditorModal when body exceeds 100,000 characters", () => {
    const oversized: Template = {
      ...(MOCK_SAVED.templates ?? [])[0],
      body: "a".repeat(100_005),
    };
    render(
      <TemplateEditorModal
        list={MOCK_SAVED}
        editing={oversized}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );
    expect((screen.getByTestId("editor-save-btn") as HTMLButtonElement).disabled).toBe(true);
  });

  it("updates letterhead preview live, saves brand kit, and removes logo", async () => {
    const onUpdated = vi.fn();
    studioApi.saveBrandKit.mockResolvedValue({
      ...MOCK_BRAND_KIT,
      company_name: "Summit Labs",
      accent_color: "#1d4ed8",
    });
    studioApi.deleteBrandLogo.mockResolvedValue({
      ...MOCK_BRAND_KIT,
      logo_data_url: null,
      logo_filename: null,
      logo_size_bytes: 0,
    });

    render(
      <BrandKitPanel
        kit={{
          ...MOCK_BRAND_KIT,
          logo_data_url: "data:image/png;base64,iVBORw0KGgo=",
          logo_filename: "logo.png",
          logo_size_bytes: 2048,
        }}
        onUpdated={onUpdated}
      />,
    );

    fireEvent.change(screen.getByTestId("brand-company-name"), {
      target: { value: "Summit Labs" },
    });
    fireEvent.change(screen.getByTestId("brand-accent-input"), {
      target: { value: "#1d4ed8" },
    });
    expect(screen.getByTestId("brand-kit-preview-card").textContent).toContain("Summit Labs");

    fireEvent.click(screen.getByTestId("brand-kit-save"));
    await waitFor(() => expect(studioApi.saveBrandKit).toHaveBeenCalled());
    expect(studioApi.saveBrandKit).toHaveBeenCalledWith(
      expect.objectContaining({
        company_name: "Summit Labs",
        accent_color: "#1d4ed8",
      }),
    );
    expect(onUpdated).toHaveBeenCalled();

    fireEvent.click(screen.getByTestId("brand-logo-remove-btn"));
    await waitFor(() => expect(studioApi.deleteBrandLogo).toHaveBeenCalled());
  });

  it("round-trips skill and format metadata cleanly in style_notes", () => {
    const composed = composeTemplateStyleNotes({
      isSkill: true,
      format: "xlsx",
      notes: "Use two tabs",
    });
    expect(parseTemplateStyleMeta(composed)).toEqual({
      isSkill: true,
      format: "xlsx",
      cleanNotes: "Use two tabs",
    });
  });
});
