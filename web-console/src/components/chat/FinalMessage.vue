<script setup lang="ts">
import { computed } from "vue";

import type { FinalBlock } from "@/chat/types";
import { useTypewriter } from "@/composables/useTypewriter";
import { stopLabel } from "@/ui/labels";
import CopyButton from "@/ui/CopyButton.vue";
import MarkdownView from "./MarkdownView.vue";
import ResultTables from "@/components/ResultTables.vue";

const props = defineProps<{ block: FinalBlock }>();

// A live result (typed=false) animates once; everything replayed or
// already animated renders whole. Clicking the answer skips to the
// end — the effect never holds the reader hostage, and reduced-motion
// users never see it at all.
const reducedMotion =
  typeof window !== "undefined" &&
  window.matchMedia("(prefers-reduced-motion: reduce)").matches;
const animate = computed(
  () => !props.block.typed && props.block.text.length > 0 && !reducedMotion,
);
const { text, done, skip } = useTypewriter(props.block.text, animate.value);

function onClick(): void {
  if (done.value) return;
  // Selecting text must not snap the animation; only a deliberate
  // click on unselected content skips.
  const selection = window.getSelection();
  if (selection && selection.toString().length > 0) return;
  skip();
}

const usage = computed(() =>
  props.block.usage
    ? `${props.block.usage.input_tokens} in / ${props.block.usage.output_tokens} out`
    : "",
);
</script>

<template>
  <article class="final" :data-typing="!done ? 'yes' : 'no'" @click="onClick">
    <template v-if="!done">
      <p class="typing">{{ text }}<span class="caret">▍</span></p>
      <p class="hint muted">点击跳过动画</p>
    </template>
    <template v-else>
      <div class="answer-head">
        <MarkdownView :text="block.text" />
        <CopyButton :text="block.text" label="复制回答" />
      </div>
    </template>
    <p v-if="usage" class="meta muted mono" :title="block.stopped ?? ''">
      {{ stopLabel(block.stopped) }}<template v-if="usage"> · {{ usage }}</template>
    </p>
    <ResultTables v-if="block.tables.length || usage" :tables="block.tables" />
    <!-- Older logs predate the result_tables event, and a clarifying
         question never had sheets to lose. Say so plainly instead of
         rendering an empty chart shell. -->
    <p v-else-if="block.text && block.stopped !== 'needs_clarification'" class="meta muted">
      该轮次没有记录结果表
    </p>
  </article>
</template>

<style scoped>
.final {
  margin: 2px 0 10px;
}
.final[data-typing="yes"] {
  cursor: pointer;
}
.typing {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
  font-size: var(--text-base);
  line-height: var(--lh-base);
}
.caret {
  animation: blink 0.9s steps(1) infinite;
  color: var(--accent);
}
.hint {
  margin: 4px 0 0;
  font-size: var(--text-xs);
  color: var(--faint);
}
.answer-head {
  position: relative;
}
.answer-head :deep(.copy) {
  position: absolute;
  top: -4px;
  right: 0;
  opacity: 0;
  transition: opacity 0.15s ease;
}
.final:hover .answer-head :deep(.copy),
.answer-head :deep(.copy):focus-visible {
  opacity: 1;
}
.meta {
  margin: 6px 0 8px;
  font-size: var(--text-xs);
}
@keyframes blink {
  50% {
    opacity: 0;
  }
}
</style>
