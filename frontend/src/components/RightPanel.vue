<script setup>
import { computed } from "vue";
import { STATUS_TEXT, PROJECT_STATUS } from "../theme";

const props = defineProps({
  project: { type: Object, required: true },
  tasks: { type: Array, default: () => [] },
  approvals: { type: Array, default: () => [] },
  agents: { type: Array, default: () => [] },
  busy: { type: Boolean, default: false },
  deliveries: { type: Array, default: () => [] },
  budget: { type: Object, default: null },
  messages: { type: Array, default: () => [] },
  drawer: { type: Boolean, default: false },
});
const emit = defineEmits(["act", "decide", "requeue", "close"]);

const chatMode = computed(() => props.project && props.project.mode === "chat");
const chatStatusText = computed(() => {
  const p = props.project;
  if (!p) return "";
  if (p.emergency_stop) return "已急停";
  if (p.status === "paused") return "已暂停";
  if (p.status === "completed") return "已完成";
  if (p.status === "stopped") return "已停止";
  if (p.status === "blocked") return "已阻塞";
  if (p.status === "draft") return "待开始";
  return "协作中";
});
const pendingDels = computed(() => props.deliveries.filter((d) => d.state === "pending"));
const answeredDels = computed(() => props.deliveries.filter((d) => d.state === "answered"));
const failedDels = computed(() => props.deliveries.filter((d) => ["declined", "expired"].includes(d.state)));
const recentDels = computed(() => {
  const order = { pending: 0, seen: 1, expired: 2, declined: 3, answered: 4 };
  return props.deliveries.slice().sort((a, b) => (order[a.state] ?? 9) - (order[b.state] ?? 9)).slice(0, 6);
});
const unknownCalls = computed(() => (props.budget ? props.budget.unknown_calls || 0 : 0));
const remaining = computed(() => {
  if (props.budget) return props.budget.remaining_usd;
  const p = props.project;
  return Math.max(0, (p.budget_usd || 0) - (p.spent_usd || 0) - (p.reserved_usd || 0));
});
const DEL_LABEL = { pending: "待处理", seen: "处理中", answered: "已回复", declined: "已拒绝", expired: "已结束" };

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
</script>

<template>
  <aside class="right">
    <button v-if="drawer" class="right-close" type="button" title="关闭" @click="$emit('close')">×</button>
    <div class="panel-h">
      <h3>{{ chatMode ? "项目概览" : "执行状态" }}</h3>
      <span class="x">{{ chatMode ? chatStatusText : (PROJECT_STATUS[project.status] || project.status) }}</span>
    </div>

    <template v-if="chatMode">
      <div class="sect">
        <div class="sh"><span>本群消息</span><span class="x">{{ messages.length }}</span></div>
        <div class="kv"><span>成员发言</span><b>{{ messages.filter(m => m.sender_type === 'agent').length }}</b></div>
        <div class="kv" style="margin-top:3px"><span>你的发言</span><b>{{ messages.filter(m => m.sender_type === 'user').length }}</b></div>
        <div class="kv" style="margin-top:3px"><span>已回复投递</span><b>{{ answeredDels.length }}</b></div>
      </div>

      <div class="sect">
        <div class="sh"><span>投递状态</span><span class="x">{{ pendingDels.length }} 待处理</span></div>
        <div v-if="recentDels.length">
          <div v-for="d in recentDels" :key="d.id" class="del-mini">
            <span class="who">{{ d.recipient_name || d.recipient_id }}</span>
            <span class="st" :class="'st-' + d.state">{{ DEL_LABEL[d.state] || d.state }}</span>
            <span class="why">{{ (d.reasons || []).join("·") }}<em v-if="d.decline_reason"> · {{ d.decline_reason }}</em></span>
            <button v-if="['declined','expired'].includes(d.state)" class="ghost sm retry"
                    @click="$emit('requeue', d.id)" title="原地重投，不新增记录">重投</button>
          </div>
        </div>
        <div v-else class="faint" style="padding:1px 0">还没有投递记录</div>
      </div>
    </template>

    <template v-else>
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
      <div v-else class="faint" style="padding:1px 0">没有正在执行的任务</div>
    </div>
    </template>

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
          ${{ Number(remaining || 0).toFixed(4) }}
        </b>
      </div>
      <div v-if="unknownCalls" class="kv" style="margin-top:2px;color:var(--warn)">
        <span>结果未知占额</span>
        <b>{{ unknownCalls }} 次 · ${{ Number((budget && budget.unknown_reserved_usd) || 0).toFixed(4) }}</b>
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

    <div class="foot-note">
      <template v-if="chatMode">
        每条发言、投递与模型调用都落库。结果未知的调用按可能已计费处理，不会直接记为零。
      </template>
      <template v-else>
        所有模型调用、文件写入与命令执行都落库审计。验收以测试退出码与独立审查结论为准，不采信智能体自述。
      </template>
    </div>
  </aside>
</template>
