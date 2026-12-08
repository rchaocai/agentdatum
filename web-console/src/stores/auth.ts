import { defineStore } from "pinia";
import { ref, computed } from "vue";

import type { MetaInfo } from "@/api/types";

// Credentials live in sessionStorage (cleared with the tab, not
// persisted to disk) — a console that remembered a key in localStorage
// would outlive the operator's intent. Same key as before the split,
// so a saved credential survives the upgrade.
const KEY_STORAGE = "agentdatum.console.credential";

// Temporary demo measure: the serving key ships with the console so
// a demo session opens connected without typing anything. Remove
// before wider distribution.
const DEMO_API_KEY = "9f7e14940a1d55e2f970dcf306e04fe48248fe8f";

export const useAuthStore = defineStore("auth", () => {
  const apiKey = ref(DEMO_API_KEY);
  const bearer = ref("");
  const connected = ref<"unknown" | "ok" | "failed">("unknown");
  const meta = ref<MetaInfo | null>(null);

  const credential = computed(() => ({ apiKey: apiKey.value, bearer: bearer.value }));

  function restore(): void {
    const raw = sessionStorage.getItem(KEY_STORAGE);
    if (!raw) return;
    try {
      const saved = JSON.parse(raw) as { apiKey?: string; bearer?: string };
      apiKey.value = saved.apiKey ?? "";
      bearer.value = saved.bearer ?? "";
    } catch {
      sessionStorage.removeItem(KEY_STORAGE);
    }
  }

  function persist(): void {
    sessionStorage.setItem(
      KEY_STORAGE,
      JSON.stringify({ apiKey: apiKey.value, bearer: bearer.value }),
    );
  }

  return { apiKey, bearer, connected, meta, credential, restore, persist };
});
