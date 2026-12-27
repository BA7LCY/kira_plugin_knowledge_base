<template>
  <v-dialog :model-value="modelValue" @update:model-value="on => !on && close()" max-width="980" scrollable>
    <v-card v-if="modelValue" class="backup-card">
      <v-card-title class="d-flex align-center pa-5">
        <v-icon start>mdi-backup-restore</v-icon>
        <span>备份与恢复</span>
        <v-spacer />
        <v-btn icon="mdi-close" variant="text" :disabled="!!busy" @click="close" />
      </v-card-title>
      <v-divider />
      <v-card-text class="pa-5">
        <v-alert v-if="maintenance" type="warning" variant="tonal" class="mb-4">
          知识库当前处于维护状态：{{ maintenanceMessage || '恢复未完成。' }} 创建、上传和恢复备份暂不可用；请重启插件后重试。已有备份仍可下载。
        </v-alert>
        <v-alert type="info" variant="tonal" density="compact" class="mb-4">
          备份包含知识库文档正文、分块、索引、图片和反馈；不包含上传临时文件、插件配置和模型密钥。备份文件未加密，请妥善保管。恢复前会自动创建一份全量安全备份。
        </v-alert>
        <v-alert v-if="error" type="error" variant="tonal" class="mb-3">{{ error }}</v-alert>
        <v-alert v-if="message" type="success" variant="tonal" class="mb-3">{{ message }}</v-alert>
        <v-alert v-for="(warning, index) in noticeWarnings" :key="'notice-' + index" type="warning" variant="tonal" density="compact" class="mb-2">{{ warning }}</v-alert>
        <p v-if="busy" role="status" class="text-body-2 my-2">{{ busyText }}</p>

        <div class="section">
          <h3 class="text-subtitle-1 mb-2">创建备份</h3>
          <div class="form-row">
            <v-select v-model="scope" :items="scopeOptions" item-title="title" item-value="value" label="备份范围" variant="outlined" density="comfortable" hide-details :disabled="!!busy || maintenance" />
            <v-select v-if="scope === 'library'" v-model="scopeKb" :items="libraryOptions" item-title="title" item-value="value" label="要备份的知识库" variant="outlined" density="comfortable" hide-details :disabled="!!busy || maintenance" />
            <v-btn color="primary" variant="tonal" :disabled="!!busy || maintenance || (scope === 'library' && !scopeKb)" :loading="busy === 'create'" @click="createBackup">创建备份</v-btn>
          </div>
          <p class="text-caption text-medium-emphasis mt-2">全量备份包含全部知识库和反馈；单库备份只包含所选知识库，不含反馈。有上传或索引任务时，需要先等待其完成。创建前会检查可用磁盘空间。</p>
        </div>

        <div class="section">
          <h3 class="text-subtitle-1 mb-2">上传备份文件</h3>
          <div class="form-row">
            <input ref="fileInput" class="file-input" type="file" accept=".zip,application/zip" :disabled="!!busy || maintenance" @change="onFileChange" />
            <v-btn variant="tonal" :disabled="!!busy || maintenance || !uploadFile" :loading="busy === 'upload'" @click="uploadBackup">{{ uploadActionLabel }}</v-btn>
            <v-btn v-if="canPauseUpload" variant="text" @click="pauseUpload">暂停上传</v-btn>
            <v-btn v-if="canCancelUpload" variant="text" color="error" @click="cancelUpload">取消上传</v-btn>
          </div>
          <div v-if="uploadState" class="progress-block">
            <v-progress-linear :model-value="uploadPercent" color="primary" height="8" rounded />
            <p class="text-caption mt-1" role="status">{{ uploadStatusText }}</p>
          </div>
          <p class="text-caption text-medium-emphasis mt-2">只接受本插件生成的 ZIP 备份，不设固定大小上限，仅受可用磁盘空间限制。上传按 {{ formatBytes(uploadChunkBytes) }} 分块进行，可暂停、继续或取消；刷新页面后重新选择同一文件会从下一缺失分块续传。格式版本、清单、校验和异常会被拒绝，不会写入知识库数据。</p>
        </div>

        <div class="section">
          <div class="d-flex align-center mb-2">
            <h3 class="text-subtitle-1">已有备份</h3>
            <v-spacer />
            <v-btn size="small" variant="text" :disabled="!!busy || loading" @click="load">刷新</v-btn>
          </div>
          <p v-if="backupsDir" class="text-caption text-medium-emphasis mb-2">服务端备份目录：<code class="backup-path">{{ backupsDir }}</code> <v-btn size="x-small" variant="text" @click="copyText(backupsDir, '已复制备份目录。')">复制</v-btn></p>
          <div v-if="downloadState" class="progress-block download-progress">
            <v-progress-linear :model-value="downloadPercent" color="primary" height="8" rounded />
            <p class="text-caption mt-1" role="status">{{ downloadStatusText }}</p>
            <div class="form-row">
              <v-btn v-if="downloadState.status === 'downloading'" size="small" variant="text" @click="pauseDownload">暂停下载</v-btn>
              <v-btn v-if="downloadState.status === 'paused' || downloadState.status === 'error'" size="small" variant="tonal" @click="resumeDownload">继续下载</v-btn>
              <v-btn size="small" variant="text" color="error" @click="cancelDownload">取消下载</v-btn>
            </div>
          </div>
          <v-alert v-if="loadError" type="error" variant="tonal" density="compact" class="mb-2">{{ loadError }}</v-alert>
          <p v-if="loading" class="text-body-2">正在读取备份列表…</p>
          <p v-else-if="!items.length" class="text-body-2 text-medium-emphasis">还没有备份。先创建一个，或上传已有的 ZIP 文件。</p>
          <div v-for="item in items" :key="item.name" class="backup-row">
            <div class="backup-info">
              <div class="backup-title">
                <strong>{{ item.name }}</strong>
                <v-chip v-if="item.scope === 'full'" size="x-small" variant="tonal" color="primary">全量</v-chip>
                <v-chip v-else-if="item.scope === 'library'" size="x-small" variant="tonal">单库</v-chip>
                <v-chip v-if="item.automatic" size="x-small" variant="tonal" color="warning">恢复前自动备份</v-chip>
                <v-chip v-if="!item.valid" size="x-small" variant="tonal" color="error">清单不可读</v-chip>
              </div>
              <div class="text-caption text-medium-emphasis">{{ when(item.created_at || item.modified_at) }} · {{ formatBytes(item.size) }} · {{ (item.libraries || []).length }} 个知识库<span v-if="item.scope === 'full' && item.feedback"> · 含反馈</span></div>
              <div v-if="item.valid && item.libraries && item.libraries.length" class="text-caption text-medium-emphasis">知识库：{{ libraryNames(item) }}</div>
              <div v-if="item.path" class="text-caption text-medium-emphasis backup-path-line">服务端路径：<code class="backup-path">{{ item.path }}</code> <v-btn size="x-small" variant="text" @click="copyText(item.path, '已复制备份路径。')">复制</v-btn></div>
              <div v-if="!item.valid && item.error" class="text-caption text-error">{{ item.error }}</div>
            </div>
            <div class="backup-actions">
              <v-btn variant="text" size="small" :disabled="!!busy || !item.valid" @click="download(item)">下载</v-btn>
              <v-btn variant="text" size="small" :disabled="!!busy || !item.valid" @click="openLinks(item)">链接</v-btn>
              <v-btn variant="tonal" color="primary" size="small" :disabled="!!busy || maintenance || !item.valid" @click="openRestore(item)">恢复</v-btn>
              <v-btn variant="text" color="error" size="small" :disabled="!!busy" @click="deleteTarget = item">删除</v-btn>
            </div>
          </div>
        </div>
      </v-card-text>
      <v-divider />
      <v-card-actions class="pa-4">
        <v-spacer />
        <v-btn variant="text" :disabled="!!busy" @click="close">关闭</v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>

  <v-dialog :model-value="!!selected" @update:model-value="on => !on && closeRestore()" max-width="760" scrollable>
    <v-card v-if="selected" class="pa-5">
      <h3 class="text-h6">恢复备份</h3>
      <p class="text-caption text-medium-emphasis">{{ selected.name }} · {{ when(selected.created_at || selected.modified_at) }} · {{ formatBytes(selected.size) }}</p>
      <v-alert v-if="maintenance" type="warning" variant="tonal" density="compact" class="mt-3">知识库当前处于维护状态：{{ maintenanceMessage || '恢复未完成。' }} 请关闭此窗口并重启插件后重试。</v-alert>
      <v-alert type="warning" variant="tonal" density="compact" class="my-3">
        恢复会短暂停止知识库写入和检索，并在替换前自动创建一份全量安全备份。若替换或服务重载失败会自动回滚。
      </v-alert>
      <v-radio-group v-model="plan.mode" :disabled="!!busy || maintenance || !!restoreResult || selected.scope !== 'full'" label="恢复方式" hide-details>
        <v-radio v-if="selected.scope === 'full'" label="整库覆盖恢复（替换全部知识库与反馈）" value="full" />
        <v-radio label="只恢复一个知识库（保留其他知识库）" value="library" />
      </v-radio-group>
      <template v-if="plan.mode === 'library'">
        <v-select v-model="plan.kb_id" :items="sourceLibraryOptions" item-title="title" item-value="value" label="选择备份中的知识库" variant="outlined" density="comfortable" class="mt-2" :disabled="!!busy || maintenance || !!restoreResult" />
        <v-radio-group v-model="plan.conflict" :disabled="!!busy || maintenance || !!restoreResult" label="如果当前已有同一个知识库" hide-details class="mt-2">
          <v-radio label="导入为新库（生成新 ID，必要时改名）" value="new" />
          <v-radio :disabled="!conflictKb" :label="conflictKb ? '覆盖现有库「' + conflictKb.kb_name + '」' : '覆盖现有库（当前没有同 ID 知识库）'" value="overwrite" />
        </v-radio-group>
      </template>
      <v-alert v-if="planError" type="error" variant="tonal" class="mt-3">{{ planError }}</v-alert>
      <v-alert v-if="report" :type="report.valid ? 'success' : 'error'" variant="tonal" class="mt-3">
        <template v-if="report.valid">预检通过。<span v-if="report.plan">恢复目标：{{ report.plan.mode === 'full' ? '整库覆盖' : '知识库「' + report.plan.target_kb_name + '」' }}</span></template>
        <template v-else>预检未通过，未修改任何数据。</template>
      </v-alert>
      <v-alert v-for="(warning, index) in (report?.warnings || [])" :key="'restore-warning-' + index" type="warning" variant="tonal" density="compact" class="mt-2">{{ warning }}</v-alert>
      <v-alert v-for="(item, index) in (report?.errors || [])" :key="'restore-error-' + index" type="error" variant="tonal" density="compact" class="mt-2">{{ item }}</v-alert>
      <template v-if="restoreResult">
        <v-alert type="success" variant="tonal" class="mt-3">恢复完成。<span v-if="restoreResult.safety_backup">恢复前安全备份：{{ restoreResult.safety_backup }}</span></v-alert>
        <v-alert v-for="(warning, index) in (restoreResult.warnings || [])" :key="'result-warning-' + index" type="warning" variant="tonal" density="compact" class="mt-2">{{ warning }}</v-alert>
      </template>
      <p v-if="busy" role="status" class="text-body-2 mt-3">{{ busyText }}</p>
      <div class="actions mt-4">
        <v-btn variant="text" :disabled="!!busy" @click="closeRestore">关闭</v-btn>
        <v-btn variant="tonal" :disabled="!!busy || maintenance || !planValid || !!restoreResult" :loading="busy === 'preflight'" @click="runPreflight">预检</v-btn>
        <v-btn color="warning" variant="tonal" :disabled="!!busy || maintenance || !report || !report.valid || !!restoreResult" :loading="busy === 'restore'" @click="runRestore">确认恢复</v-btn>
      </div>
    </v-card>
  </v-dialog>

  <v-dialog :model-value="!!deleteTarget" @update:model-value="on => !on && !busy && (deleteTarget = null)" max-width="460">
    <v-card v-if="deleteTarget" class="pa-5">
      <h3 class="text-h6">删除这份备份？</h3>
      <p class="my-3 backup-name">{{ deleteTarget.name }}</p>
      <p class="text-body-2">只删除 backups 目录中的 ZIP 文件，不能撤销；不会影响当前知识库数据。</p>
      <div class="actions mt-4">
        <v-btn variant="text" :disabled="!!busy" @click="deleteTarget = null">取消</v-btn>
        <v-btn color="error" variant="tonal" :disabled="!!busy" :loading="busy === 'delete'" @click="removeBackup">确认删除</v-btn>
      </div>
    </v-card>
  </v-dialog>

  <v-dialog :model-value="!!linkTarget" @update:model-value="on => !on && (linkTarget = null)" max-width="760" scrollable>
    <v-card v-if="linkTarget" class="pa-5">
      <h3 class="text-h6">下载链接与多线程工具</h3>
      <p class="text-caption text-medium-emphasis">{{ linkTarget.name }} · {{ formatBytes(linkTarget.size) }}</p>
      <p v-if="linkLoading" class="text-body-2 mt-3">正在生成签名下载链接…</p>
      <v-alert v-if="linkError" type="error" variant="tonal" density="compact" class="mt-3">{{ linkError }}</v-alert>
      <v-alert v-if="copyNotice" type="success" variant="tonal" density="compact" class="mt-3">{{ copyNotice }}</v-alert>
      <template v-if="linkInfo">
        <div class="link-block">
          <div class="d-flex align-center">
            <strong>签名直链</strong>
            <v-spacer />
            <v-select v-model="linkTtlSeconds" :items="linkTtlOptions" item-title="title" item-value="value" label="有效期" variant="outlined" density="compact" hide-details style="max-width: 150px" :disabled="linkLoading" @update:model-value="changeLinkTtl" />
            <v-btn size="small" variant="text" :disabled="linkLoading" @click="openLinks(linkTarget)">重新生成</v-btn>
          </div>
          <code class="link-text">{{ signedLinkUrl }}</code>
          <div><v-btn size="small" variant="tonal" @click="copyText(signedLinkUrl, '已复制签名直链。')">复制签名直链</v-btn></div>
          <p class="text-caption text-medium-emphasis mt-1">无需登录 Cookie，当前链接 {{ linkInfo.ttl_seconds }} 秒内有效，到 {{ when(linkInfo.expires_at) }} 失效；仅对当前备份文件有效，过期后重新生成即可。大文件在慢网络上建议选择 1 小时或 24 小时。</p>
        </div>
        <div class="link-block">
          <strong>需登录直链</strong>
          <code class="link-text">{{ directLinkUrl }}</code>
          <div><v-btn size="small" variant="tonal" @click="copyText(directLinkUrl, '已复制直链。')">复制直链</v-btn></div>
          <p class="text-caption text-medium-emphasis mt-1">需要浏览器登录 Cookie，或请求头 Authorization: Bearer …。支持 HEAD、Range 和断点续传。</p>
        </div>
        <div class="link-block">
          <strong>Authorization 请求头</strong>
          <div><v-btn size="small" variant="tonal" @click="copyAuthHeader">复制请求头</v-btn></div>
          <p class="text-caption text-medium-emphasis mt-1">从当前登录状态生成，内容不会显示在页面上。使用需登录直链的多线程工具需要同时携带此请求头。</p>
        </div>
        <v-alert type="info" variant="tonal" density="compact" class="mt-3">支持 HTTP Range / HEAD / ETag，可用于 IDM、aria2、curl 等多线程工具；建议使用签名直链，无需手动配置请求头。</v-alert>
      </template>
      <div class="actions mt-4">
        <v-btn variant="text" @click="linkTarget = null">关闭</v-btn>
      </div>
    </v-card>
  </v-dialog>
