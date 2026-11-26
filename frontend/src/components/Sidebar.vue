<script setup>
import { computed } from "vue";
import { agentColor, PROJECT_STATUS, agentRole, roleChar } from "../theme";

const props = defineProps({
  projects: { type: Array, default: () => [] },
  pid: { type: String, default: "" },
  agents: { type: Array, default: () => [] },
  activeView: { type: String, default: "meeting" },
  hasProject: { type: Boolean, default: false },
});
defineEmits(["select", "create", "nav"]);

const current = computed(() => props.projects.find((p) => p.id === props.pid) || null);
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
        <b>Nexus AI</b>
        <small>多 AI 团队协作平台</small>
      </div>
    </div>

    <button class="new-collab" :class="{ active: activeView === 'create' }" @click="$emit('create')">
      <span class="nc-plus">＋</span> 新建协作
    </button>

    <nav class="side-nav">
      <button class="side-nav-item" :class="{ on: activeView === 'meeting' && !activeView.startsWith('create') }"
              :disabled="!hasProject" @click="$emit('nav', 'meeting')">
        <span class="sn-ico">⌂</span>首页
      </button>
      <button class="side-nav-item" :class="{ on: activeView === 'providers' }"
              :disabled="!hasProject" @click="$emit('nav', 'providers')">
        <span class="sn-ico">◫</span>模型与工具
      </button>
      <button class="side-nav-item" :class="{ on: activeView === 'team' }"
              :disabled="!hasProject" @click="$emit('nav', 'team')">
        <span class="sn-ico">♧</span>团队与模板
      </button>
      <button class="side-nav-item" :class="{ on: activeView === 'costs' }"
              :disabled="!hasProject" @click="$emit('nav', 'costs')">
        <span class="sn-ico">▥</span>使用统计
      </button>
    </nav>

    <div class="side-label projects-label"><span>我的项目</span><span>{{ projects.length }}</span></div>
    <div class="project-list">
      <div v-for="p in projects" :key="p.id" class="project-item" :class="{ active: p.id === pid }"
           @click="$emit('select', p.id)">
        <div class="row1">
          <span class="pdot" :style="{ background: DOT[p.status] || 'var(--faint)' }"
                :title="PROJECT_STATUS[p.status] || p.status"></span>
          <span class="nm">{{ p.name }}</span>
          <span class="count" style="margin-left:auto">
            {{ p.mode === 'chat' ? '协作' : p.tasks_done + '/' + p.tasks_total }}
          </span>
        </div>
        <div v-if="p.mode !== 'chat'" class="mini"><i :style="{ width: pctOf(p) + '%' }"></i></div>
      </div>
      <div v-if="!projects.length" class="empty">还没有项目</div>
    </div>

    <div v-if="hasProject" class="side-label"><span>当前团队</span><span>{{ agents.length }}</span></div>
    <div v-if="hasProject" class="side-members">
      <div v-for="a in agents" :key="a.id" class="member">
        <span class="avatar" :style="{ background: agentColor(a), width: '16px', height: '16px', fontSize: '9px' }">
          {{ roleChar(a) }}
        </span>
        <span class="nm">{{ agentRole(a) }}</span>
        <span class="md" :title="a.role + ' · ' + a.model">{{ a.model }}</span>
      </div>
      <div v-if="!agents.length" class="empty">团队尚未创建</div>
    </div>

    <div class="side-bottom">
      <div class="sb-illustration">✦</div>
      <b>灵活的 AI 团队</b>
      <p>研发、研究、规划、写作，按目标动态组建；每个成员独立调用模型。</p>
    </div>
  </aside>
</template>
