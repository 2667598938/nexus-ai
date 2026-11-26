<script setup>
import { ref, computed } from "vue";
import { agentColor } from "../theme";

const props = defineProps({
  messages: { type: Array, default: () => [] },
  agents: { type: Array, default: () => [] },
  status: { type: String, default: "" },
});
const emit = defineEmits(["say"]);

const text = ref("");

const TYPE_TEXT = {
  proposal: "立场",
  objection: "质疑",
  decision: "决策",
  task_assignment: "派工",
  task_result: "交付",
  review: "审查",
  tool_call: "工具",
  status_update: "状态",
};

function agentOf(m) {
  return props.agents.find((a) => a.id === m.sender_agent_id) || null;
}
function colorOf(m) {
  const a = agentOf(m);
  return a ? agentColor(a) : "#c08a3e";
}
function isUser(m) {
  return m.sender_agent_id === "user" || m.sender_name === "你";
}
const canSend = computed(() => text.value.trim().length > 0);

function send() {
  if (!canSend.value) return;
  emit("say", text.value);
  text.value = "";
}
function mention(a) {
  text.value = (text.value ? text.value + " " : "") + "@" + a.name + " ";
}
</script>

<template>
  <div class="meeting">
    <div v-if="!messages.length" class="empty">
      项目还没有讨论记录。点击右侧「启动自动推进」，系统会自行开会、拆任务并开始执行。
    </div>
    <div v-for="m in messages" :key="m.id" class="msg" :class="{ user: isUser(m) }">
      <span class="avatar" :style="{ background: colorOf(m) }">{{ (m.sender_name || '?').slice(-1) }}</span>
      <div class="body">
        <div class="head">
          <b>{{ m.sender_name }}</b>
          <span v-if="agentOf(m)" style="color:#6b7280">{{ agentOf(m).role }}</span>
          <span class="type">{{ isUser(m) ? '项目负责人' : (TYPE_TEXT[m.msg_type] || m.msg_type) }}</span>
          <span v-if="m.model" style="font-family:var(--mono);font-size:10px;color:#6b7280">{{ m.model }}</span>
        </div>
        <div class="content">{{ m.content }}</div>
        <div v-if="m.cost_usd || m.tokens" class="meta">
          {{ m.tokens }} tok · ${{ (m.cost_usd || 0).toFixed(4) }}
        </div>
      </div>
    </div>
  </div>

  <div class="composer">
    <textarea v-model="text" placeholder="补充约束或 @某位成员，例如：@陈砚 不要引入构建工具"
              @keydown.enter.exact.prevent="send"></textarea>
    <div class="row">
      <span class="hint">Enter 发送 · 你的发言会写入项目记忆，影响后续决策</span>
      <span class="spacer" style="flex:1"></span>
      <button v-for="a in agents" :key="a.id" class="ghost" style="font-size:11px;padding:3px 8px"
              @click="mention(a)">@{{ a.name }}</button>
      <button class="primary" :disabled="!canSend" @click="send">发送</button>
    </div>
  </div>
</template>
