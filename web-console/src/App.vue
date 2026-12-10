<script setup lang="ts">
import { RouterLink, RouterView, useRoute } from "vue-router";

import AuthPanel from "@/components/AuthPanel.vue";
import Icon from "@/ui/Icon.vue";
import Popover from "@/ui/Popover.vue";
import { useAuthStore } from "@/stores/auth";

const auth = useAuthStore();
const route = useRoute();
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
  <div class="app">
    <header class="app-header">
      <RouterLink class="brand" :to="{ name: 'chat' }">
        <Icon name="diamond" :size="14" class="brand-mark" />
        <span class="brand-name">agentdatum</span>
        <span class="brand-sub">数据 Agent 控制台</span>
      </RouterLink>
      <nav class="nav">
        <RouterLink
          :to="{ name: 'chat' }"
          :data-active="route.name === 'chat' || route.name === 'chat-id' ? 'yes' : 'no'"
        >对话</RouterLink>
        <RouterLink
          :to="{ name: 'mechanism', params: { view: 'compile' } }"
          :data-active="route.name === 'mechanism' ? 'yes' : 'no'"
        >机制视图</RouterLink>
      </nav>
      <AuthPanel />
    </header>
    <main class="app-main">
      <RouterView />
    </main>
    <footer class="app-footer">
      <span class="footer-line">
        独立部署前端 · 凭据仅存本页会话 · 机制视图只读 · 转录由服务端事件日志重建
      </span>
      <Popover dir="up" align="left">
        <template #trigger="{ open, toggle }">
          <button
            class="footer-more"
            type="button"
            :data-open="open ? 'yes' : 'no'"
            @click="toggle"
          >详情</button>
        </template>
        <p class="footer-detail">
          本页是独立部署的前端工程，只经 HTTP API 调用 agentdatum 服务；凭据只保存在本页会话内，
          不写入服务端。机制视图只读，不改变会话状态；对话转录由服务端事件日志回放重建，
          不在本地另存副本。
        </p>
      </Popover>
    </footer>
  </div>
</template>

<style scoped>
.app {
  height: 100dvh;
  display: flex;
  flex-direction: column;
}
.app-header {
  flex: none;
  height: 52px;
  display: flex;
  align-items: center;
  gap: var(--sp-5);
  padding: 0 var(--sp-5);
  background: var(--surface-1);
  border-bottom: 1px solid var(--line);
}
.brand {
  display: flex;
  align-items: center;
  gap: 8px;
  text-decoration: none;
  white-space: nowrap;
}
.brand-mark {
  color: var(--accent);
  filter: drop-shadow(0 0 6px rgba(242, 163, 60, 0.5));
}
.brand-name {
  font-family: var(--font-mono);
  font-weight: 600;
  font-size: 15px;
  letter-spacing: 0.02em;
  color: var(--ink);
}
.brand-sub {
  color: var(--muted);
  font-size: var(--text-sm);
}
.nav {
  display: flex;
  gap: 2px;
}
.nav a {
  color: var(--ink-2);
  text-decoration: none;
  font-size: var(--text-md);
  padding: 5px 12px;
  border-radius: var(--r-2);
  transition: color 0.15s ease, background 0.15s ease;
}
.nav a:hover {
  color: var(--ink);
  background: var(--surface-2);
}
.nav a[data-active="yes"] {
  color: var(--accent);
  background: var(--accent-dim);
}
.app-main {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
}
.app-footer {
  flex: none;
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  padding: 5px var(--sp-5);
  border-top: 1px solid var(--line);
  color: var(--faint);
  font-size: var(--text-xs);
  background: var(--surface-1);
}
.footer-line {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.footer-more {
  border: none;
  background: none;
  padding: 2px 6px;
  color: var(--muted);
  font-size: var(--text-xs);
}
.footer-more:hover {
  color: var(--ink);
  background: var(--surface-2);
}
.footer-more[data-open="yes"] {
  color: var(--accent);
}
.footer-detail {
  margin: 0;
  color: var(--ink-2);
  font-size: var(--text-sm);
  line-height: var(--lh-base);
}
@media (max-width: 720px) {
  .app-header {
    gap: var(--sp-3);
    padding: 0 var(--sp-3);
  }
  .brand-sub {
    display: none;
  }
  .footer-line {
    display: none;
  }
  .app-footer {
    justify-content: flex-end;
  }
}
</style>
