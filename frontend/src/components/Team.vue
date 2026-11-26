<script setup>
import { ref, computed, watch } from "vue";

import { agentRole } from "../theme";

const props = defineProps({
  project: { type: Object, default: null },
  agents: { type: Array, default: () => [] },
  providers: { type: Array, default: () => [] },
  busy: { type: Boolean, default: false },
});
const emit = defineEmits(["save"]);

const rows = ref([]);
const msg = ref("");

function init() {
  rows.value = props.agents.map((a) => ({
    key: a.key, name: a.name, role: a.role,
    provider_id: a.provider_id, model: a.model, tools: (a.tools || []).join(" / "),
  }));
}
watch(() => props.agents, init, { deep: true, immediate: true });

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
function sameModelProviders() {
  const dev = rows.value.find((r) => r.key === "dev");
  const rev = rows.value.find((r) => r.key === "reviewer");
  if (!dev || !rev) return null;
  return { same: dev.provider_id === rev.provider_id, dev: provName(dev.provider_id), rev: provName(rev.provider_id) };
}
const dirty = computed(() =>
  rows.value.some((r) => {
    const a = props.agents.find((x) => x.key === r.key);
    return a && (a.provider_id !== r.provider_id || a.model !== r.model);
  })
);
const distinct = computed(() => new Set(rows.value.map((r) => r.provider_id)).size);

function save() {
  const missing = rows.value.filter((r) => !r.provider_id || !r.model);
  if (missing.length) { msg.value = "还有角色没选服务商或模型：" + missing.map((m) => agentRole(m)).join("、"); return; }
  msg.value = "";
  emit("save", rows.value.map(({ key, provider_id, model }) => ({ key, provider_id, model })));
}
</script>

<template>
  <div class="settings">
    <div class="settings-inner">
      <div class="settings-head">
        <div>
          <h2>团队配置{{ project ? " · " + project.name : "" }}</h2>
          <p>
            每个角色可以绑不同厂商的模型。改完下一次模型调用即生效。
            要让「互相指出错误」真的成立，审查员必须绑在跟开发不同的模型上，否则它只是在复述同一个模型的判断。
          </p>
        </div>
        <button class="primary" :disabled="busy || !dirty" @click="save">
          {{ dirty ? "保存绑定" : "已是最新" }}
        </button>
      </div>

      <div v-if="msg" class="settings-msg">{{ msg }}</div>

      <div class="cross-note" :class="sameModelProviders() && sameModelProviders().same ? 'warn' : 'ok'">
        <template v-if="sameModelProviders()">
          开发 = {{ sameModelProviders().dev }}，审查 = {{ sameModelProviders().rev }} ·
          <b>{{ sameModelProviders().same ? "同一家厂商，交叉审查是形式上的" : "不同厂商，审查是独立判断" }}</b>
        </template>
        <template v-else>团队尚未创建</template>
        <span style="margin-left:auto;color:var(--faint)">当前用到 {{ distinct }} 家服务商</span>
      </div>

      <div class="team-table">
        <div class="team-head">
          <span>角色</span><span>服务商</span><span>模型</span><span>工具</span>
        </div>
        <div v-for="r in rows" :key="r.key" class="team-row">
          <div class="team-role">
            <b>{{ agentRole(r) }}</b>
          </div>
          <select class="input" v-model="r.provider_id" @change="onProviderChange(r)">
            <option value="" disabled>选择服务商</option>
            <option v-for="p in providers" :key="p.id" :value="p.id">{{ p.name }}{{ p.enabled ? "" : "（停用）" }}</option>
          </select>
          <select class="input" v-model="r.model">
            <option v-for="m in modelsOf(r.provider_id)" :key="m" :value="m">{{ m }}</option>
            <option v-if="!modelsOf(r.provider_id).length" value="">该服务商未配置模型</option>
          </select>
          <div class="team-tools">{{ r.tools || "无" }}</div>
        </div>
      </div>

      <div class="team-foot">
        改绑会写进审计日志。项目正在运行时也允许改，但已发出的请求仍用旧模型，下一轮才生效。
      </div>
    </div>
  </div>
</template>
