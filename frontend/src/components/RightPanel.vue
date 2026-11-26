<script setup>
import { computed } from "vue";
import { STATUS_TEXT, PROJECT_STATUS, agentColor, agentFor } from "../theme";

const props = defineProps({
  project: { type: Object, required: true },
  tasks: { type: Array, default: () => [] },
  approvals: { type: Array, default: () => [] },
  agents: { type: Array, default: () => [] },
  busy: { type: Boolean, default: false },
});
const emit = defineEmits(["act", "decide"]);

const done = computed(() => props.tasks.filter((t) => t.status === "COMPLETED").length);
const total = computed(() => props.tasks.length);
const pct = computed(() => (total.value ? Math.round((done.value / total.value) * 100) : 0));
const running = computed(() => props.tasks.filter((t) => t.status === "RUNNING"));
const rework = computed(() => props.tasks.filter((t) => t.status === "REWORK" || (t.attempts || 0) > 1));
const budgetPct = computed(() => {
  const p = props.project;
  if (!p || !p.budget_usd) return 0;
  return Math.min(100, Math.round(((p.spent_usd || 0) / p.budget_usd) * 100));
});
const budgetClass = computed(() => (budgetPct.value >= 90 ? "err" : budgetPct.value >= 60 ? "warn" : "ok"));
const canStart = computed(() => ["draft", "paused", "blocked"].includes(props.project.status) && !props.project.emergency_stop);
const pendingApprovals = computed(() => props.approvals.filter((a) => a.status === "pending"));
const runningAgents = computed(() => props.agents.filter((a) => a.key !== "lead"));
</script>

<template>
  <aside class="right">
    <div class="panel-h">
      <h3>执行状态</h3>
      <span class="x">{{ PROJECT_STATUS[project.status] || project.status }}</span>
    </div>

    <div class="sect">
      <div class="sh"><span>已验收</span><span class="x">{{ pct }}%</span></div>
      <div style="display:flex;align-items:baseline;gap:5px">
        <span class="budget-num">{{ done }}</span>
        <small style="color:var(--faint);font-family:var(--mono)">/ {{ total }}</small>
      </div>
      <div class="bar" :class="pct >= 100 ? 'ok' : ''"><i :style="{ width: pct + '%' }"></i></div>
      <div style="display:flex;justify-content:space-between;font-size:10px;color:var(--faint);margin-top:2px">
        <span>返工 {{ rework.length }}</span>
        <span>执行中 {{ running.length }}</span>
      </div>
    </div>

    <div class="sect">
      <div class="sh"><span>当前任务</span><span class="x">{{ running.length ? "进行中" : "空闲" }}</span></div>
      <div v-if="running.length">
        <div v-for="t in running" :key="t.id" class="task-mini">
          <div class="t">{{ t.title }}</div>
          <div class="s">{{ STATUS_TEXT[t.status] }} · 尝试 {{ t.attempts }}/{{ t.max_attempts }}</div>
        </div>
      </div>
      <div v-else class="empty">没有正在执行的任务</div>
    </div>

    <div class="sect">
      <div class="sh"><span>模型调用预算</span><span class="x">USD</span></div>
      <div class="budget-num">
        ${{ (project.spent_usd || 0).toFixed(4) }}
        <small>/ ${{ (project.budget_usd || 0) > 0 && (project.budget_usd || 0) < 0.01 ? (project.budget_usd || 0).toFixed(4) : (project.budget_usd || 0).toFixed(2) }}</small>
      </div>
      <div class="bar" :class="budgetClass"><i :style="{ width: budgetPct + '%' }"></i></div>
      <div class="kv">
        <span>已预留</span><b>${{ (project.reserved_usd || 0).toFixed(4) }}</b>
      </div>
      <div class="kv" style="margin-top:2px">
        <span>剩余</span>
        <b :style="{ color: budgetPct >= 90 ? 'var(--err)' : 'var(--text)' }">
          ${{ Math.max(0, (project.budget_usd || 0) - (project.spent_usd || 0)).toFixed(4) }}
        </b>
      </div>
    </div>

    <div v-if="pendingApprovals.length" class="sect" style="border-color:#4a3a1e">
      <div class="sh"><span style="color:var(--warn)">需要你决定</span><span class="x">{{ pendingApprovals.length }}</span></div>
      <div v-for="a in pendingApprovals" :key="a.id" class="approval">
        <div class="k">{{ a.kind === 'budget' ? '预算中止' : a.kind === 'task_failed' ? '任务失败' : a.kind }}</div>
        <div class="r">{{ a.reason }}</div>
        <div class="btns">
          <button class="primary sm" @click="$emit('decide', a.id, true)">批准继续</button>
          <button class="danger sm" @click="$emit('decide', a.id, false)">驳回</button>
        </div>
      </div>
    </div>

    <div class="sect">
      <div class="sh"><span>团队</span><span class="x">6 角色</span></div>
      <div v-for="a in runningAgents" :key="a.id" style="display:flex;align-items:center;gap:6px;padding:2px 0">
        <span class="avatar" :style="{ background: agentColor(a) }">{{ a.name.slice(-1) }}</span>
        <span style="font-size:11px;color:var(--muted)">{{ a.name }}</span>
        <span style="margin-left:auto;font-size:9.5px;color:var(--faint);font-family:var(--mono)">{{ a.model }}</span>
      </div>
    </div>

    <div class="foot-note">
      所有模型调用、文件写入与命令执行都落库审计。验收以测试退出码与独立审查结论为准，不采信智能体自述。
    </div>
  </aside>
</template>
