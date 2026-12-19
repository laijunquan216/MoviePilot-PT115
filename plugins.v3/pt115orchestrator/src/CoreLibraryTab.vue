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
const total = ref(0)
const items = ref([])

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

function stopPolling() {
  if (pollTimer !== null) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

async function loadLedger() {
  loading.value = true
  try {
    const params = { page: 1, page_size: 50 }
    if (mediaType.value) params.media_type = mediaType.value
    if (query.value.trim()) params.query = query.value.trim()
    const data = await request(props.api.get(`${base.value}/core/library`, { params }))
    total.value = Number(data.total || 0)
    items.value = Array.isArray(data.items) ? data.items : []
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '加载 115 资源库账本') }
  } finally {
    loading.value = false
  }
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
  if (Number(scan.video_files || 0) === 0) {
    feedback.value = {
      type: 'warning',
      text: scan.reason || `已扫描 ${scan.scanned_dirs || 0} 个目录，未发现可入账本的视频文件。`,
    }
  } else {
    feedback.value = {
      type: 'success',
      text: `实时扫描完成：已扫 ${scan.scanned_dirs || 0} 个目录、发现 ${scan.video_files || 0} 个视频，已入账本 ${res.indexed || 0} 条作品（未识别 ${res.unrecognized || 0}）。`,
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
    await loadLedger()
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
      await loadLedger()
    }
  } catch (error) {
    scanning.value = false
    feedback.value = { type: 'error', text: failure(error, '启动 115 资源库扫描') }
  }
}

onMounted(async () => {
  await loadLedger()
  await restoreLatestJob()
})

onUnmounted(stopPolling)
</script>

<template>
  <v-card variant="outlined" class="pa-4">
    <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
      <div>
        <h2 class="text-h6">115 资源库清单（账本）</h2>
        <p class="text-body-2 text-medium-emphasis mb-0">共 {{ total }} 条在库记录，展示当前命中优先级档位与本地 .strm 状态（后台异步扫描，不受 60 秒反代超时影响）。</p>
      </div>
      <div class="d-flex flex-wrap ga-2">
        <v-btn size="small" color="primary" prepend-icon="mdi-cloud-sync-outline" :loading="scanning" @click="scanLibrary">
          一键扫描 115 资源库入账本
        </v-btn>
        <v-btn size="small" variant="tonal" :loading="loading" @click="loadLedger">刷新账本</v-btn>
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
    </div>

    <div class="d-flex flex-wrap ga-2 mb-3">
      <v-btn size="x-small" :variant="mediaType === '' ? 'flat' : 'outlined'" @click="mediaType = ''; loadLedger()">全部</v-btn>
      <v-btn size="x-small" :variant="mediaType === 'movie' ? 'flat' : 'outlined'" @click="mediaType = 'movie'; loadLedger()">电影</v-btn>
      <v-btn size="x-small" :variant="mediaType === 'tv' ? 'flat' : 'outlined'" @click="mediaType = 'tv'; loadLedger()">剧集</v-btn>
      <v-text-field v-model="query" label="片名 / TMDB ID" density="compact" variant="outlined" hide-details @keyup.enter="loadLedger" />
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
        <tr v-for="row in items" :key="row.work_key">
          <td>
            <div class="font-weight-medium">{{ row.title }} <span v-if="row.year">({{ row.year }})</span></div>
            <div class="text-caption text-medium-emphasis">{{ row.work_key }}</div>
          </td>
          <td><v-chip size="x-small" variant="tonal">{{ row.priority_label }}</v-chip></td>
          <td><v-chip size="x-small" :color="row.strm_status === 'present' ? 'success' : 'warning'" variant="tonal">{{ row.strm_status }}</v-chip></td>
          <td class="text-caption">{{ row.cloud_path }}</td>
        </tr>
      </tbody>
    </v-table>
    <p v-else class="text-body-2 text-medium-emphasis mb-0">资源库账本暂无记录，请点击右上角「一键扫描 115 资源库入账本」。</p>
  </v-card>
</template>
