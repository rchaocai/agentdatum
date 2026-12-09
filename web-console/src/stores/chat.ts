import { defineStore } from "pinia";
import { computed, ref } from "vue";

import type { Frame, RouteInfo } from "@/api/types";
import { reduce } from "@/chat/reducer";
import type { Blocks } from "@/chat/types";
import { useHistoryStore } from "./history";

// One store, one job: hold the active transcript. Every frame from
// every door — /ask, /approve, the events replay — flows through
// `applyFrame` into the same reducer, so the transcript on screen is
// always the derivation of the frames received, nothing else.
//
// On `begin` the transcript restarts from zero: the service streams a
// session's whole log from offset 0 (the follow-up path included), so
// the re-derived history is not a re-render — it is the same reduction
// the replay endpoint would produce.
export const useChatStore = defineStore("chat", () => {
  const blocks = ref<Blocks>([]);
  const sessionId = ref<string | null>(null);
  const route = ref<RouteInfo | null>(null);
  const streaming = ref(false);
  // The optimistic echo: shown until the log's own user message for it
  // arrives in the stream, which on a follow-up is after the whole
  // prior history replays. `lastSent` is what actually went on the
  // wire; `pendingQuestion` is what the reader sees — a slash command
  // expands to a skill body on the wire, and the transcript shows the
  // command form instead of the expanded text.
  const lastSent = ref("");
  const pendingQuestion = ref("");
  const composer = ref({
    profile: "analyst",
    tier: "auto" as "auto" | "weak" | "strong",
    context: "600k" as "100k" | "300k" | "600k",
    plan: "auto" as "auto" | "plan" | "single",
    idempotent: false,
    draft: "",
  });

  const echoSettled = computed(() =>
    blocks.value.some(
      (b) =>
        b.kind === "user" &&
        (b.text === pendingQuestion.value || b.text === lastSent.value),
    ),
  );

  function reset(id: string | null): void {
    blocks.value = [];
    sessionId.value = id;
    route.value = null;
    streaming.value = false;
  }

  function applyFrame(frame: Frame): void {
    if (frame.type === "begin") {
      reset(frame.session_id);
      route.value = frame.route;
      streaming.value = true;
      if (pendingQuestion.value) {
        useHistoryStore().upsert(frame.session_id, pendingQuestion.value, null);
      }
      return;
    }
    blocks.value = reduce(blocks.value, frame);
    // A skill invocation arrives as its expanded body on the wire; the
    // transcript renders the command the reader typed. The log keeps
    // the expanded text (it is what the model executed); only the
    // display follows the slash form, for this tab's own send.
    const last = blocks.value.at(-1);
    if (
      last &&
      last.kind === "user" &&
      lastSent.value &&
      last.text === lastSent.value &&
      pendingQuestion.value !== lastSent.value
    ) {
      last.text = pendingQuestion.value;
    }
    if (frame.type === "result") {
      streaming.value = false;
      pendingQuestion.value = "";
      lastSent.value = "";
      if (frame.session_id) {
        useHistoryStore().upsert(frame.session_id, frame.question, frame.stopped);
      }
    }
    if (frame.type === "end" || frame.type === "error") {
      streaming.value = false;
      pendingQuestion.value = "";
      lastSent.value = "";
    }
  }

  function ask(text: string, display?: string): void {
    lastSent.value = text;
    pendingQuestion.value = display ?? text;
  }

  // The stream ended — by result frame, by error, or by a dropped
  // connection the finally in useAsk catches. Whatever the reducer
  // kept stays on screen; only the progress states settle.
  function settle(): void {
    streaming.value = false;
    pendingQuestion.value = "";
  }

  return {
    blocks,
    sessionId,
    route,
    streaming,
    pendingQuestion,
    echoSettled,
    composer,
    reset,
    applyFrame,
    ask,
    settle,
  };
});
