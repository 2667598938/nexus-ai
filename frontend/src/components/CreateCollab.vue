<script setup>
import { ref, computed, watch, onMounted } from "vue";
import { api } from "../api";

const props = defineProps({
  providers: { type: Array, default: () => [] },
  initialBrief: { type: String, default: "" },
});
const emit = defineEmits(["created", "cancel"]);

const steps = ["描述目标与组建团队", "确认配置与协作方式", "开始协作"];
const step = ref(1);
const brief = ref(props.initialBrief || "");
const name = ref("");
const budget = ref(0.5);
const kind = ref("");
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
const TOOL_CN = { files: "文件读写", shell: "命令执行" };
const KIND_CN = {
  software: "软件 / 应用", game: "游戏 / 玩法", research: "研究 / 论文",
  data: "数据 / 分析", business: "商业 / 市场",
};
const EXAMPLES = [
  "研究一篇领域综述", "制定市场进入策略", "撰写项目申请书", "策划一款游戏产品",
];

const readyProviders = computed(() =>
  props.providers.filter((p) => p.enabled !== false && Object.keys(p.models || {}).length)
);
// mock 只作兜底：有真实厂商时，不让模拟器抢在推荐列表里。
const shownProviders = computed(() => {
  const real = readyProviders.value.filter((p) => p.kind !== "mock");
  return real.length ? real : readyProviders.value;
});
const distinctVendors = computed(() => new Set(rows.value.map((r) => r.provider_id)).size);
// 预演可能给第 5 名成员兜底模拟器；下拉里必须能看见它，否则会显示空白。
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
const canNext1 = computed(() =>
  plan.value?.valid && rows.value.length && rows.value.every((r) => r.provider_id && r.model)
);

function capCn(c) { return CAP_CN[c] || c; }
function toolCn(t) { return TOOL_CN[t] || t; }
function modelsOf(pid) {
  const p = props.providers.find((x) => x.id === pid);
  return p ? Object.keys(p.models || {}) : [];
}
function onModelChange(row, raw) {
  const [pid, model] = String(raw).split("|");
  row.provider_id = pid;
  row.model = model;
}
function providerLabel(p) {
  return p.kind === "mock" ? p.name + "（模拟）" : p.name;
}
function roleTone(i) {
  return ["tone0", "tone1", "tone2", "tone3", "tone4", "tone5"][i % 6];
}

function deriveName(text) {
  let t = text.trim().split(/[。！？\n，,]/)[0].trim();
  t = t.replace(/^(我想|我要|我需要|帮我|请帮我|请|需要|想要)(开发|做|构建|设计|研究|写|策划|制定)?(一个|一款|一份|一篇)?/, "");
  return (t || text.trim()).slice(0, 22);
}

