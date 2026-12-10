import { streamSSE } from "@/api/sse";
import type { AskBody } from "@/api/types";
import { apiBase } from "@/api/client";
import { useAuthStore } from "@/stores/auth";
import { useChatStore } from "@/stores/chat";
import { useReplay } from "./useReplay";

// The composable is the only place frames enter the store: ask and
// approve are two doors over one frame loop, and the replay composable
// is the third — the same protocol, the same reduction.
//
// Every door opens with beginStream(): the previous stream is aborted
// and its frames dropped by the generation guard, so two streams can
// never interleave into one transcript. A transport failure becomes a
// synthetic error frame (the reducer turns it into a note block and
// closes the turn) and, for asks, the typed question is restored to
// the composer so nothing the user wrote is lost to a dropped socket.
export function useAsk() {
  const auth = useAuthStore();
  const chat = useChatStore();

  async function run(
    body: AskBody,
    idempotencyKey?: string,
    display?: string,
  ): Promise<void> {
    const { gen, signal } = chat.beginStream();
    const mine = () => chat.accepts(gen);
    chat.ask(body.question, display);
    try {
      await streamSSE(
        apiBase + "/ask",
        auth.credential,
        body,
        (frame) => {
          if (mine()) chat.applyFrame(frame);
        },
        idempotencyKey,
        signal,
      );
    } catch (error) {
      if (!mine()) return; // superseded by a newer stream
      if (signal.aborted) {
        chat.detach(); // the operator pressed stop; the run continues server-side
        return;
      }
      const message = error instanceof Error ? error.message : String(error);
      chat.applyFrame({ type: "error", kind: "network", message });
      if (!chat.composer.draft.trim()) {
        chat.composer.draft = display ?? body.question;
      }
      chat.settle();
      return;
    }
    if (mine()) chat.settle();
  }

  async function approve(decision: "approve" | "deny"): Promise<void> {
    const id = chat.sessionId;
    if (!id) return;
    const replay = useReplay();
    const { gen, signal } = chat.beginStream();
    const mine = () => chat.accepts(gen);
    try {
      await streamSSE(
        `${apiBase}/sessions/${encodeURIComponent(id)}/approve`,
        auth.credential,
        { decision },
        (frame) => {
          if (mine()) chat.applyFrame(frame);
        },
        undefined,
        signal,
      );
    } catch (error) {
      if (!mine()) return;
      if (signal.aborted) {
        chat.detach();
        return;
      }
      const message = error instanceof Error ? error.message : String(error);
      chat.applyFrame({ type: "error", kind: "network", message });
      chat.settle();
      return;
    }
    if (!mine()) return;
    chat.settle();
    // Recording the decision resumes the suspended run — its remaining
    // events arrive on the session log, not on this stream. If the run
    // has not stopped yet, keep tailing it live.
    if (chat.lastStop === null && !chat.detached) {
      void replay.open(id, { follow: true });
    }
  }

  return { run, approve };
}