</template>

<script setup>
import { computed, ref, watch } from 'vue';
import { raw, backupApi, pluginBase, pluginUrl } from '../api.js';

const props = defineProps({ modelValue: Boolean });
const emit = defineEmits(['update:modelValue', 'updated']);

const items = ref([]);
const libraries = ref([]);
const loading = ref(false);
const busy = ref('');
const error = ref('');
const message = ref('');
const noticeWarnings = ref([]);
const loadError = ref('');
const maintenance = ref(false);
const maintenanceMessage = ref('');
const maxUploadBytes = ref(0);
const backupsDir = ref('');
const uploadChunkBytes = ref(4 * 1024 * 1024);
const uploadTtlSeconds = ref(0);
const scope = ref('full');
const scopeKb = ref(null);
const uploadFile = ref(null);
const fileInput = ref(null);
const uploadState = ref(null);
const uploadAbort = ref(null);
const selected = ref(null);
const plan = ref({ mode: 'full', kb_id: null, conflict: 'new' });
const report = ref(null);
const planError = ref('');
const restoreResult = ref(null);
const deleteTarget = ref(null);
const downloadState = ref(null);
const downloadAbort = ref(null);
const linkTarget = ref(null);
const linkInfo = ref(null);
const linkLoading = ref(false);
const linkError = ref('');
const copyNotice = ref('');
const linkTtlSeconds = ref(600);
const linkTtlOptions = [
  { title: '10 分钟', value: 600 },
  { title: '1 小时', value: 3600 },
  { title: '24 小时', value: 86400 },
];

