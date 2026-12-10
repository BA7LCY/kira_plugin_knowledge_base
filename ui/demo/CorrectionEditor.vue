<template>
  <v-dialog :model-value="!!editing" :persistent="busy === 'save'" max-width="890" scrollable
    aria-label="订正文本块" @update:model-value="on => !on && close()">
    <v-card v-if="editing">
      <div class="head">
        <div><div v-if="demo" class="text-overline">布局演示 · 不写入知识库</div><h2>订正文本块</h2></div>
        <v-btn icon="mdi-close" aria-label="关闭订正" variant="text" :disabled="busy === 'save'" @click="close" />
      </div>
      <v-card-text>
        <p><strong>{{ (block || src).kb_name }} / {{ (block || src).doc_name }} / 第 {{ (block || src).chunk_index + 1 }} 块</strong></p>
        <p v-if="editing.ticket" class="mt-2">反馈：{{ editing.ticket.feedback }}</p>
        <v-progress-linear v-if="busy === 'load'" indeterminate aria-label="正在加载当前正文" />
        <v-alert v-if="error" type="error" variant="tonal" class="mt-2">{{ error }}
          <v-btn v-if="conflict || !block" variant="text" :disabled="!!busy" @click="load(!!block)">重新读取当前正文</v-btn>
        </v-alert>
        <template v-if="block">
          <v-alert v-if="changed" class="mt-2" type="warning" variant="tonal">当前正文与反馈时不同，请按当前正文核对。</v-alert>
          <details v-if="changed"><summary>查看反馈时原文</summary><p class="original">{{ src.content }}</p></details>
          <div class="columns">
            <div><h4>当前正文（只读）</h4><p class="original">{{ block.content }}</p></div>
            <div>
              <h4>修订后正文</h4>
              <v-textarea aria-label="修订后正文" v-model="draft" rows="4" auto-grow variant="outlined" hide-details
                :readonly="!!busy" @update:model-value="preview = false" />
            </div>
          </div>
          <div class="actions mt-3">
            <v-btn v-if="demo" variant="text" @click="saveSampleDraft">保存演示草稿</v-btn>
            <v-btn color="primary" :disabled="!!busy || !dirty || conflict" @click="preview = true">预览差异</v-btn>
          </div>
          <section v-if="preview" class="diff">
            <h4>保存前核对</h4>
            <p>{{ parts[0] }}<del>{{ parts[1] }}</del><ins>{{ parts[2] }}</ins>{{ parts[3] }}</p>
            <v-btn color="primary" :disabled="!!busy || !dirty || conflict" :loading="busy === 'save'" @click="publish">
              {{ demo ? '确认模拟发布' : '确认保存订正' }}
            </v-btn>
          </section>
        </template>
        <p role="status" class="mt-3">{{ message }}</p>
        <small v-if="demo">草稿仅在本次网页中保留。模拟发布不会调用模型、重算向量或修改上传的文件。</small>
        <small v-else>确认订正后更新此块和检索索引，不改上传的原文件。</small>
      </v-card-text>
    </v-card>
  </v-dialog>
</template>

<script setup>
import { computed, ref, watch } from 'vue';
import { client, demo, diff, drafts, editing, key, lastCorrection } from './review.js';

const src = computed(() => editing.value?.src);
const block = ref(null), draft = ref(''), preview = ref(false);
const busy = ref(''), message = ref(''), error = ref(''), conflict = ref(false);
const dirty = computed(() => !!draft.value.trim() && draft.value !== block.value?.content);
const parts = computed(() => diff(block.value?.content || '', draft.value));
const changed = computed(() => !!editing.value?.ticket && src.value?.content !== block.value?.content);
let serial = 0;

function close() {
  if (busy.value === 'save') return;
  ++serial;
  editing.value = null;
}

async function load(keepDraft = false) {
  if (!editing.value) return;
  const run = ++serial;
  busy.value = 'load';
  preview.value = false;
  error.value = '';
  try {
    const current = await client.get(src.value);
    if (run !== serial) return;
    block.value = current;
    conflict.value = false;
    if (keepDraft) message.value = '已重新读取正文，保留你的草稿，请重新核对差异。';
    else {
      const sample = demo ? drafts[key(src.value)] : null;
      draft.value = sample?.base === current.content ? sample.text : current.content;
    }
  } catch (err) {
    if (run === serial) error.value = err.message || '无法读取当前正文。';
  } finally {
    if (run === serial) busy.value = '';
  }
}

watch(editing, next => {
  ++serial;
  block.value = null;
  draft.value = message.value = error.value = busy.value = '';
  preview.value = conflict.value = false;
  if (next) void load();
}, { immediate: true });

function saveSampleDraft() {
  drafts[key(src.value)] = { base: block.value.content, text: draft.value };
  message.value = '演示草稿已保存，检索不变。';
}

async function publish() {
  if (busy.value || !dirty.value || !preview.value || conflict.value) return;
  const run = ++serial;
  const ticketId = editing.value.ticket?.id;
  busy.value = 'save';
  error.value = message.value = '';
  try {
    const result = await client.save(src.value, { revision: block.value.revision, text: draft.value, feedback_id: ticketId });
    if (run !== serial) return;
    block.value = result;
    draft.value = result.content;
    preview.value = false;
    lastCorrection.value = { block: result, ticketId };
    message.value = demo ? '模拟发布完成，仅更新本页演示。'
      : ticketId && !result.feedback_moved_to_retest ? '正文与索引已更新，工单状态未变，请回审核页核对。'
        : '正文与索引已更新。可以用原问题复测。';
  } catch (err) {
    if (run !== serial) return;
    conflict.value = err.status === 409;
    error.value = err.message || '未能确认保存，请重新读取当前正文再试。';
  } finally {
    if (run === serial) busy.value = '';
  }
}
</script>
<style scoped>.head,.actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap}.head{padding:16px 24px;justify-content:space-between}.columns{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin:16px 0}.columns>div{min-width:0}.columns h4{margin-bottom:8px}.original,.diff p{padding:12px;white-space:pre-wrap;overflow-wrap:anywhere;background:rgba(var(--v-theme-on-surface),.05);border-radius:6px}.diff{margin-top:16px}.diff p{margin:8px 0}.diff del{background:rgba(var(--v-theme-error),.18)}.diff ins{background:rgba(var(--v-theme-success),.22)}@media(max-width:640px){.columns{grid-template-columns:minmax(0,1fr)}.head{padding:12px 16px}}
.head h2{margin:0;font-size:22px}
</style>
