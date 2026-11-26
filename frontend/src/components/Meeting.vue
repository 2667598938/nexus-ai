<script setup>
import { ref, computed } from "vue";
import { agentColor } from "../theme";

const props = defineProps({
  messages: { type: Array, default: () => [] },
  agents: { type: Array, default: () => [] },
  status: { type: String, default: "" },
  running: { type: Boolean, default: false },
});
const emit = defineEmits(["say"]);

const text = ref("");
const expanded = ref(new Set());

const TYPE_LABEL = {
  proposal: "立场", objection: "质疑", decision: "裁决", task_assignment: "派工",
  task_result: "交付", review: "审查", tool_call: "工具", status_update: "状态",
};

function agentOf(m) {
  return props.agents.find((a) => a.id === m.sender_agent_id) || null;
}
function isUser(m) {
  return m.sender_agent_id === "user" || m.sender_name === "你";
}
function colorOf(m) {
  const a = agentOf(m);
  return a ? agentColor(a) : "#d9a05b";
}
function hhmm(m) {
  let s = m.created_at || "";
  if (s && !/Z$|[+-]\d\d:\d\d$/.test(s)) s += "Z";
  const d = new Date(s);
  return isNaN(d) ? "" : d.toTimeString().slice(0, 5);
}
function esc(s) {
  return (s || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}
function fmt(s) {
  const lines = esc(s).split("\n");
  let out = "";
  for (const raw of lines) {
    const line = raw
      .replace(/\*\*(.+?)\*\*/g, "<b>$1</b>")
      .replace(/`([^`]+)`/g, "<code>$1</code>");
    const t = line.trim();
    if (!t) { out += '<div class="sp"></div>'; continue; }
    if (t.startsWith("### ")) out += `<div class="h sub">${t.slice(4)}</div>`;
    else if (t.startsWith("## ")) out += `<div class="h">${t.slice(3)}</div>`;
    else if (t.startsWith("# ")) out += `<div class="h">${t.slice(2)}</div>`;
    else if (t.startsWith("- ") || t.startsWith("· ")) out += `<div class="li">${t.slice(2)}</div>`;
    else if (/^\d+\.\s/.test(t)) out += `<div class="li">${t}</div>`;
    else out += `<div class="p">${line}</div>`;
  }
  return out;
}
function tryJson(s) {
  const t = (s || "").trim();
  if (!t.startsWith("{")) return null;
  try { return JSON.parse(t); } catch { return null; }
}
function shape(m) {
  const j = tryJson(m.content);
  if (!j) return { kind: "text" };
  if (Array.isArray(j.files)) return { kind: "files", j };
  if (j.command) return { kind: "cmd", j };
  if (j.verdict) return { kind: "review", j };
  if (Array.isArray(j.tasks)) return { kind: "plan", j };
  if (j.summary) return { kind: "files", j };
  return { kind: "text", pretty: JSON.stringify(j, null, 2) };
}
function isLong(m) {
  return !tryJson(m.content) && (m.content || "").length > 480;
}
function toggle(id) {
  const s = new Set(expanded.value);
  s.has(id) ? s.delete(id) : s.add(id);
  expanded.value = s;
}
function sizeLabel(c) {
  return (c || "").length + " 字符";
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
    <div class="meeting-inner">
      <div v-if="!messages.length" class="empty" style="padding:64px 0 40px">
        <div style="font-size:12px;color:var(--muted)">还没有讨论记录</div>
        <div style="margin-top:6px">点右上角「启动」后，团队先开会，再动手</div>
      </div>

      <div v-for="m in messages" :key="m.id" class="msg"
           :class="{ user: isUser(m), expandable: isLong(m) }">
        <div class="avatar ava"
             :style="{ background: colorOf(m), width: '24px', height: '24px', borderRadius: '6px', fontSize: '10.5px' }">
          {{ (m.sender_name || "?").slice(-1) }}
        </div>
        <div class="body">
          <div class="head">
            <span class="who">{{ m.sender_name }}</span>
            <span v-if="agentOf(m)" class="role">{{ agentOf(m).role }}</span>
            <span class="type" :class="{ task_result: m.msg_type === 'task_result' }">
              {{ isUser(m) ? "项目负责人" : (TYPE_LABEL[m.msg_type] || m.msg_type) }}
            </span>
            <span class="time">{{ hhmm(m) }}</span>
          </div>

          <template v-if="shape(m).kind === 'files'">
            <div class="pay">
              <div class="pay-head">
                <span class="badge ok">交付</span>
                <span style="color:#c2cad9">{{ shape(m).j.summary || "产出文件" }}</span>
                <span style="margin-left:auto;font-family:var(--mono);font-size:10px;color:var(--faint)">
                  {{ (shape(m).j.files || []).length }} 个文件
                </span>
              </div>
              <div v-for="f in (shape(m).j.files || [])" :key="f.path" class="pay-row">
                <span style="color:var(--ok)">＋</span>
                <span class="fn">{{ f.path }}</span>
                <span class="sz">{{ sizeLabel(f.content) }}</span>
              </div>
              <div v-if="!(shape(m).j.files || []).length" class="pay-body">本次没有文件产出</div>
            </div>
          </template>

          <template v-else-if="shape(m).kind === 'cmd'">
            <div class="pay">
              <div class="pay-head">
                <span class="badge">测试命令</span>
                <span style="font-family:var(--mono);font-size:10.5px;color:var(--faint)">
                  expect exit {{ shape(m).j.expect_exit }}
                </span>
              </div>
              <div class="pay-body cmd">{{ shape(m).j.command }}</div>
            </div>
          </template>

          <template v-else-if="shape(m).kind === 'review'">
            <div class="pay">
              <div class="pay-head">
                <span class="badge" :class="shape(m).j.verdict === 'PASS' ? 'ok' : 'bad'">
                  {{ shape(m).j.verdict }}
                </span>
                <span style="color:#c2cad9">{{ shape(m).j.note || "审查结论" }}</span>
              </div>
              <div v-for="(i, n) in (shape(m).j.issues || [])" :key="n" class="issue">
                <span class="sev">{{ i.severity }}</span>
                <div>
                  <div class="txt">{{ i.problem }}</div>
                  <div class="ev" v-if="i.evidence">证据：{{ i.evidence }}</div>
                  <div class="ev" v-if="i.fix">建议：{{ i.fix }}</div>
                </div>
              </div>
            </div>
          </template>

          <template v-else-if="shape(m).kind === 'plan'">
            <div class="pay">
              <div class="pay-head">
                <span class="badge">任务拆解</span>
                <span style="color:#c2cad9">{{ shape(m).j.tasks.length }} 个任务</span>
              </div>
              <div v-for="(t, n) in shape(m).j.tasks" :key="n" class="pay-row">
                <span style="color:var(--faint);width:14px">{{ n + 1 }}</span>
                <span class="fn" style="font-family:inherit">{{ t.title }}</span>
                <span class="sz">{{ t.assignee }}</span>
              </div>
            </div>
          </template>

          <template v-else>
            <div v-if="shape(m).pretty" class="content" style="font-family:var(--mono);font-size:11.5px;color:var(--muted)">{{ shape(m).pretty }}</div>
            <div v-else class="content md" :class="{ clamp: isLong(m) && !expanded.has(m.id) }"
                 @click="isLong(m) && toggle(m.id)" v-html="fmt(m.content)"></div>
            <div v-if="isLong(m)" class="meta" style="cursor:pointer" @click="toggle(m.id)">
              {{ expanded.has(m.id) ? "收起" : "展开全文" }}
            </div>
          </template>

          <div v-if="m.tokens || m.cost_usd" class="meta">{{ m.tokens || 0 }} tok · ${{ (m.cost_usd || 0).toFixed(4) }}</div>
        </div>
      </div>

      <div v-if="running" class="msg" style="opacity:.7">
        <div class="avatar ava" style="background:#2a3242;width:24px;height:24px;border-radius:6px;color:#8b95a8">··</div>
        <div class="body">
          <div class="head"><span class="who" style="color:var(--muted)">团队正在工作</span></div>
          <div class="content" style="color:var(--faint)">调度中，结果会自动写入记录</div>
        </div>
      </div>
    </div>
  </div>

  <div class="composer">
    <div class="composer-box">
      <textarea v-model="text" placeholder="补充约束，或 @某位成员 —— 会写入项目记忆并影响后续决策"
                @keydown.enter.exact.prevent="send"></textarea>
      <div class="composer-bar">
        <span class="hint">Enter 发送</span>
        <span class="spacer"></span>
        <button v-for="a in agents.slice(0, 6)" :key="a.id" class="ghost sm" @click="mention(a)">@{{ a.name }}</button>
        <button class="primary sm" :disabled="!canSend" @click="send">发送</button>
      </div>
    </div>
  </div>
</template>
