<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";

const open = defineModel<boolean>("open", { default: false });
const props = defineProps<{
  align?: "left" | "right";
  dir?: "up" | "down";
  width?: number;
}>();

const host = ref<HTMLElement | null>(null);
const panel = ref<HTMLElement | null>(null);
let restoreFocus: HTMLElement | null = null;

function onDocPointer(e: PointerEvent): void {
  if (!open.value) return;
  const target = e.target as Node;
  if (host.value?.contains(target)) return;
  open.value = false;
}

function onDocKey(e: KeyboardEvent): void {
  if (open.value && e.key === "Escape") {
    e.stopPropagation();
    open.value = false;
  }
}

watch(open, async (isOpen) => {
  if (isOpen) {
    restoreFocus = document.activeElement as HTMLElement | null;
    await nextTick();
    panel.value?.focus();
  } else if (restoreFocus && restoreFocus.isConnected) {
    restoreFocus.focus();
    restoreFocus = null;
  }
});

onMounted(() => {
  document.addEventListener("pointerdown", onDocPointer, true);
  document.addEventListener("keydown", onDocKey);
});

onBeforeUnmount(() => {
  document.removeEventListener("pointerdown", onDocPointer, true);
  document.removeEventListener("keydown", onDocKey);
});
</script>

<template>
  <span ref="host" class="pop-host">
    <slot name="trigger" :open="open" :toggle="() => (open = !open)" />
    <div
      v-if="open"
      ref="panel"
      class="pop-panel"
      role="dialog"
      tabindex="-1"
      :data-dir="props.dir ?? 'down'"
      :data-align="props.align ?? 'left'"
      :style="props.width ? { width: `${props.width}px` } : undefined"
    >
      <slot />
    </div>
  </span>
</template>

<style scoped>
.pop-host {
  position: relative;
  display: inline-flex;
}
.pop-panel {
  position: absolute;
  z-index: var(--z-popover);
  min-width: 220px;
  max-width: min(400px, calc(100vw - 24px));
  background: var(--surface-2);
  border: 1px solid var(--line-strong);
  border-radius: var(--r-3);
  box-shadow: var(--shadow-2);
  padding: var(--sp-4);
  text-align: left;
}
.pop-panel:focus {
  outline: none;
}
.pop-panel[data-dir="down"] {
  top: calc(100% + 6px);
}
.pop-panel[data-dir="up"] {
  bottom: calc(100% + 6px);
}
.pop-panel[data-align="right"] {
  right: 0;
}
.pop-panel[data-align="left"] {
  left: 0;
}
</style>
