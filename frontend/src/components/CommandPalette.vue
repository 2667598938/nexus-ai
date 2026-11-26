<script setup>
import { ref, computed, onMounted, onUnmounted, nextTick } from "vue";
import { rank } from "../algo/fuzzy";
import { agentRole } from "../theme";

const props = defineProps({
  projects: { type: Array, default: () => [] },
  tasks: { type: Array, default: () => [] },
  agents: { type: Array, default: () => [] },
  hasProject: { type: Boolean, default: false },
});
const emit = defineEmits(["view", "project", "action"]);

const open = ref(false);
const q = ref("");
const cursor = ref(0);
const inputEl = ref(null);

const VIEWS = [
  { id: "meeting", label: "协作会议室", hint: "消息流", alias: "meeting chat message hys" },
  { id: "board", label: "任务看板", hint: "状态列", alias: "board kanban rwkb" },
  { id: "dag", label: "任务依赖图", hint: "拓扑分层", alias: "dag graph ylt" },
  { id: "evidence", label: "文件与证据", hint: "工作区", alias: "files evidence wjyzj" },
  { id: "diff", label: "返工差异", hint: "Myers 差分", alias: "diff myers fgcy" },
  { id: "traces", label: "调用瀑布", hint: "span 时间轴", alias: "trace span waterfall dypb" },
  { id: "costs", label: "调用明细", hint: "核账", alias: "cost usage dymx" },
  { id: "providers", label: "模型接入", hint: "服务商", alias: "provider api key mxjr" },
  { id: "team", label: "团队配置", hint: "角色绑定", alias: "team role tdpz" },
];

const items = computed(() => {
  const out = [];
  VIEWS.forEach((v) => out.push({
    kind: "view", id: v.id, label: v.label, hint: v.hint, alias: v.alias, icon: "▤",
  }));
  props.projects.forEach((p) => out.push({
    kind: "project", id: p.id, label: p.name, hint: `${p.tasks_done}/${p.tasks_total} 任务`, icon: "◈",
  }));
  if (props.hasProject) {
    props.tasks.forEach((t) => out.push({
      kind: "task", id: t.id, label: t.title, hint: t.status, icon: "◇",
    }));
    [["start", "启动 / 继续推进"], ["pause", "暂停调度"], ["stop", "紧急停止全部"]].forEach(([k, l]) =>
      out.push({ kind: "action", id: k, label: l, hint: "操作", icon: "▶" }));
    props.agents.forEach((a) => out.push({
      kind: "agent", id: a.id, label: agentRole(a), hint: a.model || "未绑定", icon: "◉",
    }));
  }
  return out;
});

// 标题走子序列模糊匹配（可高亮命中位置），英文别名与副标题走包含匹配。
// 中文界面必须能用英文/拼音首字母找到东西，否则命令面板对半数用户是废的。
const results = computed(() => {
  const query = q.value.trim();
  if (!query) return items.value.slice(0, 24).map((i) => ({ item: i, score: 0, positions: [] }));
  const direct = rank(query, items.value, (x) => x.label, 24);
  const seen = new Set(direct.map((r) => r.item.kind + r.item.id));
  const lower = query.toLowerCase();
  const extra = items.value.filter((x) =>
    !seen.has(x.kind + x.id) &&
    ((x.alias || "").includes(lower) || (x.hint || "").toLowerCase().includes(lower)));
  return [...direct, ...extra.map((i) => ({ item: i, score: -1, positions: [] }))].slice(0, 24);
});

function key(e) {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
    e.preventDefault();
    open.value = !open.value;
    if (open.value) { q.value = ""; cursor.value = 0; nextTick(() => inputEl.value?.focus()); }
    return;
  }
  if (!open.value) return;
  if (e.key === "Escape") { open.value = false; e.preventDefault(); }
  else if (e.key === "ArrowDown") { cursor.value = Math.min(results.value.length - 1, cursor.value + 1); e.preventDefault(); }
  else if (e.key === "ArrowUp") { cursor.value = Math.max(0, cursor.value - 1); e.preventDefault(); }
  else if (e.key === "Enter") { run(results.value[cursor.value]?.item); e.preventDefault(); }
}

function run(item) {
  if (!item) return;
  open.value = false;
  if (item.kind === "view") emit("view", item.id);
  else if (item.kind === "project") emit("project", item.id);
  else if (item.kind === "action") emit("action", item.id);
  else if (item.kind === "task") emit("view", "dag");
  else if (item.kind === "agent") emit("view", "team");
}

function highlight(label, positions) {
  if (!positions || !positions.length) return [{ t: label, hit: false }];
  const set = new Set(positions);
  const out = [];
  for (let i = 0; i < label.length; i++) {
    const hit = set.has(i);
    const last = out[out.length - 1];
    if (last && last.hit === hit) last.t += label[i];
    else out.push({ t: label[i], hit });
  }
  return out;
}

onMounted(() => window.addEventListener("keydown", key));
onUnmounted(() => window.removeEventListener("keydown", key));
</script>

<template>
  <div v-if="open" class="cmdk-mask" @click.self="open = false">
    <div class="cmdk">
      <div class="cmdk-input">
        <span class="cmdk-icon">⌘</span>
        <input ref="inputEl" v-model="q" placeholder="搜视图、项目、任务、操作…"
               @input="cursor = 0" />
        <span class="cmdk-esc">Esc</span>
      </div>
      <div class="cmdk-list">
        <div v-if="!results.length" class="cmdk-empty">没有匹配项</div>
        <button v-for="(r, i) in results" :key="r.item.kind + r.item.id"
                class="cmdk-item" :class="{ on: i === cursor }"
                @mouseenter="cursor = i" @click="run(r.item)">
          <span class="ci-icon">{{ r.item.icon }}</span>
          <span class="ci-label">
            <span v-for="(seg, si) in highlight(r.item.label, r.positions)" :key="si"
                  :class="{ hit: seg.hit }">{{ seg.t }}</span>
          </span>
          <span class="ci-hint">{{ r.item.hint }}</span>
          <span class="ci-kind">{{ { view: "视图", project: "项目", task: "任务", action: "操作", agent: "成员" }[r.item.kind] }}</span>
        </button>
      </div>
      <div class="cmdk-foot">↑↓ 选择 · Enter 执行 · Ctrl+K 随时唤出</div>
    </div>
  </div>
</template>