<script setup>
import { computed } from "vue";
import { agentFor, agentRole, STATUS_TEXT } from "../theme";

const props = defineProps({
  tasks: { type: Array, default: () => [] },
  agents: { type: Array, default: () => [] },
  focus: { type: String, default: "" },
});
const emit = defineEmits(["retry"]);

const cols = computed(() => [
  { title: "待执行", items: props.tasks.filter((t) => ["PENDING", "READY"].includes(t.status)) },
  { title: "执行中", items: props.tasks.filter((t) => ["RUNNING", "IN_REVIEW"].includes(t.status)) },
  { title: "返工 / 异常", items: props.tasks.filter((t) => ["REWORK", "FAILED", "BLOCKED", "WAITING_APPROVAL"].includes(t.status)) },
  { title: "已完成", items: props.tasks.filter((t) => t.status === "COMPLETED") },
]);

function owner(t) {
  const a = agentFor(props.agents, t.assignee_id);
  return a ? agentRole(a) : "未分配";
}
function review(t) {
  const a = agentFor(props.agents, t.reviewer_id);
  return a ? agentRole(a) : "无";
}
function stClass(s) {
  return { COMPLETED: "ok", RUNNING: "warn", REWORK: "bad", FAILED: "bad", READY: "" , PENDING: ""}[s] || "";
}
</script>

<template>
  <div class="board">
    <div v-if="!tasks.length" class="empty" style="padding:60px 0">
      任务尚未拆解 —— 启动项目后由项目负责人自动拆解并派工
    </div>
    <div v-else class="board-grid">
      <div v-for="c in cols" :key="c.title">
        <div class="col-head">
          <span>{{ c.title }}</span>
          <span class="n">{{ c.items.length }}</span>
        </div>
        <div v-if="!c.items.length" class="empty-col">暂无任务</div>
        <div v-for="t in c.items" :key="t.id" class="card" :class="['st-' + t.status, { focused: focus === t.id }]">
          <h4>{{ t.title }}</h4>
          <div class="tags">
            <span class="tag" :class="stClass(t.status)">{{ STATUS_TEXT[t.status] || t.status }}</span>
            <span class="tag">P{{ t.priority ?? 2 }}</span>
            <span class="tag" :class="{ warn: (t.attempts || 0) > 1 }">尝试 {{ t.attempts || 0 }}/{{ t.max_attempts || 3 }}</span>
          </div>
          <div class="tags" style="margin-top:4px;font-size:10px;color:var(--faint)">
            <span>执行 {{ owner(t) }}</span>
            <span>·</span>
            <span>审查 {{ review(t) }}</span>
          </div>
          <div v-if="t.goal" class="goal">{{ t.goal }}</div>
          <div v-if="t.review_note" class="note">{{ t.review_note.slice(0, 220) }}</div>
          <button v-if="['FAILED', 'BLOCKED', 'REWORK', 'CANCELLED', 'WAITING_APPROVAL'].includes(t.status)"
                  class="sm" style="margin-top: 7px" @click="emit('retry', t.id)">重试这个任务</button>
        </div>
      </div>
    </div>
  </div>
</template>
