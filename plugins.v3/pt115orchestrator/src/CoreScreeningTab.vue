<script setup>
import { computed, onMounted, onUnmounted, ref, shallowRef, watch } from 'vue'
import Feedback from './Feedback.vue'
import { failure, request } from './feedback.js'
import {
  DEFAULT_SCREEN_PAGE_SIZE,
  EXECUTE_BATCH_SIZE,
  KEEP_SUB_FILTERS,
  PRIMARY_VIEW_FILTERS,
  filterScreenedItems,
  flattenDisplayRows,
  formatBytes,
  formatRulePriorityLabel,
  formatUpgradeDelta,
  groupScreenedItems,
  isKeepSubFilterVisible,
  normalizeKeepGroupReason,
  paginateRows,
  resolveKeepReasonCode,
  resolveViewLabel,
  screeningResultSignature,
} from './coreLoop.js'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const emit = defineEmits(['executed'])

const loading = ref(false)
const executing = ref(false)
const probingId = ref('')
const recomputingKey = ref('')
const batchProbing = ref(false)
const realWriteEnabled = ref(false)
const confirmLiveDialog = ref(false)
const feedback = ref(null)
const activeJob = ref(null)
const execJob = ref(null)
const execCancelling = ref(false)
const lastExecFailedIds = ref([])
const lastExecModeLive = ref(false)
const EXEC_FAIL_DISMISS_KEY = 'pt115:dismissed_exec_fail_job'
const dismissedExecFailJobId = ref('')
try {
  dismissedExecFailJobId.value = window?.sessionStorage?.getItem(EXEC_FAIL_DISMISS_KEY) || ''
} catch (_) {}

const showExecFailBanner = computed(() => (
  !executing.value
  && lastExecFailedIds.value.length > 0
  && (!execJob.value?.job_id || execJob.value.job_id !== dismissedExecFailJobId.value)
))

function dismissExecFailBanner() {
  const jid = String(execJob.value?.job_id || '__manual_dismiss__')
  dismissedExecFailJobId.value = jid
  try {
    window?.sessionStorage?.setItem(EXEC_FAIL_DISMISS_KEY, jid)
  } catch (_) {}
}
const AUTO_PROBE_STORAGE_KEY = 'pt115:auto_probe_after_screen'
const autoProbeAfterScreen = ref(false)
let autoProbeHydrating = false
try {
  autoProbeAfterScreen.value = window?.localStorage?.getItem(AUTO_PROBE_STORAGE_KEY) === '1'
} catch (_) {}
watch(autoProbeAfterScreen, async val => {
  try {
    window?.localStorage?.setItem(AUTO_PROBE_STORAGE_KEY, val ? '1' : '0')
  } catch (_) {}
  if (autoProbeHydrating) return
  try {
    await request(props.api.post(`${base.value}/core/config/auto-probe`, { enabled: Boolean(val) }))
  } catch (_) {}
})
const batchProbeJob = ref(null)
const decisionFilter = ref('PENDING')
const grouped = ref(true)
const expandedGroups = ref({})
const expandedSingleIds = ref({})
const expandedReasonGroups = ref({})
const result = shallowRef(null)
const currentScreenJobId = ref('')
const PROBE_FAIL_DISMISS_KEY = 'pt115:dismissed_probe_fail_sig'
const dismissedProbeFailSig = ref('')
try {
  dismissedProbeFailSig.value = window?.localStorage?.getItem(PROBE_FAIL_DISMISS_KEY) || ''
} catch (_) {}

const serverPaged = ref(false)
const serverItems = shallowRef([])
const serverReasonGroups = ref([])
const reasonGroupStates = ref({})
const reasonGroupClientLimit = ref({})
const REASON_GROUP_PAGE_SIZE = 100
const serverTotal = ref(0)
const serverTotalGroups = ref(0)
const serverPageGroups = ref(0)
const serverSelectableTotal = ref(0)
const serverTotalPages = ref(1)
const pageLoading = ref(false)
const selectAllMode = ref(false)
const excludedIds = ref([])
const lastResultSignature = ref('')
const selectedIds = ref([])
const page = ref(1)
const pageSize = ref(DEFAULT_SCREEN_PAGE_SIZE)
const PAGE_SIZE_OPTIONS = [25, 50, 100]

let pollTimer = null
let execPollTimer = null
let batchProbePollTimer = null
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

function isAutoActionable(row) {
  return Boolean(row && !row.executed && (row.decision === 'ADD' || row.decision === 'UPGRADE'))
}

function isSelectable(row) {
  if (!row || row.executed) return false
  if (row.decision === 'ADD' || row.decision === 'UPGRADE') return true
  if (row.decision === 'KEEP_IN_PACKAGE') {
    const code = resolveKeepReasonCode(row)
    return Boolean(row.work_key && code !== 'unrecognized_or_excluded' && row.manual_eligible !== false)
  }
  return false
}

function decisionMeta(item) {
  if (item?.executed) return { label: '已执行', color: 'success', icon: 'mdi-check-circle' }
  if (item?.decision === 'ADD') return { label: '新增入库', color: 'primary', icon: 'mdi-plus-circle-outline' }
  if (item?.decision === 'UPGRADE') return { label: '洗版替换', color: 'info', icon: 'mdi-arrow-up-bold-circle-outline' }
  const code = resolveKeepReasonCode(item)
  if (code === 'missing_unmatched') return { label: '缺失·未命中规则', color: 'warning', icon: 'mdi-alert-circle-outline' }
  if (code === 'duplicate_in_package') return { label: '包内重复·已有更优', color: 'default', icon: 'mdi-content-duplicate' }
  if (code === 'unrecognized_or_excluded') return { label: '未识别 / 规则排除', color: 'default', icon: 'mdi-disc-alert' }
  return { label: '不优于现库', color: 'default', icon: 'mdi-package-variant' }
}

const visibleItems = computed(() => (
  serverPaged.value
    ? (serverItems.value || [])
    : filterScreenedItems(result.value?.items || [], decisionFilter.value)
))
const displayCards = computed(() => groupScreenedItems(visibleItems.value, { grouped: grouped.value }))
const primaryViews = PRIMARY_VIEW_FILTERS
const keepFilters = KEEP_SUB_FILTERS
const showKeepSubFilters = computed(() => isKeepSubFilterVisible(decisionFilter.value) || decisionFilter.value === 'KEEP_MISSING_UNPROBED' || decisionFilter.value === 'KEEP_MISSING_PROBED' || decisionFilter.value === 'KEEP_MISSING_PROBE_FAILED')
const isKeepViewActive = computed(() => decisionFilter.value === 'KEEP_ALL' || decisionFilter.value.startsWith('KEEP_'))
const showExecuteActions = computed(() => !isKeepViewActive.value && decisionFilter.value !== 'EXECUTED')
const pendingCount = computed(() => summaryStats.value.add + summaryStats.value.upgrade)
function isPrimaryViewActive(val) {
  if (val === 'KEEP_ALL') return isKeepViewActive.value
  return decisionFilter.value === val
}
function primaryViewCount(val) {
  if (val === '') return summaryStats.value.total
  if (val === 'PENDING') return pendingCount.value
  if (val === 'ADD') return summaryStats.value.add
  if (val === 'UPGRADE') return summaryStats.value.upgrade
  if (val === 'EXECUTED') return summaryStats.value.executed
  if (val === 'KEEP_ALL') return summaryStats.value.keep
  return 0
}
function primaryViewWorks(val) {
  if (val === '') return summaryStats.value.total_works
  if (val === 'PENDING') return summaryStats.value.pending_works
  if (val === 'ADD') return summaryStats.value.add_works
  if (val === 'UPGRADE') return summaryStats.value.upgrade_works
  if (val === 'EXECUTED') return summaryStats.value.executed_works
  if (val === 'KEEP_ALL') return summaryStats.value.keep_works
  return 0
}
function setView(val) {
  decisionFilter.value = val
}
// 展示层分区：待处理 → 缺失/重复/不优于现库 → 已执行 → 未识别/规则排除（留在原大包）
const PARTITION_LABELS = ['待处理（待新增 / 待洗版）', '库内缺失 / 重复 / 不优于现库', '已执行', '留在原大包（未识别 / 规则排除）']
function cardRank(item) {
  if (item?.executed) return 2
  if (item?.decision === 'ADD' || item?.decision === 'UPGRADE') return 0
  if (item?.decision === 'KEEP_IN_PACKAGE' && resolveKeepReasonCode(item) === 'unrecognized_or_excluded') return 3
  return 1
}
function cardFileCount(item) {
  return item?.is_series_group ? Number(item.episode_count || item.episodes?.length || 1) : 1
}
function sectionCountText(items) {
  const files = items.reduce((acc, item) => acc + cardFileCount(item), 0)
  return files === items.length ? `${items.length} 项` : `${items.length} 部/项 · 共 ${files} 个文件`
}
// 相同原因的留在原大包条目（>=3 张卡，含剧集作品组）折叠成组；
// 「全部」视图按分区排序并把已执行折叠成组；「留在原大包」视图按原因折叠一页展示、展开组内按需加载。
const displaySections = computed(() => {
  // 留在原大包 + 服务端模式：直接一页展示全量原因分组，展开某组时按需分页拉取组内条目
  if (isKeepViewActive.value && serverPaged.value) {
    return (serverReasonGroups.value || []).map((g, index) => {
      const key = `reason:${g.reason}`
      const st = reasonGroupStates.value[key] || {}
      const loadedRaw = Array.isArray(st.items) ? st.items : []
      const loadedCards = groupScreenedItems(loadedRaw, { grouped: grouped.value })
      const workCnt = Number(g.work_count || 0)
      const itemCnt = Number(g.item_count || 0)
      const countText = itemCnt > workCnt
        ? `${workCnt} 部（共 ${itemCnt} 项）`
        : `${itemCnt} 项`
      const loadedWorks = grouped.value ? Number(st.loadedWorks || loadedCards.length) : loadedRaw.length
      const totalUnit = grouped.value ? workCnt : itemCnt
      const hasMore = Boolean(st.page > 0 && (st.page < (st.totalPages || 1) || loadedWorks < totalUnit))
      return {
        key,
        index,
        grouped: true,
        kind: 'reason',
        reason: g.reason,
        rawReason: g.raw_reason ?? g.reason,
        items: loadedCards,
        countText,
        totalWorks: workCnt,
        totalItems: itemCnt,
        loadedWorks,
        totalUnit,
        loading: Boolean(st.loading),
        hasMore,
      }
    })
  }
  const allView = decisionFilter.value === ''
  const counts = {}
  for (const item of displayCards.value) {
    if (!item.executed && item.decision === 'KEEP_IN_PACKAGE' && item.reason) {
      const grpReason = normalizeKeepGroupReason(item)
      if (grpReason) counts[grpReason] = (counts[grpReason] || 0) + 1
    }
  }
  const sections = []
  const byReason = {}
  let executedSection = null
  for (const item of displayCards.value) {
    if (allView && item.executed) {
      if (!executedSection) {
        executedSection = { key: 'executed:all', grouped: true, kind: 'executed', reason: '', items: [] }
        sections.push(executedSection)
      }
      executedSection.items.push(item)
      continue
    }
    const reason = !item.executed && item.decision === 'KEEP_IN_PACKAGE' ? (normalizeKeepGroupReason(item) || (isKeepViewActive.value ? '未标注原因' : '')) : ''
    if (reason && (isKeepViewActive.value || counts[reason] >= 3)) {
      if (!byReason[reason]) {
        byReason[reason] = { key: `reason:${reason}`, grouped: true, kind: 'reason', reason, rawReason: reason, items: [] }
        sections.push(byReason[reason])
      }
      byReason[reason].items.push(item)
    } else {
      sections.push({ key: item.is_series_group ? item.group_key : item.object_id, grouped: false, kind: 'single', reason: '', items: [item] })
    }
  }
  for (const [index, section] of sections.entries()) {
    section.index = index
    section.rank = cardRank(section.items[0])
    section.countText = sectionCountText(section.items)
    if (isKeepViewActive.value && section.grouped) {
      const limit = Number(reasonGroupClientLimit.value[section.key] || REASON_GROUP_PAGE_SIZE)
      section.totalUnit = section.items.length
      section.loadedWorks = Math.min(section.items.length, limit)
      section.hasMore = section.items.length > limit
      section.loading = false
      section.items = section.items.slice(0, limit)
    }
  }
  // 全部视图按分区排序；同分区内折叠组在前、单卡在后；其余保持原顺序（稳定排序）
  sections.sort((a, b) => (
    ((allView ? a.rank : 0) - (allView ? b.rank : 0))
    || ((a.grouped ? 0 : 1) - (b.grouped ? 0 : 1))
    || (a.index - b.index)
  ))
  if (allView) {
    const byRank = {}
    for (const section of sections) {
      byRank[section.rank] = byRank[section.rank] || []
      byRank[section.rank].push(...section.items)
    }
    let lastRank = -1
    for (const section of sections) {
      section.showPartitionHead = section.rank !== lastRank
      section.partitionLabel = PARTITION_LABELS[section.rank]
      section.partitionCountText = sectionCountText(byRank[section.rank])
      lastRank = section.rank
    }
  }
  return sections
})

