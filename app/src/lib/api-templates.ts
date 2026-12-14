import { call, getFresh, getPaneRead, getRead } from "./api-core";
import type {
  DocList,
  LearnedTemplates,
  RecurringChange,
  RecurringInstruction,
  RecurringInstructions,
  RecurringKeep,
  Template,
  TemplateDocType,
  TemplateFilled,
  TemplateList,
  TemplateProposal,
  TemplateSave,
  TemplateSuggestions,
} from "./types";

// ---- templates: your own saved templates, and those shared with you ----

/** Your templates and those shared with you or a role of yours, with the types, fields and roles. */
export function getTemplates(signal?: AbortSignal, docType?: TemplateDocType): Promise<TemplateList> {
  return getFresh<TemplateList>(`/api/templates${docType ? `?doc_type=${encodeURIComponent(docType)}` : ""}`, 30_000, signal);
}

/** The questionnaire answers we gave that any customer may get, ranked against `question`;
 * answered `reading` while your first read of it goes on, asked again until it is there. */
export function getAnswerBank(question?: string, signal?: AbortSignal): Promise<DocList> {
  const q = (question ?? "").trim();   // whole: the server takes a question up to QUESTION_MAX
  return getRead<DocList>(`/api/templates/answer-bank${q ? `?question=${encodeURIComponent(q)}` : ""}`, signal);
}

/** Save a new template, or change one of yours (id). */
export async function saveTemplate(body: TemplateSave, id?: number): Promise<Template> {
  const res = id
    ? await call(`/api/templates/${id}`, { method: "PUT", json: body })
    : await call("/api/templates", { method: "POST", json: body });
  return (await res.json()) as Template;
}

export async function deleteTemplate(id: number): Promise<void> {
  await call(`/api/templates/${id}`, { method: "DELETE" });
}

/** A draft's text with the record's exact values as placeholders; nothing is saved. */
export async function proposeTemplate(text: string, record?: string | null): Promise<TemplateProposal> {
  return (await (await call("/api/templates/propose", { method: "POST", json: { text, record: record || null } })).json()) as TemplateProposal;
}

/** A template filled from a record you can read; nothing is sent. */
export async function fillTemplate(id: number, record?: string | null): Promise<TemplateFilled> {
  return (await (await call(`/api/templates/${id}/fill`, { method: "POST", json: { record: record || null } })).json()) as TemplateFilled;
}

/** The kinds of document learned from your own sent documents (re-learned daily). */
export function getLearnedTemplates(signal?: AbortSignal): Promise<LearnedTemplates> {
  return getFresh<LearnedTemplates>("/api/templates/learned", 60_000, signal);
}

/** The templates to offer when you start a document of this type. */
export function suggestTemplates(docType: TemplateDocType, signal?: AbortSignal): Promise<TemplateSuggestions> {
  return getFresh<TemplateSuggestions>(`/api/templates/suggest?doc_type=${encodeURIComponent(docType)}`, 30_000, signal);
}

/** Your recurring instructions ("every Monday ..."); only yours. */
export function getRecurring(signal?: AbortSignal): Promise<RecurringInstructions> {
  return getPaneRead<RecurringInstructions>("/api/instructions/recurring", signal);   // shared with the page's early read; a write drops it
}

/** Keep a recurring instruction: when it runs is read from the line on the server. */
export async function keepRecurring(body: RecurringKeep): Promise<RecurringInstruction> {
  return (await (await call("/api/instructions/recurring", { method: "POST", json: body })).json()) as RecurringInstruction;
}

/** Change one of yours: its hour, weekday or name, or pause and resume it. */
export async function changeRecurring(id: string, body: RecurringChange): Promise<RecurringInstruction> {
  return (await (await call(`/api/instructions/recurring/${encodeURIComponent(id)}`, { method: "PATCH", json: body })).json()) as RecurringInstruction;
}

/** Stop one of yours: it is deleted and never runs again. */
export async function stopRecurring(id: string): Promise<void> {
  await call(`/api/instructions/recurring/${encodeURIComponent(id)}`, { method: "DELETE" });
}
