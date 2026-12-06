import { defineStore } from "pinia";
import { ref } from "vue";

// The session rail's data: which sessions this browser has talked to.
// Deliberately only ids, titles and stop states — never credentials,
// never conversation content. The transcript itself is re-derived from
// the service's own event log on replay; a local copy would be a
// second source of truth that drifts.
const KEY_STORAGE = "agentdatum.console.sessions";
const CAP = 50;
const TITLE_CAP = 40;

export interface SessionMeta {
  id: string;
  title: string;
  at: number;
  stopped: string | null;
}

function truncate(title: string): string {
  const clean = title.trim().replace(/\s+/g, " ");
  return clean.length > TITLE_CAP ? `${clean.slice(0, TITLE_CAP)}…` : clean;
}

function readAll(): SessionMeta[] {
  try {
    const parsed = JSON.parse(localStorage.getItem(KEY_STORAGE) ?? "[]");
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(
      (entry): entry is SessionMeta =>
        typeof entry?.id === "string" && entry.id.length > 0,
    );
  } catch {
    return []; // corrupt JSON is dropped, not fatal — the rail starts empty
  }
}

function writeAll(sessions: SessionMeta[]): void {
  localStorage.setItem(KEY_STORAGE, JSON.stringify(sessions.slice(0, CAP)));
}

export const useHistoryStore = defineStore("history", () => {
  const sessions = ref<SessionMeta[]>(readAll());

  // Upsert by id; the title is set once, from the first question — a
  // follow-up changing the title would make the rail entry a moving
  // target under the operator's cursor. Array position is the recency
  // order (a touched session moves to the front); timestamps with the
  // same millisecond would make a sort lie about which came last.
  function upsert(id: string, title: string, stopped: string | null): void {
    const existing = sessions.value.find((entry) => entry.id === id);
    if (existing) {
      existing.stopped = stopped ?? existing.stopped;
      existing.at = Date.now();
      sessions.value = [existing, ...sessions.value.filter((entry) => entry.id !== id)];
    } else {
      sessions.value = [{ id, title: truncate(title), at: Date.now(), stopped }, ...sessions.value];
    }
    sessions.value = sessions.value.slice(0, CAP);
    writeAll(sessions.value);
  }

  function forget(id: string): void {
    sessions.value = sessions.value.filter((entry) => entry.id !== id);
    writeAll(sessions.value);
  }

  return { sessions, upsert, forget };
});
