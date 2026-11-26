<script setup>
import { ref, computed, watch, onMounted, onUpdated, nextTick } from "vue";
import { agentColor, agentRole, agentShort, roleChar } from "../theme";
import { HeightCache, windowRange } from "../algo/virtual";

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
function whoOf(m) {
  const a = agentOf(m);
  return a ? agentRole(a) : (m.sender_name || "成员");
}
function whoChar(m) {
  const a = agentOf(m);
  return a ? roleChar(a) : (m.sender_name || "?")[0];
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
  if (!j) {
    // 分块续写被 token 上限切断时 JSON 不完整，解析必失败。
    // 不能因此把几千字带 \n 转义的原文直接铺在消息流里——那是一堵读不了的字墙。
    const raw = (m.content || "").trim();
    const pm = raw.match(/^\{\s*"path"\s*:\s*"([^"]+)"/);
    if (pm) return { kind: "partial", j: { path: pm[1], chars: raw.length } };
    return { kind: "text" };
  }
  if (Array.isArray(j.files)) return { kind: "files", j };
  // 0.5.0 的分块续写协议：每轮只交付一个文件 {path, content, done}
  if (j.path && typeof j.content === "string") {
    return { kind: "files", j: { files: [{ path: j.path, content: j.content }], summary: j.summary || "" } };
  }
  if (j.command) return { kind: "cmd", j };
  if (j.verdict) return { kind: "review", j };
  if (Array.isArray(j.tasks)) return { kind: "plan", j };
  if (j.summary) return { kind: "files", j };
  return { kind: "text", pretty: JSON.stringify(j, null, 2) };
}
function isLong(m) {
  const raw = m.content || "";
  if (raw.length <= 760) return false;
  // 结构化卡片（文件清单/审查结论/命令/续写块）有自己的紧凑渲染，不走通用折叠。
  // 但解析成功却认不出类型的 JSON 会被 pretty 打印成一堵字墙，必须一起折叠。
  const j = tryJson(raw);
  if (j && (j.path || j.files || j.tasks || j.verdict || j.command || j.summary)) return false;
  return true;
}
// 真实跑里测试方给出的一行 node -e 命令长达 1600 字符，铺满整屏。
// 命令卡默认只露 4 行，点开才看全。
function isLongCmd(m) {
  const j = tryJson(m.content);
  return !!(j && j.command && String(j.command).length > 220);
}
// 代码/JSON 长行：一行 1600 字符 wrap 成十几行，12 行折叠仍是一堵字墙。
// 这类内容按 5 行折叠，正文散文不受影响。
function isCodeWall(m) {
  const raw = m.content || "";
  return raw.split("\n").some((l) => l.length > 400);
}
function toggle(id) {
  const s = new Set(expanded.value);
  s.has(id) ? s.delete(id) : s.add(id);
  expanded.value = s;
}
function sizeLabel(c) {
  return (c || "").length + " 字符";
}
function lineCount(c) {
  return (c || "").split("\n").length;
}

// 同一成员连续交付单文件时，逐条渲染会刷出七八张一样的卡片。
// 相邻、同发送者、都是 files 型 → 并成一张，文件累加。
const blocks = computed(() => {
  const out = [];
  for (const m of props.messages) {
    const s = shape(m);
    const files = s.kind === "files" ? (s.j.files || []) : [];
    const prev = out[out.length - 1];
    if (s.kind === "files" && prev && prev.kind === "files" && prev.agent === m.sender_agent_id) {
      // 分块续写会对同一个 path 连发多条。按路径合并内容，而不是列出一串同名文件。
      for (const f of files) {
        const hit = prev.files.find((x) => x.path === f.path);
        if (hit) hit.content = (hit.content || "") + (f.content || "");
        else prev.files.push(f);
      }
      prev.merged += 1;
      prev.tokens += m.tokens || 0;
      prev.cost += m.cost_usd || 0;
      if (!prev.summary) prev.summary = s.j.summary || "";
      continue;
    }
    out.push({
      id: m.id, m, kind: s.kind, j: s.j, files,
      summary: s.kind === "files" ? (s.j.summary || "") : "",
      agent: m.sender_agent_id, merged: 1,
      tokens: m.tokens || 0, cost: m.cost_usd || 0,
    });
  }
  return out;
});

/* ---------- 虚拟滚动 ----------
   消息卡高度差异极大，固定估算会让滚动条乱跳，所以用动态高度缓存 + 二分定位。
   少于 80 条时直接全量渲染：此时虚拟化收益为负，还徒增测量误差。 */
const VIRTUAL_THRESHOLD = 80;
const scroller = ref(null);
const cache = new HeightCache(150);
const scrollTop = ref(0);
const viewport = ref(700);
const tick = ref(0);
const stick = ref(true);
const itemEls = new Map();

