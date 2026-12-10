<template>
  <div class="documents-tab">
    <!-- 操作栏 -->
    <div class="action-bar mb-4">
      <v-btn prepend-icon="mdi-upload" color="primary" variant="outlined" @click="showUploadDialog = true">
        {{ t('documents.upload') }}
      </v-btn>
      <v-text-field v-model="searchQuery" prepend-inner-icon="mdi-magnify" :placeholder="'搜索文档...'" variant="outlined"
        density="compact" hide-details clearable style="max-width: 300px" />
    </div>

    <!-- 文档列表 -->
    <v-card variant="outlined">
      <v-data-table-server :headers="headers" :items="documents" :loading="loading"
        :items-per-page-options="[10, 25, 50, 100]"
        :items-per-page="pageSize" :page="page" :items-length="total"
        @update:page="onPageChange" @update:items-per-page="onItemsPerPageChange">
        <template #item.doc_name="{ item }">
          <div class="d-flex align-center gap-2">
            <v-icon :color="getFileColor(item.file_type)" class="mr-2">
              {{ getFileIcon(item.file_type) }}
            </v-icon>
            <div class="flex-grow-1" style="padding: 4px 0px;">
              <span class="font-weight-medium">{{ item.doc_name }}</span>
              <!-- 上传进度 -->
              <div v-if="item.uploading" class="mt-1">
                <div class="text-caption text-medium-emphasis mb-1">
                  {{ getStageText(item.uploadProgress?.stage || 'waiting') }}
                  <span v-if="item.uploadProgress?.current">
                    ({{ item.uploadProgress.current }} / {{ item.uploadProgress.total }})
                  </span>
                </div>
                <v-progress-linear :model-value="getUploadPercentage(item)" color="primary" height="4" rounded
                  striped />
              </div>
            </div>
          </div>
        </template>

        <template #item.file_size="{ item }">
          {{ formatFileSize(item.file_size) }}
        </template>

        <template #item.created_at="{ item }">
          {{ formatDate(item.created_at) }}
        </template>

        <template #item.actions="{ item }">
          <v-btn icon="mdi-eye" variant="text" size="small" color="info" @click="viewDocument(item)" />
          <v-btn icon="mdi-delete" variant="text" size="small" color="error" @click="confirmDelete(item)" />
        </template>

        <template #no-data>
          <div class="text-center py-8">
            <v-icon size="64" color="grey-lighten-2">mdi-file-document-outline</v-icon>
            <p class="mt-4 text-medium-emphasis">{{ t('documents.empty') }}</p>
          </div>
        </template>
      </v-data-table-server>
    </v-card>

    <!-- 上传对话框 -->
    <v-dialog v-model="showUploadDialog" max-width="650px" persistent @after-enter="initUploadSettings">
      <v-card>
        <v-card-title class="text-h3 pa-4 pb-0 pl-6 d-flex align-center">
          <span>{{ t('upload.title') }}</span>
          <v-spacer />
          <v-btn icon="mdi-close" variant="text" :disabled="uploading" @click="closeUploadDialog" />
        </v-card-title>

        <v-tabs v-model="uploadMode" grow class="mb-4">
          <v-tab value="file">{{ t('upload.fileUpload') }}</v-tab>
          <v-tab value="url">
            {{ t('upload.fromUrl') }}
            <v-badge color="warning" :content="t('upload.beta')" inline class="ml-2" />
          </v-tab>
        </v-tabs>

        <v-card-text class="pa-6 pt-2">
          <v-window v-model="uploadMode">
            <!-- 文件上传 -->
            <v-window-item value="file">
              <!-- 文件选择 -->
              <div class="upload-dropzone" :class="{ 'dragover': isDragging }" @drop.prevent="handleDrop"
                @dragover.prevent="isDragging = true" @dragleave="isDragging = false" @click="fileInput?.click()">
                <v-icon size="64" color="primary">mdi-cloud-upload</v-icon>
                <p class="mt-4 text-h6">{{ t('upload.dropzone') }}</p>
                <p class="text-caption text-medium-emphasis mt-2">{{ t('upload.supportedFormats') }}</p>
                <p class="text-caption text-medium-emphasis">{{ t('upload.maxSize') }}</p>
                <input ref="fileInput" type="file" multiple hidden accept=".txt,.md,.markdown,.rst,.adoc,.pdf,.docx,.epub,.xls,.xlsx"
                  @change="handleFileSelect" />
              </div>

              <div v-if="selectedFiles.length > 0" class="mt-4">
                <div class="d-flex align-center justify-space-between mb-2">
                  <span class="text-subtitle-2">已选择 {{ selectedFiles.length }} 个文件</span>
                  <v-btn variant="text" size="small" @click="selectedFiles = []">清空</v-btn>
                </div>
                <div class="files-list">
                  <div v-for="(file, index) in selectedFiles" :key="index"
                    class="file-item pa-3 mb-2 rounded bg-surface-variant">
                    <div class="d-flex align-center justify-space-between">
                      <div class="d-flex align-center gap-2">
                        <v-icon>{{ getFileIcon(file.name) }}</v-icon>
                        <div>
                          <div class="font-weight-medium">{{ file.name }}</div>
                          <div class="text-caption">{{ formatFileSize(file.size) }}</div>
                        </div>
                      </div>
                      <v-btn icon="mdi-close" variant="text" size="small" @click="removeFile(index)" />
                    </div>
                  </div>
                </div>
              </div>
            </v-window-item>

            <!-- URL上传 -->
            <v-window-item value="url" class="pt-2">
              <div v-if="tavilyAlerts[tavilyConfigStatus]" class="mb-4">
                <v-alert :type="tavilyAlerts[tavilyConfigStatus].type" variant="tonal" density="compact">
                  <div class="d-flex align-center justify-space-between">
                    <span>{{ tavilyAlerts[tavilyConfigStatus].message }}</span>
                    <v-btn size="small" variant="tonal" @click="showTavilyDialog = true">
                      配置
                    </v-btn>
                  </div>
                </v-alert>
              </div>
              <TavilyKeyDialog v-model="showTavilyDialog" @success="checkTavilyConfig" />

              <v-text-field v-model="uploadUrl" :label="t('upload.urlPlaceholder')" variant="outlined" clearable :disabled="tavilyUnavailable"
                autofocus hint="只填公开网页地址，不要包含私密参数。网页由第三方 Tavily 提取。" persistent-hint />
            </v-window-item>
          </v-window>

          <!-- 清洗设置 (仅在URL模式下显示) -->
          <div v-if="uploadMode === 'url'" class="mt-6">
            <div class="d-flex align-center mb-4">
              <h3 class="text-h6">{{ t('upload.cleaningSettings') }}</h3>
            </div>
            <v-row>
              <v-col cols="12" sm="4">
                <v-switch v-model="uploadSettings.enable_cleaning" :label="t('upload.enableCleaning')" color="primary" />
              </v-col>
              <v-col cols="12" sm="8">
                <v-select v-model="uploadSettings.cleaning_provider_id" :items="llmProviders" item-title="id"
                  item-value="id" :label="t('upload.cleaningProvider')" :hint="t('upload.cleaningProviderHint')"
                  persistent-hint variant="outlined" density="compact" :disabled="!uploadSettings.enable_cleaning" />
              </v-col>
            </v-row>
          </div>

          <!-- 分块设置 -->
          <div class="mt-6">
            <div class="d-flex align-center mb-4">
              <h3 class="text-h6">{{ t('upload.chunkSettings') }}</h3>
            </div>
            <v-row>
              <v-col cols="12" sm="6">
                <v-text-field v-model.number="uploadSettings.chunk_size" :label="t('upload.chunkSize')"
                  :hint="t('upload.chunkSizeHint')" persistent-hint type="number" variant="outlined" density="compact"
                  :placeholder="props.kb?.chunk_size?.toString() || '512'" />
              </v-col>
              <v-col cols="12" sm="6">
                <v-text-field v-model.number="uploadSettings.chunk_overlap" :label="t('upload.chunkOverlap')"
                  :hint="t('upload.chunkOverlapHint')" persistent-hint type="number" variant="outlined"
                  density="compact" :placeholder="props.kb?.chunk_overlap?.toString() || '50'" />
              </v-col>
            </v-row>
          </div>

          <div class="mt-2">
            <h3 class="text-h6 mb-4">{{ t('upload.batchSettings') }}</h3>
            <v-row>
              <v-col cols="12" sm="4">
                <v-text-field v-model.number="uploadSettings.batch_size" :label="t('upload.batchSize')" hint="每批处理的文本数量"
                  persistent-hint type="number" variant="outlined" density="compact" />
              </v-col>
              <v-col cols="12" sm="4">
                <v-text-field v-model.number="uploadSettings.tasks_limit" :label="t('upload.tasksLimit')"
                  hint="并发任务数量限制" persistent-hint type="number" variant="outlined" density="compact" />
              </v-col>
              <v-col cols="12" sm="4">
                <v-text-field v-model.number="uploadSettings.max_retries" :label="t('upload.maxRetries')"
                  hint="失败时的最大重试次数" persistent-hint type="number" variant="outlined" density="compact" />
              </v-col>
            </v-row>
          </div>



        </v-card-text>

        <v-card-actions class="pa-4">
          <v-spacer />
          <v-btn variant="text" @click="closeUploadDialog" :disabled="uploading">
            {{ t('upload.cancel') }}
          </v-btn>
          <v-btn color="primary" variant="tonal" @click="startUpload" :loading="uploading"
            :disabled="isUploadDisabled">
            {{ t('upload.submit') }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <!-- 删除确认对话框 -->
    <v-dialog v-model="showDeleteDialog" max-width="450px">
      <v-card>
        <v-card-title class="text-h3 pa-4 pb-0 pl-6">{{ t('documents.delete') }}</v-card-title>
        <v-card-text class="pa-6">
          <p>{{ t('documents.deleteConfirm', { name: deleteTarget?.doc_name || '' }) }}</p>
          <v-alert type="error" variant="tonal" density="compact" class="mt-4">
            {{ t('documents.deleteWarning') }}
          </v-alert>
        </v-card-text>
        <v-card-actions class="pa-4">
          <v-spacer />
          <v-btn variant="text" @click="showDeleteDialog = false">取消</v-btn>
          <v-btn color="error" variant="tonal" @click="deleteDocument" :loading="deleting">
            删除
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <!-- 消息提示 -->
    <v-snackbar v-model="snackbar.show" :color="snackbar.color">
      {{ snackbar.text }}
    </v-snackbar>

    <!-- Tavily Key 配置对话框 -->
      </div>
</template>

<script setup lang="ts">
import { ref, watch, onMounted, onBeforeUnmount, computed } from 'vue'
import { useRouter } from 'vue-router'
import { configApi, knowledgeApi, providerApi } from '../../../api.js'
import { pollUploadTask } from '../../../uploadPolling.js'
import TavilyKeyDialog from './TavilyKeyDialog.vue'
import { useI18n, useModuleI18n } from '../../../i18n.js'

const { tm: t } = useModuleI18n('features/knowledge-base/detail')
const { locale } = useI18n()
const router = useRouter()

const props = defineProps<{
  kbId: string
  kb: any
}>()

const emit = defineEmits(['refresh'])

// 状态
const loading = ref(false)
const uploading = ref(false)
const deleting = ref(false)
const documents = ref<any[]>([])
const page = ref(1)
const pageSize = ref(10)
const total = ref(0)
const searchQuery = ref('')
const showUploadDialog = ref(false)
const showDeleteDialog = ref(false)
const selectedFiles = ref<File[]>([])
const deleteTarget = ref<any>(null)
const isDragging = ref(false)
const fileInput = ref<HTMLInputElement | null>(null)
const uploadMode = ref('file') // 'file' or 'url'
const uploadUrl = ref('')
const llmProviders = ref<any[]>([])
const taskPolls = new Map<string, () => void>()
const tavilyConfigStatus = ref('loading')
const tavilyUnavailable = computed(() => ['not_configured', 'damaged'].includes(tavilyConfigStatus.value))
const tavilyAlerts = {
  not_configured: { type: 'info', message: '请先配置 Tavily 密钥。' },
  damaged: { type: 'error', message: '本地 Tavily 密钥读取失败，也没有备用密钥。请替换本地密钥。' },
  fallback: { type: 'warning', message: '本地 Tavily 密钥读取失败，此次导入将使用 KiraAI 搜索插件的备用密钥。' },
  error: { type: 'error', message: '检查网页导入配置失败。' },
}
let documentsRequestId = 0
let viewRevision = 0
let disposed = false

const captureView = () => {
  const kbId = props.kbId
  const revision = viewRevision
  return { kbId, current: () => !disposed && viewRevision === revision && props.kbId === kbId }
}

const snackbar = ref({
  show: false,
  text: '',
  color: 'success'
})

const showSnackbar = (text: string, color: string = 'success') => {
  snackbar.value.text = text
  snackbar.value.color = color
  snackbar.value.show = true
}

// 上传设置
const uploadSettings = ref({
  chunk_size: null as number | null,
  chunk_overlap: null as number | null,
  batch_size: 32,
  tasks_limit: 3,
  max_retries: 3,
  enable_cleaning: false,
  cleaning_provider_id: null as string | null
})

// 初始化上传设置
const initUploadSettings = () => {
  uploadSettings.value = {
    chunk_size: props.kb?.chunk_size || null,
    chunk_overlap: props.kb?.chunk_overlap ?? null,
    batch_size: 32,
    tasks_limit: 3,
    max_retries: 3,
    enable_cleaning: false,
    cleaning_provider_id: null
  }
}

const isUploadDisabled = computed(() => {
  if (uploading.value) {
    return true
  }
  if (uploadMode.value === 'file') {
    return selectedFiles.value.length === 0
  }
  if (uploadMode.value === 'url') {
    if (tavilyUnavailable.value || !uploadUrl.value) {
      return true
    }
    if (uploadSettings.value.enable_cleaning && !uploadSettings.value.cleaning_provider_id) {
      return true
    }
    return false
  }
  return true
})

// 表格列
const headers = [
  { title: t('documents.name'), key: 'doc_name', sortable: false },
  { title: t('documents.type'), key: 'file_type', sortable: false },
  { title: t('documents.size'), key: 'file_size', sortable: false },
  { title: t('documents.chunks'), key: 'chunk_count', sortable: false },
  { title: t('documents.createdAt'), key: 'created_at', sortable: false },
  { title: t('documents.actions'), key: 'actions', sortable: false, align: 'end' as const }
]

// 加载文档列表
const loadDocuments = async () => {
  const requestId = ++documentsRequestId
  loading.value = true
  try {
    const response = await knowledgeApi.documents(props.kbId, {
      page: page.value,
      page_size: pageSize.value,
      search: searchQuery.value.trim() || undefined,
    })
    if (requestId !== documentsRequestId) return
    if (response.data.status === 'ok') {
      const data = response.data.data
      documents.value = [...documents.value.filter(doc => doc.uploading), ...(data.items || [])]
      total.value = data.total || 0
    }
  } catch (error) {
    if (requestId !== documentsRequestId) return
    console.error('Failed to load documents:', error)
    showSnackbar('加载文档列表失败', 'error')
  } finally {
    if (requestId === documentsRequestId) {
      loading.value = false
    }
  }
}

// Handle pagination
const onPageChange = (newPage: number) => {
  page.value = newPage
  loadDocuments()
}

const onItemsPerPageChange = (newSize: number) => {
  pageSize.value = newSize
  page.value = 1
  loadDocuments()
}

// 文件选择
const handleFileSelect = (event: Event) => {
  const target = event.target as HTMLInputElement
  if (target.files && target.files.length > 0) {
    const newFiles = Array.from(target.files)
    addFiles(newFiles)
  }
  target.value = ''
}

// Add files
const addFiles = (files: File[]) => {
  selectedFiles.value.push(...files)
}

// 移除文件
const removeFile = (index: number) => {
  selectedFiles.value.splice(index, 1)
}

// 拖放上传
const handleDrop = (event: DragEvent) => {
  isDragging.value = false
  if (event.dataTransfer?.files && event.dataTransfer.files.length > 0) {
    const newFiles = Array.from(event.dataTransfer.files)
    addFiles(newFiles)
  }
}

// 上传调度器
const startUpload = async () => {
  if (uploading.value) return
  if (uploadMode.value === 'file') {
    await uploadFiles()
  } else if (uploadMode.value === 'url') {
    await uploadFromUrl()
  }
}

// 没有可用任务编号时，不能留下永远等待的占位行。
const acceptedTaskId = (taskId: unknown) => {
  if (typeof taskId === 'string' && taskId.trim()) return taskId
  showSnackbar('未收到任务编号，无法跟踪进度。请刷新文档列表确认结果。', 'warning')
  return null
}

// 与服务端的单次 multipart 文件正文预算一致。
const MAX_UPLOAD_BYTES = 512 * 1024 * 1024

// 上传文件
const uploadFiles = async () => {
  const files = [...selectedFiles.value]
  if (!files.length) {
    showSnackbar(t('upload.fileRequired'), 'warning')
    return
  }
  if (files.reduce((size, file) => size + file.size, 0) > MAX_UPLOAD_BYTES) {
    showSnackbar('本次所选文件合计超过 512 MiB，请分批上传。', 'warning')
    return
  }
  const view = captureView()
  uploading.value = true
  try {
    const formData = new FormData()
    files.forEach((file, index) => formData.append('file' + index, file))
    formData.append('kb_id', view.kbId)
    const { chunk_size, chunk_overlap, batch_size, tasks_limit, max_retries } = uploadSettings.value
    if (typeof chunk_size === 'number') formData.append('chunk_size', String(chunk_size))
    if (typeof chunk_overlap === 'number') formData.append('chunk_overlap', String(chunk_overlap))
    formData.append('batch_size', String(batch_size))
    formData.append('tasks_limit', String(tasks_limit))
    formData.append('max_retries', String(max_retries))

    const response = await knowledgeApi.uploadDocument(view.kbId, formData)
    if (!view.current()) return
    const taskId = acceptedTaskId(response.data.data?.task_id)
    if (!taskId) return
    showSnackbar('正在后台上传 ' + files.length + ' 个文件...', 'info')
    const rows = files.map((file, index) => ({
      doc_id: 'uploading_' + taskId + '_' + index,
      doc_name: file.name,
      file_type: file.name.split('.').pop() || '',
      file_size: file.size,
      chunk_count: 0,
      created_at: new Date().toISOString(),
      uploading: true,
      taskId,
      uploadProgress: { stage: 'waiting', current: 0, total: 100 }
    }))
    documents.value = [...rows, ...documents.value]
    closeUploadDialog()
    startProgressPolling(taskId)
  } catch (error) {
    const status = (error as { status?: number } | null)?.status
    const message = error instanceof Error && [408, 411, 413, 429].includes(status ?? 0)
      ? error.message : t('documents.uploadFailed')
    if (view.current()) showSnackbar(message, 'error')
  } finally {
    if (view.current()) uploading.value = false
  }
}

// 从 URL 上传
const uploadFromUrl = async () => {
  if (!uploadUrl.value) {
    showSnackbar(t('upload.urlRequired'), 'warning')
    return
  }
  const view = captureView()
  uploading.value = true
  try {
    const { chunk_size, chunk_overlap, batch_size, tasks_limit, max_retries, enable_cleaning, cleaning_provider_id } = uploadSettings.value
    const payload = {
      kb_id: view.kbId,
      url: uploadUrl.value,
      batch_size,
      tasks_limit,
      max_retries,
      ...(typeof chunk_size === 'number' ? { chunk_size } : {}),
      ...(typeof chunk_overlap === 'number' ? { chunk_overlap } : {}),
      ...(enable_cleaning ? { enable_cleaning, cleaning_provider_id } : {}),
    }
    const response = await knowledgeApi.importDocumentFromUrl(view.kbId, payload)
    if (!view.current()) return
    const result = response.data.data
    const taskId = acceptedTaskId(result?.task_id)
    if (!taskId) return
    showSnackbar('正在从 URL 后台提取内容...', 'info')
    documents.value = [{
      doc_id: 'uploading_' + taskId + '_0',
      doc_name: result.url || '网页导入',
      file_type: 'url',
      file_size: 0,
      chunk_count: 0,
      created_at: new Date().toISOString(),
      uploading: true,
      taskId,
      uploadProgress: { stage: 'waiting', current: 0, total: 100 }
    }, ...documents.value]
    closeUploadDialog()
    startProgressPolling(taskId)
  } catch (error) {
    if (view.current()) showSnackbar(error instanceof Error ? error.message : t('documents.uploadFailed'), 'error')
  } finally {
    if (view.current()) uploading.value = false
  }
}

const startProgressPolling = (taskId: string) => {
  if (taskPolls.has(taskId)) return
  const view = captureView()
  const clearRows = () => {
    taskPolls.delete(taskId)
    documents.value = documents.value.filter(doc => doc.taskId !== taskId)
  }
  const stop = pollUploadTask(async (signal: AbortSignal) => {
    const response = await knowledgeApi.task(taskId, signal)
    const state = response.data.data
    return state?.task_id === taskId ? state : null
  }, {
    onState(data: any) {
      if (!view.current() || data.status === 'pending') return
      if (data.status === 'processing') {
        const progress = data.progress
        if (!progress) return
        const fileIndex = progress.file_index ?? 0
        documents.value = documents.value.map(doc =>
          doc.taskId === taskId && doc.doc_id === 'uploading_' + taskId + '_' + fileIndex
            ? { ...doc, uploadProgress: { stage: progress.stage || 'waiting', current: progress.current ?? 0, total: progress.total ?? 100 } }
            : doc
        )
        return
      }
      clearRows()
      if (data.status === 'failed') {
        showSnackbar('上传失败: ' + (data.error || '未知错误'), 'error')
        return
      }
      const result = data.result
      const success = result?.success_count ?? 0
      const failed = result?.failed_count ?? 0
      const message = failed ? '上传完成: ' + success + ' 个成功, ' + failed + ' 个失败' : '成功上传 ' + success + ' 个文档'
      const limit = failed && Array.isArray(result?.failed)
        ? result.failed.find(item => item?.code === 'import_limit' && typeof item.error === 'string') : null
      showSnackbar(limit ? message + '。' + limit.error : message, failed ? 'warning' : 'success')
      void loadDocuments().then(() => { if (view.current()) emit('refresh') })
    },
    onLost(error?: { status?: number }) {
      if (!view.current()) return
      clearRows()
      const status = error?.status
      const message = status === 401 || status === 403
        ? '无法查询进度，请重新登录 KiraAI 后刷新文档列表。'
        : '无法查询任务进度。后台任务可能仍在处理，请刷新文档列表确认结果。'
      showSnackbar(message, 'warning')
    }
  })
  taskPolls.set(taskId, stop)
}

// 获取上传百分比
const getUploadPercentage = (item: any) => {
  if (!item.uploadProgress) return 0
  const { current, total } = item.uploadProgress
  if (!total || total === 0) return 0
  return (current / total) * 100
}

// 获取阶段文本
const getStageText = (stage: string) => {
  const stageMap: Record<string, string> = {
    'waiting': '等待中...',
    'extracting': '提取内容...',
    'cleaning': '清洗内容...',
    'parsing': '解析文档...',
    'chunking': '文本分块...',
    'embedding': '生成向量...'
  }
  return stageMap[stage] || stage
}

// 关闭上传对话框
const closeUploadDialog = () => {
  showUploadDialog.value = false
  selectedFiles.value = []
  uploadUrl.value = ''
  uploadMode.value = 'file'
  initUploadSettings()
}

// 查看文档
const viewDocument = (doc: any) => {
  router.push({
    name: 'NativeDocumentDetail',
    params: { kbId: props.kbId, docId: doc.doc_id }
  })
}

// 确认删除
const confirmDelete = (doc: any) => {
  deleteTarget.value = doc
  showDeleteDialog.value = true
}

// 删除文档
const deleteDocument = async () => {
  if (!deleteTarget.value || deleting.value) return
  const view = captureView()
  deleting.value = true
  try {
    const response = await knowledgeApi.deleteDocument(view.kbId, deleteTarget.value.doc_id)
    if (!view.current()) return

    if (response.data.status === 'ok') {
      showSnackbar(t('documents.deleteSuccess'))
      showDeleteDialog.value = false
      // If current page becomes empty after delete and is not the first page, go back one page
      if (documents.value.length === 1 && page.value > 1) {
        page.value -= 1
      }
      await loadDocuments()
      if (view.current()) emit('refresh')
    } else {
      showSnackbar(response.data.message || t('documents.deleteFailed'), 'error')
    }
  } catch {
    if (view.current()) showSnackbar(t('documents.deleteFailed'), 'error')
  } finally {
    if (view.current()) deleting.value = false
  }
}

// 工具函数
const getFileIcon = (fileType: string) => {
  const type = fileType?.toLowerCase() || ''
  if (type.includes('pdf')) return 'mdi-file-pdf-box'
  if (type.includes('epub')) return 'mdi-book-open-page-variant'
  if (type.includes('rst') || type.includes('adoc')) return 'mdi-file-document-outline'
  if (type.includes('md') || type.includes('markdown')) return 'mdi-language-markdown'
  if (type.includes('txt')) return 'mdi-file-document-outline'
  if (type.includes('url')) return 'mdi-link-variant'
  return 'mdi-file'
}

const getFileColor = (fileType: string) => {
  const type = fileType?.toLowerCase() || ''
  if (type.includes('pdf')) return 'error'
  if (type.includes('epub')) return 'warning'
  if (type.includes('rst') || type.includes('adoc')) return 'success'
  if (type.includes('md')) return 'info'
  if (type.includes('txt')) return 'success'
  if (type.includes('url')) return 'primary'
  return 'grey'
}

const formatFileSize = (bytes: number) => {
  if (!bytes) return '-'
  const units = ['B', 'KB', 'MB', 'GB']
  let size = bytes
  let unitIndex = 0
  while (size >= 1024 && unitIndex < units.length - 1) {
    size /= 1024
    unitIndex++
  }
  return `${size.toFixed(2)} ${units[unitIndex]}`
}

const formatDate = (dateStr: string) => {
  if (!dateStr) return '-'
  return new Date(dateStr).toLocaleString(locale.value, {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit'
  })
}

// 加载LLM providers
const loadLlmProviders = async () => {
  try {
    const response = await providerApi.listByProviderType('chat_completion')
    if (response.data.status === 'ok') {
      llmProviders.value = response.data.data
    }
  } catch (error) {
    console.error('Failed to load LLM providers:', error)
  }
}

// 检查Tavily Key配置
const showTavilyDialog = ref(false)

const checkTavilyConfig = async () => {
  tavilyConfigStatus.value = 'loading'
  try {
    const response = await configApi.get()
    if (response.data.status === 'ok') {
      const { tavily_configured: configured, tavily_key_count: count } = response.data.data ?? {}
      tavilyConfigStatus.value = count === null
        ? (configured ? 'fallback' : 'damaged')
        : (configured ? 'configured' : 'not_configured')
    } else {
      tavilyConfigStatus.value = 'error'
    }
  } catch {
    tavilyConfigStatus.value = 'error'
  }
}


// Reset to page 1 and reload when search text changes
watch(searchQuery, (_value, _oldValue, onCleanup) => {
  page.value = 1
  documentsRequestId += 1
  const timeoutId = window.setTimeout(loadDocuments, 300)
  onCleanup(() => window.clearTimeout(timeoutId))
})

onMounted(() => {
  loadDocuments()
  loadLlmProviders()
  checkTavilyConfig()
})

const invalidateView = () => {
  viewRevision += 1
  documentsRequestId += 1
  for (const stop of taskPolls.values()) stop()
  taskPolls.clear()
}

watch(() => props.kbId, () => {
  invalidateView()
  documents.value = []
  total.value = 0
  page.value = 1
  uploading.value = false
  deleting.value = false
  closeUploadDialog()
  showDeleteDialog.value = false
  deleteTarget.value = null
  snackbar.value.show = false
  void loadDocuments()
}, { flush: 'sync' })

onBeforeUnmount(() => {
  disposed = true
  invalidateView()
})
</script>

<style scoped>
.documents-tab {
  animation: fadeIn 0.3s ease;
}

@keyframes fadeIn {
  from {
    opacity: 0;
  }

  to {
    opacity: 1;
  }
}

.action-bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 16px;
  flex-wrap: wrap;
}

.upload-dropzone {
  border: 2px dashed rgba(var(--v-theme-primary), 0.3);
  border-radius: 12px;
  padding: 48px 24px;
  text-align: center;
  cursor: pointer;
  transition: all 0.3s ease;
  background: rgba(var(--v-theme-surface-variant), 0.3);
}

.upload-dropzone:hover,
.upload-dropzone.dragover {
  border-color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.05);
  transform: scale(1.02);
}

.files-list {
  max-height: 300px;
  overflow-y: auto;
}

.file-item {
  transition: all 0.2s ease;
}

.file-item:hover {
  background: rgba(var(--v-theme-surface-variant), 0.8) !important;
}

@media (max-width: 768px) {
  .action-bar {
    flex-direction: column;
    align-items: stretch;
  }

  .action-bar>* {
    width: 100%;
  }
}
</style>
