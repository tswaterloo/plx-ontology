"use client";

import { apiJson } from "@/lib/api";
import type {
  BrandKit,
  BrandKitSaveInput,
  ExtractTemplateFileResponse,
  RepoTemplateListResponse,
} from "./studio-types";

function studioRequest<T>(
  path: string,
  init: { method?: "GET" | "POST" | "PUT" | "DELETE"; json?: unknown; signal?: AbortSignal } = {},
): Promise<T> {
  return apiJson<T>(path, init);
}

export function getRepoTemplates(signal?: AbortSignal): Promise<RepoTemplateListResponse> {
  return studioRequest<RepoTemplateListResponse>("/api/templates/repo", { method: "GET", signal });
}

export function extractTemplateFile(
  payload: {
    name: string;
    data: string;
    record?: string | null;
  },
  signal?: AbortSignal,
): Promise<ExtractTemplateFileResponse> {
  return studioRequest<ExtractTemplateFileResponse>("/api/templates/extract-file", {
    method: "POST",
    json: { name: payload.name, data: payload.data, record: payload.record || null },
    signal,
  });
}

export function getBrandKit(signal?: AbortSignal): Promise<BrandKit> {
  return studioRequest<BrandKit>("/api/brand-kit", { method: "GET", signal });
}

export function saveBrandKit(payload: BrandKitSaveInput): Promise<BrandKit> {
  return studioRequest<BrandKit>("/api/brand-kit", { method: "PUT", json: payload });
}

export function deleteBrandLogo(): Promise<BrandKit> {
  return studioRequest<BrandKit>("/api/brand-kit/logo", { method: "DELETE" });
}
