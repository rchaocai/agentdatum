<script setup lang="ts">
import { RouterLink, RouterView } from "vue-router";

import AuthPanel from "@/components/AuthPanel.vue";
import { useAuthStore } from "@/stores/auth";

const auth = useAuthStore();
void auth.restore();

async function autoConnect(): Promise<void> {
  try {
    const { fetchMeta } = await import("@/api/client");
    auth.meta = await fetchMeta(auth.credential);
    auth.connected = "ok";
  } catch {
    auth.connected = "failed";
  }
}

// A credential fragment (`#k=…`) seeds the panel once and erases
// itself: a demo or bootstrap link can start a connected session
// without typing the key. The fragment never travels to the server,
// and it is gone from the address bar before anything renders.
const seeded = /#k=(.+)$/.exec(location.hash);
if (seeded) {
  auth.apiKey = decodeURIComponent(seeded[1]!);
  auth.persist();
  history.replaceState(null, "", location.pathname + location.search);
  // A seeded key should connect, not wait for a click: the link's
  // promise is "this session starts ready".
  void autoConnect();
} else if (auth.apiKey) {
  // The built-in demo key (temporary measure) also connects on open.
  void autoConnect();
}
</script>

<template>
  <header class="top">
    <h1>agentdatum <span>数据 Agent 控制台</span></h1>
    <nav class="tabs">
      <RouterLink :to="{ name: 'chat' }">对话</RouterLink>
      <RouterLink :to="{ name: 'mechanism', params: { view: 'compile' } }">机制视图</RouterLink>
    </nav>
    <AuthPanel />
  </header>
  <RouterView />
  <footer>
    本页是独立部署的前端工程，只经 HTTP API 调用 agentdatum 服务；凭据只保存在本页会话内，
    不写入服务端。四个机制视图只读，不改变会话状态；对话转录由服务端事件日志回放重建，
    不在本地另存副本。
  </footer>
</template>

<style scoped>
.top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}
.tabs {
  display: flex;
  gap: 8px;
  border: none;
  padding: 0;
  background: none;
}
.tabs a {
  color: var(--ink);
  text-decoration: none;
  padding: 4px 10px;
  border-radius: 6px;
}
.tabs a.router-link-active {
  background: var(--wash);
  font-weight: 600;
}
</style>
