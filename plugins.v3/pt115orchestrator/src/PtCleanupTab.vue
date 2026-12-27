<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { paginateRows } from './coreLoop.js'
import { apiFor, failure } from './feedback.js'
import { pollPtJob } from './ptJobPoll.js'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const api = apiFor(props)
const url = path => `plugin/${props.pluginId}${path}`

const loading = ref(false)
const running = ref(false)
const savingConfig = ref(false)
const verifyingId = ref('')
const batchVerifying = ref(false)
const batchVerifyJobId = ref('')
const batchVerifyCancelling = ref(false)
const batchVerifyProgress = ref({ processed: 0, total: 0, verified: 0, failed: 0, currentPath: '', message: '' })
const verifySummary = ref(null)
const nowTick = ref(Date.now())
const confirmLiveDialog = ref(false)
const confirmOrphanDialog = ref(false)
const settingsOpen = ref(false)
const diagOpen = ref(false)
const scanningOrphans = ref(false)
const cleaningOrphans = ref(false)
const orphanScan = ref(null)
const selectedOrphanVideos = ref(new Set())
const selectedOrphanDirs = ref(new Set())
const error = ref('')
const notice = ref('')
const jobMessage = ref('')
let noticeTimer = null
let countdownTimer = null
let autoRefreshedReadyAt = 0

watch(notice, value => {
  if (noticeTimer) {
    clearTimeout(noticeTimer)
    noticeTimer = null
  }
  if (value) {
    noticeTimer = setTimeout(() => {
      notice.value = ''
      noticeTimer = null
    }, 5000)
  }
})

onBeforeUnmount(() => {
  if (noticeTimer) {
    clearTimeout(noticeTimer)
    noticeTimer = null
  }
  if (countdownTimer) {
    clearInterval(countdownTimer)
    countdownTimer = null
  }
})

const preview = ref({
  items: [],
  completed_items: [],
  eligible_count: 0,
  blocked_count: 0,
  completed_count: 0,
  total_candidates: 0,
  cleanup_timing_policy: 'after_seed',
})
const runs = ref([])
const expandedIds = ref(new Set())
const expandedRunIds = ref(new Set())
const selectedIds = ref(new Set())

const cfg = reactive({
  min_seed_hours: 168,
  min_ratio: 0,
  delay_cleanup_minutes: 30,
  cleanup_timing_policy: 'after_seed',
  auto_cleanup_enabled: false,
})

const eligibleItems = computed(() => (preview.value.items || []).filter(i => (i.manual_eligible ?? i.eligible)))
const sortBySize = ref(false)
const displayEligibleItems = computed(() => sortBySize.value
  ? [...eligibleItems.value].sort((a, b) => Number(b.estimated_freed_bytes || 0) - Number(a.estimated_freed_bytes || 0))
  : eligibleItems.value)
const blockedItems = computed(() => (preview.value.items || []).filter(i => !(i.manual_eligible ?? i.eligible)))
const reconciledItems = computed(() => (preview.value.items || []).filter(i => i.reconciled_false_clean))
const reconcileDiagnostics = computed(() => preview.value.reconcile_diagnostics || null)
const samplePathAlreadyMounted = computed(() => {
  const diag = reconcileDiagnostics.value
  const sample = String((diag?.sample_invisible_paths || [])[0] || '')
  const dirs = diag?.detected_local_dirs || []
  if (!sample || !dirs.length) return false
  return dirs.some(d => sample === d || sample.startsWith(`${String(d).replace(/\/+$/, '')}/`))
})
const completedItems = computed(() => preview.value.completed_items || [])
const eligiblePage = ref(1)
const blockedPage = ref(1)
const runsPage = ref(1)
const pagedEligible = computed(() => paginateRows(displayEligibleItems.value, eligiblePage.value, 50))
const pagedBlocked = computed(() => paginateRows(blockedItems.value, blockedPage.value, 50))
const pagedRuns = computed(() => paginateRows(runs.value, runsPage.value, 20))
const selectedEligibleItems = computed(() => eligibleItems.value.filter(i => selectedIds.value.has(i.pipeline_id)))

function delayRemainingSec(item) {
  const readyAt = Number(item?.delay_ready_at || 0)
  if (readyAt > 0) {
    return Math.max(0, Math.ceil((readyAt - nowTick.value) / 1000))
  }
  return Math.max(0, Number(item?.delay_remaining_seconds || 0))
}

function fmtCountdown(sec) {
  const s = Math.max(0, Math.floor(Number(sec || 0)))
  if (s <= 0) return '即将就绪'
  const m = Math.floor(s / 60)
  const r = s % 60
  return m > 0 ? `${m}分${String(r).padStart(2, '0')}秒` : `${r}秒`
}

function fmtTime(ms) {
  const n = Number(ms || 0)
  if (!n) return '—'
  try {
    return new Date(n).toLocaleString('zh-CN', { hour12: false })
  } catch {
    return '—'
  }
}

function completedStateLabel(state) {
  if (state === 'TORRENT_CLEANED') return '已清理'
  if (state === 'ARCHIVED') return '已洗版归档'
  if (state === 'DISMISSED') return '已忽略'
  return state || '已完成'
}

function scrollToSection(sectionId) {
  try {
    const el = document.getElementById(sectionId)
    if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' })
  } catch {
    // 忽略测试环境无 DOM
  }
}

function syncCountdownTimer() {
  const pendingReady = blockedItems.value
    .map(item => Number(item?.delay_ready_at || 0))
    .filter(ts => ts > 0)
  if (!pendingReady.length) {
    if (countdownTimer) {
      clearInterval(countdownTimer)
      countdownTimer = null
    }
    return
  }
  if (!countdownTimer) {
    countdownTimer = setInterval(() => {
      nowTick.value = Date.now()
      const earliest = blockedItems.value
        .map(item => Number(item?.delay_ready_at || 0))
        .filter(ts => ts > 0)
        .sort((a, b) => a - b)[0]
      if (earliest && nowTick.value >= earliest && earliest !== autoRefreshedReadyAt && !loading.value) {
        autoRefreshedReadyAt = earliest
        loadAll()
      }
    }, 1000)
  }
}

watch(blockedItems, syncCountdownTimer, { deep: false })
const selectedTotalBytes = computed(() =>
  selectedEligibleItems.value.reduce((acc, item) => acc + Number(item.estimated_freed_bytes || 0), 0),
)

const timingOptions = [
  { key: 'after_seed', label: '满保种时长与分享率后删（默认）', icon: 'mdi-clock-check-outline' },
  { key: 'after_verified', label: '核验完成后立即删', icon: 'mdi-flash-outline' },
  { key: 'manual_only', label: '仅手动删（保护）', icon: 'mdi-hand-back-left-outline' },
]

