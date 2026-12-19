<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import Feedback from './Feedback.vue'
import { failure, request } from './feedback.js'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const loading = ref(false)
const scanning = ref(false)
const feedback = ref(null)
const activeJob = ref(null)
const mediaType = ref('')
const query = ref('')
const grouped = ref(true)
const page = ref(1)
const pageSize = ref(50)
const total = ref(0)
const totalPages = ref(0)
const totalMovies = ref(0)
const totalEpisodes = ref(0)
const totalWorks = ref(0)
const items = ref([])
const expandedSeries = ref({})

let pollTimer = null
const base = computed(() => `plugin/${props.pluginId}`)

const jobProgress = computed(() => activeJob.value?.progress || {})
const jobStatusLabel = computed(() => {
  const status = activeJob.value?.status
  if (status === 'running') return '后台运行中'
  if (status === 'done') return '已完成'
  if (status === 'failed') return '执行失败'
  if (status === 'cancelled') return '已取消'
  return ''
})
const failedDirs = computed(() => {
  const dirs = activeJob.value?.result?.scan?.failed_dirs
  return Array.isArray(dirs) ? dirs : []
})

function stopPolling() {
  if (pollTimer !== null) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

function toggleSeries(workKey) {
  expandedSeries.value = {
    ...expandedSeries.value,
    [workKey]: !expandedSeries.value[workKey],
  }
}

async function loadLedger(resetPage = false) {
  if (resetPage) page.value = 1
  loading.value = true
  try {
    const params = {
      page: page.value,
      page_size: pageSize.value,
      grouped: grouped.value,
    }
    if (mediaType.value) params.media_type = mediaType.value
    if (query.value.trim()) params.query = query.value.trim()
    const data = await request(props.api.get(`${base.value}/core/library`, { params }))
    total.value = Number(data.total || 0)
    totalPages.value = Number(data.total_pages || 0)
    totalMovies.value = Number(data.total_movies || 0)
    totalEpisodes.value = Number(data.total_episodes || 0)
    totalWorks.value = Number(data.total_works || 0)
    items.value = Array.isArray(data.items) ? data.items : []
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '加载 115 资源库账本') }
  } finally {
    loading.value = false
  }
}

function goPage(nextPage) {
  const target = Math.max(1, Math.min(nextPage, Math.max(1, totalPages.value)))
  if (target === page.value) return
  page.value = target
  loadLedger(false)
}

function applyFinishedJob(job) {
  scanning.value = false
  stopPolling()
  if (!job) return
  if (job.status === 'failed') {
    feedback.value = { type: 'error', text: `资源库扫描失败：${job.error || '未知错误'}` }
    return
  }
  if (job.status === 'cancelled') {
    feedback.value = { type: 'warning', text: job.error || '资源库扫描任务已取消' }
    return
  }
  const res = job.result || {}
  const scan = res.scan || {}
  const failed = Array.isArray(scan.failed_dirs) ? scan.failed_dirs : []
  if (Number(scan.video_files || 0) === 0) {
    feedback.value = {
      type: 'warning',
      text: scan.reason || `已扫描 ${scan.scanned_dirs || 0} 个目录，未发现可入账本的视频文件。`,
    }
  } else if (failed.length > 0) {
    feedback.value = {
      type: 'warning',
      text: `扫描完成（但有 ${failed.length} 个目录经重试后仍读取失败）：已扫 ${scan.scanned_dirs || 0} 目录、发现 ${scan.video_files || 0} 视频、入账本 ${res.indexed || 0} 条记录。未扫目录：${failed.slice(0, 5).join('、')}`,
    }
  } else {
    feedback.value = {
      type: 'success',
      text: `实时扫描完成：已扫 ${scan.scanned_dirs || 0} 个目录、发现 ${scan.video_files || 0} 个视频，已入账本 ${res.indexed || 0} 条记录（未识别 ${res.unrecognized || 0}）。`,
    }
  }
}

async function pollJob(jobId) {
  stopPolling()
  try {
    const job = await request(props.api.get(`${base.value}/core/jobs/${encodeURIComponent(jobId)}`))
    activeJob.value = job
    if (job.status === 'running') {
      scanning.value = true
      pollTimer = setTimeout(() => pollJob(jobId), 2000)
      return
    }
    applyFinishedJob(job)
    await loadLedger(true)
  } catch (error) {
    scanning.value = false
    stopPolling()
    feedback.value = { type: 'error', text: failure(error, '查询资源库扫描进度') }
  }
}