const scopeOptions = [
  { title: '全量备份（全部知识库 + 反馈）', value: 'full' },
  { title: '单库备份（只备份一个知识库）', value: 'library' },
];
const libraryOptions = computed(() => libraries.value.map(kb => ({ title: kb.kb_name, value: kb.kb_id })));
const sourceLibraryOptions = computed(() => (selected.value?.libraries || []).map(entry => ({
  title: (entry.kb_name || entry.kb_id) + ' · ' + String(entry.kb_id || '').slice(0, 8),
  value: entry.kb_id,
})));
const conflictKb = computed(() => {
  if (!plan.value.kb_id) return null;
  return libraries.value.find(kb => kb.kb_id === plan.value.kb_id) || null;
});
const planPayload = () => {
  if (plan.value.mode === 'full') return { mode: 'full' };
  return { mode: 'library', kb_id: plan.value.kb_id, conflict: plan.value.conflict };
};
const planValid = computed(() => {
  if (!selected.value) return false;
  if (selected.value.scope === 'library' && plan.value.mode !== 'library') return false;
  if (plan.value.mode === 'full') return selected.value.scope === 'full';
  if (plan.value.mode !== 'library' || !plan.value.kb_id) return false;
  if (!['new', 'overwrite'].includes(plan.value.conflict)) return false;
  if (plan.value.conflict === 'overwrite' && !conflictKb.value) return false;
  return true;
});
const busyText = computed(() => ({
  create: '正在创建备份，请稍候…',
  upload: uploadState.value?.status === 'validating' ? '正在快速校验备份文件，不会修改知识库数据…' : '正在上传备份文件…',
  download: '正在准备下载…',
  preflight: '正在预检备份，不会修改数据…',
  restore: '正在恢复备份，请勿关闭页面…',
  delete: '正在删除备份…',
}[busy.value] || '正在处理…'));