const virtualOn = computed(() => blocks.value.length > VIRTUAL_THRESHOLD);
const win = computed(() => {
  tick.value; // 依赖测量版本号，回填高度后重算窗口
  if (!virtualOn.value) return { start: 0, end: blocks.value.length, padTop: 0, padBottom: 0 };
  return windowRange(cache, scrollTop.value, viewport.value, blocks.value.length);
});
const visible = computed(() => {
  const w = win.value;
  return blocks.value.slice(w.start, w.end).map((b, i) => ({ b, idx: w.start + i }));
});

function setItem(el, idx) {
  if (el) itemEls.set(idx, el);
  else itemEls.delete(idx);
}
function measure() {
  let changed = false;
  itemEls.forEach((el, idx) => {
    // 卡片有 8px 外边距，getBoundingClientRect 不含它，必须补上否则偏移会累积漂移
    const h = el.getBoundingClientRect().height + 8;
    if (h > 0 && Math.abs((cache.offsetOf(idx + 1) - cache.offsetOf(idx)) - h) > 1) {
      cache.set(idx, h);
      changed = true;
    }
  });
  if (changed) tick.value++;
}
function onScroll() {
  const el = scroller.value;
  if (!el) return;
  scrollTop.value = el.scrollTop;
  viewport.value = el.clientHeight;
  stick.value = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
}
function toBottom(smooth = false) {
  nextTick(() => {
    const el = scroller.value;
    if (!el) return;
    el.scrollTo({ top: el.scrollHeight, behavior: smooth ? "smooth" : "auto" });
    stick.value = true;
  });
}

watch(() => blocks.value.length, (n) => {
  cache.setCount(n);
  tick.value++;
  if (stick.value) toBottom();
});
onMounted(() => {
  cache.setCount(blocks.value.length);
  if (scroller.value) viewport.value = scroller.value.clientHeight;
  toBottom();
});
onUpdated(() => { measure(); });

const canSend = computed(() => text.value.trim().length > 0);
function send() {
  if (!canSend.value) return;
  emit("say", text.value);
  text.value = "";
  stick.value = true;
}
function mention(a) {
  text.value = (text.value ? text.value + " " : "") + "@" + agentShort(a) + " ";
}
</script>

