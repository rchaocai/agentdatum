<script setup lang="ts">
import { computed } from "vue";

import type { FinalBlock } from "@/chat/types";
import { useTypewriter } from "@/composables/useTypewriter";
import MarkdownView from "./MarkdownView.vue";
import ResultTables from "@/components/ResultTables.vue";

const props = defineProps<{ block: FinalBlock }>();

// A live result (typed=false) animates once; everything replayed or
// already animated renders whole. Clicking the answer skips to the
// end — the effect never holds the reader hostage.
const animate = computed(() => !props.block.typed && props.block.text.length > 0);
const { text, done, skip } = useTypewriter(props.block.text, animate.value);

const usage = computed(() =>
  props.block.usage
    ? `${props.block.usage.input_tokens} in / ${props.block.usage.output_tokens} out`
    : "",
);
</script>

<template>
  <article class="final" @click="skip">
    <p v-if="!done" class="typing">{{ text }}<span class="caret">▍</span></p>
    <MarkdownView v-else :text="block.text" />
    <p v-if="usage" class="meta muted">{{ block.stopped }} · {{ usage }}</p>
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
  cursor: default;
}
.typing {
  margin: 0 0 8px;
  white-space: pre-wrap;
  word-break: break-word;
}
.caret {
  animation: blink 0.9s steps(1) infinite;
  color: var(--accent);
}
.meta {
  margin: 2px 0 8px;
}
@keyframes blink {
  50% {
    opacity: 0;
  }
}
</style>
