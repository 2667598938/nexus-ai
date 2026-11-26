<script setup>
import { ref, computed } from "vue";
import { api } from "../api";

const props = defineProps({ providers: { type: Array, default: () => [] } });
const emit = defineEmits(["refresh"]);

// 预设只填"固定不变的东西"：base_url 与协议。模型名给一个常见默认值，
// 用户可以直接改；价格一律留空由用户按官网填（不替用户编价格）。
// 任何没列在这里的服务商，用「自定义」填 base_url + /chat/completions 前的路径即可。
const PRESETS = [
  { label: "智谱 GLM", name: "智谱 GLM", kind: "openai", base_url: "https://open.bigmodel.cn/api/paas/v4",
    models: ["glm-4.6", "glm-4.5-air", "glm-4-flash"],
    hint: "智谱地址是 /api/paas/v4（不是 /v1）；Key 在 bigmodel.cn 控制台「API Keys」里，形如 xxxx.yyyy" },
  { label: "Kimi 月之暗面", name: "Kimi", kind: "openai", base_url: "https://api.moonshot.cn/v1",
    models: ["kimi-k2-0905-preview", "moonshot-v1-8k"],
    hint: "Kimi 的 Key 在 platform.moonshot.cn 控制台；模型名可点「拉取模型」看全量" },
  { label: "MiniMax", name: "MiniMax", kind: "openai", base_url: "https://api.minimax.chat/v1",
    models: ["MiniMax-M2.5", "abab6.5s-chat"], hint: "MiniMax 用 OpenAI 兼容通道接入" },
  { label: "硅基流动", name: "硅基流动", kind: "openai", base_url: "https://api.siliconflow.cn/v1",
    models: ["deepseek-ai/DeepSeek-V3", "Qwen/Qwen3-8B"],
    hint: "硅基流动一个 Key 能用很多开源模型，模型名带斜杠，点「拉取模型」最准" },
  { label: "百度文心", name: "百度文心", kind: "openai", base_url: "https://qianfan.baidubce.com/v2",
    models: ["ernie-4.5-turbo-128k", "ernie-4.0-8k"], hint: "千帆 v2 接口兼容 OpenAI，Key 用「应用 API Key」" },
  { label: "腾讯混元", name: "腾讯混元", kind: "openai", base_url: "https://api.hunyuan.cloud.tencent.com/v1",
    models: ["hunyuan-turbos-latest", "hunyuan-lite"], hint: "混元的 Key 在腾讯云控制台「API Key 管理」" },
  { label: "阶跃星辰", name: "阶跃星辰", kind: "openai", base_url: "https://api.stepfun.com/v1",
    models: ["step-2-16k", "step-1-flash"], hint: "阶跃兼容 OpenAI，Key 在 platform.stepfun.com" },
  { label: "百川智能", name: "百川智能", kind: "openai", base_url: "https://api.baichuan-ai.com/v1",
    models: ["Baichuan4", "Baichuan3-Turbo"], hint: "百川兼容 OpenAI" },
  { label: "零一万物", name: "零一万物", kind: "openai", base_url: "https://api.lingyiwanwu.com/v1",
    models: ["yi-large", "yi-lightning"], hint: "零一万物兼容 OpenAI" },
  { label: "DeepSeek", name: "DeepSeek", kind: "openai", base_url: "https://api.deepseek.com/v1",
    models: ["deepseek-flash", "deepseek-v4-pro"],
    hint: "DeepSeek 的模型名以 /models 返回为准（点「拉取模型」最稳）；这是思考型模型，系统会自动关掉思考" },
  { label: "通义千问", name: "通义千问", kind: "openai", base_url: "https://dashscope.aliyuncs.com/compatible-mode/v1",
    models: ["qwen-plus", "qwen-max"], hint: "通义用 compatible-mode 地址；账户欠费会返回 Access denied（Arrearage）" },
  { label: "豆包方舟", name: "豆包方舟", kind: "openai", base_url: "https://ark.cn-beijing.volces.com/api/v3",
    models: ["doubao-seed-2-1-pro-260915", "doubao-seed-2-1-turbo-260628"],
    hint: "方舟可填推理接入点 ep-xxxx，也可填模型 ID（需先在控制台开通该模型）" },
  { label: "OpenAI", name: "OpenAI", kind: "openai", base_url: "https://api.openai.com/v1",
    models: ["gpt-4o-mini", "gpt-4o"], hint: "国内直连可能超时，需要给后端配代理（HTTP_PROXY/HTTPS_PROXY）" },
  { label: "Claude", name: "Claude", kind: "anthropic", base_url: "https://api.anthropic.com",
    models: ["claude-sonnet-4-5", "claude-haiku-4-5"], hint: "走 Anthropic 原生协议，不是 OpenAI 兼容" },
  { label: "Gemini", name: "Gemini", kind: "gemini", base_url: "https://generativelanguage.googleapis.com",
    models: ["gemini-2.5-flash", "gemini-2.5-pro"], hint: "需要 Google AI Studio 的 Key" },
  { label: "xAI Grok", name: "xAI", kind: "openai", base_url: "https://api.x.ai/v1",
    models: ["grok-4", "grok-3-mini"], hint: "xAI 兼容 OpenAI" },
  { label: "Mistral", name: "Mistral", kind: "openai", base_url: "https://api.mistral.ai/v1",
    models: ["mistral-large-latest", "mistral-small-latest"], hint: "Mistral 兼容 OpenAI" },
  { label: "Groq", name: "Groq", kind: "openai", base_url: "https://api.groq.com/openai/v1",
    models: ["llama-3.3-70b-versatile"], hint: "Groq 是 /openai/v1 路径，不要漏" },
  { label: "OpenRouter", name: "OpenRouter", kind: "openai", base_url: "https://openrouter.ai/api/v1",
    models: ["openai/gpt-4o-mini", "deepseek/deepseek-chat"],
    hint: "OpenRouter 一个 Key 接几百个模型，模型名是 vendor/model 形式，点「拉取模型」看全量" },
  { label: "Together", name: "Together", kind: "openai", base_url: "https://api.together.xyz/v1",
    models: ["meta-llama/Llama-3.3-70B-Instruct-Turbo"], hint: "Together 兼容 OpenAI" },
  { label: "Fireworks", name: "Fireworks", kind: "openai", base_url: "https://api.fireworks.ai/inference/v1",
    models: ["accounts/fireworks/models/llama-v3p3-70b-instruct"], hint: "Fireworks 模型名以 accounts/ 开头" },
  { label: "本地 Ollama", name: "本地 Ollama", kind: "openai", base_url: "http://127.0.0.1:11434/v1",
    models: ["llama3.1", "qwen2.5"], hint: "先 ollama serve，再 ollama pull <模型名>" },
  { label: "本地 LM Studio", name: "本地 LM Studio", kind: "openai", base_url: "http://127.0.0.1:1234/v1",
    models: ["local-model"], hint: "LM Studio 打开 Local Server 后端口默认 1234" },
  { label: "本地 vLLM", name: "本地 vLLM", kind: "openai", base_url: "http://127.0.0.1:8000/v1",
    models: ["local-model"], hint: "vLLM 默认 8000 端口，模型名就是启动时传的 --model" },
  { label: "自定义", name: "", kind: "openai", base_url: "", models: [], hint: "填完整的 OpenAI 兼容地址（到 /v1 或 /v4 为止），系统会自己接 /chat/completions" },
];

