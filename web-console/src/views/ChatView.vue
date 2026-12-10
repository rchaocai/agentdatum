<script setup lang="ts">
import { onMounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";

import ChatTranscript from "@/components/chat/ChatTranscript.vue";
import Composer from "@/components/chat/Composer.vue";
import SessionRail from "@/components/chat/SessionRail.vue";
import Icon from "@/ui/Icon.vue";
import { useAsk } from "@/composables/useAsk";
import { useReplay } from "@/composables/useReplay";
import { useChatStore } from "@/stores/chat";

const route = useRoute();
const router = useRouter();
const chat = useChatStore();
const ask = useAsk();
const replay = useReplay();
const railOpen = ref(false); // mobile only — the rail is a drawer under 720px
const composerEl = ref<InstanceType<typeof Composer> | null>(null);

function focusComposer(): void {
  void composerEl.value?.focus();
}

onMounted(() => {
  const id = route.params.id;
  if (typeof id === "string" && id) void replay.open(id);
  focusComposer();
});

watch(
  () => route.params.id,
  (id) => {
    if (typeof id === "string" && id && id !== chat.sessionId) {
      void replay.open(id);
    }
  },
);

async function send(payload: {
  question: string;
  idempotencyKey?: string;
  display?: string;
}): Promise<void> {
  await ask.run(
    {
      question: payload.question,
      profile: chat.composer.profile,
      tier: chat.composer.tier,
      context: chat.composer.context,
      plan: chat.composer.plan,
      session_id: chat.sessionId ?? undefined,
    },
    payload.idempotencyKey,
    payload.display,
  );
  // The first ask of a fresh chat names the session; adopt the URL so
  // the rail highlight and a page reload both point here.
  if (route.name === "chat" && !route.params.id && chat.sessionId) {
    void router.replace({ name: "chat-id", params: { id: chat.sessionId } });
  }
}

async function openSession(sessionId: string): Promise<void> {
  railOpen.value = false;
  if (sessionId === chat.sessionId) return;
  void router.push({ name: "chat-id", params: { id: sessionId } });
}

function fresh(): void {
  railOpen.value = false;
  // abandon() aborts the in-flight stream and bumps the generation so
  // its late abort-detach cannot land on the fresh empty pane.
  chat.abandon();
  void router.push({ name: "chat" });
  focusComposer();
}
</script>

<template>
  <div class="chat">
    <button class="rail-toggle" aria-label="会话列表" @click="railOpen = !railOpen">
      <Icon name="panel-left" :size="16" />
    </button>
    <aside v-if="railOpen" class="scrim" @click="railOpen = false" />
    <div class="rail-slot" :class="{ open: railOpen }">
      <SessionRail @open="openSession" @fresh="fresh" />
    </div>
    <div class="main">
      <ChatTranscript @example="(text: string) => { chat.composer.draft = text; focusComposer(); }" />
      <Composer ref="composerEl" @send="send" />
    </div>
  </div>
</template>

<style scoped>
.chat {
  flex: 1;
  min-height: 0;
  display: flex;
  position: relative;
}
.main {
  flex: 1;
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.rail-slot {
  display: contents;
}
.rail-toggle {
  display: none;
}
.scrim {
  display: none;
}
@media (max-width: 720px) {
  .rail-slot {
    display: block;
    position: absolute;
    inset: 0 auto 0 0;
    width: 232px;
    z-index: var(--z-rail);
    transform: translateX(-100%);
    transition: transform 0.18s ease;
  }
  .rail-slot.open {
    transform: translateX(0);
    box-shadow: var(--shadow-2);
  }
  .rail-toggle {
    display: inline-flex;
    position: absolute;
    z-index: var(--z-raised);
    top: 8px;
    left: 8px;
    padding: 4px 10px;
  }
  .scrim {
    display: block;
    position: absolute;
    inset: 0;
    z-index: var(--z-scrim);
    background: rgba(0, 0, 0, 0.45);
  }
}
</style>
