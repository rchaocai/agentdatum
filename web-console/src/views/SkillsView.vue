<script setup lang="ts">
import { onMounted, ref } from "vue";

import { fetchSkill, fetchSkills } from "@/api/client";
import type { SkillInfo } from "@/api/types";
import { useAuthStore } from "@/stores/auth";

const auth = useAuthStore();
const skills = ref<SkillInfo[]>([]);
const detail = ref<SkillInfo | null>(null);
const loading = ref("");
const error = ref("");

onMounted(async () => {
  error.value = "";
  try {
    const { fetchMeta } = await import("@/api/client");
    if (!auth.meta) auth.meta = await fetchMeta(auth.credential);
    const listing = await fetchSkills(auth.credential);
    skills.value = listing.skills;
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc);
  }
});

async function load(skill: SkillInfo): Promise<void> {
  error.value = "";
  loading.value = skill.name;
  try {
    detail.value = await fetchSkill(skill.name, auth.credential);
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc);
  } finally {
    loading.value = "";
  }
}
</script>

<template>
  <p class="muted">
    技能是写在 SKILL.md 里的正文流程，模型经 use_skill 工具按名加载后执行；
    标注 fork 的技能在子代理内运行，主线只收结果包。这里展示服务端登记的
    技能库，点「加载正文」查看流程原文。
  </p>
  <p v-if="error" class="bad">{{ error }}</p>
  <p v-else-if="!skills.length" class="muted">
    当前形态的工具面没有装配 use_skill，服务端没有暴露技能库。
  </p>
  <div v-else class="list">
    <section v-for="skill in skills" :key="skill.name" class="card">
      <header>
        <strong>{{ skill.name }}</strong>
        <span class="mode" :data-mode="skill.mode">
          {{ skill.mode === "fork" ? "子代理执行" : "主线执行" }}
        </span>
        <button @click="load(skill)">
          {{ loading === skill.name ? "加载中…" : "加载正文" }}
        </button>
      </header>
      <p class="desc">{{ skill.description }}</p>
      <p v-if="skill.when_to_use" class="when">适用：{{ skill.when_to_use }}</p>
      <p v-if="skill.references?.length" class="refs">
        参考文件：{{ skill.references.join("、") }}
      </p>
      <pre v-if="detail?.name === skill.name" class="out">{{ detail.body }}</pre>
    </section>
  </div>
</template>

<style scoped>
.muted {
  color: var(--muted);
  font-size: 13px;
}
.list {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.card {
  background: var(--paper);
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 12px 16px;
}
header {
  display: flex;
  align-items: center;
  gap: 10px;
}
.mode {
  font-size: 12px;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--wash);
}
.mode[data-mode="fork"] {
  color: var(--accent, #2563eb);
}
button {
  margin-left: auto;
}
.desc,
.when,
.refs {
  margin: 6px 0 0;
  font-size: 13.5px;
}
.when,
.refs {
  color: var(--muted);
}
.out {
  margin-top: 10px;
  padding: 12px;
  background: var(--wash);
  border-radius: 6px;
  white-space: pre-wrap;
  font-size: 12.5px;
}
.bad {
  color: var(--bad);
}
</style>
