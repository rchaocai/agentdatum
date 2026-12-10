<script setup lang="ts">
import { computed, defineAsyncComponent } from "vue";
import { useRoute } from "vue-router";

import { MECHANISM_VIEWS, mechanismViewKey } from "@/ui/labels";
import type { IconName } from "@/ui/icons";
import Icon from "@/ui/Icon.vue";

// The five mechanism views: read-only projections of the same
// assembly, not a second product. Each stays its own lazy chunk
// exactly as before; the registry (labels, icons, loaders) lives in
// ui/labels.ts so nav, titles and this rail share one source.
const route = useRoute();
const name = computed(() =>
  mechanismViewKey(
    typeof route.params.view === "string" ? route.params.view : undefined,
  ),
);
const panel = computed(() => defineAsyncComponent(MECHANISM_VIEWS[name.value].load));
</script>

<template>
  <div class="drawer">
    <aside>
      <p class="rail-label">机制视图</p>
      <RouterLink
        v-for="(view, key) in MECHANISM_VIEWS"
        :key="key"
        :to="{ name: 'mechanism', params: { view: key } }"
        :data-active="key === name ? 'yes' : 'no'"
      >
        <Icon :name="view.icon as IconName" :size="14" />
        <span>{{ view.label }}</span>
      </RouterLink>
    </aside>
    <section class="panel">
      <component :is="panel" />
    </section>
  </div>
</template>

<style scoped>
.drawer {
  flex: 1;
  min-height: 0;
  display: flex;
}
aside {
  width: 190px;
  flex: none;
  border-right: 1px solid var(--line);
  background: var(--surface-1);
  padding: 14px 8px;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.rail-label {
  margin: 0 8px 8px;
  font-size: var(--text-xs);
  color: var(--faint);
  text-transform: uppercase;
  letter-spacing: 0.08em;
}
aside a {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 7px 10px;
  border-radius: var(--r-2);
  border-left: 2px solid transparent;
  color: var(--ink-2);
  text-decoration: none;
  font-size: var(--text-md);
  transition: background 0.15s ease, color 0.15s ease;
}
aside a:hover {
  background: var(--surface-2);
  color: var(--ink);
}
aside a[data-active="yes"] {
  background: var(--accent-dim);
  border-left-color: var(--accent);
  color: var(--accent);
}
.panel {
  flex: 1;
  overflow-y: auto;
  padding: 20px 24px 28px;
  min-width: 0;
}
@media (max-width: 720px) {
  .drawer {
    flex-direction: column;
  }
  aside {
    width: auto;
    flex-direction: row;
    overflow-x: auto;
    border-right: none;
    border-bottom: 1px solid var(--line);
    padding: 8px 12px;
  }
  .rail-label {
    display: none;
  }
  aside a {
    white-space: nowrap;
    border-left: none;
  }
  aside a[data-active="yes"] {
    border-bottom: 2px solid var(--accent);
  }
  .panel {
    padding: 16px 14px 24px;
  }
}
</style>
