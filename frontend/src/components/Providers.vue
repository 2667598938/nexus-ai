<script setup>
import { ref, computed } from "vue";
import { api } from "../api";

const props = defineProps({ providers: { type: Array, default: () => [] } });
const emit = defineEmits(["refresh"]);

// 这些 base_url / 协议是按各家文档写的固定值；模型名与价格由用户按控制台填，
// 不做预设，避免写错型号或写错价格导致预算算不准。
const PRESETS = [
  { label: "DeepSeek", name: "DeepSeek", kind: "openai", base_url: "https://api.deepseek.com/v1" },
  { label: "通义千问", name: "通义千问", kind: "openai", base_url: "https://dashscope.aliyuncs.com/compatible-mode/v1" },
  { label: "豆包方舟", name: "豆包方舟", kind: "openai", base_url: "https://ark.cn-beijing.volces.com/api/v3" },
  { label: "OpenAI", name: "OpenAI", kind: "openai", base_url: "https://api.openai.com/v1" },
  { label: "Claude", name: "Claude", kind: "anthropic", base_url: "https://api.anthropic.com" },
  { label: "Gemini", name: "Gemini", kind: "gemini", base_url: "https://generativelanguage.googleapis.com" },
  { label: "本地 Ollama", name: "本地 Ollama", kind: "openai", base_url: "http://127.0.0.1:11434/v1" },
  { label: "自定义", name: "", kind: "openai", base_url: "" },
];

const blank = () => ({
  name: "", kind: "openai", base_url: "", api_key: "", enabled: true,
  models: [{ name: "", in: "", out: "" }],
});
const form = ref(blank());
const saving = ref(false);
const msg = ref("");
const results = ref({});

function applyPreset(p) {
  form.value.name = p.name;
  form.value.kind = p.kind;
  form.value.base_url = p.base_url;
  msg.value = `已填入 ${p.label} 的地址与协议，模型名和价格请按控制台填写`;
}
function addModelRow() { form.value.models.push({ name: "", in: "", out: "" }); }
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
                <i>{{ priceLabel(price.in) }} / {{ priceLabel(price.out) }}</i>
              </span>
              <span v-if="!modelList(p).length" class="faint">未配置模型</span>
            </span>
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
          <input v-model="m.name" class="input" placeholder="模型名，如 deepseek-chat" />
          <input v-model="m.in" class="input num" placeholder="输入价" />
          <input v-model="m.out" class="input num" placeholder="输出价" />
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
