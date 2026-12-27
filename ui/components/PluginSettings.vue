<template>
  <v-dialog :model-value="true" :persistent="saving || dirty" scrollable max-width="760"
    aria-labelledby="kb-plugin-settings-title" @update:model-value="open => !open && close()">
    <v-card>
      <v-card-title id="kb-plugin-settings-title" class="px-6 pt-5">插件设置</v-card-title>
      <v-card-subtitle class="px-6 pb-3 text-wrap">这些设置对整个插件生效，不改变单个知识库的索引。</v-card-subtitle>
      <v-divider />
      <v-card-text class="pa-6">
        <v-progress-linear v-if="loading" indeterminate aria-label="正在读取设置" />
        <v-alert v-else-if="!original" type="error" variant="tonal" role="alert">
          {{ error }} <v-btn variant="text" @click="load">重试</v-btn>
        </v-alert>
        <template v-else>
          <div class="kb-config" :class="{ locked: saving }">
            <div class="config-row"><div><b>{{ fields.chat_libraries.name }}</b><p>支持多选；不选时聊天不查库。</p></div>
              <KnowledgeBaseSelector v-model="form.chat_libraries" /></div>
            <div v-for="key in limits" :key="key" class="config-row">
              <label :for="'settings-' + key"><b>{{ fields[key].name }}</b><p>{{ fields[key].hint }}</p></label>
              <v-text-field :id="'settings-' + key" v-model.number="form[key]" type="number" min="1" max="1000" step="1"
                variant="outlined" density="compact" :aria-label="fields[key].name" hide-details :disabled="saving" />
            </div>
            <div v-for="key in weights" :key="key" class="config-row">
              <label :for="'settings-' + key"><b>{{ fields[key].name }}</b><p>{{ fields[key].hint }}</p></label>
              <v-text-field :id="'settings-' + key" v-model.number="form[key]" type="number" min="0" max="1" step="0.05"
                variant="outlined" density="compact" :aria-label="fields[key].name" hide-details :disabled="saving" />
            </div>
            <div class="config-row"><label for="settings-agentic"><b>{{ fields.chat_mode.name }}</b><p>{{ fields.chat_mode.hint }}</p></label>
              <v-switch id="settings-agentic" v-model="form.chat_mode" true-value="agent" false-value="normal" color="primary"
                density="compact" hide-details class="switch-cell" :aria-label="fields.chat_mode.name" :disabled="saving" /></div>
          </div>
          <SessionKnowledgeRules v-model="form.session_libraries" :default-names="form.chat_libraries" :default-count="form.kb_final_top_k" :invalid="rulesInvalid && !replaceRules" :class="{ locked: saving }"
            @reset="replaceRules = true" />
          <v-divider class="my-5" />
          <div class="d-flex flex-wrap align-center justify-space-between ga-2">
            <div><h3 class="text-subtitle-1 font-weight-bold">网页导入</h3>
              <span class="text-body-2">Tavily 密钥：{{ keyCount === null ? '无法读取本地配置' : keyCount ? '本插件已保存 ' + keyCount + ' 把' : hasKey ? '使用 KiraAI 搜索插件的密钥' : '未配置' }}</span>
            </div>
            <v-btn variant="tonal" :disabled="saving" @click="keyOpen = true">管理密钥</v-btn>
          </div>
          <p class="text-caption mt-2">用来抓取网页内容。</p>
        </template>
      </v-card-text>
      <v-divider />
      <v-card-actions class="px-4 py-3 d-flex flex-wrap">
        <span v-if="original" class="text-body-2 me-auto" :class="error ? 'text-error' : ''" role="status" aria-live="polite">
          {{ error || (saving ? '正在保存…' : dirty ? '有未保存的更改' : saved ? '设置已保存' : '') }}
        </span>
        <v-spacer v-if="!original" />
        <v-btn variant="text" :disabled="saving" @click="close">{{ dirty ? '取消' : '关闭' }}</v-btn>
        <v-btn v-if="original" color="primary" variant="tonal" :loading="saving"
          :disabled="saving || !dirty" @click="save">保存设置</v-btn>
      </v-card-actions>
    </v-card>
    <TavilyKeyDialog v-model="keyOpen" @success="count => { keyCount = count; hasKey = true; }" />
  </v-dialog>
</template>

