<script setup>
import { ref, computed, onMounted, onUnmounted, nextTick } from "vue";
import { api } from "./api";
import Sidebar from "./components/Sidebar.vue";
import Meeting from "./components/Meeting.vue";
import Board from "./components/Board.vue";
import Evidence from "./components/Evidence.vue";
import RightPanel from "./components/RightPanel.vue";
import { PROJECT_STATUS } from "./theme";

const projects = ref([]);
const pid = ref("");
const detail = ref(null);
const messages = ref([]);
const view = ref("meeting");
const busy = ref(false);
const error = ref("");
const es = ref(null);

const project = computed(() => detail.value?.project || null);
const agents = computed(() => detail.value?.agents || []);
const tasks = computed(() => (detail.value?.tasks || []).slice().sort(byPriority));
const approvals = computed(() => detail.value?.approvals || []);

function byPriority(a, b) {
  return (a.priority ?? 2) - (b.priority ?? 2);
}

async function refreshAll() {
  projects.value = await api.projects();
  if (!pid.value && projects.value.length) await select(projects.value[0].id);
}

async function select(id) {
  pid.value = id;
  if (es.value) { es.value.close(); es.value = null; }
  const d = await api.detail(id);
  detail.value = d;
  messages.value = (d.messages || []).slice();
  connect(id);
}

function connect(id) {
  const conn = new EventSource(`/api/projects/${id}/stream`);
  conn.onmessage = (ev) => {
    let e;
    try { e = JSON.parse(ev.data); } catch { return; }
    handle(e);
  };
  conn.onerror = () => { /* EventSource 会自动重连 */ };
  es.value = conn;
}

function handle(e) {
  if (!detail.value) return;
  if (e.type === "agent:message") {
    if (e.id && messages.value.some((m) => m.id === e.id)) return;
    messages.value.push({
      id: e.id, sender_name: e.agent, msg_type: e.msg_type, content: e.content,
      model: e.model, cost_usd: e.cost || 0, tokens: e.tokens || 0,
      sender_agent_id: agentKeyToId(e.agent),
    });
    scrollBottom();
  } else if (e.type === "task:update") {
    const t = tasks.value.find((x) => x.id === e.id);
    if (t) t.status = e.status;
    else if (pid.value) api.detail(pid.value).then((d) => { detail.value = d; });
  } else if (e.type === "tasks:created" || e.type === "task:done" || e.type === "task:rework") {
    if (pid.value) api.detail(pid.value).then((d) => { detail.value = d; messages.value = mergeMessages(messages.value, d.messages); });
  } else if (e.type === "run:status") {
    detail.value.project.status = e.status;
  } else if (e.type === "usage") {
    detail.value.project.spent_usd = e.spent;
    detail.value.project.reserved_usd = e.reserved;
  } else if (e.type === "approval" || e.type === "blocked" || e.type === "error") {
    if (pid.value) api.detail(pid.value).then((d) => { detail.value = d; });
  } else if (e.type === "audit:denied") {
    error.value = `安全策略拦截：${e.tool} ${e.path || e.cmd || ""}`;
  }
}

function mergeMessages(local, remote) {
  const map = new Map();
  (remote || []).forEach((m) => map.set(m.id, m));
  (local || []).forEach((m) => { if (m.id && !map.has(m.id)) map.set(m.id, m); });
  return Array.from(map.values()).sort((a, b) => (a.created_at || "").localeCompare(b.created_at || ""));
}

function agentKeyToId(name) {
  const a = agents.value.find((x) => x.name === name);
  return a ? a.id : "user";
}

function scrollBottom() {
  nextTick(() => {
    const el = document.querySelector(".meeting");
    if (el) el.scrollTop = el.scrollHeight;
  });
}

async function act(kind) {
  if (!pid.value) return;
  busy.value = true;
  error.value = "";
  try {
    if (kind === "start") await api.start(pid.value);
    if (kind === "pause") await api.pause(pid.value);
    if (kind === "resume") await api.resume(pid.value);
    if (kind === "stop") await api.stop(pid.value);
    if (kind === "unlock") await api.unlock(pid.value);
    const d = await api.detail(pid.value);
    detail.value = d;
  } catch (e) {
    error.value = String(e.message || e);
  } finally {
    busy.value = false;
  }
}

