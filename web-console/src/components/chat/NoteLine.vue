<script setup lang="ts">
import type { NoteBlock } from "@/chat/types";

defineProps<{ note: NoteBlock }>();
</script>

<template>
  <p class="note" :data-level="note.level">{{ note.text }}</p>
</template>

<style scoped>
.note {
  margin: 4px 0;
  padding: 5px 10px;
  border-radius: 6px;
  font-size: 13px;
  border: 1px solid var(--line);
  background: var(--paper);
}
.note[data-level="warn"] {
  color: var(--warn);
}
.note[data-level="bad"] {
  color: var(--bad);
}
</style>
