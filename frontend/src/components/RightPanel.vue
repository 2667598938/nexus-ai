<script setup>
import { computed } from "vue";
import { STATUS_TEXT, PROJECT_STATUS } from "../theme";

const props = defineProps({
  project: { type: Object, required: true },
  tasks: { type: Array, default: () => [] },
  approvals: { type: Array, default: () => [] },
  busy: { type: Boolean, default: false },
});
const emit = defineEmits(["act", "decide"]);

const done = computed(() => props.tasks.filter((t) => t.status === "COMPLETED").length);
const total = computed(() => props.tasks.length);
const pct = computed(() => (total.value ? Math.round((done.value / total.value) * 100) : 0));
const running = computed(() => props.tasks.filter((t) => t.status === "RUNNING"));
const budgetPct = computed(() => {
  const p = props.project;
  if (!p || !p.budget_usd) return 0;
  return Math.min(100, Math.round(((p.spent_usd || 0) / p.budget_usd) * 100));
});
const budgetClass = computed(() => (budgetPct.value >= 90 ? "err" : budgetPct.value >= 60 ? "warn" : "ok"));
const canStart = computed(() => ["draft", "paused", "blocked"].includes(props.project.status) && !props.project.emergency_stop);
const pendingApprovals = computed(() => props.approvals.filter((a) => a.status === "pending"));
</script>

<template>
  <aside class="right">
    <h3 class="panel-title">项目执行状态</h3>
    <div class="stat">
      <span>已验收任务</span>
      <b>{{ done }} / {{ total }}</b>
    </div>
    <div class="bar" :class="pct >= 100 ? 'ok' : ''"><i :style="{ width: pct + '%' }"></i></div>
    <div style="font-size:11px;color:#6b7280;margin-top:4px">{{ pct }}% · {{ PROJECT_STATUS[project.status] || project.status }}</div>

    <div class="section">
      <div class="stat"><span>当前任务</span></div>
      <div v-if="running.length">
        <div v-for="t in running" :key="t.id" class="task-mini">
          <div class="t">{{ t.title }}</div>
          <div class="s">{{ STATUS_TEXT[t.status] }} · 尝试 {{ t.attempts }}/{{ t.max_attempts }}</div>
        </div>
      </div>
      <div v-else class="empty" style="padding:10px 0">空闲</div>
    </div>

    <div class="section">
      <div class="stat"><span>API 预算</span></div>
      <div class="budget-big">
        ${{ (project.spent_usd || 0).toFixed(4) }}
        <small>/ ${{ (project.budget_usd || 0).toFixed(2) }}</small>
      </div>
      <div class="bar" :class="budgetClass" style="margin-top:6px"><i :style="{ width: budgetPct + '%' }"></i></div>
      <div style="font-size:11px;color:#6b7280;margin-top:4px">
        已预留 ${{ (project.reserved_usd || 0).toFixed(4) }}
      </div>
    </div>

    <div v-if="pendingApprovals.length" class="section">
      <div class="stat"><span>需要你决定</span><b style="color:var(--warn)">{{ pendingApprovals.length }}</b></div>
      <div v-for="a in pendingApprovals" :key="a.id" class="approval">
        <div class="r">{{ a.kind === 'budget' ? '预算中止' : a.kind === 'task_failed' ? '任务失败' : a.kind }}</div>
        <div style="color:#c9cdd6">{{ a.reason }}</div>
        <div class="btns">
          <button class="primary" @click="$emit('decide', a.id, true)">批准继续</button>
          <button class="danger" @click="$emit('decide', a.id, false)">驳回</button>
        </div>
      </div>
    </div>

    <div class="section">
      <div class="stat"><span>控制</span></div>
      <div style="display:flex;flex-direction:column;gap:8px;margin-top:6px">
        <button v-if="canStart" class="primary" :disabled="busy" @click="$emit('act', project.status === 'paused' ? 'resume' : 'start')">
          {{ project.status === 'draft' ? '启动自动推进' : '继续推进' }}
        </button>
        <button v-if="project.status === 'running'" :disabled="busy" @click="$emit('act', 'pause')">暂停项目</button>
        <button v-if="project.emergency_stop" :disabled="busy" @click="$emit('act', 'unlock')">解除急停</button>
        <button class="danger" :disabled="busy || project.emergency_stop" @click="$emit('act', 'stop')">⏹ 停止所有智能体</button>
      </div>
    </div>

    <div class="section" style="font-size:11px;color:#6b7280">
      所有模型调用、文件写入与命令执行都会落库审计；验收以测试退出码与审查结论为准，不采信智能体自述。
    </div>
  </aside>
</template>
