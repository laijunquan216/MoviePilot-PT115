<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { apiFor, failure } from './feedback.js'
import { pollPtJob } from './ptJobPoll.js'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const api = apiFor(props)
const url = path => `plugin/${props.pluginId}${path}`

const loading = ref(false)
const importing = ref(false)
const ticking = ref(false)
const toggling = ref(false)
const error = ref('')
const notice = ref('')
const jobMessage = ref('')
const settingsOpen = ref(false)
const savingSettings = ref(false)

const statusFilter = ref('')
const page = ref(1)
const pageSize = 20
const manualMediaType = ref('movie')
const manualText = ref('')
const queueData = ref({ items: [], total: 0, total_pages: 0, status_counts: {}, backpressure: {} })
const scheduleCfg = reactive({ min_free_disk_gb: 150, max_concurrent_downloads: 5, max_inflight_tasks: 10, batch_submit_size: 3 })

const bp = computed(() => queueData.value?.backpressure || {})
const items = computed(() => queueData.value?.items || [])
const counts = computed(() => queueData.value?.status_counts || {})
const diskClass = computed(() => {
  const free = Number(bp.value.disk_free_gb || 0)
  const line = Number(bp.value.min_free_disk_gb ?? 150)
  if (bp.value.disk_ok === false || free < line) return 'text-error'
  if (free < line * 1.1) return 'text-warning'
  return 'text-success'
})

const statusMeta = {
  '': ['全部', 'primary'],
  QUEUED: ['排队待下', 'info'],
  SUBMITTED: ['已提交追片', 'success'],
  SKIPPED: ['已有已跳过', 'secondary'],
  FAILED: ['提交失败', 'error'],
}

async function loadQueue() {
  loading.value = true
  error.value = ''
  try {
    const [res, configRes] = await Promise.all([
      api.get(url('/pt/schedule/queue'), {
        params: { status: statusFilter.value, page: page.value, page_size: pageSize },
        feedback: 'silent',
      }),
      api.get(url('/pt/config'), { feedback: 'silent' }),
    ])
    queueData.value = res || { items: [], total: 0, total_pages: 0, status_counts: {}, backpressure: {} }
    if (configRes?.config) Object.assign(scheduleCfg, configRes.config)
  } catch (err) {
    error.value = failure(err, '读取自动追片队列失败')
  } finally {
    loading.value = false
  }
}

async function saveScheduleSettings() {
  savingSettings.value = true
  error.value = ''
  notice.value = ''
  try {
    await api.post(url('/pt/config'), {
      min_free_disk_gb: scheduleCfg.min_free_disk_gb,
      max_concurrent_downloads: scheduleCfg.max_concurrent_downloads,
      max_inflight_tasks: scheduleCfg.max_inflight_tasks,
      batch_submit_size: scheduleCfg.batch_submit_size,
    }, { feedback: 'silent' })
    notice.value = '自动追片的空间保护线和并发参数已保存'
    await loadQueue()
  } catch (err) {
    error.value = failure(err, '保存自动追片设置失败')
  } finally {
    savingSettings.value = false
  }
}

async function toggleScheduler(enabled, paused) {
  toggling.value = true
  error.value = ''
  notice.value = ''
  try {
    const res = await api.post(url('/pt/schedule/toggle'), {
      schedule_enabled: enabled,
      schedule_paused: paused,
    }, { feedback: 'silent' })
    notice.value = res?.schedule_enabled && !res?.schedule_paused ? '自动追片已开启，将按硬盘与队列余量分批提交' : '自动追片已暂停'
    await loadQueue()
  } catch (err) {
    error.value = failure(err, '切换自动追片状态失败')
  } finally {
    toggling.value = false
  }
}

