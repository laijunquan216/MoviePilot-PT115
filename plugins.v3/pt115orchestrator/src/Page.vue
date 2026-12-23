<script setup>
import Feedback from './Feedback.vue'
import { apiFor, failure } from './feedback.js'
import { computed, nextTick, onBeforeUnmount, reactive, ref, watch } from 'vue'
import ByteValue from './ByteValue.vue'
import CloudIndex from './CloudIndex.vue'
import CoreLibraryTab from './CoreLibraryTab.vue'
import CoreScreeningTab from './CoreScreeningTab.vue'
import CoreExecutionsTab from './CoreExecutionsTab.vue'
import CoreConfigTab from './CoreConfigTab.vue'
import PtAutomationTab from './PtAutomationTab.vue'
import Dashboard from './Dashboard.vue'
import LogEvidence from './LogEvidence.vue'
import { asDate, downloads, modes, progress, roles, uploadDisplay, uploads } from './presentation.js'
import { useThemeAdapter } from './useThemeAdapter.js'
import './workspace.css'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const { themeMode, isTransparent } = useThemeAdapter()
const tab = ref('library')
const tabLabels = {
  library: '115 资源库清单与 STRM 账本',
  screening: '大包扫描、规则筛选与执行回滚',
  config: '115 存储、目录拓扑与执行模式配置',
  pt_auto: 'PT 站点流量、任务进度、空间清理与自动追片',
  observe: '只读观察总览、下载记录与日志诊断',
}
const observeTab = ref('dashboard')
const screeningSegment = ref('screening')
const executionsRef = ref(null)
async function onCoreExecuted() {
  tab.value = 'screening'
  screeningSegment.value = 'executions'
  await nextTick()
  executionsRef.value?.loadRuns?.()
}
const url = path => `plugin/${props.pluginId}${path}`
const browserTimezone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'Asia/Shanghai'
const timezone = computed(() => status.value?.log_timezone || browserTimezone)
const emptyFilters = { resource: '', site: '', result: '', from_day: '', to_day: '' }
const draft = reactive({ ...emptyFilters })
const filters = ref({ ...emptyFilters })
const page = ref(1)
const detailPage = ref(1)
const selected = ref(null)
const status = ref(null)
const overview = ref(null)
const detail = ref(null)
const loading = ref(false)
const detailLoading = ref(false)
const notice = ref('')
const api = apiFor(props)
const error = ref('')
const detailError = ref('')
const mobileQuery = window.matchMedia('(max-width: 720px)')
const mobile = ref(mobileQuery.matches)
const resize = event => { mobile.value = event.matches }
mobileQuery.addEventListener('change', resize)
let request
let detailRequest
const pageSize = 20

const collectionStates = {
  disabled: '已停用', configured: '已启用', invalid_config: '配置无效',
  storage_unavailable: '数据库不可用', stopping: '采集正在退出',
}
const choice = Object.entries(uploads).filter(([key]) =>
  ['UNKNOWN', 'UPLOADING', 'SUCCESS', 'FAILED', 'TIMED_OUT', 'PENDING', 'NO_SOURCE', 'NOT_REQUIRED'].includes(key)
).map(([value, [title]]) => ({ value, title }))
const headers = [
  { title: '资源', key: 'title', sortable: false },
  { title: '下载器 / 站点', key: 'downloader', sortable: false },
  { title: '任务容量', key: 'total_bytes', sortable: false },
  { title: '阶段状态', key: 'status', sortable: false },
  { title: '', key: 'detail', sortable: false },
]
const fileHeaders = [
  { title: '文件', key: 'name', sortable: false },
  { title: '类别', key: 'role', sortable: false },
  { title: '大小', key: 'size', sortable: false },
  { title: '上传观察', key: 'upload_result', sortable: false },
]
const isObservingUpload = computed(() => status.value?.sources?.upload)
const summary = computed(() => overview.value?.summary &&
  ({ ...overview.value.summary, task_count: overview.value.total }))