function applyPlan(p) {
  plan.value = p;
  rows.value = (p.members || []).map((m, i) => {
    const s = (p.suggested || []).find((x) => x.key === m.role_key);
    let pid = s?.provider_id || shownProviders.value[i % Math.max(1, shownProviders.value.length)]?.id || "";
    let model = s?.model || modelsOf(pid)[0] || "";
    return {
      key: m.role_key, label: m.label, capabilities: m.capabilities || [],
      tools: m.tools || [], charter: m.charter || "", provider_id: pid, model,
    };
  });
  if (!touchedName.value && brief.value.trim()) {
    name.value = deriveName(brief.value);
  }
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
      brief: brief.value.trim(), kind: kind.value,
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

function next() {
  error.value = "";
  if (step.value === 1) {
    if (!plan.value) { error.value = "先写目标，系统会据此生成团队建议"; return; }
    if (!plan.value.valid) { error.value = "团队未通过硬约束：" + (plan.value.errors || []).join("；"); return; }
    if (!canNext1.value) { error.value = "每位成员都要有服务商和模型"; return; }
    step.value = 2;
    return;
  }
  if (step.value === 2) {
    if (!name.value.trim()) { error.value = "项目名称不能为空"; return; }
    if (!(Number(budget.value) > 0)) { error.value = "预算必须大于 0，否则第一次调用就会被预算闸门拦下"; return; }
    step.value = 3;
  }
}

async function create() {
  error.value = "";
  creating.value = true;
  try {
    const used = [...new Map(rows.value.map((r) => [r.provider_id, r.provider_id])).values()];
    const r = await api.create({
      name: name.value.trim().slice(0, 100),
      brief: brief.value.trim(),
      budget_usd: Number(budget.value),
      provider_ids: used,
      team: rows.value.map((x) => ({ key: x.key, provider_id: x.provider_id, model: x.model })),
      auto_mode: true,
      kind: plan.value?.kind || kind.value,
      dynamic_team: true,
    });
    emit("created", r.id);
  } catch (e) {
    error.value = String(e.message || e);
  } finally {
    creating.value = false;
  }
}

function restart() {
  step.value = 1;
  plan.value = null;
  rows.value = [];
  brief.value = "";
  name.value = "";
  budget.value = 0.5;
  error.value = "";
}
</script>

<template>
  <div class="cc-page">
    <header class="cc-head">
      <div>
        <div class="cc-eyebrow">NEXUS · 新建协作</div>
        <h1>把目标交给一支真实的 AI 团队</h1>
        <p>系统按目标推断领域、组建最小团队；每名成员都会真实调用模型发言，费用与调用记录可追溯。</p>
      </div>
      <button class="cc-ghost" @click="$emit('cancel')">返回项目</button>
    </header>

    <div class="cc-steps">
      <div v-for="(s, i) in steps" :key="s" class="cc-step" :class="{ on: step === i + 1, done: step > i + 1 }">
        <span class="cc-num">{{ step > i + 1 ? "✓" : i + 1 }}</span>
        <span class="cc-step-label">{{ s }}</span>
        <span v-if="i < steps.length - 1" class="cc-line"></span>
      </div>
    </div>

    <div v-if="error" class="cc-alert">
      <span>{{ error }}</span>
      <button class="cc-link" @click="error = ''">关闭</button>
    </div>

    <div v-if="step === 1" class="cc-step-body">
      <div class="cc-grid">
        <section class="cc-card cc-target">
          <div class="cc-card-head">
            <span class="cc-icon">◎</span>
            <div>
              <h2>描述你的目标</h2>
              <p>用自然语言说清楚要完成什么、交付什么。系统会推荐团队与配置，不会直接扣费。</p>
            </div>
          </div>
          <textarea v-model="brief" maxlength="1000"
                    placeholder="例如：我想开发一个考研学习平台，包含学习计划、计时、错题管理和模拟测试；请帮我组织一支 AI 团队，讨论方案、产出计划并完成实际开发。"></textarea>
          <div class="cc-count">{{ brief.length }} / 1000</div>
          <div class="cc-examples">
            <span>示例：</span>
            <button v-for="e in EXAMPLES" :key="e" class="cc-chip" @click="useExample(e)">{{ e }}</button>
          </div>
          <div v-if="loading" class="cc-hint">正在做零成本团队预演…</div>
        </section>

        <aside class="cc-card cc-guide">
          <div class="cc-guide-title"><span>✦</span> 动态 AI 协作团队</div>
          <ul>
            <li>根据目标推断领域，挑覆盖必需能力的最小团队</li>
            <li>职责、模型、能力可调整，不绑定固定六角色</li>
            <li>审查方优先选不同厂商，避免自己审自己</li>
          </ul>
          <div class="cc-note">
            <b>P2 边界：</b>本轮只做真实消息协作，不执行文件写入或命令；工具权限会记录，执行能力在 P3 接入。
          </div>
        </aside>
      </div>

      <section v-if="plan" class="cc-card cc-team">
        <div class="cc-team-head">
          <div>
            <h2>团队配置</h2>
            <p>
              领域判定：<b>{{ KIND_CN[plan.kind] || plan.kind }}</b>
              <span class="cc-dot">·</span>{{ rows.length }} 名成员
              <span class="cc-dot">·</span>{{ distinctVendors }} 家服务商
              <span class="cc-ok" v-if="plan.valid">硬约束通过</span>
            </p>
          </div>
          <div class="cc-team-actions">
            <button class="cc-outline purple" :disabled="loading" @click="refreshPlan">
              {{ loading ? "分析中…" : "重新生成建议" }}
            </button>
          </div>
        </div>

        <div class="cc-table">
          <div class="cc-tr cc-th">
            <span>成员 / 职责</span><span>能力</span><span>模型</span><span>工具权限</span>
          </div>
          <div v-for="(r, i) in rows" :key="r.key" class="cc-tr">
            <div class="cc-person">
              <span class="cc-ava" :class="roleTone(i)">{{ r.label.slice(0, 1) }}</span>
              <div>
                <b>{{ r.label }}</b>
                <small>{{ r.key }}</small>
              </div>
            </div>
            <div class="cc-cap-cell">
              <span class="cc-role-pill" :class="roleTone(i)">{{ r.label }}</span>
              <div class="cc-caps">
                <i v-for="c in r.capabilities" :key="c">{{ capCn(c) }}</i>
              </div>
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
            <div class="cc-tools">
              <i v-for="t in r.tools" :key="t">{{ toolCn(t) }}</i>
              <span v-if="!r.tools.length" class="cc-none">无</span>
            </div>
          </div>
        </div>

        <div class="cc-table-foot">
          模型只影响真实调用费用与能力，不会在这里预扣。建议只按模型目录分配，实际连通性请在「模型接入」里测试；团队创建后仍可改绑或增删。
        </div>
      </section>

      <section v-else class="cc-card cc-empty">
        <span class="cc-empty-icon">✦</span>
        <h3>写下目标，团队会在这里出现</h3>
        <p>至少写一句话。系统会做零成本预演：推断领域、挑角色、给出建议模型，不调用任何模型。</p>
      </section>
    </div>

    <div v-else-if="step === 2" class="cc-step-body">
      <div class="cc-grid">
        <section class="cc-card">
          <div class="cc-card-head">
            <span class="cc-icon">▣</span>
            <div><h2>确认项目配置</h2><p>这些信息会写进项目，预算闸门从第一次调用开始生效。</p></div>
          </div>
          <label class="cc-label">项目名称</label>
          <input class="cc-input" v-model="name" maxlength="100" @input="touchedName = true" />
          <div class="cc-two">
            <div>
              <label class="cc-label">预算上限（美元）</label>
              <input class="cc-input" v-model.number="budget" type="number" min="0.0001" step="0.01" />
              <div class="cc-hint">P2 真实调用会按模型单价扣预算；耗尽后停止新调用，不伪造完成。</div>
            </div>
            <div>
              <label class="cc-label">协作方式</label>
              <div class="cc-mode on">
                <span class="cc-radio"></span>
                <div><b>用户主导</b><small>你发言或 @ 成员；被点名的人真实作答，并可继续 @ 别人。</small></div>
              </div>
              <div class="cc-mode off">
                <span class="cc-radio"></span>
                <div><b>自主协作 <em>P3</em></b><small>成员自行推进任务；P2 未接入自动任务派生。</small></div>
              </div>
            </div>
          </div>
        </section>

        <aside class="cc-card cc-summary">
          <div class="cc-card-head">
            <span class="cc-icon">◈</span>
            <div><h2>配置摘要</h2><p>创建前最后核对一遍。</p></div>
          </div>
          <div class="cc-sum-row"><span>领域</span><b>{{ KIND_CN[plan?.kind] || "未判定" }}</b></div>
          <div class="cc-sum-row"><span>成员</span><b>{{ rows.length }} 名</b></div>
          <div class="cc-sum-row"><span>服务商</span><b>{{ distinctVendors }} 家</b></div>
          <div class="cc-sum-row"><span>预算</span><b>${{ Number(budget || 0).toFixed(2) }}</b></div>
          <div class="cc-sum-row"><span>模式</span><b>P2 · 真实协作通信</b></div>
          <div class="cc-sum-sub">成员与模型</div>
          <div v-for="r in rows" :key="r.key" class="cc-sum-model">
            <span>{{ r.label }}</span>
            <b :title="r.model">{{ r.model }}</b>
          </div>
        </aside>
      </div>
    </div>

    <div v-else class="cc-step-body">
      <section class="cc-card cc-final">
        <span class="cc-final-icon">✓</span>
        <h2>准备开始协作</h2>
        <p>
          “{{ name }}”将创建一支 {{ rows.length }} 人团队。创建后进入工作台，
          你可以直接发言或 @ 成员；每次真实模型调用都会落库并计入预算。
        </p>
        <div class="cc-final-grid">
          <div><span>领域</span><b>{{ KIND_CN[plan?.kind] || plan?.kind }}</b></div>
          <div><span>成员</span><b>{{ rows.length }} 名</b></div>
          <div><span>预算</span><b>${{ Number(budget || 0).toFixed(2) }}</b></div>
        </div>
        <button class="cc-primary big" :disabled="creating" @click="create">
          {{ creating ? "创建中…" : "创建并进入工作台" }}
        </button>
      </section>
    </div>

    <footer class="cc-foot">
      <button v-if="step === 1" class="cc-link" @click="restart">清空</button>
      <button v-else class="cc-ghost" @click="step -= 1">上一步</button>
      <div class="cc-foot-note">真实模型调用前不会扣费；创建本身零成本。</div>
      <button v-if="step < 3" class="cc-primary" :disabled="loading || (step === 1 && !canNext1)" @click="next">
        下一步
      </button>
    </footer>
  </div>
</template>

<style scoped>
.cc-page {
  height: 100%; overflow-y: auto; padding: 22px 28px 28px;
  background: #F5F7FA; color: #1F2430;
}
.cc-head { display: flex; align-items: flex-start; gap: 18px; max-width: 1280px; margin: 0 auto; }
.cc-eyebrow { font-size: 11px; letter-spacing: .12em; color: #7A8499; font-weight: 600; }
.cc-head h1 { margin: 5px 0 4px; font-size: 25px; letter-spacing: -.5px; }
.cc-head p { margin: 0; color: #667085; font-size: 12.5px; line-height: 1.6; }
.cc-head .cc-ghost { margin-left: auto; }

.cc-steps {
  max-width: 1280px; margin: 18px auto 14px; display: flex; align-items: center;
  justify-content: center; gap: 0;
}
.cc-step { display: flex; align-items: center; gap: 8px; color: #98A2B3; font-size: 12.5px; }
.cc-step.on { color: #0F7A55; font-weight: 600; }
.cc-step.done { color: #475467; }
.cc-num {
  width: 24px; height: 24px; border-radius: 50%; display: grid; place-items: center;
  background: #E9EDF3; color: #667085; font-size: 11px; font-weight: 700;
}
.cc-step.on .cc-num { background: #159A63; color: #fff; }
.cc-step.done .cc-num { background: #DDF3E8; color: #0F7A55; }
.cc-line { width: 128px; height: 1px; background: #E1E6EF; margin: 0 16px; }

.cc-alert {
  max-width: 1280px; margin: 0 auto 10px; padding: 9px 12px; border-radius: 8px;
  background: #FFF4F4; border: 1px solid #F3C7C7; color: #B42318; font-size: 12px;
  display: flex; gap: 10px; align-items: center;
}
.cc-alert .cc-link { margin-left: auto; }
.cc-step-body { max-width: 1280px; margin: 0 auto; }
.cc-grid { display: grid; grid-template-columns: minmax(0, 1.9fr) minmax(300px, .9fr); gap: 14px; }
.cc-card {
  background: #fff; border: 1px solid #E4E9F1; border-radius: 13px;
  box-shadow: 0 2px 10px rgba(23, 38, 65, .035); padding: 16px 18px;
}
.cc-card-head { display: flex; gap: 10px; align-items: flex-start; margin-bottom: 10px; }
.cc-icon {
  width: 30px; height: 30px; border-radius: 9px; display: grid; place-items: center;
  background: #EDF1FB; color: #5A49D6; font-size: 15px; flex: none;
}
.cc-card h2 { font-size: 16px; margin: 0 0 2px; letter-spacing: -.2px; }
.cc-card p { margin: 0; color: #7A8499; font-size: 11.5px; line-height: 1.55; }
textarea.cc-textarea, textarea {
  width: 100%; min-height: 108px; resize: vertical; border: 1px solid #DFE5EF;
  border-radius: 9px; padding: 11px 12px; font-size: 13px; line-height: 1.7;
  color: #1F2430; background: #FCFDFF; outline: none;
}
textarea:focus { border-color: #8B7CF6; box-shadow: 0 0 0 3px rgba(108, 92, 231, .10); }
.cc-count { text-align: right; color: #98A2B3; font-size: 10.5px; margin-top: 3px; }
.cc-examples { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; margin-top: 8px; }
.cc-examples > span { color: #98A2B3; font-size: 10.5px; }
.cc-chip {
  border: 1px solid #E4E9F1; background: #F8FAFD; color: #667085; border-radius: 14px;
  padding: 3px 9px; font-size: 10.5px; cursor: pointer;
}
.cc-chip:hover { border-color: #C9BFF8; color: #5A49D6; background: #F7F5FF; }
.cc-hint { color: #98A2B3; font-size: 10.5px; margin-top: 6px; }

.cc-guide {
  background: linear-gradient(160deg, #F2FBF6, #EAF8F2 55%, #F5FCF8);
  border-color: #CDEEDD;
}
.cc-guide-title { display: flex; align-items: center; gap: 6px; font-size: 16px; font-weight: 700; color: #176B4D; }
.cc-guide-title span { color: #159A63; }
.cc-guide ul { margin: 12px 0 0; padding: 0; list-style: none; }
.cc-guide li { position: relative; padding-left: 19px; font-size: 11.5px; line-height: 1.55; color: #3E5B4F; margin-bottom: 7px; }
.cc-guide li::before { content: "✓"; position: absolute; left: 0; top: 0; color: #159A63; font-weight: 700; }
.cc-note {
  margin-top: 12px; padding: 9px 10px; border-radius: 8px; background: rgba(255,255,255,.62);
  border: 1px solid #D5EEDF; font-size: 10.5px; color: #5E6F66; line-height: 1.55;
}
.cc-note b { color: #176B4D; }

.cc-team { margin-top: 14px; }
.cc-team-head { display: flex; align-items: flex-start; gap: 12px; margin-bottom: 10px; }
.cc-team-head h2 { margin-bottom: 3px; }
.cc-team-head p { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.cc-dot { color: #D0D5DD; }
.cc-ok { color: #0F7A55; background: #EAF8F1; border: 1px solid #C8EBD9; padding: 1px 6px; border-radius: 4px; font-size: 10px; }
.cc-team-actions { margin-left: auto; display: flex; gap: 7px; }
.cc-outline {
  border: 1px solid #D8D0FA; background: #FAF8FF; color: #5A49D6; border-radius: 7px;
  padding: 6px 10px; font-size: 11.5px; cursor: pointer;
}
.cc-outline:disabled { opacity: .5; cursor: not-allowed; }

.cc-table { border: 1px solid #E7ECF4; border-radius: 9px; overflow: hidden; }
.cc-tr { display: grid; grid-template-columns: 1.3fr 1.55fr 1.25fr 1fr; gap: 10px; align-items: center; padding: 9px 11px; border-top: 1px solid #EDF1F6; }
.cc-th { background: #F6F8FC; border-top: none; color: #98A2B3; font-size: 10.5px; font-weight: 600; letter-spacing: .03em; }
.cc-tr:not(.cc-th):hover { background: #FBFCFE; }
.cc-person { display: flex; gap: 8px; align-items: center; min-width: 0; }
.cc-ava { width: 27px; height: 27px; border-radius: 8px; display: grid; place-items: center; font-size: 12px; font-weight: 700; flex: none; }
.cc-ava.tone0, .cc-role-pill.tone0 { background: #EEE9FF; color: #5A49D6; }
.cc-ava.tone1, .cc-role-pill.tone1 { background: #E8F2FF; color: #2563C9; }
.cc-ava.tone2, .cc-role-pill.tone2 { background: #FFF0E4; color: #B25A18; }
.cc-ava.tone3, .cc-role-pill.tone3 { background: #E7F8F0; color: #0F7A55; }
.cc-ava.tone4, .cc-role-pill.tone4 { background: #FDEBEF; color: #B83B57; }
.cc-ava.tone5, .cc-role-pill.tone5 { background: #EDF7EF; color: #3A7D44; }
.cc-person b { display: block; font-size: 12.5px; line-height: 1.3; }
.cc-person small { display: block; color: #A6AFBF; font-size: 9.5px; margin-top: 1px; }
.cc-role-pill { display: inline-block; padding: 2px 7px; border-radius: 5px; font-size: 10px; font-weight: 600; white-space: nowrap; }
.cc-caps { display: flex; gap: 3px; flex-wrap: wrap; margin-top: 4px; }
.cc-caps i, .cc-tools i {
  font-style: normal; background: #F4F6FA; color: #667085; border: 1px solid #E8ECF4;
  border-radius: 4px; padding: 1px 5px; font-size: 9.5px; white-space: nowrap;
}
.cc-tools { display: flex; gap: 3px; flex-wrap: wrap; }
.cc-none { color: #A6AFBF; font-size: 10px; }
.cc-select {
  width: 100%; border: 1px solid #DFE5EF; background: #fff; border-radius: 6px;
  padding: 5px 7px; font-size: 10.5px; color: #344054; outline: none;
}
.cc-row-note { color: #98A2B3; font-size: 10px; text-align: right; cursor: help; }
.cc-table-foot { color: #98A2B3; font-size: 10.5px; margin-top: 8px; line-height: 1.5; }

.cc-empty { text-align: center; padding: 34px 20px; margin-top: 14px; }
.cc-empty-icon { font-size: 24px; color: #8B7CF6; }
.cc-empty h3 { margin: 6px 0 4px; font-size: 15px; }
.cc-empty p { max-width: 520px; margin: 0 auto; }

.cc-label { display: block; font-size: 11px; color: #667085; font-weight: 600; margin: 11px 0 5px; }
.cc-input { width: 100%; border: 1px solid #DFE5EF; border-radius: 8px; padding: 8px 10px; font-size: 12.5px; outline: none; }
.cc-input:focus { border-color: #8B7CF6; box-shadow: 0 0 0 3px rgba(108, 92, 231, .10); }
.cc-two { display: grid; grid-template-columns: 1fr 1.15fr; gap: 16px; }
.cc-mode { display: flex; gap: 8px; align-items: flex-start; padding: 9px 10px; border-radius: 8px; border: 1px solid #E4E9F1; margin-bottom: 6px; }
.cc-mode.on { border-color: #27A978; background: #F2FBF6; }
.cc-mode.off { color: #98A2B3; background: #FAFBFD; }
.cc-radio { width: 13px; height: 13px; border-radius: 50%; border: 1.5px solid #C7D0DE; margin-top: 2px; flex: none; }
.cc-mode.on .cc-radio { border-color: #159A63; background: #159A63; box-shadow: inset 0 0 0 3px #F2FBF6; }
.cc-mode b { font-size: 11.5px; display: block; }
.cc-mode em { font-style: normal; font-size: 9px; color: #98A2B3; border: 1px solid #E1E6EF; border-radius: 3px; padding: 0 4px; margin-left: 4px; }
.cc-mode small { display: block; color: #7A8499; font-size: 10.5px; line-height: 1.45; margin-top: 2px; }
.cc-summary { height: fit-content; }
.cc-sum-row { display: flex; justify-content: space-between; padding: 8px 0; border-top: 1px solid #EFF2F7; font-size: 11.5px; color: #667085; }
.cc-sum-row b { color: #344054; }
.cc-sum-sub { margin-top: 10px; padding-top: 9px; border-top: 1px solid #EFF2F7; color: #98A2B3; font-size: 10px; font-weight: 600; letter-spacing: .05em; }
.cc-sum-model { display: flex; justify-content: space-between; gap: 8px; padding: 3px 0; font-size: 10.5px; color: #667085; }
.cc-sum-model b { color: #475467; font-weight: 500; max-width: 62%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.cc-final { max-width: 760px; margin: 0 auto; text-align: center; padding: 34px 30px; }
.cc-final-icon { width: 44px; height: 44px; border-radius: 50%; display: grid; place-items: center; margin: 0 auto 10px; background: #E6F7EF; color: #0F7A55; font-size: 22px; font-weight: 700; }
.cc-final h2 { font-size: 22px; margin: 0 0 8px; }
.cc-final p { max-width: 580px; margin: 0 auto; color: #667085; line-height: 1.65; font-size: 12px; }
.cc-final-grid { display: flex; justify-content: center; gap: 30px; margin: 18px 0 20px; }
.cc-final-grid div { display: flex; flex-direction: column; gap: 3px; }
.cc-final-grid span { color: #98A2B3; font-size: 10px; }
.cc-final-grid b { font-size: 15px; }
.cc-primary {
  border: none; border-radius: 8px; background: #159A63; color: #fff;
  padding: 8px 15px; font-size: 12px; font-weight: 600; cursor: pointer;
  box-shadow: 0 3px 9px rgba(21, 154, 99, .18);
}
.cc-primary:hover { background: #118652; }
.cc-primary:disabled { background: #B9DCCB; box-shadow: none; cursor: not-allowed; }
.cc-primary.big { padding: 10px 24px; font-size: 13px; }
.cc-ghost { border: 1px solid #DFE5EF; background: #fff; color: #475467; border-radius: 7px; padding: 6px 11px; font-size: 11.5px; cursor: pointer; }
.cc-link { border: none; background: none; color: #7A8499; font-size: 11px; cursor: pointer; padding: 4px; }
.cc-foot { max-width: 1280px; margin: 14px auto 0; display: flex; align-items: center; gap: 10px; padding: 10px 2px; }
.cc-foot-note { color: #98A2B3; font-size: 10.5px; margin-left: auto; }

@media (max-width: 1100px) {
  .cc-page { padding: 16px 16px 20px; }
  .cc-grid { grid-template-columns: 1fr; }
  .cc-guide { order: -1; }
  .cc-line { width: 46px; margin: 0 6px; }
  .cc-step-label { font-size: 11px; }
  .cc-tr { grid-template-columns: 1.2fr 1.4fr 1.2fr; }
  .cc-tr > :nth-child(4) { display: none; }
}
@media (max-width: 760px) {
  .cc-head h1 { font-size: 20px; }
  .cc-step-label { display: none; }
  .cc-line { width: 30px; }
  .cc-two { grid-template-columns: 1fr; }
  .cc-tr { grid-template-columns: 1fr 1.3fr; gap: 6px; }
  .cc-tr > :nth-child(3), .cc-tr > :nth-child(4), .cc-tr > :nth-child(5) { grid-column: span 2; }
}
</style>