async function loadReasonGroupPage(section, nextPage = 1) {
  if (!serverPaged.value || !currentScreenJobId.value || !section?.reason) return
  const key = section.key
  const prev = reasonGroupStates.value[key] || { items: [], page: 0, totalPages: 1, loadedWorks: 0 }
  reasonGroupStates.value = {
    ...reasonGroupStates.value,
    [key]: { ...prev, loading: true },
  }
  try {
    const viewParam = decisionFilter.value === 'KEEP_ALL' ? 'KEEP_IN_PACKAGE' : decisionFilter.value
    const data = await request(props.api.get(`${base.value}/core/screen/items`, {
      params: {
        job_id: currentScreenJobId.value,
        view: viewParam,
        reason_group: section.reason,
        page: nextPage,
        page_size: REASON_GROUP_PAGE_SIZE,
        group_by_work: grouped.value ? 1 : 0,
      },
    }))
    const incoming = Array.isArray(data?.items) ? data.items : []
    const mergedItems = nextPage > 1 ? [...(prev.items || []), ...incoming] : incoming
    const curLoadedWorks = nextPage > 1
      ? Number(prev.loadedWorks || 0) + Number(data?.page_groups ?? incoming.length)
      : Number(data?.page_groups ?? incoming.length)
    reasonGroupStates.value = {
      ...reasonGroupStates.value,
      [key]: {
        items: mergedItems,
        page: Number(data?.page ?? nextPage),
        totalPages: Math.max(1, Number(data?.total_pages ?? 1)),
        loadedWorks: curLoadedWorks,
        loading: false,
      },
    }
  } catch (error) {
    reasonGroupStates.value = {
      ...reasonGroupStates.value,
      [key]: { ...prev, loading: false },
    }
    feedback.value = { type: 'error', text: failure(error, '展开加载原因分组明细') }
  }
}

function toggleReasonGroup(key, section = null) {
  const nextOpen = !expandedReasonGroups.value[key]
  expandedReasonGroups.value = { ...expandedReasonGroups.value, [key]: nextOpen }
  if (nextOpen && isKeepViewActive.value && serverPaged.value && section) {
    const st = reasonGroupStates.value[key]
    if (!st || (!st.page && !st.loading)) {
      loadReasonGroupPage(section, 1)
    }
  }
}

function loadMoreInReasonGroup(section) {
  if (!section) return
  if (serverPaged.value) {
    const st = reasonGroupStates.value[section.key] || {}
    if (st.loading) return
    loadReasonGroupPage(section, Number(st.page || 1) + 1)
  } else {
    const cur = Number(reasonGroupClientLimit.value[section.key] || REASON_GROUP_PAGE_SIZE)
    reasonGroupClientLimit.value = {
      ...reasonGroupClientLimit.value,
      [section.key]: cur + REASON_GROUP_PAGE_SIZE,
    }
  }
}

const flatDisplayRows = computed(() => {
  const baseRows = flattenDisplayRows(displaySections.value, expandedReasonGroups.value)
  if (!isKeepViewActive.value) return baseRows
  // 在已展开的原因分组末尾插入「加载中 / 加载更多」按需加载行
  const out = []
  const secByKey = new Map(displaySections.value.map(s => [s.key, s]))
  for (let i = 0; i < baseRows.length; i += 1) {
    const row = baseRows[i]
    out.push(row)
    const isLastOfSection = i === baseRows.length - 1 || baseRows[i + 1]?.section?.key !== row.section?.key
    if (isLastOfSection && row.section?.grouped && expandedReasonGroups.value[row.section.key]) {
      const sec = secByKey.get(row.section.key) || row.section
      if (sec.loading || sec.hasMore) {
        out.push({ rowType: 'group-footer', key: `footer:${sec.key}`, section: sec })
      }
    }
  }
  return out
})
const pagedDisplay = computed(() => {
  if (isKeepViewActive.value) {
    // 留在原大包折叠视图不分页：一页展示全部原因组，展开组内按需加载
    const totalWorks = serverPaged.value ? serverTotalGroups.value : displayCards.value.length
    const totalFiles = serverPaged.value ? serverTotal.value : visibleItems.value.length
    return {
      items: flatDisplayRows.value,
      total: totalWorks,
      totalFiles,
      totalReasonGroups: displaySections.value.length,
      start: totalWorks > 0 ? 1 : 0,
      end: totalWorks,
      page: 1,
      pageSize: Math.max(1, totalWorks),
      totalPages: 1,
    }
  }
  if (serverPaged.value) {
    const totalWorks = grouped.value ? serverTotalGroups.value : serverTotal.value
    const shownWorks = grouped.value ? serverPageGroups.value : (serverItems.value?.length || 0)
    const start = totalWorks > 0 ? (page.value - 1) * pageSize.value + 1 : 0
    const end = totalWorks > 0 && shownWorks > 0 ? Math.min(totalWorks, start + shownWorks - 1) : 0
    return {
      items: flatDisplayRows.value,
      total: totalWorks,
      totalFiles: serverTotal.value,
      start,
      end,
      page: page.value,
      pageSize: pageSize.value,
      totalPages: Math.max(1, serverTotalPages.value),
    }
  }
  const clientPaged = paginateRows(flatDisplayRows.value, page.value, pageSize.value)
  return {
    ...clientPaged,
    totalFiles: visibleItems.value.length,
  }
})
const selectedIdSet = computed(() => new Set(selectedIds.value))

async function loadServerPage() {
  if (!serverPaged.value || !currentScreenJobId.value) return
  pageLoading.value = true
  try {
    const viewParam = decisionFilter.value === 'KEEP_ALL' ? 'KEEP_IN_PACKAGE' : decisionFilter.value
    if (isKeepViewActive.value) {
      const data = await request(props.api.get(`${base.value}/core/screen/reason-groups`, {
        params: {
          job_id: currentScreenJobId.value,
          view: viewParam,
        },
      }))
      serverReasonGroups.value = Array.isArray(data?.groups) ? data.groups : []
      reasonGroupStates.value = {}
      expandedReasonGroups.value = {}
      serverItems.value = []
      serverTotal.value = Number(data?.total_items ?? 0)
      serverTotalGroups.value = Number(data?.total_works ?? 0)
      serverPageGroups.value = serverTotalGroups.value
      serverSelectableTotal.value = (serverReasonGroups.value || []).reduce((acc, g) => acc + Number(g.selectable_count || 0), 0)
      serverTotalPages.value = 1
      if (data?.summary && result.value) {
        result.value = {
          ...result.value,
          summary: data.summary,
          keep_filter_counts: data.keep_filter_counts || result.value.keep_filter_counts,
          probe_counts: data.probe_counts || result.value.probe_counts,
        }
      }
      return
    }
    const data = await request(props.api.get(`${base.value}/core/screen/items`, {
      params: {
        job_id: currentScreenJobId.value,
        view: viewParam,
        page: page.value,
        page_size: pageSize.value,
        group_by_work: grouped.value ? 1 : 0,
      },
    }))
    serverReasonGroups.value = []
    serverItems.value = Array.isArray(data?.items) ? data.items : []
    serverTotal.value = Number(data?.total ?? serverItems.value.length)
    serverTotalGroups.value = Number(data?.total_groups ?? serverTotal.value)
    serverPageGroups.value = Number(data?.page_groups ?? serverItems.value.length)
    serverSelectableTotal.value = Number(data?.selectable_total ?? 0)
    serverTotalPages.value = Math.max(1, Number(data?.total_pages ?? 1))
    if (data?.summary && result.value) {
      result.value = {
        ...result.value,
        summary: data.summary,
        keep_filter_counts: data.keep_filter_counts || result.value.keep_filter_counts,
        probe_counts: data.probe_counts || result.value.probe_counts,
      }
    }
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '分页加载筛选明细') }
  } finally {
    pageLoading.value = false
  }
}

watch([decisionFilter, grouped, pageSize], () => {
  page.value = 1
  if (serverPaged.value) {
    selectAllMode.value = false
    excludedIds.value = []
    selectedIds.value = []
    loadServerPage()
  }
})
watch(page, () => {
  if (serverPaged.value) {
    loadServerPage()
  }
})
watch(() => pagedDisplay.value.totalPages, nextTotal => {
  if (page.value > nextTotal) page.value = nextTotal
})

