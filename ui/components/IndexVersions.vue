<template>
  <v-card variant="outlined" class="pa-4 mt-4">
    <h3 class="text-h6">索引版本</h3>
    <p class="text-body-2 text-medium-emphasis mb-4">换嵌入模型不用换库或重传文档。同一实际模型只改 API 地址或 Provider 条目时，旧索引会在首次检索前自动抽样验证；只改 API Key 不会触发重建或重新验证。模型名、维度或向量配置变化时，请选择目标模型验证并手动确认复用。通过后创建新版本，再试搜、启用；旧版本会保留。指纹一致时可跳过抽样，也可强制抽样复核。</p>
    <div class="build"><v-select v-model="model" label="目标嵌入模型" :items="models" item-value="id" item-title="name" variant="outlined" density="comfortable" hide-details />
      <v-btn variant="tonal" color="primary" :disabled="!model || busy || loading" @click="act('build')">构建或复用版本</v-btn></div>
    <p role="status" class="my-2 text-body-2">{{ message || (loading ? '正在读取版本…' : '') }}</p>
    <v-alert v-if="actionError || listError" type="error" variant="tonal">{{ actionError || listError }} <v-btn variant="text" @click="actionError = ''; load()">刷新</v-btn></v-alert>
    <div v-for="v in rows" :key="v.id" class="version">
      <div><strong>{{ v.label }}</strong> <v-chip size="small" :color="v.active ? 'primary' : undefined">{{ v.active ? '正在使用' : v.stale ? '资料已变化' : states[v.state] }}</v-chip>
        <v-chip v-if="v.active && v.connection_blocked" size="small" color="error">连接验证未通过</v-chip>
        <v-chip v-else-if="v.active && v.connection_pending" size="small" color="warning">连接待验证</v-chip>
        <div class="text-caption text-medium-emphasis">{{ v.model }} · {{ short(v.id) }} · {{ v.dimension || '未知' }} 维 · {{ v.count }} 块</div>
        <div v-if="v.active" class="text-caption text-medium-emphasis">连接指纹 {{ shortFp(v.connection) }} · <span v-if="v.connection_blocked" class="text-error">连接变化抽样未通过，检索和写入已暂停</span><span v-else-if="v.connection_pending">连接配置已变化，首次检索前自动抽样验证，验证前暂停写入</span><span v-else-if="v.connection">连接已验证</span><span v-else>连接信息待确认</span></div>
        <div v-if="v.active && v.connection_error" class="text-caption text-error">{{ v.connection_error }}</div>
        <div v-if="v.reused_from" class="text-caption text-medium-emphasis">复用自 {{ short(v.reused_from) }}，已验证向量兼容性</div>
        <div v-if="v.forced_rebuild" class="text-caption text-medium-emphasis">强制抽样未通过后重建的新候选版本</div>
        <p v-if="v.state==='building'">已处理 {{ v.done }} / {{ v.count }} 块</p><p v-if="v.error">{{ v.error }}</p></div>
      <div class="actions">
        <v-btn v-if="v.state==='ready' && !v.stale" variant="tonal" color="primary" :disabled="!model || busy || loading" @click="openVerify(v)">验证复用</v-btn>
        <v-btn v-if="v.verification" variant="text" :disabled="busy" @click="openReport(v)">验证报告</v-btn>
        <template v-if="!v.active">
          <v-btn v-if="v.state==='building'" variant="text" :disabled="busy" @click="act('cancel', v)">取消构建</v-btn>
          <template v-else><v-btn v-if="v.state==='ready' && !v.stale" variant="tonal" :disabled="busy" @click="openTrial(v)">试搜</v-btn>
            <v-btn v-if="v.state==='ready' && !v.stale" variant="tonal" :disabled="!v.tested || busy" @click="confirm={type:'activate',v}">启用</v-btn>
            <v-btn variant="text" color="error" :disabled="busy" @click="confirm={type:'delete',v}">删除版本</v-btn></template>
        </template>
      </div>
    </div>
    <v-dialog :model-value="!!selected" @update:model-value="on => !on && !busy && (selected=null)" max-width="620"><v-card v-if="selected" class="pa-5">
      <h3>试搜：{{ selected.label }}</h3><p class="my-2">只用这个版本的向量查找原文，不切换当前库。</p>
      <v-text-field v-model="query" :disabled="busy" label="试搜问题" variant="outlined" maxlength="2000" @keyup.enter="act('trial',selected)" />
      <p v-if="trialMessage" role="status">{{ trialMessage }}</p><ol class="pl-5"><li v-for="hit in hits" :key="hit.chunk_id" class="my-2">{{ hit.content }}</li></ol>
      <div class="actions"><v-btn variant="text" :disabled="busy" @click="selected=null">关闭</v-btn><v-btn color="primary" :disabled="busy || !query.trim()" @click="act('trial',selected)">开始试搜</v-btn></div>
    </v-card></v-dialog>
    <v-dialog :model-value="!!confirm" @update:model-value="on => !on && !busy && (confirm=null)" max-width="480"><v-card v-if="confirm" class="pa-5">
      <h3>{{ confirm.type==='delete' ? '确认删除这个历史索引？' : '确认启用这个版本？' }}</h3>
      <p class="my-3">{{ confirm.v.label }} · {{ short(confirm.v.id) }}</p>
      <p>{{ confirm.type==='delete' ? '只删除这份向量索引，不能撤销。文档、分块和当前索引不变。' : '之后的检索和上传都会使用这个模型；旧索引仍然保留。' }}</p>
      <div class="actions mt-4"><v-btn variant="text" :disabled="busy" @click="confirm=null">取消</v-btn><v-btn :color="confirm.type==='delete'?'error':'primary'" :disabled="busy" @click="act(confirm.type,confirm.v)">{{ confirm.type==='delete' ? '确认删除' : '确认启用' }}</v-btn></div>
    </v-card></v-dialog>
    <v-dialog :model-value="!!verifyDialog" @update:model-value="on => !on && !busy && (verifyDialog=null)" max-width="760">
      <v-card v-if="verifyDialog" class="pa-5">
        <h3>{{ verifyDialog.mode==='report' ? '验证报告：' : '验证复用：' }}{{ verifyDialog.v.label }}</h3>
        <p v-if="!verifyDialog.report" class="my-2">目标模型：{{ modelLabel(verifyDialog.target) }}</p>
        <p v-if="busy" role="status">正在验证，请稍候…</p>
        <v-alert v-if="verifyDialog.error" type="error" variant="tonal" class="mb-2">{{ verifyDialog.error }}</v-alert>
        <template v-if="verifyDialog.report">
          <v-alert v-if="verifyDialog.v.stale" type="warning" variant="tonal" class="mb-2">资料已变化，这份历史报告仅作记录；请重新验证或构建新版本。</v-alert>
          <v-alert :type="verifyDialog.report.passed ? (verifyDialog.report.already && !verifyDialog.report.forced ? 'info' : 'success') : 'error'" variant="tonal" class="mb-2">
            <template v-if="verifyDialog.report.connection_changed && verifyDialog.report.connection_verified">连接配置已变化，抽样通过；已保存新的连接信息，原索引继续使用，无需新建版本。</template>
            <template v-else-if="verifyDialog.report.already && verifyDialog.report.forced">强制抽样通过，原版本可继续使用，无需新建版本。</template>
            <template v-else-if="verifyDialog.report.already">当前模型与该版本索引一致，已跳过抽样验证。<span v-if="verifyDialog.report.metrics && verifyDialog.report.metrics.total_chunks > 0">如需复核，可点「强制抽样验证」。</span></template>
            <template v-else-if="verifyDialog.report.passed">验证通过，可以复用现有索引。</template>
            <template v-else>{{ verifyDialog.report.reason || '验证未通过。' }}<span v-if="verifyDialog.report.connection_changed"> 连接配置已变化，验证通过前检索和写入不会继续使用该连接。</span><span v-if="verifyDialog.report.force_rebuild"> 当前索引和绑定不会改变；可点「强制重建」生成新候选版本，仍需试搜后手动启用。</span></template>
          </v-alert>
          <v-alert v-if="verifyDialog.message" type="info" variant="tonal" class="mb-2">{{ verifyDialog.message }}</v-alert>
          <p class="text-body-2 mt-2">源版本：{{ verifyDialog.report.source.label }}（{{ verifyDialog.report.source.model }}，{{ verifyDialog.report.source.dimension || '未知' }} 维，{{ verifyDialog.report.source.count }} 块） → 目标模型：{{ verifyDialog.report.target.label }}（{{ verifyDialog.report.target.model }}，{{ verifyDialog.report.target.dimension || '未知' }} 维）</p>
          <p class="text-caption text-medium-emphasis">源指纹 {{ shortFp(verifyDialog.report.source.fingerprint) }} → 目标指纹 {{ shortFp(verifyDialog.report.target.fingerprint) }} · 验证时间 {{ when(verifyDialog.report.verified_at) }}</p>
          <p v-if="verifyDialog.report.source.connection || verifyDialog.report.target.connection" class="text-caption text-medium-emphasis">源连接 {{ shortFp(verifyDialog.report.source.connection) }} → 目标连接 {{ shortFp(verifyDialog.report.target.connection) }}</p>
          <p v-if="verifyDialog.report.phase || verifyDialog.report.fingerprint_match" class="text-body-2 mt-2">阶段：{{ phaseLabel(verifyDialog.report) }}<span v-if="verifyDialog.report.fingerprint_match && !(verifyDialog.report.already && !verifyDialog.report.forced)"> · 模型指纹一致</span></p>
          <p v-if="verifyDialog.report.metrics && verifyDialog.report.metrics.sample_size !== undefined" class="text-body-2 mt-2">抽样 {{ verifyDialog.report.metrics.sample_size }} / {{ verifyDialog.report.metrics.total_chunks ?? '?' }} 块<span v-if="typeof verifyDialog.report.metrics.mean_cosine === 'number'"> · 平均余弦 {{ fixed(verifyDialog.report.metrics.mean_cosine, 6) }}</span><span v-if="typeof verifyDialog.report.metrics.self_topk === 'number'"> · 自检索命中 {{ percent(verifyDialog.report.metrics.self_topk) }}</span><span v-if="typeof verifyDialog.report.metrics.topk_overlap === 'number'"> · 近邻重合 {{ percent(verifyDialog.report.metrics.topk_overlap) }}</span></p>
          <p v-if="verifyDialog.report.metrics && verifyDialog.report.metrics.documents_total !== undefined" class="text-caption text-medium-emphasis">抽样覆盖：{{ coverageText(verifyDialog.report) }}<span v-if="verifyDialog.report.metrics.sample_digest"> · 样本摘要 {{ verifyDialog.report.metrics.sample_digest }}</span></p>
          <div v-if="oldBindings.length" class="mt-2">
            <div class="text-caption text-medium-emphasis">旧模型绑定记录</div>
            <div v-for="b in oldBindings" :key="b.version" class="text-body-2">{{ b.label }}（{{ b.model }}） · {{ b.dimension || '未知' }} 维 · {{ short(b.version) }} · 指纹 {{ shortFp(b.fingerprint) }}</div>
          </div>
          <table v-if="verifyDialog.report.checks && verifyDialog.report.checks.length" class="checks">
            <thead><tr><th>检查项</th><th>结果</th><th>要求</th><th>状态</th></tr></thead>
            <tbody><tr v-for="c in verifyDialog.report.checks" :key="c.key">
              <td>{{ c.label }}</td><td>{{ c.value }}</td><td>{{ c.requirement }}</td>
              <td><v-chip size="small" :color="c.skipped ? undefined : c.passed ? 'success' : 'error'">{{ c.skipped ? '跳过' : c.passed ? '通过' : '未通过' }}</v-chip></td>
            </tr></tbody>
          </table>
          <p v-if="verifyDialog.mode==='verify' && verifyDialog.report.passed && !verifyDialog.report.already && !verifyDialog.report.version" class="mt-3">复用会复制当前索引为新版本，不会修改旧版本或文档；新版本仍需试搜后才能启用。</p>
        </template>
        <div class="actions mt-4">
          <v-btn variant="text" :disabled="busy" @click="verifyDialog=null">关闭</v-btn>
          <template v-if="verifyDialog.mode==='verify'">
            <v-btn v-if="verifyDialog.error && !verifyDialog.report" variant="tonal" :disabled="busy" @click="runVerify(false)">重新验证</v-btn>
            <template v-if="verifyDialog.report && !verifyDialog.report.version">
              <v-btn v-if="!verifyDialog.report.passed" variant="tonal" :disabled="busy" @click="runVerify(false)">重新验证</v-btn>
              <v-btn v-if="canForceVerify(verifyDialog.report)" variant="tonal" :disabled="busy" @click="runVerify(false, true)">强制抽样验证</v-btn>
              <v-btn v-if="canForceRebuild(verifyDialog.report)" color="warning" variant="tonal" :disabled="busy" @click="rebuild(true)">强制重建</v-btn>
              <v-btn v-if="!verifyDialog.report.already && !verifyDialog.report.force_rebuild" variant="tonal" :disabled="busy" @click="rebuild(false)">重新构建</v-btn>
              <v-btn v-if="verifyDialog.report.passed && !verifyDialog.report.already" color="primary" :disabled="busy" @click="runVerify(true)">确认复用</v-btn>
            </template>
          </template>
        </div>
      </v-card>
    </v-dialog>
  </v-card>