<template>
  <div class="meeting" ref="scroller" @scroll.passive="onScroll">
    <div class="meeting-inner">
      <div v-if="!blocks.length" class="empty" style="padding:64px 0 40px">
        <div style="font-size:12px;color:var(--muted)">还没有讨论记录</div>
        <div style="margin-top:6px">点右上角「启动」后，团队先开会，再动手</div>
      </div>

      <div v-if="virtualOn && win.padTop" :style="{ height: win.padTop + 'px' }"></div>

      <div v-for="{ b, idx } in visible" :key="b.id" class="msg"
           :ref="(el) => setItem(el, idx)"
           :class="[isUser(b.m) ? 'user' : b.kind]"
           :style="isUser(b.m) ? {} : { '--agent': colorOf(b.m) }">

        <!-- 项目负责人：右对齐气泡 -->
        <div v-if="isUser(b.m)" class="ububble">
          <div class="uhead">
            <span>你</span>
            <span class="utag">项目负责人</span>
            <span class="time">{{ hhmm(b.m) }}</span>
          </div>
          <div class="content md" v-html="fmt(b.m.content)"></div>
        </div>

        <!-- AI 成员：带身份色条的消息卡 -->
        <template v-else>
          <div class="ava" :style="{ background: colorOf(b.m) }">
            {{ whoChar(b.m) }}
          </div>
          <div class="body">
            <div class="head">
              <span class="who">{{ whoOf(b.m) }}</span>
              <span class="type" :class="'type-' + (b.m.msg_type || 'status_update')">
                {{ TYPE_LABEL[b.m.msg_type] || b.m.msg_type }}
              </span>
              <span class="spacer"></span>
              <span v-if="b.tokens || b.cost" class="meta-inline">{{ b.tokens }} tok · ${{ b.cost.toFixed(4) }}</span>
              <span class="time">{{ hhmm(b.m) }}</span>
            </div>

            <template v-if="b.kind === 'files'">
              <div class="pay">
                <div class="pay-head">
                  <span class="badge ok">交付</span>
                  <span style="color:#c2cad9">{{ b.summary || "产出文件" }}</span>
                  <span class="spacer" style="flex:1"></span>
                  <span v-if="b.merged > 1" style="font-size:10px;color:var(--faint)">合并 {{ b.merged }} 条记录</span>
                  <span style="font-family:var(--mono);font-size:10px;color:var(--faint)">{{ b.files.length }} 个文件</span>
                </div>
                <div v-for="f in b.files" :key="f.path" class="pay-row">
                  <span style="color:var(--ok)">＋</span>
                  <span class="fn">{{ f.path }}</span>
                  <span v-if="f.purpose" class="purpose">{{ f.purpose }}</span>
                  <span class="sz" v-if="f.content">{{ lineCount(f.content) }} 行 · {{ sizeLabel(f.content) }}</span>
                </div>
                <div v-if="!b.files.length" class="pay-body">本次没有文件产出</div>
              </div>
            </template>

            <template v-else-if="b.kind === 'partial'">
              <div class="pay">
                <div class="pay-head">
                  <span class="badge">续写中</span>
                  <span class="fn">{{ b.j.path }}</span>
                  <span class="spacer" style="flex:1"></span>
                  <span style="font-family:var(--mono);font-size:10px;color:var(--faint)">
                    本块 {{ b.j.chars }} 字符 · 输出达上限，从断点继续
                  </span>
                </div>
              </div>
            </template>

            <template v-else-if="b.kind === 'cmd'">
              <div class="pay">
                <div class="pay-head">
                  <span class="badge">测试命令</span>
                  <span style="font-family:var(--mono);font-size:10.5px;color:var(--faint)">
                    expect exit {{ b.j.expect_exit }}
                  </span>
                </div>
                <div class="pay-body cmd" :class="{ cmdclamp: isLongCmd(b.m) && !expanded.has(b.id) }"
                     @click="isLongCmd(b.m) && toggle(b.id)">{{ b.j.command }}</div>
                <div v-if="isLongCmd(b.m)" class="more cmdmore" @click="toggle(b.id)">
                  {{ expanded.has(b.id) ? "收起命令" : "展开完整命令（" + b.j.command.length + " 字符）" }}
                </div>
              </div>
            </template>

            <template v-else-if="b.kind === 'review'">
              <div class="pay" :class="b.j.verdict === 'PASS' ? 'pay-pass' : 'pay-fail'">
                <div class="pay-head">
                  <span class="badge" :class="b.j.verdict === 'PASS' ? 'ok' : 'bad'">
                    {{ b.j.verdict }}
                  </span>
                  <span style="color:#c2cad9">{{ b.j.note || "审查结论" }}</span>
                  <span class="spacer" style="flex:1"></span>
                  <span v-if="(b.j.issues || []).length" style="font-size:10px;color:var(--faint)">
                    {{ b.j.issues.length }} 个问题
                  </span>
                </div>
                <div v-for="(i, n) in (b.j.issues || [])" :key="n" class="issue">
                  <span class="sev">{{ i.severity }}</span>
                  <div>
                    <div class="txt">{{ i.problem }}</div>
                    <div class="ev" v-if="i.evidence">证据：{{ i.evidence }}</div>
                    <div class="ev" v-if="i.fix">建议：{{ i.fix }}</div>
                  </div>
                </div>
              </div>
            </template>

            <template v-else-if="b.kind === 'plan'">
              <div class="pay">
                <div class="pay-head">
                  <span class="badge">任务拆解</span>
                  <span style="color:#c2cad9">{{ b.j.tasks.length }} 个任务</span>
                </div>
                <div v-for="(t, n) in b.j.tasks" :key="n" class="pay-row">
                  <span style="color:var(--faint);width:14px">{{ n + 1 }}</span>
                  <span class="fn" style="font-family:inherit">{{ t.title }}</span>
                  <span class="sz">{{ t.assignee }}</span>
                </div>
              </div>
            </template>

            <template v-else>
              <div v-if="b.j && b.j.pretty" class="content mono"
                   :class="{ clamp: isLong(b.m) && !expanded.has(b.id) }"
                   @click="isLong(b.m) && toggle(b.id)">{{ b.j.pretty }}</div>
              <div v-else class="content md" :class="{ clamp: isLong(b.m) && !expanded.has(b.id), tight: isCodeWall(b.m) }"
                   @click="isLong(b.m) && toggle(b.id)" v-html="fmt(b.m.content)"></div>
              <div v-if="isLong(b.m)" class="more" @click="toggle(b.id)">
                {{ expanded.has(b.id) ? "收起" : "展开全文" }}
              </div>
            </template>
          </div>
        </template>
      </div>

      <div v-if="virtualOn && win.padBottom" :style="{ height: win.padBottom + 'px' }"></div>

      <div v-if="running" class="msg heartbeat">
        <div class="ava" style="background:#232b39;color:#8b95a8">··</div>
        <div class="body">
          <div class="head"><span class="who" style="color:var(--muted)">团队正在工作</span></div>
          <div class="content" style="color:var(--faint)">调度中，结果会自动写入记录</div>
        </div>
      </div>
    </div>

    <button v-if="virtualOn && !stick" class="jump-latest" @click="toBottom(true)">回到最新 ↓</button>
  </div>

  <div class="composer">
    <div class="composer-box">
      <textarea v-model="text" placeholder="补充约束，或 @某位成员 —— 会写入项目记忆并影响后续决策"
                @keydown.enter.exact.prevent="send"></textarea>
      <div class="composer-bar">
        <span class="hint">Enter 发送</span>
        <span v-if="virtualOn" class="hint">虚拟滚动 {{ visible.length }}/{{ blocks.length }}</span>
        <span class="spacer"></span>
        <button v-for="a in agents.slice(0, 6)" :key="a.id" class="ghost sm"
                :title="'@' + agentRole(a)" @click="mention(a)">@{{ agentShort(a) }}</button>
        <button class="primary sm" :disabled="!canSend" @click="send">发送</button>
      </div>
    </div>
  </div>
</template>