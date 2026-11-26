<script setup>
import { computed } from "vue";
import { agentFor, agentColor, STATUS_TEXT } from "../theme";

const props = defineProps({
  tasks: { type: Array, default: () => [] },
  agents: { type: Array, default: () => [] },
});

const cols = computed(() => [
  { title: "待执行", items: props.tasks.filter((t) => ["PENDING", "READY"].includes(t.status)) },
  { title: "执行中", items: props.tasks.filter((t) => ["RUNNING", "IN_REVIEW"].includes(t.status)) },
  { title: "返工 / 异常", items: props.tasks.filter((t) => ["REWORK", "FAILED", "BLOCKED", "WAITING_APPROVAL"].includes(t.status)) },
  { title: "已完成", items: props.tasks.filter((t) => t.status === "COMPLETED") },
]);

function owner(t) {
  const a = agentFor(props.agents, t.assignee_id);
  return a ? a.name : "未分配";
}
function review(t) {
  const a = agentFor(props.agents, t.reviewer_id);
  return a ? a.name : "无";
}
</script>

<template>
  <div class="board">
    <div class="board-grid">
      <div v-for="c in cols" :key="c.title">
        <div class="col-title">{{ c.title }} <span style="color:#6b7280">{{ c.items.length }}</span></div>
        <div v-if="!c.items.length" class="empty" style="padding:12px 0">—</div>
        <div v-for="t in c.items" :key="t.id" class="card">
          <h4>{{ t.title }}</h4>
          <div class="tags">
            <span class="badge" :class="t.status">{{ STATUS_TEXT[t.status] || t.status }}</span>
            <span>执行 {{ owner(t) }}</span>
            <span>审查 {{ review(t) }}</span>
            <span v-if="t.attempts">尝试 {{ t.attempts }}/{{ t.max_attempts }}</span>
            <span v-if="t.deps && t.deps.length">依赖 {{ t.deps.length }}</span>
          </div>
        <div v-if="t.goal" style="margin-top:6px;color:#6b7280;font-size:11px">{{ t.goal }}</div>
          <div v-if="t.review_note" style="margin-top:6px;color:var(--warn);font-size:11px;white-space:pre-wrap">
            {{ t.review_note.slice(0, 160) }}
          </div>
        </div>
      </div>
    </div>
    <div v-if="!tasks.length" class="empty">任务尚未拆解。启动项目后由项目负责人自动拆解。</div>
  </div>
</template>
