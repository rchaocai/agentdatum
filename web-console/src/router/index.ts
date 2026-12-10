import { createRouter, createWebHistory } from "vue-router";

import { MECHANISM_VIEWS, mechanismViewKey } from "@/ui/labels";

export const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: "/", redirect: { name: "chat" } },
    {
      path: "/c",
      name: "chat",
      component: () => import("@/views/ChatView.vue"),
    },
    {
      path: "/c/:id",
      name: "chat-id",
      component: () => import("@/views/ChatView.vue"),
    },
    {
      path: "/m/:view",
      name: "mechanism",
      component: () => import("@/views/MechanismDrawer.vue"),
    },
    // The old tab paths still resolve — a bookmark should not rot.
    { path: "/compile", redirect: { name: "mechanism", params: { view: "compile" } } },
    { path: "/dry-plan", redirect: { name: "mechanism", params: { view: "dry_plan" } } },
    { path: "/contract", redirect: { name: "mechanism", params: { view: "contract" } } },
    { path: "/trace", redirect: { name: "mechanism", params: { view: "trace" } } },
  ],
});

const TITLE_BASE = "agentdatum 控制台";

router.afterEach((to) => {
  if (to.name === "chat-id" && typeof to.params.id === "string" && to.params.id) {
    document.title = `会话 ${to.params.id.slice(0, 8)} · ${TITLE_BASE}`;
  } else if (to.name === "chat") {
    document.title = `对话 · ${TITLE_BASE}`;
  } else if (to.name === "mechanism") {
    const view = mechanismViewKey(
      typeof to.params.view === "string" ? to.params.view : undefined,
    );
    document.title = `${MECHANISM_VIEWS[view].label} · ${TITLE_BASE}`;
  } else {
    document.title = TITLE_BASE;
  }
});