const blank = () => ({
  name: "", kind: "openai", base_url: "", api_key: "", enabled: true,
  models: [{ name: "", in: "", out: "", free: false }],
});
const form = ref(blank());
const saving = ref(false);
const msg = ref("");
const results = ref({});
const disc = ref({});

async function discover(p) {
  disc.value = { ...disc.value, [p.id]: { pending: true, models: [] } };
  try {
    const r = await api.discoverModels(p.id);
    disc.value = { ...disc.value, [p.id]: r.ok
      ? { done: true, models: r.models || [] }
      : { done: true, error: r.error || ("HTTP " + r.status), models: [] } };
  } catch (e) {
    disc.value = { ...disc.value, [p.id]: { done: true, error: String(e.message || e), models: [] } };
  }
}

async function addModel(p, name) {
  const next = { ...(p.models || {}), [name]: { in: 0, out: 0 } };
  try {
    await api.patchProvider(p.id, { models: next });
    emit("refresh");
    msg.value = `已把 ${name} 加入「${p.name}」，价格先按 0 记，请按官网改成实际单价（预算闸门按它算钱）`;
  } catch (e) {
    msg.value = "加入失败：" + String(e.message || e);
  }
}

function applyPreset(p) {
  form.value.name = p.name;
  form.value.kind = p.kind;
  form.value.base_url = p.base_url;
  const ms = (p.models || []).map((n) => ({ name: n, in: "", out: "", free: false }));
  form.value.models = ms.length ? ms : [{ name: "", in: "", out: "", free: false }];
  msg.value = p.hint || `已填入 ${p.label} 的地址与协议`;
}
function addModelRow() { form.value.models.push({ name: "", in: "", out: "", free: false }); }
function delModelRow(i) { form.value.models.splice(i, 1); }