</template>
<script setup>
import { computed, ref, watch, onBeforeUnmount } from 'vue';
import { raw } from '../api.js';

const props = defineProps({ kbId: String, models: Array });
const emit = defineEmits(['updated']);
const rows = ref([]), loading = ref(false), busy = ref(false), message = ref('');
const listError = ref(''), actionError = ref('');
const model = ref(null), selected = ref(null), query = ref(''), hits = ref([]), trialMessage = ref(''), confirm = ref(null), verifyDialog = ref(null);
const states = { ready: '可用', building: '构建中', interrupted: '已中断', failed: '失败', cancelled: '已取消' };
const short = id => id === 'legacy' ? '初始版本' : id.slice(0, 8);
const shortFp = fp => fp ? fp.slice(0, 12) : '—';
const when = ts => typeof ts === 'number' ? new Date(ts * 1000).toLocaleString() : '—';
const fixed = (value, digits = 6) => typeof value === 'number' ? value.toFixed(digits) : '—';
const percent = value => typeof value === 'number' ? (value * 100).toFixed(1) + '%' : '—';
const phaseLabel = report => {
  if (report.connection_changed) {
    const base = report.phase === 'confirm' ? '确认复核（独立二次抽样）' : '连接变化抽样';
    return report.connection_verified ? base + ' · 通过' : base;
  }
  if (report.already && !report.forced) return '指纹一致，未抽样';
  const base = report.phase === 'confirm' ? '确认复核（独立二次抽样）' : '首次验证';
  return report.forced ? base + ' · 强制抽样' : base;
};
const kindNames = { code: '代码', zh: '中文', en: '英文', mixed: '中英混合', other: '其他' };
const lengthNames = { short: '短', medium: '中', long: '长' };
const coverageText = report => {
  const m = report.metrics || {};
  const kinds = (m.kinds_sampled || []).map(k => kindNames[k] || k).join('、') || '—';
  const lengths = (m.lengths_sampled || []).map(k => lengthNames[k] || k).join('、') || '—';
  return `文档 ${m.documents_sampled ?? 0} / ${m.documents_total ?? 0} · 内容类型 ${(m.kinds_sampled || []).length} / ${(m.kinds_total || []).length}（${kinds}） · 长度 ${(m.lengths_sampled || []).length} / ${(m.lengths_total || []).length}（${lengths}）`;
};
const canForceVerify = report => !!(report && report.already && !report.forced && report.fingerprint_match && report.metrics && report.metrics.total_chunks > 0);
const canForceRebuild = report => !!(report && !report.passed && report.force_rebuild);
const modelLabel = id => (props.models || []).find(m => m.id === id)?.name || id || '';
const oldBindings = computed(() => {
  const dialog = verifyDialog.value;
  if (!dialog) return [];
  if (dialog.mode === 'report') return dialog.v?.previous_bindings || [];
  return dialog.report?.version?.previous_bindings || [];
});
const base = kb => '/knowledge-bases/' + encodeURIComponent(kb) + '/indexes';
let timer, seq = 0, viewRevision = 0, disposed = false, expectingBuild = false, refreshFailures = 0;

