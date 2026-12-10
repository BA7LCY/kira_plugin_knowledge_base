<template>
  <details @toggle="onToggle" class="session-rules my-4">
    <summary class="text-subtitle-2">按会话单独设置（可选）</summary>
    <p class="text-body-2 my-2">每个选项都可以独立跟随全局。单独选库后清空所有标签，表示这个会话不查库。</p>
    <v-alert v-if="invalid" type="warning" variant="tonal">旧会话规则无法读取，当前不会查库。
      <v-btn variant="text" @click="$emit('reset')">清空旧规则，保存后改用默认库</v-btn>
    </v-alert>
    <template v-else>
      <div v-for="(rule, sid) in modelValue" :key="sid" class="rule-row mb-3">
        <div class="rule-header"><strong class="sid">{{ options.find(s => s.value === sid)?.title || sid }}</strong>
          <v-btn variant="text" size="small" @click="remove(sid)">全部恢复默认</v-btn></div>
        <v-checkbox label="单独指定知识库" density="compact" hide-details :model-value="Object.hasOwn(rule,'kb_names')"
          @update:model-value="on => change(sid, 'kb_names', on ? [...defaultNames] : undefined)" />
        <KnowledgeBaseSelector v-if="Object.hasOwn(rule,'kb_names')" :model-value="rule.kb_names" @update:model-value="change(sid, 'kb_names', $event)" />
        <small v-if="!Object.hasOwn(rule,'kb_names')">知识库跟随全局</small><small v-else-if="!rule.kb_names.length">该会话不查库</small>
        <v-checkbox label="单独指定最终返回条数" density="compact" hide-details :model-value="Object.hasOwn(rule,'kb_final_top_k')"
          @update:model-value="on => change(sid, 'kb_final_top_k', on ? Number(defaultCount) : undefined)" />
        <v-text-field v-if="Object.hasOwn(rule,'kb_final_top_k')" :model-value="rule.kb_final_top_k" label="本会话最终返回条数"
          type="number" min="1" max="1000" step="1" density="compact" variant="outlined" hide-details
          @update:model-value="n => change(sid, 'kb_final_top_k', n === '' || n == null ? '' : Number(n))" />
        <small v-else>条数跟随全局（{{ defaultCount }}）</small>
      </div>
      <v-alert v-if="error" type="warning" variant="tonal">会话列表读取失败；已有规则仍可编辑。<v-btn variant="text" @click="load">重试</v-btn></v-alert>
      <v-autocomplete label="添加会话规则" variant="outlined" density="compact" clearable hide-details
        :items="available" :loading="loading" :model-value="null" no-data-text="没有可添加的会话" @update:model-value="id => id && set(id, {})" />
    </template>
  </details>
</template>
<script setup>
import { computed, ref } from 'vue';
import { configApi } from '../api.js';
import KnowledgeBaseSelector from './shared/KnowledgeBaseSelector.vue';
const props = defineProps({modelValue: {type: Object, required:true}, invalid:Boolean, defaultNames:{type:Array,required:true}, defaultCount:{type:[Number,String],required:true}});
const emit = defineEmits(['update:modelValue','reset']);
const options = ref([]), loading = ref(false), error = ref(false), loaded = ref(false);
const available = computed(() => options.value.filter(s => !Object.hasOwn(props.modelValue, s.value)));
function set(sid, rule) { emit('update:modelValue', {...props.modelValue, [sid]: rule}); }
function change(sid, key, value) {
  const rule = {...props.modelValue[sid]};
  if (value === undefined) delete rule[key]; else rule[key] = value;
  set(sid, rule);
}
function remove(sid) { const next = {...props.modelValue}; delete next[sid]; emit('update:modelValue', next); }
function onToggle(e) { if (e.target.open && !loaded.value) load(); }
async function load() {
  if (loading.value) return;
  loading.value=true; error.value=false;
  try { options.value=await configApi.sessions(); loaded.value=true; }
  catch { error.value=true; } finally { loading.value=false; }
}
</script>
<style scoped>
summary {cursor:pointer;padding:12px 0;} .sid {overflow-wrap:anywhere;min-width:0;} .session-rules{min-width:0}.session-rules>p{max-width:64ch;line-height:1.6;margin-bottom:16px!important}.rule-header{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap}.rule-row{display:grid;grid-template-columns:minmax(0,1fr);align-items:start;gap:8px;padding:16px;border:1px solid rgba(var(--v-theme-on-surface),.17);border-radius:8px}.rule-row small{padding-inline-start:12px}.session-rules>.v-autocomplete{margin-top:16px}.rule-row :deep(.v-field){min-width:0}@media(max-width:600px){.rule-row{padding:12px}.rule-header{align-items:flex-start}.session-rules>summary{white-space:normal}}
</style>