async function importDouban(source) {
  importing.value = true
  error.value = ''
  notice.value = ''
  jobMessage.value = '正在后台拉取豆瓣高分片单并自动排除 115 已有影片…'
  try {
    const requestedCount = source === 'douban_top250' ? 250 : 100
    const start = await api.post(url('/pt/schedule/import'), { source, page: 1, count: requestedCount, async_mode: true }, { feedback: 'silent' })
    const job = start?.job_id
      ? await pollPtJob(api, props.pluginId, start.job_id, p => { jobMessage.value = p?.message || '片单导入去重中…' })
      : { result: start, progress: {} }
    const res = job?.result || start || {}
    notice.value = `片单导入完成：新增排队 ${res?.imported ?? 0} 部，115 已有跳过 ${res?.skipped_in_library ?? 0} 部，已在订阅跳过 ${res?.skipped_subscribed ?? 0} 部`
    await loadQueue()
  } catch (err) {
    error.value = failure(err, '导入豆瓣片单失败')
  } finally {
    importing.value = false
    jobMessage.value = ''
  }
}

async function importManual() {
  const lines = manualText.value.split(/\r?\n/).map(s => s.trim()).filter(Boolean)
  if (!lines.length) {
    error.value = '请先输入至少一行 TMDB ID（例如：278,肖申克的救赎,1994）'
    return
  }
  const parsed = lines.map(line => {
    const parts = line.split(/[,，\t]+/).map(s => s.trim())
    return {
      source: 'manual',
      media_type: manualMediaType.value,
      tmdb_id: parts[0],
      title: parts[1] || `TMDB-${parts[0]}`,
      year: parts[2] && /^\d{4}$/.test(parts[2]) ? Number(parts[2]) : null,
    }
  })
  importing.value = true
  error.value = ''
  notice.value = ''
  try {
    const res = await api.post(url('/pt/schedule/import'), { source: 'manual', items: parsed }, { feedback: 'silent' })
    notice.value = `批量加入完成：新增排队 ${res?.imported ?? 0} 部，已有跳过 ${(res?.skipped_in_library ?? 0) + (res?.skipped_subscribed ?? 0)} 部`
    manualText.value = ''
    await loadQueue()
  } catch (err) {
    error.value = failure(err, '手动加入片单失败')
  } finally {
    importing.value = false
  }
}

async function runTick() {
  ticking.value = true
  error.value = ''
  notice.value = ''
  jobMessage.value = '正在检查硬盘与下载余量并提交下一批订阅…'
  try {
    const start = await api.post(url('/pt/schedule/tick'), { async_mode: true }, { feedback: 'silent' })
    const job = start?.job_id
      ? await pollPtJob(api, props.pluginId, start.job_id, p => { jobMessage.value = p?.message || '分批追片中…' })
      : { result: start, progress: {} }
    const res = job?.result || start || {}
    if (res?.blocked) {
      notice.value = `暂未提交：${(res.reasons || []).join('；')}`
    } else {
      notice.value = `本轮追片完成：成功提交订阅 ${res?.submitted ?? 0} 部，已有跳过 ${res?.skipped ?? 0} 部`
    }
    await loadQueue()
  } catch (err) {
    error.value = failure(err, '手动追片失败')
  } finally {
    ticking.value = false
    jobMessage.value = ''
  }
}

async function removeItem(id) {
  try {
    await api.post(url(`/pt/schedule/queue/${id}/remove`), {}, { feedback: 'silent' })
    await loadQueue()
  } catch (err) {
    error.value = failure(err, '移除条目失败')
  }
}

function selectStatus(st) {
  statusFilter.value = st
  page.value = 1
  loadQueue()
}

function changePage(next) {
  page.value = Number(next) || 1
  loadQueue()
}

onMounted(loadQueue)
</script>

