<script setup>
import { ref, computed, onMounted, onUnmounted, nextTick } from "vue";
import { api } from "./api";
import Sidebar from "./components/Sidebar.vue";
import Meeting from "./components/Meeting.vue";
import Board from "./components/Board.vue";
import Evidence from "./components/Evidence.vue";
import RightPanel from "./components/RightPanel.vue";
import Providers from "./components/Providers.vue";
import Team from "./components/Team.vue";
import Costs from "./components/Costs.vue";
import DagView from "./components/DagView.vue";
import Traces from "./components/Traces.vue";
import DiffView from "./components/DiffView.vue";
import CommandPalette from "./components/CommandPalette.vue";
import Delivery from "./components/Delivery.vue";
import CreateCollab from "./components/CreateCollab.vue";
import { PROJECT_STATUS, agentColor, agentRole, roleChar } from "./theme";

const projects = ref([]);
const providers = ref([]);
const pid = ref("");
const detail = ref(null);
const messages = ref([]);
const deliveries = ref([]);
const budget = ref(null);
const guard = ref("go");
const view = ref("meeting");
const creating = ref(false);
const createBrief = ref("");
const busy = ref(false);
const error = ref("");
const activity = ref("");
const es = ref(null);
const rightOpen = ref(false);
const menuOpen = ref(false);

const project = computed(() => detail.value?.project || null);
const agents = computed(() => detail.value?.agents || []);
const tasks = computed(() => (detail.value?.tasks || []).slice().sort(byPriority));
const approvals = computed(() => detail.value?.approvals || []);
const running = computed(() => project.value?.status === "running");
// P2 项目：只做真实协作通信，不跑旧任务流水线
const chatMode = computed(() => project.value?.mode === "chat");
const chatStatusText = computed(() => {
  const p = project.value;
  if (!p) return "";
  if (p.emergency_stop) return "已急停";
  if (p.status === "paused") return "已暂停";
  if (p.status === "completed") return "已完成";
  if (p.status === "stopped") return "已停止";
  if (p.status === "blocked") return "已阻塞";
  if (p.status === "draft") return "待开始";
  return "协作中";
});
const legacy = computed(() => !!project.value?.legacy_pipeline);
const canStart = computed(() => !chatMode.value && !legacy.value && project.value && ["draft", "paused", "blocked"].includes(project.value.status) && !project.value.emergency_stop);
const spentPct = computed(() => {
  const p = project.value;
  if (!p || !p.budget_usd) return 0;
  return Math.min(100, Math.round(((p.spent_usd || 0) / p.budget_usd) * 100));
});

function usd(v) {
  const n = Number(v || 0);
  return n > 0 && n < 0.01 ? n.toFixed(4) : n.toFixed(2);
}

function byPriority(a, b) {
  return (a.priority ?? 2) - (b.priority ?? 2);
}

async function loadProviders() {
  try { providers.value = await api.providers(); }
  catch (e) { error.value = String(e.message || e); }
}

async function refreshAll() {
  await loadProviders();
  projects.value = await api.projects();
  if (!pid.value && projects.value.length) await select(projects.value[0].id);
  // 没有任何项目时，不再让新用户落到旧登录表单，直接进入新建协作向导。
  else if (!projects.value.length && !creating.value) startCreate();
}

function chatGuardOf(p) {
  if (!p) return "go";
  if (p.emergency_stop || p.status === "stopped") return "stopped";
  if (p.status === "blocked") return "budget";
  if ((p.spent_usd || 0) + (p.reserved_usd || 0) >= (p.budget_usd || 0)) return "budget";
  return "go";
}

async function select(id) {
  pid.value = id;
  rightOpen.value = false;
  menuOpen.value = false;
  if (es.value) { es.value.close(); es.value = null; }
  const d = await api.detail(id);
  detail.value = d;
  messages.value = (d.messages || []).slice();
  guard.value = chatGuardOf(d.project);
  await refreshChatState();
  connect(id);
}

async function refreshChatState() {
  if (!pid.value) return;
  try {
    const r = await api.deliveries(pid.value);
    deliveries.value = r.deliveries || [];
  } catch (e) { /* 台账失败不影响聊天 */ }
  try { budget.value = await api.budget(pid.value); }
  catch (e) { /* 老项目可能没有调用表数据 */ }
}