async function say(text) {
  if (!pid.value || !text.trim()) return;
  try {
    await api.say(pid.value, text.trim());
  } catch (e) {
    error.value = String(e.message || e);
  }
}

async function decide(id, approved) {
  try {
    await api.decide(id, approved, approved ? "人工批准继续" : "人工驳回");
    const d = await api.detail(pid.value);
    detail.value = d;
  } catch (e) {
    error.value = String(e.message || e);
  }
}

/* ---------- 新建项目 ---------- */
const form = ref({ name: "", brief: "", constraints: "", budget_usd: 1.0 });

async function createProject() {
  error.value = "";
  if (!form.value.name.trim() || !form.value.brief.trim()) {
    error.value = "项目名称与需求描述都不能为空";
    return;
  }
  busy.value = true;
  try {
    const r = await api.create(form.value);
    await refreshAll();
    await select(r.id);
    form.value = { name: "", brief: "", constraints: "", budget_usd: 1.0 };
  } catch (e) {
    error.value = String(e.message || e);
  } finally {
    busy.value = false;
  }
}

onMounted(async () => {
  try { await refreshAll(); } catch (e) { error.value = String(e.message || e); }
});
onUnmounted(() => { if (es.value) es.value.close(); });
</script>

<template>
  <div class="topbar">
    <div class="brand">NEXUS<span>.</span>AI</div>
    <div class="crumb" v-if="project">项目 / {{ project.name }}</div>
    <div class="spacer"></div>
    <div v-if="project" style="font-size:12px;color:var(--sub)">
      <span class="dot" :class="project.status"></span>
      {{ PROJECT_STATUS[project.status] || project.status }}
      <span v-if="project.emergency_stop" style="color:var(--err)"> · 已急停</span>
    </div>
  </div>

  <div v-if="project" class="workspace">
    <Sidebar :projects="projects" :pid="pid" :agents="agents" :view="view"
             @select="select" @view="view = $event" />

    <div class="main">
      <div class="view-tabs">
        <button :class="{ on: view === 'meeting' }" @click="view = 'meeting'">协作会议室</button>
        <button :class="{ on: view === 'board' }" @click="view = 'board'">任务看板</button>
        <button :class="{ on: view === 'evidence' }" @click="view = 'evidence'">文件与证据</button>
      </div>
      <div v-if="error" style="margin:8px 24px 0;color:var(--err);font-size:12px">{{ error }}</div>
      <Meeting v-if="view === 'meeting'" :messages="messages" :agents="agents"
               :status="project.status" @say="say" />
      <Board v-if="view === 'board'" :tasks="tasks" :agents="agents" />
      <Evidence v-if="view === 'evidence'" :pid="pid" />
    </div>

    <RightPanel :project="project" :tasks="tasks" :approvals="approvals" :busy="busy"
                @act="act" @decide="decide" />
  </div>

  <div v-else class="login-box">
    <h2>创建第一个项目</h2>
    <p>系统会真实调度多个智能体：讨论 → 冻结决策 → 拆任务 → 写文件 → 跑测试 → 独立审查 → 返工或验收。</p>
    <label>项目名称</label>
    <input v-model="form.name" placeholder="例如：待办事项应用" />
    <label>需求与目标</label>
    <textarea v-model="form.brief" placeholder="支持新增、完成、删除，刷新后数据不丢失"></textarea>
    <label>约束（可选）</label>
    <input v-model="form.constraints" placeholder="单页、零依赖、不联网" />
    <label>预算（美元）</label>
    <input v-model.number="form.budget_usd" type="number" step="0.01" min="0.0001" />
    <div style="margin-top:16px;display:flex;gap:8px;align-items:center">
      <button class="primary" :disabled="busy" @click="createProject">创建并进入工作台</button>
      <span v-if="error" style="color:var(--err);font-size:12px">{{ error }}</span>
    </div>
  </div>
</template>
