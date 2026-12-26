<script setup>
import Feedback from './Feedback.vue'
import { apiFor, failure } from './feedback.js'
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import CoreLibraryTab from './CoreLibraryTab.vue'
import CoreScreeningTab from './CoreScreeningTab.vue'
import CoreExecutionsTab from './CoreExecutionsTab.vue'
import CoreConfigTab from './CoreConfigTab.vue'
import PtAutomationTab from './PtAutomationTab.vue'
import { useThemeAdapter } from './useThemeAdapter.js'
import './workspace.css'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const { themeMode, isTransparent } = useThemeAdapter()
const tab = ref('library')
const tabLabels = {
  library: '115 资源库清单与 STRM 账本',
  screening: '大包扫描、规则筛选与执行回滚',
  config: '115 存储、资源流向与执行模式配置',
  pt_auto: 'PT 站点流量、任务进度、空间清理与自动追片',
}
const screeningSegment = ref('screening')
const screeningRef = ref(null)
const executionsRef = ref(null)
watch(screeningSegment, seg => {
  if (seg === 'screening') {
    screeningRef.value?.restoreLatestExecJob?.()
  }
})
async function onCoreExecuted() {
  tab.value = 'screening'
  screeningSegment.value = 'executions'
  await nextTick()
  executionsRef.value?.loadRuns?.()
}
const url = path => `plugin/${props.pluginId}${path}`
const browserTimezone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'Asia/Shanghai'
const timezone = computed(() => status.value?.log_timezone || browserTimezone)
const status = ref(null)
const loading = ref(false)
const notice = ref('')
const api = apiFor(props)
const error = ref('')
let request

const collectionStates = {
  disabled: '已停用', configured: '已启用', invalid_config: '配置无效',
  storage_unavailable: '数据库不可用', stopping: '采集正在退出',
}

function errorText(cause) {
  return failure(cause, '读取 PT115 状态失败，请重试。')
}

async function load() {
  request?.abort()
  const controller = new AbortController()
  request = controller
  loading.value = true
  notice.value = ''
  error.value = ''
  try {
    const health = await api.get(url('/status'), { signal: controller.signal, feedback: 'silent' })
    if (request === controller) {
      status.value = health
    }
  } catch (cause) {
    if (!controller.signal.aborted) error.value = errorText(cause)
  } finally {
    if (request === controller) loading.value = false
  }
}

watch(() => props.pluginId, () => {
  tab.value = 'library'
  screeningSegment.value = 'screening'
  load()
}, { immediate: true })

onBeforeUnmount(() => {
  request?.abort()
})
</script>

<template>
  <section
    class="pt115-workspace"
    :data-pt115-theme="themeMode"
    :data-pt115-transparent="isTransparent ? 'true' : 'false'"
    :aria-busy="loading"
  >
    <div class="pt115-aurora" />
    <Feedback :error="error" :notice="notice" :pending="loading" />
    <header class="workspace-header">
      <div class="pt115-header-brand">
        <div class="pt115-squircle-icon">
          <v-icon icon="mdi-cloud-sync-outline" size="21" />
        </div>
        <div class="pt115-header-titles">
          <div class="d-flex align-center ga-2">
            <h1>PT115</h1>
            <v-chip
              size="small"
              :color="status?.status === 'configured' ? 'success' : 'secondary'"
              variant="tonal"
              :prepend-icon="status?.status === 'configured' ? 'mdi-check-circle-outline' : 'mdi-information-outline'"
            >
              {{ collectionStates[status?.status] || '读取状态中' }}
            </v-chip>
          </div>
          <div class="pt115-header-subtitle">{{ tabLabels[tab] || '115 云端影视库与 PT 自动化管理中心' }}</div>
        </div>
      </div>
      <div class="pt115-header-actions">
        <v-btn
          size="small"
          variant="outlined"
          prepend-icon="mdi-refresh"
          :loading="loading"
          @click="load"
        >
          刷新状态
        </v-btn>
        <v-btn
          v-if="tab !== 'config'"
          size="small"
          color="primary"
          variant="flat"
          prepend-icon="mdi-cog-outline"
          @click="tab = 'config'"
        >
          配置中心
        </v-btn>
      </div>
    </header>
    <div class="pt115-main-tabs-bar">
      <v-tabs v-model="tab" color="primary" density="compact" aria-label="PT115 核心功能" class="pt115-main-tabs">
        <v-tab value="library" prepend-icon="mdi-filmstrip-box-multiple">资源库清单</v-tab>
        <v-tab value="screening" prepend-icon="mdi-package-variant-closed-check">大包筛选与执行</v-tab>
        <v-tab value="config" prepend-icon="mdi-cog-outline">通用配置</v-tab>
        <v-tab value="pt_auto" prepend-icon="mdi-rocket-launch-outline">PT 自动化</v-tab>
      </v-tabs>
    </div>
    <div class="pt115-tab-scroll">
      <CoreLibraryTab v-if="tab === 'library'" :key="`lib-${pluginId}`" :api="props.api" :plugin-id="pluginId" />
      <template v-else-if="tab === 'screening'">
        <v-tabs v-model="screeningSegment" density="compact" color="primary" aria-label="大包筛选与执行分段" class="pt115-sub-tabs mb-2">
          <v-tab value="screening" prepend-icon="mdi-package-variant-closed-check">筛选</v-tab>
          <v-tab value="executions" prepend-icon="mdi-history">执行记录</v-tab>
        </v-tabs>
        <div v-show="screeningSegment === 'screening'">
          <CoreScreeningTab ref="screeningRef" :key="`scr-${pluginId}`" :api="props.api" :plugin-id="pluginId" @executed="onCoreExecuted" />
        </div>
        <CoreExecutionsTab v-if="screeningSegment === 'executions'" ref="executionsRef" :key="`exe-${pluginId}`" :api="props.api" :plugin-id="pluginId" />
      </template>
      <CoreConfigTab v-else-if="tab === 'config'" :key="`cfg-${pluginId}`" :api="props.api" :plugin-id="pluginId" />
      <PtAutomationTab v-else-if="tab === 'pt_auto'" :key="`pt-${pluginId}`" :api="props.api" :plugin-id="pluginId" />
    </div>
    <footer class="pt115-window-footer">
      <div class="pt115-footer-meta">
        <span class="pt115-badge" :class="status?.status === 'configured' ? 'pt115-badge--green' : 'pt115-badge--neutral'">
          <span class="pt115-badge-dot" />
          {{ collectionStates[status?.status] || '状态同步中' }}
        </span>
        <span class="d-none d-sm-inline">时区：{{ timezone }}</span>
      </div>
      <div class="d-flex align-center ga-2 flex-shrink-0">
        <span class="pt115-badge pt115-badge--blue d-none d-md-inline-flex">PT115 自动化管理中心</span>
        <span class="pt115-badge pt115-badge--pink">蓝白粉多主题</span>
      </div>
    </footer>
  </section>
</template>