const uploadPercent = computed(() => {
  const state = uploadState.value;
  if (!state || !state.size) return 0;
  return Math.max(0, Math.min(100, Math.round((state.receivedBytes / state.size) * 100)));
});
const uploadStatusText = computed(() => {
  const state = uploadState.value;
  if (!state) return '';
  const progress = formatBytes(state.receivedBytes) + ' / ' + formatBytes(state.size) + '，已完成 ' + state.receivedChunks + '/' + state.totalChunks + ' 个分块';
  if (state.status === 'validating') return '分块上传完成，正在快速校验备份清单与数据库…';
  if (state.status === 'paused') return '上传已暂停：' + progress + '。点击「继续上传」从下一缺失分块继续。';
  if (state.status === 'error') return '上传失败：' + (state.error || '请重试。') + '。当前进度：' + progress + '。';
  return '正在上传：' + progress + '。';
});
const uploadActionLabel = computed(() => {
  if (uploadState.value?.status === 'paused') return '继续上传';
  if (uploadState.value?.status === 'error') return '重试上传';
  return '上传并预检';
});
const canPauseUpload = computed(() => busy.value === 'upload' && uploadState.value?.status === 'uploading');
const canCancelUpload = computed(() => !!uploadState.value && ['paused', 'error'].includes(uploadState.value.status));

const downloadPercent = computed(() => {
  const state = downloadState.value;
  if (!state || !state.size) return 0;
  return Math.max(0, Math.min(100, Math.round((state.offset / state.size) * 100)));
});
const downloadStatusText = computed(() => {
  const state = downloadState.value;
  if (!state) return '';
  const progress = formatBytes(state.offset) + ' / ' + formatBytes(state.size);
  if (state.status === 'paused') return '下载已暂停：' + state.name + '，已下载 ' + progress + '。点击「继续下载」从断点继续。';
  if (state.status === 'error') return '下载失败：' + (state.error || '请重试。') + '。已保存进度：' + progress + '。';
  return '正在分块下载：' + state.name + '，' + progress + '。';
});
const origin = () => (typeof globalThis.location !== 'undefined' && globalThis.location?.origin) ? globalThis.location.origin : '';
const signedLinkUrl = computed(() => linkInfo.value?.path ? origin() + pluginUrl(linkInfo.value.path) : '');
const directLinkUrl = computed(() => linkTarget.value ? origin() + pluginUrl('/backups/' + encodeURIComponent(linkTarget.value.name) + '/download') : '');

const when = value => {
  if (typeof value === 'number') return new Date(value * 1000).toLocaleString();
  if (typeof value === 'string' && value) {
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
  }
  return '—';
};
const formatBytes = value => {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return '—';
  if (value < 1024) return value + ' B';
  const units = ['KB', 'MB', 'GB', 'TB'];
  let size = value / 1024;
  let index = 0;
  while (size >= 1024 && index < units.length - 1) {
    size /= 1024;
    index += 1;
  }
  return size.toFixed(size >= 10 ? 1 : 2) + ' ' + units[index];
};
const libraryNames = item => (item.libraries || []).map(entry => entry.kb_name || entry.kb_id).join('、') || '—';

async function load() {
  loading.value = true;
  try {
    const data = await backupApi.list();
    items.value = (Array.isArray(data.items) ? data.items : []).map(item => ({
      ...item,
      libraries: Array.isArray(item.libraries) ? item.libraries : [],
    }));
    maintenance.value = !!data.maintenance;
    maintenanceMessage.value = data.maintenance_message || '';
    maxUploadBytes.value = Number(data.max_upload_bytes) || 0;
    backupsDir.value = typeof data.backups_dir === 'string' ? data.backups_dir : '';
    uploadChunkBytes.value = Number(data.upload_chunk_bytes) || 4 * 1024 * 1024;
    uploadTtlSeconds.value = Number(data.upload_ttl_seconds) || 0;
    loadError.value = '';
  } catch (e) {
    loadError.value = e.message || '加载备份列表失败。';
  } finally {
    loading.value = false;
  }
}

async function loadLibraries() {
  try {
    const data = await raw('/knowledge-bases?page=1&page_size=1000');
    libraries.value = Array.isArray(data.items) ? data.items : [];
  } catch {
    libraries.value = [];
  }
}

function close() {
  if (busy.value) return;
  emit('update:modelValue', false);
}

function onFileChange(event) {
  uploadFile.value = event?.target?.files?.[0] || null;
  uploadState.value = null;
  uploadAbort.value = null;
  error.value = '';
  message.value = '';
  noticeWarnings.value = [];
}

async function createBackup() {
  if (busy.value) return;
  if (scope.value === 'library' && !scopeKb.value) {
    error.value = '请选择要备份的知识库。';
    return;
  }
  busy.value = 'create';
  error.value = '';
  message.value = '';
  noticeWarnings.value = [];
  try {
    const data = await backupApi.create({
      scope: scope.value,
      kb_id: scope.value === 'library' ? scopeKb.value : null,
    });
    message.value = '已创建备份：' + (data?.name || '') + (data?.path ? '（服务端路径：' + data.path + '）' : '');
    await load();
  } catch (e) {
    error.value = e.message || '创建备份失败。';
  } finally {
    busy.value = '';
  }
}