const selectedTimingOption = computed(() => timingOptions.find(o => o.key === cfg.cleanup_timing_policy) || timingOptions[0])
const automaticCleanupActive = computed(() =>
  cfg.cleanup_timing_policy === 'after_verified'
  || (cfg.cleanup_timing_policy === 'after_seed' && cfg.auto_cleanup_enabled),
)
// 第二期展示层：顶部摘要只反映已保存配置，未保存选择不冒充已生效
const savedCfg = ref({ ...cfg, cleanup_dry_run: true })
const savedTimingOption = computed(() => timingOptions.find(o => o.key === savedCfg.value.cleanup_timing_policy) || timingOptions[0])
const savedAutomaticCleanupActive = computed(() =>
  Boolean(savedCfg.value.auto_cleanup_enabled)
  && !Boolean(savedCfg.value.cleanup_dry_run)
  && (savedCfg.value.cleanup_timing_policy === 'after_verified' || savedCfg.value.cleanup_timing_policy === 'after_seed'),
)
const legacyAutoCleanupPaused = computed(() =>
  savedCfg.value.cleanup_timing_policy === 'after_verified'
  && (!Boolean(savedCfg.value.auto_cleanup_enabled) || Boolean(savedCfg.value.cleanup_dry_run)),
)
const configDirty = computed(() =>
  Number(cfg.min_seed_hours) !== Number(savedCfg.value.min_seed_hours)
  || Number(cfg.min_ratio) !== Number(savedCfg.value.min_ratio)
  || Number(cfg.delay_cleanup_minutes) !== Number(savedCfg.value.delay_cleanup_minutes)
  || cfg.cleanup_timing_policy !== savedCfg.value.cleanup_timing_policy
  || Boolean(cfg.auto_cleanup_enabled) !== Boolean(savedCfg.value.auto_cleanup_enabled),
)

function fmtBytes(n) {
  const val = Number(n || 0)
  if (!Number.isFinite(val) || val <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let i = 0
  let v = val
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1 }
  return `${v >= 100 ? v.toFixed(1) : v.toFixed(2)} ${units[i]}`
}

function toggleExpand(pid) {
  const next = new Set(expandedIds.value)
  if (next.has(pid)) next.delete(pid)
  else next.add(pid)
  expandedIds.value = next
}

function toggleRunExpand(runId) {
  const next = new Set(expandedRunIds.value)
  if (next.has(runId)) next.delete(runId)
  else next.add(runId)
  expandedRunIds.value = next
}

function selectTimingPolicy(policy) {
  cfg.cleanup_timing_policy = policy
  if (policy !== 'after_seed') cfg.auto_cleanup_enabled = false
}

function toggleSelect(pid) {
  const next = new Set(selectedIds.value)
  if (next.has(pid)) next.delete(pid)
  else next.add(pid)
  selectedIds.value = next
}

function selectAllEligible() {
  selectedIds.value = new Set(eligibleItems.value.map(i => i.pipeline_id))
}

function clearSelection() {
  selectedIds.value = new Set()
}

function toggleOrphanVideo(path) {
  const next = new Set(selectedOrphanVideos.value)
  if (next.has(path)) next.delete(path)
  else next.add(path)
  selectedOrphanVideos.value = next
}

function toggleOrphanDir(path) {
  const next = new Set(selectedOrphanDirs.value)
  if (next.has(path)) next.delete(path)
  else next.add(path)
  selectedOrphanDirs.value = next
}

async function scanOrphans() {
  scanningOrphans.value = true
  error.value = ''
  notice.value = ''
  try {
    const res = await api.get(url('/pt/cleanup/orphans'), { feedback: 'silent' })
    orphanScan.value = res || { orphan_videos: [], sidecar_dirs: [], safe_video_count: 0, sidecar_dir_count: 0 }
    selectedOrphanVideos.value = new Set((orphanScan.value.orphan_videos || []).filter(v => v.safe_to_clean).map(v => v.path))
    selectedOrphanDirs.value = new Set((orphanScan.value.sidecar_dirs || []).map(d => d.path))
    const totalFound = (orphanScan.value.orphan_videos || []).length + (orphanScan.value.sidecar_dirs || []).length
    notice.value = totalFound
      ? `整理目录存量扫描完成：发现 ${orphanScan.value.safe_video_count || 0} 个已核验存量视频、${orphanScan.value.sidecar_dir_count || 0} 个无视频刮削目录`
      : '整理目录干净，未发现存量孤立视频或残留刮削目录'
  } catch (err) {
    error.value = failure(err, '扫描整理目录存量残留失败')
  } finally {
    scanningOrphans.value = false
  }
}

async function cleanSelectedOrphans() {
  confirmOrphanDialog.value = false
  cleaningOrphans.value = true
  error.value = ''
  notice.value = ''
  try {
    const res = await api.post(url('/pt/cleanup/orphans/clean'), {
      video_paths: [...selectedOrphanVideos.value],
      dir_paths: [...selectedOrphanDirs.value],
      dry_run: false,
      confirmed: true,
    }, { feedback: 'silent' })
    notice.value = `存量残留清理完成：处理 ${res?.cleaned_count ?? 0} 项，实际腾出 ${fmtBytes(res?.freed_bytes)}`
    await Promise.all([scanOrphans(), loadAll()])
  } catch (err) {
    error.value = failure(err, '清理整理目录存量残留失败')
  } finally {
    cleaningOrphans.value = false
  }
}

async function loadAll() {
  loading.value = true
  error.value = ''
  try {
    const [pRes, rRes] = await Promise.all([
      api.get(url('/pt/cleanup/preview'), { params: { phase: 'full' }, feedback: 'silent' }),
      api.get(url('/pt/cleanup/runs'), { params: { limit: 20 }, feedback: 'silent' }),
    ])
    preview.value = pRes || { items: [], eligible_count: 0, blocked_count: 0, total_candidates: 0 }
    runs.value = rRes?.items || []
    if (pRes?.config) {
      cfg.min_seed_hours = Number(pRes.config.min_seed_hours ?? 168)
      cfg.min_ratio = Number(pRes.config.min_ratio ?? 0)
      cfg.delay_cleanup_minutes = Number(pRes.config.delay_cleanup_minutes ?? 30)
      cfg.cleanup_timing_policy = String(pRes.config.cleanup_timing_policy || 'after_seed')
      cfg.auto_cleanup_enabled = Boolean(pRes.config.auto_cleanup_enabled)
      if (cfg.cleanup_timing_policy !== 'after_seed') cfg.auto_cleanup_enabled = false
      savedCfg.value = {
        ...cfg,
        auto_cleanup_enabled: Boolean(pRes.config.auto_cleanup_enabled),
        cleanup_dry_run: Boolean(pRes.config.cleanup_dry_run),
      }
    }
    // 清理已失效的勾选项
    const validIds = new Set(eligibleItems.value.map(i => i.pipeline_id))
    selectedIds.value = new Set([...selectedIds.value].filter(id => validIds.has(id)))
  } catch (err) {
    error.value = failure(err, '读取空间清理预检失败')
  } finally {
    loading.value = false
  }
}

async function saveCleanupSettings() {
  savingConfig.value = true
  error.value = ''
  notice.value = ''
  try {
    const enableAuto = (
      cfg.cleanup_timing_policy === 'after_verified'
      || (cfg.cleanup_timing_policy === 'after_seed' && Boolean(cfg.auto_cleanup_enabled))
    )
    await api.post(url('/pt/config'), {
      min_seed_hours: cfg.min_seed_hours,
      min_ratio: cfg.min_ratio,
      delay_cleanup_minutes: Math.max(0, Number(cfg.delay_cleanup_minutes ?? 0)),
      cleanup_timing_policy: cfg.cleanup_timing_policy,
      auto_cleanup_enabled: enableAuto,
      cleanup_dry_run: !enableAuto,
    }, { feedback: 'silent' })
    notice.value = automaticCleanupActive.value
      ? (cfg.cleanup_timing_policy === 'after_verified' ? '已保存，核验完成后将自动清理' : '已保存，达标资源将自动清理')
      : '保种与空间清理策略已保存，清理需页面人工勾选执行'
    await loadAll()
  } catch (err) {
    error.value = failure(err, '保存保种与清理设置失败')
  } finally {
    savingConfig.value = false
  }
}

