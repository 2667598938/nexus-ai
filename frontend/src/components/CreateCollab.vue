<script setup>
import { ref, computed, watch, onMounted } from "vue";
import { api } from "../api";

const props = defineProps({
  providers: { type: Array, default: () => [] },
  initialBrief: { type: String, default: "" },
});
const emit = defineEmits(["created", "cancel"]);

const brief = ref(props.initialBrief || "");
const name = ref("");
const budget = ref(0.5);
const plan = ref(null);
const rows = ref([]);
const error = ref("");
const loading = ref(false);
const creating = ref(false);
const touchedName = ref(false);
let timer = null;

const CAP_CN = {
  chair: "主持裁决", plan: "范围规划", write_files: "写文件",
  run_tests: "跑验证", review: "独立审查", research: "检索取证", analyze: "数据分析",
};
const KIND_CN = {
  software: "软件 / 应用", game: "游戏 / 玩法", research: "研究 / 论文",
  data: "数据 / 分析", business: "商业 / 市场",
};
const EXAMPLES = ["研究一篇领域综述", "制定市场进入策略", "撰写项目申请书", "策划一款游戏产品"];

const readyProviders = computed(() =>
  props.providers.filter((p) => p.enabled !== false && Object.keys(p.models || {}).length)
);
const shownProviders = computed(() => {
  const real = readyProviders.value.filter((p) => p.kind !== "mock");
  return real.length ? real : readyProviders.value;
});
const uiProviders = computed(() => {
  const list = shownProviders.value.slice();
  for (const r of rows.value) {
    if (r.provider_id && !list.some((p) => p.id === r.provider_id)) {
      const p = props.providers.find((x) => x.id === r.provider_id);
      if (p) list.push(p);
    }
  }
  return list;
});
const distinctVendors = computed(() => new Set(rows.value.map((r) => r.provider_id)).size);
const canCreate = computed(() =>
  !creating.value && plan.value?.valid && rows.value.length &&
  rows.value.every((r) => r.provider_id && r.model) &&
  name.value.trim() && Number(budget.value) > 0
);

function capCn(c) { return CAP_CN[c] || c; }
function modelsOf(pid) {
  const p = props.providers.find((x) => x.id === pid);
  return p ? Object.keys(p.models || {}) : [];
}
function providerLabel(p) {
  return p.kind === "mock" ? p.name + "（模拟）" : p.name;
}
function onModelChange(row, raw) {
  const [pid, model] = String(raw).split("|");
  row.provider_id = pid;
  row.model = model;
}
function roleTone(i) {
  return ["tone0", "tone1", "tone2", "tone3", "tone4", "tone5"][i % 6];
}
function deriveName(text) {
  let t = text.trim().split(/[。！？\n，,]/)[0].trim();
  t = t.replace(/^(我想|我要|我需要|帮我|请帮我|请|需要|想要)?(开发|做|构建|设计|研究|写|策划|制定)?(一个|一款|一份|一篇)?/, "");
  return (t || text.trim()).slice(0, 22);
}

function applyPlan(p) {
  plan.value = p;
  rows.value = (p.members || []).map((m, i) => {
    const s = (p.suggested || []).find((x) => x.key === m.role_key);
    const pid = s?.provider_id || shownProviders.value[i % Math.max(1, shownProviders.value.length)]?.id || "";
    const model = s?.model || modelsOf(pid)[0] || "";
    return {
      key: m.role_key, label: m.label, capabilities: m.capabilities || [],
      tools: m.tools || [], provider_id: pid, model,
    };
  });
  if (!touchedName.value && brief.value.trim()) name.value = deriveName(brief.value);
  if (p.warnings?.length) error.value = p.warnings.join("；");
  else if (!p.valid) error.value = (p.errors || []).join("；");
  else error.value = "";
}

async function refreshPlan() {
  if (brief.value.trim().length < 4) return;
  loading.value = true;
  error.value = "";
  try {
    const p = await api.teamPlan({
      brief: brief.value.trim(),
      provider_ids: shownProviders.value.map((x) => x.id),
    });
    applyPlan(p);
  } catch (e) {
    plan.value = null;
    rows.value = [];
    error.value = String(e.message || e);
  } finally {
    loading.value = false;
  }
}

function schedulePlan() {
  clearTimeout(timer);
  timer = setTimeout(refreshPlan, 650);
}
watch(brief, schedulePlan);
watch(() => props.providers, () => {
  if (brief.value.trim().length >= 4 && !plan.value) refreshPlan();
}, { deep: true });
onMounted(() => { if (brief.value.trim().length >= 4) refreshPlan(); });

function useExample(text) {
  brief.value = text;
  refreshPlan();
}