const capture = () => {
  const kb = props.kbId;
  const revision = viewRevision;
  return { kb, current: () => !disposed && revision === viewRevision && kb === props.kbId };
};

async function load() {
  const view = capture();
  const token = ++seq;
  const current = () => token === seq && view.current();
  clearTimeout(timer);
  if (!view.kb || disposed) return;
  loading.value = true;
  try {
    const data = await raw(base(view.kb));
    if (!current()) return;
    if (!Array.isArray(data)) throw new Error('未收到有效的索引版本列表。');
    rows.value = data;
    listError.value = '';
    refreshFailures = 0;
    expectingBuild = data.some(v => v.state === 'building');
    if (expectingBuild) timer = setTimeout(load, 1500);
  } catch (e) {
    if (!current()) return;
    listError.value = e.message;
    if (expectingBuild && ![400, 401, 403, 404].includes(e.status) && ++refreshFailures < 3) {
      timer = setTimeout(load, 1500 * 2 ** refreshFailures);
    }
  } finally {
    if (current()) loading.value = false;
  }
}

function openTrial(v) {
  if (busy.value) return;
  selected.value = v;
  query.value = '';
  hits.value = [];
  trialMessage.value = '';
}

function openVerify(v) {
  if (busy.value || !model.value) return;
  actionError.value = '';
  verifyDialog.value = { v, target: model.value, report: null, error: '', message: '', mode: 'verify' };
  void runVerify(false);
}

