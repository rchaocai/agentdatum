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
  color: var(--paper);
  border-radius: 12px 12px 2px 12px;
  padding: 8px 14px;
}
.bubble p {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
}
.row[data-ghost="yes"] .bubble {
  opacity: 0.55;
}
</style>