function connect(id) {
  const conn = new EventSource(`/api/projects/${id}/stream`);
  // 断线时浏览器会自动重连，但重连期间错过的消息不会自己补回来，
  // 页面就会缺一截、看起来像"没跑"。重连成功后重新拉一次全量并按 id 合并。
  conn.onopen = async () => {
    try {
      const d = await api.detail(id);
      detail.value = d;
      messages.value = mergeMessages(messages.value, d.messages);
      await refreshChatState();
    } catch (e) { /* 拉取失败就等下一次事件 */ }
  };
  conn.onmessage = (ev) => {
    let e;
    try { e = JSON.parse(ev.data); } catch { return; }
    handle(e);
  };
  conn.onerror = () => {};
  es.value = conn;
}

function handle(e) {
  if (!detail.value) return;
  if (e.type === "agent:message") {
    if (e.id && messages.value.some((m) => m.id === e.id)) return;
    messages.value.push({
      id: e.id, sender_name: e.agent, msg_type: e.msg_type, content: e.content,
      model: e.model, cost_usd: e.cost || 0, tokens: e.tokens || 0,
      created_at: new Date().toISOString(),
      sender_type: e.agent === "你" ? "user" : "agent",
      sender_agent_id: agentKeyToId(e.agent),
      addressee_ids: e.addressees || [],
      meta: e.delivery_id ? { delivery_id: e.delivery_id } : {},
    });
    if (e.cost || e.tokens) refreshChatState();
    if (view.value === "meeting") scrollBottom();
  } else if (e.type === "chat:blocked") {
    guard.value = e.reason || "stopped";
    error.value = `交流被拒绝：${e.detail || e.reason}`;
  } else if (e.type === "chat:paused") {
    guard.value = "budget";
    error.value = e.detail || "预算不足，已停止新的付费调用";
    refreshChatState();
  } else if (e.type === "chat:error") {
    error.value = `模型调用异常：${e.detail || ""}`;
  } else if (e.type === "agent:start") {
    activity.value = `${e.agent || ""} 正在调用 ${e.provider || ""} ${e.model || ""}`.trim();
  } else if (e.type === "task:update") {
    const t = tasks.value.find((x) => x.id === e.id);
    if (t) t.status = e.status;
    else if (pid.value) api.detail(pid.value).then((d) => { detail.value = d; });
  } else if (e.type === "tasks:created" || e.type === "task:done" || e.type === "task:rework") {
    if (pid.value) api.detail(pid.value).then((d) => { detail.value = d; messages.value = mergeMessages(messages.value, d.messages); });
  } else if (e.type === "run:status") {
    detail.value.project.status = e.status;
    guard.value = chatGuardOf(detail.value.project);
  } else if (e.type === "usage") {
    detail.value.project.spent_usd = e.spent;
    detail.value.project.reserved_usd = e.reserved;
    guard.value = chatGuardOf(detail.value.project);
  } else if (e.type === "approval" || e.type === "blocked" || e.type === "error") {
    if (pid.value) api.detail(pid.value).then((d) => { detail.value = d; });
  } else if (e.type === "audit:denied") {
    error.value = `安全策略拦截：${e.tool} ${e.path || e.cmd || ""}`;
  } else if (e.type === "code:chunk") {
    activity.value = `正在写 ${e.path} · 第 ${e.part} 块 · ${e.bytes} 字节`;
  } else if (e.type === "code:repair") {
    activity.value = `语法门禁：${e.path} ${e.ok ? "已修复" : "仍有错"}`;
  } else if (e.type === "wave:start") {
    activity.value = `并行执行 ${e.ids.length} 个任务`;
  } else if (e.type === "wave:end") {
    activity.value = "";
  } else if (e.type === "dag:update") {
    if (view.value === "dag" && pid.value) api.detail(pid.value).then((d) => { detail.value = d; });
  } else if (e.type === "task:failed" || e.type === "task:error") {
    activity.value = "";
  }
}

function mergeMessages(local, remote) {
  const map = new Map();
  (remote || []).forEach((m) => map.set(m.id, m));
  (local || []).forEach((m) => { if (m.id && !map.has(m.id)) map.set(m.id, m); });
  return Array.from(map.values()).sort((a, b) => (a.created_at || "").localeCompare(b.created_at || ""));
}

function agentKeyToId(name) {
  const a = agents.value.find((x) =>
    x.display_name === name || x.role === name || x.key === name || x.name === name);
  return a ? a.id : "user";
}

function scrollBottom() {
  nextTick(() => {
    const el = document.querySelector(".meeting");
    if (el) el.scrollTop = el.scrollHeight;
  });
}