function openReport(v) {
  if (busy.value || !v.verification) return;
  actionError.value = '';
  verifyDialog.value = { v, target: v.model, report: v.verification, error: '', message: '', mode: 'report' };
}

async function runVerify(confirm, force = false) {
  const dialog = verifyDialog.value;
  if (busy.value || !dialog) return;
  const view = capture();
  if (!view.kb || disposed) return;
  const same = () => view.current() && verifyDialog.value === dialog;
  busy.value = true;
  dialog.error = '';
  dialog.message = '';
  if (!confirm) dialog.report = null;
  try {
    const result = await raw(base(view.kb) + '/' + encodeURIComponent(dialog.v.id) + '/verify', 'POST', { model: dialog.target, confirm: !!confirm, force: !!force });
    if (!same()) return;
    if (!result || typeof result !== 'object' || !Array.isArray(result.checks)) throw new Error('未收到有效的验证报告。');
    dialog.report = result;
    if (result.created && result.version) dialog.message = '已创建复用版本（' + short(result.version.id) + '），请先试搜再启用。';
    else if (result.existing && result.version) dialog.message = '已找到相同模型的可用版本（' + short(result.version.id) + '），无需重复创建。';
    else if (result.already && result.connection_changed) dialog.message = '连接变化抽样通过，已保存新的连接信息，原版本继续使用，未新建版本。';
    else if (result.already && result.forced) dialog.message = '强制抽样通过，原版本可继续使用，未新建版本。';
    await load();
  } catch (e) {
    if (!same()) return;
    dialog.error = e.message || '验证失败。';
  } finally {
    if (view.current()) busy.value = false;
  }
}