async function quickVerify(item) {
  verifyingId.value = item.pipeline_id
  error.value = ''
  notice.value = ''
  try {
    const start = await api.post(
      url(`/pt/tasks/${encodeURIComponent(item.pipeline_id)}/verify`),
      { cloud_verify: true, enable_ffprobe: false, sync_ledger: true, async_mode: false },
      { feedback: 'silent' },
    )
    if (start?.already_running && start?.progress?.pipeline_id && start.progress.pipeline_id !== item.pipeline_id) {
      error.value = `后台正在核验其他任务（${start.progress.pipeline_id}），请稍候完成后再核验「${item.title}」`
      return
    }
    const job = start?.job_id
      ? await pollPtJob(api, props.pluginId, start.job_id, p => { notice.value = p?.message || '后台核验进行中…' })
      : { result: start }
    const res = job?.result || start || {}
    await loadAll()
    const refreshed = (preview.value?.items || []).find(x => x.pipeline_id === item.pipeline_id)
    const complete = Number(res?.verified_files || 0) === Number(res?.total_files || 0) && Number(res?.total_files || 0) > 0
    if (res?.circuit_broken || res?.state === 'FAILED') {
      error.value = `「${item.title}」核验失败：${res?.last_error || '存在核验失败文件'}`
    } else if (res?.mode === 'strict' && complete) {
      notice.value = `「${item.title}」云端完整核验通过，清理状态已刷新`
    } else if (res?.mode === 'strict') {
      notice.value = `「${item.title}」云端证据不足，清理状态已刷新`
    } else if (complete) {
      notice.value = `「${item.title}」本地核验通过，清理状态已刷新`
    } else {
      notice.value = `「${item.title}」本地核验未完成，清理状态已刷新`
    }
    if (refreshed && refreshed.eligible) {
      notice.value = `「${item.title}」核验通过，已进入可安全清理列表`
    }
  } catch (err) {
    error.value = failure(err, '快捷核验失败')
  } finally {
    verifyingId.value = ''
  }
}

async function followVerifyJob(jobId, fallbackTotal = 0) {
  batchVerifying.value = true
  batchVerifyJobId.value = String(jobId)
  try {
    const job = await pollPtJob(api, props.pluginId, jobId, p => {
      batchVerifyProgress.value = {
        processed: Number(p?.processed_files ?? 0),
        total: Number(p?.total_files ?? fallbackTotal),
        verified: Number(p?.verified ?? 0),
        failed: Number(p?.failed ?? 0),
        currentPath: String(p?.current_path || ''),
        message: p?.message || '正在后台串行限速执行 strict 云端核验…',
      }
    })
    const res = job?.result || {}
    await loadAll()
    const totalCount = Number(res?.total ?? fallbackTotal ?? res?.checked ?? 0)
    const checked = Number(res?.checked ?? 0)
    const verified = Number(res?.verified ?? 0)
    const failed = Number(res?.failed ?? 0)
    const outcomeIds = new Set((res?.items || []).map(x => x?.pipeline_id).filter(Boolean))
    const eligHit = eligibleItems.value.filter(i => !outcomeIds.size || outcomeIds.has(i.pipeline_id))
    const delayHit = blockedItems.value.filter(i => i.waiting_delay_only && (!outcomeIds.size || outcomeIds.has(i.pipeline_id)))
    const compHit = completedItems.value.filter(i => outcomeIds.size && outcomeIds.has(i.pipeline_id))
    const otherBlockedHit = blockedItems.value.filter(i => !i.waiting_delay_only && (!outcomeIds.size || outcomeIds.has(i.pipeline_id)))
    const minDelayMin = delayHit.length
      ? Math.max(1, Math.ceil(Math.min(...delayHit.map(delayRemainingSec)) / 60))
      : 0
    verifySummary.value = {
      checked,
      total: totalCount,
      verified,
      failed,
      eligibleCount: eligHit.length,
      waitingDelayCount: delayHit.length,
      minDelayMin,
      completedCount: compHit.length || completedItems.value.length,
      otherBlockedCount: otherBlockedHit.length,
    }
    if (job?.status === 'interrupted') {
      error.value = `批量核验任务因插件重启而中断（${job?.error || '请重新发起核验'}），清理列表已刷新`
    } else if (res?.circuit_broken) {
      error.value = `批量核验触发 115 风控/限流熔断（已核验 ${checked}/${totalCount}，通过 ${verified}，失败 ${failed}）：${res?.circuit_reason || '请稍后重试'}`
    } else if (job?.status === 'cancelled' || res?.cancelled) {
      notice.value = `批量核验已取消：已完成 ${checked}/${totalCount}（通过 ${verified}，失败 ${failed}），清理列表已刷新`
    } else if (failed > 0) {
      error.value = `批量核验完成但有 ${failed} 项失败（共核验 ${checked}/${totalCount}，通过 ${verified}），请展开失败项查看技术详情`
    } else {
      notice.value = `批量 strict 云端核验完成：共核验 ${checked}/${totalCount}，通过 ${verified}，满足门禁的项已自动移入可安全清理（未触发任何删除）`
    }
  } catch (err) {
    error.value = failure(err, '批量 strict 云端核验失败')
  } finally {
    batchVerifying.value = false
    batchVerifyCancelling.value = false
    batchVerifyJobId.value = ''
  }
}

async function restoreLatestVerifyJob() {
  try {
    const data = await api.get(url('/core/jobs/latest'), { params: { kind: 'pt_verify' }, feedback: 'silent' })
    const job = data?.job || null
    if (!job) return
    if (job.status === 'running' && job.job_id) {
      const p = job.progress || {}
      batchVerifyProgress.value = {
        processed: Number(p.processed_files ?? 0),
        total: Number(p.total_files ?? 0),
        verified: Number(p.verified ?? 0),
        failed: Number(p.failed ?? 0),
        currentPath: String(p.current_path || ''),
        message: p.message || '已自动恢复后台 strict 云端核验进度…',
      }
      await followVerifyJob(job.job_id, Number(p.total_files ?? 0))
    } else if (job.status === 'interrupted') {
      error.value = `上次后台批量核验因插件重启而中断（${job.error || '请重新点击批量核验'}）`
    }
  } catch {
    // 忽略首次无历史 job
  }
}

async function verifyAllBlocked() {
  const targetIds = blockedItems.value.map(i => i.pipeline_id).filter(Boolean)
  if (!targetIds.length || batchVerifying.value) return
  batchVerifying.value = true
  batchVerifyCancelling.value = false
  batchVerifyJobId.value = ''
  error.value = ''
  notice.value = ''
  batchVerifyProgress.value = {
    processed: 0,
    total: targetIds.length,
    verified: 0,
    failed: 0,
    currentPath: '',
    message: `正在提交后台串行限速 strict 云端核验（共 ${targetIds.length} 项）…`,
  }
  try {
    const start = await api.post(
      url('/pt/tasks/verify-pending'),
      {
        cloud_verify: true,
        enable_ffprobe: false,
        sync_ledger: true,
        async_mode: true,
        limit: Math.max(100, targetIds.length),
        pipeline_ids: targetIds,
      },
      { feedback: 'silent' },
    )
    if (start?.already_running) {
      notice.value = '已有批量核验任务在后台运行，已自动续接进度（未重复提交）'
    }
    if (start?.job_id) {
      await followVerifyJob(start.job_id, targetIds.length)
      return
    }
    const res = start || {}
    await loadAll()
    notice.value = `批量 strict 云端核验完成：共核验 ${Number(res?.checked ?? 0)}/${targetIds.length}，通过 ${Number(res?.verified ?? 0)}（未触发任何删除）`
    batchVerifying.value = false
  } catch (err) {
    error.value = failure(err, '批量 strict 云端核验失败')
    batchVerifying.value = false
    batchVerifyCancelling.value = false
    batchVerifyJobId.value = ''
  }
}

