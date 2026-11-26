<script setup>
import { ref, computed, watch, onMounted } from "vue";

import { api } from "../api";
import { agentRole } from "../theme";

const props = defineProps({
  project: { type: Object, default: null },
  agents: { type: Array, default: () => [] },
  providers: { type: Array, default: () => [] },
  busy: { type: Boolean, default: false },
});
const emit = defineEmits(["save", "changed"]);

const rows = ref([]);
const msg = ref("");
const err = ref("");
const capList = ref([]);
const producing = ref([]);
const preview = ref(null);
const previewing = ref(false);
const adding = ref(false);
const showAdd = ref(false);
const draft = ref(blank());

const CAP_CN = {
  chair: "主持裁决", plan: "范围规划", write_files: "写文件",
  run_tests: "跑验证", review: "独立审查", research: "检索取证", analyze: "数据分析",
};
function capCn(c) { return CAP_CN[c] || c; }

function blank() {
  return { role_key: "", label: "", capabilities: [], charter: "",
           io_contract: "", acceptance: "", provider_id: "", model: "" };
}

function init() {
  rows.value = props.agents.map((a) => ({
    id: a.id, key: a.key, name: a.name, role: a.role,
    provider_id: a.provider_id, model: a.model, tools: (a.tools || []).join(" / "),
    capabilities: a.capabilities || [], charter: a.charter || "",
    capability_level: a.capability_level || "full", degraded_reason: a.degraded_reason || "",
  }));
}
watch(() => props.agents, init, { deep: true, immediate: true });

onMounted(async () => {
  try {
    const c = await api.caps();
    capList.value = c.capabilities || [];
    producing.value = c.producing || [];
  } catch (e) { err.value = String(e.message || e); }
});

function modelsOf(pid) {
  const p = props.providers.find((x) => x.id === pid);
  return p ? Object.keys(p.models || {}) : [];
}
function provName(pid) {
  const p = props.providers.find((x) => x.id === pid);
  return p ? p.name : "未绑定";
}
function onProviderChange(row) {
  const ms = modelsOf(row.provider_id);
  if (!ms.includes(row.model)) row.model = ms[0] || "";
}

// 独立性按**能力**判定，不再写死 dev / reviewer 两个角色名。
// 产出型成员与审查成员同厂商，交叉审查就只是形式。
const independence = computed(() => {
  const prod = rows.value.filter((r) => r.capabilities.some((c) => producing.value.includes(c)));
  const rev = rows.value.filter((r) => r.capabilities.includes("review"));
  if (!prod.length || !rev.length) return null;
  const prodVendors = new Set(prod.map((r) => r.provider_id));
  const independent = rev.filter((r) => !prodVendors.has(r.provider_id));
  return {
    ok: independent.length > 0,
    prodNames: [...new Set(prod.map((r) => provName(r.provider_id)))].join(" / "),
    revNames: [...new Set(rev.map((r) => provName(r.provider_id)))].join(" / "),
  };
});

const dirty = computed(() =>
  rows.value.some((r) => {
    const a = props.agents.find((x) => x.key === r.key);
    return a && (a.provider_id !== r.provider_id || a.model !== r.model);
  })
);
const distinct = computed(() => new Set(rows.value.map((r) => r.provider_id)).size);
const running = computed(() => props.project && props.project.status === "running");

function save() {
  const missing = rows.value.filter((r) => !r.provider_id || !r.model);
  if (missing.length) { msg.value = "还有角色没选服务商或模型：" + missing.map((m) => agentRole(m)).join("、"); return; }
  msg.value = "";
  emit("save", rows.value.map(({ key, provider_id, model }) => ({ key, provider_id, model })));
}

async function runPreview() {
  if (!props.project) return;
  previewing.value = true; err.value = "";
  try { preview.value = await api.teamPreview(props.project.id); }
  catch (e) { err.value = String(e.message || e); }
  previewing.value = false;
}

function toggleCap(c) {
  const s = new Set(draft.value.capabilities);
  s.has(c) ? s.delete(c) : s.add(c);
  draft.value.capabilities = [...s];
}

