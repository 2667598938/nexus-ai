<script setup>
import { computed } from "vue";
import { agentColor, PROJECT_STATUS, agentRole, roleChar } from "../theme";

const props = defineProps({
  projects: { type: Array, default: () => [] },
  pid: { type: String, default: "" },
  agents: { type: Array, default: () => [] },
});
defineEmits(["select"]);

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
    <div class="side-label"><span>项目空间</span><span>{{ projects.length }}</span></div>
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

    <div class="side-label"><span>AI 协作团队</span><span>{{ agents.length }}</span></div>
    <div v-for="a in agents" :key="a.id" class="member">
      <span class="avatar" :style="{ background: agentColor(a), width: '16px', height: '16px', fontSize: '9px' }">
        {{ roleChar(a) }}
      </span>
      <span class="nm">{{ agentRole(a) }}</span>
      <span class="md" :title="a.role + ' · ' + a.model">{{ a.model }}</span>
    </div>
    <div v-if="!agents.length" class="empty">团队尚未创建</div>

    <div class="side-label" style="margin-top:16px"><span>本机运行</span></div>
    <div class="foot-note" style="padding:0 8px">
      调度器、执行器、审查器在本机子进程内真实运行；当前数据落在本地 SQLite。
    </div>
  </aside>
</template>
