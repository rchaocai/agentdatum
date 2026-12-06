<script setup lang="ts">
defineProps<{ options: { label: string; value: string }[]; busy: boolean }>();
defineEmits<{ pick: [option: { label: string; value: string }] }>();
</script>

<template>
  <aside class="clarify">
    <strong>需要澄清</strong>
    <div class="options">
      <button
        v-for="option in options"
        :key="option.value"
        class="secondary"
        :disabled="busy"
        @click="$emit('pick', option)"
      >
        {{ option.label }}
      </button>
    </div>
  </aside>
</template>

<style scoped>
.clarify {
  border: 1px solid var(--accent);
  border-radius: 8px;
  background: var(--paper);
  padding: 10px 14px;
  margin: 8px 0;
  max-width: 560px;
}
.options {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 8px;
}
</style>
