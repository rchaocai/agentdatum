<script setup lang="ts">
import { computed } from "vue";

import { renderMarkdown } from "@/chat/markdown";

const props = defineProps<{ text: string }>();
const html = computed(() => renderMarkdown(props.text));
</script>

<template>
  <!-- markdown-it runs with html:false, so the answer's markup cannot
       carry script or injected elements into the page. -->
  <div class="md" v-html="html" />
</template>

<style scoped>
.md :deep(p) {
  margin: 0 0 8px;
}
.md :deep(p:last-child) {
  margin-bottom: 0;
}
.md :deep(ul),
.md :deep(ol) {
  margin: 0 0 8px;
  padding-left: 22px;
}
.md :deep(code) {
  font: 12.5px ui-monospace, Menlo, monospace;
}
.md :deep(pre) {
  background: var(--paper);
  border: 1px solid var(--line);
  border-radius: 4px;
  padding: 8px 10px;
  overflow: auto;
  font: 12.5px/1.5 ui-monospace, Menlo, monospace;
}
.md :deep(table) {
  border-collapse: collapse;
}
.md :deep(th),
.md :deep(td) {
  border: 1px solid var(--line);
  padding: 2px 8px;
}
</style>
