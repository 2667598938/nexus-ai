<script setup>
import { ref, watch } from "vue";
import { api } from "../api";

const props = defineProps({ pid: { type: String, default: "" } });
const data = ref(null);
const err = ref("");

async function load() {
  if (!props.pid) return;
  try {
    data.value = await api.costs(props.pid);
    err.value = "";
  } catch (e) {
    err.value = String(e.message || e);
  }
}
watch(() => props.pid, load, { immediate: true });

function usd(v) {
  const n = Number(v || 0);
  return n > 0 && n < 0.01 ? "$" + n.toFixed(4) : "$" + n.toFixed(2);
}
function hhmm(s) {
  if (!s) return "";
  const t = s.endsWith("Z") ? s : s + "Z";
  return new Date(t).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
}
function k(n) { return n >= 1000 ? (n / 1000).toFixed(1) + "k" : String(n); }
</script>

<template>
  <div class="settings">
    <div class="settings-inner">
      <div class="settings-head">
        <div>
          <h2>调用明细</h2>
          <p>每一次真实模型调用的 token 与金额。金额按你在「模型接入」里填的单价计算；
             单价为 0 的服务商不会进团队，避免预算闸门失效。</p>
        </div>
        <button class="sm" @click="load">刷新</button>
      </div>

      <div v-if="err" class="settings-msg">{{ err }}</div>

      <div v-if="data" class="cost-cards">
        <div class="cost-card"><span class="faint">调用次数</span><b>{{ data.calls }}</b></div>
        <div class="cost-card"><span class="faint">总 token</span><b>{{ k(data.total_tokens) }}</b></div>
        <div class="cost-card"><span class="faint">合计花费</span><b>{{ usd(data.total_usd) }}</b></div>
      </div>

      <template v-if="data && data.by_agent.length">
        <div class="add-title" style="margin-top:18px">按角色汇总</div>
        <table class="cost-table">
          <thead><tr><th>角色</th><th>调用</th><th>token</th><th>金额</th></tr></thead>
          <tbody>
            <tr v-for="a in data.by_agent" :key="a.agent">
              <td>{{ a.agent }}</td>
              <td>{{ a.calls }}</td>
              <td>{{ k(a.tokens) }}</td>
              <td>{{ usd(a.cost) }}</td>
            </tr>
          </tbody>
        </table>
      </template>

      <template v-if="data && data.items.length">
        <div class="add-title" style="margin-top:18px">逐次明细（最近 {{ data.items.length }} 条）</div>
        <table class="cost-table">
          <thead>
            <tr><th>时间</th><th>角色</th><th>模型</th><th>输入</th><th>输出</th><th>金额</th><th>类型</th></tr>
          </thead>
          <tbody>
            <tr v-for="m in data.items" :key="m.id">
              <td class="mono">{{ hhmm(m.created_at) }}</td>
              <td>{{ m.agent }}</td>
              <td class="mono">{{ m.model }}</td>
              <td>{{ m.prompt_tokens }}</td>
              <td>{{ m.completion_tokens }}</td>
              <td>{{ usd(m.cost_usd) }}</td>
              <td class="faint">{{ m.type }}</td>
            </tr>
          </tbody>
        </table>
      </template>

      <div v-if="data && !data.items.length" class="empty">
        这个项目还没有产生模型调用
      </div>
    </div>
  </div>
</template>
