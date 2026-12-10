// One fetch wrapper for the console. Credentials travel as a header
// (X-API-Key in development, Authorization: Bearer in production) and
// are held in sessionStorage by the store — never a cookie, so the
// service side has no CSRF surface to defend.

import type { MetaInfo, SkillInfo } from "./types";

export const apiBase: string = import.meta.env.VITE_API_BASE ?? "";

export interface Credential {
  apiKey: string;
  bearer: string;
}

export class ApiError extends Error {
  status: number;
  kind: string;

  constructor(status: number, kind: string, message: string) {
    super(message);
    this.status = status;
    this.kind = kind;
  }
}

export function authHeaders(credential: Credential): Record<string, string> {
  if (credential.bearer) {
    return { Authorization: `Bearer ${credential.bearer}` };
  }
  if (credential.apiKey) {
    return { "X-API-Key": credential.apiKey };
  }
  return {};
}

export async function api<T>(
  path: string,
  credential: Credential,
  body?: unknown,
): Promise<T> {
  const response = await fetch(apiBase + path, {
    method: body === undefined ? "GET" : "POST",
    headers: { "Content-Type": "application/json", ...authHeaders(credential) },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    let kind = "http_error";
    let message = `${response.status}`;
    try {
      const detail = (await response.json()) as { detail?: { kind?: string; message?: string } };
      kind = detail.detail?.kind ?? kind;
      message = detail.detail?.message ?? JSON.stringify(detail);
    } catch {
      // a non-JSON refusal body is the whole message
    }
    throw new ApiError(response.status, kind, message);
  }
  return (await response.json()) as T;
}

export async function fetchMeta(credential: Credential): Promise<MetaInfo> {
  return api<MetaInfo>("/api/meta", credential);
}

export interface SkillListing {
  skills: SkillInfo[];
}

export function fetchSkills(credential: Credential): Promise<SkillListing> {
  return api<SkillListing>("/api/skills", credential);
}

export function fetchSkill(name: string, credential: Credential): Promise<SkillInfo> {
  return api<SkillInfo>(`/api/skills/${encodeURIComponent(name)}`, credential);
}

// /readyz has no auth and reports 503 with a JSON body on purpose —
// an unready service is a valid answer, not an error.
export async function fetchReady(): Promise<boolean> {
  const response = await fetch(apiBase + "/readyz");
  return response.ok;
}