async function create() {
  error.value = "";
  if (!canCreate.value) {
    if (!plan.value) error.value = "先写目标，让系统生成团队建议";
    else if (!plan.value.valid) error.value = "团队未通过硬约束：" + (plan.value.errors || []).join("；");
    else if (!rows.value.every((r) => r.provider_id && r.model)) error.value = "每位成员都要有服务商和模型";
    else if (!name.value.trim()) error.value = "项目名称不能为空";
    else if (!(Number(budget.value) > 0)) error.value = "预算必须大于 0";
    return;
  }
  creating.value = true;
  try {
    const used = [...new Set(rows.value.map((r) => r.provider_id))];
    const r = await api.create({
      name: name.value.trim().slice(0, 100),
      brief: brief.value.trim(),
      budget_usd: Number(budget.value),
      provider_ids: used,
      team: rows.value.map((x) => ({ key: x.key, provider_id: x.provider_id, model: x.model })),
      auto_mode: true,
      kind: plan.value?.kind || "",
      dynamic_team: true,
    });
    emit("created", r.id);
  } catch (e) {
    error.value = String(e.message || e);
  } finally {
    creating.value = false;
  }
}
</script>

<template>
  <div class="cc-page">
    <header class="cc-head">
      <div>
        <div class="cc-eyebrow">NEXUS · 新建协作</div>
        <h1>新建协作</h1>
        <p>写目标，系统给出团队建议；每一名成员都会真实调用模型。</p>
      </div>
      <button class="cc-ghost" @click="$emit('cancel')">返回项目</button>
    </header>

    <div v-if="error" class="cc-alert">
      <span>{{ error }}</span>
      <button class="cc-link" @click="error = ''">关闭</button>
    </div>

    <div class="cc-layout">
      <section class="cc-card">
        <label class="cc-label">项目目标</label>
        <textarea v-model="brief" maxlength="1000"
                  placeholder="例如：我想开发一个考研学习平台，包含学习计划、计时、错题管理和模拟测试。"></textarea>
        <div class="cc-count">{{ brief.length }} / 1000</div>
        <div class="cc-examples">
          <span>示例：</span>
          <button v-for="e in EXAMPLES" :key="e" class="cc-chip" @click="useExample(e)">{{ e }}</button>
        </div>

        <div class="cc-row2">
          <div>
            <label class="cc-label">项目名称</label>
            <input class="cc-input" v-model="name" maxlength="100" @input="touchedName = true" />
          </div>
          <div>
            <label class="cc-label">预算上限（美元）</label>
            <input class="cc-input" v-model.number="budget" type="number" min="0.0001" step="0.01" />
          </div>
        </div>

        <div class="cc-team-head">
          <div>
            <h2>AI 团队</h2>
            <p v-if="plan">
              领域判定 <b>{{ KIND_CN[plan.kind] || plan.kind }}</b>
              · {{ rows.length }} 名成员 · {{ distinctVendors }} 家服务商
              <span class="cc-ok" v-if="plan.valid">硬约束通过</span>
            </p>
            <p v-else>写完目标后自动生成，不调用模型、不扣费。</p>
          </div>
          <button class="cc-outline purple" :disabled="loading" @click="refreshPlan">
            {{ loading ? "分析中…" : "重新生成建议" }}
          </button>
        </div>

        <div v-if="loading" class="cc-empty">正在做零成本团队预演…</div>
        <div v-else-if="plan && rows.length" class="cc-table">
          <div class="cc-tr cc-th">
            <span>成员 / 职责</span><span>能力</span><span>模型</span>
          </div>
          <div v-for="(r, i) in rows" :key="r.key" class="cc-tr">
            <div class="cc-person">
              <span class="cc-ava" :class="roleTone(i)">{{ r.label.slice(0, 1) }}</span>
              <div>
                <b>{{ r.label }}</b>
                <small>{{ r.key }}</small>
              </div>
            </div>
            <div class="cc-caps">
              <i v-for="c in r.capabilities" :key="c">{{ capCn(c) }}</i>
            </div>
            <div class="cc-model-cell">
              <select class="cc-select" :value="r.provider_id + '|' + r.model"
                      @change="onModelChange(r, $event.target.value)">
                <optgroup v-for="p in uiProviders" :key="p.id" :label="providerLabel(p)">
                  <option v-for="m in Object.keys(p.models || {})" :key="p.id + m" :value="p.id + '|' + m">
                    {{ m }}
                  </option>
                </optgroup>
              </select>
            </div>
          </div>
        </div>
        <div v-else class="cc-empty">团队会在这里出现。你可以改模型，但不能保证没测过的服务商可连通。</div>

        <div class="cc-note">
          P2 只做真实消息协作，不执行文件写入或命令；这里展示的工具权限只是已记录的能力，执行能力在 P3 接入。
        </div>
      </section>

      <aside class="cc-side">
        <div class="cc-card cc-summary">
          <h3>创建摘要</h3>
          <div class="cc-sum-row"><span>领域</span><b>{{ KIND_CN[plan?.kind] || "待判定" }}</b></div>
          <div class="cc-sum-row"><span>成员</span><b>{{ rows.length }} 名</b></div>
          <div class="cc-sum-row"><span>服务商</span><b>{{ distinctVendors }} 家</b></div>
          <div class="cc-sum-row"><span>预算</span><b>${{ Number(budget || 0).toFixed(2) }}</b></div>
          <div class="cc-sum-row"><span>协作方式</span><b>用户主导</b></div>
          <p class="cc-foot-note">创建零成本；第一次真实发言才开始计费。</p>
        </div>
      </aside>
    </div>

    <footer class="cc-actions">
      <span>{{ rows.length }} 名成员 · {{ distinctVendors }} 家服务商 · 预算 ${{ Number(budget || 0).toFixed(2) }}</span>
      <button class="cc-primary big" :disabled="!canCreate" @click="create">
        {{ creating ? "创建中…" : "创建并进入工作台" }}
      </button>
    </footer>
  </div>
