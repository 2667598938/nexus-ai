<script setup>
import { ref, computed, watch, onMounted } from "vue";
import { api } from "../api";
import { ROLE_LABEL } from "../theme";

const props = defineProps({ pid: { type: String, default: "" } });

const data = ref({ spans: [], total_ms: 0, by_kind: {} });
const loading = ref(false);
const err = ref("");
const filter = ref("all");
const picked = ref(null);
const scale = ref(1);

const KIND_LABEL = { task: "任务", model: "模型调用", tool: "工具", arbiter: "仲裁", meeting: "会议" };
const KIND_COLOR = { task: "#6D7CFF", model: "#3bae8c", tool: "#e08a5b", arbiter: "#b07cf6", meeting: "#5b8def" };

async function load() {
  if (!props.pid) return;
  loading.value = true;
  err.value = "";
  try { data.value = await api.traces(props.pid); }
  catch (e) { err.value = String(e.message || e); }
  finally { loading.value = false; }
}

const spans = computed(() => {
  const all = data.value.spans || [];
  return filter.value === "all" ? all : all.filter((s) => s.kind === filter.value);
});
const totalMs = computed(() => data.value.total_ms || 1);
const slowest = computed(() =>
  [...(data.value.spans || [])].sort((a, b) => b.duration_ms - a.duration_ms).slice(0, 3));
const modelMs = computed(() =>
  (data.value.spans || []).filter((s) => s.kind === "model").reduce((a, s) => a + s.duration_ms, 0));
const waitRatio = computed(() => totalMs.value ? Math.round((modelMs.value / totalMs.value) * 100) : 0);

function pct(v) { return Math.max(0.35, (v / totalMs.value) * 100 * scale.value); }
function left(s) { return (s.offset_ms / totalMs.value) * 100 * scale.value; }
// 靠近右边缘时把耗时标签挂到时间条左侧，否则文字会被容器裁掉
function durStyle(s) {
  const end = left(s) + pct(s.duration_ms);
  return end > 82
    ? { right: (100 - left(s)) + "%", left: "auto", paddingRight: "6px" }
    : { left: `calc(${end}% + 6px)` };
}
function ms(v) {
  return v >= 1000 ? (v / 1000).toFixed(2) + "s" : Math.round(v) + "ms";
}
function usd(v) {
  const n = Number(v || 0);
  return n > 0 && n < 0.01 ? n.toFixed(4) : n.toFixed(2);
}
function roleName(k) { return ROLE_LABEL[k] || k || ""; }

watch(() => props.pid, load);
onMounted(load);
defineExpose({ reload: load });
</script>

<template>
  <div class="pane">
    <div class="pane-head">
      <div>
        <div class="pane-title">调用瀑布</div>
        <div class="pane-sub">
          每个 span 记录起止、层级、token 与成本；模型等待占总时长 {{ waitRatio }}%
        </div>
      </div>
      <span class="spacer"></span>
      <select v-model="filter" class="mini-select">
        <option value="all">全部</option>
        <option value="task">任务</option>
        <option value="model">模型调用</option>
        <option value="arbiter">仲裁</option>
        <option value="tool">工具</option>
      </select>
      <button class="ghost sm" @click="scale = Math.max(1, scale - 0.5)">−</button>
      <span class="zoom-label">{{ scale.toFixed(1) }}×</span>
      <button class="ghost sm" @click="scale = Math.min(6, scale + 0.5)">＋</button>
      <button class="ghost sm" :disabled="loading" @click="load">刷新</button>
    </div>

    <div v-if="err" class="banner">{{ err }}</div>

    <div v-if="spans.length" class="trace-summary">
      <div class="ts-item"><span>总时长</span><b>{{ ms(totalMs) }}</b></div>
      <div class="ts-item"><span>span 数</span><b>{{ (data.spans || []).length }}</b></div>
      <div class="ts-item" v-for="(v, k) in data.by_kind" :key="k">
        <span>{{ KIND_LABEL[k] || k }}</span>
        <b>{{ v.count }} 次 · {{ ms(v.ms) }}<i v-if="v.cost"> · ${{ usd(v.cost) }}</i></b>
      </div>
    </div>

    <div v-if="slowest.length" class="trace-slow">
      <span class="ts-label">最慢三次</span>
      <span v-for="s in slowest" :key="s.id" class="slow-chip" @click="picked = s">
        {{ s.name }} · {{ ms(s.duration_ms) }}
      </span>
    </div>

    <div v-if="!spans.length" class="empty" style="padding:70px 0">
      <div style="font-size:12px;color:var(--muted)">还没有调用记录</div>
      <div style="margin-top:6px">项目跑起来后，每一次模型调用与工具执行都会在这里留下时间条</div>
    </div>

    <div v-else class="trace-scroll">
      <div class="trace-list" :style="{ width: (100 * scale) + '%' }">
        <div v-for="s in spans" :key="s.id" class="trace-row"
             :class="{ on: picked && picked.id === s.id, bad: s.status === 'error' }"
             @click="picked = picked && picked.id === s.id ? null : s">
          <div class="tr-name" :style="{ paddingLeft: (10 + s.depth * 14) + 'px' }">
            <span class="tr-dot" :style="{ background: KIND_COLOR[s.kind] || '#666' }"></span>
            <span class="tr-text">{{ s.name }}</span>
            <span class="tr-role" v-if="s.agent_key">{{ roleName(s.agent_key) }}</span>
          </div>
          <div class="tr-track">
            <div class="tr-bar"
                 :style="{ left: left(s) + '%', width: pct(s.duration_ms) + '%',
                           background: s.status === 'error' ? '#a4444a' : (KIND_COLOR[s.kind] || '#666') }">
            </div>
            <span class="tr-dur" :style="durStyle(s)">
              {{ ms(s.duration_ms) }}<i v-if="s.tokens"> · {{ s.tokens }}t</i>
            </span>
          </div>
        </div>
      </div>
    </div>

    <div v-if="picked" class="trace-detail">
      <div class="dd-head">
        <b>{{ picked.name }}</b>
        <button class="ghost sm" @click="picked = null">关闭</button>
      </div>
      <div class="dd-row"><span>类型</span><b>{{ KIND_LABEL[picked.kind] || picked.kind }}</b></div>
      <div class="dd-row"><span>状态</span><b>{{ picked.status }}</b></div>
      <div class="dd-row"><span>起点</span><b>+{{ ms(picked.offset_ms) }}</b></div>
      <div class="dd-row"><span>耗时</span><b>{{ ms(picked.duration_ms) }}</b></div>
      <div class="dd-row"><span>token</span><b>{{ picked.tokens }}</b></div>
      <div class="dd-row"><span>成本</span><b>${{ usd(picked.cost_usd) }}</b></div>
      <pre class="dd-note">{{ JSON.stringify(picked.attrs, null, 2) }}</pre>
    </div>
  </div>
</template>