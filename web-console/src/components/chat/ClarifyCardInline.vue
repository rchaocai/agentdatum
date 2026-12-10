<script setup lang="ts">
import Icon from "@/ui/Icon.vue";

defineProps<{ options: { label: string; value: string }[]; busy: boolean }>();
defineEmits<{ pick: [option: { label: string; value: string }] }>();
</script>

<template>
  <aside class="clarify">
    <header><Icon name="info" :size="14" /><strong>需要澄清</strong></header>
    <div class="options">
      <button
        v-for="option in options"
        :key="option.value"
        class="secondary"
        :disabled="busy"
        :title="busy ? '本轮仍在处理，稍等片刻' : undefined"
        @click="$emit('pick', option)"
      >
        {{ option.label }}
      </button>
    </div>
  </aside>
</template>

<style scoped>
.clarify {
  border: 1px solid rgba(242, 163, 60, 0.45);
  border-radius: var(--r-3);
  background: var(--surface-1);
  padding: 10px 14px;
  margin: 8px 0;
  max-width: 560px;
}
header {
  display: flex;
  align-items: center;
  gap: 7px;
  font-size: var(--text-md);
}
header svg {
  color: var(--accent);
}
.options {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 10px;
}
.options button {
  border-radius: var(--r-pill);
  font-size: var(--text-sm);
}
</style>