async function cancelBatchVerify() {
  if (!batchVerifyJobId.value || batchVerifyCancelling.value) return
  batchVerifyCancelling.value = true
  try {
    await api.post(url(`/core/jobs/${encodeURIComponent(batchVerifyJobId.value)}/cancel`), {}, { feedback: 'silent' })
    batchVerifyProgress.value = {
      ...batchVerifyProgress.value,
      message: '已请求取消批量核验，当前项完成后立即停止…',
    }
  } catch (err) {
    error.value = failure(err, '取消批量核验失败')
  } finally {
    batchVerifyCancelling.value = false
  }
}

async function runCleanup(isDryRun) {
  confirmLiveDialog.value = false
  running.value = true
  error.value = ''
  notice.value = ''
  const targetIds = selectedEligibleItems.value.map(i => i.pipeline_id)
  jobMessage.value = isDryRun ? '正在模拟预览可真正腾出的硬盘空间（不删任何文件）…' : `正在彻底清理已选 ${targetIds.length} 项（删除种子 + 源文件 + 硬链）…`
  try {
    const payload = {
      phase: 'full',
      dry_run: isDryRun,
      confirmed: !isDryRun,
      async_mode: true,
    }
    if (targetIds.length > 0) {
      payload.pipeline_ids = targetIds
    }
    const start = await api.post(url('/pt/cleanup/run'), payload, { feedback: 'silent' })
    const job = start?.job_id
      ? await pollPtJob(api, props.pluginId, start.job_id, p => { jobMessage.value = p?.message || '清理任务执行中…' })
      : { result: start, progress: {} }
    const res = job?.result || start || {}
    const label = isDryRun ? '模拟预览' : '彻底空间清理'
    notice.value = `${label}完成：处理 ${res?.cleaned_count ?? 0} 项，预计/实际腾出硬盘空间 ${fmtBytes(res?.freed_bytes)}`
    if (!isDryRun) {
      clearSelection()
    }
    await loadAll()
  } catch (err) {
    error.value = failure(err, '执行空间清理失败')
  } finally {
    running.value = false
    jobMessage.value = ''
  }
}

onMounted(async () => {
  await loadAll()
  await restoreLatestVerifyJob()
})
</script>