async function rebuild(force = false) {
  if (busy.value || !verifyDialog.value) return;
  const target = verifyDialog.value.target;
  verifyDialog.value = null;
  if (model.value !== target) model.value = target;
  await act('build', null, force);
}

async function act(kind, v, force = false) {
  const trialQuery = kind === 'trial' ? query.value : null;
  if (busy.value || (trialQuery !== null && !trialQuery.trim())) return;
  const view = capture();
  if (!view.kb || disposed) return;
  const sameTrial = () => view.current() && selected.value?.id === v?.id && query.value === trialQuery;
  busy.value = true;
  message.value = '';
  actionError.value = '';
  if (kind === 'trial') trialMessage.value = '';
  const path = base(view.kb) + (v ? '/' + encodeURIComponent(v.id) : '');
  let note = '';
  try {
    if (kind === 'build') {
      const payload = { model: model.value };
      if (force) payload.force = true;
      const result = await raw(path, 'POST', payload);
      if (!view.current()) return;
      expectingBuild = !result.reused;
      refreshFailures = 0;
      note = result.reused ? '已找到相同版本，无需重新构建。' : force ? '已开始强制重建，当前索引不变；新版本需试搜后手动启用。' : '已开始构建，当前索引仍可使用。';
    } else if (kind === 'trial') {
      const result = await raw(path + '/trial', 'POST', { query: trialQuery });
      if (!sameTrial()) return;
      if (!Array.isArray(result)) throw new Error('未收到有效的试搜结果。');
      hits.value = result;
      trialMessage.value = '试搜完成：' + result.length + ' 条原文。';
    } else if (kind === 'delete') {
      await raw(path, 'DELETE', { confirmed_version: v.id });
      if (!view.current()) return;
      confirm.value = null;
      note = '已删除历史索引。';
    } else {
      await raw(path + '/' + kind, 'POST');
      if (!view.current()) return;
      confirm.value = null;
      note = kind === 'activate' ? '已启用该版本。' : '已取消构建。';
      if (kind === 'activate') emit('updated');
    }
    await load();
    if (view.current()) message.value = note;
  } catch (e) {
    if (!view.current()) return;
    if (kind === 'trial') {
      if (sameTrial()) trialMessage.value = e.message;
    } else {
      confirm.value = null;
      actionError.value = e.message;
    }
  } finally {
    if (view.current()) busy.value = false;
  }
}