const keepFilterCounts = computed(() => {
  const srv = result.value?.keep_filter_counts
  if (srv && typeof srv === 'object' && Object.keys(srv).length) {
    return {
      KEEP_MISSING_NO_RULE: Number(srv.KEEP_MISSING_NO_RULE ?? 0),
      KEEP_MISSING_UNPROBED: Number(srv.KEEP_MISSING_UNPROBED ?? 0),
      KEEP_MISSING_PROBED: Number(srv.KEEP_MISSING_PROBED ?? 0),
      KEEP_MISSING_PROBE_FAILED: Number(srv.KEEP_MISSING_PROBE_FAILED ?? 0),
      KEEP_INTRA_DUP: Number(srv.KEEP_INTRA_DUP ?? 0),
      KEEP_NOT_BETTER: Number(srv.KEEP_NOT_BETTER ?? 0),
      KEEP_UNRECOGNIZED: Number(srv.KEEP_UNRECOGNIZED ?? 0),
    }
  }
  const counts = {
    KEEP_MISSING_NO_RULE: 0,
    KEEP_MISSING_UNPROBED: 0,
    KEEP_MISSING_PROBED: 0,
    KEEP_MISSING_PROBE_FAILED: 0,
    KEEP_INTRA_DUP: 0,
    KEEP_NOT_BETTER: 0,
    KEEP_UNRECOGNIZED: 0,
  }
  const items = result.value?.items || []
  for (let i = 0; i < items.length; i += 1) {
    const row = items[i]
    if (!row || row.executed || row.decision !== 'KEEP_IN_PACKAGE') continue
    const code = resolveKeepReasonCode(row)
    if (code === 'missing_unmatched') {
      counts.KEEP_MISSING_NO_RULE += 1
      if (row.probe_info && typeof row.probe_info === 'object' && Object.keys(row.probe_info).length) {
        counts.KEEP_MISSING_PROBED += 1
      } else if (row.probe_failed) {
        counts.KEEP_MISSING_PROBE_FAILED += 1
      } else {
        counts.KEEP_MISSING_UNPROBED += 1
      }
    } else if (code === 'duplicate_in_package') counts.KEEP_INTRA_DUP += 1
    else if (code === 'unrecognized_or_excluded') counts.KEEP_UNRECOGNIZED += 1
    else counts.KEEP_NOT_BETTER += 1
  }
  return counts
})
const missingUnmatchedCount = computed(() => keepFilterCounts.value.KEEP_MISSING_NO_RULE)
const unprobedMissingCount = computed(() => {
  const pc = result.value?.probe_counts
  if (pc && typeof pc.unprobed_missing === 'number') return pc.unprobed_missing
  return keepFilterCounts.value.KEEP_MISSING_UNPROBED
})
const probedMissingCount = computed(() => {
  const pc = result.value?.probe_counts
  if (pc && typeof pc.probed_missing === 'number') return pc.probed_missing
  return keepFilterCounts.value.KEEP_MISSING_PROBED
})
const probeFailedMissingCount = computed(() => {
  const pc = result.value?.probe_counts
  if (pc && typeof pc.probe_failed_missing === 'number') return pc.probe_failed_missing
  return keepFilterCounts.value.KEEP_MISSING_PROBE_FAILED
})
const probeFailedSamples = computed(() => {
  const pc = result.value?.probe_counts
  if (pc && Array.isArray(pc.failed_samples)) return pc.failed_samples
  return []
})
const probeFailSignature = computed(() => {
  const jid = String(currentScreenJobId.value || '')
  const bjid = String(batchProbeJob.value?.job_id || '')
  const cnt = Number(probeFailedMissingCount.value || 0)
  const sampleKey = probeFailedSamples.value
    .slice(0, 5)
    .map(s => `${s.sample_name || s.title || ''}:${s.count || 0}:${s.reason || ''}`)
    .join('|')
  return `${jid}#${bjid}#${cnt}#${sampleKey}`
})
const showProbeFailBanner = computed(() => (
  Boolean(result.value)
  && !loading.value
  && !executing.value
  && !batchProbing.value
  && probeFailedMissingCount.value > 0
  && dismissedProbeFailSig.value !== probeFailSignature.value
))
function dismissProbeFailBanner() {
  const sig = probeFailSignature.value
  dismissedProbeFailSig.value = sig
  try {
    window?.localStorage?.setItem(PROBE_FAIL_DISMISS_KEY, sig)
  } catch (_) {}
}

function toggleSingleExpand(oid) {
  expandedSingleIds.value = {
    ...expandedSingleIds.value,
    [oid]: !expandedSingleIds.value[oid],
  }
}

function probeStatusMeta(item) {
  if (!item) return null
  if (!item.executed && (item.decision === 'ADD' || item.decision === 'UPGRADE')) {
    if (item.probe_verified === false) return { label: '待校验', color: 'warning', icon: 'mdi-clock-outline' }
    if (item.probe_verified === true) return { label: '实测通过', color: 'success', icon: 'mdi-shield-check-outline' }
  }
  if (item.probe_failed && !item.probe_info) {
    return { label: '探测失败', color: 'error', icon: 'mdi-alert-circle-outline' }
  }
  if (item.probed || item.probe_info) {
    return {
      label: item.probe_method === 'sampled' ? '已探测·抽样推导' : '已探测',
      color: 'info',
      icon: 'mdi-check-decagram-outline',
    }
  }
  if (!item.executed && item.decision === 'KEEP_IN_PACKAGE' && resolveKeepReasonCode(item) === 'missing_unmatched') {
    return { label: '未探测', color: 'default', icon: 'mdi-help-circle-outline' }
  }
  return null
}
const visibleSelectableIds = computed(() => visibleItems.value.filter(isSelectable).map(row => row.object_id))

function toggleGroupExpand(groupKey) {
  expandedGroups.value = {
    ...expandedGroups.value,
    [groupKey]: !expandedGroups.value[groupKey],
  }
}

function groupSelectableIds(group) {
  return (group?.episodes || []).filter(isSelectable).map(ep => ep.object_id)
}

function isGroupAllSelected(group) {
  const ids = groupSelectableIds(group)
  const set = selectedIdSet.value
  return ids.length > 0 && ids.every(id => set.has(id))
}

function isGroupSomeSelected(group) {
  const ids = groupSelectableIds(group)
  const set = selectedIdSet.value
  let hit = 0
  for (let i = 0; i < ids.length; i += 1) {
    if (set.has(ids[i])) hit += 1
  }
  return hit > 0 && hit < ids.length
}

function toggleGroupSelection(group) {
  const ids = groupSelectableIds(group)
  if (!ids.length) return
  const cur = new Set(selectedIds.value)
  if (isGroupAllSelected(group)) {
    for (const id of ids) cur.delete(id)
  } else {
    for (const id of ids) cur.add(id)
  }
  selectedIds.value = Array.from(cur)
}
const selectedTasks = computed(() => {
  const pool = serverPaged.value ? (serverItems.value || []) : (result.value?.items || [])
  const set = selectedIdSet.value
  if (!set.size) return []
  return pool
    .filter(row => set.has(row.object_id) && isSelectable(row))
    .map(row => (row.decision === 'KEEP_IN_PACKAGE'
      ? { ...row, force_execute: true, target: row.target || row.manual_target }
      : row))
})
const effectiveSelectedCount = computed(() => (
  serverPaged.value && selectAllMode.value
    ? Math.max(0, serverSelectableTotal.value - excludedIds.value.length)
    : selectedTasks.value.length
))
const selectedAddCount = computed(() => selectedTasks.value.filter(row => row.decision === 'ADD').length)
const selectedUpgradeCount = computed(() => selectedTasks.value.filter(row => row.decision === 'UPGRADE').length)
const selectedForceCount = computed(() => selectedTasks.value.filter(row => row.force_execute).length)
const pendingVerifyActionableCount = computed(() => {
  const pc = result.value?.probe_counts
  if (pc && typeof pc.pending_verify_actionable === 'number') return pc.pending_verify_actionable
  return (result.value?.items || []).filter(
    row => !row.executed && (row.decision === 'ADD' || row.decision === 'UPGRADE') && row.probe_verified === false
  ).length
})
const selectedUnverifiedCount = computed(() => {
  if (serverPaged.value && selectAllMode.value) {
    return pendingVerifyActionableCount.value
  }
  return selectedTasks.value.filter(row => !row.force_execute && row.probe_verified === false).length
})

const summaryStats = computed(() => {
  const items = result.value?.items || []
  const s = result.value?.summary || {}
  const executed = Number(s.executed ?? items.filter(r => r.executed).length)
  const add = Number(s.add ?? items.filter(r => !r.executed && r.decision === 'ADD').length)
  const upgrade = Number(s.upgrade ?? items.filter(r => !r.executed && r.decision === 'UPGRADE').length)
  const keep = Number(s.keep_in_package ?? items.filter(r => !r.executed && r.decision === 'KEEP_IN_PACKAGE').length)
  return {
    total: Number(s.total ?? items.length),
    add,
    upgrade,
    executed,
    keep,
    total_works: Number(s.total_works ?? 0),
    pending_works: Number(s.pending_works ?? 0),
    add_works: Number(s.add_works ?? 0),
    upgrade_works: Number(s.upgrade_works ?? 0),
    executed_works: Number(s.executed_works ?? 0),
    keep_works: Number(s.keep_works ?? 0),
    unrecognized_files: Number(s.unrecognized_files ?? 0),
  }
})

function filterCount(val) {
  if (Object.prototype.hasOwnProperty.call(keepFilterCounts.value, val)) {
    return keepFilterCounts.value[val]
  }
  const items = result.value?.items || []
  return filterScreenedItems(items, val).length
}

const allVisibleSelected = computed(() => {
  const ids = visibleSelectableIds.value
  if (!ids.length) return false
  const set = selectedIdSet.value
  return ids.every(id => set.has(id))
})
const someVisibleSelected = computed(() => {
  const ids = visibleSelectableIds.value
  if (!ids.length) return false
  const set = selectedIdSet.value
  let hit = 0
  for (let i = 0; i < ids.length; i += 1) {
    if (set.has(ids[i])) hit += 1
  }
  return hit > 0 && hit < ids.length
})

function selectAllVisible() {
  if (serverPaged.value) {
    selectAllMode.value = true
    excludedIds.value = []
  }
  const next = new Set(selectedIds.value)
  for (const id of visibleSelectableIds.value) next.add(id)
  selectedIds.value = Array.from(next)
}

function clearSelection() {
  selectAllMode.value = false
  excludedIds.value = []
  selectedIds.value = []
}

function invertSelection() {
  selectAllMode.value = false
  excludedIds.value = []
  const cur = new Set(selectedIds.value)
  for (const id of visibleSelectableIds.value) {
    if (cur.has(id)) cur.delete(id)
    else cur.add(id)
  }
  selectedIds.value = Array.from(cur)
}

function toggleAllVisible() {
  if (allVisibleSelected.value) {
    const visibleSet = new Set(visibleSelectableIds.value)
    selectedIds.value = selectedIds.value.filter(id => !visibleSet.has(id))
  } else {
    selectAllVisible()
  }
}