async function restoreLatestJob() {
  try {
    const data = await request(props.api.get(`${base.value}/core/jobs/latest`, { params: { kind: 'library_scan' } }))
    const job = data?.job || null
    if (!job) return
    activeJob.value = job
    if (job.status === 'running') {
      scanning.value = true
      pollTimer = setTimeout(() => pollJob(job.job_id), 2000)
    } else if (job.status === 'failed') {
      feedback.value = { type: 'error', text: `上次资源库扫描失败：${job.error || '未知错误'}` }
    }
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '恢复资源库扫描状态') }
  }
}

async function scanLibrary() {
  scanning.value = true
  feedback.value = null
  try {
    const job = await request(props.api.post(`${base.value}/core/library/scan`, {}))
    activeJob.value = job
    if (job.already_running) {
      feedback.value = { type: 'info', text: '已有资源库扫描任务在后台运行，已自动续接实时进度。' }
    }
    if (job.status === 'running' && job.job_id) {
      pollTimer = setTimeout(() => pollJob(job.job_id), 2000)
    } else {
      applyFinishedJob(job)
      await loadLedger(true)
    }
  } catch (error) {
    scanning.value = false
    feedback.value = { type: 'error', text: failure(error, '启动 115 资源库扫描') }
  }
}

onMounted(async () => {
  await loadLedger(false)
  await restoreLatestJob()
})

onUnmounted(stopPolling)
</script>

