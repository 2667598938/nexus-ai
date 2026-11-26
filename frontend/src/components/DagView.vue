<script setup>
import { ref, computed, watch, onMounted } from "vue";
import { api } from "../api";
import { layout, tone } from "../algo/graph";
import { STATUS_TEXT, COLORS } from "../theme";

const props = defineProps({
  pid: { type: String, default: "" },
  tasks: { type: Array, default: () => [] },
});

const graph = ref({ nodes: [], edges: [], cycle: [] });
const loading = ref(false);
const err = ref("");
const picked = ref(null);
const zoom = ref(1);

async function load() {
  if (!props.pid) return;
  loading.value = true;
  err.value = "";
  try {
    graph.value = await api.dag(props.pid);
  } catch (e) {
    err.value = String(e.message || e);
  } finally {
    loading.value = false;
  }
}

// 任务状态通过 SSE 实时更新，不必每次重拉图结构，只把状态覆盖上去
const nodes = computed(() => {
  const live = new Map(props.tasks.map((t) => [t.id, t]));
  return (graph.value.nodes || []).map((n) => {
    const t = live.get(n.id);
    return t ? { ...n, status: t.status, attempts: t.attempts, cost_usd: t.cost_usd } : n;
  });
});
const lay = computed(() => layout(nodes.value, graph.value.edges || []));
const pickedTask = computed(() => props.tasks.find((t) => t.id === picked.value) || null);
const stats = computed(() => {
  const s = { total: nodes.value.length, done: 0, running: 0, rework: 0, failed: 0 };
  nodes.value.forEach((n) => {
    if (n.status === "COMPLETED") s.done++;
    else if (n.status === "RUNNING") s.running++;
    else if (n.status === "REWORK") s.rework++;
    else if (n.status === "FAILED" || n.status === "BLOCKED") s.failed++;
  });
  return s;
});

function shortTitle(t) {
  return t.length > 15 ? t.slice(0, 14) + "…" : t;
}
function usd(v) {
  const n = Number(v || 0);
  return n > 0 && n < 0.01 ? n.toFixed(4) : n.toFixed(2);
}

watch(() => props.pid, load);
onMounted(load);
defineExpose({ reload: load });
</script>

<template>
  <div class="pane">
    <div class="pane-head">
      <div>
        <div class="pane-title">任务依赖图</div>
        <div class="pane-sub">
          最长路径分层 · 重心排序减少交叉 · 同层无依赖任务并行执行，产出文件重叠时强制串行
        </div>
      </div>
      <span class="spacer"></span>
      <div class="chip-row">
        <span class="chip">共 {{ stats.total }}</span>
        <span class="chip ok">完成 {{ stats.done }}</span>
        <span class="chip run">执行 {{ stats.running }}</span>
        <span class="chip warn">返工 {{ stats.rework }}</span>
        <span class="chip bad">失败 {{ stats.failed }}</span>
      </div>
      <button class="ghost sm" @click="zoom = Math.max(0.6, zoom - 0.15)">−</button>
      <span class="zoom-label">{{ Math.round(zoom * 100) }}%</span>
      <button class="ghost sm" @click="zoom = Math.min(1.6, zoom + 0.15)">＋</button>
      <button class="ghost sm" :disabled="loading" @click="load">刷新</button>
    </div>

    <div v-if="err" class="banner">{{ err }}</div>
    <div v-if="graph.cycle && graph.cycle.length" class="banner warn">
      模型给出的依赖存在环，已自动断开：{{ graph.cycle.join(" → ") }}
    </div>

    <div v-if="!nodes.length" class="empty" style="padding:70px 0">
      <div style="font-size:12px;color:var(--muted)">还没有任务</div>
      <div style="margin-top:6px">启动项目后，主控会先开会再拆任务，图会自动出现</div>
    </div>

    <div v-else class="dag-wrap">
      <div class="dag-canvas" :style="{ width: lay.width * zoom + 'px', height: lay.height * zoom + 'px' }">
        <svg :width="lay.width" :height="lay.height"
             :style="{ transform: `scale(${zoom})`, transformOrigin: '0 0' }">
          <defs>
            <marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5"
                    markerWidth="6" markerHeight="6" orient="auto-start-reverse">
              <path d="M 0 0 L 10 5 L 0 10 z" fill="#3a4456" />
            </marker>
          </defs>
          <g>
            <path v-for="(e, i) in lay.edges" :key="i" :d="e.path" fill="none"
                  :stroke="e.cross ? '#3d4658' : '#333c4e'" stroke-width="1.4" />
          </g>
          <g v-for="n in lay.nodes" :key="n.id" class="dag-node"
             :class="{ on: picked === n.id }" @click="picked = picked === n.id ? null : n.id">
            <rect :x="n.x" :y="n.y" :width="n.w" :height="n.h" rx="9"
                  :fill="tone(n.status).fill" :stroke="tone(n.status).stroke"
                  :stroke-width="picked === n.id ? 2 : 1.2" />
            <rect :x="n.x" :y="n.y" width="3.5" :height="n.h" rx="2"
                  :fill="COLORS[n.assignee_key] || '#5b6478'" />
            <text :x="n.x + 14" :y="n.y + 22" class="dt">{{ shortTitle(n.title) }}</text>
            <text :x="n.x + 14" :y="n.y + 40" class="dr">{{ n.assignee_role || "未分配" }}</text>
            <text :x="n.x + 14" :y="n.y + 56" class="ds" :fill="tone(n.status).text">
              {{ STATUS_TEXT[n.status] || n.status }}
            </text>
            <text :x="n.x + n.w - 14" :y="n.y + 56" class="ds" text-anchor="end" fill="#6f7889">
              {{ n.attempts || 0 }}/{{ n.max_attempts || 3 }} 轮
            </text>
            <circle v-if="n.status === 'RUNNING'" :cx="n.x + n.w - 16" :cy="n.y + 18" r="4"
                    fill="#6D7CFF" class="pulse" />
          </g>
        </svg>
      </div>

      <div v-if="pickedTask" class="dag-detail">
        <div class="dd-head">
          <b>{{ pickedTask.title }}</b>
          <button class="ghost sm" @click="picked = null">关闭</button>
        </div>
        <div class="dd-row"><span>状态</span><b>{{ STATUS_TEXT[pickedTask.status] }}</b></div>
        <div class="dd-row"><span>尝试</span><b>{{ pickedTask.attempts }} / {{ pickedTask.max_attempts }}</b></div>
        <div class="dd-row"><span>花费</span><b>${{ usd(pickedTask.cost_usd) }}</b></div>
        <div class="dd-row"><span>波次</span><b>第 {{ (pickedTask.wave || 0) + 1 }} 层</b></div>
        <div class="dd-block" v-if="(pickedTask.outputs || []).length">
          <div class="dd-label">产出文件（写锁依据）</div>
          <div class="dd-file" v-for="p in pickedTask.outputs" :key="p">{{ p }}</div>
        </div>
        <div class="dd-block">
          <div class="dd-label">验收标准</div>
          <div class="dd-li" v-for="(a, i) in pickedTask.acceptance" :key="i">{{ a }}</div>
        </div>
        <div class="dd-block" v-if="pickedTask.review_note">
          <div class="dd-label">最近审查意见</div>
          <pre class="dd-note">{{ pickedTask.review_note }}</pre>
        </div>
      </div>
    </div>
  </div>
</template>