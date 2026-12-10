// The streaming half: POST endpoints answer with text/event-stream,
// which EventSource cannot consume. `parseSSEBuffer` is a pure function
// (unit-tested) so the chunking behaviour — a frame split across two
// network chunks — is pinned without a server.

import type { Frame } from "./types";

export function parseSSEBuffer(buffer: string): { frames: Frame[]; rest: string } {
  const frames: Frame[] = [];
  let rest = buffer;
  for (;;) {
    const cut = rest.indexOf("\n\n");
    if (cut < 0) {
      return { frames, rest };
    }
    const chunk = rest.slice(0, cut);
    rest = rest.slice(cut + 2);
    // A frame may carry non-data lines (event:, id:); the payload is
    // the data line — one per frame in this protocol.
    const dataLine = chunk
      .split("\n")
      .find((line) => line.startsWith("data: "));
    if (dataLine) {
      frames.push(JSON.parse(dataLine.slice(6)) as Frame);
    }
  }
}

export async function streamSSE(
  path: string,
  credential: { apiKey: string; bearer: string },
  body: unknown,
  onFrame: (frame: Frame) => void,
  idempotencyKey?: string,
  signal?: AbortSignal,
): Promise<void> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    Accept: "text/event-stream",
  };
  if (credential.bearer) headers.Authorization = `Bearer ${credential.bearer}`;
  else if (credential.apiKey) headers["X-API-Key"] = credential.apiKey;
  if (idempotencyKey) headers["Idempotency-Key"] = idempotencyKey;

  await consume(
    await fetch(path, { method: "POST", headers, body: JSON.stringify(body), signal }),
    onFrame,
  );
}

// The GET twin for /sessions/{id}/events: same frames, same parser —
// EventSource cannot attach the auth header, so replay also goes
// through fetch.
export async function streamSSEGet(
  path: string,
  credential: { apiKey: string; bearer: string },
  onFrame: (frame: Frame) => void,
  signal?: AbortSignal,
): Promise<void> {
  const headers: Record<string, string> = { Accept: "text/event-stream" };
  if (credential.bearer) headers.Authorization = `Bearer ${credential.bearer}`;
  else if (credential.apiKey) headers["X-API-Key"] = credential.apiKey;
  await consume(await fetch(path, { headers, signal }), onFrame);
}

async function consume(response: Response, onFrame: (frame: Frame) => void): Promise<void> {
  if (!response.ok || !response.body) {
    let kind = "http_error";
    let message = `${response.status}`;
    try {
      const detail = (await response.json()) as { detail?: { kind?: string; message?: string } };
      kind = detail.detail?.kind ?? kind;
      message = detail.detail?.message ?? JSON.stringify(detail);
    } catch {
      // a non-JSON refusal body is the whole message
    }
    onFrame({ type: "error", kind, message });
    return;
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const parsed = parseSSEBuffer(buffer);
    buffer = parsed.rest;
    for (const frame of parsed.frames) {
      onFrame(frame);
    }
  }
  const tail = parseSSEBuffer(buffer + "\n\n");
  for (const frame of tail.frames) {
    onFrame(frame);
  }
}