<template>
  <v-card variant="outlined" class="pa-4">
    <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
      <div>
        <h2 class="text-h6">115 资源库清单（账本）</h2>
        <p class="text-body-2 text-medium-emphasis mb-0">
          共 {{ totalWorks }} 部作品（电影 {{ totalMovies }} 部，剧集/动漫/综艺 {{ totalEpisodes }} 集），支持按作品折叠汇总与完整分页浏览。
        </p>
      </div>
      <div class="d-flex flex-wrap ga-2">
        <v-btn size="small" color="primary" prepend-icon="mdi-cloud-sync-outline" :loading="scanning" @click="scanLibrary">
          一键扫描 115 资源库入账本
        </v-btn>
        <v-btn size="small" variant="tonal" :loading="loading" @click="loadLedger(false)">刷新账本</v-btn>
      </div>
    </div>

    <div v-if="activeJob && (scanning || activeJob.status === 'running')" class="mb-3">
      <v-progress-linear indeterminate color="primary" class="mb-2" />
      <div class="d-flex flex-wrap align-center ga-2 mb-1">
        <v-chip size="x-small" color="primary" variant="tonal">{{ jobStatusLabel }}</v-chip>
        <v-chip size="x-small" variant="outlined">已扫目录 {{ jobProgress.scanned_dirs || 0 }}</v-chip>
        <v-chip size="x-small" variant="outlined">发现视频 {{ jobProgress.video_files || 0 }}</v-chip>
        <v-chip size="x-small" variant="outlined">已识别 {{ jobProgress.recognized || 0 }}</v-chip>
      </div>
      <p class="text-caption text-medium-emphasis mb-0">{{ jobProgress.message || '后台正在递归扫描 115 资源库并识别入账本（每 2 秒刷新进度）…' }}</p>
    </div>

    <Feedback v-if="feedback" :type="feedback.type" :text="feedback.text" class="mb-3" />

    <div v-if="activeJob && activeJob.status === 'done'" class="d-flex flex-wrap ga-2 mb-3">
      <v-chip size="x-small" color="success" variant="tonal">最近任务：{{ jobStatusLabel }}</v-chip>
      <v-chip size="x-small" variant="outlined">已扫目录 {{ jobProgress.scanned_dirs || 0 }}</v-chip>
      <v-chip size="x-small" variant="outlined">发现视频 {{ jobProgress.video_files || 0 }}</v-chip>
      <v-chip size="x-small" variant="outlined">已识别 {{ jobProgress.recognized || 0 }}</v-chip>
      <v-chip v-if="failedDirs.length" size="x-small" color="warning" variant="tonal">未扫目录 {{ failedDirs.length }}</v-chip>
    </div>

    <div class="d-flex flex-wrap align-center ga-2 mb-3">
      <v-btn size="x-small" :variant="mediaType === '' ? 'flat' : 'outlined'" @click="mediaType = ''; loadLedger(true)">全部</v-btn>
      <v-btn size="x-small" :variant="mediaType === 'movie' ? 'flat' : 'outlined'" @click="mediaType = 'movie'; loadLedger(true)">电影</v-btn>
      <v-btn size="x-small" :variant="mediaType === 'tv' ? 'flat' : 'outlined'" @click="mediaType = 'tv'; loadLedger(true)">剧集 / 动漫 / 综艺</v-btn>
      <v-btn
        size="x-small"
        :variant="grouped ? 'flat' : 'outlined'"
        color="secondary"
        @click="grouped = !grouped; loadLedger(true)"
      >
        {{ grouped ? '剧集按作品折叠' : '平铺全部剧集' }}
      </v-btn>
      <v-text-field
        v-model="query"
        label="片名 / TMDB ID / 路径"
        density="compact"
        variant="outlined"
        hide-details
        style="min-width: 200px"
        @keyup.enter="loadLedger(true)"
      />
    </div>

    <v-table v-if="items.length" density="compact">
      <thead>
        <tr>
          <th>作品</th>
          <th>命中档位</th>
          <th>STRM 状态</th>
          <th>云端路径</th>
        </tr>
      </thead>
      <tbody>
        <template v-for="row in items" :key="row.work_key">
          <tr>
            <td>
              <div class="d-flex align-center ga-1">
                <v-btn
                  v-if="row.is_series_group"
                  size="x-small"
                  variant="text"
                  :icon="expandedSeries[row.work_key] ? 'mdi-chevron-down' : 'mdi-chevron-right'"
                  @click="toggleSeries(row.work_key)"
                />
                <div>
                  <div class="font-weight-medium">
                    {{ row.title }} <span v-if="row.year">({{ row.year }})</span>
                    <v-chip v-if="row.is_series_group" size="x-small" color="info" variant="tonal" class="ml-1">
                      共 {{ row.episode_count }} 集
                    </v-chip>
                  </div>
                  <div class="text-caption text-medium-emphasis">{{ row.work_key }}</div>
                </div>
              </div>
            </td>
            <td><v-chip size="x-small" variant="tonal">{{ row.priority_label }}</v-chip></td>
            <td>
              <v-chip
                size="x-small"
                :color="row.strm_status === 'present' ? 'success' : row.strm_status === 'partial' ? 'info' : 'warning'"
                variant="tonal"
              >
                {{ row.is_series_group && row.strm_status === 'partial' ? `部分 (${row.strm_present_count}/${row.episode_count})` : row.strm_status }}
              </v-chip>
            </td>
            <td class="text-caption">{{ row.cloud_path }}</td>
          </tr>
          <tr v-if="row.is_series_group && expandedSeries[row.work_key]">
            <td colspan="4" class="pa-2 bg-surface-variant">
              <div class="text-caption font-weight-medium mb-1">分集明细（{{ row.episodes?.length || 0 }} 集）：</div>
              <div class="d-flex flex-column ga-1">
                <div v-for="ep in (row.episodes || [])" :key="ep.work_key" class="d-flex flex-wrap align-center ga-2 text-caption">
                  <v-chip size="x-small" variant="outlined">S{{ String(ep.season || 0).padStart(2, '0') }}E{{ String(ep.episode || 0).padStart(2, '0') }}</v-chip>
                  <v-chip size="x-small" variant="tonal">{{ ep.priority_label }}</v-chip>
                  <v-chip size="x-small" :color="ep.strm_status === 'present' ? 'success' : 'warning'" variant="tonal">{{ ep.strm_status }}</v-chip>
                  <span class="text-medium-emphasis">{{ ep.cloud_path }}</span>
                </div>
              </div>
            </td>
          </tr>
        </template>
      </tbody>
    </v-table>
    <p v-else class="text-body-2 text-medium-emphasis mb-0">资源库账本暂无记录，请点击右上角「一键扫描 115 资源库入账本」。</p>

    <div v-if="totalPages > 1" class="d-flex flex-wrap align-center justify-space-between ga-2 mt-3">
      <span class="text-caption text-medium-emphasis">第 {{ page }} / {{ totalPages }} 页（当前筛选共 {{ total }} 项）</span>
      <div class="d-flex ga-2">
        <v-btn size="x-small" variant="outlined" :disabled="page <= 1 || loading" @click="goPage(page - 1)">上一页</v-btn>
        <v-btn size="x-small" variant="outlined" :disabled="page >= totalPages || loading" @click="goPage(page + 1)">下一页</v-btn>
      </div>
    </div>
  </v-card>
</template>