<template>
  <div class="pt-schedule-root pt-card-root">
    <v-alert v-if="error" type="error" variant="tonal" closable class="mb-3" @click:close="error = ''">{{ error }}</v-alert>
    <v-alert v-if="notice" type="success" variant="tonal" closable class="mb-3" @click:close="notice = ''">{{ notice }}</v-alert>
    <v-alert v-if="jobMessage" type="info" variant="tonal" class="mb-3">
      <div class="d-flex align-center ga-2">
        <v-progress-circular indeterminate size="18" width="2" color="primary" />
        <span class="pt-wrap-text">{{ jobMessage }}</span>
      </div>
    </v-alert>

    <!-- 四项安全水位 KPI -->
    <v-row dense class="mb-3">
      <v-col cols="12" sm="6" md="3">
        <v-card variant="outlined" rounded="lg" class="pa-3 h-100">
          <div class="pt115-kpi-label">下载盘剩余空间</div>
          <div class="pt115-kpi-value mt-1" :class="diskClass">
            {{ Number(bp.disk_free_gb || 0).toFixed(1) }} GB
          </div>
          <div class="pt115-meta-text text-medium-emphasis mt-1">
            保护线 ≥ {{ bp.min_free_disk_gb ?? 150 }} GB · 所在存储卷 {{ bp.disk_monitor_path || '/' }}（按整个卷统计）
          </div>
        </v-card>
      </v-col>
      <v-col cols="12" sm="6" md="3">
        <v-card variant="outlined" rounded="lg" class="pa-3 h-100">
          <div class="pt115-kpi-label">正在下载数</div>
          <div class="pt115-kpi-value mt-1" :class="bp.concurrency_ok === false ? 'text-warning' : ''">
            {{ bp.active_downloads ?? 0 }} / {{ bp.max_concurrent_downloads ?? 5 }}
          </div>
          <div class="pt115-meta-text text-medium-emphasis mt-1">上限 {{ bp.max_concurrent_downloads ?? 5 }} 个并发</div>
        </v-card>
      </v-col>
      <v-col cols="12" sm="6" md="3">
        <v-card variant="outlined" rounded="lg" class="pa-3 h-100">
          <div class="pt115-kpi-label">处理中活跃任务</div>
          <div class="pt115-kpi-value mt-1" :class="bp.inflight_ok === false ? 'text-warning' : ''">
            {{ bp.inflight_tasks ?? 0 }} / {{ bp.max_inflight_tasks ?? 10 }}
          </div>
          <div class="pt115-meta-text text-medium-emphasis mt-1">仅计下载/整理/上传中（不含老保种）</div>
        </v-card>
      </v-col>
      <v-col cols="12" sm="6" md="3">
        <v-card variant="outlined" rounded="lg" class="pa-3 h-100">
          <div class="pt115-kpi-label">近 30 天下载消耗</div>
          <div class="pt115-kpi-value mt-1" :class="bp.budget_ok === false ? 'text-error' : ''">
            {{ Number(bp.monthly_pt_usage_gb || 0).toFixed(1) }} GB
          </div>
          <div class="pt115-meta-text text-medium-emphasis mt-1">
            {{ bp.pt_monthly_budget_gb > 0 ? `月度上限 ${bp.pt_monthly_budget_gb} GB` : '未设月度上限' }}
          </div>
        </v-card>
      </v-col>
    </v-row>

    <!-- 总控开关 -->
    <v-card variant="outlined" rounded="lg" class="pa-3 mb-3">
      <div class="d-flex flex-wrap align-center justify-space-between ga-2">
        <div class="d-flex flex-wrap align-center ga-2">
          <v-chip :color="bp.schedule_enabled && !bp.schedule_paused ? 'success' : 'warning'" variant="flat">
            {{ bp.schedule_enabled && !bp.schedule_paused ? '自动追片运行中' : '自动追片已暂停' }}
          </v-chip>
          <span v-if="bp.block_reasons?.length" class="pt115-meta-text text-error">
            暂停保护中：{{ bp.block_reasons.join('；') }}
          </span>
        </div>
        <div class="d-flex flex-wrap ga-2">
          <v-btn
            v-if="!bp.schedule_enabled || bp.schedule_paused"
            color="success"
            variant="flat"
            prepend-icon="mdi-play"
            class="pt115-action-btn"
            :loading="toggling"
            title="开启后持续按设置调度队列" @click="toggleScheduler(true, false)"
          >开启自动追片</v-btn>
          <v-btn
            v-else
            color="warning"
            variant="flat"
            prepend-icon="mdi-pause"
            class="pt115-action-btn"
            :loading="toggling"
            @click="toggleScheduler(true, true)"
          >一键暂停</v-btn>
          <v-btn color="primary" variant="tonal" prepend-icon="mdi-skip-next-circle-outline" class="pt115-action-btn" :loading="ticking" title="只执行一次调度" @click="runTick">
            立即提交一批
          </v-btn>
          <v-btn variant="outlined" prepend-icon="mdi-refresh" class="pt115-action-btn" :loading="loading" title="只重新读取状态，不会提交下载" @click="loadQueue">刷新</v-btn>
          <v-btn variant="tonal" color="primary" :prepend-icon="settingsOpen ? 'mdi-chevron-up' : 'mdi-tune'" class="pt115-action-btn" @click="settingsOpen = !settingsOpen">
            {{ settingsOpen ? '收起追片设置' : '追片设置' }}
          </v-btn>
        </div>
      </div>
    </v-card>

    <v-expand-transition>
      <v-card v-if="settingsOpen" variant="outlined" rounded="lg" class="pa-4 mb-3">
        <div class="text-subtitle-1 font-weight-bold mb-1">自动追片设置</div>
        <div class="pt115-meta-text text-medium-emphasis mb-3">剩余空间按下载目录所在的整个存储卷统计。并发数控制同时下载数量，批量数控制每轮最多提交数量。</div>
        <v-row dense>
          <v-col cols="12" sm="6" md="3"><v-text-field v-model.number="scheduleCfg.min_free_disk_gb" type="number" min="1" label="最低剩余保护线（GB）" variant="outlined" density="comfortable" hide-details /></v-col>
          <v-col cols="12" sm="6" md="3"><v-text-field v-model.number="scheduleCfg.max_concurrent_downloads" type="number" min="1" max="50" label="同时下载上限" variant="outlined" density="comfortable" hide-details /></v-col>
          <v-col cols="12" sm="6" md="3"><v-text-field v-model.number="scheduleCfg.max_inflight_tasks" type="number" min="1" max="200" label="处理中任务上限" variant="outlined" density="comfortable" hide-details /></v-col>
          <v-col cols="12" sm="6" md="3"><v-text-field v-model.number="scheduleCfg.batch_submit_size" type="number" min="1" max="20" label="每轮最多提交数" variant="outlined" density="comfortable" hide-details /></v-col>
        </v-row>
        <div class="d-flex justify-end mt-3"><v-btn color="primary" prepend-icon="mdi-content-save" :loading="savingSettings" @click="saveScheduleSettings">保存追片设置</v-btn></div>
      </v-card>
    </v-expand-transition>

    <!-- 片单导入 -->
    <v-card variant="outlined" rounded="lg" class="pa-3 mb-3">
      <div class="pt115-section-title mb-2">
        <span class="pt115-icon-badge pt115-icon-badge--pink"><v-icon size="16" icon="mdi-movie-search-outline" /></span>
        <span>添加想看的片单（自动跳过 115 已有和已订阅影片）</span>
      </div>
      <div class="d-flex flex-wrap ga-2 mb-3">
        <v-btn color="primary" variant="tonal" prepend-icon="mdi-movie-star-outline" class="pt115-action-btn" :loading="importing" @click="importDouban('douban_top250')">
          导入豆瓣电影 Top250
        </v-btn>
        <v-btn color="secondary" variant="tonal" prepend-icon="mdi-television-classic" class="pt115-action-btn" :loading="importing" @click="importDouban('douban_tv_hot')">
          导入豆瓣热门剧集
        </v-btn>
      </div>
      <v-row dense align="stretch" class="schedule-add-row">
        <v-col cols="12" sm="3">
          <v-select
            v-model="manualMediaType"
            :items="[{ title: '电影', value: 'movie' }, { title: '电视剧', value: 'tv' }]"
            label="类型"
            variant="outlined"
            density="comfortable"
            hide-details
          />
        </v-col>
        <v-col cols="12" sm="7">
          <v-textarea
            v-model="manualText"
            rows="2"
            variant="outlined"
            density="comfortable"
            label="手动添加 TMDB ID（每行一部，如：278,肖申克的救赎,1994）"
            hide-details
          />
        </v-col>
        <v-col cols="12" sm="2">
          <v-btn block color="primary" variant="flat" class="pt115-action-btn h-100" :loading="importing" @click="importManual">加入片单</v-btn>
        </v-col>
      </v-row>
    </v-card>

    <!-- 队列列表 -->
    <div class="d-flex flex-wrap ga-2 mb-3">
      <v-btn
        v-for="([label, color], key) in statusMeta"
        :key="key"
        :color="statusFilter === key ? color : 'default'"
        :variant="statusFilter === key ? 'flat' : 'tonal'"
        rounded="pill"
        class="pt115-pill-btn"
        @click="selectStatus(key)"
      >
        {{ label }}
        <span v-if="key === ''" class="ml-1">({{ queueData.total || 0 }})</span>
        <span v-else-if="counts[key] && !(key === 'QUEUED' && counts[key] === (queueData.total || 0))" class="ml-1">({{ counts[key] }})</span>
      </v-btn>
    </div>

    <v-card v-if="!items.length && loading" variant="outlined" rounded="lg" class="pa-5 pt115-stage-placeholder">
      <v-skeleton-loader type="list-item-two-line, list-item-two-line" class="bg-transparent" />
    </v-card>
    <v-card v-else-if="!items.length" variant="outlined" rounded="lg" class="pa-8 text-center text-medium-emphasis pt115-stage-placeholder">
      当前分类下暂无片单条目。
    </v-card>
    <div v-else class="d-flex flex-column ga-2">
      <v-card v-for="item in items" :key="item.id" variant="outlined" rounded="lg" class="pa-3">
        <div class="d-flex flex-wrap align-center justify-space-between ga-2">
          <div class="d-flex flex-wrap align-center ga-2" style="min-width: 0;">
            <v-chip :color="(statusMeta[item.status] || ['', 'secondary'])[1]" size="small" variant="flat">
              {{ (statusMeta[item.status] || [item.status])[0] }}
            </v-chip>
            <strong class="text-body-1 pt-wrap-text">{{ item.title }}</strong>
            <v-chip v-if="item.year" size="small" variant="tonal">{{ item.year }}</v-chip>
            <v-chip size="small" variant="outlined">{{ item.media_type === 'tv' ? '剧集' : '电影' }} · TMDB {{ item.tmdb_id }}</v-chip>
            <v-chip v-if="item.rating" size="small" color="amber" variant="tonal">★ {{ item.rating }}</v-chip>
          </div>
          <v-btn size="small" variant="text" color="error" icon="mdi-delete-outline" @click="removeItem(item.id)" />
        </div>
        <div v-if="item.skip_reason" class="pt115-meta-text text-medium-emphasis mt-1">
          说明：{{ item.skip_reason }}
        </div>
      </v-card>
    </div>
    <v-pagination
      v-if="queueData.total_pages > 1"
      :model-value="page"
      :length="queueData.total_pages"
      :total-visible="7"
      class="mt-4"
      @update:model-value="changePage"
    />
  </div>
</template>

<style scoped>
.schedule-add-row :deep(.v-field) { min-height: 100%; }
.schedule-add-row :deep(textarea) { line-height: 1.45; }
</style>
