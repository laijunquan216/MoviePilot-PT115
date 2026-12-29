<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import Feedback from './Feedback.vue'
import { failure, request } from './feedback.js'
import { formatBytes, formatRulePriorityLabel } from './coreLoop.js'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const loading = ref(false)
const scanning = ref(false)
const rescanningWorkKey = ref('')
const rescanDialogOpen = ref(false)
const rescanDirInput = ref('')
const repairing = ref(false)
const repairingWorkKey = ref('')
const feedback = ref(null)
const activeJob = ref(null)
const repairJob = ref(null)
const dvAuditJob = ref(null)
const dvAuditing = ref(false)
const dvAuditReportOpen = ref(true)
const topCategory = ref('')
const category = ref('')
const strmFilter = ref('')
const topCategories = ref([])
const categoriesByTop = ref({})
const query = ref('')
const grouped = ref(true)
const page = ref(1)
const pageSize = ref(50)
const total = ref(0)
const totalPages = ref(0)
const totalMovies = ref(0)
const totalTvWorks = ref(0)
const totalEpisodes = ref(0)
const totalWorks = ref(0)
const totalMissingStrm = ref(0)
const items = ref([])
const expandedSeries = ref({})

let pollTimer = null
let repairPollTimer = null
let dvAuditPollTimer = null
const base = computed(() => `plugin/${props.pluginId}`)

function isStrmPresent(status) {
  const s = String(status || '').trim().toLowerCase()
  return s === 'present' || s === 'valid'
}

function posterSrc(rawUrl) {
  const clean = String(rawUrl || '').trim()
  if (!clean) return ''
  if (clean.startsWith('/api/v1/system/img')) return clean
  if (/doubanio\.com|douban\.com/i.test(clean)) {
    return `/api/v1/system/img/0?imgurl=${encodeURIComponent(clean)}&cache=true`
  }
  return clean
}

function strmBadgeColor(row) {
  if (isStrmPresent(row?.strm_status)) return 'success'
  if (String(row?.strm_status || '').toLowerCase() === 'partial') return 'warning'
  return 'error'
}

function strmBadgeLabel(row) {
  if (isStrmPresent(row?.strm_status)) return 'STRM正常'
  if (row?.is_series_group && String(row?.strm_status || '').toLowerCase() === 'partial') {
    return `缺STRM (${row.strm_present_count || 0}/${row.episode_count || 0})`
  }
  return '缺STRM'
}

const activeSubCategories = computed(() => {
  if (topCategory.value) {
    return Array.isArray(categoriesByTop.value[topCategory.value])
      ? categoriesByTop.value[topCategory.value]
      : []
  }
  const merged = []
  for (const list of Object.values(categoriesByTop.value || {})) {
    if (Array.isArray(list)) {
      for (const item of list) {
        if (item && !merged.includes(item)) merged.push(item)
      }
    }
  }
  return merged
})

const jobProgress = computed(() => activeJob.value?.progress || {})
const repairProgress = computed(() => repairJob.value?.progress || {})
const dvAuditProgress = computed(() => dvAuditJob.value?.progress || {})
const dvAuditItems = computed(() => Array.isArray(dvAuditJob.value?.result?.pure_dv_items) ? dvAuditJob.value.result.pure_dv_items : [])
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

function stopRepairPolling() {
  if (repairPollTimer !== null) {
    clearTimeout(repairPollTimer)
    repairPollTimer = null
  }
}

function stopDvAuditPolling() {
  if (dvAuditPollTimer !== null) {
    clearTimeout(dvAuditPollTimer)
    dvAuditPollTimer = null
  }
}

function stopAllPolling() {
  stopPolling()
  stopRepairPolling()
  stopDvAuditPolling()
}

function toggleSeries(workKey) {
  expandedSeries.value = {
    ...expandedSeries.value,
    [workKey]: !expandedSeries.value[workKey],
  }
}

function selectTopCategory(nextTop) {
  topCategory.value = nextTop
  category.value = ''
  loadLedger(true)
}

function selectCategory(nextCat) {
  category.value = nextCat
  loadLedger(true)
}

