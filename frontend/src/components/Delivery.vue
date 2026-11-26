<script setup>
import { ref, computed, watch, onMounted } from "vue";

import { api } from "../api";

const props = defineProps({
  pid: { type: String, default: "" },
  agents: { type: Array, default: () => [] },
  tasks: { type: Array, default: () => [] },
});
const emit = defineEmits(["goto"]);

const man = ref(null);
const doc = ref("");
const showDoc = ref(false);
const history = ref([]);
const last = ref(null);
const loading = ref(false);
const exporting = ref(false);
const err = ref("");

async function load() {
  if (!props.pid) return;
  loading.value = true; err.value = "";
  try {
    man.value = await api.delivery(props.pid);
    history.value = await api.exports(props.pid);
  } catch (e) { err.value = String(e.message || e); }
  loading.value = false;
}
onMounted(load);
watch(() => props.pid, load);

const j = computed(() => (man.value ? man.value.judgement : null));
const files = computed(() => (man.value ? man.value.files : []));
const team = computed(() => (man.value ? man.value.team : []));
const decisions = computed(() => (man.value ? man.value.decisions : []));

function fmtBytes(n) {
  if (n < 1024) return n + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
  return (n / 1024 / 1024).toFixed(2) + " MB";
}
function fmtTime(ts) {
  return new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false });
}

async function doExport() {
  exporting.value = true; err.value = "";
  try {
    last.value = await api.exportZip(props.pid);
    history.value = await api.exports(props.pid);
  } catch (e) { err.value = String(e.message || e); }
  exporting.value = false;
}

async function toggleDoc() {
  if (!showDoc.value && !doc.value) {
    try { doc.value = (await api.deliveryDoc(props.pid)).markdown; }
    catch (e) { err.value = String(e.message || e); return; }
  }
  showDoc.value = !showDoc.value;
}

function taskOf(path) {
  return (props.tasks || []).find((t) => (t.outputs || []).includes(path));
}
function jumpTask(path) {
  const t = taskOf(path);
  if (t) emit("goto", { view: "board", taskId: t.id });
}
</script>

<template>
  <div class="settings">
    <div class="settings-inner">
      <div class="settings-head">
        <div>
          <h2>交付中心</h2>
          <p>
            清单里的每个文件都<b>从磁盘现读、sha256 现算</b>，不采信数据库历史值。
            交付结论由任务状态推导，不达标会直接列出原因，不做粉饰。导出为真实 zip，含产物、
            人可读交付说明与机读清单。全过程不调用模型、不花钱。
          </p>
        </div>
        <div class="head-btns">
          <button class="ghost" :disabled="!pid || loading" @click="load">重新核对</button>
          <button class="ghost" :disabled="!pid" @click="toggleDoc">
            {{ showDoc ? "收起交付说明" : "查看交付说明" }}
          </button>
          <button class="primary" :disabled="!pid || exporting" @click="doExport">
            {{ exporting ? "打包中…" : "导出交付包" }}
          </button>
        </div>
      </div>

      <div v-if="err" class="settings-msg bad">{{ err }}</div>
      <div v-if="loading" class="settings-msg">正在核对工作区真实文件…</div>

      <template v-if="man">
        <div class="verdict" :class="j.deliverable ? 'ok' : 'bad'">
          <div class="v-main">
            <b>{{ j.verdict }}</b>
            <span>{{ j.task_done }}/{{ j.task_total }} 任务完成 · {{ j.file_count }} 个文件 · {{ fmtBytes(j.total_bytes) }}</span>
          </div>
          <div class="v-meta">
            {{ man.project.kind || "未标注领域" }} · ${{ man.project.spent_usd }} / ${{ man.project.budget_usd }}
            · {{ man.project.model_calls }} 次调用
          </div>
        </div>

        <div v-if="j.blockers.length" class="blockers">
          <div class="bl-title">未达标原因</div>
          <div v-for="(b, i) in j.blockers" :key="i" class="bl-item">{{ b }}</div>
        </div>

        <div class="cross-note" :class="man.review_independence.cross_vendor ? 'ok' : 'warn'">
          <template v-if="man.review_independence.cross_vendor">
            独立审查方：<b>{{ man.review_independence.independent_reviewers.join("、") }}</b>，与产出方分属不同厂商
          </template>
          <template v-else>
            <b>审查方与产出方同厂商，交叉审查只是形式上的，本结论不构成独立质量背书</b>
          </template>
        </div>

        <div v-if="last" class="settings-msg">
          已落盘 <b>{{ last.filename }}</b>（{{ fmtBytes(last.bytes) }}，{{ last.file_count }} 个产物）·
          <a class="dl" :href="last.download" download>下载</a>
        </div>

        <div class="sec-title">成果清单<span class="sec-sub">点文件名可跳到产出它的任务</span></div>
        <div class="dlv-table">
          <div class="dlv-head"><span>文件</span><span>行数</span><span>大小</span><span>sha256</span></div>
          <div v-for="f in files" :key="f.path" class="dlv-row">
            <button class="dlv-path" :class="{ link: taskOf(f.path) }" @click="jumpTask(f.path)">
              {{ f.path }}
            </button>
            <span class="num">{{ f.binary ? "二进制" : f.lines }}</span>
            <span class="num">{{ fmtBytes(f.bytes) }}</span>
            <code class="hash" :title="f.sha256">{{ f.sha256.slice(0, 12) }}</code>
          </div>
          <div v-if="!files.length" class="dlv-empty">工作区没有产物文件</div>
        </div>

        <div class="sec-title">协作团队与职责边界</div>
        <div class="dlv-team">
          <div v-for="t in team" :key="t.key" class="dlv-member">
            <b>{{ t.name }}</b>
            <span class="cap-chips">
              <i v-for="c in t.capabilities" :key="c" class="cap" :class="{ rev: c === 'review' }">{{ c }}</i>
            </span>
            <span class="dm-vendor">{{ t.vendor }} · {{ t.model }}</span>
            <div class="dm-charter">{{ t.charter || "未声明职责边界" }}</div>
          </div>
        </div>

        <template v-if="decisions.length">
          <div class="sec-title">决策记录</div>
          <div v-for="d in decisions" :key="d.code" class="dlv-dec">
            <b>{{ d.code }}</b><span class="chip">{{ d.status }}</span>{{ d.topic }}
          </div>
        </template>

        <div v-if="showDoc" class="doc-box">
          <div class="doc-head">DELIVERY.md（与 zip 内完全一致）</div>
          <pre class="doc-pre">{{ doc }}</pre>
        </div>

        <template v-if="history.length">
          <div class="sec-title">历史交付包<span class="sec-sub">可重复下载与比对</span></div>
          <div v-for="h in history" :key="h.filename" class="dlv-hist">
            <a class="dl" :href="h.download" download>{{ h.filename }}</a>
            <span class="num">{{ fmtBytes(h.bytes) }}</span>
            <span class="hist-time">{{ fmtTime(h.created_at) }}</span>
          </div>
        </template>
      </template>
    </div>
  </div>
</template>