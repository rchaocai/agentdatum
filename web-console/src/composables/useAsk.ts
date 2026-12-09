import { streamSSE } from "@/api/sse";
import type { AskBody } from "@/api/types";
import { apiBase } from "@/api/client";
import { useAuthStore } from "@/stores/auth";
import { useChatStore } from "@/stores/chat";

// The composable is the only place frames enter the store: ask and
// approve are two doors over one frame loop, and the replay composable
// is the third — the same protocol, the same reduction.
export function useAsk() {
  const auth = useAuthStore();
  const chat = useChatStore();

  async function run(
    body: AskBody,
    idempotencyKey?: string,
    display?: string,
  ): Promise<void> {
    chat.ask(body.question, display);
    try {
      await streamSSE(apiBase + "/ask", auth.credential, body, (frame) => chat.applyFrame(frame), idempotencyKey);
    } finally {
      chat.settle();
    }
  }

  async function approve(decision: "approve" | "deny"): Promise<void> {
    const id = chat.sessionId;
    if (!id) return;
    try {
      await streamSSE(
        `${apiBase}/sessions/${encodeURIComponent(id)}/approve`,
        auth.credential,
        { decision },
        (frame) => chat.applyFrame(frame),
      );
    } finally {
      chat.settle();
    }
  }

  return { run, approve };
}