async function fileFingerprint(file) {
  const meta = new TextEncoder().encode([file.name || '', file.size || 0, file.lastModified || 0].join('|'));
  let first = new Uint8Array(0);
  let last = new Uint8Array(0);
  const sample = 1024 * 1024;
  try {
    first = new Uint8Array(await file.slice(0, Math.min(file.size, sample)).arrayBuffer());
    if (file.size > sample) last = new Uint8Array(await file.slice(Math.max(0, file.size - sample)).arrayBuffer());
  } catch {
    first = new Uint8Array(0);
    last = new Uint8Array(0);
  }
  const data = new Uint8Array(meta.length + 1 + first.length + 1 + last.length);
  data.set(meta, 0);
  data[meta.length] = 124;
  data.set(first, meta.length + 1);
  data[meta.length + 1 + first.length] = 124;
  data.set(last, meta.length + 2 + first.length);
  if (globalThis.crypto?.subtle) {
    try {
      const hash = await globalThis.crypto.subtle.digest('SHA-256', data);
      return Array.from(new Uint8Array(hash)).map(value => value.toString(16).padStart(2, '0')).join('');
    } catch {
      // Fall through to a deterministic non-cryptographic fingerprint.
    }
  }
  let hash = 2166136261;
  for (let index = 0; index < data.length; index += 1) {
    hash ^= data[index];
    hash = Math.imul(hash, 16777619);
  }
  return 'fnv-' + (hash >>> 0).toString(16);
}

function progressFromSession(session, base = {}) {
  return {
    id: session.id || base.id || '',
    name: session.name || base.name || '',
    size: Number(session.size ?? base.size ?? 0),
    fingerprint: session.fingerprint || base.fingerprint || '',
    chunkSize: Number(session.chunk_size || base.chunkSize || uploadChunkBytes.value),
    totalChunks: Number(session.total_chunks ?? base.totalChunks ?? 0),
    receivedChunks: Number(session.received_chunks ?? base.receivedChunks ?? 0),
    receivedBytes: Number(session.received_bytes ?? base.receivedBytes ?? 0),
    nextChunk: Number(session.next_chunk ?? base.nextChunk ?? 0),
    status: 'uploading',
    error: '',
    pauseRequested: false,
    cancelRequested: false,
    reused: !!session.reused,
  };
}

async function runUploadChunks(state) {
  while (state.nextChunk < state.totalChunks) {
    if (state.cancelRequested) return 'cancelled';
    if (state.pauseRequested) {
      state.status = 'paused';
      state.pauseRequested = false;
      return 'paused';
    }
    const index = state.nextChunk;
    const start = index * state.chunkSize;
    const chunk = uploadFile.value.slice(start, start + state.chunkSize);
    const controller = new AbortController();
    uploadAbort.value = controller;
    try {
      const session = await backupApi.uploadChunk(state.id, index, chunk, controller.signal);
      Object.assign(state, progressFromSession(session, state));
      state.status = 'uploading';
      state.error = '';
    } catch (e) {
      if (state.pauseRequested || state.cancelRequested || e?.name === 'AbortError') {
        state.pauseRequested = false;
        state.status = state.cancelRequested ? 'error' : 'paused';
        return state.cancelRequested ? 'cancelled' : 'paused';
      }
      throw e;
    } finally {
      uploadAbort.value = null;
    }
  }
  return 'uploaded';
}

async function uploadBackup() {
  if (busy.value || !uploadFile.value) return;
  const file = uploadFile.value;
  const sameFile = uploadState.value && uploadState.value.name === file.name && uploadState.value.size === file.size;
  let state = sameFile ? uploadState.value : null;
  busy.value = 'upload';
  error.value = '';
  message.value = '';
  noticeWarnings.value = [];
  try {
    if (!state) {
      const fingerprint = await fileFingerprint(file);
      const session = await backupApi.startUpload({ name: file.name || 'backup.zip', size: file.size, fingerprint });
      state = progressFromSession(session, { name: file.name, size: file.size, fingerprint });
      uploadState.value = state;
      if (session.reused && Number(session.received_chunks) > 0) {
        message.value = '发现未完成的上传，已从第 ' + (Number(session.next_chunk) + 1) + ' 块继续（共 ' + session.total_chunks + ' 块）。';
      }
    } else {
      state.status = 'uploading';
      state.error = '';
      state.pauseRequested = false;
      state.cancelRequested = false;
      const session = await backupApi.startUpload({ name: state.name, size: state.size, fingerprint: state.fingerprint });
      Object.assign(state, progressFromSession(session, state));
      state.status = 'uploading';
      if (session.reused && Number(session.received_chunks) > 0 && Number(session.next_chunk) > 0) {
        message.value = '继续上传：已跳过前 ' + session.next_chunk + ' 块，当前已完成 ' + session.received_chunks + '/' + session.total_chunks + ' 块。';
      }
    }
    const outcome = await runUploadChunks(state);
    if (outcome !== 'uploaded') {
      if (outcome === 'cancelled') {
        try { await backupApi.abortUpload(state.id); } catch {}
        uploadState.value = null;
        uploadFile.value = null;
        if (fileInput.value) fileInput.value.value = '';
      }
      return;
    }
    state.status = 'validating';
    const result = await backupApi.completeUpload(state.id);
    const name = result?.backup?.name || file.name || 'backup.zip';
    const path = result?.backup?.path || '';
    message.value = '已上传并保存备份：' + name + (path ? '（服务端路径：' + path + '）' : '');
    noticeWarnings.value = Array.isArray(result?.warnings) ? result.warnings : [];
    uploadState.value = null;
    uploadFile.value = null;
    uploadAbort.value = null;
    if (fileInput.value) fileInput.value.value = '';
    await load();
  } catch (e) {
    if (state && state.cancelRequested) {
      try { await backupApi.abortUpload(state.id); } catch {}
      uploadState.value = null;
      uploadFile.value = null;
      if (fileInput.value) fileInput.value.value = '';
      return;
    }
    if (e?.name === 'AbortError' && state) {
      state.status = 'paused';
      state.pauseRequested = false;
      return;
    }
    if (state) {
      state.status = 'error';
      state.error = e.message || '上传备份失败。';
    }
    error.value = e.message || '上传备份失败。';
  } finally {
    uploadAbort.value = null;
    if (busy.value === 'upload') busy.value = '';
  }
}