const formValid = computed(() =>
  form.value.name.trim() && form.value.base_url.trim() && form.value.api_key.trim() &&
  form.value.models.some((m) => m.name.trim())
);

function buildModels() {
  const out = {};
  for (const m of form.value.models) {
    const n = m.name.trim();
    if (!n) continue;
    out[n] = { in: Number(m.in || 0), out: Number(m.out || 0) };
    if (m.free) out[n].free = true;
  }
  return out;
}

async function save() {
  if (!formValid.value) { msg.value = "名称、地址、Key、至少一个模型名都要填"; return; }
  saving.value = true; msg.value = "";
  try {
    const r = await api.createProvider({
      name: form.value.name.trim(), kind: form.value.kind,
      base_url: form.value.base_url.trim(), api_key: form.value.api_key.trim(),
      models: buildModels(), enabled: true,
    });
    emit("refresh");
    form.value = blank();
    msg.value = r.updated ? "已更新同名服务商，点右侧「测试」验证连通" : "已添加，点右侧「测试」验证连通";
  } catch (e) {
    msg.value = "添加失败：" + String(e.message || e);
  } finally { saving.value = false; }
}

async function test(p) {
  results.value = { ...results.value, [p.id]: { pending: true } };
  try {
    const first = Object.keys(p.models || {})[0] || "";
    const r = await api.testProvider(p.id, first);
    results.value = { ...results.value, [p.id]: r };
  } catch (e) {
    results.value = { ...results.value, [p.id]: { ok: false, error: String(e.message || e) } };
  }
}

async function changeKey(p) {
  const k = window.prompt(`给「${p.name}」换 API Key（留空取消）`);
  if (!k || !k.trim()) return;
  try {
    await api.patchProvider(p.id, { api_key: k.trim() });
    emit("refresh");
    msg.value = `${p.name} 的 Key 已更新`;
  } catch (e) { msg.value = "更新失败：" + String(e.message || e); }
}

async function toggle(p) {
  try { await api.patchProvider(p.id, { enabled: !p.enabled }); emit("refresh"); }
  catch (e) { msg.value = "切换失败：" + String(e.message || e); }
}

async function remove(p) {
  if (!window.confirm(`删除「${p.name}」？绑在它上面的智能体会阻止删除。`)) return;
  try { await api.deleteProvider(p.id); emit("refresh"); msg.value = `${p.name} 已删除`; }
  catch (e) { msg.value = "删除失败：" + String(e.message || e); }
}

function modelList(p) { return Object.entries(p.models || {}); }
function priceLabel(v) { return v ? `$${v}/M` : "$0"; }
</script>