function openPalette() {
  window.dispatchEvent(new KeyboardEvent("keydown", { key: "k", ctrlKey: true }));
}

async function act(kind) {
  if (!pid.value) return;
  if (kind === "stop" && !window.confirm("停止全部会结束当前聊天与所有待处理投递，之后需要解除急停才能继续。确定停止？")) return;
  menuOpen.value = false;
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
    guard.value = chatGuardOf(d.project);
  } catch (e) {
    error.value = String(e.message || e);
  } finally {
    busy.value = false;
  }
}

async function say(payload) {
  if (!pid.value) return;
  const content = typeof payload === "string" ? payload : (payload.content || "");
  if (!content.trim()) return;
  const cid = (payload && payload.clientMessageId) || "";
  const quoteOf = (payload && payload.quoteOf) || "";
  const supersede = !!(payload && payload.supersede);
  try {
    const r = await api.say(pid.value, content.trim(), cid, quoteOf, supersede);
    if (r.guard && r.guard !== "go") guard.value = r.guard;
    // 新建聊天项目第一条消息真正触发协作后，后端把 draft 推成 running；
    // 这里同步本地状态，避免界面仍显示“待开始”。
    if (r.scheduled && chatMode.value && detail.value?.project?.status === "draft") {
      detail.value.project.status = "running";
    }
    if (r.id && !messages.value.some((m) => m.id === r.id)) {
      messages.value.push({
        id: r.id, sender_name: "你", msg_type: "decision",
        content: content.trim(), sender_agent_id: "user", sender_type: "user",
        addressee_ids: r.addressees || [], quote_of: quoteOf,
        created_at: new Date().toISOString(),
      });
    }
    if (r.dup) error.value = "这是重复提交，已返回原消息，未再次调用模型";
    if (supersede && quoteOf) {
      const old = messages.value.find((m) => m.id === quoteOf);
      if (old) old.state = "superseded";
    }
    await refreshChatState();
    scrollBottom();
  } catch (e) {
    error.value = String(e.message || e);
  }
}

