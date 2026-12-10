<template>
  <v-dialog :model-value="true" :persistent="saving || !!pendingDelete.length" max-width="1040" scrollable aria-label="反馈审核"
    @update:model-value="on => !on && !saving && !pendingDelete.length && $emit('close')">
    <v-card>
      <div class="heading">
        <div><div v-if="demo" class="text-overline">布局演示 · 样例数据</div><h2>反馈审核</h2></div>
        <v-btn aria-label="关闭反馈审核" icon="mdi-close" variant="text" :disabled="saving" @click="$emit('close')" />
      </div>
      <v-card-text class="body">
        <p class="lede">核对当时实际返回的资料。提交反馈不会修改资料，也不会改变排名。</p>
        <div class="filters" role="group" aria-label="反馈队列">
          <v-btn v-for="(label, state) in states" :key="state" size="small" :variant="filter === state ? 'tonal' : 'text'"
            :color="filter === state ? 'primary' : undefined" :aria-pressed="filter === state" :disabled="saving"
            @click="choose(state)">{{ label }} · {{ counts[state] ?? 0 }}</v-btn>
        </div>
        <v-progress-linear v-if="loading" indeterminate aria-label="正在加载反馈" />
        <v-alert v-else-if="loadError" type="error" variant="tonal">
          {{ loadError }} <v-btn variant="text" @click="loadQueue()">重试</v-btn>
        </v-alert>
        <template v-else-if="list.length">
          <div class="selection-bar" role="group" aria-label="批量处理反馈">
            <label class="page-check">
              <input type="checkbox" :checked="allChecked" :indeterminate.prop="!allChecked && !!selected.length"
                :disabled="saving" @change="togglePage($event.target.checked)" /> 全选本页
            </label>
            <v-btn size="small" variant="tonal" color="error" :disabled="saving || !selected.length" @click="requestDelete">
              删除所选{{ selected.length ? '（' + selected.length + '）' : '' }}
            </v-btn>
          </div>
          <div class="board">
          <nav aria-label="反馈列表">
            <div v-for="row in list" :key="row.id" class="ticket-row">
              <label class="ticket-check">
                <input type="checkbox" v-model="selected" :value="row.id"
                  :aria-label="'勾选工单 #' + String(row.id).slice(0, 8)" :disabled="saving" />
              </label>
              <button :aria-pressed="picked === row.id" :disabled="saving" @click="select(row.id)">
                <strong>{{ row.label || row.feedback }}</strong>
                <span>{{ origins[row.source] || '反馈' }} · #{{ String(row.id).slice(0, 8) }}</span>
              </button>
            </div>
            <v-pagination v-if="total > size" v-model="page" :length="Math.ceil(total / size)"
              :total-visible="3" density="compact" :disabled="saving" @update:model-value="loadQueue()" />
          </nav>
          <v-progress-linear v-if="loadingDetail" indeterminate aria-label="正在加载工单详情" />
          <v-alert v-else-if="detailError" type="error" variant="tonal">
            {{ detailError }} <v-btn variant="text" @click="select(picked)">重试</v-btn>
          </v-alert>
          <section v-else-if="ticket" class="detail">
            <h3>{{ ticket.label || '工单详情' }}</h3>
            <dl>
              <dt>反馈来源</dt><dd>{{ origins[ticket.source] || '反馈' }}</dd>
              <template v-if="ticket.snapshot">
                <dt>用户原话</dt><dd>{{ ticket.snapshot.question || '未记录' }}</dd>
                <dt>当时回答</dt><dd>{{ ticket.snapshot.answer || '没有关联到已发送的回答' }}</dd>
                <template v-if="ticket.snapshot.query !== ticket.snapshot.question">
                  <dt>检索词</dt><dd>{{ ticket.snapshot.query }}</dd>
                </template>
              </template>
              <dt>反馈原话</dt><dd>{{ ticket.feedback }}</dd>
              <template v-if="ticket.supplement"><dt>补充反馈</dt><dd>{{ ticket.supplement }}</dd></template>
            </dl>
            <h4>当时返回的原文</h4>
            <p v-if="ticket.snapshot" class="text-body-2 text-medium-emphasis">实际返回 {{ items.length }} 条 · 最多返回 {{ ticket.snapshot.limit }} 条</p>
            <p v-if="!ticket.snapshot" class="hint">没有匹配的检索证据，或原记录已过期。不能用现在的检索结果代替。</p>
            <p v-else-if="!items.length" class="hint">这次检索没有返回原文，不能从这张工单直接订正。</p>
            <button v-for="(source, i) in items" :key="source.chunk_id + ':' + i" class="source"
              :aria-pressed="chosen === i" :disabled="saving" @click="chosen = i">
              <strong>[{{ i + 1 }}] {{ source.kb_name }} / {{ source.doc_name }} / 第 {{ source.chunk_index + 1 }} 块</strong>
              <small v-if="ticket.source_index === i + 1">提单时指向的资料</small>
              <span>{{ source.content }}</span>
            </button>
            <div class="decide">
              <v-select v-model="decision" label="审核判断" :items="actions" variant="outlined" density="comfortable" hide-details :disabled="saving" />
              <v-btn v-if="decision === 'content_error' && chosen !== null && ticket.status !== 'closed'"
                color="primary" :disabled="saving" @click="editSource(items[chosen], ticket)">订正此块</v-btn>
            </div>
            <v-textarea v-if="ticket.status !== 'closed'" v-model="note" class="mt-3" label="审核备注（可选）"
              maxlength="4000" rows="2" variant="outlined" hide-details :disabled="saving" />
            <p v-else-if="note" class="mt-3">审核备注：{{ note }}</p>
            <div v-if="ticket.status !== 'closed'" class="decide">
              <v-btn v-if="ticket.status === 'weak'" variant="text" :disabled="saving" @click="finish('pending')">转为待处理</v-btn>
              <v-btn v-if="ticket.status !== 'retest' && ['retrieval', 'answer_style'].includes(decision)"
                variant="tonal" :disabled="saving" @click="finish('retest')">转为待复测</v-btn>
              <v-btn variant="tonal" :disabled="saving || !decision" @click="finish('closed')">结案</v-btn>
            </div>
            <p v-if="actionError" role="alert" class="mt-3 text-error">{{ actionError }}</p>
          </section>
          </div>
        </template>
        <p v-else class="empty">此队列暂无{{ demo ? '样例' : '' }}反馈。</p>
        <p v-if="message" role="status" class="note">{{ message }}</p>
      </v-card-text>
    </v-card>
    <v-dialog :model-value="!!pendingDelete.length" :persistent="saving" max-width="440" aria-label="确认删除反馈"
      @update:model-value="open => !open && cancelDelete()">
      <v-card>
        <v-card-title>删除 {{ pendingDelete.length }} 条反馈？</v-card-title>
        <v-card-text>
          此操作不可撤销。只删除选中的工单，不会删除知识库资料或索引。
          <p v-if="deleteError" role="alert" class="mt-3 text-error">{{ deleteError }}</p>
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" :disabled="saving" @click="cancelDelete">取消</v-btn>
          <v-btn color="error" variant="tonal" :loading="saving" :disabled="saving" @click="removeFeedback">确认删除</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </v-dialog>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { client, decisions, demo, editSource, lastCorrection, origins, states } from './review.js';

