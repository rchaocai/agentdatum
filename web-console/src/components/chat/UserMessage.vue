<script setup lang="ts">
defineProps<{ text: string; ghost?: boolean }>();
</script>

<template>
  <div class="row" :data-ghost="ghost ? 'yes' : 'no'">
    <div class="bubble">
      <p>{{ text }}</p>
    </div>
  </div>
</template>

<style scoped>
.row {
  display: flex;
  justify-content: flex-end;
  margin: 12px 0;
}
.bubble {
  max-width: 76%;
  background: var(--accent);
  color: var(--accent-ink);
  border-radius: 12px 12px 3px 12px;
  padding: 8px 14px;
  font-size: var(--text-md);
}
.bubble p {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
}
/* The optimistic echo is the question still in flight — dashed
   outline, not a faded copy of a delivered message. */
.row[data-ghost="yes"] .bubble {
  background: var(--surface-2);
  color: var(--ink-2);
  border: 1px dashed var(--line-strong);
}
</style>
