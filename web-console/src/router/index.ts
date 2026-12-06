import { createRouter, createWebHistory } from "vue-router";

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
