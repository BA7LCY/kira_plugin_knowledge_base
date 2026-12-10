<template>
  <v-dialog :model-value="modelValue" max-width="540" persistent aria-label="管理 Tavily 密钥">
    <v-card>
      <v-card-title class="px-6 pt-5">管理 Tavily 密钥</v-card-title>
      <v-card-text>
        <p class="text-body-2 mb-3">用来抓取网页内容。每栏一把，最多 32 把；保存后按次轮换，不显示已有密钥。</p>
        <v-radio-group v-model="mode" inline hide-details class="mb-3" :disabled="saving">
          <v-radio label="追加密钥" value="append" /><v-radio label="替换全部" value="replace" />
        </v-radio-group>
        <v-alert v-if="mode === 'replace'" type="warning" variant="tonal" class="mb-3">保存会用下方密钥替换本插件已存的全部密钥。</v-alert>
        <div v-for="(value,i) in entries" :key="i" class="d-flex align-center ga-2 mb-2">
          <v-text-field v-model="entries[i]" :label="'新密钥 ' + (i + 1)" type="password" autocomplete="new-password"
            variant="outlined" density="compact" hide-details :disabled="saving" />
          <v-btn v-if="entries.length > 1" icon="mdi-close" variant="text" :aria-label="'移除输入栏 ' + (i + 1)" :disabled="saving" @click="entries.splice(i,1)" />
        </div>
        <v-btn variant="text" size="small" prepend-icon="mdi-plus" :disabled="saving || entries.length >= 32" @click="entries.push('')">再加一把</v-btn>
        <v-alert v-if="error" type="error" variant="tonal" role="alert">{{ error }}</v-alert>
      </v-card-text>
      <v-card-actions class="pa-4"><v-spacer />
        <v-btn variant="text" :disabled="saving" @click="close">取消</v-btn>
        <v-btn color="primary" variant="tonal" :loading="saving" :disabled="saving || !entries.every(k => k.trim())" @click="save">保存密钥</v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>
<script setup>
import {ref, watch} from 'vue';
import {configApi} from '../../../api.js';
const props=defineProps({modelValue:Boolean});
const emit=defineEmits(['update:modelValue','success']);
const entries=ref(['']), mode=ref('append'), error=ref(''), saving=ref(false);
watch(() => props.modelValue, () => {entries.value=['']; mode.value='append'; error.value='';});
function close(){entries.value=[''];emit('update:modelValue',false);}
async function save(){
  if (saving.value) return;
  error.value='';saving.value=true;
  try {
    const {data:{data}} = await configApi.tavily(entries.value.map(s => s.trim()),mode.value);
    emit('success',data.tavily_key_count);close();
  } catch(err) {error.value=err.message || '保存失败，原配置未变。';}
  finally {saving.value=false;}
}
</script>