defineEmits(['close']);
const size = 20;
const filter = ref('pending'), page = ref(1), list = ref([]), counts = ref({}), total = ref(0);
const picked = ref(null), ticket = ref(null), chosen = ref(null), decision = ref(''), note = ref('');
const loading = ref(true), loadingDetail = ref(false), saving = ref(false);
const loadError = ref(''), detailError = ref(''), actionError = ref(''), message = ref('');
const actions = Object.entries(decisions).map(([value, title]) => ({ value, title }));
const items = computed(() => ticket.value?.snapshot?.sources || []);
const selected = ref([]), pendingDelete = ref([]), deleteError = ref('');
const allChecked = computed(() => !!list.value.length && selected.value.length === list.value.length);
let queueSeq = 0, detailSeq = 0;

async function select(id) {
  const seq = ++detailSeq;
  picked.value = id;
  ticket.value = null;
  chosen.value = null;
  detailError.value = actionError.value = '';
  loadingDetail.value = true;
  try {
    const data = await client.ticket(id);
    if (seq !== detailSeq) return;
    ticket.value = data;
    const n = items.value.length;
    chosen.value = n ? (data.source_index > 0 && data.source_index <= n ? data.source_index - 1 : 0) : null;
    decision.value = data.decision || (demo ? (n ? 'content_error' : 'answer_style') : '');
    note.value = data.note || '';
  } catch (err) {
    if (seq === detailSeq) detailError.value = err.message || '无法加载工单。';
  } finally {
    if (seq === detailSeq) loadingDetail.value = false;
  }
}

async function loadQueue(prefer = null) {
  const seq = ++queueSeq;
  ++detailSeq;
  loading.value = true;
  loadError.value = '';
  selected.value = [];
  picked.value = null;
  ticket.value = null;
  try {
    const data = await client.listing(filter.value, page.value, size);
    if (seq !== queueSeq) return;
    const lastPage = Math.max(1, Math.ceil(data.total / size));
    if (page.value > lastPage) {
      page.value = lastPage;
      await loadQueue(prefer);
      return;
    }
    list.value = data.items;
    counts.value = data.counts;
    total.value = data.total;
    const first = list.value.find(row => row.id === prefer) || list.value[0];
    if (first) void select(first.id);
  } catch (err) {
    if (seq === queueSeq) loadError.value = err.message || '无法加载反馈。';
  } finally {
    if (seq === queueSeq) loading.value = false;
  }
}