function stopScreenPolling() {
  if (pollTimer !== null) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

function stopExecPolling() {
  if (execPollTimer !== null) {
    clearTimeout(execPollTimer)
    execPollTimer = null
  }
}

function stopBatchProbePolling() {
  if (batchProbePollTimer !== null) {
    clearTimeout(batchProbePollTimer)
    batchProbePollTimer = null
  }
}

function stopAllPolling() {
  // 切换页面/关闭弹窗仅停止前端轮询定时器，绝不中断后端正在运行的 core_execute 任务
  stopScreenPolling()
  stopExecPolling()
  stopBatchProbePolling()
}

async function loadCoreConfigFlag() {
  try {
    const data = await request(props.api.get(`${base.value}/core/config`))
    realWriteEnabled.value = Boolean(data?.config?.real_115_write_enabled)
    const serverAuto = data?.config?.auto_probe_after_screen
    if (typeof serverAuto === 'boolean') {
      // 兼容旧版仅存 localStorage=1 的老用户：若后端尚未开启但本地曾显式开启过，自动迁移同步到后端
      let localOn = false
      try {
        localOn = window?.localStorage?.getItem(AUTO_PROBE_STORAGE_KEY) === '1'
      } catch (_) {}
      if (!serverAuto && localOn) {
        autoProbeHydrating = true
        autoProbeAfterScreen.value = true
        autoProbeHydrating = false
        try {
          await request(props.api.post(`${base.value}/core/config/auto-probe`, { enabled: true }))
        } catch (_) {}
      } else {
        autoProbeHydrating = true
        autoProbeAfterScreen.value = serverAuto
        autoProbeHydrating = false
      }
    }
  } catch (_) {}
}

function applyFinishedJob(job, { silentSuccess = false } = {}) {
  loading.value = false
  stopScreenPolling()
  if (!job) return
  if (job.status === 'failed') {
    feedback.value = { type: 'error', text: `大包扫描筛选失败：${job.error || '未知错误'}` }
    return
  }
  if (job.status === 'cancelled') {
    feedback.value = { type: 'warning', text: job.error || '大包扫描筛选任务已取消' }
    return
  }
  if (job.result) {
    currentScreenJobId.value = String(job.job_id || '')
    const isMaterialized = Boolean(job.result.items_materialized || !Array.isArray(job.result.items))
    serverPaged.value = isMaterialized
    const nextSig = screeningResultSignature(job.result)
    if (nextSig !== lastResultSignature.value || !result.value) {
      lastResultSignature.value = nextSig
      result.value = job.result
      selectAllMode.value = false
      excludedIds.value = []
      if (!isMaterialized) {
        // 默认仅自动勾选 ADD 与 UPGRADE（绝不自动勾选 KEEP_IN_PACKAGE）
        selectedIds.value = (job.result.items || [])
          .filter(isAutoActionable)
          .map(row => row.object_id)
      } else {
        selectedIds.value = []
      }
    }
    if (isMaterialized && currentScreenJobId.value) {
      loadServerPage()
    }
    const scan = job.result.scan || {}
    if (Number(job.result.summary?.total || 0) === 0) {
      feedback.value = {
        type: 'warning',
        text: scan.reason || `已扫描 ${scan.scanned_dirs || 0} 个目录、发现 ${scan.video_files || 0} 个视频，暂无可筛选项目。`,
      }
    } else if (!silentSuccess) {
      feedback.value = {
        type: 'success',
        text: `实时扫描完成：已扫 ${scan.scanned_dirs || 0} 个目录、发现 ${scan.video_files || 0} 个视频，待新增 ${summaryStats.value.add}、待洗版 ${summaryStats.value.upgrade}、已执行 ${summaryStats.value.executed}、留在原大包 ${summaryStats.value.keep}。`,
      }
      // 自动探测触发已统一收归后端 package_screen on_done，此处直接同步接回后端刚启动的 batch_probe 进度，不重复提交
      restoreLatestBatchProbeJob()
    }
  }
}

async function pollJob(jobId) {
  stopScreenPolling()
  try {
    const job = await request(props.api.get(`${base.value}/core/jobs/${encodeURIComponent(jobId)}`))
    activeJob.value = job
    if (job.status === 'running') {
      loading.value = true
      pollTimer = setTimeout(() => pollJob(jobId), 2000)
      return
    }
    applyFinishedJob(job)
  } catch (error) {
    loading.value = false
    stopScreenPolling()
    feedback.value = { type: 'error', text: failure(error, '查询大包扫描筛选进度') }
  }
}

async function restoreLatestJob() {
  try {
    const data = await request(props.api.get(`${base.value}/core/jobs/latest`, { params: { kind: 'package_screen' } }))
    const latestJob = data?.job || null
    const doneJob = data?.latest_done_job || (latestJob?.status === 'done' ? latestJob : null)
    if (doneJob?.result) {
      applyFinishedJob(doneJob, { silentSuccess: true })
    }
    if (!latestJob) return
    activeJob.value = latestJob
    if (latestJob.status === 'running') {
      loading.value = true
      pollTimer = setTimeout(() => pollJob(latestJob.job_id), 2000)
    } else if (latestJob.status === 'failed') {
      feedback.value = { type: 'error', text: `上次大包扫描筛选失败：${latestJob.error || '未知错误'}` }
    } else if (latestJob.status === 'cancelled') {
      feedback.value = { type: 'warning', text: latestJob.error || '上次大包扫描筛选任务已取消' }
    }
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '恢复大包扫描任务状态') }
  }
}

async function runScreen() {
  loading.value = true
  feedback.value = null
  try {
    const job = await request(props.api.post(`${base.value}/core/screen`, {}))
    activeJob.value = job
    if (job.already_running) {
      feedback.value = { type: 'info', text: '已有大包扫描筛选任务在后台运行，已自动续接实时进度。' }
    }
    if (job.status === 'running' && job.job_id) {
      pollTimer = setTimeout(() => pollJob(job.job_id), 2000)
    } else {
      applyFinishedJob(job)
    }
  } catch (error) {
    loading.value = false
    feedback.value = { type: 'error', text: failure(error, '启动大包三态筛选') }
  }
}

let execPollSeq = 0
let execPollFailures = 0
const isExecRunning = computed(() => Boolean(executing.value && execJob.value && execJob.value.status === 'running'))
const execProgress = computed(() => execJob.value?.progress || {})

function applyFinishedExecJob(job, { silent = false } = {}) {
  execPollSeq += 1
  execPollFailures = 0
  executing.value = false
  execCancelling.value = false
  stopExecPolling()
  if (!job) {
    execJob.value = null
    return
  }
  execJob.value = job
  const res = job.result || {}
  const failedIds = Array.isArray(res.failed_object_ids)
    ? res.failed_object_ids
    : (Array.isArray(job.progress?.failed_object_ids) ? job.progress.failed_object_ids : [])
  lastExecFailedIds.value = failedIds
  lastExecModeLive.value = (res.mode || job.progress?.mode) === 'live'
  if (silent) return
  if (job.status === 'failed') {
    feedback.value = { type: 'error', text: `后台执行失败：${job.error || '未知错误'}` }
    return
  }
  if (job.status === 'interrupted') {
    feedback.value = { type: 'warning', text: `上次后台执行因插件重启而中断（${job.error || '已完成项已保留，可重新勾选未完成项继续'}）` }
    return
  }
  const modeText = lastExecModeLive.value ? '真实执行' : '沙箱模拟（未动真实文件）'
  if (job.status === 'cancelled' || res.cancelled) {
    feedback.value = {
      type: 'warning',
      text: job.progress?.message || `${modeText}已取消（已完成 ${res.counts?.done || 0} / 失败 ${res.counts?.failed || 0}，已完成项已保留）`,
    }
  } else {
    feedback.value = {
      type: (res.counts?.failed || 0) > 0 ? 'warning' : 'success',
      text: job.progress?.message || `${modeText}完成（完成 ${res.counts?.done || 0} / 失败 ${res.counts?.failed || 0}，真实 115 写入 = ${res.real_115_writes || 0}）`,
    }
  }
  if (lastExecModeLive.value) {
    restoreLatestJob()
  }
  emit('executed', res)
}

async function pollExecJob(jobId, seq = execPollSeq) {
  stopExecPolling()
  if (seq !== execPollSeq) return
  try {
    const job = await request(props.api.get(`${base.value}/core/jobs/${encodeURIComponent(jobId)}`))
    if (seq !== execPollSeq) return
    execPollFailures = 0
    execJob.value = job
    if (job.status === 'running') {
      executing.value = true
      execPollTimer = setTimeout(() => pollExecJob(jobId, seq), 2000)
      return
    }
    applyFinishedExecJob(job)
  } catch (error) {
    if (seq !== execPollSeq) return
    execPollFailures += 1
    if (execPollFailures < 5) {
      execPollTimer = setTimeout(() => pollExecJob(jobId, seq), 3000)
      return
    }
    executing.value = false
    stopExecPolling()
    feedback.value = { type: 'error', text: failure(error, '查询后台执行任务进度') }
  }
}

async function restoreLatestExecJob(retryLeft = 1) {
  const seq = execPollSeq
  try {
    const data = await request(props.api.get(`${base.value}/core/jobs/latest`, { params: { kind: 'core_execute' } }))
    if (seq !== execPollSeq) return
    const job = data?.job || null
    if (!job) {
      executing.value = false
      execJob.value = null
      return
    }
    execJob.value = job
    if (job.status === 'running' && job.job_id) {
      const nextSeq = ++execPollSeq
      execPollFailures = 0
      executing.value = true
      stopExecPolling()
      execPollTimer = setTimeout(() => pollExecJob(job.job_id, nextSeq), 2000)
    } else if (job.status === 'interrupted') {
      applyFinishedExecJob(job)
    } else {
      applyFinishedExecJob(job, { silent: true })
    }
  } catch (_) {
    if (retryLeft > 0 && seq === execPollSeq) {
      execPollTimer = setTimeout(() => restoreLatestExecJob(retryLeft - 1), 2000)
    }
  }
}

async function submitExecutePayload({ objectIds = [], forceObjectIds = [], selectAllFilter = null, live = false }) {
  if ((!objectIds.length && !selectAllFilter) || executing.value) return
  const isLive = live === true
  const seq = ++execPollSeq
  execPollFailures = 0
  stopExecPolling()
  executing.value = true
  execCancelling.value = false
  execJob.value = null
  lastExecFailedIds.value = []
  feedback.value = null
  try {
    // 服务端分页全选时直接传 select_all_filter，与前端全量 object_ids 100% 等价且零大请求体风险
    const payload = selectAllFilter
      ? { select_all_filter: selectAllFilter, live: isLive, dry_run: !isLive, batch_size: EXECUTE_BATCH_SIZE }
      : { object_ids: objectIds, force_object_ids: forceObjectIds, live: isLive, dry_run: !isLive, batch_size: EXECUTE_BATCH_SIZE }
    const job = await request(props.api.post(`${base.value}/core/execute`, payload))
    if (seq !== execPollSeq) return
    execJob.value = job
    if (job.already_running) {
      feedback.value = { type: 'info', text: '已有后台执行任务在运行，已自动接回实时进度（未重复提交）。' }
    }
    if (job.status === 'running' && job.job_id) {
      execPollTimer = setTimeout(() => pollExecJob(job.job_id, seq), 2000)
    } else {
      applyFinishedExecJob(job)
    }
  } catch (error) {
    if (seq !== execPollSeq) return
    executing.value = false
    execJob.value = null
    feedback.value = {
      type: 'error',
      text: failure(error, isLive ? '启动后台真实执行' : '启动后台沙箱演练'),
    }
  }
}

async function runExecute(live = false) {
  if (serverPaged.value && selectAllMode.value && effectiveSelectedCount.value > 0) {
    const viewParam = decisionFilter.value === 'KEEP_ALL' ? 'KEEP_IN_PACKAGE' : decisionFilter.value
    await submitExecutePayload({
      selectAllFilter: {
        job_id: currentScreenJobId.value,
        view: viewParam,
        excluded_object_ids: excludedIds.value,
      },
      live,
    })
    return
  }
  if (!selectedTasks.value.length) return
  const objectIds = selectedTasks.value.map(t => t.object_id).filter(Boolean)
  const forceObjectIds = selectedTasks.value.filter(t => t.force_execute).map(t => t.object_id).filter(Boolean)
  await submitExecutePayload({ objectIds, forceObjectIds, live })
}

async function retryFailedExecItems() {
  if (!lastExecFailedIds.value.length || executing.value) return
  await submitExecutePayload({
    objectIds: [...lastExecFailedIds.value],
    live: lastExecModeLive.value,
  })
}

async function cancelExecJob() {
  const jid = execJob.value?.job_id
  if (!jid || execCancelling.value) return
  execCancelling.value = true
  try {
    await request(props.api.post(`${base.value}/core/jobs/${encodeURIComponent(jid)}/cancel`, {}))
    feedback.value = { type: 'info', text: '已请求取消后台执行，当前项完成后立即停止并保留已完成项。' }
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '取消后台执行任务') }
  } finally {
    execCancelling.value = false
  }
}

function canManualProbe(row) {
  if (!row || row.executed || row.decision !== 'KEEP_IN_PACKAGE') return false
  const code = resolveKeepReasonCode(row)
  return Boolean(row.work_key && !row.priority && code !== 'unrecognized_or_excluded')
}

