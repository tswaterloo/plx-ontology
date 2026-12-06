import { describe, expect, it } from "vitest";
import { curatedFields } from "./source-chip";
import { CUT_JSON } from "./source-fields";

// a SharePoint list item as the capture keeps it (Graph shape): nested people, sync tags, its own address
const listItem = {
  title: "Sample item 2",
  webUrl: "https://example.sharepoint.com/sites/testgroup/Lists/Project%202/2_.000",
  eTag: "\"{F78C1D2A-1111-4C4C-9D9D-0123456789AB},2\"",
  createdBy: JSON.stringify({ user: { email: "ricardo@example.com", displayName: "Ricardo" } }),
  lastModifiedBy: { user: { email: "giulia@example.com", id: "4d5e6f70-1111-2222-3333-444455556666" } },
  fields: { Title: "Sample item 2", Status: "Open", "@odata.etag": "\"5c1e\"" },
  createdDateTime: "2026-04-27T17:50:00Z",
};

describe("a captured record's fields as a person reads them", () => {
  it("JSON reads as the name it carries (or nothing), never raw; tags, ids and the record's own address stay out", () => {
    const { lead, more } = curatedFields(listItem as never);
    const all = [...lead, ...more];
    const text = JSON.stringify(all);
    // no raw JSON, no plumbing, no address the Open link already gives
    expect(text).not.toMatch(/[{}]|F78C1D2A|4d5e6f70|5c1e|sharepoint\.com/);
    // a person by name; one with no name (an e-mail and an id only) is left out, as on record pages
    expect(all).toContainEqual(["Created by", "Ricardo"]);
    expect(all.map(([k]) => k)).not.toContain("Last modified by");
    // a list's own columns are fields, said once beside the record's own title
    expect(all).toContainEqual(["Status", "Open"]);
    expect(all.filter(([, v]) => v === "Sample item 2")).toHaveLength(1);
  });

  it("a list of plain values reads as a list; an Ask source's object value goes by the same rule", () => {
    const { lead, more } = curatedFields({ tags: '["COA","SDS"]', owner: { user: { displayName: "Giulia" } } } as never);
    expect([...lead, ...more]).toEqual(expect.arrayContaining([["Tags", "COA, SDS"], ["Owner", "Giulia"]]));
  });

  it("text that only starts with a brace is a value and shows as written; a record's own dotted keys keep their names", () => {
    const { lead, more } = curatedFields({ note: "{see note} pending", "row.status": "Open", "header.status": "Closed" } as never, ["header.status"]);
    const all = [...lead, ...more];
    expect(all.map(([, v]) => v)).toContain("{see note} pending");
    // the cited name first, each by its own name (not renamed by path), neither dropped
    expect(lead.slice(0, 2)).toEqual(expect.arrayContaining([["Status", "Open"], ["Status", "Closed"]]));
  });

  it("JSON the server cut short says so, never shows raw", () => {
    const { lead, more } = curatedFields({ list_item_fields: '{"drive_etag": "x", "field_names": ["DocumentType", "Rev', title: "A" } as never);
    const all = [...lead, ...more];
    expect(all).toContainEqual(["List item fields", CUT_JSON]);
    expect(JSON.stringify(all)).not.toContain("drive_etag");
  });

  it("a cited address still shows (the answer names it)", () => {
    const { lead } = curatedFields({ webUrl: "https://example.com/x" } as never, ["webUrl"]);
    expect(lead.map(([, v]) => v).join(" ")).toContain("example.com/x");
  });
});
