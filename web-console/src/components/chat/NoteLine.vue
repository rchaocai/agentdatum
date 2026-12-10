<script setup lang="ts">
import { computed } from "vue";

import Icon from "@/ui/Icon.vue";
import type { IconName } from "@/ui/icons";
import type { NoteBlock } from "@/chat/types";

const props = defineProps<{ note: NoteBlock }>();

const ICON = computed<IconName>(() =>
  props.note.level === "info" ? "info" : "alert",
);
</script>

<template>
  <p class="note" :data-level="note.level">
    <Icon :name="ICON" :size="13" class="mark" />
    <span>{{ note.text }}</span>
  </p>
</template>

<style scoped>
.note {
  margin: 4px 0;
  padding: 7px 12px;
  border-radius: var(--r-2);
  font-size: var(--text-md);
  display: flex;
  gap: 8px;
  align-items: baseline;
  background: var(--surface-2);
  color: var(--ink-2);
  border: 1px solid var(--line);
  border-left: 2px solid var(--info);
}
.note .mark {
  flex: none;
  color: var(--info);
}
.note[data-level="warn"] {
  background: rgba(227, 195, 92, 0.08);
  color: var(--warn);
  border-color: rgba(227, 195, 92, 0.25);
  border-left-color: var(--warn);
}
.note[data-level="warn"] .mark {
  color: var(--warn);
}
.note[data-level="bad"] {
  background: rgba(224, 93, 93, 0.08);
  color: var(--bad);
  border-color: rgba(224, 93, 93, 0.3);
  border-left-color: var(--bad);
}
.note[data-level="bad"] .mark {
  color: var(--bad);
}
</style>
