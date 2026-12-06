import { streamSSEGet } from "@/api/sse";
import { apiBase } from "@/api/client";
import { useAuthStore } from "@/stores/auth";
import { useChatStore } from "@/stores/chat";

// Loading a session from the rail: the service replays its own event
// log as the same frames the live stream carried, so the transcript is
// re-derived — not restored from a local copy that could have drifted.
// A refusal (unknown session, bad credential) arrives as an error
// frame and becomes a note block like anywhere else.
export function useReplay() {
  const auth = useAuthStore();
  const chat = useChatStore();

  async function open(sessionId: string): Promise<void> {
    chat.reset(sessionId);
    await streamSSEGet(
      `${apiBase}/sessions/${encodeURIComponent(sessionId)}/events`,
      auth.credential,
      (frame) => chat.applyFrame(frame),
    );
    chat.settle();
  }

  return { open };
}