<template>
  <div class="settings">
    <div class="settings-inner">
      <div class="settings-head">
        <div>
          <h2>模型接入</h2>
          <p>接入的模型会出现在「团队配置」的模型下拉里。Key 用 Fernet 加密后存本机 SQLite，页面只显示掩码。</p>
        </div>
        <button class="sm" @click="$emit('refresh')">刷新</button>
      </div>

      <div v-if="msg" class="settings-msg">{{ msg }}</div>

      <div class="prov-list">
        <div v-for="p in providers" :key="p.id" class="prov-card">
          <div class="prov-row1">
            <span class="prov-name">{{ p.name }}</span>
            <span class="tag">{{ p.kind }}</span>
            <span class="tag" :class="p.enabled ? 'ok' : 'bad'">{{ p.enabled ? "启用" : "停用" }}</span>
            <span class="prov-url">{{ p.base_url }}</span>
            <span class="spacer"></span>
            <button class="sm" @click="discover(p)">拉取模型</button>
            <button class="sm" @click="test(p)">测试</button>
            <button class="sm" @click="changeKey(p)">换 Key</button>
            <button class="sm" @click="toggle(p)">{{ p.enabled ? "停用" : "启用" }}</button>
            <button class="sm danger" @click="remove(p)">删除</button>
          </div>
          <div class="prov-row2">
            <span class="prov-key">{{ p.api_key_masked || "未填 Key" }}</span>
            <span class="prov-models">
              <span v-for="[name, price] in modelList(p)" :key="name" class="model-chip">
                {{ name }}
                <i>{{ price.free ? "免费" : priceLabel(price.in) + " / " + priceLabel(price.out) }}</i>
              </span>
              <span v-if="!modelList(p).length" class="faint">未配置模型</span>
            </span>
          </div>
          <div v-if="disc[p.id]" class="prov-test disc" :class="disc[p.id].error ? 'bad' : 'ok'">
            <template v-if="disc[p.id].pending">正在向 {{ p.name }} 拉取模型列表…</template>
            <template v-else-if="disc[p.id].error">拉取失败 · {{ disc[p.id].error }}</template>
            <template v-else>
              <span class="faint">拉到 {{ disc[p.id].models.length }} 个模型，点击加入：</span>
              <span v-for="m in disc[p.id].models" :key="m" class="model-chip pick"
                    @click="addModel(p, m)">
                {{ m }} <i>{{ (p.models || {})[m] ? "已加入" : "+ 加入" }}</i>
              </span>
            </template>
          </div>
          <div v-if="results[p.id]" class="prov-test" :class="results[p.id].ok ? 'ok' : 'bad'">
            <template v-if="results[p.id].pending">测试中…</template>
            <template v-else-if="results[p.id].ok">
              连通成功 · {{ results[p.id].model }} · {{ results[p.id].latency_ms }}ms · 回复「{{ results[p.id].reply }}」
            </template>
            <template v-else>失败 · {{ results[p.id].error }}</template>
          </div>
        </div>
        <div v-if="!providers.length" class="empty">还没有接入任何模型</div>
      </div>

      <div class="add-card">
        <div class="add-title">接入一个新的模型服务商</div>
        <div class="preset-row">
          <button v-for="p in PRESETS" :key="p.label" class="sm" @click="applyPreset(p)">{{ p.label }}</button>
        </div>

        <div class="grid2">
          <div>
            <label class="lbl">显示名称</label>
            <input v-model="form.name" class="input" placeholder="例如：DeepSeek 主力" />
          </div>
          <div>
            <label class="lbl">协议</label>
            <select v-model="form.kind" class="input">
              <option value="openai">OpenAI 兼容</option>
              <option value="anthropic">Anthropic</option>
              <option value="gemini">Gemini</option>
              <option value="mock">本地模拟器</option>
            </select>
          </div>
        </div>

        <label class="lbl">Base URL（OpenAI 兼容要带 /v1）</label>
        <input v-model="form.base_url" class="input" placeholder="https://api.deepseek.com/v1" />

        <label class="lbl">API Key（只在本机加密保存，不回显）</label>
        <input v-model="form.api_key" class="input" type="password" placeholder="sk-..." autocomplete="off" />

        <label class="lbl">模型与价格（美元 / 100 万 tokens，用于预算闸门）</label>
        <div v-for="(m, i) in form.models" :key="i" class="model-row">
          <input v-model="m.name" class="input" placeholder="模型名，不确定就先保存再点「拉取模型」" />
          <input v-model="m.in" class="input num" placeholder="输入价" />
          <input v-model="m.out" class="input num" placeholder="输出价" />
          <label class="free-box" title="该模型官方免费：勾上后 0 价是真实价格，允许绑进团队">
            <input type="checkbox" v-model="m.free" />免费
          </label>
          <button class="sm ghost" @click="delModelRow(i)">×</button>
        </div>
        <button class="sm" @click="addModelRow">+ 再加一个模型</button>

        <div class="add-foot">
          <button class="primary" :disabled="saving" @click="save">{{ saving ? "保存中…" : "保存" }}</button>
          <span class="faint">保存后去「团队配置」把它分给角色；点「测试」会真发一次请求。</span>
        </div>
      </div>
    </div>
  </div>
</template>