const lifecycle = computed(() => {
  const task = detail.value?.task
  if (!task) return []
  const events = task.events || {}
  const download = downloads[task.status] || downloads.UNKNOWN
  const upload = uploadDisplay(task, isObservingUpload.value, true)
  return [
    { name: '下载', icon: 'mdi-download-outline', state: download, when: task.completed_at || task.first_complete || task.first_active },
    { name: '115 上传', icon: 'mdi-cloud-upload-outline', state: upload, when: Math.max(events.success || 0, events.failure || 0, events.begin || 0) || null },
    { name: 'STRM', icon: 'mdi-play-box-outline',
      state: events.strm ? ['观察到生成', 'success'] : ['暂无可归属生成证据', undefined], when: events.strm },
    { name: '刮削', icon: 'mdi-image-outline', state: ['未实现任务采集', undefined] },
    { name: '媒体库入库', icon: 'mdi-movie-open-outline', state: ['未实现任务采集', undefined] },
    ...(events.delete_intent ? [{ name: '助手源文件处理', icon: 'mdi-history',
      state: ['记录删除意图', 'warning'], when: events.delete_intent }] : []),
  ]
})
function errorText(cause) {
  return failure(cause, '读取 PT115 数据失败，请重试。')
}
async function load() {
  request?.abort()
  const controller = new AbortController()
  request = controller
  detailError.value = ''
  loading.value = true
  notice.value = ''
  error.value = ''
  try {
    const params = { page: page.value, page_size: pageSize }
    for (const [key, value] of Object.entries(filters.value)) if (value) params[key] = value
    const options = { signal: controller.signal, feedback: 'silent' }
    const [health, result] = await Promise.all([
      api.get(url('/status'), options),
      api.get(url('/overview'), { ...options, params }),
    ])
    if (request === controller) {
      status.value = health
      overview.value = result
      notice.value = '观察数据已刷新'
      if (page.value > 1 && !result.items.length) page.value = Math.max(1, Math.ceil(result.total / pageSize))
    }
  } catch (cause) {
    if (!controller.signal.aborted) error.value = errorText(cause)
  } finally {
    if (request === controller) loading.value = false
  }
}
async function loadDetail() {
  detailRequest?.abort()
  if (selected.value == null) {
    detailRequest = null
    detailLoading.value = false
    return
  }
  const controller = new AbortController()
  detailRequest = controller
  notice.value = ''
  detailLoading.value = true
  detailError.value = ''
  try {
    const result = await api.get(url(`/tasks/${selected.value}/files`), {
      signal: controller.signal, feedback: 'silent', params: { page: detailPage.value, page_size: pageSize },
    })
    if (detailRequest === controller) {
      detail.value = result
      notice.value = '文件明细已刷新'
    }
  } catch (cause) {
    if (!controller.signal.aborted) detailError.value = errorText(cause)
  } finally {
    if (detailRequest === controller) detailLoading.value = false
  }
}
function select(id) {
  if (id === selected.value) return
  detail.value = null
  detailPage.value = 1
  selected.value = id
}
function apply() {
  if (loading.value) return
  select(null)
  page.value = 1
  filters.value = { ...draft }
}
const taskPages = computed(() => Math.max(1, Math.ceil((overview.value?.total || 0) / pageSize)))
const detailPages = computed(() => Math.max(1, Math.ceil((detail.value?.total || 0) / pageSize)))
watch([() => props.pluginId, page, filters], load, { immediate: true })
watch([selected, detailPage], loadDetail)
watch(() => props.pluginId, () => { select(null); tab.value = 'library'; observeTab.value = 'dashboard'; screeningSegment.value = 'screening' })
onBeforeUnmount(() => {
  request?.abort()
  detailRequest?.abort()
  mobileQuery.removeEventListener('change', resize)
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
    <Feedback :error="detailError || error" :notice="notice" :pending="!!(loading || detailLoading)" />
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
        <v-tab value="observe" prepend-icon="mdi-eye-outline">辅助/观察</v-tab>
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
        <CoreScreeningTab :key="`scr-${pluginId}`" :api="props.api" :plugin-id="pluginId" @executed="onCoreExecuted" />
      </div>
      <CoreExecutionsTab v-if="screeningSegment === 'executions'" ref="executionsRef" :key="`exe-${pluginId}`" :api="props.api" :plugin-id="pluginId" />
    </template>
    <CoreConfigTab v-else-if="tab === 'config'" :key="`cfg-${pluginId}`" :api="props.api" :plugin-id="pluginId" />
    <PtAutomationTab v-else-if="tab === 'pt_auto'" :key="`pt-${pluginId}`" :api="props.api" :plugin-id="pluginId" />
    <template v-else>
      <v-tabs v-model="observeTab" density="compact" color="primary" aria-label="辅助观察子页签" class="pt115-sub-tabs mb-2">
        <v-tab value="dashboard" prepend-icon="mdi-view-dashboard-outline">总览</v-tab>
        <v-tab value="downloads" prepend-icon="mdi-download-outline">下载管理</v-tab>
        <v-tab value="logs" prepend-icon="mdi-text-box-search-outline">日志诊断</v-tab>
      </v-tabs>
      <LogEvidence v-if="observeTab === 'logs'" :api="props.api" :plugin-id="pluginId" :timezone="timezone" />
      <template v-else>
      <v-alert v-if="status?.configuration_error || status?.collector === 'source_unavailable' || status?.collector === 'storage_unavailable'"
               type="warning" variant="tonal" density="comfortable">
        {{ status.configuration_error || (status.collector === 'storage_unavailable' ? '插件数据库暂不可写' : '部分数据源暂不可用') }}
      </v-alert>
      <v-alert v-if="error" type="error" variant="tonal">
        {{ error }} <v-btn variant="text" size="small" @click="load">重试</v-btn>
      </v-alert>
      <v-skeleton-loader v-if="loading && !overview" type="article, actions" class="bg-transparent pt115-stage-placeholder" />
      <v-empty-state v-else-if="!error && !overview?.available" icon="mdi-database-outline"
                     headline="尚无观察数据" text="在插件配置中启用观察并选择所需数据源。" class="pt115-stage-placeholder" />
      <Dashboard v-if="observeTab === 'dashboard' && summary" :summary="summary" :coverage="overview.coverage" :global-upload="overview.global_upload" />
      <template v-if="observeTab === 'downloads'">
        <v-card variant="outlined">
          <v-card-text>
            <v-form class="filters" @submit.prevent="apply">
              <v-text-field v-model="draft.resource" label="影视名称或资源 ID" maxlength="256" hide-details />
              <v-text-field v-model="draft.site" label="站点名称" maxlength="256" hide-details />
              <v-select v-model="draft.result" label="上传结果" :items="choice" clearable hide-details />
              <v-text-field v-model="draft.from_day" label="起始日期" type="date" hide-details />
              <v-text-field v-model="draft.to_day" label="结束日期" type="date" hide-details />
              <v-btn color="primary" type="submit" prepend-icon="mdi-magnify" :loading="loading">查询</v-btn>
              <small>业务日期使用 {{ timezone }}</small>
            </v-form>
          </v-card-text>
        </v-card>
        <v-card v-if="overview?.available" variant="outlined">
          <v-card-title>下载任务 <span class="subtle-count">{{ overview.total }} 项</span></v-card-title>
          <v-empty-state v-if="!overview.items.length" icon="mdi-movie-search-outline" headline="没有符合条件的任务" />
          <v-data-table-server v-else-if="!mobile" class="tasks-table" :headers="headers" :items="overview.items"
             :items-length="overview.total" :page="page" :items-per-page="pageSize" :loading="loading" hide-default-footer>
            <template #item.title="{ item }">
              <div class="media-cell">
                <v-avatar rounded="lg" :size="45" color="surface-variant">
                  <v-img v-if="item.media?.poster" :src="item.media.poster" cover>
                    <template #error><v-icon icon="mdi-movie-open-outline" /></template>
                  </v-img>
                  <v-icon v-else icon="mdi-movie-open-outline" />
                </v-avatar>
                <div class="media-copy">
                  <strong>{{ item.media?.title || item.title || item.info_hash }}</strong>
                  <small v-if="item.media?.original_title">{{ item.media.original_title }}</small>
                  <small>{{ [item.media?.year, item.media?.resolution_hint, item.media?.codec_hint].filter(Boolean).join(' · ') || '版本信息未识别' }}</small>
                </div>
              </div>
            </template>
            <template #item.downloader="{ item }">
              <strong>{{ item.downloader }}</strong><small>{{ item.site_name || '站点未知' }}</small>
            </template>
            <template #item.total_bytes="{ item }">
              <strong><ByteValue :value="item.total_bytes" /></strong>
              <small>已完成 <ByteValue :value="item.completed_bytes" /></small>
              <v-progress-linear v-if="progress(item) !== null" :model-value="progress(item)" height="4" rounded color="primary" bg-color="on-surface" :bg-opacity=".12" />
            </template>
            <template #item.status="{ item }">
              <div class="label-stack">
                <v-chip size="small" :color="(downloads[item.status] || downloads.UNKNOWN)[1]" variant="tonal">
                  {{ (downloads[item.status] || downloads.UNKNOWN)[0] }}
                </v-chip>
                <v-chip size="small" :color="uploadDisplay(item, isObservingUpload, true)[1]" variant="outlined">
                  {{ uploadDisplay(item, isObservingUpload, true)[0] }}
                </v-chip>
              </div>
            </template>
            <template #item.detail="{ item }">
              <v-btn variant="text" size="small" @click="select(item.id)">文件详情</v-btn>
            </template>
          </v-data-table-server>
          <div v-else class="mobile-items">
            <v-card v-for="item in overview.items" :key="item.id" variant="tonal">
              <v-card-text class="mobile-task">
                <div class="media-cell">
                  <v-avatar rounded="lg" color="surface-variant">
                    <v-img v-if="item.media?.poster" :src="item.media.poster" cover />
                    <v-icon v-else icon="mdi-movie-open-outline" />
                  </v-avatar>
                  <div class="media-copy">
                    <strong>{{ item.media?.title || item.title || item.info_hash }}</strong>
                    <small v-if="item.media?.original_title">{{ item.media.original_title }}</small>
                    <small>{{ [item.media?.year, item.media?.resolution_hint, item.media?.codec_hint].filter(Boolean).join(' · ') || '版本信息未识别' }}</small>
                  </div>
                </div>
                <div class="mobile-facts">
                  <span>{{ item.downloader }} · {{ item.site_name || '站点未知' }}</span>
                  <ByteValue :value="item.total_bytes" />
                </div>
                <v-progress-linear v-if="progress(item) !== null" :model-value="progress(item)" rounded height="4" color="primary" bg-color="on-surface" :bg-opacity=".12" />
                <div class="mobile-facts">
                  <v-chip size="small" variant="outlined">{{ uploadDisplay(item, isObservingUpload, true)[0] }}</v-chip>
                  <v-btn size="small" variant="text" @click="select(item.id)">文件详情</v-btn>
                </div>
              </v-card-text>
            </v-card>
          </div>
          <v-pagination v-if="taskPages > 1" v-model="page" :length="taskPages" :total-visible="mobile ? 3 : 7"
                        density="comfortable" aria-label="下载任务分页" />
        </v-card>
        <v-card v-if="selected !== null" variant="outlined" :aria-busy="detailLoading">
          <v-card-title class="detail-title">
            <span>{{ detail?.task.media?.title || detail?.task.title || '文件详情' }}</span>
            <v-btn icon="mdi-close" variant="text" size="small" aria-label="关闭任务文件" @click="select(null)" />
          </v-card-title>
          <v-alert v-if="detailError" type="error" variant="tonal">{{ detailError }} <v-btn variant="text" @click="loadDetail">重试</v-btn></v-alert>
          <v-progress-linear v-if="detailLoading" indeterminate aria-label="加载任务文件" />
          <template v-if="detail">
            <div class="lifecycle" aria-label="资源生命周期">
              <div v-for="stage in lifecycle" :key="stage.name">
                <v-icon :icon="stage.icon" :color="stage.state[1]" />
                <div><strong>{{ stage.name }}</strong><small>{{ stage.state[0] }}</small><small v-if="stage.when">{{ asDate(stage.when, timezone) }}</small></div>
              </div>
            </div>
            <v-empty-state v-if="!detail.total" icon="mdi-file-search-outline" headline="暂无文件清单" />
            <v-data-table-server v-else-if="!mobile" class="file-table" :headers="fileHeaders" :items="detail.items"
                 :items-length="detail.total" :items-per-page="pageSize" :page="detailPage" hide-default-footer>
              <template #item.name="{ item }"><span class="file-name">{{ item.name }}</span></template>
              <template #item.role="{ item }">{{ roles[item.role] || '其他附属文件' }}</template>
              <template #item.size="{ item }"><ByteValue :value="item.size" /></template>
              <template #item.upload_result="{ item }">
                <v-chip size="small" variant="tonal" :color="uploadDisplay(item, isObservingUpload)[1]">{{ uploadDisplay(item, isObservingUpload)[0] }}</v-chip>
                <small v-if="modes[item.upload_mode]">{{ modes[item.upload_mode] }}</small>
                <small v-else-if="item.upload_mode_reason">方式未知 · 缺少逐次上传标识</small>
              </template>
            </v-data-table-server>
            <v-list v-else density="compact">
              <v-list-item v-for="item in detail.items" :key="item.file_key">
                <div class="file-name">{{ item.name }}</div>
                <small>{{ roles[item.role] || '附属文件' }} · <ByteValue :value="item.size" /> · {{ uploadDisplay(item, isObservingUpload)[0] }}</small>
                <small v-if="item.upload_mode_reason">方式未知 · 缺少逐次上传标识</small>
              </v-list-item>
            </v-list>
            <v-pagination v-if="detailPages > 1" v-model="detailPage" :length="detailPages"
                          :total-visible="mobile ? 3 : 7" density="comfortable" aria-label="文件分页" />
          </template>
        </v-card>
      </template>
      </template>
    </template>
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

<style scoped>
.filters { display:grid; grid-template-columns:repeat(auto-fit,minmax(8.7rem,1fr)); gap:.65rem; align-items:center; }
.filters small { opacity:.76; }
.media-cell { display:flex; align-items:center; gap:10px; padding:.45rem 0; min-width:0; }
.media-copy { display:grid; gap:.2rem; min-width:0; overflow-wrap:anywhere; }
small { opacity:.8; display:block; line-height:1.45; }
.label-stack { display:grid; justify-items:start; gap:.25rem; padding:.3rem 0; }
.subtle-count { opacity:.72; margin-left:.4rem; font-size:.8rem; }
.detail-title { display:flex; align-items:center; justify-content:space-between; }
.lifecycle { display:grid; grid-template-columns:repeat(auto-fit,minmax(8.5rem,1fr)); gap:.7rem; padding:1rem; }
.lifecycle>div { display:flex; align-items:flex-start; gap:.55rem; padding:.65rem; border-radius:.6rem; background:rgba(var(--v-theme-on-surface),.045); }
.lifecycle small { display:block; }
.file-name { white-space:normal; overflow-wrap:anywhere; word-break:break-word; }
.mobile-items,.mobile-task { display:grid; gap:.6rem; }
.mobile-items { padding:.65rem; }
.mobile-facts { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:.45rem; }
.tasks-table :deep(.v-table__wrapper table), .file-table :deep(.v-table__wrapper table) { min-width:42rem; }
</style>