async function probeItem(item) {
  if (!item?.object_id || probingId.value) return
  probingId.value = item.object_id
  feedback.value = null
  try {
    const data = await request(props.api.post(`${base.value}/core/screen/probe`, { item }))
    const updated = data?.item
    if (updated && result.value && Array.isArray(result.value.items)) {
      const nextItems = result.value.items.map(row => (row.object_id === updated.object_id ? updated : row))
      const nextResult = {
        ...result.value,
        items: nextItems,
        summary: data.summary || result.value.summary,
      }
      result.value = nextResult
      lastResultSignature.value = screeningResultSignature(nextResult)
      if ((updated.decision === 'ADD' || updated.decision === 'UPGRADE') && !selectedIds.value.includes(updated.object_id)) {
        selectedIds.value = [...selectedIds.value, updated.object_id]
      }
      const p = data.probe || {}
      const tags = [
        p.resolution_label && p.resolution_label !== '未知分辨率' ? p.resolution_label : '',
        p.codec_tag || '',
        p.dolby_vision ? '杜比视界' : p.hdr ? 'HDR' : '',
        p.has_chinese_sub ? '内封中字' : '',
      ].filter(Boolean).join(' / ')
      feedback.value = {
        type: updated.decision === 'ADD' || updated.decision === 'UPGRADE' ? 'success' : 'info',
        text: `媒体探测完成（${tags || '已读取流信息'}）：「${updated.name}」当前判定为「${decisionMeta(updated).label}」${updated.priority?.label ? `（命中 ${formatRulePriorityLabel(updated.priority.label)}）` : ''}。`,
      }
    }
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '探测媒体信息') }
  } finally {
    probingId.value = ''
  }
}

async function pollBatchProbeJob(jobId) {
  if (batchProbePollTimer !== null) {
    clearTimeout(batchProbePollTimer)
    batchProbePollTimer = null
  }
  try {
    const job = await request(props.api.get(`${base.value}/core/jobs/${encodeURIComponent(jobId)}`))
    batchProbeJob.value = job
    if (job.status === 'running') {
      batchProbing.value = true
      batchProbePollTimer = setTimeout(() => pollBatchProbeJob(jobId), 2000)
      return
    }
    batchProbing.value = false
    const res = job.result || {}
    if (job.status === 'failed') {
      feedback.value = { type: 'error', text: `批量安全探测失败：${job.error || '未知错误'}` }
    } else if (res.circuit_broken) {
      feedback.value = { type: 'warning', text: job.progress?.message || `检测到 115 限流/403，已自动熔断停止探测（${res.circuit_reason || ''}）` }
    } else if (job.status === 'cancelled' || res.stopped) {
      feedback.value = { type: 'info', text: job.progress?.message || '批量安全探测已停止。' }
    } else {
      feedback.value = { type: 'success', text: job.progress?.message || '批量安全探测已完成。' }
    }
    await restoreLatestJob()
  } catch (error) {
    batchProbing.value = false
    feedback.value = { type: 'error', text: failure(error, '查询批量探测进度') }
  }
}

async function restoreLatestBatchProbeJob() {
  try {
    const data = await request(props.api.get(`${base.value}/core/jobs/latest`, { params: { kind: 'batch_probe' } }))
    const job = data?.job || null
    if (!job) return
    batchProbeJob.value = job
    if (job.status === 'running') {
      batchProbing.value = true
      batchProbePollTimer = setTimeout(() => pollBatchProbeJob(job.job_id), 2000)
    }
  } catch (_) {}
}

async function startBatchProbe(scope = 'missing_unmatched') {
  if (batchProbing.value) return
  batchProbing.value = true
  feedback.value = null
  // 启动新一轮探测时清除旧失败横幅的关闭状态，若本轮再有失败可重新提示
  dismissedProbeFailSig.value = ''
  try {
    window?.localStorage?.removeItem(PROBE_FAIL_DISMISS_KEY)
  } catch (_) {}
  try {
    const job = await request(props.api.post(`${base.value}/core/screen/probe-batch`, { scope }))
    batchProbeJob.value = job
    if (job.status === 'running' && job.job_id) {
      batchProbePollTimer = setTimeout(() => pollBatchProbeJob(job.job_id), 2000)
    } else {
      batchProbing.value = false
      await restoreLatestJob()
    }
  } catch (error) {
    batchProbing.value = false
    feedback.value = { type: 'error', text: failure(error, scope === 'actionable' ? '启动待入库探测校验' : '启动批量安全探测') }
  }
}

async function stopBatchProbe() {
  try {
    await request(props.api.post(`${base.value}/core/screen/probe-batch/stop`, {}))
    feedback.value = { type: 'info', text: '已发送停止探测信号，当前文件完成后将立即停止并保留已探测结果。' }
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '停止批量探测') }
  }
}

async function recomputeAll() {
  if (recomputingKey.value || loading.value) return
  recomputingKey.value = '__all__'
  loading.value = true
  feedback.value = null
  try {
    const data = await request(props.api.post(`${base.value}/core/screen/recompute`, { all: true }))
    if (data?.status === 'running' && data?.job_id) {
      activeJob.value = data
      pollTimer = setTimeout(() => pollJob(data.job_id), 2000)
      return
    }
    loading.value = false
    if (data?.result) {
      result.value = data.result
      lastResultSignature.value = screeningResultSignature(data.result)
      selectedIds.value = (data.result.items || []).filter(isAutoActionable).map(row => row.object_id)
      feedback.value = {
        type: 'success',
        text: `免扫 115 全局重算完成（共 ${data.recomputed || 0} 项），规则与目标路径已刷新。`,
      }
    }
  } catch (error) {
    loading.value = false
    feedback.value = { type: 'error', text: failure(error, '免扫 115 全局重算') }
  } finally {
    recomputingKey.value = ''
  }
}

async function recomputeItemOrGroup(item) {
  if (!item || recomputingKey.value || loading.value) return
  const cardKey = item.is_series_group ? item.group_key : item.object_id
  const paths = item.is_series_group
    ? (item.episodes || []).map(ep => ep.source_path).filter(Boolean)
    : [item.source_path].filter(Boolean)
  if (!paths.length) return
  recomputingKey.value = cardKey
  feedback.value = null
  try {
    const data = await request(props.api.post(`${base.value}/core/screen/recompute`, { source_paths: paths }))
    if (data?.status === 'running' && data?.job_id) {
      loading.value = true
      activeJob.value = data
      pollTimer = setTimeout(() => pollJob(data.job_id), 2000)
      return
    }
    if (data?.result) {
      result.value = data.result
      lastResultSignature.value = screeningResultSignature(data.result)
      feedback.value = {
        type: 'success',
        text: `「${item.title || item.name}」极速重算完成（${data.recomputed || paths.length} 项），规则与目标路径已实时刷新。`,
      }
    }
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '重算本项') }
  } finally {
    recomputingKey.value = ''
  }
}

function openLiveConfirm() {
  if (!realWriteEnabled.value || !selectedTasks.value.length) return
  if (selectedUnverifiedCount.value > 0) {
    feedback.value = {
      type: 'warning',
      text: `已选条目中有 ${selectedUnverifiedCount.value} 项尚未完成媒体流探测校验，校验通过前不可真实执行。请等待后台校验完成或点击「校验待入库项」。`,
    }
    return
  }
  confirmLiveDialog.value = true
}

function confirmLiveExecute() {
  confirmLiveDialog.value = false
  runExecute(true)
}

defineExpose({ restoreLatestExecJob })

onMounted(async () => {
  await Promise.allSettled([
    loadCoreConfigFlag(),
    restoreLatestExecJob(),
    restoreLatestBatchProbeJob(),
    restoreLatestJob(),
  ])
})
onUnmounted(stopAllPolling)
</script>