<template>
  <div class="pt-cleanup-root pt-card-root">
    <v-alert v-if="error" type="error" variant="tonal" closable class="mb-3" @click:close="error = ''">{{ error }}</v-alert>
    <v-alert v-if="notice" type="success" variant="tonal" closable class="mb-3" @click:close="notice = ''">{{ notice }}</v-alert>
    <v-alert v-if="jobMessage" type="info" variant="tonal" class="mb-3">
      <div class="d-flex align-center ga-2">
        <v-progress-circular indeterminate size="18" width="2" color="primary" />
        <span class="pt-wrap-text">{{ jobMessage }}</span>
      </div>
    </v-alert>

    <!-- 顶部概览与保种/自动清理设置入口 -->
    <v-card variant="outlined" rounded="lg" class="pa-3 mb-3">
      <div class="d-flex flex-wrap align-center justify-space-between ga-2">
        <div class="d-flex flex-wrap align-center ga-2">
          <v-chip :color="savedAutomaticCleanupActive ? 'success' : 'secondary'" variant="tonal" :prepend-icon="savedAutomaticCleanupActive ? 'mdi-robot-outline' : 'mdi-hand-back-left-outline'">
            {{ savedAutomaticCleanupActive ? (savedCfg.cleanup_timing_policy === 'after_verified' ? '清理方式：核验后自动执行' : '清理方式：达标后自动执行') : (legacyAutoCleanupPaused ? '清理方式：升级已暂停自动删除（需重新保存确认）' : '清理方式：人工勾选后执行') }}
          </v-chip>
          <v-chip size="small" color="primary" variant="outlined">
            策略：{{ savedTimingOption.label }}
          </v-chip>
          <v-chip v-if="configDirty" size="small" color="warning" variant="tonal" prepend-icon="mdi-content-save-alert-outline">
            有未保存修改
          </v-chip>
        </div>
        <div class="d-flex flex-wrap ga-2">
          <v-btn
            variant="tonal"
            color="secondary"
            prepend-icon="mdi-folder-search-outline"
            class="pt115-action-btn"
            :loading="scanningOrphans"
            @click="scanOrphans"
          >扫描整理目录存量残留</v-btn>
          <v-btn
            variant="tonal"
            color="primary"
            :prepend-icon="settingsOpen ? 'mdi-chevron-up' : 'mdi-tune'"
            class="pt115-action-btn"
            @click="settingsOpen = !settingsOpen"
          >{{ settingsOpen ? '收起清理设置' : '清理设置' }}</v-btn>
          <v-btn variant="outlined" prepend-icon="mdi-refresh" class="pt115-action-btn" :loading="loading" @click="loadAll">刷新</v-btn>
        </div>
      </div>

      <!-- 内置保种与自动清理设置表单 -->
      <v-expand-transition>
        <div v-if="settingsOpen" class="mt-3 pt-3" style="border-top: 1px solid rgba(var(--v-theme-on-surface), .12);">
          <div class="d-flex flex-wrap align-center ga-2 mb-3">
            <strong class="text-body-2">选择删种方式：</strong>
            <v-btn
              v-for="opt in timingOptions"
              :key="opt.key"
              :color="cfg.cleanup_timing_policy === opt.key ? 'primary' : 'default'"
              :variant="cfg.cleanup_timing_policy === opt.key ? 'flat' : 'tonal'"
              rounded="pill"
              :prepend-icon="opt.icon"
              class="pt115-pill-btn"
              @click="selectTimingPolicy(opt.key)"
            >{{ opt.label }}</v-btn>
          </div>
          <v-alert v-if="cfg.cleanup_timing_policy === 'after_seed'" type="info" variant="tonal" density="comfortable" class="mb-3">
            保种时长和分享率必须同时达标，才允许清理。分享率设为 0 表示不设分享率门槛。
          </v-alert>
          <v-alert v-else-if="cfg.cleanup_timing_policy === 'after_verified'" type="warning" variant="tonal" density="comfortable" class="mb-3">
            核验完成后立即允许清理，仍会保留上传、MP 整理、云端/STRM 完整性、元数据和共享文件保护。
          </v-alert>
          <v-row dense class="mb-2">
            <v-col v-if="cfg.cleanup_timing_policy === 'after_seed'" cols="12" sm="6" md="3">
              <v-text-field v-model.number="cfg.min_seed_hours" type="number" label="最低保种时长（小时）" variant="outlined" density="comfortable" hide-details />
            </v-col>
            <v-col v-if="cfg.cleanup_timing_policy === 'after_seed'" cols="12" sm="6" md="3">
              <v-text-field v-model.number="cfg.min_ratio" type="number" step="0.1" label="最低分享率（0=不限）" variant="outlined" density="comfortable" hide-details />
            </v-col>
            <v-col cols="12" sm="6" md="3">
              <v-text-field v-model.number="cfg.delay_cleanup_minutes" type="number" min="0" label="核验后冷却期（分钟，0=不等待）" variant="outlined" density="comfortable" hide-details />
            </v-col>
          </v-row>
          <div class="d-flex flex-wrap align-center justify-space-between ga-3 mt-2 pt-3 pt-cleanup-settings-footer" style="border-top: 1px solid rgba(var(--v-theme-on-surface), .08);">
            <div style="min-width: 0; flex: 1;">
              <v-switch
                v-if="cfg.cleanup_timing_policy === 'after_seed'"
                v-model="cfg.auto_cleanup_enabled"
                label="达标后自动删除种子、下载源文件和已发现的硬链接资源"
                color="error"
                hide-details
                density="comfortable"
              />
              <span v-else-if="cfg.cleanup_timing_policy === 'after_verified'" class="pt115-meta-text text-medium-emphasis">
                已选择核验完成后立即删，无需配置保种时长与分享率门槛。
              </span>
              <span v-else class="pt115-meta-text text-medium-emphasis">
                已选择仅手动删，所有清理均需在下方手动勾选执行。
              </span>
            </div>
            <div class="ms-auto">
              <v-btn color="primary" variant="flat" prepend-icon="mdi-content-save" class="pt115-action-btn" :loading="savingConfig" @click="saveCleanupSettings">
                保存保种与清理设置
              </v-btn>
            </div>
          </div>
        </div>
      </v-expand-transition>
    </v-card>

    <v-alert v-if="reconciledItems.length > 0" type="warning" variant="tonal" class="mb-3 pt-reconcile-alert">
      检测到 <strong>{{ reconciledItems.length }}</strong> 项此前误标为「已清理」，但本地文件或 qB 种子仍在，已自动恢复为待清理状态（未自动删除），请核对后按需重新勾选执行。
    </v-alert>
    <v-alert
      v-if="reconcileDiagnostics && ((reconcileDiagnostics.qb_errors && reconcileDiagnostics.qb_errors.length) || reconcileDiagnostics.write_error)"
      type="error"
      variant="tonal"
      class="mb-3 pt-reconcile-diag-error"
    >
      <div><strong>假清理对账诊断异常：</strong></div>
      <div v-if="reconcileDiagnostics.write_error">{{ reconcileDiagnostics.write_error }}</div>
      <div v-for="(qerr, idx) in (reconcileDiagnostics.qb_errors || [])" :key="idx">{{ qerr }}</div>
    </v-alert>

    <!-- 批量核验结果去向汇总（点击可直达对应分区） -->
    <v-card v-if="verifySummary" variant="tonal" color="info" rounded="lg" class="pa-3 mb-3 pt-verify-summary">
      <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-2">
        <strong class="text-body-2">
          最近批量核验去向汇总（已核验 {{ verifySummary.checked }}/{{ verifySummary.total }} · 通过 {{ verifySummary.verified }} · 失败 {{ verifySummary.failed }}）
        </strong>
        <v-btn size="x-small" variant="text" icon="mdi-close" @click="verifySummary = null" />
      </div>
      <div class="d-flex flex-wrap ga-2">
        <v-btn size="small" color="success" variant="tonal" prepend-icon="mdi-check-decagram-outline" @click="scrollToSection('pt-cleanup-eligible-sec')">
          通过且可清理 ({{ verifySummary.eligibleCount }})
        </v-btn>
        <v-btn size="small" color="primary" variant="tonal" prepend-icon="mdi-timer-sand" @click="scrollToSection('pt-cleanup-blocked-sec')">
          通过但等延迟缓冲 ({{ verifySummary.waitingDelayCount }}<span v-if="verifySummary.minDelayMin"> · 最短还差 {{ verifySummary.minDelayMin }} 分钟</span>)
        </v-btn>
        <v-btn size="small" color="secondary" variant="tonal" prepend-icon="mdi-history" @click="scrollToSection('pt-cleanup-runs-sec')">
          清理记录 ({{ runs.length }})
        </v-btn>
        <v-btn size="small" color="warning" variant="tonal" prepend-icon="mdi-shield-alert-outline" @click="scrollToSection('pt-cleanup-blocked-sec')">
          失败 / 其他保护 ({{ verifySummary.otherBlockedCount }})
        </v-btn>
      </div>
    </v-card>

    <!-- 整理目录存量残留（插件启用前/非订阅资源 & 无视频空刮削目录） -->
    <v-card v-if="orphanScan" variant="outlined" rounded="lg" class="mb-3 pt-orphan-card">
      <v-card-title class="d-flex flex-wrap align-center justify-space-between ga-2 py-3 px-4">
        <div class="d-flex align-center ga-2">
          <span class="pt115-icon-badge pt115-icon-badge--blue"><v-icon size="16" icon="mdi-folder-search-outline" /></span>
          <span class="text-subtitle-1 font-weight-bold">整理目录存量残留</span>
          <v-chip size="small" color="success" variant="tonal">可安全清理视频 {{ orphanScan.safe_video_count || 0 }}</v-chip>
          <v-chip size="small" color="warning" variant="tonal">空刮削目录 {{ orphanScan.sidecar_dir_count || 0 }}</v-chip>
        </div>
        <div class="d-flex flex-wrap ga-2">
          <v-btn
            size="small"
            color="error"
            variant="flat"
            prepend-icon="mdi-broom"
            :loading="cleaningOrphans"
            :disabled="!(selectedOrphanVideos.size + selectedOrphanDirs.size)"
            @click="confirmOrphanDialog = true"
          >清理已选存量残留 ({{ selectedOrphanVideos.size + selectedOrphanDirs.size }})</v-btn>
          <v-btn size="x-small" variant="text" icon="mdi-close" @click="orphanScan = null" />
        </div>
      </v-card-title>
      <v-divider />
      <v-card-text v-if="!(orphanScan.orphan_videos || []).length && !(orphanScan.sidecar_dirs || []).length" class="text-center py-4 text-medium-emphasis">
        整理目录干净，未发现存量孤立视频或无视频刮削目录。
      </v-card-text>
      <div v-else class="pa-3 d-flex flex-column ga-2">
        <v-card v-for="v in (orphanScan.orphan_videos || [])" :key="v.path" variant="outlined" rounded="lg" class="pa-3">
          <div class="d-flex flex-wrap align-center justify-space-between ga-2">
            <div class="d-flex align-center ga-3" style="min-width: 0; flex: 1;">
              <input
                type="checkbox"
                class="pt115-checkbox"
                :disabled="!v.safe_to_clean"
                :checked="selectedOrphanVideos.has(v.path)"
                @change="toggleOrphanVideo(v.path)"
              />
              <div style="min-width: 0;">
                <strong class="text-body-2 pt-wrap-text d-block">{{ v.name }}</strong>
                <div class="pt115-meta-text" :class="v.safe_to_clean ? 'text-success' : 'text-warning'">{{ v.reason }}</div>
                <div class="pt115-meta-text text-medium-emphasis pt-wrap-text">{{ v.path }}</div>
              </div>
            </div>
            <div class="d-flex align-center ga-2 ms-auto">
              <v-chip size="x-small" :color="v.safe_to_clean ? 'success' : 'warning'" variant="tonal">
                {{ v.safe_to_clean ? '已核验115+STRM' : '保护中' }}
              </v-chip>
              <span class="pt115-meta-text"><strong>{{ fmtBytes(v.size) }}</strong></span>
            </div>
          </div>
        </v-card>
        <v-card v-for="d in (orphanScan.sidecar_dirs || [])" :key="d.path" variant="tonal" rounded="lg" class="pa-3">
          <div class="d-flex flex-wrap align-center justify-space-between ga-2">
            <div class="d-flex align-center ga-3" style="min-width: 0; flex: 1;">
              <input
                type="checkbox"
                class="pt115-checkbox"
                :checked="selectedOrphanDirs.has(d.path)"
                @change="toggleOrphanDir(d.path)"
              />
              <div style="min-width: 0;">
                <strong class="text-body-2 pt-wrap-text d-block">空刮削目录：{{ d.name }}</strong>
                <div class="pt115-meta-text text-medium-emphasis pt-wrap-text">
                  含 {{ d.file_count }} 个伴随文件（{{ (d.sample_files || []).join('、') }}）· {{ d.path }}
                </div>
              </div>
            </div>
            <span class="pt115-meta-text ms-auto">{{ fmtBytes(d.size) }}</span>
          </div>
        </v-card>
      </div>
    </v-card>

    <!-- 分组 1：可安全清理（勾选 + 模拟预览 + 立即彻底清理已选） -->
    <v-card id="pt-cleanup-eligible-sec" variant="outlined" rounded="lg" class="mb-3">
      <v-card-title class="d-flex flex-wrap align-center justify-space-between ga-2 py-3 px-4">
        <div class="d-flex align-center ga-2">
          <span class="pt115-icon-badge pt115-icon-badge--green"><v-icon size="16" icon="mdi-check-decagram-outline" /></span>
          <span class="text-subtitle-1 font-weight-bold text-success">可安全清理</span>
          <span class="pt115-meta-text text-medium-emphasis">全部已通过安全检查，可放心清理</span>
          <v-chip size="small" color="success" variant="flat">{{ eligibleItems.length }} 项</v-chip>
          <span v-if="selectedEligibleItems.length" class="pt115-meta-text text-medium-emphasis">
            已选 {{ selectedEligibleItems.length }} 项 · 预计腾出 <strong>{{ fmtBytes(selectedTotalBytes) }}</strong>
          </span>
        </div>
        <div class="d-flex flex-wrap ga-2">
          <v-btn size="small" :variant="sortBySize ? 'flat' : 'tonal'" :color="sortBySize ? 'primary' : 'default'" prepend-icon="mdi-sort-descending" class="pt115-pill-btn" :disabled="!eligibleItems.length" @click="sortBySize = !sortBySize">按腾出大小</v-btn>
          <v-btn size="small" variant="tonal" class="pt115-pill-btn" :disabled="!eligibleItems.length" @click="selectAllEligible">全选</v-btn>
          <v-btn size="small" variant="tonal" class="pt115-pill-btn" :disabled="!selectedEligibleItems.length" @click="clearSelection">取消全选</v-btn>
          <v-btn size="small" color="primary" variant="tonal" prepend-icon="mdi-eye-check-outline" class="pt115-action-btn" :disabled="!eligibleItems.length" :loading="running" @click="runCleanup(true)">
            模拟预览
          </v-btn>
          <v-btn
            size="small"
            color="error"
            variant="flat"
            prepend-icon="mdi-broom"
            class="pt115-action-btn"
            :disabled="!selectedEligibleItems.length"
            :loading="running"
            @click="confirmLiveDialog = true"
          >立即彻底清理已选 ({{ selectedEligibleItems.length }})</v-btn>
        </div>
      </v-card-title>
      <v-divider />
      <v-card-text v-if="!eligibleItems.length" class="text-center py-5 text-medium-emphasis">
        当前没有满足全部安全条件、可立刻清理的项目。
      </v-card-text>
      <div v-else class="pa-3 d-flex flex-column ga-2">
        <v-card v-for="item in pagedEligible.items" :key="item.pipeline_id" variant="outlined" rounded="lg" class="pa-3 pt115-cleanup-row">
          <div class="d-flex flex-wrap align-center justify-space-between ga-3 pt-cleanup-row">
            <div class="d-flex align-center ga-3" style="min-width: 0; flex: 1;">
              <input
                type="checkbox"
                class="pt115-checkbox"
                :checked="selectedIds.has(item.pipeline_id)"
                @change="toggleSelect(item.pipeline_id)"
              />
              <div style="min-width: 0;">
                <strong class="text-body-1 pt-wrap-text d-block">{{ item.title }}</strong>
                <div v-if="item.reconciled_false_clean" class="pt115-meta-text text-warning mt-1">
                  此前误标已清理，文件仍在
                </div>
              </div>
            </div>
            <div class="d-flex flex-wrap align-center justify-end ga-2 ms-auto">
              <v-chip
                v-if="item.evidence_label"
                size="small"
                :color="item.evidence_type === 'strict_sha1' ? 'success' : (item.evidence_type === 'pickcode_size' ? 'info' : 'secondary')"
                variant="tonal"
              >
                {{ item.evidence_label }}
              </v-chip>
              <v-chip
                v-if="item.manual_eligible && item.auto_eligible === false"
                size="small"
                color="warning"
                variant="tonal"
              >
                仅手动可删
              </v-chip>
              <v-chip
                v-if="item.ffprobe_required && !item.ffprobe_checked"
                size="small"
                color="error"
                variant="tonal"
              >
                未探测
              </v-chip>
              <v-chip v-if="item.site_name" size="small" variant="outlined">{{ item.site_name }}</v-chip>
              <span class="pt115-meta-text">预计腾出 <strong>{{ fmtBytes(item.estimated_freed_bytes) }}</strong></span>
              <v-btn size="small" variant="text" :prepend-icon="expandedIds.has(item.pipeline_id) ? 'mdi-chevron-up' : 'mdi-chevron-down'" @click="toggleExpand(item.pipeline_id)">
                技术详情
              </v-btn>
            </div>
          </div>
          <v-expand-transition>
            <div v-if="expandedIds.has(item.pipeline_id)" class="mt-2 pt-2 d-flex flex-wrap ga-2" style="border-top: 1px solid rgba(var(--v-theme-on-surface), .12);">
              <v-chip v-for="g in item.gates" :key="g.key" size="small" color="success" variant="tonal">
                ✓ {{ g.label }}：{{ g.detail }}
              </v-chip>
            </div>
          </v-expand-transition>
        </v-card>
        <div v-if="pagedEligible.totalPages > 1" class="pt115-list-pager">
          <span class="pt115-meta-text text-medium-emphasis">第 {{ pagedEligible.page }} / {{ pagedEligible.totalPages }} 页（共 {{ pagedEligible.total }} 项）</span>
          <v-pagination v-model="eligiblePage" :length="pagedEligible.totalPages" :total-visible="5" density="compact" />
        </div>
      </div>
    </v-card>

    <!-- 分组 2：暂不能清理 -->
    <v-card id="pt-cleanup-blocked-sec" variant="outlined" rounded="lg" class="mb-3">
      <v-card-title class="d-flex flex-wrap align-center justify-space-between ga-2 py-3 px-4">
        <div class="d-flex align-center ga-2">
          <span class="pt115-section-title">
            <span class="pt115-icon-badge pt115-icon-badge--amber"><v-icon size="16" icon="mdi-shield-alert-outline" /></span>
            <span>暂不能清理（安全保护中）</span>
          </span>
          <v-chip size="small" color="warning" variant="tonal">{{ blockedItems.length }} 项</v-chip>
        </div>
        <div class="d-flex flex-wrap align-center ga-2">
          <v-btn
            v-if="blockedItems.length > 0 && !batchVerifying"
            size="small"
            color="primary"
            variant="flat"
            prepend-icon="mdi-shield-check"
            class="pt115-action-btn"
            :disabled="loading || running || Boolean(verifyingId)"
            @click="verifyAllBlocked"
          >
            批量核验全部暂不能清理项 ({{ blockedItems.length }})
          </v-btn>
          <v-btn
            v-else-if="batchVerifying"
            size="small"
            color="error"
            variant="tonal"
            prepend-icon="mdi-stop-circle-outline"
            class="pt115-action-btn"
            :loading="batchVerifyCancelling"
            :disabled="!batchVerifyJobId"
            @click="cancelBatchVerify"
          >
            取消核验
          </v-btn>
        </div>
      </v-card-title>
      <div v-if="batchVerifying" class="px-4 pb-3">
        <v-card variant="tonal" color="info" rounded="lg" class="pa-3">
          <v-progress-linear
            :indeterminate="!batchVerifyProgress.total"
            :model-value="batchVerifyProgress.total ? Math.min(100, (batchVerifyProgress.processed / batchVerifyProgress.total) * 100) : 0"
            color="primary"
            rounded
            height="6"
            class="mb-2"
          />
          <div class="d-flex flex-wrap align-center ga-2 mb-1">
            <v-chip size="small" color="primary" variant="flat">strict 云端核验中（仅核验不删除）</v-chip>
            <v-chip size="small" variant="outlined">已核验 {{ batchVerifyProgress.processed }} / {{ batchVerifyProgress.total }}</v-chip>
            <v-chip size="small" color="success" variant="tonal">通过 {{ batchVerifyProgress.verified }}</v-chip>
            <v-chip v-if="batchVerifyProgress.failed" size="small" color="error" variant="tonal">失败 {{ batchVerifyProgress.failed }}</v-chip>
            <v-chip v-if="batchVerifyProgress.currentPath" size="small" variant="outlined">当前：{{ batchVerifyProgress.currentPath }}</v-chip>
          </div>
          <div class="pt115-meta-text text-medium-emphasis pt-wrap-text">{{ batchVerifyProgress.message }}</div>
        </v-card>
      </div>
      <v-divider />
      <v-card-text v-if="!blockedItems.length" class="text-center py-5 text-medium-emphasis">
        暂无被安全规则拦截的项目。
      </v-card-text>
      <div v-else class="pa-3 d-flex flex-column ga-2">
        <v-card v-for="item in pagedBlocked.items" :key="item.pipeline_id" variant="outlined" rounded="lg" class="pa-3">
          <div class="d-flex flex-wrap align-center justify-space-between ga-3 pt-cleanup-row">
            <div style="min-width: 0; flex: 1;">
              <strong class="text-body-1 pt-wrap-text d-block">{{ item.title }}</strong>
              <div class="pt115-meta-text text-warning mt-1">
                原因：{{ item.summary_reason }}
              </div>
            </div>
            <div class="d-flex flex-wrap align-center justify-end ga-2 ms-auto">
              <v-chip v-if="item.ffprobe_required && !item.ffprobe_checked" size="small" color="error" variant="tonal">
                未探测
              </v-chip>
              <v-chip v-if="delayRemainingSec(item) > 0" size="small" color="info" variant="tonal" prepend-icon="mdi-timer-sand">
                冷静期剩余 {{ fmtCountdown(delayRemainingSec(item)) }}
              </v-chip>
              <v-chip v-if="item.site_name" size="small" variant="tonal">{{ item.site_name }}</v-chip>
              <v-btn
                size="small"
                color="primary"
                variant="flat"
                prepend-icon="mdi-shield-check-outline"
                :loading="verifyingId === item.pipeline_id"
                :disabled="batchVerifying || (Boolean(verifyingId) && verifyingId !== item.pipeline_id)"
                @click="quickVerify(item)"
              >去核验</v-btn>
              <v-btn size="small" variant="text" :prepend-icon="expandedIds.has(item.pipeline_id) ? 'mdi-chevron-up' : 'mdi-chevron-down'" @click="toggleExpand(item.pipeline_id)">
                技术详情 ({{ item.passed_count }}/{{ item.total_gates }})
              </v-btn>
            </div>
          </div>
          <v-expand-transition>
            <div v-if="expandedIds.has(item.pipeline_id)" class="mt-2 pt-2 d-flex flex-wrap ga-2" style="border-top: 1px solid rgba(var(--v-theme-on-surface), .12);">
              <v-chip v-for="g in item.gates" :key="g.key" size="small" :color="g.passed ? 'success' : 'error'" variant="tonal">
                {{ g.passed ? '✓' : '✗' }} {{ g.label }}：{{ g.detail }}
              </v-chip>
            </div>
          </v-expand-transition>
        </v-card>
        <div v-if="pagedBlocked.totalPages > 1" class="pt115-list-pager">
          <span class="pt115-meta-text text-medium-emphasis">第 {{ pagedBlocked.page }} / {{ pagedBlocked.totalPages }} 页（共 {{ pagedBlocked.total }} 项）</span>
          <v-pagination v-model="blockedPage" :length="pagedBlocked.totalPages" :total-visible="5" density="compact" />
        </div>
      </div>
    </v-card>

    <!-- 清理历史记录（含折叠的对账诊断入口） -->
    <v-card id="pt-cleanup-runs-sec" variant="outlined" rounded="lg">
      <v-card-title class="d-flex flex-wrap align-center justify-space-between ga-2 py-3 px-4">
        <span class="pt115-section-title">
          <span class="pt115-icon-badge pt115-icon-badge--pink"><v-icon size="16" icon="mdi-history" /></span>
          <span>清理记录</span>
        </span>
        <v-btn
          v-if="reconcileDiagnostics && reconcileDiagnostics.checked_tasks > 0"
          size="x-small"
          variant="text"
          class="text-medium-emphasis"
          :prepend-icon="diagOpen ? 'mdi-chevron-up' : 'mdi-chevron-down'"
          @click="diagOpen = !diagOpen"
        >
          对账诊断（检查 {{ reconcileDiagnostics.checked_tasks }} · 残留 {{ (reconcileDiagnostics.exists_on_disk_count || 0) + (reconcileDiagnostics.mp_library_hit_count || 0) }}）
        </v-btn>
      </v-card-title>
      <v-expand-transition>
        <div
          v-if="diagOpen && reconcileDiagnostics && reconcileDiagnostics.checked_tasks > 0"
          class="px-4 pb-2 pt115-meta-text text-medium-emphasis pt-reconcile-diag"
        >
          <div>
            对账检查 {{ reconcileDiagnostics.checked_tasks }} 项：磁盘存在 {{ reconcileDiagnostics.exists_on_disk_count || 0 }} · 整理目录残留 {{ reconcileDiagnostics.mp_library_hit_count || 0 }} · qB仍在 {{ reconcileDiagnostics.qb_exists_count || 0 }} · 路径为空 {{ reconcileDiagnostics.empty_path_count || 0 }} · 容器不可见 {{ reconcileDiagnostics.container_invisible_count || 0 }}
          </div>
          <div v-if="reconcileDiagnostics.container_invisible_count > 0 && (reconcileDiagnostics.sample_invisible_paths || []).length" class="mt-1 pt-reconcile-sample">
            不可见路径样本：<code>{{ reconcileDiagnostics.sample_invisible_paths[0] }}</code>
            <span v-if="samplePathAlreadyMounted">（该目录已在容器内挂载，文件当前不存在，无需配置 path_maps）</span>
            <span v-else-if="!(reconcileDiagnostics.configured_path_maps || []).length">（未配置 path_maps，如为宿主机/qB路径请补充映射）</span>
          </div>
        </div>
      </v-expand-transition>
      <v-divider />
      <v-card-text v-if="!runs.length" class="text-center py-5 text-medium-emphasis">暂无清理记录。</v-card-text>
      <div v-else class="pa-3 d-flex flex-column ga-2">
        <v-card v-for="r in pagedRuns.items" :key="r.run_id" variant="outlined" rounded="lg" class="pa-3">
          <div class="d-flex flex-wrap align-center justify-space-between ga-2" role="button" tabindex="0" @click="toggleRunExpand(r.run_id)" @keydown.enter="toggleRunExpand(r.run_id)">
            <div class="d-flex flex-wrap align-center ga-2">
              <v-chip size="small" :color="r.mode === 'live' ? 'error' : 'info'" variant="flat">
                {{ r.mode === 'live' ? '彻底清理' : '模拟预览' }}
              </v-chip>
            </div>
            <div class="d-flex flex-wrap ga-3 pt115-meta-text">
              <span>处理 {{ r.cleaned_count }} / 暂留 {{ r.blocked_count }}</span>
              <span>逻辑删除 <strong>{{ fmtBytes(r.logical_bytes) }}</strong></span>
              <span class="text-success">实际腾出 <strong>{{ fmtBytes(r.freed_bytes) }}</strong></span>
              <v-icon size="18">{{ expandedRunIds.has(r.run_id) ? 'mdi-chevron-up' : 'mdi-chevron-down' }}</v-icon>
            </div>
          </div>
          <v-expand-transition>
            <div v-if="expandedRunIds.has(r.run_id)" class="mt-3 pt-3" style="border-top: 1px solid rgba(var(--v-theme-on-surface), .12);">
              <div v-if="!(r.details || []).length" class="text-medium-emphasis">没有可展示的明细。</div>
              <div v-for="detail in (r.details || [])" :key="`${r.run_id}-${detail.pipeline_id}`" class="py-2">
                <div class="d-flex flex-wrap align-center ga-2">
                  <strong class="pt-wrap-text">{{ detail.title || detail.pipeline_id }}</strong>
                  <v-chip
                    size="x-small"
                    :color="detail.action === 'failed' ? 'error' : (detail.action === 'blocked' ? 'warning' : 'success')"
                    variant="tonal"
                  >
                    {{ detail.action === 'failed' ? '清理失败' : (detail.action === 'blocked' ? '暂留' : (detail.action === 'dry_run_eligible' ? '模拟可清理' : '已清理')) }}
                  </v-chip>
                  <span class="pt115-meta-text">逻辑 {{ fmtBytes(detail.logical_bytes) }} · 实际 {{ fmtBytes(detail.freed_bytes) }}</span>
                </div>
                <div v-if="detail.verify_result" class="pt115-meta-text mt-1" :class="detail.action === 'failed' ? 'text-error' : 'text-medium-emphasis'">
                  复核结果：{{ detail.verify_result }}
                </div>
                <div v-if="detail.reasons?.length" class="pt115-meta-text text-warning mt-1">{{ detail.reasons.join('；') }}</div>
                <div v-if="detail.residual_paths?.length" class="pt115-meta-text text-error mt-1">
                  <div>残留未删路径：</div>
                  <div v-for="rp in detail.residual_paths" :key="rp">{{ rp }}</div>
                </div>
                <div v-if="detail.paths?.length" class="pt115-meta-text text-medium-emphasis mt-1 pt-cleanup-paths">
                  <div v-for="path in detail.paths" :key="path">{{ path }}</div>
                </div>
              </div>
            </div>
          </v-expand-transition>
        </v-card>
        <div v-if="pagedRuns.totalPages > 1" class="pt115-list-pager">
          <span class="pt115-meta-text text-medium-emphasis">第 {{ pagedRuns.page }} / {{ pagedRuns.totalPages }} 页（共 {{ pagedRuns.total }} 条）</span>
          <v-pagination v-model="runsPage" :length="pagedRuns.totalPages" :total-visible="5" density="compact" />
        </div>
      </div>
    </v-card>

    <!-- 二次确认弹窗：存量残留清理 -->
    <v-dialog v-model="confirmOrphanDialog" max-width="480">
      <v-card rounded="lg">
        <v-card-title class="text-error font-weight-bold">确认清理已选 {{ selectedOrphanVideos.size + selectedOrphanDirs.size }} 项存量残留？</v-card-title>
        <v-card-text class="pt115-meta-text text-medium-emphasis">
          将删除已核验 115+STRM 的存量视频（{{ selectedOrphanVideos.size }} 个）及无视频刮削目录（{{ selectedOrphanDirs.size }} 个），绝不影响 115 云端与本地 STRM 文件。
        </v-card-text>
        <v-card-actions class="justify-end">
          <v-btn variant="text" @click="confirmOrphanDialog = false">取消</v-btn>
          <v-btn color="error" variant="flat" @click="cleanSelectedOrphans">确认清理</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <!-- 二次确认弹窗：展示将删除的片名与预计释放空间 -->
    <v-dialog v-model="confirmLiveDialog" max-width="540">
      <v-card rounded="lg">
        <v-card-title class="text-error font-weight-bold">确认立即彻底清理已选 {{ selectedEligibleItems.length }} 项？</v-card-title>
        <v-card-text>
          <div class="mb-2">
            预计释放本地硬盘空间：<strong class="text-success">{{ fmtBytes(selectedTotalBytes) }}</strong>
          </div>
          <div class="pt115-meta-text text-medium-emphasis mb-2">
            将一次性删除以下种子的 qB 任务、下载源文件及 MP 整理硬链（115 云端影片与 STRM 均已核验就绪，绝不会受影响）：
          </div>
          <v-list density="compact" class="rounded-lg" style="max-height: 220px; overflow-y: auto; border: 1px solid rgba(var(--v-theme-on-surface), .12);">
            <v-list-item v-for="it in selectedEligibleItems" :key="it.pipeline_id">
              <v-list-item-title class="pt-wrap-text">{{ it.title }}</v-list-item-title>
              <template #append>
                <span class="pt115-meta-text text-medium-emphasis">{{ fmtBytes(it.estimated_freed_bytes) }}</span>
              </template>
            </v-list-item>
          </v-list>
        </v-card-text>
        <v-card-actions class="justify-end">
          <v-btn variant="text" @click="confirmLiveDialog = false">取消</v-btn>
          <v-btn color="error" variant="flat" @click="runCleanup(false)">确认彻底清理</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </div>
</template>