</template>

<style scoped>
.cc-page { height: 100%; overflow-y: auto; padding: 22px 28px 78px; background: #F5F7FA; color: #1F2430; }
.cc-head { max-width: 1180px; margin: 0 auto 14px; display: flex; align-items: flex-start; gap: 18px; }
.cc-eyebrow { font-size: 11px; letter-spacing: .12em; color: #7A8499; font-weight: 600; }
.cc-head h1 { margin: 4px 0 3px; font-size: 24px; letter-spacing: -.4px; }
.cc-head p { margin: 0; color: #667085; font-size: 12.5px; line-height: 1.6; }
.cc-head .cc-ghost { margin-left: auto; }

.cc-alert { max-width: 1180px; margin: 0 auto 10px; padding: 9px 12px; border-radius: 8px; background: #FFF4F4; border: 1px solid #F3C7C7; color: #B42318; font-size: 12px; display: flex; gap: 10px; }
.cc-alert .cc-link { margin-left: auto; }
.cc-layout { max-width: 1180px; margin: 0 auto; display: grid; grid-template-columns: minmax(0, 1fr) 286px; gap: 14px; align-items: start; }
.cc-card { background: #fff; border: 1px solid #E4E9F1; border-radius: 12px; box-shadow: 0 2px 10px rgba(23, 38, 65, .035); padding: 16px 18px; }
.cc-label { display: block; font-size: 11px; color: #667085; font-weight: 600; margin: 0 0 5px; }
textarea { width: 100%; min-height: 100px; resize: vertical; border: 1px solid #DFE5EF; border-radius: 8px; padding: 10px 11px; font-size: 13px; line-height: 1.7; color: #1F2430; background: #FCFDFF; outline: none; }
textarea:focus, .cc-input:focus { border-color: #8B7CF6; box-shadow: 0 0 0 3px rgba(108, 92, 231, .10); }
.cc-count { text-align: right; color: #98A2B3; font-size: 10.5px; margin-top: 3px; }
.cc-examples { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; margin-top: 6px; }
.cc-examples > span { color: #98A2B3; font-size: 10.5px; }
.cc-chip { border: 1px solid #E4E9F1; background: #F8FAFD; color: #667085; border-radius: 14px; padding: 3px 9px; font-size: 10.5px; cursor: pointer; }
.cc-chip:hover { border-color: #C9BFF8; color: #5A49D6; background: #F7F5FF; }
.cc-row2 { display: grid; grid-template-columns: 1.4fr 1fr; gap: 14px; margin-top: 12px; }
.cc-input { width: 100%; border: 1px solid #DFE5EF; border-radius: 8px; padding: 8px 10px; font-size: 12.5px; outline: none; }

.cc-team-head { display: flex; align-items: flex-start; gap: 10px; margin-top: 18px; padding-top: 13px; border-top: 1px solid #EFF2F7; }
.cc-team-head h2 { font-size: 15px; margin: 0 0 2px; }
.cc-team-head p { margin: 0; color: #7A8499; font-size: 10.5px; line-height: 1.5; }
.cc-team-head p b { color: #344054; }
.cc-ok { color: #0F7A55; background: #EAF8F1; border: 1px solid #C8EBD9; padding: 1px 5px; border-radius: 4px; font-size: 9.5px; }
.cc-team-head .cc-outline { margin-left: auto; }
.cc-outline { border: 1px solid #D8D0FA; background: #FAF8FF; color: #5A49D6; border-radius: 7px; padding: 5px 9px; font-size: 10.5px; cursor: pointer; white-space: nowrap; }
.cc-outline:disabled { opacity: .5; cursor: not-allowed; }

.cc-table { margin-top: 9px; border: 1px solid #E7ECF4; border-radius: 8px; overflow: hidden; }
.cc-tr { display: grid; grid-template-columns: 1.25fr 1.3fr 1.45fr; gap: 8px; align-items: center; padding: 8px 10px; border-top: 1px solid #EDF1F6; }
.cc-th { background: #F6F8FC; border-top: none; color: #98A2B3; font-size: 10px; font-weight: 600; }
.cc-tr:not(.cc-th):hover { background: #FBFCFE; }
.cc-person { display: flex; gap: 8px; align-items: center; min-width: 0; }
.cc-ava { width: 26px; height: 26px; border-radius: 7px; display: grid; place-items: center; font-size: 11px; font-weight: 700; flex: none; }
.cc-ava.tone0 { background: #EEE9FF; color: #5A49D6; }
.cc-ava.tone1 { background: #E8F2FF; color: #2563C9; }
.cc-ava.tone2 { background: #FFF0E4; color: #B25A18; }
.cc-ava.tone3 { background: #E7F8F0; color: #0F7A55; }
.cc-ava.tone4 { background: #FDEBEF; color: #B83B57; }
.cc-ava.tone5 { background: #EDF7EF; color: #3A7D44; }
.cc-person b { display: block; font-size: 12px; line-height: 1.25; }
.cc-person small { display: block; color: #A6AFBF; font-size: 9px; margin-top: 1px; }
.cc-caps { display: flex; gap: 3px; flex-wrap: wrap; }
.cc-caps i { font-style: normal; background: #F4F6FA; color: #667085; border: 1px solid #E8ECF4; border-radius: 4px; padding: 1px 5px; font-size: 9.5px; white-space: nowrap; }
.cc-select { width: 100%; border: 1px solid #DFE5EF; background: #fff; border-radius: 6px; padding: 5px 6px; font-size: 10.5px; color: #344054; outline: none; }
.cc-note { margin-top: 9px; color: #98A2B3; font-size: 10px; line-height: 1.5; }
.cc-empty { margin-top: 10px; padding: 16px 10px; border: 1px dashed #E1E6EF; border-radius: 8px; color: #98A2B3; font-size: 11px; text-align: center; }

.cc-side { position: sticky; top: 0; }
.cc-summary h3 { margin: 0 0 4px; font-size: 15px; }
.cc-sum-row { display: flex; justify-content: space-between; gap: 8px; padding: 8px 0; border-top: 1px solid #EFF2F7; font-size: 11px; color: #667085; }
.cc-sum-row b { color: #344054; text-align: right; }
.cc-primary { border: none; border-radius: 8px; background: #159A63; color: #fff; font-size: 12px; font-weight: 600; cursor: pointer; box-shadow: 0 3px 9px rgba(21, 154, 99, .18); }
.cc-primary:hover { background: #118652; }
.cc-primary:disabled { background: #B9DCCB; box-shadow: none; cursor: not-allowed; }
.cc-primary.big { width: 100%; margin-top: 12px; padding: 9px 12px; }
.cc-actions {
  position: sticky; bottom: 0; z-index: 3;
  max-width: 1180px; margin: 14px auto 0;
  display: flex; align-items: center; gap: 14px;
  padding: 10px 14px; border: 1px solid #E4E9F1; border-radius: 10px;
  background: rgba(250, 252, 255, .96); box-shadow: 0 4px 18px rgba(23, 38, 65, .07);
  backdrop-filter: blur(8px);
}
.cc-actions > span { color: #667085; font-size: 11px; }
.cc-actions .cc-primary.big { width: auto; margin: 0 0 0 auto; padding: 9px 22px; }
.cc-foot-note { margin: 7px 0 0; color: #98A2B3; font-size: 9.5px; line-height: 1.45; }
.cc-ghost { border: 1px solid #DFE5EF; background: #fff; color: #475467; border-radius: 7px; padding: 6px 11px; font-size: 11.5px; cursor: pointer; }
.cc-link { border: none; background: none; color: #7A8499; font-size: 11px; cursor: pointer; padding: 4px; }

@media (max-width: 1100px) {
  .cc-page { padding: 16px 16px 20px; }
  .cc-layout { grid-template-columns: 1fr; }
  .cc-side { position: static; }
}
@media (max-width: 760px) {
  .cc-row2 { grid-template-columns: 1fr; }
  .cc-tr { grid-template-columns: 1fr 1.2fr; }
  .cc-tr > :nth-child(3) { grid-column: span 2; }
  .cc-head h1 { font-size: 20px; }
}
</style>