<template>
  <v-card rounded="lg" variant="outlined" class="pa-3 pa-sm-4">
    <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
      <h2 class="pt115-section-title">
        <span class="pt115-icon-badge"><v-icon size="16" icon="mdi-package-variant-closed-check" /></span>
        <span>大包扫描与三态筛选</span>
      </h2>
      <div class="d-flex flex-wrap align-center ga-2">
        <v-switch
          v-model="autoProbeAfterScreen"
          label="扫描后自动安全探测"
          color="info"
          density="compact"
          hide-details
          class="me-1"
        />
        <v-btn class="pt115-action-btn" color="primary" variant="flat" prepend-icon="mdi-radar" :loading="loading && recomputingKey !== '__all__'" @click="runScreen">
          开始扫描筛选
        </v-btn>
        <v-btn
          class="pt115-action-btn"
          variant="outlined"
          prepend-icon="mdi-calculator-variant-outline"
          :disabled="!result || loading || executing || batchProbing"
          :loading="recomputingKey === '__all__'"
          title="无需重新扫描 115 目录，直接基于已缓存文件与探测结果重算规则与目标路径"
          @click="recomputeAll"
        >
          仅重算规则/路径
        </v-btn>
      </div>
    </div>

    <div v-if="!realWriteEnabled" class="pt115-inline-note mb-2">当前「启用真实 115 执行」开关未开启，「真实执行已选」按钮已禁用。如需真实移动 115 文件，请先在「4. 通用配置」开启并保存。</div>

    <div v-if="activeJob && (loading || activeJob.status === 'running')" class="mb-3">
      <div class="d-flex flex-wrap align-center ga-2 mb-1">
        <v-chip size="small" color="primary" variant="flat">{{ jobStatusLabel }}</v-chip>
        <span v-if="jobProgress.total_files" class="text-body-2 font-weight-bold">{{ Math.min(100, Math.round(((jobProgress.processed_files || 0) / jobProgress.total_files) * 100)) }}%</span>
        <span class="pt115-meta-text text-medium-emphasis">已扫目录 {{ jobProgress.scanned_dirs || 0 }} · 发现视频 {{ jobProgress.video_files || jobProgress.total_files || 0 }} · 已识别 {{ jobProgress.recognized || 0 }}</span>
        <span class="pt115-meta-text text-medium-emphasis pt115-wrap">{{ jobProgress.message || '后台正在递归扫描 115 大包目录并匹配优先级规则组（每 2 秒刷新进度）…' }}</span>
      </div>
      <v-progress-linear
        :indeterminate="!jobProgress.total_files"
        :model-value="jobProgress.total_files ? Math.min(100, ((jobProgress.processed_files || 0) / jobProgress.total_files) * 100) : 0"
        color="primary" rounded height="6"
      />
    </div>

    <v-card v-if="isExecRunning" variant="tonal" color="warning" rounded="lg" class="pa-3 mb-3 pt-exec-batch-card">
      <v-progress-linear
        :indeterminate="!execProgress.total_files"
        :model-value="execProgress.total_files ? Math.min(100, ((execProgress.processed_files || 0) / execProgress.total_files) * 100) : 0"
        color="warning"
        rounded
        height="6"
        class="mb-2"
      />
      <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-1">
        <div class="d-flex flex-wrap align-center ga-2">
          <v-chip size="small" color="warning" variant="flat">{{ execProgress.mode === 'live' ? '后台真实执行中（切页不中断）' : '后台沙箱演练中（切页不中断）' }}</v-chip>
          <v-chip v-if="execProgress.batch_total" size="small" variant="outlined">批次 {{ execProgress.batch_index || 1 }} / {{ execProgress.batch_total }}</v-chip>
          <v-chip size="small" variant="outlined">已处理 {{ execProgress.processed_files || 0 }} / {{ execProgress.total_files || 0 }}</v-chip>
          <v-chip size="small" color="success" variant="tonal">完成 {{ execProgress.done || 0 }}</v-chip>
          <v-chip v-if="execProgress.failed" size="small" color="error" variant="tonal">失败 {{ execProgress.failed }}</v-chip>
        </div>
        <v-btn
          size="small"
          color="error"
          variant="tonal"
          prepend-icon="mdi-stop-circle-outline"
          :loading="execCancelling"
          @click="cancelExecJob"
        >
          取消执行
        </v-btn>
      </div>
      <p class="text-body-2 mb-0 pt115-wrap">{{ execProgress.message || '后台正在串行分批执行（切换页面/刷新不中断）…' }}</p>
    </v-card>

    <v-alert
      v-if="showExecFailBanner"
      type="warning"
      variant="tonal"
      closable
      class="mb-3 pt-exec-retry-bar"
      @click:close="dismissExecFailBanner"
    >
      <div class="d-flex flex-wrap align-center justify-space-between ga-2">
        <span>上次执行有 <strong>{{ lastExecFailedIds.length }}</strong> 项失败（已完成项已安全保留，关闭后仍可在执行记录重试）。</span>
        <v-btn size="small" color="warning" variant="flat" prepend-icon="mdi-refresh" @click="retryFailedExecItems">
          仅重试失败项 ({{ lastExecFailedIds.length }})
        </v-btn>
      </div>
    </v-alert>

    <v-card v-if="batchProbing && batchProbeJob" variant="tonal" color="info" rounded="lg" class="pa-3 mb-3">
      <v-progress-linear indeterminate color="info" rounded class="mb-2" />
      <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-1">
        <div class="d-flex flex-wrap align-center ga-2">
          <v-chip size="small" color="info" variant="flat">批量安全探测运行中</v-chip>
          <v-chip v-if="batchProbeJob.progress?.total_groups" size="small" variant="outlined">
            已探组数 {{ batchProbeJob.progress?.processed_groups || 0 }} / {{ batchProbeJob.progress?.total_groups || 0 }}
          </v-chip>
          <v-chip size="small" variant="outlined">
            覆盖文件 {{ batchProbeJob.progress?.covered_files ?? batchProbeJob.progress?.processed_files ?? 0 }} / {{ batchProbeJob.progress?.total_files || 0 }}
          </v-chip>
          <v-chip v-if="batchProbeJob.progress?.cache_hits" size="small" variant="outlined">缓存命中 {{ batchProbeJob.progress.cache_hits }}</v-chip>
          <v-chip v-if="batchProbeJob.progress?.recognized" size="small" color="success" variant="tonal">通过/升入 {{ batchProbeJob.progress.recognized }}</v-chip>
          <v-chip v-if="batchProbeJob.progress?.moved_excluded" size="small" variant="tonal">降回/排除 {{ batchProbeJob.progress.moved_excluded }}</v-chip>
        </div>
        <v-btn size="small" color="error" variant="tonal" prepend-icon="mdi-stop-circle-outline" @click="stopBatchProbe">
          停止探测
        </v-btn>
      </div>
      <p class="text-body-2 mb-0 pt115-wrap">{{ batchProbeJob.progress?.message || '后台正在串行安全探测（剧集同规格抽样+3.5s/组限速，遇 115 限流/403 自动冷却续探）…' }}</p>
    </v-card>

    <v-alert
      v-else-if="result && !loading && !executing && !batchProbing && (pendingVerifyActionableCount > 0 || (autoProbeAfterScreen && unprobedMissingCount > 0))"
      type="info"
      variant="tonal"
      density="compact"
      class="mb-3"
    >
      <div class="d-flex flex-wrap align-center justify-space-between ga-2">
        <span>
          当前结果尚有未完成探测项（待入库校验 {{ pendingVerifyActionableCount }} 项 · 真未探测 {{ unprobedMissingCount }} 项<template v-if="probedMissingCount > 0"> · 已探测仍未命中 {{ probedMissingCount }} 项</template>），剧集已按同规格自动抽样提速。
        </span>
        <v-btn
          size="small"
          color="primary"
          variant="flat"
          prepend-icon="mdi-waveform"
          @click="startBatchProbe(autoProbeAfterScreen && unprobedMissingCount > 0 ? 'auto_all' : 'actionable')"
        >
          {{ autoProbeAfterScreen && unprobedMissingCount > 0 ? '一键补跑自动安全探测' : '一键校验待入库项' }}
        </v-btn>
      </div>
    </v-alert>
    <v-alert
      v-else-if="result && !loading && !executing && !batchProbing && pendingVerifyActionableCount === 0 && unprobedMissingCount === 0 && probedMissingCount > 0 && probeFailedMissingCount === 0"
      type="success"
      variant="tonal"
      density="compact"
      class="mb-3"
    >
      安全探测已完成：库内缺失·未命中规则池已全部探测完成（仍未命中 {{ probedMissingCount }} 项，均已标注具体原因）。
    </v-alert>
    <v-alert
      v-if="showProbeFailBanner"
      type="warning"
      variant="tonal"
      density="compact"
      class="mb-3"
    >
      <div class="d-flex flex-column ga-1">
        <div class="d-flex flex-wrap align-center justify-space-between ga-2">
          <strong>{{ probeFailedMissingCount }} 项媒体探测失败（已与真未探测区分，不再重复死循环）</strong>
          <div class="d-flex align-center ga-1">
            <v-btn
              size="x-small"
              variant="tonal"
              color="warning"
              @click="decisionFilter = 'KEEP_MISSING_PROBE_FAILED'"
            >
              查看失败项 ({{ probeFailedMissingCount }})
            </v-btn>
            <v-btn
              icon="mdi-close"
              size="x-small"
              variant="text"
              color="warning"
              aria-label="关闭探测失败提示"
              @click="dismissProbeFailBanner"
            />
          </div>
        </div>
        <div v-for="(fs, idx) in probeFailedSamples.slice(0, 3)" :key="idx" class="pt115-meta-text pt115-wrap">
          · <strong>{{ fs.title || fs.sample_name }}</strong>（{{ fs.count }} 项，样本：{{ fs.sample_name }}）：{{ fs.reason }}
        </div>
      </div>
    </v-alert>

    <Feedback v-if="feedback" :type="feedback.type" :text="feedback.text" class="mb-3" />

    <div v-if="result && activeJob && (loading || activeJob.status === 'running')" class="pt115-inline-note mb-2">以下为上次扫描结果，扫描完成后自动更新。</div>
    <!-- KPI 卡片作为唯一视图切换入口（已移除「全部」视图，默认直接进入「待处理」） -->
    <div v-if="result" class="pt115-kpi-grid pt115-kpi-compact mb-2">
      <v-card
        v-for="view in primaryViews"
        :key="view.value"
        variant="tonal"
        rounded="lg"
        class="pa-2 pt115-kpi-clickable"
        :class="{ 'pt115-kpi-active': isPrimaryViewActive(view.value) }"
        role="button"
        tabindex="0"
        @click="setView(view.value)"
        @keydown.enter="setView(view.value)"
      >
        <div class="pt115-kpi-label">{{ view.label }}</div>
        <div class="d-flex align-baseline ga-2 flex-wrap">
          <span class="pt115-kpi-value">{{ primaryViewCount(view.value) }}</span>
          <span class="pt115-kpi-sub text-medium-emphasis">· {{ primaryViewWorks(view.value) }} 部</span>
          <span v-if="view.value === 'PENDING'" class="pt115-kpi-sub text-medium-emphasis">（新增 {{ summaryStats.add }} + 洗版 {{ summaryStats.upgrade }}）</span>
        </div>
      </v-card>
    </div>
    <div v-if="result" class="pt115-meta-text text-medium-emphasis mb-3 d-flex flex-wrap align-center ga-3">
      <span>大包总计：<strong>{{ summaryStats.total }}</strong> 个视频 · <strong>{{ summaryStats.total_works }}</strong> 部已识别作品</span>
      <span v-if="result.scan">扫描目录：{{ result.scan.scanned_dirs || 0 }} 个</span>
      <span v-if="summaryStats.unrecognized_files > 0">未识别 {{ summaryStats.unrecognized_files }} 项（不计入部数）</span>
    </div>

    <!-- 留在原大包子类筛选：仅在「留在原大包」视图下展示 -->
    <div v-if="showKeepSubFilters" class="pt115-subfilter-bar d-flex flex-wrap align-center justify-space-between ga-2 mb-3" aria-label="留在原大包子类筛选">
      <div class="d-flex flex-wrap align-center ga-2">
        <span class="pt115-meta-text font-weight-bold text-medium-emphasis">留在原大包子类筛选：</span>
        <v-btn
          class="pt115-pill-btn"
          rounded="pill"
          :color="decisionFilter === 'KEEP_ALL' ? 'primary' : undefined"
          :variant="decisionFilter === 'KEEP_ALL' ? 'flat' : 'outlined'"
          @click="setView('KEEP_ALL')"
        >
          全部留在原大包 ({{ summaryStats.keep }})
        </v-btn>
        <v-btn
          v-for="opt in keepFilters"
          :key="opt.value"
          class="pt115-pill-btn"
          rounded="pill"
          :color="decisionFilter === opt.value ? (opt.value === 'KEEP_MISSING_NO_RULE' ? 'warning' : 'primary') : undefined"
          :variant="decisionFilter === opt.value ? 'flat' : 'outlined'"
          @click="setView(opt.value)"
        >
          {{ opt.label }} ({{ filterCount(opt.value) }})
        </v-btn>
      </div>
      <div class="d-flex flex-wrap align-center ga-2">
        <v-btn
          v-if="pendingVerifyActionableCount > 0 && !batchProbing"
          class="pt115-pill-btn"
          color="warning"
          variant="flat"
          prepend-icon="mdi-shield-search"
          :disabled="loading || executing"
          @click="startBatchProbe('actionable')"
        >
          校验待入库项 ({{ pendingVerifyActionableCount }})
        </v-btn>
        <v-btn
          v-if="(decisionFilter === 'KEEP_MISSING_NO_RULE' || decisionFilter === 'KEEP_MISSING_UNPROBED' || decisionFilter === 'KEEP_MISSING_PROBED' || decisionFilter === 'KEEP_MISSING_PROBE_FAILED') && !batchProbing"
          class="pt115-pill-btn"
          color="info"
          variant="flat"
          prepend-icon="mdi-waveform"
          :disabled="loading || executing || unprobedMissingCount <= 0"
          :title="unprobedMissingCount > 0 ? `对 ${unprobedMissingCount} 项未探测条目执行安全探测` : '当前未命中规则池已无剩余未探测项'"
          @click="startBatchProbe('missing_unmatched')"
        >
          {{ unprobedMissingCount > 0 ? `一键安全探测未探测项 (${unprobedMissingCount})` : `无剩余未探测项（已探 ${probedMissingCount} / 失败 ${probeFailedMissingCount}）` }}
        </v-btn>
        <div
          v-if="decisionFilter === 'KEEP_MISSING_NO_RULE' || decisionFilter === 'KEEP_MISSING_UNPROBED' || decisionFilter === 'KEEP_MISSING_PROBED' || decisionFilter === 'KEEP_MISSING_PROBE_FAILED'"
          class="d-flex flex-wrap align-center ga-1"
        >
          <v-chip
            size="small"
            :color="decisionFilter === 'KEEP_MISSING_UNPROBED' ? 'warning' : 'default'"
            :variant="decisionFilter === 'KEEP_MISSING_UNPROBED' ? 'flat' : 'tonal'"
            class="cursor-pointer"
            @click="decisionFilter = decisionFilter === 'KEEP_MISSING_UNPROBED' ? 'KEEP_MISSING_NO_RULE' : 'KEEP_MISSING_UNPROBED'"
          >
            未探测 ({{ unprobedMissingCount }})
          </v-chip>
          <v-chip
            size="small"
            :color="decisionFilter === 'KEEP_MISSING_PROBED' ? 'secondary' : 'default'"
            :variant="decisionFilter === 'KEEP_MISSING_PROBED' ? 'flat' : 'tonal'"
            class="cursor-pointer"
            @click="decisionFilter = decisionFilter === 'KEEP_MISSING_PROBED' ? 'KEEP_MISSING_NO_RULE' : 'KEEP_MISSING_PROBED'"
          >
            已探测·未命中 ({{ probedMissingCount }})
          </v-chip>
          <v-chip
            v-if="probeFailedMissingCount > 0 || decisionFilter === 'KEEP_MISSING_PROBE_FAILED'"
            size="small"
            :color="decisionFilter === 'KEEP_MISSING_PROBE_FAILED' ? 'error' : 'warning'"
            :variant="decisionFilter === 'KEEP_MISSING_PROBE_FAILED' ? 'flat' : 'tonal'"
            class="cursor-pointer"
            @click="decisionFilter = decisionFilter === 'KEEP_MISSING_PROBE_FAILED' ? 'KEEP_MISSING_NO_RULE' : 'KEEP_MISSING_PROBE_FAILED'"
          >
            探测失败 ({{ probeFailedMissingCount }})
          </v-chip>
        </div>
      </div>
    </div>

    <!-- 统一操作与执行栏（固定最小高度防跳动；执行按钮仅在待处理/待新增/待洗版/全部视图显示） -->
    <div v-if="result" class="pt115-selection-bar pt115-action-toolbar d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
      <div class="d-flex flex-wrap align-center ga-2">
        <template v-if="showExecuteActions">
          <strong class="text-body-2">已选 {{ effectiveSelectedCount }} 项<template v-if="serverPaged && selectAllMode">（本视图全选）</template></strong>
          <v-btn
            class="pt115-action-btn"
            color="secondary"
            variant="tonal"
            prepend-icon="mdi-play-box-outline"
            :disabled="!effectiveSelectedCount || loading || executing"
            :loading="executing && execJob?.status === 'running'"
            @click="runExecute(false)"
          >
            沙箱演练已选 ({{ effectiveSelectedCount }})
          </v-btn>
          <v-btn
            class="pt115-action-btn"
            color="error"
            variant="flat"
            prepend-icon="mdi-rocket-launch-outline"
            :disabled="!realWriteEnabled || !effectiveSelectedCount || selectedUnverifiedCount > 0 || loading || executing"
            :loading="executing && execJob?.status === 'running'"
            :title="selectedUnverifiedCount > 0 ? `有 ${selectedUnverifiedCount} 项尚未完成媒体探测校验，校验通过前不可真实执行` : (realWriteEnabled ? '对所选文件执行真实 115 移动、STRM 生成与 MP 刮削' : '请先在「通用配置」中开启「启用真实 115 执行」开关并保存')"
            @click="openLiveConfirm"
          >
            真实执行已选 ({{ effectiveSelectedCount }})
          </v-btn>
        </template>
        <span v-if="!showExecuteActions" class="pt115-meta-text text-medium-emphasis">
          当前视图已隐藏执行操作，切换至「待处理」可执行入库
        </span>
      </div>
      <div class="d-flex flex-wrap align-center ga-2 ms-auto">
        <template v-if="showExecuteActions && visibleSelectableIds.length">
          <label class="d-inline-flex align-center ga-2 text-body-2 cursor-pointer">
            <input
              type="checkbox"
              class="pt115-checkbox"
              :checked="allVisibleSelected"
              :indeterminate.prop="someVisibleSelected"
              aria-label="全选或取消全选"
              @change="toggleAllVisible"
            />
            <span>本视图全选</span>
          </label>
          <v-btn class="pt115-pill-btn" variant="outlined" @click="selectAllVisible">全选</v-btn>
          <v-btn class="pt115-pill-btn" variant="outlined" @click="clearSelection">取消全选</v-btn>
          <v-btn class="pt115-pill-btn" variant="outlined" @click="invertSelection">反选</v-btn>
        </template>
      </div>
    </div>

    <div v-if="pagedDisplay.items.length" class="d-flex flex-column ga-2">
      <template v-for="entry in pagedDisplay.items" :key="entry.key">
      <div v-if="entry.showPartitionHead" class="pt115-partition-head d-flex flex-wrap align-center ga-2">
        <strong class="text-body-2">{{ entry.section.partitionLabel }}</strong>
        <span class="pt115-meta-text text-medium-emphasis">{{ entry.section.partitionCountText }}</span>
      </div>
      <div
        v-if="entry.rowType === 'group-head'"
        class="pt115-reason-group-head d-flex flex-wrap align-center ga-2 cursor-pointer"
        role="button" tabindex="0"
        @click="toggleReasonGroup(entry.section.key, entry.section)"
        @keydown.enter="toggleReasonGroup(entry.section.key, entry.section)"
      >
        <v-icon size="18" :icon="expandedReasonGroups[entry.section.key] ? 'mdi-chevron-down' : 'mdi-chevron-right'" />
        <strong class="text-body-2">{{ entry.section.kind === 'executed' ? '已执行' : '留在原大包' }} · {{ entry.section.countText }}</strong>
        <span class="pt115-meta-text text-medium-emphasis pt115-wrap">{{ entry.section.kind === 'executed' ? '已真实迁移入库' : entry.section.reason }}</span>
        <span class="pt115-meta-text text-medium-emphasis">{{ expandedReasonGroups[entry.section.key] ? '收起' : '展开查看' }}</span>
      </div>
      <div
        v-else-if="entry.rowType === 'group-footer'"
        class="d-flex align-center justify-center ga-2 py-2"
      >
        <v-progress-circular v-if="entry.section.loading" indeterminate size="20" width="2" color="primary" />
        <span v-if="entry.section.loading" class="pt115-meta-text text-medium-emphasis">正在按需加载该分组明细…</span>
        <v-btn
          v-else-if="entry.section.hasMore"
          size="small"
          variant="tonal"
          color="primary"
          prepend-icon="mdi-chevron-down"
          @click="loadMoreInReasonGroup(entry.section)"
        >
          加载更多（已显示 {{ entry.section.loadedWorks }} / {{ entry.section.totalUnit }} {{ grouped ? '部' : '项' }}）
        </v-btn>
      </div>
      <v-card
        v-else
        :key="entry.item.is_series_group ? entry.item.group_key : entry.item.object_id"
        variant="outlined"
        rounded="lg"
        class="pa-3"
        :class="{ 'pt115-item-executed': entry.item.executed }"
      >
        <!-- 剧集按作品折叠汇总卡片（左标题右对齐固定顺序标签列，参照资源库清单规整排布） -->
        <template v-if="entry.item.is_series_group">
          <div class="d-flex align-start ga-3">
            <div class="pt-1">
              <input
                v-if="groupSelectableIds(entry.item).length || entry.item.executed"
                type="checkbox"
                class="pt115-checkbox"
                :checked="isGroupAllSelected(entry.item)"
                :indeterminate.prop="isGroupSomeSelected(entry.item)"
                :disabled="Boolean(entry.item.executed)"
                :title="entry.item.executed ? '该剧集本组全部子集均已真实执行完成' : '勾选或取消勾选整部剧全部子集'"
                @change="toggleGroupSelection(entry.item)"
              />
              <v-icon v-else size="18" color="medium-emphasis" icon="mdi-minus-circle-outline" />
            </div>
            <div class="flex-grow-1" style="min-width: 0">
              <div class="d-flex flex-wrap align-center justify-space-between ga-2 cursor-pointer" @click="toggleGroupExpand(entry.item.group_key)">
                <div class="d-flex align-center ga-2" style="min-width: 0; flex: 1 1 220px;">
                  <v-btn
                    size="small"
                    variant="tonal"
                    density="compact"
                    :icon="expandedGroups[entry.item.group_key] ? 'mdi-chevron-down' : 'mdi-chevron-right'"
                    @click.stop="toggleGroupExpand(entry.item.group_key)"
                  />
                  <span class="text-subtitle-1 font-weight-bold text-truncate">
                    {{ entry.item.title }}<span v-if="entry.item.year" class="text-body-2 font-weight-regular text-medium-emphasis ml-1">({{ entry.item.year }})</span>
                  </span>
                </div>
                <!-- 右对齐固定顺序标签列：集数 -> 大小 -> 分辨率 -> 规则 -> 探测状态 -> 决策状态 -> 操作 -->
                <div class="d-flex flex-wrap align-center justify-end ga-1 ms-auto">
                  <v-chip size="small" color="primary" variant="tonal">共 {{ entry.item.episode_count }} 集</v-chip>
                  <v-chip v-if="entry.item.total_size" size="small" variant="outlined">{{ formatBytes(entry.item.total_size) }}</v-chip>
                  <v-chip v-if="entry.item.resolution_label && entry.item.resolution_label !== '未知分辨率'" size="small" variant="outlined">
                    {{ entry.item.resolution_label }}
                  </v-chip>
                  <v-chip v-if="entry.item.priority_label && entry.item.priority_label !== '未命中'" size="small" color="secondary" variant="tonal">
                    {{ formatRulePriorityLabel(entry.item.priority_label) }}
                  </v-chip>
                  <v-chip
                    v-if="probeStatusMeta(entry.item.episodes?.[0])"
                    size="small"
                    :color="probeStatusMeta(entry.item.episodes[0]).color"
                    :prepend-icon="probeStatusMeta(entry.item.episodes[0]).icon"
                    variant="tonal"
                  >
                    {{ probeStatusMeta(entry.item.episodes[0]).label }}
                  </v-chip>
                  <v-chip
                    size="small"
                    :color="decisionMeta(entry.item).color"
                    :prepend-icon="decisionMeta(entry.item).icon"
                    :variant="entry.item.executed ? 'flat' : 'tonal'"
                  >
                    {{ decisionMeta(entry.item).label }}
                  </v-chip>
                  <v-btn
                    size="small"
                    variant="text"
                    color="primary"
                    prepend-icon="mdi-refresh"
                    :loading="recomputingKey === entry.item.group_key"
                    :disabled="Boolean(loading || executing || batchProbing || (recomputingKey && recomputingKey !== entry.item.group_key))"
                    @click.stop="recomputeItemOrGroup(entry.item)"
                  >
                    重算
                  </v-btn>
                </div>
              </div>
              <div v-if="entry.item.episodes?.[0]?.probe_failed && entry.item.episodes?.[0]?.probe_error" class="pt115-meta-text text-error mt-1 pt115-wrap">
                探测失败：{{ entry.item.episodes[0].probe_error }}
              </div>

              <div v-if="expandedGroups[entry.item.group_key]" class="mt-3 pt-2 border-t d-flex flex-column ga-2">
                <div v-if="entry.item.common_target_dir" class="pt115-path-text text-medium-emphasis pt115-wrap">
                  <strong>目标目录：</strong>{{ entry.item.common_target_dir }}
                </div>
                <div v-if="entry.item.reason" class="pt115-meta-text text-medium-emphasis pt115-wrap">
                  {{ entry.item.reason }}
                </div>
                <div
                  v-for="ep in entry.item.episodes"
                  :key="ep.object_id"
                  class="d-flex align-start ga-2 pa-2 rounded-lg"
                  style="background: rgba(var(--v-theme-on-surface), 0.035)"
                >
                  <div class="pt-1">
                    <input
                      v-if="isSelectable(ep) || ep.executed"
                      v-model="selectedIds"
                      type="checkbox"
                      class="pt115-checkbox"
                      :value="ep.object_id"
                      :disabled="Boolean(ep.executed)"
                    />
                    <v-icon v-else size="16" color="medium-emphasis" icon="mdi-minus-circle-outline" />
                  </div>
                  <div class="flex-grow-1" style="min-width: 0">
                    <div class="d-flex flex-wrap align-center justify-space-between ga-2">
                      <div class="d-flex align-center ga-2" style="min-width: 0; flex: 1 1 200px;">
                        <v-chip size="x-small" variant="outlined">S{{ String(ep.season || 0).padStart(2, '0') }}E{{ String(ep.episode || 0).padStart(2, '0') }}</v-chip>
                        <span class="text-body-2 font-weight-medium text-truncate" :title="ep.name">{{ ep.name }}</span>
                      </div>
                      <div class="d-flex flex-wrap align-center justify-end ga-1 ms-auto">
                        <v-chip v-if="ep.size" size="x-small" variant="outlined">{{ formatBytes(ep.size) }}</v-chip>
                        <v-chip v-if="formatUpgradeDelta(ep) !== '—'" size="x-small" color="secondary" variant="tonal">{{ formatUpgradeDelta(ep) }}</v-chip>
                        <v-chip v-if="probeStatusMeta(ep)" size="x-small" :color="probeStatusMeta(ep).color" variant="tonal">{{ probeStatusMeta(ep).label }}</v-chip>
                        <v-btn
                          v-if="canManualProbe(ep)"
                          size="x-small"
                          variant="tonal"
                          color="info"
                          prepend-icon="mdi-waveform"
                          :loading="probingId === ep.object_id"
                          :disabled="Boolean((probingId && probingId !== ep.object_id) || batchProbing)"
                          @click="probeItem(ep)"
                        >
                          探测
                        </v-btn>
                      </div>
                    </div>
                    <div v-if="ep.probe_failed && ep.probe_error" class="pt115-meta-text text-error pt115-wrap mt-1">
                      {{ ep.probe_error }}
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </template>

        <!-- 电影或单集卡片（与剧集分组统一的左标题右对齐固定顺序标签列，冗长文件名/路径折叠到展开详情） -->
        <div v-else class="d-flex align-start ga-3">
          <div class="pt-1">
            <input
              v-if="isSelectable(entry.item) || entry.item.executed"
              v-model="selectedIds"
              type="checkbox"
              class="pt115-checkbox"
              :value="entry.item.object_id"
              :disabled="Boolean(entry.item.executed)"
              :title="entry.item.executed ? '该条目已真实执行完成，已自动禁用防重复执行' : entry.item.decision === 'KEEP_IN_PACKAGE' ? '手动勾选以强制迁移入库' : '勾选此项'"
            />
            <v-icon v-else size="18" color="medium-emphasis" icon="mdi-minus-circle-outline" />
          </div>
          <div class="flex-grow-1" style="min-width: 0">
            <div class="d-flex flex-wrap align-center justify-space-between ga-2 cursor-pointer" @click="toggleSingleExpand(entry.item.object_id)">
              <div class="d-flex align-center ga-2" style="min-width: 0; flex: 1 1 220px;">
                <v-btn
                  size="small"
                  variant="tonal"
                  density="compact"
                  :icon="expandedSingleIds[entry.item.object_id] ? 'mdi-chevron-down' : 'mdi-chevron-right'"
                  @click.stop="toggleSingleExpand(entry.item.object_id)"
                />
                <span class="text-subtitle-1 font-weight-bold text-truncate" :title="entry.item.name">
                  {{ entry.item.title || entry.item.name }}<span v-if="entry.item.year" class="text-body-2 font-weight-regular text-medium-emphasis ml-1">({{ entry.item.year }})</span>
                </span>
              </div>
              <!-- 右对齐固定顺序标签列：大小 -> 分辨率 -> 规则 -> 探测状态 -> 决策状态 -> 操作 -->
              <div class="d-flex flex-wrap align-center justify-end ga-1 ms-auto">
                <v-chip v-if="entry.item.size" size="small" variant="outlined">{{ formatBytes(entry.item.size) }}</v-chip>
                <v-chip v-if="entry.item.resolution_label && entry.item.resolution_label !== '未知分辨率'" size="small" variant="outlined">
                  {{ entry.item.resolution_label }}
                </v-chip>
                <v-chip v-if="formatUpgradeDelta(entry.item) !== '—'" size="small" color="secondary" variant="tonal">
                  {{ formatUpgradeDelta(entry.item) }}
                </v-chip>
                <v-chip
                  v-if="probeStatusMeta(entry.item)"
                  size="small"
                  :color="probeStatusMeta(entry.item).color"
                  :prepend-icon="probeStatusMeta(entry.item).icon"
                  variant="tonal"
                >
                  {{ probeStatusMeta(entry.item).label }}
                </v-chip>
                <v-chip
                  size="small"
                  :color="decisionMeta(entry.item).color"
                  :prepend-icon="decisionMeta(entry.item).icon"
                  :variant="entry.item.executed ? 'flat' : 'tonal'"
                >
                  {{ decisionMeta(entry.item).label }}
                </v-chip>
                <v-btn
                  v-if="canManualProbe(entry.item)"
                  size="small"
                  variant="tonal"
                  color="info"
                  prepend-icon="mdi-waveform"
                  :loading="probingId === entry.item.object_id"
                  :disabled="Boolean((probingId && probingId !== entry.item.object_id) || batchProbing)"
                  @click.stop="probeItem(entry.item)"
                >
                  探测
                </v-btn>
                <v-btn
                  size="small"
                  variant="text"
                  color="primary"
                  prepend-icon="mdi-refresh"
                  :loading="recomputingKey === entry.item.object_id"
                  :disabled="Boolean(loading || executing || batchProbing || (recomputingKey && recomputingKey !== entry.item.object_id))"
                  @click.stop="recomputeItemOrGroup(entry.item)"
                >
                  重算
                </v-btn>
              </div>
            </div>
            <div v-if="entry.item.probe_failed && entry.item.probe_error" class="pt115-meta-text text-error mt-1 pt115-wrap">
              探测失败：{{ entry.item.probe_error }}
            </div>
            <!-- 展开详情：冗长原文件名、媒体探测参数、目标路径收纳于此 -->
            <div v-if="expandedSingleIds[entry.item.object_id]" class="mt-2 pt-2 border-t d-flex flex-column ga-1">
              <div class="pt115-meta-text text-medium-emphasis pt115-wrap">
                <strong>原文件名：</strong>{{ entry.item.name }}
              </div>
              <div v-if="entry.item.reason" class="pt115-meta-text text-medium-emphasis pt115-wrap">
                <strong>说明：</strong>{{ entry.item.executed ? `已于批次 ${entry.item.executed_run_id || ''} 完成真实迁移入库与 STRM 生成（已锁定防重复执行）` : entry.item.reason }}
              </div>
              <div v-if="entry.item.probe_info" class="d-flex flex-wrap ga-1 mt-1">
                <v-chip v-if="entry.item.probe_info?.dolby_vision" size="x-small" color="deep-purple" variant="tonal">杜比视界</v-chip>
                <v-chip v-else-if="entry.item.probe_info?.hdr" size="x-small" color="amber-darken-2" variant="tonal">HDR</v-chip>
                <v-chip v-if="entry.item.probe_info?.has_chinese_sub" size="x-small" color="teal" variant="tonal">内封中字</v-chip>
                <v-chip v-for="uReason in (entry.item.unmatched_reasons || [])" :key="uReason" size="x-small" color="warning" variant="tonal">{{ uReason }}</v-chip>
              </div>
              <div v-if="entry.item.executed_target_path || entry.item.target?.target_path || entry.item.manual_target?.target_path" class="pt115-path-text text-medium-emphasis pt115-wrap">
                <strong>{{ entry.item.decision === 'KEEP_IN_PACKAGE' && !entry.item.executed ? '强迁目标：' : '目标路径：' }}</strong>{{ entry.item.executed_target_path || entry.item.target?.target_path || entry.item.manual_target?.target_path }}
              </div>
              <div v-if="entry.item.staging_path && !entry.item.executed" class="pt115-path-text text-warning pt115-wrap">
                <strong>旧版暂存：</strong>{{ entry.item.staging_path }}
              </div>
            </div>
          </div>
        </div>
      </v-card>
      </template>

      <!-- 留在原大包折叠视图不分页（全部原因组一页展示，展开后组内按需加载）；其他视图维持原有分页栏 -->
      <div v-if="isKeepViewActive" class="pt115-list-pager">
        <span class="pt115-meta-text text-medium-emphasis">
          折叠视图（不分页）· 共 {{ pagedDisplay.totalReasonGroups || 0 }} 个原因分组 · 共 {{ pagedDisplay.total }} 部<template v-if="pagedDisplay.totalFiles && pagedDisplay.totalFiles !== pagedDisplay.total">（共 {{ pagedDisplay.totalFiles }} 项）</template>，点击任意原因组展开按需加载
        </span>
      </div>
      <div v-else class="pt115-list-pager">
        <span class="pt115-meta-text text-medium-emphasis">
          第 {{ pagedDisplay.page }} / {{ pagedDisplay.totalPages }} 页 · 显示 {{ pagedDisplay.start }}-{{ pagedDisplay.end }} / 共 {{ pagedDisplay.total }} 部<template v-if="pagedDisplay.totalFiles && pagedDisplay.totalFiles !== pagedDisplay.total">（共 {{ pagedDisplay.totalFiles }} 项）</template>
        </span>
        <div class="d-flex flex-wrap align-center ga-2 ms-auto">
          <div class="d-flex align-center ga-1">
            <span class="pt115-meta-text text-medium-emphasis">每页</span>
            <v-btn
              v-for="sz in PAGE_SIZE_OPTIONS"
              :key="sz"
              size="x-small"
              :variant="pageSize === sz ? 'flat' : 'outlined'"
              :color="pageSize === sz ? 'primary' : undefined"
              @click="pageSize = sz"
            >
              {{ sz }} 部
            </v-btn>
          </div>
          <v-pagination
            v-if="pagedDisplay.totalPages > 1"
            v-model="page"
            :length="pagedDisplay.totalPages"
            :total-visible="5"
            density="compact"
            aria-label="筛选列表分页"
          />
        </div>
      </div>
    </div>
    <v-card v-else variant="tonal" rounded="lg" class="pa-8 text-center pt115-stage-placeholder">
      <v-icon size="38" color="medium-emphasis" icon="mdi-folder-search-outline" class="mb-2" />
      <p class="text-body-1 text-medium-emphasis mb-0">当前筛选下暂无条目，可切换筛选标签或点击「开始扫描筛选」。</p>
    </v-card>
  </v-card>

  <v-dialog v-model="confirmLiveDialog" max-width="560">
    <v-card rounded="lg">
      <v-card-title class="text-h6 text-error">确认开始真实 115 执行？</v-card-title>
      <v-card-text>
        <p class="text-body-2 mb-2">
          本次共选中 <strong>{{ selectedTasks.length }}</strong> 项（新增 {{ selectedAddCount }} 项、洗版 {{ selectedUpgradeCount }} 项<span v-if="selectedForceCount">、手动强迁 {{ selectedForceCount }} 项</span>）。
        </p>
        <p class="text-body-2 text-medium-emphasis mb-3">
          将对 115 云端执行真实移动与重命名（洗版旧文件仅移入暂存区绝不硬删），在本地生成 .strm 文件并触发 MP 刮削；执行后可在「3. 执行记录与回滚」一键逆序回滚并清理本地残留。
        </p>
        <v-list density="compact" class="bg-surface-variant rounded-lg pa-2">
          <v-list-item
            v-for="task in selectedTasks.slice(0, 5)"
            :key="task.object_id"
            :title="task.name"
            :subtitle="`目标：${task.target?.target_path || ''}`"
          />
          <v-list-item
            v-if="selectedTasks.length > 5"
            :title="`…… 其余 ${selectedTasks.length - 5} 项`"
          />
        </v-list>
      </v-card-text>
      <v-card-actions class="justify-end ga-2 pa-3">
        <v-btn variant="text" @click="confirmLiveDialog = false">取消</v-btn>
        <v-btn color="error" variant="flat" @click="confirmLiveExecute">确认开始真实执行</v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<style scoped>
.pt115-kpi-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(125px, 1fr));
  gap: 8px;
}
.pt115-wrap {
  overflow-wrap: anywhere;
  word-break: break-word;
}
.pt115-path-line {
  opacity: 0.85;
}
.pt115-item-executed {
  border-color: rgb(var(--v-theme-success));
  background: rgba(var(--v-theme-success), 0.05);
}
</style>
