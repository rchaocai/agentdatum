<script setup lang="ts">
import { computed, nextTick, ref, watch } from "vue";

import { useAsk } from "@/composables/useAsk";
import { useReplay } from "@/composables/useReplay";
import { useAuthStore } from "@/stores/auth";
import { useChatStore } from "@/stores/chat";
import Icon from "@/ui/Icon.vue";
import ApprovalCardInline from "./ApprovalCardInline.vue";
import ClarifyCardInline from "./ClarifyCardInline.vue";
import FinalMessage from "./FinalMessage.vue";
import NoteLine from "./NoteLine.vue";
import PlanCard from "./PlanCard.vue";
import TurnMessage from "./TurnMessage.vue";
import UserMessage from "./UserMessage.vue";

const emit = defineEmits<{ example: [text: string] }>();

const chat = useChatStore();
const auth = useAuthStore();
const ask = useAsk();
const replay = useReplay();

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

const showJump = computed(() => !nearBottom.value && chat.blocks.length > 0);

function jumpToLatest(): void {
  const node = root.value;
  if (!node) return;
  node.scrollTop = node.scrollHeight;
  nearBottom.value = true;
}

// Detached after a stop: the run continues server-side; reattach via a
// tailing replay. Unfinished after a plain replay: same offer.
const showUnfinished = computed(
  () =>
    !chat.streaming &&
    !chat.loading &&
    !chat.detached &&
    chat.lastStop === null &&
    chat.blocks.length > 0 &&
    chat.sessionId !== null,
);

function reattach(): void {
  if (chat.sessionId) void replay.open(chat.sessionId, { follow: true });
}

async function decide(choice: "approve" | "deny"): Promise<void> {
  await ask.approve(choice);
}

async function pick(option: { label: string; value: string }): Promise<void> {
  await ask.run({
    question: option.label,
    profile: chat.composer.profile,
    tier: chat.composer.tier,
    context: chat.composer.context,
    plan: chat.composer.plan,
    session_id: chat.sessionId ?? undefined,
    answer: option.value,
  });
}
</script>

<template>
  <div class="transcript-wrap">
    <div ref="root" class="transcript" @scroll="follow">
      <div v-if="chat.loading && !chat.blocks.length" class="loading" aria-busy="true">
        <div v-for="i in 3" :key="i" class="skeleton" :style="{ width: `${88 - i * 14}%` }" />
        <p class="muted">正在重建会话事件日志…</p>
      </div>

      <div v-else-if="!chat.blocks.length && !chat.pendingQuestion" class="empty">
        <Icon name="diamond" :size="22" class="empty-mark" />
        <h2>agentdatum 数据 Agent</h2>
        <p class="muted">提问开始一次会话；左侧切换历史，顶部进入机制视图。</p>
        <div v-if="EXAMPLES.length" class="chips">
          <button
            v-for="example in EXAMPLES"
            :key="example"
            class="secondary"
            @click="emit('example', example)"
          >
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
      <p
        v-if="chat.streaming && !chat.blocks.some((b) => b.kind === 'turn' && b.phase === 'thinking')"
        class="muted wait"
        aria-live="polite"
      >
        连接服务…
      </p>

      <div v-if="chat.detached" class="banner" data-kind="detached">
        <Icon name="info" :size="14" />
        <span>已断开接收——服务端可能仍在执行本轮。</span>
        <button v-if="chat.sessionId" class="secondary" type="button" @click="reattach">
          <Icon name="refresh" :size="13" /> 重新跟随
        </button>
      </div>
      <div v-else-if="showUnfinished" class="banner" data-kind="stale">
        <Icon name="alert" :size="14" />
        <span>该会话没有结束记录——可能仍在运行或异常中断。</span>
        <button class="secondary" type="button" @click="reattach">
          <Icon name="refresh" :size="13" /> 跟随
        </button>
      </div>
    </div>
    <button
      v-if="showJump"
      class="jump"
      type="button"
      aria-label="跳到最新"
      title="跳到最新"
      @click="jumpToLatest"
    >
      <Icon name="chevron-down" :size="15" />
    </button>
  </div>
</template>

<style scoped>
.transcript-wrap {
  flex: 1;
  min-height: 0;
  position: relative;
  display: flex;
}
.transcript {
  flex: 1;
  overflow-y: auto;
  padding: 24px 8% 20px;
}
.empty {
  margin-top: 16vh;
  text-align: center;
}
.empty-mark {
  color: var(--accent);
  filter: drop-shadow(0 0 10px rgba(242, 163, 60, 0.45));
  margin-bottom: 10px;
}
.empty h2 {
  margin: 0 0 6px;
  font-family: var(--font-mono);
  font-size: var(--text-lg);
  letter-spacing: 0.02em;
}
.empty p {
  margin: 0 0 18px;
}
.chips {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
}
.chips button {
  border-radius: var(--r-pill);
}
.wait {
  text-align: center;
}
.loading {
  padding-top: 14vh;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 12px;
}
.skeleton {
  height: 14px;
  border-radius: var(--r-pill);
  background: linear-gradient(
    90deg,
    var(--surface-1) 25%,
    var(--surface-3) 50%,
    var(--surface-1) 75%
  );
  background-size: 200% 100%;
  animation: shimmer 1.4s ease infinite;
}
@keyframes shimmer {
  from {
    background-position: 200% 0;
  }
  to {
    background-position: -200% 0;
  }
}
.banner {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 14px;
  padding: 10px 14px;
  border: 1px solid var(--line-strong);
  border-radius: var(--r-3);
  background: var(--surface-1);
  font-size: var(--text-md);
  color: var(--ink-2);
}
.banner[data-kind="detached"] {
  border-color: rgba(123, 163, 201, 0.4);
}
.banner[data-kind="stale"] {
  border-color: rgba(227, 195, 92, 0.4);
}
.banner[data-kind="detached"] > svg {
  color: var(--info);
}
.banner[data-kind="stale"] > svg {
  color: var(--warn);
}
.banner button {
  margin-left: auto;
  flex: none;
  font-size: var(--text-sm);
  padding: 4px 10px;
}
.jump {
  position: absolute;
  right: max(4%, 16px);
  bottom: 14px;
  z-index: var(--z-raised);
  padding: 7px;
  border-radius: 50%;
  background: var(--surface-2);
  border: 1px solid var(--line-strong);
  color: var(--ink-2);
  box-shadow: var(--shadow-1);
}
.jump:hover {
  color: var(--accent);
  border-color: var(--accent);
}
@media (max-width: 720px) {
  .transcript {
    padding: 20px 14px 16px;
  }
}
</style>
