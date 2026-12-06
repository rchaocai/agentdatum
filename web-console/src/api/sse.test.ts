import { describe, expect, it } from "vitest";

import { parseSSEBuffer } from "./sse";

// The parser is pure so the wire's awkward property — a frame split
// across two network chunks — is pinned without a server: chunking is
// a transport fact, not a protocol fact.
describe("parseSSEBuffer", () => {
  it("parses complete frames", () => {
    const wire = 'data: {"type": "begin", "session_id": "s1"}\n\n' +
      'data: {"type": "end", "stopped": null}\n\n';
    const { frames, rest } = parseSSEBuffer(wire);
    expect(frames).toHaveLength(2);
    expect(frames[0]).toMatchObject({ type: "begin", session_id: "s1" });
    expect(frames[1]).toMatchObject({ type: "end", stopped: null });
    expect(rest).toBe("");
  });

  it("keeps a split frame for the next chunk", () => {
    const first = parseSSEBuffer('data: {"type": "resu');
    expect(first.frames).toHaveLength(0);
    const second = parseSSEBuffer(first.rest + 'lt", "stopped": "answered"}\n\n');
    expect(second.frames).toHaveLength(1);
    expect(second.frames[0]).toMatchObject({ type: "result", stopped: "answered" });
    expect(second.rest).toBe("");
  });

  it("ignores non-data lines", () => {
    const { frames } = parseSSEBuffer("event: message\ndata: {\"type\": \"end\", \"stopped\": null}\n\n");
    expect(frames).toHaveLength(1);
  });
});
