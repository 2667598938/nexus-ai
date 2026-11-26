<script setup>
import { computed, ref } from "vue";
import { agentColor, PROJECT_STATUS, agentRole, roleChar } from "../theme";

const props = defineProps({
  projects: { type: Array, default: () => [] },
  pid: { type: String, default: "" },
  agents: { type: Array, default: () => [] },
  activeView: { type: String, default: "meeting" },
  hasProject: { type: Boolean, default: false },
});
defineEmits(["select", "create", "nav"]);

const showAll = ref(false);
const visibleProjects = computed(() =>
  showAll.value ? props.projects : props.projects.slice(0, 6)
);
const hiddenCount = computed(() => Math.max(0, props.projects.length - 6));
const DOT = {
  running: "var(--ok)", completed: "var(--accent)", blocked: "var(--warn)",
  stopped: "var(--err)", paused: "var(--faint)", draft: "var(--faint)",
};
function pctOf(p) {
  const t = p.tasks_total || 0;
  return t ? Math.round(((p.tasks_done || 0) / t) * 100) : 0;
}
</script>

<template>
  <aside class="sidebar">
    <div class="side-brand">
      <div class="side-logo">∞</div>
      <div class="side-brand-text">
        <b>Nexus</b>
        <small>AI 协作工作台</small>
      </div>
    </div>

    <button class="new-collab" :class="{ active: activeView === 'create' }" @click="$emit('create')">
      <svg class="sn-ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14"/></svg>
      <span>新建协作</span>
    </button>

    <nav class="side-nav">
      <button class="side-nav-item" :class="{ on: activeView === 'meeting' }"
              :disabled="!hasProject" @click="$emit('nav', 'meeting')">
        <svg class="sn-ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 10.5 12 3l9 7.5V21a1 1 0 0 1-1 1h-5v-7H9v7H4a1 1 0 0 1-1-1z"/></svg>
        <span>首页</span>
      </button>
      <button class="side-nav-item" :class="{ on: activeView === 'providers' }"
              :disabled="!hasProject" @click="$emit('nav', 'providers')">
        <svg class="sn-ico" viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="4" width="7" height="7" rx="1.5"/><rect x="13" y="4" width="7" height="7" rx="1.5"/><rect x="4" y="13" width="7" height="7" rx="1.5"/><rect x="13" y="13" width="7" height="7" rx="1.5"/></svg>
        <span>模型与工具</span>
      </button>
      <button class="side-nav-item" :class="{ on: activeView === 'team' }"
              :disabled="!hasProject" @click="$emit('nav', 'team')">
        <svg class="sn-ico" viewBox="0 0 24 24" aria-hidden="true"><circle cx="9" cy="7" r="3"/><path d="M3 21v-2a6 6 0 0 1 12 0v2"/><path d="M16 4a3 3 0 0 1 0 6"/><path d="M18 21v-2a5 5 0 0 0-3-4.5"/></svg>
        <span>团队与模板</span>
      </button>
      <button class="side-nav-item" :class="{ on: activeView === 'costs' }"
              :disabled="!hasProject" @click="$emit('nav', 'costs')">
        <svg class="sn-ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/></svg>
        <span>使用统计</span>
      </button>
    </nav>

    <div class="side-label projects-label"><span>最近项目</span><span>{{ projects.length }}</span></div>
    <div class="project-list">
      <div v-for="p in visibleProjects" :key="p.id" class="project-item" :class="{ active: p.id === pid }"
           :title="p.name" @click="$emit('select', p.id)">
        <span class="pdot" :style="{ background: DOT[p.status] || 'var(--faint)' }"
              :title="PROJECT_STATUS[p.status] || p.status"></span>
        <span class="nm">{{ p.name }}</span>
        <span v-if="p.mode !== 'chat'" class="count">{{ p.tasks_done }}/{{ p.tasks_total }}</span>
      </div>
      <div v-if="!projects.length" class="empty">还没有项目</div>
    </div>
    <button v-if="hiddenCount && !showAll" class="side-all" @click="showAll = true">
      查看全部 {{ projects.length }} 个
    </button>
    <button v-if="showAll && projects.length > 6" class="side-all" @click="showAll = false">
      收起项目
    </button>

    <div v-if="hasProject" class="side-team" @click="$emit('nav', 'team')">
      <div class="st-avatars">
        <span v-for="a in agents.slice(0, 5)" :key="a.id" class="st-ava"
              :style="{ background: agentColor(a) }" :title="agentRole(a)">{{ roleChar(a) }}</span>
        <span v-if="agents.length > 5" class="st-ava st-more">+{{ agents.length - 5 }}</span>
      </div>
      <div class="st-copy">
        <b>当前团队</b>
        <small>{{ agents.length }} 位成员</small>
      </div>
      <span class="st-arrow">›</span>
    </div>

    <div class="side-foot"><i></i> 本地运行 · 调用可追溯</div>
  </aside>
</template>
