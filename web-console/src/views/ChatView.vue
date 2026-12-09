<script setup lang="ts">
import { onMounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";

import ChatTranscript from "@/components/chat/ChatTranscript.vue";
import Composer from "@/components/chat/Composer.vue";
import SessionRail from "@/components/chat/SessionRail.vue";
import { useAsk } from "@/composables/useAsk";
import { useReplay } from "@/composables/useReplay";
import { useChatStore } from "@/stores/chat";

const route = useRoute();
const router = useRouter();
const chat = useChatStore();
const ask = useAsk();
const replay = useReplay();
const railOpen = ref(false); // mobile only — the rail is a drawer under 720px

onMounted(() => {
  const id = route.params.id;
  if (typeof id === "string" && id) void replay.open(id);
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
  chat.reset(null);
  void router.push({ name: "chat" });
}
</script>

<template>
  <div class="chat">
    <button class="rail-toggle" aria-label="会话列表" @click="railOpen = !railOpen">☰</button>
    <aside v-if="railOpen" class="scrim" @click="railOpen = false" />
    <SessionRail
      :class="{ open: railOpen }"
      @open="openSession"
      @fresh="fresh"
    />
    <div class="main">
      <ChatTranscript />
      <Composer @send="send" />
    </div>
  </div>
</template>

<style scoped>
.chat {
  display: flex;
  height: calc(100vh - 53px);
  background: var(--wash);
  position: relative;
}
.main {
  flex: 1;
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.rail-toggle {
  display: none;
}
.scrim {
  display: none;
}
@media (max-width: 720px) {
  .rail {
    position: absolute;
    z-index: 30;
    height: 100%;
    transform: translateX(-100%);
    transition: transform 0.15s ease;
  }
  .rail.open {
    transform: translateX(0);
    box-shadow: 4px 0 16px rgba(0, 0, 0, 0.12);
  }
  .rail-toggle {
    display: block;
    position: absolute;
    z-index: 20;
    top: 8px;
    left: 8px;
    padding: 4px 10px;
  }
  .scrim {
    display: block;
    position: absolute;
    inset: 0;
    z-index: 25;
    background: rgba(0, 0, 0, 0.2);
  }
}
</style>