function pauseUpload() {
  const state = uploadState.value;
  if (!state || busy.value !== 'upload' || state.status !== 'uploading') return;
  state.pauseRequested = true;
  state.status = 'paused';
  uploadAbort.value?.abort();
}

async function cancelUpload() {
  const state = uploadState.value;
  if (!state) return;
  if (busy.value === 'upload') {
    state.cancelRequested = true;
    uploadAbort.value?.abort();
    return;
  }
  busy.value = 'upload';
  try {
    await backupApi.abortUpload(state.id);
  } catch (e) {
    if (e.status !== 404) error.value = e.message || '取消上传失败。';
  } finally {
    uploadState.value = null;
    uploadAbort.value = null;
    uploadFile.value = null;
    if (fileInput.value) fileInput.value.value = '';
    busy.value = '';
  }
}

const DOWNLOAD_DB = 'kira-backup-download';
const DOWNLOAD_STORE = 'files';
function downloadKey(item) {
  return [item.name, item.size, item.modified_at || item.created_at || ''].join('|');
}
function openDownloadDb() {
  return new Promise(resolve => {
    if (typeof globalThis.indexedDB === 'undefined') {
      resolve(null);
      return;
    }
    let request;
    try { request = globalThis.indexedDB.open(DOWNLOAD_DB, 1); } catch { resolve(null); return; }
    request.onupgradeneeded = () => {
      const db = request.result;
      if (!db.objectStoreNames.contains(DOWNLOAD_STORE)) db.createObjectStore(DOWNLOAD_STORE, { keyPath: 'key' });
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => resolve(null);
  });
}
async function idbGet(key) {
  const db = await openDownloadDb();
  if (!db) return null;
  return new Promise(resolve => {
    try {
      const transaction = db.transaction(DOWNLOAD_STORE, 'readonly');
      let result = null;
      transaction.objectStore(DOWNLOAD_STORE).get(key).onsuccess = event => { result = event.target.result || null; };
      transaction.oncomplete = () => { db.close(); resolve(result); };
      transaction.onerror = () => { db.close(); resolve(null); };
      transaction.onabort = () => { db.close(); resolve(null); };
    } catch {
      try { db.close(); } catch {}
      resolve(null);
    }
  });
}
async function idbPut(value) {
  const db = await openDownloadDb();
  if (!db) return false;
  return new Promise(resolve => {
    try {
      const transaction = db.transaction(DOWNLOAD_STORE, 'readwrite');
      transaction.objectStore(DOWNLOAD_STORE).put(value);
      transaction.oncomplete = () => { db.close(); resolve(true); };
      transaction.onerror = () => { db.close(); resolve(false); };
      transaction.onabort = () => { db.close(); resolve(false); };
    } catch {
      try { db.close(); } catch {}
      resolve(false);
    }
  });
}
async function idbDelete(key) {
  const db = await openDownloadDb();
  if (!db) return;
  await new Promise(resolve => {
    try {
      const transaction = db.transaction(DOWNLOAD_STORE, 'readwrite');
      transaction.objectStore(DOWNLOAD_STORE).delete(key);
      transaction.oncomplete = () => { db.close(); resolve(); };
      transaction.onerror = () => { db.close(); resolve(); };
      transaction.onabort = () => { db.close(); resolve(); };
    } catch {
      try { db.close(); } catch {}
      resolve();
    }
  });
}
function persistDownload(item, key, offset, handle, etag) {
  return idbPut({ key, name: item.name, size: item.size, modified_at: item.modified_at || '', offset, handle, etag: etag || '' });
}
async function writeChunk(handle, position, data) {
  const writable = await handle.createWritable({ keepExistingData: position > 0 });
  await writable.write({ type: 'write', position, data });
  await writable.close();
}

async function finishChunkedDownload(item, key) {
  await idbDelete(key);
  downloadState.value = null;
  downloadAbort.value = null;
  message.value = '下载完成：' + item.name;
}

async function chunkedDownload(item) {
  const key = downloadKey(item);
  const previous = downloadState.value && downloadState.value.name === item.name ? downloadState.value : null;
  let record = previous?.handle
    ? { handle: previous.handle, offset: previous.offset, size: item.size, etag: previous.etag || '' }
    : await idbGet(key);
  let handle = record?.handle || null;
  let offset = Number(record?.offset) || 0;
  let etag = record?.etag || '';
  if (!handle || Number(record?.size) !== Number(item.size)) {
    let picked;
    try {
      picked = await globalThis.showSaveFilePicker({ suggestedName: item.name });
    } catch (e) {
      if (e?.name === 'AbortError') return;
      throw e;
    }
    handle = picked;
    offset = 0;
    etag = '';
    await persistDownload(item, key, 0, handle, etag);
  } else {
    if (typeof handle.queryPermission === 'function') {
      let permission = await handle.queryPermission({ mode: 'readwrite' });
      if (permission === 'prompt' && typeof handle.requestPermission === 'function') {
        permission = await handle.requestPermission({ mode: 'readwrite' });
      }
      if (permission !== 'granted') {
        await idbDelete(key);
        throw Object.assign(new Error('没有写入所选位置的权限。'), { name: 'NotAllowedError' });
      }
    }
    if (offset > item.size) offset = 0;
  }
  const state = {
    name: item.name,
    size: item.size,
    offset,
    status: 'downloading',
    error: '',
    item,
    key,
    handle,
    etag,
  };
  downloadState.value = state;
  if (offset >= item.size) {
    await finishChunkedDownload(item, key);
    return;
  }
  const chunkSize = uploadChunkBytes.value || 4 * 1024 * 1024;
  while (offset < item.size) {
    if (state.status === 'paused') return;
    const end = Math.min(offset + chunkSize - 1, item.size - 1);
    const controller = new AbortController();
    downloadAbort.value = controller;
    let response;
    try {
      response = await backupApi.downloadRange(item.name, offset, end, { signal: controller.signal, ifRange: etag || undefined });
    } catch (e) {
      if (e?.name === 'AbortError' || state.status === 'paused') return;
      throw e;
    } finally {
      downloadAbort.value = null;
    }
    if (response.status === 416) {
      if (offset >= item.size) break;
      throw new Error('服务器拒绝了续传范围，请取消后重新下载。');
    }
    if (response.status === 200 && offset > 0) {
      try { await response.body?.cancel?.(); } catch {}
      offset = 0;
      state.offset = 0;
      etag = response.headers.get('etag') || '';
      state.etag = etag;
      await persistDownload(item, key, 0, handle, etag);
      continue;
    }
    if (response.status !== 206 && response.status !== 200) {
      throw new Error('下载备份失败（HTTP ' + response.status + '）。');
    }
    const newEtag = response.headers.get('etag') || etag;
    if (response.status === 206) {
      const match = /^bytes (\d+)-(\d+)\/(\d+|\*)$/.exec(response.headers.get('content-range') || '');
      if (match && Number(match[1]) !== offset) throw new Error('续传范围与本地进度不一致，请重新下载。');
      const buffer = await response.arrayBuffer();
      if (!buffer.byteLength) throw new Error('服务器返回了空数据。');
      await writeChunk(handle, offset, new Uint8Array(buffer));
      offset += buffer.byteLength;
      state.offset = offset;
      etag = newEtag;
      state.etag = etag;
      await persistDownload(item, key, offset, handle, etag);
      continue;
    }
    const reader = response.body?.getReader?.();
    if (!reader) {
      const buffer = await response.arrayBuffer();
      if (buffer.byteLength) {
        await writeChunk(handle, offset, new Uint8Array(buffer));
        offset += buffer.byteLength;
        state.offset = offset;
      }
    } else {
      const writable = await handle.createWritable({ keepExistingData: offset > 0 });
      let lastSaved = offset;
      try {
        while (true) {
          if (state.status === 'paused') {
            try { await reader.cancel(); } catch {}
            break;
          }
          const part = await reader.read();
          if (part.done) break;
          if (!part.value?.byteLength) continue;
          await writable.write({ type: 'write', position: offset, data: part.value });
          offset += part.value.byteLength;
          state.offset = offset;
          if (offset - lastSaved >= 1024 * 1024) {
            await persistDownload(item, key, offset, handle, newEtag);
            lastSaved = offset;
          }
        }
      } finally {
        await writable.close();
      }
      etag = newEtag;
      state.etag = etag;
      await persistDownload(item, key, offset, handle, etag);
      if (state.status === 'paused') return;
    }
  }
  if (offset >= item.size) await finishChunkedDownload(item, key);
}

function triggerAnchor(url, name) {
  const link = document.createElement('a');
  link.href = url;
  link.download = name;
  link.rel = 'noopener';
  document.body.appendChild(link);
  link.click();
  link.remove();
}

async function nativeDownload(item) {
  const ticket = await backupApi.createDownloadLink(item.name, 24 * 60 * 60);
  const url = origin() + pluginUrl(ticket.path);
  let cookieOk = false;
  try {
    const probe = await fetch(url, { method: 'GET', headers: { Range: 'bytes=0-0' }, credentials: 'same-origin' });
    cookieOk = probe.ok || probe.status === 416;
    try { await probe.body?.cancel?.(); } catch {}
  } catch {
    cookieOk = false;
  }
  if (cookieOk) {
    triggerAnchor(url, item.name);
    message.value = '已交给浏览器下载（支持断点续传）：' + item.name;
    return;
  }
  noticeWarnings.value = ['当前浏览器会话无法直接使用签名直链（可能未保存登录 Cookie），已回退为带登录信息的整文件下载；超大备份会占用较多内存。'];
  const blob = await backupApi.download(item.name);
  const objectUrl = URL.createObjectURL(blob);
  try {
    triggerAnchor(objectUrl, item.name);
  } finally {
    setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
  }
  message.value = '已下载备份：' + item.name;
}

async function startDownload(item) {
  if (busy.value) return;
  busy.value = 'download';
  error.value = '';
  message.value = '';
  try {
    if (typeof globalThis.showSaveFilePicker === 'function') {
      await chunkedDownload(item);
    } else {
      await nativeDownload(item);
    }
  } catch (e) {
    if (e?.name === 'NotAllowedError' || e?.name === 'SecurityError') {
      try {
        await nativeDownload(item);
        return;
      } catch (fallbackError) {
        error.value = fallbackError.message || '下载备份失败。';
        return;
      }
    }
    if (e?.name === 'AbortError') return;
    if (downloadState.value) {
      downloadState.value.status = 'error';
      downloadState.value.error = e.message || '下载备份失败。';
    }
    error.value = e.message || '下载备份失败。';
  } finally {
    if (busy.value === 'download') busy.value = '';
  }
}

async function download(item) {
  if (busy.value) return;
  if (downloadState.value) {
    if (downloadState.value.name === item.name && ['paused', 'error'].includes(downloadState.value.status)) {
      await resumeDownload();
      return;
    }
    error.value = '已有下载任务，请先继续或取消当前下载。';
    return;
  }
  await startDownload(item);
}

function pauseDownload() {
  const state = downloadState.value;
  if (!state || state.status !== 'downloading') return;
  state.status = 'paused';
  downloadAbort.value?.abort();
}

async function resumeDownload() {
  const state = downloadState.value;
  if (!state || busy.value) return;
  state.status = 'downloading';
  state.error = '';
  await startDownload(state.item);
}

async function cancelDownload() {
  const state = downloadState.value;
  if (!state) return;
  downloadAbort.value?.abort();
  await idbDelete(state.key);
  downloadState.value = null;
  downloadAbort.value = null;
  if (busy.value === 'download') busy.value = '';
}

async function changeLinkTtl(value) {
  linkTtlSeconds.value = Number(value) || 600;
  if (linkTarget.value) await openLinks(linkTarget.value);
}

async function openLinks(item) {
  if (linkTarget.value !== item) linkTtlSeconds.value = 600;
  linkTarget.value = item;
  linkInfo.value = null;
  linkError.value = '';
  copyNotice.value = '';
  linkLoading.value = true;
  try {
    linkInfo.value = await backupApi.createDownloadLink(item.name, linkTtlSeconds.value);
  } catch (e) {
    linkError.value = e.message || '生成下载链接失败。';
  } finally {
    linkLoading.value = false;
  }
}

async function copyText(text, label) {
  if (!text) return;
  copyNotice.value = '';
  try {
    if (globalThis.navigator?.clipboard?.writeText) {
      await globalThis.navigator.clipboard.writeText(text);
    } else {
      const area = document.createElement('textarea');
      area.value = text;
      area.style.position = 'fixed';
      area.style.opacity = '0';
      document.body.appendChild(area);
      area.select();
      document.execCommand('copy');
      area.remove();
    }
    copyNotice.value = label || '已复制。';
  } catch (e) {
    linkError.value = e.message || '复制失败，请手动选择文本复制。';
  }
}

async function copyAuthHeader() {
  const token = localStorage.getItem('jwt_token');
  if (!token) {
    linkError.value = '未登录或登录信息已失效，无法复制请求头。';
    return;
  }
  await copyText('Authorization: Bearer ' + token, '已复制 Authorization 请求头（内容不在页面显示）。');
}

function openRestore(item) {
  if (busy.value || maintenance.value) return;
  selected.value = item;
  plan.value = {
    mode: item.scope === 'full' ? 'full' : 'library',
    kb_id: item.libraries?.[0]?.kb_id || null,
    conflict: 'new',
  };
  report.value = null;
  planError.value = '';
  restoreResult.value = null;
}

function closeRestore() {
  if (busy.value) return;
  selected.value = null;
  report.value = null;
  planError.value = '';
  restoreResult.value = null;
}

async function runPreflight() {
  const item = selected.value;
  if (busy.value || !item || !planValid.value) return;
  busy.value = 'preflight';
  planError.value = '';
  report.value = null;
  restoreResult.value = null;
  try {
    const result = await backupApi.preflight(item.name, planPayload());
    if (selected.value !== item) return;
    report.value = result;
    if (!result.valid) planError.value = '预检未通过，未修改任何数据。';
  } catch (e) {
    if (selected.value === item) planError.value = e.message || '预检失败。';
  } finally {
    busy.value = '';
  }
}

async function runRestore() {
  const item = selected.value;
  if (busy.value || !item || !report.value?.valid || !planValid.value) return;
  busy.value = 'restore';
  planError.value = '';
  try {
    const result = await backupApi.restore(item.name, planPayload());
    if (selected.value !== item) return;
    if (!result || result.restored !== true) {
      if (result?.report) report.value = result.report;
      planError.value = '预检未通过，未修改数据。';
      return;
    }
    restoreResult.value = result;
    report.value = null;
    emit('updated');
    await load();
    await loadLibraries();
  } catch (e) {
    if (selected.value === item) planError.value = e.message || '恢复失败。';
    await load();
    await loadLibraries();
  } finally {
    busy.value = '';
  }
}

async function removeBackup() {
  const target = deleteTarget.value;
  if (busy.value || !target) return;
  busy.value = 'delete';
  error.value = '';
  try {
    await backupApi.remove(target.name);
    deleteTarget.value = null;
    message.value = '已删除备份：' + target.name;
    await load();
  } catch (e) {
    error.value = e.message || '删除备份失败。';
  } finally {
    busy.value = '';
  }
}

watch([() => plan.value.mode, () => plan.value.kb_id], ([mode, kbId]) => {
  if (mode !== 'library' || !selected.value) return;
  if (!kbId) {
    plan.value.kb_id = selected.value.libraries?.[0]?.kb_id || null;
  }
  if (plan.value.conflict === 'overwrite' && !libraries.value.some(kb => kb.kb_id === plan.value.kb_id)) {
    plan.value.conflict = 'new';
  }
}, { flush: 'sync' });

watch(() => JSON.stringify(planPayload()), () => {
  if (busy.value) return;
  report.value = null;
  planError.value = '';
  restoreResult.value = null;
}, { flush: 'sync' });

watch(() => props.modelValue, open => {
  if (open) {
    error.value = '';
    message.value = '';
    noticeWarnings.value = [];
    loadError.value = '';
    scope.value = 'full';
    scopeKb.value = null;
    uploadFile.value = null;
    uploadState.value = null;
    uploadAbort.value = null;
    selected.value = null;
    plan.value = { mode: 'full', kb_id: null, conflict: 'new' };
    report.value = null;
    planError.value = '';
    restoreResult.value = null;
    deleteTarget.value = null;
    downloadState.value = null;
    downloadAbort.value = null;
    linkTarget.value = null;
    linkInfo.value = null;
    linkError.value = '';
    copyNotice.value = '';
    void load();
    void loadLibraries();
  } else {
    selected.value = null;
    deleteTarget.value = null;
    linkTarget.value = null;
  }
}, { immediate: true });
</script>

<style scoped>
.backup-card {
  max-height: 90vh;
}
.section {
  border-top: 1px solid rgba(var(--v-theme-on-surface), .12);
  padding: 16px 0;
}
.section:first-of-type {
  border-top: none;
  padding-top: 0;
}
.form-row {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}
.form-row > .v-select {
  flex: 1 1 220px;
  min-width: 0;
}
.file-input {
  flex: 1 1 260px;
  min-width: 0;
  font-size: .875rem;
}
.progress-block {
  margin-top: 12px;
  padding: 12px;
  border-radius: 8px;
  background: rgba(var(--v-theme-primary), .06);
}
.backup-row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 0;
  border-top: 1px solid rgba(var(--v-theme-on-surface), .1);
}
.backup-row:first-of-type {
  border-top: none;
}
.backup-info {
  min-width: 0;
  overflow-wrap: anywhere;
}
.backup-title {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.backup-name {
  overflow-wrap: anywhere;
}
.backup-path {
  word-break: break-all;
  white-space: normal;
}
.backup-actions {
  display: flex;
  justify-content: flex-end;
  gap: 6px;
  flex-wrap: wrap;
}
.link-block {
  margin-top: 16px;
  padding: 12px;
  border: 1px solid rgba(var(--v-theme-on-surface), .12);
  border-radius: 8px;
}
.link-text {
  display: block;
  margin: 8px 0;
  padding: 8px;
  border-radius: 6px;
  background: rgba(var(--v-theme-on-surface), .06);
  word-break: break-all;
  white-space: normal;
  font-size: .8rem;
}
.actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  flex-wrap: wrap;
}
@media (max-width: 600px) {
  .backup-row {
    flex-direction: column;
  }
  .backup-actions {
    justify-content: flex-start;
  }
}
</style>
