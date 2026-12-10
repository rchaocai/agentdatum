<script setup lang="ts">
defineProps<{ state: "ok" | "bad" | "unknown"; title?: string }>();
</script>

<template>
  <span class="dot" :data-state="state" :title="title" />
</template>

<style scoped>
.dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  display: inline-block;
  flex: none;
}
.dot[data-state="ok"] {
  background: var(--ok);
  box-shadow: var(--glow-ok);
}
.dot[data-state="bad"] {
  background: var(--bad);
  box-shadow: var(--glow-bad);
}
.dot[data-state="unknown"] {
  background: var(--faint);
}
</style>
