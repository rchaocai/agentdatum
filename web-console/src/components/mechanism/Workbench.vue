<script setup lang="ts">
import Icon from "@/ui/Icon.vue";

defineProps<{
  title: string;
  hint?: string;
  busy?: boolean;
  error?: string;
}>();
</script>

<template>
  <div class="workbench" :data-busy="busy ? 'yes' : 'no'">
    <header class="head">
      <div class="title-block">
        <h2>{{ title }}</h2>
        <span v-if="hint" class="muted">{{ hint }}</span>
      </div>
      <span class="badges">
        <span v-if="busy" class="busy">
          <span class="spinner" aria-hidden="true" /> 执行中…
        </span>
        <span class="readonly">只读 · 不改变会话状态</span>
      </span>
    </header>
    <div v-if="$slots.default" class="controls">
      <slot />
    </div>
    <p v-if="error" class="wb-error">
      <Icon name="alert" :size="13" />
      <span>{{ error }}</span>
    </p>
    <div class="outputs">
      <slot name="outputs" />
    </div>
  </div>
</template>

<style scoped>
.workbench {
  max-width: 1100px;
}
.head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 16px;
  flex-wrap: wrap;
}
.title-block {
  display: flex;
  align-items: baseline;
  gap: 12px;
  flex-wrap: wrap;
}
h2 {
  margin: 0;
  font-family: var(--font-mono);
  font-size: var(--text-lg);
  font-weight: 600;
  letter-spacing: 0.02em;
}
.badges {
  display: inline-flex;
  gap: 8px;
  align-items: center;
}
.readonly {
  font-size: var(--text-xs);
  color: var(--faint);
  border: 1px solid var(--line);
  border-radius: var(--r-pill);
  padding: 2px 9px;
  white-space: nowrap;
}
.busy {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--accent);
  font-size: var(--text-sm);
}
.spinner {
  width: 11px;
  height: 11px;
  border: 2px solid var(--line);
  border-top-color: var(--accent);
  border-radius: 50%;
  animation: spin 0.9s linear infinite;
  flex: none;
}
.wb-error {
  display: flex;
  align-items: center;
  gap: 8px;
  color: var(--bad);
  font-size: var(--text-md);
  background: rgba(224, 93, 93, 0.08);
  border: 1px solid rgba(224, 93, 93, 0.3);
  border-radius: var(--r-2);
  padding: 8px 12px;
  margin: 0 0 12px;
}
.outputs :slotted(h3) {
  font-size: var(--text-md);
  color: var(--ink-2);
  font-weight: 600;
  margin: 18px 0 8px;
}
.outputs :slotted(h3:first-child) {
  margin-top: 4px;
}
@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}
</style>