function toggleMissingStrmFilter() {
  strmFilter.value = strmFilter.value === 'missing' ? '' : 'missing'
  loadLedger(true)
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
    if (topCategory.value) params.top_category = topCategory.value
    if (category.value) params.category = category.value
    if (strmFilter.value) params.strm_filter = strmFilter.value
    if (query.value.trim()) params.query = query.value.trim()
    const data = await request(props.api.get(`${base.value}/core/library`, { params }))
    total.value = Number(data.total || 0)
    totalPages.value = Number(data.total_pages || 0)
    totalMovies.value = Number(data.total_movies || 0)
    totalTvWorks.value = Number(data.total_tv_works || 0)
    totalEpisodes.value = Number(data.total_episodes || 0)
    totalWorks.value = Number(data.total_works || 0)
    totalMissingStrm.value = Number(data.total_missing_strm || 0)
    topCategories.value = Array.isArray(data.top_categories) ? data.top_categories : []
    categoriesByTop.value = (data.categories_by_top && typeof data.categories_by_top === 'object')
      ? data.categories_by_top
      : {}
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
  rescanningWorkKey.value = ''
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
  if (res.targeted) {
    const rep = res.repair || {}
    feedback.value = {
      type: failed.length > 0 || Number(rep.failed || 0) > 0 ? 'warning' : 'success',
      text: `定点重扫完成（${res.target_dir || ''}）：已扫 ${scan.scanned_dirs || 0} 目录、${scan.video_files || 0} 视频，入账本 ${res.indexed || 0} 条，补齐 STRM ${rep.repaired || 0} 项、刮削 ${rep.scraped || 0} 项${Number(rep.failed || 0) > 0 ? `（失败 ${rep.failed} 项）` : ''}。`,
    }
    return
  }
  if (Number(scan.video_files || 0) === 0) {
    feedback.value = {
      type: 'warning',
      text: scan.reason || `已扫描 ${scan.scanned_dirs || 0} 个目录，未发现可入账本的视频文件。`,
    }
  } else if (failed.length > 0) {
    feedback.value = {
      type: 'warning',
      text: `扫描完成（有 ${failed.length} 个目录经重试仍读取失败）：已扫 ${scan.scanned_dirs || 0} 目录、发现 ${scan.video_files || 0} 视频、入账本 ${res.indexed || 0} 条。未扫：${failed.slice(0, 5).join('、')}`,
    }
  } else {
    const modeText = res.incremental === false ? '全量重扫' : '增量同步'
    const skipped = Number(res.skipped_unchanged || 0)
    const newly = Number(res.newly_recognized || 0)
    const pruned = Number(res.pruned || 0)
    feedback.value = {
      type: 'success',
      text: `${modeText}完成：已扫 ${scan.scanned_dirs || 0} 个目录、${scan.video_files || 0} 个视频，入账本 ${res.indexed || 0} 条（新增识别 ${newly} / 跳过未变 ${skipped} / 清理已删 ${pruned}）。`,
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

async function scanLibrary(fullRescan = false) {
  scanning.value = true
  rescanningWorkKey.value = ''
  feedback.value = null
  try {
    const job = await request(props.api.post(`${base.value}/core/library/scan`, {
      full_rescan: fullRescan === true,
      incremental: fullRescan !== true,
    }))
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
    feedback.value = { type: 'error', text: failure(error, fullRescan ? '启动全量重扫' : '启动 115 资源库增量同步') }
  }
}

function deriveWorkDir(cloudPath) {
  const raw = String(cloudPath || '').trim().replace(/\\/g, '/')
  if (!raw || !raw.startsWith('/')) return ''
  const parts = raw.split('/').filter(Boolean)
  if (parts.length <= 1) return ''
  // 去掉文件名
  if (/\.(mkv|mp4|avi|ts|m2ts|mov|wmv|flv|webm|iso|rmvb|mpg|mpeg)$/i.test(parts[parts.length - 1])) {
    parts.pop()
  }
  // 若父目录为 Season N / S01 / 第N季，上溯一层到作品目录
  if (parts.length > 2 && /^(Season\s*\d+|S\d{1,2}|第\s*\d+\s*季|Specials)$/i.test(parts[parts.length - 1])) {
    parts.pop()
  }
  return parts.length ? `/${parts.join('/')}` : ''
}

async function rescanWorkDir(targetDir, workKey = '') {
  const cleanDir = String(targetDir || '').trim()
  if (!cleanDir) {
    feedback.value = { type: 'warning', text: '请输入有效的 115 作品目录路径（需位于已配置的资源库根目录内）。' }
    return
  }
  scanning.value = true
  rescanningWorkKey.value = workKey
  rescanDialogOpen.value = false
  feedback.value = null
  try {
    const job = await request(props.api.post(`${base.value}/core/library/rescan-dir`, {
      target_dir: cleanDir,
      repair_strm: true,
      async_mode: true,
    }))
    activeJob.value = job
    if (job.already_running) {
      feedback.value = { type: 'info', text: '已有资源库扫描任务在后台运行，请等待完成后再触发定点重扫。' }
    }
    if (job.status === 'running' && job.job_id) {
      pollTimer = setTimeout(() => pollJob(job.job_id), 2000)
    } else {
      applyFinishedJob(job)
      await loadLedger(false)
    }
  } catch (error) {
    scanning.value = false
    rescanningWorkKey.value = ''
    feedback.value = { type: 'error', text: failure(error, '启动定点重扫单部作品') }
  }
}

function openRescanDirDialog(initialDir = '') {
  rescanDirInput.value = String(initialDir || '').trim()
  rescanDialogOpen.value = true
}

function applyFinishedRepairJob(job) {
  repairing.value = false
  repairingWorkKey.value = ''
  stopRepairPolling()
  if (!job) return
  if (job.status === 'failed') {
    feedback.value = { type: 'error', text: `补齐缺失 STRM 失败：${job.error || '未知错误'}` }
    return
  }
  if (job.status === 'cancelled') {
    feedback.value = { type: 'warning', text: job.error || '补齐缺失 STRM 任务已取消' }
    return
  }
  const res = job.result || {}
  const totalTargets = Number(res.total_targets || 0)
  const repaired = Number(res.repaired || 0)
  const scraped = Number(res.scraped || 0)
  const failed = Number(res.failed || 0)
  if (totalTargets === 0) {
    feedback.value = { type: 'info', text: '当前没有需要补齐的缺失 STRM 作品。' }
  } else if (failed > 0) {
    feedback.value = {
      type: 'warning',
      text: `补齐完成：共 ${totalTargets} 项，成功生成 STRM ${repaired} 项、刮削成功 ${scraped} 项、失败 ${failed} 项。`,
    }
  } else {
    feedback.value = {
      type: 'success',
      text: `补齐完成：已生成 STRM ${repaired} 项，MP 原生刮削成功 ${scraped} 项，账本状态已更新为 STRM正常。`,
    }
  }
}

async function pollRepairJob(jobId) {
  stopRepairPolling()
  try {
    const job = await request(props.api.get(`${base.value}/core/jobs/${encodeURIComponent(jobId)}`))
    repairJob.value = job
    if (job.status === 'running') {
      repairing.value = true
      repairPollTimer = setTimeout(() => pollRepairJob(jobId), 2000)
      return
    }
    applyFinishedRepairJob(job)
    await loadLedger(false)
  } catch (error) {
    repairing.value = false
    repairingWorkKey.value = ''
    stopRepairPolling()
    feedback.value = { type: 'error', text: failure(error, '查询补齐 STRM 任务进度') }
  }
}

async function restoreLatestRepairJob() {
  try {
    const data = await request(props.api.get(`${base.value}/core/jobs/latest`, { params: { kind: 'library_strm_repair' } }))
    const job = data?.job || null
    if (!job) return
    repairJob.value = job
    if (job.status === 'running') {
      repairing.value = true
      repairPollTimer = setTimeout(() => pollRepairJob(job.job_id), 2000)
    }
  } catch {
    // 忽略首次无历史任务
  }
}

async function repairMissingStrm(workKeys = null) {
  repairing.value = true
  repairingWorkKey.value = Array.isArray(workKeys) && workKeys.length === 1 ? workKeys[0] : ''
  feedback.value = null
  try {
    const payload = { async_mode: true }
    if (Array.isArray(workKeys) && workKeys.length > 0) {
      payload.work_keys = workKeys
    }
    const job = await request(props.api.post(`${base.value}/core/library/repair-strm`, payload))
    repairJob.value = job
    if (job.already_running) {
      feedback.value = { type: 'info', text: '已有补齐缺失 STRM 任务在后台运行，已自动续接进度。' }
    }
    if (job.status === 'running' && job.job_id) {
      repairPollTimer = setTimeout(() => pollRepairJob(job.job_id), 2000)
    } else {
      applyFinishedRepairJob(job)
      await loadLedger(false)
    }
  } catch (error) {
    repairing.value = false
    repairingWorkKey.value = ''
    feedback.value = { type: 'error', text: failure(error, '启动补齐缺失 STRM 并刮削') }
  }
}

async function pollDvAuditJob(jobId) {
  stopDvAuditPolling()
  try {
    const job = await request(props.api.get(`${base.value}/core/jobs/${encodeURIComponent(jobId)}`))
    dvAuditJob.value = job
    if (job.status === 'running') {
      dvAuditing.value = true
      dvAuditPollTimer = setTimeout(() => pollDvAuditJob(jobId), 2000)
      return
    }
    dvAuditing.value = false
    const res = job.result || {}
    if (job.status === 'failed') {
      feedback.value = { type: 'error', text: `纯杜比 P5 漏网检查失败：${job.error || '未知错误'}` }
    } else if (res.circuit_broken) {
      feedback.value = { type: 'warning', text: job.progress?.message || '检查触发 115 限流熔断已暂停' }
    } else {
      feedback.value = {
        type: (res.pure_dv_count || 0) > 0 ? 'warning' : 'success',
        text: job.progress?.message || `检查完成：检出纯 DV P5 共 ${res.pure_dv_count || 0} 部（仅报告不自动删除）`,
      }
    }
  } catch (error) {
    dvAuditing.value = false
    stopDvAuditPolling()
    feedback.value = { type: 'error', text: failure(error, '查询纯杜比 P5 检查进度') }
  }
}

async function restoreLatestDvAuditJob() {
  try {
    const data = await request(props.api.get(`${base.value}/core/jobs/latest`, { params: { kind: 'library_dv_audit' } }))
    const job = data?.job || null
    if (!job) return
    dvAuditJob.value = job
    if (job.status === 'running' && job.job_id) {
      dvAuditing.value = true
      dvAuditPollTimer = setTimeout(() => pollDvAuditJob(job.job_id), 2000)
    }
  } catch (_) {}
}

async function startDvAudit() {
  dvAuditing.value = true
  dvAuditReportOpen.value = true
  feedback.value = null
  try {
    const job = await request(props.api.post(`${base.value}/core/library/dv-audit`, { async_mode: true }))
    dvAuditJob.value = job
    if (job.already_running) {
      feedback.value = { type: 'info', text: '已有纯杜比 P5 漏网检查任务在后台运行，已自动续接进度。' }
    }
    if (job.status === 'running' && job.job_id) {
      dvAuditPollTimer = setTimeout(() => pollDvAuditJob(job.job_id), 2000)
    } else {
      dvAuditing.value = false
    }
  } catch (error) {
    dvAuditing.value = false
    feedback.value = { type: 'error', text: failure(error, '启动纯杜比 P5 漏网检查') }
  }
}

async function stopDvAudit() {
  const jid = dvAuditJob.value?.job_id
  if (!jid) return
  try {
    await request(props.api.post(`${base.value}/core/jobs/${encodeURIComponent(jid)}/cancel`, {}))
    feedback.value = { type: 'info', text: '已请求停止纯杜比 P5 检查任务。' }
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '停止纯杜比 P5 检查') }
  }
}

onMounted(async () => {
  await loadLedger(false)
  await restoreLatestJob()
  await restoreLatestRepairJob()
  await restoreLatestDvAuditJob()
})

onUnmounted(stopAllPolling)
</script>

<template>
  <v-card rounded="lg" variant="outlined" class="pa-3 pa-sm-4">
    <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
      <h2 class="pt115-section-title">
        <span class="pt115-icon-badge"><v-icon size="16" icon="mdi-filmstrip-box-multiple" /></span>
        <span>115 资源库清单（账本）</span>
      </h2>
      <div class="d-flex flex-wrap ga-2">
        <v-btn class="pt115-action-btn" color="primary" variant="flat" prepend-icon="mdi-cloud-sync-outline" :loading="scanning" @click="scanLibrary(false)">
          一键增量同步 115 资源库
        </v-btn>
        <v-btn
          v-if="totalMissingStrm > 0"
          class="pt115-action-btn"
          color="warning"
          variant="flat"
          prepend-icon="mdi-file-plus-outline"
          :loading="repairing && !repairingWorkKey"
          :disabled="repairing || totalMissingStrm <= 0"
          @click="repairMissingStrm(null)"
        >
          一键补齐缺失STRM并刮削 ({{ totalMissingStrm }})
        </v-btn>
        <v-btn class="pt115-action-btn" variant="outlined" color="primary" prepend-icon="mdi-reload" :disabled="scanning" @click="scanLibrary(true)">
          全量重扫
        </v-btn>
        <v-menu location="bottom end">
          <template #activator="{ props: menuProps }">
            <v-btn v-bind="menuProps" class="pt115-action-btn" variant="outlined" color="secondary" prepend-icon="mdi-dots-horizontal" :loading="dvAuditing">
              更多操作
            </v-btn>
          </template>
          <v-list density="compact">
            <v-list-item
              prepend-icon="mdi-folder-refresh-outline"
              title="定点重扫指定目录"
              subtitle="仅扫描单个作品目录、入账本并补齐缺失 STRM"
              :disabled="scanning"
              @click="openRescanDirDialog('')"
            />
            <v-list-item
              prepend-icon="mdi-eye-check-outline"
              title="检查纯杜比 P5 漏网"
              subtitle="只读健康检查（绝不自动删除或替换）"
              :disabled="dvAuditing"
              @click="startDvAudit"
            />
          </v-list>
        </v-menu>
        <v-btn class="pt115-action-btn" variant="tonal" prepend-icon="mdi-refresh" :loading="loading" @click="loadLedger(false)">刷新</v-btn>
      </div>
    </div>

    <div class="pt115-kpi-grid mb-4">
      <v-card variant="tonal" color="primary" rounded="lg" class="pa-3">
        <div class="pt115-kpi-label">在库作品</div>
        <div class="pt115-kpi-value">{{ totalWorks || total }}</div>
      </v-card>
      <v-card variant="tonal" color="info" rounded="lg" class="pa-3">
        <div class="pt115-kpi-label">电影</div>
        <div class="pt115-kpi-value">{{ totalMovies }}</div>
      </v-card>
      <v-card variant="tonal" color="secondary" rounded="lg" class="pa-3">
        <div class="pt115-kpi-label">剧集 / 动漫 / 综艺</div>
        <div class="d-flex align-baseline ga-2 flex-wrap">
          <span class="pt115-kpi-value">{{ totalTvWorks }} 部</span>
          <span class="pt115-kpi-sub text-medium-emphasis">· {{ totalEpisodes }} 集</span>
        </div>
      </v-card>
      <v-card
        variant="tonal"
        :color="totalMissingStrm > 0 ? 'error' : 'success'"
        rounded="lg"
        class="pa-3"
        style="cursor: pointer"
        @click="toggleMissingStrmFilter"
      >
        <div class="pt115-kpi-label">缺STRM</div>
        <div class="pt115-kpi-value" :class="totalMissingStrm > 0 ? 'text-error' : ''">{{ totalMissingStrm }}</div>
      </v-card>
      <v-card v-if="activeJob && activeJob.status === 'done'" variant="outlined" rounded="lg" class="pa-3">
        <div class="pt115-kpi-label">最近同步</div>
        <div class="text-subtitle-1 font-weight-bold">{{ jobProgress.scanned_dirs || 0 }} 目录 · {{ jobProgress.video_files || 0 }} 视频</div>
        <div v-if="failedDirs.length" class="text-body-2 text-warning">未扫 {{ failedDirs.length }} 目录</div>
      </v-card>
    </div>

    <v-card v-if="repairJob && (repairing || repairJob.status === 'running')" variant="tonal" color="warning" rounded="lg" class="pa-3 mb-3">
      <v-progress-linear indeterminate color="warning" rounded class="mb-2" />
      <div class="d-flex flex-wrap align-center ga-2 mb-1">
        <v-chip size="small" color="warning" variant="flat">补齐 STRM 后台运行中</v-chip>
        <v-chip size="small" variant="outlined">进度 {{ repairProgress.processed_files || 0 }}/{{ repairProgress.total_files || 0 }}</v-chip>
        <v-chip size="small" color="success" variant="outlined">已生成 {{ repairProgress.repaired || 0 }}</v-chip>
        <v-chip size="small" color="info" variant="outlined">已刮削 {{ repairProgress.scraped || 0 }}</v-chip>
        <v-chip v-if="repairProgress.failed" size="small" color="error" variant="outlined">失败 {{ repairProgress.failed }}</v-chip>
      </div>
      <p class="text-body-2 mb-0 pt115-wrap">{{ repairProgress.message || '后台正在生成兼容 P115StrmHelper 的本地 STRM 并触发 MP 原生刮削…' }}</p>
    </v-card>

    <v-card v-if="activeJob && (scanning || activeJob.status === 'running')" variant="tonal" color="primary" rounded="lg" class="pa-3 mb-3">
      <v-progress-linear indeterminate color="primary" rounded class="mb-2" />
      <div class="d-flex flex-wrap align-center ga-2 mb-1">
        <v-chip size="small" color="primary" variant="flat">{{ jobStatusLabel }}</v-chip>
        <v-chip size="small" variant="outlined">已扫目录 {{ jobProgress.scanned_dirs || 0 }}</v-chip>
        <v-chip size="small" variant="outlined">发现视频 {{ jobProgress.video_files || 0 }}</v-chip>
        <v-chip size="small" variant="outlined">已识别 {{ jobProgress.recognized || 0 }}</v-chip>
        <v-chip v-if="jobProgress.skipped_unchanged" size="small" variant="outlined">跳过未变 {{ jobProgress.skipped_unchanged }}</v-chip>
      </div>
      <p class="text-body-2 mb-0 pt115-wrap">{{ jobProgress.message || '后台正在递归扫描 115 资源库并识别入账本（每 2 秒刷新进度）…' }}</p>
    </v-card>

    <v-card v-if="dvAuditJob && (dvAuditing || dvAuditJob.status === 'running')" variant="tonal" color="secondary" rounded="lg" class="pa-3 mb-3">
      <v-progress-linear indeterminate color="secondary" rounded class="mb-2" />
      <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-1">
        <div class="d-flex flex-wrap align-center ga-2">
          <v-chip size="small" color="secondary" variant="flat">纯杜比 P5 漏网检查运行中（只读）</v-chip>
          <v-chip size="small" variant="outlined">进度 {{ dvAuditProgress.processed_files || 0 }}/{{ dvAuditProgress.total_files || 0 }}</v-chip>
          <v-chip v-if="dvAuditProgress.cache_hits" size="small" variant="outlined">缓存命中 {{ dvAuditProgress.cache_hits }}</v-chip>
          <v-chip size="small" :color="(dvAuditProgress.pure_dv_found || 0) > 0 ? 'warning' : 'success'" variant="tonal">已检出 {{ dvAuditProgress.pure_dv_found || 0 }} 部</v-chip>
        </div>
        <v-btn size="small" color="error" variant="tonal" prepend-icon="mdi-stop-circle-outline" @click="stopDvAudit">停止检查</v-btn>
      </div>
      <p class="text-body-2 mb-0 pt115-wrap">{{ dvAuditProgress.message || '后台正在复用缓存并限速检查已入库作品的真实杜比 Profile…' }}</p>
    </v-card>

    <v-card v-if="dvAuditJob && !dvAuditing && dvAuditItems.length > 0 && dvAuditReportOpen" variant="outlined" color="warning" rounded="lg" class="pa-3 mb-3">
      <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-2">
        <div class="d-flex align-center ga-2">
          <v-icon icon="mdi-alert-outline" color="warning" size="18" />
          <strong class="text-subtitle-2">已入库纯杜比视界 P5 漏网清单（共 {{ dvAuditItems.length }} 部 · 仅报告不自动删除或替换）</strong>
        </div>
        <v-btn size="x-small" variant="text" icon="mdi-close" @click="dvAuditReportOpen = false" />
      </div>
      <div class="d-flex flex-column ga-1" style="max-height: 220px; overflow-y: auto">
        <div v-for="dv in dvAuditItems" :key="`${dv.work_key}-${dv.cloud_path}`" class="d-flex flex-wrap align-center justify-space-between ga-2 pa-2 rounded bg-surface-variant">
          <div style="min-width: 0">
            <strong class="text-body-2">{{ dv.title }}<span v-if="dv.year"> ({{ dv.year }})</span></strong>
            <div class="pt115-path-text text-medium-emphasis pt115-wrap">{{ dv.cloud_path }}</div>
          </div>
          <v-chip size="x-small" color="warning" variant="flat">{{ dv.profile_label }}</v-chip>
        </div>
      </div>
    </v-card>

    <Feedback v-if="feedback" :type="feedback.type" :text="feedback.text" class="mb-3" />

    <!-- 一级目录分类（动态取 115 资源库根目录下的真实一级目录）+ 折叠切换 + 搜索 -->
    <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
      <div class="d-flex flex-wrap align-center ga-2">
        <v-btn class="pt115-pill-btn" rounded="pill" :color="topCategory === '' ? 'primary' : undefined" :variant="topCategory === '' ? 'flat' : 'outlined'" @click="selectTopCategory('')">全部</v-btn>
        <v-btn
          v-for="top in topCategories"
          :key="top"
          class="pt115-pill-btn"
          rounded="pill"
          :color="topCategory === top ? 'primary' : undefined"
          :variant="topCategory === top ? 'flat' : 'outlined'"
          @click="selectTopCategory(top)"
        >
          {{ top }}
        </v-btn>
        <v-btn
          class="pt115-pill-btn"
          rounded="pill"
          :color="strmFilter === 'missing' ? 'error' : 'warning'"
          :variant="strmFilter === 'missing' ? 'flat' : 'outlined'"
          prepend-icon="mdi-alert-circle-outline"
          @click="toggleMissingStrmFilter"
        >
          缺STRM ({{ totalMissingStrm }})
        </v-btn>
      </div>
      <v-text-field
        v-model="query"
        label="片名 / 原名 / TMDB ID"
        prepend-inner-icon="mdi-magnify"
        density="compact"
        variant="outlined"
        hide-details
        style="min-width: 220px; max-width: 300px"
        @keyup.enter="loadLedger(true)"
      />
    </div>

    <!-- 二级真实目录分类筛选（严格排除作品目录与年份目录） -->
    <div v-if="activeSubCategories.length" class="d-flex flex-wrap align-center ga-2 mb-4">
      <span class="text-body-2 font-weight-medium text-medium-emphasis mr-1">二级分类：</span>
      <v-btn
        class="pt115-pill-btn"
        rounded="pill"
        :color="category === '' ? 'info' : undefined"
        :variant="category === '' ? 'flat' : 'tonal'"
        @click="selectCategory('')"
      >
        全部
      </v-btn>
      <v-btn
        v-for="cat in activeSubCategories"
        :key="cat"
        class="pt115-pill-btn"
        rounded="pill"
        :color="category === cat ? 'info' : undefined"
        :variant="category === cat ? 'flat' : 'tonal'"
        @click="selectCategory(cat)"
      >
        {{ cat }}
      </v-btn>
    </div>

    <!-- 对标 MP「媒体整理」风格的紧凑海报卡片列表（加载态骨架屏防抖动） -->
    <v-card v-if="loading && !items.length" variant="tonal" rounded="lg" class="pa-5 pt115-stage-placeholder">
      <v-skeleton-loader type="list-item-avatar-two-line, list-item-avatar-two-line, list-item-avatar-two-line" class="bg-transparent" />
    </v-card>
    <div v-else-if="items.length" class="d-flex flex-column ga-2">
      <v-card v-for="row in items" :key="row.work_key" variant="outlined" rounded="lg" class="pa-3">
        <div class="d-flex align-start ga-3">
          <div class="pt115-poster-box flex-shrink-0">
            <img
              v-if="row.poster_url"
              :src="posterSrc(row.poster_url)"
              :alt="row.title"
              loading="lazy"
              class="pt115-poster-img"
            />
            <div v-else class="pt115-poster-fallback">
              <v-icon :icon="row.media_type === 'tv' ? 'mdi-television-classic' : 'mdi-filmstrip'" size="26" color="medium-emphasis" />
            </div>
          </div>

          <div class="flex-grow-1" style="min-width: 0">
            <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-1">
              <div class="d-flex flex-wrap align-center ga-2" style="min-width: 0">
                <v-btn
                  v-if="row.is_series_group"
                  size="small"
                  variant="tonal"
                  density="compact"
                  :icon="expandedSeries[row.work_key] ? 'mdi-chevron-down' : 'mdi-chevron-right'"
                  @click="toggleSeries(row.work_key)"
                />
                <span class="text-h6 font-weight-bold pt115-wrap" style="font-size: 1.06rem !important; line-height: 1.35">
                  {{ row.title }}<span v-if="row.year" class="text-body-2 font-weight-regular text-medium-emphasis ml-1">({{ row.year }})</span>
                </span>
                <v-chip v-if="row.top_category" size="small" color="primary" variant="outlined">{{ row.top_category }}</v-chip>
                <v-chip v-if="row.category" size="small" color="info" variant="tonal">{{ row.category }}</v-chip>
                <v-chip v-if="row.is_series_group" size="small" color="primary" variant="tonal">共 {{ row.episode_count }} 集</v-chip>
              </div>
              <div class="d-flex flex-wrap align-center ga-2">
                <v-chip size="small" variant="outlined" prepend-icon="mdi-harddisk">{{ formatBytes(row.total_size || row.size) }}</v-chip>
                <v-chip size="small" :color="row.priority_label === '未命中' ? 'default' : 'secondary'" variant="tonal">{{ formatRulePriorityLabel(row.priority_label) }}</v-chip>
                <v-chip
                  size="small"
                  :color="strmBadgeColor(row)"
                  variant="tonal"
                >
                  {{ strmBadgeLabel(row) }}
                </v-chip>
                <v-btn
                  size="small"
                  color="primary"
                  variant="tonal"
                  prepend-icon="mdi-folder-refresh-outline"
                  :loading="scanning && rescanningWorkKey === row.work_key"
                  :disabled="scanning || !deriveWorkDir(row.cloud_path)"
                  @click="rescanWorkDir(deriveWorkDir(row.cloud_path), row.work_key)"
                >
                  定点重扫
                </v-btn>
                <v-btn
                  v-if="!isStrmPresent(row.strm_status)"
                  size="small"
                  color="warning"
                  variant="tonal"
                  prepend-icon="mdi-file-plus-outline"
                  :loading="repairing && repairingWorkKey === row.work_key"
                  :disabled="repairing"
                  @click="repairMissingStrm([row.work_key])"
                >
                  补齐STRM并刮削
                </v-btn>
              </div>
            </div>

            <div class="pt115-path-text text-medium-emphasis pt115-wrap">
              <span>{{ row.cloud_path }}</span>
            </div>
            <div v-if="row.original_name" class="pt115-path-text text-medium-emphasis pt115-wrap">
              原始命名：{{ row.original_name }}
            </div>

            <div v-if="row.is_series_group && expandedSeries[row.work_key]" class="mt-2 pt-2 border-t">
              <div class="d-flex flex-column ga-2">
                <div v-for="ep in (row.episodes || [])" :key="ep.work_key" class="d-flex flex-wrap align-center ga-2 pt115-path-text">
                  <v-chip size="small" variant="outlined">S{{ String(ep.season || 0).padStart(2, '0') }}E{{ String(ep.episode || 0).padStart(2, '0') }}</v-chip>
                  <v-chip size="small" variant="outlined">{{ formatBytes(ep.size) }}</v-chip>
                  <v-chip size="small" variant="tonal">{{ formatRulePriorityLabel(ep.priority_label) }}</v-chip>
                  <v-chip size="small" :color="isStrmPresent(ep.strm_status) ? 'success' : 'error'" variant="tonal">
                    {{ isStrmPresent(ep.strm_status) ? 'STRM正常' : '缺STRM' }}
                  </v-chip>
                  <span class="text-medium-emphasis pt115-wrap">{{ ep.cloud_path }}</span>
                </div>
              </div>
            </div>
          </div>
        </div>
      </v-card>
    </div>
    <v-card v-else variant="tonal" rounded="lg" class="pa-8 text-center pt115-stage-placeholder">
      <v-icon size="38" color="medium-emphasis" icon="mdi-database-search-outline" class="mb-2" />
      <p class="text-body-1 text-medium-emphasis mb-0">资源库账本暂无记录，请点击右上角「一键增量同步 115 资源库」。</p>
    </v-card>

    <div v-if="totalPages > 1" class="d-flex flex-wrap align-center justify-space-between ga-2 mt-4">
      <span class="text-body-2 text-medium-emphasis">第 {{ page }} / {{ totalPages }} 页（当前筛选共 {{ total }} 项）</span>
      <div class="d-flex ga-2">
        <v-btn class="pt115-pill-btn" variant="outlined" :disabled="page <= 1 || loading" @click="goPage(page - 1)">上一页</v-btn>
        <v-btn class="pt115-pill-btn" variant="outlined" :disabled="page >= totalPages || loading" @click="goPage(page + 1)">下一页</v-btn>
      </div>
    </div>

    <v-dialog v-model="rescanDialogOpen" max-width="560">
      <v-card rounded="lg">
        <v-card-title class="text-subtitle-1 font-weight-bold d-flex align-center ga-2">
          <v-icon icon="mdi-folder-refresh-outline" color="primary" />
          <span>定点重扫单部作品目录</span>
        </v-card-title>
        <v-card-text>
          <p class="text-body-2 text-medium-emphasis mb-3">
            仅扫描指定的单个作品（或季）目录、识别入账本并自动补齐缺失 STRM 及触发刮削，不执行全库扫描、不删除其他作品账本。目录必须位于已配置的 115 资源库根目录内。
          </p>
          <v-text-field
            v-model="rescanDirInput"
            label="115 作品目录路径"
            placeholder="例如：/影视资源/电视剧/国产剧/神雕侠侣 (1995)"
            variant="outlined"
            density="comfortable"
            hide-details="auto"
            autofocus
            @keyup.enter="rescanWorkDir(rescanDirInput)"
          />
        </v-card-text>
        <v-card-actions class="justify-end ga-2 px-4 pb-4">
          <v-btn variant="text" @click="rescanDialogOpen = false">取消</v-btn>
          <v-btn color="primary" variant="flat" :disabled="!rescanDirInput.trim() || scanning" @click="rescanWorkDir(rescanDirInput)">
            开始定点重扫
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </v-card>
</template>

<style scoped>
.pt115-kpi-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 10px;
}
.pt115-poster-box {
  width: 58px;
  height: 86px;
  border-radius: 8px;
  overflow: hidden;
  background: rgba(var(--v-theme-on-surface), 0.06);
}
.pt115-poster-img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.pt115-poster-fallback {
  width: 100%;
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
}
.pt115-wrap {
  overflow-wrap: anywhere;
  word-break: break-word;
}
</style>
