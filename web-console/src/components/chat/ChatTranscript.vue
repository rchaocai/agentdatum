<script setup lang="ts">
import { computed, nextTick, ref, watch } from "vue";

import { useAsk } from "@/composables/useAsk";
import { useAuthStore } from "@/stores/auth";
import { useChatStore } from "@/stores/chat";
import ApprovalCardInline from "./ApprovalCardInline.vue";
import ClarifyCardInline from "./ClarifyCardInline.vue";
import FinalMessage from "./FinalMessage.vue";
import NoteLine from "./NoteLine.vue";
import PlanCard from "./PlanCard.vue";
import TurnMessage from "./TurnMessage.vue";
import UserMessage from "./UserMessage.vue";

const chat = useChatStore();
const auth = useAuthStore();
const ask = useAsk();

const root = ref<HTMLElement | null>(null);
const nearBottom = ref(true);

// 示例问题从服务端契约的指标生成：契约换库，推荐跟着换，
// 不再硬编码任何一套演示数据的问法。
const EXAMPLES = computed(() =>
  (auth.meta?.metrics ?? []).slice(0, 2).map((m) => `统计一下${m}。`),
);

// Autoscroll follows the stream only while the reader is already at
// the bottom — scrolling up to read must not be fought by the page.
function follow(): void {
  const el = root.value;
  if (!el) return;
  nearBottom.value = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
  if (nearBottom.value) {
    void nextTick(() => {
      const node = root.value;
      if (node) node.scrollTop = node.scrollHeight;
    });
  }
}

watch(
  () => [chat.blocks.length, chat.blocks.at(-1), chat.pendingQuestion],
  follow,
  { immediate: true },
);

async function decide(choice: "approve" | "deny"): Promise<void> {
  await ask.approve(choice);
}

async function pick(option: { label: string; value: string }): Promise<void> {
  await ask.run({
    question: option.label,
    profile: chat.composer.profile,
    tier: chat.composer.tier,
    session_id: chat.sessionId ?? undefined,
    answer: option.value,
  });
}
</script>

<template>
  <div ref="root" class="transcript" aria-live="polite" @scroll="follow">
    <div v-if="!chat.blocks.length && !chat.pendingQuestion" class="empty">
      <h2>agentdatum 数据 Agent</h2>
      <p class="muted">提问开始一次会话；左侧切换历史会话，右侧打开机制视图。</p>
      <div v-if="EXAMPLES.length" class="chips">
        <button v-for="example in EXAMPLES" :key="example" class="secondary" @click="chat.composer.draft = example">
          {{ example }}
        </button>
      </div>
    </div>

    <template v-for="block in chat.blocks" :key="block.id">
      <UserMessage v-if="block.kind === 'user'" :text="block.text" />
      <TurnMessage v-else-if="block.kind === 'turn'" :turn="block" />
      <FinalMessage v-else-if="block.kind === 'final'" :block="block" />
      <PlanCard v-else-if="block.kind === 'plan'" :block="block" />
      <ApprovalCardInline
        v-else-if="block.kind === 'approval'"
        :ticket="block.ticket"
        :state="block.state"
        :busy="chat.streaming"
        @decision="decide"
      />
      <ClarifyCardInline
        v-else-if="block.kind === 'clarify'"
        :options="block.options"
        :busy="chat.streaming"
        @pick="pick"
      />
      <NoteLine v-else-if="block.kind === 'note'" :note="block" />
    </template>

    <!-- The optimistic echo: the sent question, shown until the log's
         own copy of it arrives in the stream. -->
    <UserMessage
      v-if="chat.pendingQuestion && !chat.echoSettled"
      :text="chat.pendingQuestion"
      ghost
    />
    <p v-if="chat.streaming && !chat.blocks.some((b) => b.kind === 'turn' && b.phase === 'thinking')" class="muted wait">
      连接服务…
    </p>
  </div>
</template>

<style scoped>
.transcript {
  flex: 1;
  overflow-y: auto;
  padding: 18px 8%;
}
.empty {
  margin-top: 18vh;
  text-align: center;
}
.empty h2 {
  margin: 0 0 4px;
}
.empty p {
  margin: 0 0 14px;
}
.chips {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
}
.wait {
  text-align: center;
}
</style>
