<script setup lang="ts">
import { computed, defineAsyncComponent } from "vue";
import { useRoute } from "vue-router";

// The four mechanism views, demoted from top-level tabs to a side
// panel: they are read-only projections of the same assembly, not a
// second product. Each stays its own lazy chunk exactly as before.
const VIEWS = {
  compile: {
    label: "语义编译",
    load: () => import("@/views/CompileView.vue"),
  },
  dry_plan: {
    label: "dry-plan",
    load: () => import("@/views/DryPlanView.vue"),
  },
  contract: {
    label: "契约与真值",
    load: () => import("@/views/ContractView.vue"),
  },
  trace: {
    label: "trace 回放",
    load: () => import("@/views/TraceView.vue"),
  },
  skills: {
    label: "技能库",
    load: () => import("@/views/SkillsView.vue"),
  },
} as const;

const route = useRoute();
const name = computed(() => {
  const raw = String(route.params.view ?? "compile");
  return raw in VIEWS ? (raw as keyof typeof VIEWS) : "compile";
});
const panel = computed(() => defineAsyncComponent(VIEWS[name.value].load));
</script>

<template>
  <div class="drawer">
    <aside>
      <p class="muted">机制视图</p>
      <RouterLink
        v-for="(view, key) in VIEWS"
        :key="key"
        :to="{ name: 'mechanism', params: { view: key } }"
        :data-active="key === name ? 'yes' : 'no'"
      >
        {{ view.label }}
      </RouterLink>
    </aside>
    <section class="panel">
      <component :is="panel" />
    </section>
  </div>
</template>

<style scoped>
.drawer {
  display: flex;
  height: calc(100vh - 53px);
  background: var(--wash);
}
aside {
  width: 180px;
  flex: none;
  border-right: 1px solid var(--line);
  background: var(--paper);
  padding: 12px 8px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
aside p {
  margin: 0 6px 6px;
}
aside a {
  padding: 6px 10px;
  border-radius: 6px;
  color: var(--ink);
  text-decoration: none;
  font-size: 13.5px;
}
aside a[data-active="yes"] {
  background: var(--wash);
  font-weight: 600;
}
.panel {
  flex: 1;
  overflow-y: auto;
  padding: 16px 22px;
}
@media (max-width: 720px) {
  .drawer {
    flex-direction: column;
    height: auto;
  }
  aside {
    width: auto;
    flex-direction: row;
    flex-wrap: wrap;
    border-right: none;
    border-bottom: 1px solid var(--line);
  }
}
</style>