async function requeueDelivery(id) {
  if (!pid.value) return;
  try {
    await api.requeueDelivery(pid.value, id);
    await refreshChatState();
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

async function retryTask(taskId) {
  if (!pid.value) return;
  busy.value = true;
  error.value = "";
  try {
    await api.retryTask(pid.value, taskId);
    const d = await api.detail(pid.value);
    detail.value = d;
    error.value = "已重置该任务，团队正在重试";
  } catch (e) {
    const msg = String(e.message || e);
    // 重试超过 3 轮后端会拒绝（每轮都是真实花钱），这时要求写明理由再发。
    if (msg.includes("已经人工重试") || msg.includes("409")) {
      const reason = window.prompt(`${msg}\n\n这次重试要解决什么根因？请写明理由（至少 6 个字）`);
      if (reason && reason.trim().length >= 6) {
        try {
          await api.retryTask(pid.value, taskId, reason.trim());
          const d = await api.detail(pid.value);
          detail.value = d;
          error.value = "已带理由重置，团队正在重试";
          return;
        } catch (e2) { error.value = String(e2.message || e2); return; }
      }
      error.value = "已取消：未填理由，任务保持原状态";
      return;
    }
    error.value = msg;
  } finally {
    busy.value = false;
  }
}

async function reloadDetail() {
  if (!pid.value) return;
  try {
    const d = await api.detail(pid.value);
    detail.value = d;
    messages.value = mergeMessages(messages.value, d.messages);
  } catch (e) { error.value = String(e.message || e); }
}

async function saveTeam(assignments) {  if (!pid.value) return;
  busy.value = true;
  error.value = "";
  try {
    const r = await api.saveTeam(pid.value, assignments);
    const d = await api.detail(pid.value);
    detail.value = d;
    if (r.changed?.length) error.value = "已改绑：" + r.changed.join("；");
  } catch (e) {
    error.value = String(e.message || e);
  } finally {
    busy.value = false;
  }
}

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

function startCreate(brief = "") {
  createBrief.value = String(brief || "");
  creating.value = true;
  view.value = "meeting";
  rightOpen.value = false;
  menuOpen.value = false;
}
function cancelCreate() {
  creating.value = false;
  createBrief.value = "";
}
function navTo(v) {
  if (!project.value) return;
  creating.value = false;
  view.value = v;
  menuOpen.value = false;
  rightOpen.value = false;
}
async function selectProject(id) {
  creating.value = false;
  view.value = "meeting";
  await select(id);
}
async function onCreated(id) {
  creating.value = false;
  createBrief.value = "";
  await refreshAll();
  await select(id);
  view.value = "meeting";
}

function onDocClick(e) {
  if (!e.target.closest(".ph-menu-wrap")) menuOpen.value = false;
}
onMounted(async () => {
  document.addEventListener("click", onDocClick);
  try { await refreshAll(); } catch (e) { error.value = String(e.message || e); }
});
onUnmounted(() => {
  document.removeEventListener("click", onDocClick);
  if (es.value) es.value.close();
});
</script>

<template>
  <div v-if="project || creating" class="workspace" :class="{ 'create-shell': creating }">
    <Sidebar :projects="projects" :pid="pid" :agents="agents"
             :active-view="creating ? 'create' : view" :has-project="!!project"
             @select="selectProject" @create="startCreate()" @nav="navTo" />

    <div class="main">
      <CreateCollab v-if="creating" :providers="providers" :initial-brief="createBrief"
                    @created="onCreated" @cancel="cancelCreate" />

      <template v-else-if="project">
        <div class="project-head">
          <div class="ph-icon">{{ chatMode ? "◈" : "▣" }}</div>
          <div class="ph-main">
            <div class="ph-title-row">
              <h1 class="ph-title">{{ project.name }}</h1>
              <span class="ph-badge" :class="project.emergency_stop ? 'blocked' : project.status">
                <i></i>{{ chatMode ? chatStatusText : (PROJECT_STATUS[project.status] || project.status) }}
              </span>
            </div>
            <p class="ph-brief">{{ project.brief || "暂无项目描述" }}</p>
            <div class="ph-meta">
              <span class="ph-budget">预算 <b>${{ (project.spent_usd || 0).toFixed(4) }}</b> / ${{ usd(project.budget_usd) }} · {{ spentPct }}%</span>
              <span class="ph-sep">·</span>
              <span>{{ agents.length }} 位成员</span>
              <span v-if="chatMode" class="ph-tag">真实协作通信</span>
              <span v-if="legacy" class="ph-tag warn">旧项目 · 只读</span>
              <span v-if="activity && running" class="ph-activity"><i class="spin"></i>{{ activity }}</span>
            </div>
          </div>
          <div class="ph-actions">
            <button v-if="chatMode && project.status === 'running' && !project.emergency_stop"
                    class="action-primary" :disabled="busy" @click="act('pause')">暂停派生</button>
            <button v-if="chatMode && project.status === 'paused'" class="action-primary"
                    :disabled="busy" @click="act('resume')">恢复派生</button>
            <button v-if="canStart" class="action-primary" :disabled="busy"
                    @click="act(project.status === 'paused' ? 'resume' : 'start')">
              {{ project.status === 'draft' ? '启动' : '继续' }}
            </button>
            <button v-if="project.emergency_stop" class="action-secondary" :disabled="busy" @click="act('unlock')">解除急停</button>
            <button class="icon-btn info-btn" title="项目信息" @click="rightOpen = true">i</button>
            <div class="ph-menu-wrap">
              <button class="icon-btn" title="更多操作" @click.stop="menuOpen = !menuOpen">⋯</button>
              <div v-if="menuOpen" class="ph-menu">
                <button @click="view = 'team'; menuOpen = false">成员设置</button>
                <button @click="view = 'providers'; menuOpen = false">模型接入</button>
                <button v-if="!chatMode" @click="view = 'costs'; menuOpen = false">调用明细</button>
                <div class="menu-sep"></div>
                <button v-if="['draft','running','paused','blocked'].includes(project.status)"
                        class="danger" :disabled="busy || project.emergency_stop" @click="act('stop')">停止全部</button>
              </div>
            </div>
          </div>
        </div>

        <div v-if="agents.length" class="member-strip">
          <span class="ms-label">{{ agents.length }} 位成员</span>
          <span v-for="a in agents" :key="a.id" class="ms-chip" :title="a.role + ' · ' + a.model">
            <span class="ms-ava" :style="{ background: agentColor(a) }">{{ roleChar(a) }}</span>
            <span class="ms-name">{{ agentRole(a) }}</span>
            <span v-if="a.capability_level === 'limited'" class="ms-limited">受限</span>
          </span>
          <button class="ms-manage" @click="view = 'team'">管理团队</button>
        </div>

        <div class="tabs">
          <div class="tab-scroll">
            <button :class="{ on: view === 'meeting' }" @click="view = 'meeting'">{{ chatMode ? "团队对话" : "协作会议室" }}</button>
            <template v-if="!chatMode">
              <button :class="{ on: view === 'board' }" @click="view = 'board'">任务看板</button>
              <button :class="{ on: view === 'dag' }" @click="view = 'dag'">依赖图</button>
              <button :class="{ on: view === 'evidence' }" @click="view = 'evidence'">文件与证据</button>
              <button :class="{ on: view === 'diff' }" @click="view = 'diff'">返工差异</button>
              <button :class="{ on: view === 'traces' }" @click="view = 'traces'">调用瀑布</button>
              <button :class="{ on: view === 'costs' }" @click="view = 'costs'">调用明细</button>
            </template>
            <button :class="{ on: view === 'providers' }" @click="view = 'providers'">模型接入</button>
            <button :class="{ on: view === 'team' }" @click="view = 'team'">团队配置</button>
            <button v-if="!chatMode" :class="{ on: view === 'delivery' }" @click="view = 'delivery'">交付中心</button>
          </div>
          <div class="tab-end">
            <span class="tab-meta">
              {{ chatMode ? messages.length + " 条消息" + (deliveries.filter(d => d.state === 'pending').length ? " · " + deliveries.filter(d => d.state === 'pending').length + " 待处理" : "") : tasks.length + " 任务 · " + messages.length + " 条记录" }}
            </span>
            <button class="cmdk-hint" @click="openPalette">⌘ K</button>
          </div>
        </div>

        <div v-if="error" class="banner">
          <span>{{ error }}</span>
          <button class="ghost sm" style="margin-left:auto" @click="error = ''">关闭</button>
        </div>

        <Meeting v-if="view === 'meeting'" :messages="messages" :agents="agents"
                 :status="project.status" :running="running && !chatMode" :deliveries="deliveries"
                 :legacy="legacy" :mode="project.mode" :guard="guard" @say="say" />
        <Board v-if="view === 'board'" :tasks="tasks" :agents="agents" @retry="retryTask" />
        <DagView v-if="view === 'dag'" :pid="pid" :tasks="detail.tasks || []" />
        <Evidence v-if="view === 'evidence'" :pid="pid" />
        <DiffView v-if="view === 'diff'" :pid="pid" />
        <Traces v-if="view === 'traces'" :pid="pid" />
        <Costs v-if="view === 'costs'" :pid="pid" />
        <Providers v-if="view === 'providers'" :providers="providers" @refresh="loadProviders" />
        <Delivery v-if="view === 'delivery'" :pid="pid" :agents="agents" :tasks="tasks" @goto="view = $event.view" />
        <Team v-if="view === 'team'" :project="project" :agents="agents" :providers="providers"
              :busy="busy" @save="saveTeam" @changed="reloadDetail" />
      </template>
    </div>

    <div v-if="rightOpen" class="right-scrim" @click="rightOpen = false"></div>
    <RightPanel v-if="project && !creating" :project="project" :tasks="tasks" :approvals="approvals" :agents="agents" :busy="busy"
                :deliveries="deliveries" :budget="budget" :messages="messages" :drawer="rightOpen"
                :class="{ open: rightOpen }"
                @act="act" @decide="decide" @requeue="requeueDelivery" @close="rightOpen = false" />

    <CommandPalette v-if="project && !creating" :projects="projects" :tasks="tasks" :agents="agents" :has-project="!!project"
                    @view="view = $event" @project="selectProject" @action="act" />
  </div>

  <div v-else class="login-wrap">
    <div class="login-box">
      <div class="eyebrow">NEXUS · 多智能体协作工作空间</div>
      <h2>创建第一个协作项目</h2>
      <p>
        你向主控提出目标，主控按需要点名其他成员；被点名的成员会真实调用模型作答，
        并可以继续点名别人。每条发言、每次调用与费用都落库可追溯。
      </p>
      <label>项目名称</label>
      <input v-model="form.name" placeholder="例如：待办事项应用" />
      <label>需求与目标</label>
      <textarea v-model="form.brief" placeholder="支持新增、完成、删除；刷新后数据不丢失"></textarea>
      <label>约束（可选）</label>
      <input v-model="form.constraints" placeholder="单页、零依赖、不联网" />
      <label>预算（美元）</label>
      <input v-model.number="form.budget_usd" type="number" step="0.01" min="0.0001" />
      <div class="row">
        <button class="primary" :disabled="busy" @click="createProject">创建并进入工作台</button>
        <span v-if="error" class="err">{{ error }}</span>
      </div>
    </div>
  </div>
</template>
