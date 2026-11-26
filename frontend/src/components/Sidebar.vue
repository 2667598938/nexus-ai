<script setup>
import { agentColor, PROJECT_STATUS } from "../theme";

defineProps({
  projects: { type: Array, default: () => [] },
  pid: { type: String, default: "" },
  agents: { type: Array, default: () => [] },
  view: { type: String, default: "meeting" },
});
defineEmits(["select", "view"]);
</script>

<template>
  <aside class="sidebar">
    <div class="side-title">项目空间</div>
    <div v-for="p in projects" :key="p.id" class="side-item" :class="{ active: p.id === pid }"
         @click="$emit('select', p.id)">
      <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">{{ p.name }}</span>
      <span style="font-size:10px;color:#6b7280">{{ p.tasks_done }}/{{ p.tasks_total }}</span>
    </div>

    <div class="side-title">视图</div>
    <div class="side-item" :class="{ active: view === 'meeting' }" @click="$emit('view', 'meeting')">协作会议室</div>
    <div class="side-item" :class="{ active: view === 'board' }" @click="$emit('view', 'board')">任务看板</div>
    <div class="side-item" :class="{ active: view === 'evidence' }" @click="$emit('view', 'evidence')">文件与证据</div>

    <div class="side-title">AI 研发团队</div>
    <div v-for="a in agents" :key="a.id" class="member">
      <span class="avatar" :style="{ background: agentColor(a) }">{{ a.name.slice(-1) }}</span>
      <span class="name">{{ a.name }}</span>
      <span class="model" :title="a.role + ' / ' + a.model">{{ a.model || "未配置" }}</span>
    </div>
    <div v-if="!agents.length" class="empty">团队尚未创建</div>

    <div class="side-title">当前项目</div>
    <div v-if="projects.find(p => p.id === pid)" style="font-size:11px;color:#6b7280;padding:0 10px">
      {{ PROJECT_STATUS[projects.find(p => p.id === pid).status] || "" }} ·
      花费 ${{ (projects.find(p => p.id === pid).spent_usd || 0).toFixed(4) }}
    </div>
  </aside>
</template>
