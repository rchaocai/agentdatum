<script setup lang="ts">
import { ref } from "vue";

import Icon from "./Icon.vue";

const props = defineProps<{ text: string; label?: string }>();
const state = ref<"idle" | "copied">("idle");
let timer: ReturnType<typeof setTimeout> | undefined;

async function copy(): Promise<void> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(props.text);
    } else {
      const ta = document.createElement("textarea");
      ta.value = props.text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
    }
    state.value = "copied";
    clearTimeout(timer);
    timer = setTimeout(() => {
      state.value = "idle";
    }, 1500);
  } catch {
    // Clipboard unavailable (permissions, insecure origin) — stay quiet.
  }
}
</script>

<template>
  <button
    class="copy"
    type="button"
    :data-state="state"
    :title="label ?? '复制'"
    :aria-label="label ?? '复制'"
    @click="copy"
  >
    <Icon :name="state === 'copied' ? 'check' : 'copy'" :size="13" />
    <span v-if="state === 'copied'" class="copied">已复制</span>
  </button>
</template>

<style scoped>
.copy {
  padding: 3px 6px;
  border: 1px solid var(--line);
  background: transparent;
  color: var(--muted);
  border-radius: var(--r-1);
  font-size: var(--text-xs);
}
.copy:hover {
  color: var(--ink);
  border-color: var(--line-strong);
  background: var(--surface-2);
}
.copy[data-state="copied"] {
  color: var(--ok);
  border-color: var(--ok);
}
.copied {
  color: inherit;
}
</style>
