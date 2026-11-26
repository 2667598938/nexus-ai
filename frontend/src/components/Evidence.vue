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

watch(() => props.pid, () => { current.value = null; content.value = ""; loadFiles(); loadEvidence(); });
watch(tab, (v) => { if (v === "evidence") loadEvidence(); else loadFiles(); });
onMounted(() => { loadFiles(); loadEvidence(); });
</script>

<template>
  <div class="evidence">
    <div class="filelist">
      <div style="display:flex;gap:6px;margin-bottom:10px">
        <button :class="{ on: tab === 'files' }" @click="tab = 'files'">文件</button>
        <button :class="{ on: tab === 'evidence' }" @click="tab = 'evidence'">工具与审计</button>
      </div>

      <template v-if="tab === 'files'">
        <div style="font-size:11px;color:#6b7280;padding:0 8px 8px">
          {{ files.length }} 个文件<span v-if="git.initialized"> · git {{ git.branch || 'local' }}</span>
        </div>
        <div v-for="f in files" :key="f.path" class="file-row" :class="{ active: f.path === current }"
             @click="open(f.path)">
          <span style="overflow:hidden;text-overflow:ellipsis">{{ f.path }}</span>
          <span style="color:#6b7280">{{ f.size }}B</span>
        </div>
        <div v-if="!files.length" class="empty">{{ loading ? "加载中…" : "工作区还没有文件" }}</div>
      </template>

      <template v-else>
        <div class="side-title" style="margin:0 0 6px 0;font-size:11px">工具调用</div>
        <div v-for="t in tools" :key="t.id" class="tool-line">
          <span :class="t.ok ? 'good' : 'bad'">{{ t.ok ? "✓" : "✗" }}</span>
          {{ t.tool }} · exit {{ t.exit_code }} · {{ t.duration_ms }}ms
          <div style="color:#6b7280">{{ (t.args && (t.args.cmd || t.args.path)) || "" }}</div>
        </div>
        <div v-if="!tools.length" class="empty">暂无</div>

        <div class="side-title" style="margin:12px 0 6px 0;font-size:11px">审计日志</div>
        <div v-for="a in audit" :key="a.id" class="tool-line">
          <span style="color:#9ca3af">{{ a.actor }}</span> · {{ a.action }}
          <div style="color:#6b7280">{{ a.detail }}</div>
        </div>
        <div v-if="!audit.length" class="empty">暂无</div>
      </template>
    </div>

    <div class="preview">
      <div v-if="err" style="color:var(--err);font-size:12px">{{ err }}</div>
      <div v-if="current" style="display:flex;justify-content:space-between;margin-bottom:8px">
        <span style="font-family:var(--mono);font-size:12px;color:var(--sub)">{{ current }}</span>
        <span style="font-size:11px;color:#6b7280">只读预览 · 由智能体经工具写入</span>
      </div>
      <pre v-if="current" class="code">{{ content }}</pre>
      <div v-else class="empty">左侧选择文件查看真实内容</div>
    </div>
  </div>
</template>
