<script setup>
import { ref, computed, watch, onMounted, onUpdated, nextTick } from "vue";
import { agentColor, agentRole, agentShort, roleChar } from "../theme";
import { HeightCache, windowRange } from "../algo/virtual";

const props = defineProps({
  messages: { type: Array, default: () => [] },
  agents: { type: Array, default: () => [] },
  status: { type: String, default: "" },
  running: { type: Boolean, default: false },
  deliveries: { type: Array, default: () => [] },
  legacy: { type: Boolean, default: false },
  mode: { type: String, default: "" },
  guard: { type: String, default: "go" },
});
const emit = defineEmits(["say"]);

const text = ref("");
const expanded = ref(new Set());
const quoteOf = ref("");
const quoteText = ref("");
const supersede = ref(false);

const TYPE_LABEL = {
  proposal: "立场", objection: "质疑", decision: "裁决", task_assignment: "派工",
  task_result: "交付", review: "审查", tool_call: "工具", status_update: "状态",
  answer: "回答", user_message: "发言", agent_question: "提问", collab_invite: "邀请",
  limit_reached: "已达安全上限", budget_paused: "预算暂停", system_note: "系统",
  converged: "自然结束",
};

const DELIVERY_STATE = {
  pending: "待处理", seen: "处理中", answered: "已回复", declined: "已拒绝", expired: "已结束",
};
const REASON_TEXT = { mention: "点名", role: "职责", chair: "主控", broadcast: "广播", invited: "受邀" };

const readOnly = computed(() => props.legacy);
const blocked = computed(() => props.guard !== "go");
const canWrite = computed(() => !readOnly.value && !blocked.value);

function deliveriesOf(id) {
  return (props.deliveries || []).filter((d) => d.msg_id === id);
}
function quotedOf(m) {
  if (!m.quote_of) return null;
  return props.messages.find((x) => x.id === m.quote_of) || null;
}
function isSystem(m) {
  return m.sender_agent_id === "system" || m.sender_type === "system";
}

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

const canSend = computed(() => text.value.trim().length > 0 && canWrite.value);
function newClientId() {
  try { return crypto.randomUUID(); } catch { return "c" + Date.now() + Math.random().toString(16).slice(2); }
}
function send() {
  if (!canSend.value) return;
  emit("say", {
    content: text.value.trim(), clientMessageId: newClientId(),
    quoteOf: quoteOf.value, supersede: supersede.value && !!quoteOf.value,
  });
  text.value = "";
  quoteOf.value = "";
  quoteText.value = "";
  supersede.value = false;
  stick.value = true;
}
function quote(m) {
  quoteOf.value = m.id;
  supersede.value = false;
  const t = (m.content || "").replace(/\s+/g, " ").slice(0, 90);
  quoteText.value = (isUser(m) ? "你" : whoOf(m)) + "：" + t;
}
function clearQuote() {
  quoteOf.value = "";
  quoteText.value = "";
  supersede.value = false;
}
function mention(a) {
  text.value = (text.value ? text.value + " " : "") + "@" + (a.display_name || agentRole(a)) + " ";
}
</script>