watch(query, () => {
  hits.value = [];
  trialMessage.value = '';
}, { flush: 'sync' });

watch(() => props.kbId, () => {
  viewRevision += 1;
  clearTimeout(timer);
  expectingBuild = false;
  refreshFailures = 0;
  rows.value = [];
  selected.value = null;
  confirm.value = null;
  verifyDialog.value = null;
  model.value = null;
  query.value = '';
  hits.value = [];
  trialMessage.value = '';
  message.value = '';
  listError.value = '';
  actionError.value = '';
  loading.value = false;
  busy.value = false;
  void load();
}, { immediate: true, flush: 'sync' });
onBeforeUnmount(() => { disposed = true; seq += 1; clearTimeout(timer); });
</script>
<style scoped>
.build,.version,.actions{display:flex;align-items:center;gap:12px;flex-wrap:wrap}.build>.v-select{flex:1 1 220px;min-width:0}.version{border-top:1px solid rgba(var(--v-theme-on-surface),.15);padding:16px 0;justify-content:space-between;overflow-wrap:anywhere}.actions{gap:6px}.version>div{min-width:0}li{white-space:pre-wrap;overflow-wrap:anywhere}.v-card p{line-height:1.55}.checks{width:100%;border-collapse:collapse;margin-top:8px}.checks th,.checks td{text-align:left;padding:6px 8px;border-top:1px solid rgba(var(--v-theme-on-surface),.12);vertical-align:top;overflow-wrap:anywhere}.checks th{font-weight:500;color:rgba(var(--v-theme-on-surface),.6)}@media(max-width:600px){.build{display:grid}.version{align-items:flex-start}.actions{flex-wrap:wrap}}
</style>