<script setup>
import { ref, watch, onMounted } from "vue";
import { api } from "../api";

const props = defineProps({ pid: { type: String, required: true } });

const tab = ref("files");
const files = ref([]);
const git = ref({});
const current = ref(null);
const content = ref("");
const tools = ref([]);
const audit = ref([]);
const loading = ref(false);
const err = ref("");

const ICON = { js: "◆", html: "◇", css: "◈", json: "▤", md: "▪", py: "◆", txt: "▫" };
function iconOf(path) {
  const ext = (path.split(".").pop() || "").toLowerCase();
  return ICON[ext] || "▫";
}

async function loadFiles() {
  if (!props.pid) return;
  loading.value = true;
  try {
    const r = await api.files(props.pid);
    files.value = r.files || [];
    git.value = r.git || {};
    if (files.value.length && !current.value) open(files.value[0].path);
  } catch (e) { err.value = String(e.message || e); }
  loading.value = false;
}

async function open(path) {
  current.value = path;
  try {
    const r = await api.file(props.pid, path);
    content.value = r.content;
  } catch (e) { content.value = "读取失败：" + String(e.message || e); }
}

async function loadEvidence() {
  if (!props.pid) return;
  try {
    tools.value = await api.toolcalls(props.pid);
    audit.value = await api.audit(props.pid);
  } catch (e) { err.value = String(e.message || e); }
}

watch(() => props.pid, () => { current.value = null; content.value = ""; check.value = null; loadFiles(); loadEvidence(); });
watch(tab, (v) => { if (v === "evidence") loadEvidence(); else loadFiles(); });
onMounted(() => { loadFiles(); loadEvidence(); });

// 零成本复核：语法门禁 + 真跑工作区测试脚本，不调用任何模型
const check = ref(null);
const checking = ref(false);
async function selfcheck() {
  checking.value = true;
  err.value = "";
  try {
    check.value = await api.selfcheck(props.pid);
  } catch (e) { err.value = String(e.message || e); }
  checking.value = false;
}
</script>

<template>
  <div class="evidence">
    <div class="filelist">
      <div class="seg">
        <button :class="{ on: tab === 'files' }" @click="tab = 'files'">文件</button>
        <button :class="{ on: tab === 'evidence' }" @click="tab = 'evidence'">工具与审计</button>
      </div>

      <template v-if="tab === 'files'">
        <div style="font-size:10.5px;color:var(--faint);padding:0 6px 7px;display:flex;gap:6px;align-items:center">
          <span>{{ files.length }} 个文件</span>
          <span v-if="git.initialized" class="tag">git {{ git.branch || 'local' }}</span>
        </div>
        <div v-for="f in files" :key="f.path" class="file-row" :class="{ active: f.path === current }"
             @click="open(f.path)">
          <span style="color:var(--faint);font-size:10px">{{ iconOf(f.path) }}</span>
          <span class="fn">{{ f.path }}</span>
          <span class="sz">{{ f.size }}B</span>
        </div>
        <div v-if="!files.length" class="empty">{{ loading ? "加载中…" : "工作区还没有文件" }}</div>
      </template>

      <template v-else>
        <div class="side-label" style="margin:2px 0 4px;padding:0 6px">工具调用</div>
        <div v-for="t in tools" :key="t.id" class="tool-line">
          <span :class="t.ok ? 'ok' : 'bad'">{{ t.ok ? "✓" : "✗" }}</span>
          <span style="color:#a8b2c6">{{ t.tool }}</span>
          <span style="color:var(--faint)"> · exit {{ t.exit_code }} · {{ t.duration_ms }}ms</span>
          <div class="sub">{{ (t.args && (t.args.cmd || t.args.path)) || "" }}</div>
        </div>
        <div v-if="!tools.length" class="empty">暂无</div>

        <div class="side-label" style="margin:10px 0 4px;padding:0 6px">审计日志</div>
        <div v-for="a in audit" :key="a.id" class="tool-line">
          <span style="color:var(--muted)">{{ a.actor }}</span><span style="color:var(--faint)"> · {{ a.action }}</span>
          <div class="sub">{{ a.detail }}</div>
        </div>
        <div v-if="!audit.length" class="empty">暂无</div>
      </template>
    </div>

    <div class="preview">
      <div v-if="err" style="color:var(--err);font-size:11.5px;margin-bottom:6px">{{ err }}</div>

      <div class="sc-bar">
        <button class="sc-btn" :disabled="checking" @click="selfcheck">
          {{ checking ? "复核中…" : "复核产出（不花钱）" }}
        </button>
        <span class="sc-hint">语法门禁 + 未定义引用 + 真跑测试脚本，不调用模型</span>
        <template v-if="check">
          <span class="chip" :class="check.ok ? 'ok' : 'bad'">
            {{ check.ok ? "全部通过" : "发现问题" }}
          </span>
          <span class="sc-hint">{{ check.files }} 文件 · 语法失败 {{ check.syntax_failed }} · 未定义引用 {{ check.ref_failed || 0 }} · 脚本失败 {{ check.run_failed }}</span>
        </template>
      </div>

      <div v-if="check && !check.ok" class="sc-detail">
        <div v-for="s in check.syntax.filter(x => !x.ok)" :key="'s' + s.path" class="sc-item">
          <b>{{ s.path }}</b> 语法：{{ s.error }}
        </div>
        <div v-for="f in (check.refs || [])" :key="'f' + f.path" class="sc-item">
          <b>{{ f.path }}</b> 调用了未定义的函数：{{ f.missing.join("、") }}
          <pre class="sc-out">语法能过，运行到调用点会 ReferenceError。定义在分块续写接缝里丢了。</pre>
        </div>
        <div v-for="r in check.runs.filter(x => !x.ok)" :key="'r' + r.path" class="sc-item">
          <b>{{ r.cmd }}</b> 退出码 {{ r.exit_code }}
          <pre class="sc-out">{{ (r.stderr || r.stdout || "").slice(-900) }}</pre>
        </div>
      </div>
      <div v-else-if="check && check.runs.length" class="sc-detail ok">
        <div v-for="r in check.runs" :key="r.path" class="sc-item">
          <b>{{ r.cmd }}</b> 退出码 0 · {{ r.duration_ms }}ms · 进程容器 {{ r.contained ? "已启用" : "未启用" }}
        </div>
      </div>

      <div v-if="current" class="prev-head">
        <span style="color:var(--faint);font-size:11px">{{ iconOf(current) }}</span>
        <span class="fn">{{ current }}</span>
        <span class="hint">只读预览 · 由智能体经工具写入磁盘</span>
      </div>
      <pre v-if="current" class="code">{{ content }}</pre>
      <div v-else class="empty">左侧选择文件，查看磁盘上的真实内容</div>
    </div>
  </div>
</template>