async function choose(state, prefer = null) {
  filter.value = state;
  page.value = 1;
  await loadQueue(prefer);
}

async function finish(status) {
  const id = picked.value;
  if (!id || saving.value) return;
  saving.value = true;
  actionError.value = message.value = '';
  try {
    await client.update(id, { status, decision: decision.value, note: note.value });
    await choose(status, id);
    message.value = demo ? '已更新演示队列。' : '已保存审核结果，没有改动资料。';
  } catch (err) {
    actionError.value = err.message || '无法更新反馈。';
  } finally {
    saving.value = false;
  }
}

function togglePage(checked) {
  selected.value = checked ? list.value.map(row => row.id) : [];
}

function requestDelete() {
  if (saving.value || loading.value) return;
  pendingDelete.value = list.value.filter(row => selected.value.includes(row.id)).map(row => row.id);
  deleteError.value = '';
}

function cancelDelete() {
  if (!saving.value) pendingDelete.value = [];
}

async function removeFeedback() {
  if (saving.value || !pendingDelete.value.length) return;
  saving.value = true;
  deleteError.value = message.value = '';
  try {
    const result = await client.deleteTickets(pendingDelete.value);
    pendingDelete.value = [];
    await loadQueue(picked.value);
    message.value = '已删除 ' + result.deleted_count + ' 条' + (demo ? '样例反馈。' : '反馈。');
  } catch (err) {
    deleteError.value = err.message || '无法删除反馈，请稍后重试。';
  } finally {
    saving.value = false;
  }
}

watch(lastCorrection, change => {
  if (change?.ticketId && change.block.feedback_moved_to_retest) {
    void choose('retest', change.ticketId);
  }
});
onMounted(() => loadQueue());
onBeforeUnmount(() => { ++queueSeq; ++detailSeq; });
</script>
<style scoped>
.heading,.filters,.decide{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.heading{padding:16px 24px;justify-content:space-between;border-bottom:1px solid rgba(var(--v-theme-on-surface),.14)}
.heading h2{margin:0;font-size:22px}
.body{padding:20px 24px 24px}
.lede{margin:0 0 4px;max-width:64ch;line-height:1.6}
.filters{margin:12px 0 16px}
.selection-bar{display:flex;gap:8px 16px;align-items:center;flex-wrap:wrap;margin:0 0 12px}
.page-check,.ticket-check{display:flex;align-items:center;gap:8px}
.page-check{min-height:36px;font-size:14px}
.ticket-row{display:grid;grid-template-columns:auto minmax(0,1fr);align-items:stretch}
.ticket-check{min-width:36px;justify-content:center}
.page-check input,.ticket-check input{width:18px;height:18px;accent-color:rgb(var(--v-theme-primary))}
.board{display:grid;grid-template-columns:minmax(190px,1fr) minmax(0,2.4fr);gap:20px;align-items:start}
.board nav{display:grid;gap:6px;max-height:min(52vh,420px);overflow:auto;padding-right:4px}
.board nav button,.source{display:grid;width:100%;text-align:left;gap:4px;border:1px solid rgba(var(--v-theme-on-surface),.22);border-radius:8px;padding:10px 12px;background:transparent;overflow-wrap:anywhere;cursor:pointer}
.board nav button:hover{border-color:rgba(var(--v-theme-primary),.55)}
.board nav button[aria-pressed=true],.source[aria-pressed=true]{border-color:rgb(var(--v-theme-primary));background:rgba(var(--v-theme-primary),.09)}
button[aria-pressed=true]{border-color:rgb(var(--v-theme-primary))}
.detail h3{margin:0 0 8px;font-size:18px}
.detail h4{margin:18px 0 8px;font-size:15px}
dl{margin:0}
dl dt{font-size:13px;opacity:.78;margin-top:10px}
dl dd{margin:2px 0 0;line-height:1.6;overflow-wrap:anywhere}
nav span{font-size:12px;opacity:.78}
.source{margin-top:8px}
.source span{font-size:14px;line-height:1.6}
.hint{margin:0 0 8px;padding:10px 12px;border-radius:8px;background:rgba(var(--v-theme-warning),.14);line-height:1.6}
.decide{margin-top:18px}
.decide .v-select{flex:0 1 240px;min-width:180px}
.note{margin:10px 0 0;color:rgb(var(--v-theme-primary))}
.empty{padding:32px 0}
@media(max-width:640px){.heading{padding:12px 16px}.body{padding:14px 16px 18px}.board{grid-template-columns:minmax(0,1fr);gap:14px}.board nav{max-height:none}.detail h3{font-size:17px}.decide .v-select{flex:1 1 100%}}

.source span,dl dd{white-space:pre-wrap}
.board nav strong{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
@media(max-width:640px){.board nav{max-height:30vh}.decide{margin-top:10px}}
</style>