<script setup>
import { computed, onMounted, ref, watch } from 'vue';
import { configApi } from '../api.js';
import fields from '../chatSettings.json';
import KnowledgeBaseSelector from './shared/KnowledgeBaseSelector.vue';
import SessionKnowledgeRules from './SessionKnowledgeRules.vue';
import TavilyKeyDialog from '../views/knowledge-base/components/TavilyKeyDialog.vue';

const emit = defineEmits(['close']);
const limits = ['kb_fusion_top_k', 'kb_final_top_k'];
const weights = ['kb_dense_weight'];
const rulesInvalid = ref(false), replaceRules = ref(false);
const form = ref({}), original = ref(null);
const loading = ref(true), saving = ref(false), saved = ref(false), error = ref('');
const keyOpen = ref(false), hasKey = ref(false), keyCount = ref(0);
const changes = computed(() => original.value ? Object.fromEntries(
  Object.keys(fields).filter(key => (key === 'session_libraries' && replaceRules.value) ||
    JSON.stringify(form.value[key]) !== JSON.stringify(original.value[key])).map(key => [key, form.value[key]])
) : {});
const dirty = computed(() => Object.keys(changes.value).length > 0);
watch(form, () => { error.value = ''; saved.value = false; }, { deep: true, flush: 'sync' });

async function load() {
  loading.value = true;
  error.value = '';
  try {
    const { data: { data } } = await configApi.get();
    const values = Object.fromEntries(Object.entries(fields).map(([key, meta]) => [key, data[key] ?? meta.default]));
    rulesInvalid.value = !!data.session_rules_invalid;
    form.value = JSON.parse(JSON.stringify(values));
    original.value = values;
    hasKey.value = data.tavily_configured;
    keyCount.value = data.tavily_key_count;
  } catch (err) {
    error.value = err.message || '设置读取失败。';
  } finally { loading.value = false; }
}
async function save() {
  if (saving.value || !dirty.value) return;
  saving.value = true;
  error.value = '';
  try {
    const patch = { ...changes.value };
    for (const key of limits) {
      if (!(key in patch)) continue;
      const n = Number(patch[key]);
      if (!Number.isInteger(n) || n < 1 || n > 1000) throw new Error(fields[key].name + '必须是 1 到 1000 的整数。');
      patch[key] = n;
    }
    for (const key of weights) {
      if (!(key in patch)) continue;
      const raw = patch[key];
      const n = Number(raw);
      if (raw === '' || raw === null || typeof raw === 'boolean' || !Number.isFinite(n) || n < 0 || n > 1)
        throw new Error(fields[key].name + '必须是 0 到 1 之间的数值。');
      patch[key] = n;
    }
    if ('session_libraries' in patch) {
      patch.session_libraries = Object.fromEntries(Object.entries(patch.session_libraries).filter(([, rule]) => Object.keys(rule).length));
      for (const rule of Object.values(patch.session_libraries)) {
        if (Object.hasOwn(rule,'kb_final_top_k') && (!Number.isInteger(rule.kb_final_top_k) || rule.kb_final_top_k < 1 || rule.kb_final_top_k > 1000))
          throw new Error('会话最终返回条数必须是 1 到 1000 的整数。');
      }
    }
    await configApi.update(patch);
    if ('session_libraries' in patch) form.value.session_libraries = patch.session_libraries;
    if ('session_libraries' in patch) { rulesInvalid.value = false; replaceRules.value = false; }
    original.value = JSON.parse(JSON.stringify(form.value));
    saved.value = true;
  } catch (err) {
    error.value = err.message || '未能保存，修改已保留。';
  } finally { saving.value = false; }
}
function close() { if (!saving.value && !keyOpen.value) emit('close'); }
onMounted(load);
</script>

<style scoped>
.kb-config {border:1px solid rgba(var(--v-theme-on-surface),.18);border-radius:8px;}
.config-row {display:grid;grid-template-columns:minmax(0,1.25fr) minmax(0,1fr);align-items:center;gap:20px;padding:14px 16px;}
.config-row + .config-row {border-top:1px solid rgba(var(--v-theme-on-surface),.12);}
.config-row p {font-size:.875rem;line-height:1.5;margin:4px 0 0;color:rgba(var(--v-theme-on-surface),.72);}
.switch-cell {justify-self:end;}
.locked {pointer-events:none;}
@media(max-width:600px){.config-row {grid-template-columns:minmax(0,1fr);gap:8px;}.switch-cell {justify-self:start;}}
</style>
