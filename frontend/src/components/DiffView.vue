<script setup>
import { ref, computed, watch, onMounted } from "vue";
import { api } from "../api";
import { diffLines, toHunks, diffStats, splitLines } from "../algo/diff";

const props = defineProps({ pid: { type: String, default: "" } });

const files = ref([]);
const path = ref("");
const versions = ref([]);
const vfrom = ref(0);
const vto = ref(0);
const raw = ref(null);
const loading = ref(false);
const err = ref("");
const onlyChanges = ref(true);
const split = ref(false);

async function loadFiles() {
  if (!props.pid) return;
  try {
    const r = await api.files(props.pid);
    files.value = r.files || [];
    if (!path.value && files.value.length) {
      // 默认挑一个有多版本的文件，返工痕迹最值得看
      const cand = files.value.find((f) => /\.(js|ts|py|html|css|json|md)$/i.test(f.path));
      path.value = (cand || files.value[0]).path;
    }
    if (path.value) await loadVersions();
  } catch (e) { err.value = String(e.message || e); }
}

async function loadVersions() {
  if (!path.value) return;
  try {
    versions.value = await api.versions(props.pid, path.value);
    if (versions.value.length >= 2) {
      vfrom.value = versions.value[versions.value.length - 2].version;
      vto.value = versions.value[versions.value.length - 1].version;
    } else if (versions.value.length === 1) {
      vfrom.value = vto.value = versions.value[0].version;
    }
    await loadDiff();
  } catch (e) { err.value = String(e.message || e); }
}

async function loadDiff() {
  if (!path.value) return;
  loading.value = true;
  err.value = "";
  try {
    raw.value = await api.diff(props.pid, path.value, vfrom.value, vto.value);
  } catch (e) {
    err.value = String(e.message || e);
    raw.value = null;
  } finally { loading.value = false; }
}

const ops = computed(() => {
  if (!raw.value) return [];
  return diffLines(splitLines(raw.value.from.content), splitLines(raw.value.to.content));
});
const stats = computed(() => diffStats(ops.value));
const hunks = computed(() => toHunks(ops.value, 3));
const shown = computed(() =>
  onlyChanges.value ? hunks.value : [{ aStart: 1, bStart: 1, ops: ops.value }]);

const pairs = computed(() => {
  // 并排视图：把连续的 del/add 配成左右两栏，其余对齐
  const out = [];
  for (const h of shown.value) {
    let i = 0;
    while (i < h.ops.length) {
      const o = h.ops[i];
      if (o.type === "eq") { out.push({ l: o, r: o }); i++; continue; }
      const dels = [];
      const adds = [];
      while (i < h.ops.length && h.ops[i].type === "del") dels.push(h.ops[i++]);
      while (i < h.ops.length && h.ops[i].type === "add") adds.push(h.ops[i++]);
      const n = Math.max(dels.length, adds.length);
      for (let k = 0; k < n; k++) out.push({ l: dels[k] || null, r: adds[k] || null });
    }
  }
  return out;
});

function pick(p) { path.value = p; loadVersions(); }
watch(() => props.pid, () => { path.value = ""; raw.value = null; loadFiles(); });
onMounted(loadFiles);
defineExpose({ reload: loadFiles });
</script>

<template>
  <div class="pane diff-pane">
    <div class="pane-head">
      <div>
        <div class="pane-title">返工差异</div>
        <div class="pane-sub">Myers O(ND) 行级差分 · 直接对比同一文件两个版本的真实内容</div>
      </div>
      <span class="spacer"></span>
      <label class="toggle"><input type="checkbox" v-model="onlyChanges" />只看改动</label>
      <label class="toggle"><input type="checkbox" v-model="split" />并排</label>
      <button class="ghost sm" :disabled="loading" @click="loadDiff">重算</button>
    </div>

    <div v-if="err" class="banner">{{ err }}</div>

    <div class="diff-body">
      <div class="diff-side">
        <div class="ds-label">文件</div>
        <button v-for="f in files" :key="f.path" class="diff-file"
                :class="{ on: f.path === path }" @click="pick(f.path)">
          <span class="fn">{{ f.path }}</span>
          <span class="sz">{{ f.size }}B</span>
        </button>
        <div v-if="!files.length" class="empty small">工作区还没有文件</div>
      </div>

      <div class="diff-main">
        <div v-if="versions.length" class="diff-bar">
          <span class="db-label">版本</span>
          <select v-model.number="vfrom" class="mini-select" @change="loadDiff">
            <option v-for="v in versions" :key="'f' + v.version" :value="v.version">v{{ v.version }}</option>
          </select>
          <span class="arrow">→</span>
          <select v-model.number="vto" class="mini-select" @change="loadDiff">
            <option v-for="v in versions" :key="'t' + v.version" :value="v.version">v{{ v.version }}</option>
          </select>
          <span class="spacer"></span>
          <span class="stat add">+{{ stats.add }}</span>
          <span class="stat del">−{{ stats.del }}</span>
          <span class="stat">{{ stats.same }} 行未变</span>
          <span v-if="versions.length < 2" class="stat warn">只有一个版本，还没有返工记录</span>
        </div>

        <div v-if="!raw" class="empty" style="padding:60px 0">
          <div style="font-size:12px;color:var(--muted)">选一个文件看它的版本差异</div>
        </div>

        <div v-else-if="!stats.add && !stats.del" class="empty" style="padding:60px 0">
          <div style="font-size:12px;color:var(--muted)">这两个版本内容完全一致</div>
        </div>

        <template v-else-if="!split">
          <div v-for="(h, hi) in shown" :key="hi" class="hunk">
            <div class="hunk-head">@@ 原文件 {{ h.aStart }} 行起 · 新文件 {{ h.bStart }} 行起 @@</div>
            <div v-for="(o, oi) in h.ops" :key="oi" class="dl" :class="o.type">
              <span class="ln">{{ o.aLine || "" }}</span>
              <span class="ln">{{ o.bLine || "" }}</span>
              <span class="sg">{{ o.type === "add" ? "+" : o.type === "del" ? "−" : " " }}</span>
              <span class="tx">{{ o.text }}</span>
            </div>
          </div>
        </template>

        <template v-else>
          <div class="split-head"><span>v{{ vfrom }}</span><span>v{{ vto }}</span></div>
          <div v-for="(p, i) in pairs" :key="i" class="split-row">
            <div class="sc" :class="p.l ? p.l.type : 'gap'">
              <span class="ln">{{ p.l ? (p.l.aLine || "") : "" }}</span>
              <span class="tx">{{ p.l ? p.l.text : "" }}</span>
            </div>
            <div class="sc" :class="p.r ? p.r.type : 'gap'">
              <span class="ln">{{ p.r ? (p.r.bLine || "") : "" }}</span>
              <span class="tx">{{ p.r ? p.r.text : "" }}</span>
            </div>
          </div>
        </template>
      </div>
    </div>
  </div>
</template>