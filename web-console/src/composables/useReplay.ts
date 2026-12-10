import { streamSSEGet } from "@/api/sse";
import { apiBase } from "@/api/client";
import { useAuthStore } from "@/stores/auth";
import { useChatStore } from "@/stores/chat";

// Loading a session from the rail: the service replays its own event
// log as the same frames the live stream carried, so the transcript is
// re-derived — not restored from a local copy that could have drifted.
// A refusal (unknown session, bad credential) arrives as an error
// frame and becomes a note block like anywhere else.
//
// `follow: true` attaches to a session that may still be running: the
// service tails the log until idle_s elapses. Finished sessions return
// immediately either way, so follow is only ever explicit — a banner
// offers it after a replay ends without a stop record.
export function useReplay() {
  const auth = useAuthStore();
  const chat = useChatStore();

  async function open(
    sessionId: string,
    opts?: { follow?: boolean },
  ): Promise<void> {
    const { gen, signal } = chat.beginStream();
    const mine = () => chat.accepts(gen);
    chat.reset(sessionId);
    chat.loading = true;
    const query = opts?.follow ? "?follow=true&idle_s=90" : "";
    try {
      await streamSSEGet(
        `${apiBase}/sessions/${encodeURIComponent(sessionId)}/events${query}`,
        auth.credential,
        (frame) => {
          if (mine()) chat.applyFrame(frame);
        },
        signal,
      );
    } catch (error) {
      if (mine() && !signal.aborted) {
        const message = error instanceof Error ? error.message : String(error);
        chat.applyFrame({ type: "error", kind: "network", message });
      }
    } finally {
      if (mine()) {
        chat.settle();
        chat.loading = false;
      }
    }
  }

  return { open };
}
