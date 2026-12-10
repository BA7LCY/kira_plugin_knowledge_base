<!-- 移植自 AstrBot 4362d7b42；适配本插件的分页、错误提示和嵌套设置弹窗。 -->
<template>
  <div class="d-flex align-center justify-space-between" style="gap: 8px;">
    <div style="flex: 1; min-width: 0; overflow: hidden;">
      <span v-if="!modelValue || (Array.isArray(modelValue) && modelValue.length === 0)"
            style="color: rgb(var(--v-theme-primaryText));">
        {{ tm('knowledgeBaseSelector.notSelected') }}
      </span>
      <div v-else class="d-flex flex-wrap gap-1">
        <v-chip
          v-for="name in modelValue"
          :key="name"
          size="small"
          color="primary"
          variant="tonal"
          closable
          @click:close="removeKnowledgeBase(name)"
          style="max-width: 100%;">
          <span class="text-truncate" style="max-width: 200px;">{{ name }}</span>
        </v-chip>
      </div>
    </div>
    <v-btn size="small" color="primary" variant="tonal" @click="openDialog" style="flex-shrink: 0;">
      {{ buttonText || tm('knowledgeBaseSelector.buttonText') }}
    </v-btn>
  </div>

  <!-- Knowledge Base Selection Dialog -->
  <v-dialog v-model="dialog" max-width="600px" aria-label="选择知识库">
    <v-card>
      <v-card-title class="text-h3 pa-4 pb-0 pl-6">
        {{ tm('knowledgeBaseSelector.dialogTitle') }}
      </v-card-title>

      <v-card-text class="pa-0" style="max-height: 400px; overflow-y: auto;">
        <v-progress-linear v-if="loading" indeterminate color="primary"></v-progress-linear>

        <!-- 知识库列表 -->
        <v-alert v-if="loadError" type="error" variant="tonal">知识库列表读取失败。<v-btn variant="text" @click="loadKnowledgeBases">重试</v-btn></v-alert>
        <v-list v-if="!loading && !loadError" density="compact">
          <!-- 知识库选项 -->
          <v-list-item
            v-for="kb in knowledgeBaseList"
            :key="kb.kb_id"
            :value="kb.kb_name"
            @click="selectKnowledgeBase(kb)"
            :active="isSelected(kb)"
            rounded="md"
            class="ma-1">
            <template v-slot:prepend>
              <span class="emoji-icon">{{ kb.emoji || '📚' }}</span>
            </template>
            <v-list-item-title>{{ kb.kb_name }}</v-list-item-title>
            <v-list-item-subtitle>
              {{ kb.description || tm('knowledgeBaseSelector.noDescription') }}
              <span v-if="kb.doc_count !== undefined"> - {{ tm('knowledgeBaseSelector.documentCount', { count: kb.doc_count }) }}</span>
              <span v-if="kb.chunk_count !== undefined"> - {{ tm('knowledgeBaseSelector.chunkCount', { count: kb.chunk_count }) }}</span>
            </v-list-item-subtitle>

            <template v-slot:append>
              <v-icon v-if="isSelected(kb)" color="primary">
                mdi-checkbox-marked
              </v-icon>
              <v-icon v-else color="grey-lighten-1">
                mdi-checkbox-blank-outline
              </v-icon>
            </template>
          </v-list-item>

          <!-- 当没有知识库时显示创建提示 -->
          <div v-if="knowledgeBaseList.length === 0" class="text-center py-8">
            <v-icon size="64" color="grey-lighten-1">mdi-database-off</v-icon>
            <p class="text-grey mt-4 mb-4">{{ tm('knowledgeBaseSelector.noKnowledgeBases') }}</p>
            <p class="text-body-2">请先回到知识库首页创建库。</p>
          </div>
        </v-list>
      </v-card-text>

      <v-card-actions class="pa-4">
        <div v-if="selectedKnowledgeBases.length > 0" class="text-caption text-grey">
          {{ tm('knowledgeBaseSelector.selectedCount', { count: selectedKnowledgeBases.length }) }}
        </div>
        <v-spacer></v-spacer>
        <v-btn variant="text" @click="cancelSelection">{{ tm('knowledgeBaseSelector.cancelSelection') }}</v-btn>
        <v-btn
          color="primary"
          variant="tonal"
          :disabled="loading || loadError" @click="confirmSelection">
          {{ tm('knowledgeBaseSelector.confirmSelection') }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<script setup>
import { ref, watch } from 'vue'
import { knowledgeApi } from '../../api.js'
import { useModuleI18n } from '../../i18n.js'

const props = defineProps({
  modelValue: {
    type: Array,
    default: () => []
  },
  buttonText: {
    type: String,
    default: ''
  }
})

const emit = defineEmits(['update:modelValue'])
const loadError = ref(false)
const { tm } = useModuleI18n('core.shared')

const dialog = ref(false)
const knowledgeBaseList = ref([])
const loading = ref(false)
const selectedKnowledgeBases = ref([])

// 监听 modelValue 变化，同步到 selectedKnowledgeBases
watch(() => props.modelValue, (newValue) => {
  selectedKnowledgeBases.value = Array.isArray(newValue) ? [...newValue] : []
}, { immediate: true })

async function openDialog() {
  // 初始化选中状态
  selectedKnowledgeBases.value = Array.isArray(props.modelValue)
    ? [...props.modelValue]
    : []

  dialog.value = true
  await loadKnowledgeBases()
}

async function loadKnowledgeBases() {
  loading.value = true
  loadError.value = false
  try {
    const rows = []
    for (let page = 1; ; page++) {
      const { data: { data } } = await knowledgeApi.list({ page, page_size: 100 })
      rows.push(...data.items)
      if (!data.items.length || rows.length >= data.total) break
    }
    knowledgeBaseList.value = rows
  } catch (error) {
    loadError.value = true
    knowledgeBaseList.value = []
  } finally {
    loading.value = false
  }
}

function isSelected(kb) {
  return selectedKnowledgeBases.value.includes(kb.kb_name) ||
    selectedKnowledgeBases.value.includes(kb.kb_id)
}

function selectKnowledgeBase(kb) {
  // Preserve stored IDs and recognize both representations when toggling.
  if (isSelected(kb)) {
    selectedKnowledgeBases.value = selectedKnowledgeBases.value.filter(
      value => value !== kb.kb_name && value !== kb.kb_id
    )
  } else {
    selectedKnowledgeBases.value.push(kb.kb_name)
  }
}

function removeKnowledgeBase(kbName) {
  emit('update:modelValue', props.modelValue.filter(name => name !== kbName))
}

function confirmSelection() {
  emit('update:modelValue', [...selectedKnowledgeBases.value])
  dialog.value = false
}

function cancelSelection() {
  // 恢复到原始值
  selectedKnowledgeBases.value = Array.isArray(props.modelValue)
    ? [...props.modelValue]
    : []
  dialog.value = false
}


</script>

<style scoped>
.v-list-item {
  transition: all 0.2s ease;
}

.v-list-item:hover {
  background-color: rgba(var(--v-theme-primary), 0.04);
}

.v-list-item.v-list-item--active {
  background-color: rgba(var(--v-theme-primary), 0.08);
}

.emoji-icon {
  font-size: 20px;
  margin-right: 8px;
  min-width: 28px;
  display: flex;
  align-items: center;
  justify-content: center;
}

.gap-1 {
  gap: 4px;
}

.text-truncate {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  display: inline-block;
}
</style>
