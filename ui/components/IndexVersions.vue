<template>
  <v-card variant="outlined" class="pa-4 mt-4">
    <h3 class="text-h6">索引版本</h3>
    <p class="text-body-2 text-medium-emphasis mb-4">换嵌入模型不用换库或重传文档。先用新版本试搜，满意后再启用；旧版本会保留。</p>
    <div class="build"><v-select v-model="model" label="目标嵌入模型" :items="models" item-value="id" item-title="name" variant="outlined" density="comfortable" hide-details />
      <v-btn variant="tonal" color="primary" :disabled="!model || busy || loading" @click="act('build')">构建或复用版本</v-btn></div>
    <p role="status" class="my-2 text-body-2">{{ message || (loading ? '正在读取版本…' : '') }}</p>
    <v-alert v-if="actionError || listError" type="error" variant="tonal">{{ actionError || listError }} <v-btn variant="text" @click="actionError = ''; load()">刷新</v-btn></v-alert>
    <div v-for="v in rows" :key="v.id" class="version">
      <div><strong>{{ v.label }}</strong> <v-chip size="small" :color="v.active ? 'primary' : undefined">{{ v.active ? '正在使用' : v.stale ? '资料已变化' : states[v.state] }}</v-chip>
        <div class="text-caption text-medium-emphasis">{{ v.model }} · {{ short(v.id) }} · {{ v.dimension || '未知' }} 维 · {{ v.count }} 块</div>
        <p v-if="v.state==='building'">已处理 {{ v.done }} / {{ v.count }} 块</p><p v-if="v.error">{{ v.error }}</p></div>
      <div v-if="!v.active" class="actions"><v-btn v-if="v.state==='building'" variant="text" :disabled="busy" @click="act('cancel', v)">取消构建</v-btn>
        <template v-else><v-btn v-if="v.state==='ready' && !v.stale" variant="tonal" :disabled="busy" @click="openTrial(v)">试搜</v-btn>
          <v-btn v-if="v.state==='ready' && !v.stale" variant="tonal" :disabled="!v.tested || busy" @click="confirm={type:'activate',v}">启用</v-btn>
          <v-btn variant="text" color="error" :disabled="busy" @click="confirm={type:'delete',v}">删除版本</v-btn></template></div>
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
  </v-card>
</template>
<script setup>
import { ref, watch, onBeforeUnmount } from 'vue';
import { raw } from '../api.js';

const props = defineProps({ kbId: String, models: Array });
const emit = defineEmits(['updated']);
const rows = ref([]), loading = ref(false), busy = ref(false), message = ref('');
const listError = ref(''), actionError = ref('');
const model = ref(null), selected = ref(null), query = ref(''), hits = ref([]), trialMessage = ref(''), confirm = ref(null);
const states = { ready: '可用', building: '构建中', interrupted: '已中断', failed: '失败', cancelled: '已取消' };
const short = id => id === 'legacy' ? '初始版本' : id.slice(0, 8);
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

async function act(kind, v) {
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
      const result = await raw(path, 'POST', { model: model.value });
      if (!view.current()) return;
      expectingBuild = !result.reused;
      refreshFailures = 0;
      note = result.reused ? '已找到相同版本，无需重新构建。' : '已开始构建，当前索引仍可使用。';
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
.build,.version,.actions{display:flex;align-items:center;gap:12px;flex-wrap:wrap}.build>.v-select{flex:1 1 220px;min-width:0}.version{border-top:1px solid rgba(var(--v-theme-on-surface),.15);padding:16px 0;justify-content:space-between;overflow-wrap:anywhere}.actions{gap:6px}.version>div{min-width:0}li{white-space:pre-wrap;overflow-wrap:anywhere}.v-card p{line-height:1.55}@media(max-width:600px){.build{display:grid}.version{align-items:flex-start}.actions{flex-wrap:wrap}}
</style>