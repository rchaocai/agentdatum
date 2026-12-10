<script setup lang="ts">
import { onMounted, ref } from "vue";

import { fetchMeta, fetchSkill, fetchSkills } from "@/api/client";
import type { SkillInfo } from "@/api/types";
import { useAuthStore } from "@/stores/auth";
import CopyButton from "@/ui/CopyButton.vue";
import Icon from "@/ui/Icon.vue";
import Workbench from "@/components/mechanism/Workbench.vue";

const auth = useAuthStore();
const skills = ref<SkillInfo[]>([]);
const detail = ref<SkillInfo | null>(null);
const loading = ref("");
const loadingList = ref(false);
const error = ref("");

async function refresh(): Promise<void> {
  if (loadingList.value) return;
  loadingList.value = true;
  error.value = "";
  try {
    if (!auth.meta) auth.meta = await fetchMeta(auth.credential);
    const listing = await fetchSkills(auth.credential);
    skills.value = listing.skills;
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc);
  } finally {
    loadingList.value = false;
  }
}

onMounted(refresh);

async function load(skill: SkillInfo): Promise<void> {
  if (loading.value) return;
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
  <Workbench
    title="技能库"
    hint="SKILL.md 正文流程，模型经 use_skill 按名加载执行"
    :busy="loadingList"
    :error="error"
  >
    <button class="secondary refresh" type="button" :disabled="loadingList" @click="refresh">
      <Icon name="refresh" :size="13" /> 刷新清单
    </button>
    <template #outputs>
      <p v-if="!skills.length && !loadingList" class="muted">
        当前形态的工具面没有装配 use_skill，服务端没有暴露技能库。
      </p>
      <div v-else class="list">
        <p class="muted intro">
          技能是写在 SKILL.md 里的正文流程，模型经 use_skill 工具按名加载后执行；
          标注 fork 的技能在子代理内运行，主线只收结果包。点「加载正文」查看流程原文。
        </p>
        <section v-for="skill in skills" :key="skill.name" class="card">
          <header>
            <strong class="mono">{{ skill.name }}</strong>
            <span class="mode" :data-mode="skill.mode">
              {{ skill.mode === "fork" ? "子代理执行" : "主线执行" }}
            </span>
            <button
              class="secondary"
              type="button"
              :disabled="loading === skill.name"
              @click="load(skill)"
            >
              {{ loading === skill.name ? "加载中…" : "加载正文" }}
            </button>
          </header>
          <p class="desc">{{ skill.description }}</p>
          <p v-if="skill.when_to_use" class="when">适用：{{ skill.when_to_use }}</p>
          <p v-if="skill.references?.length" class="refs">
            参考文件：{{ skill.references.join("、") }}
          </p>
          <template v-if="detail?.name === skill.name">
            <div class="panel-head body-head">
              <span class="muted">SKILL.md 正文</span>
              <CopyButton :text="detail.body ?? ''" label="复制技能正文" />
            </div>
            <pre class="out">{{ detail.body }}</pre>
          </template>
        </section>
      </div>
    </template>
  </Workbench>
</template>

<style scoped>
.refresh {
  margin-bottom: 12px;
}
.intro {
  margin: 0 0 12px;
  line-height: var(--lh-base);
}
.list {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.card {
  background: var(--surface-1);
  border: 1px solid var(--line);
  border-radius: var(--r-3);
  padding: 12px 16px;
}
header {
  display: flex;
  align-items: center;
  gap: 10px;
}
.mode {
  font-size: var(--text-xs);
  padding: 2px 9px;
  border-radius: var(--r-pill);
  background: var(--surface-2);
  color: var(--muted);
  border: 1px solid var(--line);
}
.mode[data-mode="fork"] {
  color: var(--accent);
  border-color: rgba(242, 163, 60, 0.4);
  background: var(--accent-dim);
}
header button {
  margin-left: auto;
  font-size: var(--text-sm);
}
.desc,
.when,
.refs {
  margin: 7px 0 0;
  font-size: var(--text-md);
}
.when,
.refs {
  color: var(--muted);
}
.body-head {
  margin-top: 12px;
}
.out {
  margin-top: 6px;
}
</style>
