import { beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";

import { useHistoryStore } from "./history";

const storage = new Map<string, string>();

beforeEach(() => {
  setActivePinia(createPinia());
  storage.clear();
  vi.stubGlobal("localStorage", {
    getItem: (key: string) => storage.get(key) ?? null,
    setItem: (key: string, value: string) => void storage.set(key, value),
    removeItem: (key: string) => void storage.delete(key),
  });
});

describe("history store", () => {
  it("upserts new sessions newest-first and sets the title once", () => {
    const history = useHistoryStore();
    history.upsert("s1", "按支付渠道统计已支付订单数。", null);
    history.upsert("s2", "订单表有哪些列？", null);
    history.upsert("s1", "再按城市拆分。", "answered"); // follow-up: same id
    expect(history.sessions.map((s) => s.id)).toEqual(["s1", "s2"]);
    expect(history.sessions[0]!.title).toBe("按支付渠道统计已支付订单数。"); // unchanged
    expect(history.sessions[0]!.stopped).toBe("answered");
  });

  it("truncates long titles and caps the list at 50", () => {
    const history = useHistoryStore();
    for (let i = 0; i < 55; i += 1) history.upsert(`s${i}`, "问".repeat(100), null);
    expect(history.sessions).toHaveLength(50);
    expect(history.sessions[0]!.title.length).toBeLessThanOrEqual(41);
    expect(history.sessions[0]!.title.endsWith("…")).toBe(true);
  });

  it("drops corrupt storage instead of failing", () => {
    storage.set("agentdatum.console.sessions", "{not json");
    const history = useHistoryStore();
    expect(history.sessions).toEqual([]);
  });

  it("forgets a session", () => {
    const history = useHistoryStore();
    history.upsert("s1", "q", null);
    history.forget("s1");
    expect(history.sessions).toEqual([]);
  });
});