async function submitAdd() {
  err.value = "";
  if (!draft.value.role_key.trim()) { err.value = "角色标识不能为空"; return; }
  if (!draft.value.capabilities.length) { err.value = "必须选至少一项能力，否则该成员没有存在意义"; return; }
  if (!draft.value.charter.trim()) { err.value = "必须写明职责边界"; return; }
  adding.value = true;
  try {
    await api.addAgent(props.project.id, draft.value);
    draft.value = blank();
    showAdd.value = false;
    emit("changed");
  } catch (e) { err.value = String(e.message || e); }
  adding.value = false;
}

async function removeRow(r) {
  err.value = "";
  try { await api.removeAgent(props.project.id, r.id); emit("changed"); }
  catch (e) { err.value = String(e.message || e); }
}

async function restoreCapability(r) {
  err.value = "";
  try {
    await api.setCapability(props.project.id, r.id, "full", "");
    r.capability_level = "full";
    r.degraded_reason = "";
    emit("changed");
  } catch (e) { err.value = String(e.message || e); }
}
</script>

<template>
  <div class="settings">
    <div class="settings-inner">
      <div class="settings-head">
        <div>
          <h2>智能体团队{{ project ? " · " + project.name : "" }}</h2>
          <p>
            团队按项目目标动态组建，角色不限于软件开发那六个。引擎按<b>能力</b>调度，
            所以游戏策划、文献研究员、数值策划都能进来。每个成员必须有明确职责边界与能力，
            审查成员必须绑在与产出成员不同的厂商上，否则它只是在复述同一个模型的判断。
          </p>
        </div>
        <div class="head-btns">
          <button class="ghost" :disabled="!project || previewing" @click="runPreview">
            {{ previewing ? "分析中…" : "组建预演（不花钱）" }}
          </button>
          <button class="primary" :disabled="busy || !dirty" @click="save">
            {{ dirty ? "保存绑定" : "已是最新" }}
          </button>
        </div>
      </div>

      <div v-if="msg" class="settings-msg">{{ msg }}</div>
      <div v-if="err" class="settings-msg bad">{{ err }}</div>
      <div v-if="running" class="settings-msg">
        项目正在运行。增删成员需要先暂停，避免任务分派到不存在的成员；改绑模型仍可随时进行。
      </div>

      <div class="cross-note" :class="independence ? (independence.ok ? 'ok' : 'warn') : ''">
        <template v-if="independence">
          产出方 = {{ independence.prodNames }}，审查方 = {{ independence.revNames }} ·
          <b>{{ independence.ok ? "不同厂商，审查是独立判断" : "同一家厂商，交叉审查是形式上的" }}</b>
        </template>
        <template v-else>团队尚未创建，或缺少产出／审查成员</template>
        <span style="margin-left:auto;color:var(--faint)">
          {{ rows.length }} 名成员 · {{ distinct }} 家服务商
        </span>
      </div>

      <div v-if="preview" class="tp-box">
        <div class="tp-head">
          <b>领域判定：{{ preview.kind }}</b>
          <span class="chip" :class="preview.valid ? 'ok' : 'bad'">
            {{ preview.valid ? "通过硬约束" : "未通过" }}
          </span>
          <span class="tp-score">
            信号得分
            <i v-for="(v, k) in preview.scores" :key="k">{{ k }} {{ v }}</i>
          </span>
        </div>
        <div class="tp-line">建议团队：
          <b v-for="m in preview.members" :key="m.role_key" class="tp-m">{{ m.label }}</b>
        </div>
        <div v-if="preview.errors && preview.errors.length" class="tp-line bad">
          {{ preview.errors.join("；") }}
        </div>
        <div v-for="d in preview.dropped" :key="d" class="tp-drop">{{ d }}</div>
        <div class="tp-line dim">
          预演不调用模型、不花钱。当前团队与建议不一致时，可手动增删成员对齐。
        </div>
      </div>

      <div class="team-table">
        <div class="team-head">
          <span>职责 / 能力</span><span>服务商</span><span>模型</span><span>操作</span>
        </div>
        <div v-for="r in rows" :key="r.key" class="team-row">
          <div class="team-role">
            <b>{{ agentRole(r) }}</b>
            <span v-if="r.capability_level !== 'full'" class="cap-limited"
                  :title="r.degraded_reason || '该模型长期未稳定遵循结构化输出'">能力受限 · 仅发言</span>
            <div class="cap-chips">
              <i v-for="c in r.capabilities" :key="c" class="cap" :class="{ rev: c === 'review' }">
                {{ capCn(c) }}
              </i>
              <i v-if="!r.capabilities.length" class="cap none">未声明能力</i>
            </div>
            <div v-if="r.capability_level !== 'full'" class="degraded">
              {{ r.degraded_reason || "未记录原因" }}
              <button class="ghost sm" @click="restoreCapability(r)">恢复完整能力</button>
            </div>
            <div v-if="r.charter" class="charter">{{ r.charter }}</div>
          </div>
          <select class="input" v-model="r.provider_id" @change="onProviderChange(r)">
            <option value="" disabled>选择服务商</option>
            <option v-for="p in providers" :key="p.id" :value="p.id">{{ p.name }}{{ p.enabled ? "" : "（停用）" }}</option>
          </select>
          <select class="input" v-model="r.model">
            <option v-for="m in modelsOf(r.provider_id)" :key="m" :value="m">{{ m }}</option>
            <option v-if="!modelsOf(r.provider_id).length" value="">该服务商未配置模型</option>
          </select>
          <div class="team-tools">
            <div class="tools-line">{{ r.tools || "无工具" }}</div>
            <button class="danger sm" :disabled="running" @click="removeRow(r)">移除</button>
          </div>
        </div>
      </div>

      <div class="add-bar">
        <button class="ghost" :disabled="running || !project" @click="showAdd = !showAdd">
          {{ showAdd ? "收起" : "+ 新增智能体" }}
        </button>
        <span class="add-hint">新成员必须声明能力与职责边界；主持只能有一名，最后一名独立审查方不可移除。</span>
      </div>

      <div v-if="showAdd" class="add-form">
        <div class="grid2">
          <div>
            <label class="lbl">角色标识（小写字母/数字/下划线）</label>
            <input class="input" v-model="draft.role_key" placeholder="numeric_designer" />
          </div>
          <div>
            <label class="lbl">职责名（界面显示）</label>
            <input class="input" v-model="draft.label" placeholder="数值策划" />
          </div>
        </div>
        <label class="lbl">能力（引擎按此调度，至少一项）</label>
        <div class="cap-pick">
          <button v-for="c in capList" :key="c" class="cap-btn"
                  :class="{ on: draft.capabilities.includes(c) }" @click="toggleCap(c)">
            {{ capCn(c) }}
          </button>
        </div>
        <label class="lbl">职责边界（必填：只做什么、不做什么）</label>
        <input class="input" v-model="draft.charter" placeholder="只负责数值曲线与平衡，不改玩法" />
        <div class="grid2">
          <div>
            <label class="lbl">服务商</label>
            <select class="input" v-model="draft.provider_id" @change="onProviderChange(draft)">
              <option value="">自动选择可用服务商</option>
              <option v-for="p in providers" :key="p.id" :value="p.id">{{ p.name }}</option>
            </select>
          </div>
          <div>
            <label class="lbl">模型</label>
            <select class="input" v-model="draft.model">
              <option value="">自动</option>
              <option v-for="m in modelsOf(draft.provider_id)" :key="m" :value="m">{{ m }}</option>
            </select>
          </div>
        </div>
        <div class="add-actions">
          <button class="primary" :disabled="adding" @click="submitAdd">
            {{ adding ? "创建中…" : "创建成员" }}
          </button>
        </div>
      </div>

      <div class="team-foot">
        增删成员与改绑都会写进审计日志。改绑在项目运行时也允许，但已发出的请求仍用旧模型，下一轮才生效。
      </div>
    </div>
  </div>
</template>