<template>
  <div class="meeting" ref="scroller" @scroll.passive="onScroll">
    <div class="meeting-inner">
      <div v-if="!blocks.length" class="empty-state">
        <span class="empty-ico">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M21 11.5a8.5 8.5 0 0 1-8.5 8.5H8l-4 3v-5.2A8.5 8.5 0 1 1 21 11.5z"/><circle cx="9" cy="11.5" r="1"/><circle cx="13" cy="11.5" r="1"/><circle cx="17" cy="11.5" r="1"/></svg>
        </span>
        <b>还没有讨论记录</b>
        <p v-if="readOnly">旧项目为只读：可查看历史、文件与导出，暂不能继续发言。</p>
        <p v-else>在下方 @ 一位成员，或直接说明目标；被点名的人会真实调用模型作答。</p>
      </div>

      <div v-if="virtualOn && win.padTop" :style="{ height: win.padTop + 'px' }"></div>

      <div v-for="{ b, idx } in visible" :key="b.id" class="msg"
           :ref="(el) => setItem(el, idx)"
           :class="[isUser(b.m) ? 'user' : b.kind]"
           :style="isUser(b.m) ? {} : { '--agent': colorOf(b.m) }">

        <!-- 项目负责人：与成员同一行结构，不再做成右侧聊天气泡 -->
        <template v-if="isUser(b.m)">
          <div class="ava uava">我</div>
          <div class="ububble">
          <div class="uhead">
            <span>你</span>
            <span class="utag">项目负责人</span>
            <span v-if="b.m.state === 'superseded'" class="sup-tag">已被取代</span>
            <span class="time">{{ hhmm(b.m) }}</span>
          </div>
          <div v-if="quotedOf(b.m)" class="quoted">
            引用 {{ whoOf(quotedOf(b.m)) }}<span v-if="quotedOf(b.m).state === 'superseded'" class="sup-tag">已取代</span>：{{ (quotedOf(b.m).content || '').slice(0, 90) }}
          </div>
          <div class="content md" v-html="fmt(b.m.content)"></div>
          <div v-if="(b.m.addressee_ids || []).length" class="uaddr">
            <span v-for="aid in b.m.addressee_ids" :key="aid">@{{ (agents.find(a => a.id === aid) || {}).display_name || (agents.find(a => a.id === aid) || {}).role || '成员' }}</span>
          </div>
          </div>
        </template>

        <!-- 系统消息：上限、预算、暂停。必须显式区别于成员发言，不能伪装成讨论结论 -->
        <template v-else-if="isSystem(b.m)">
          <div class="syscard" :class="b.m.msg_type">
            <span class="sysbadge">{{ TYPE_LABEL[b.m.msg_type] || "系统" }}</span>
            <div class="sysbody" v-html="fmt(b.m.content)"></div>
            <span class="time">{{ hhmm(b.m) }}</span>
          </div>
        </template>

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
              <span v-if="agentOf(b.m) && agentOf(b.m).capability_level === 'limited'" class="cap-limited"
                    :title="agentOf(b.m).degraded_reason || '该模型未稳定遵循结构化输出，已降级为仅发言'">
                能力受限
              </span>
              <span v-if="b.m.state === 'superseded'" class="sup-tag">已被取代</span>
              <span class="spacer"></span>
              <button class="quote-btn" title="引用这条发言" @click="quote(b.m)">引用</button>
              <span v-if="b.tokens || b.cost" class="meta-inline">{{ b.tokens }} tok · ${{ b.cost.toFixed(4) }}</span>
              <span class="time">{{ hhmm(b.m) }}</span>
            </div>

            <div v-if="quotedOf(b.m)" class="quoted">
              引用 {{ whoOf(quotedOf(b.m)) }}<span v-if="quotedOf(b.m).state === 'superseded'" class="sup-tag">已取代</span>：{{ (quotedOf(b.m).content || '').slice(0, 90) }}
            </div>

            <template v-if="b.kind === 'files'">
              <div class="pay">
                <div class="pay-head">
                  <span class="badge ok">交付</span>
                  <span style="color:var(--muted)">{{ b.summary || "产出文件" }}</span>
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
                  <span style="color:var(--muted)">{{ b.j.note || "审查结论" }}</span>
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
                  <span style="color:var(--muted)">{{ b.j.tasks.length }} 个任务</span>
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

            <!-- 投递状态：这条发言叫醒了谁、对方处理到哪一步 -->
            <div v-if="deliveriesOf(b.m.id).length" class="dchips">
              <span v-for="d in deliveriesOf(b.m.id)" :key="d.id" class="dchip" :class="'d-' + d.state">
                → {{ d.recipient_name || d.recipient_id }}
                <i>{{ (d.reasons || []).map(r => REASON_TEXT[r] || r).join("·") }}</i>
                <b>{{ DELIVERY_STATE[d.state] || d.state }}</b>
                <em v-if="d.decline_reason">（{{ d.decline_reason }}）</em>
              </span>
            </div>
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
    <div v-if="readOnly" class="composer-lock">
      旧执行引擎项目：P2 期间只读。历史、文件与导出仍可查看；复制为新协作项目（P3）后才能继续发言。
    </div>
    <div v-else-if="blocked" class="composer-lock warn">
      交流已暂停（{{ guard === "budget" ? "预算耗尽" : "项目已停止" }}）。已有成果与进度保留，补充预算或解除停止后可继续。
    </div>
    <div class="composer-box" :class="{ disabled: !canWrite }">
      <div v-if="quoteText" class="quote-preview">
        <span>{{ quoteText }}</span>
        <label class="sup-check">
          <input type="checkbox" v-model="supersede" /> 以此为新结论
        </label>
        <button class="ghost sm" @click="clearQuote">取消引用</button>
      </div>
      <textarea v-model="text" :disabled="!canWrite"
                :placeholder="readOnly ? '该项目只读，不能继续发言' : '直接说目标，或 @某位成员 —— 被点名的人会真实调用模型回答'"
                @keydown.enter.exact.prevent="send"></textarea>
      <div class="composer-bar">
        <span class="hint">Enter 发送 · 可点消息上的「引用」带入上下文</span>
        <span v-if="virtualOn" class="hint">虚拟滚动 {{ visible.length }}/{{ blocks.length }}</span>
        <span class="spacer"></span>
        <button v-for="a in agents.slice(0, 8)" :key="a.id" class="ghost sm"
                :disabled="!canWrite" :title="'@' + agentRole(a)" @click="mention(a)">@{{ agentShort(a) }}</button>
        <button class="primary sm" :disabled="!canSend" @click="send">发送</button>
      </div>
    </div>
  </div>
</template>
