<!-- 移植自 AstrBot 4362d7b42 views/knowledge-base/index.vue；AGPL-3.0-or-later。改为插件内路由壳。 -->
<template>
  <div class="kb-container">
    <div class="page-header">
      <div>
        <h1 class="kb-page-title">
          <button
            v-if="isDetailRoute"
            class="kb-page-title__parent"
            type="button"
            @click="goToList"
          >
            {{ t('list.title') }}
          </button>
          <template v-else>
            {{ t('list.title') }}
          </template>
          <template v-if="isDetailRoute">
            <v-icon icon="mdi-chevron-right" size="24" class="mx-1" />
            <span class="kb-page-title__current">{{ displayDetailTitle }}</span>
          </template>
        </h1>
        <p class="text-body-2 text-medium-emphasis">{{ t('list.subtitle') }}</p>
      </div>
      <div class="head-actions"><v-btn v-if="!isDetailRoute" prepend-icon="mdi-comment-check-outline" variant="outlined" @click="reviewOpen=true">反馈审核</v-btn>
      <v-btn prepend-icon="mdi-cog-outline" variant="tonal" @click="settingsOpen = true">插件设置</v-btn></div>
    </div>

    <ReviewBoard v-if="reviewOpen" @close="reviewOpen=false" />
    <CorrectionEditor />
    <PluginSettings v-if="settingsOpen" @close="settingsOpen = false" />
    <router-view :key="route.path" @title-change="detailTitle = $event" />
  </div>
</template>

<script setup>
import { computed, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { useModuleI18n } from "./i18n.js";
import PluginSettings from "./components/PluginSettings.vue";

const { tm: t } = useModuleI18n("features/knowledge-base/index");
import ReviewBoard from './demo/ReviewBoard.vue';
import CorrectionEditor from './demo/CorrectionEditor.vue';
const reviewOpen=ref(false);
const route = useRoute();
const router = useRouter();
const detailTitle = ref("");
const settingsOpen = ref(false);
watch(() => route.path, () => { detailTitle.value = ""; }, { flush: "sync" });

const isDetailRoute = computed(() => route.name === "NativeKBDetail" || route.name === "NativeDocumentDetail");
const displayDetailTitle = computed(() => detailTitle.value || String(route.params.kbId || ""));

const goToList = () => {
  router.push({ name: "NativeKBList" });
};
</script>

<style scoped>
.kb-container {
  margin: 0 auto;
  max-width: 1040px;
  padding: 24px;
  width: 100%;
  height: 100%;
  position: relative;
}

.head-actions{display:flex;gap:8px;flex-wrap:wrap}.page-header {
  gap:12px;flex-wrap:wrap;
  align-items: flex-start;
  display: flex;
  justify-content: space-between;
  margin-bottom: 24px;
}

.kb-page-title {
  align-items: center;
  display: flex;
  flex-wrap: wrap;
  font-size: 1.5rem;
  font-weight: 700;
  gap: 2px;
  letter-spacing: 0;
  line-height: 1.2;
  margin: 0 0 4px;
  min-width: 0;
}

.kb-page-title__parent {
  background: transparent;
  border: 0;
  color: inherit;
  cursor: pointer;
  font: inherit;
  padding: 0;
}

.kb-page-title__parent:hover {
  color: rgb(var(--v-theme-primary));
}

.kb-page-title__current {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

@media (max-width: 768px) {
  .kb-container {
    padding: 16px;
  }
}
</style>
