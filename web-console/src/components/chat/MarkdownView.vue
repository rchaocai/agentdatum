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
.md {
  font-size: var(--text-base);
  line-height: var(--lh-base);
}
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
.md :deep(a) {
  color: var(--accent);
  text-decoration-color: rgba(242, 163, 60, 0.4);
  text-underline-offset: 2px;
}
.md :deep(a:hover) {
  text-decoration-color: var(--accent);
}
.md :deep(code) {
  font-family: var(--font-mono);
  font-size: 0.92em;
}
.md :deep(pre) {
  background: var(--surface-1);
  border: 1px solid var(--line);
  border-radius: var(--r-2);
  padding: 8px 10px;
  overflow: auto;
  font: var(--text-sm)/1.55 var(--font-mono);
}
.md :deep(pre code) {
  background: none;
  padding: 0;
}
.md :deep(table) {
  border-collapse: collapse;
  font-size: var(--text-sm);
}
.md :deep(th),
.md :deep(td) {
  border: 1px solid var(--line);
  padding: 3px 9px;
}
.md :deep(th) {
  background: var(--surface-2);
}
.md :deep(blockquote) {
  margin: 0 0 8px;
  padding: 2px 12px;
  border-left: 2px solid var(--line-strong);
  color: var(--ink-2);
}
</style>
