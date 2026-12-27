<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { apiFor, failure } from './feedback.js'
import { pollPtJob } from './ptJobPoll.js'
import { buildYearOptions } from './coreLoop.js'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const api = apiFor(props)
const url = path => `plugin/${props.pluginId}${path}`

const loading = ref(false)
const importing = ref(false)
const importingSource = ref('')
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
const queueData = ref({ items: [], total: 0, total_pages: 0, status_counts: {}, backpressure: {}, chart_status: {} })
const scheduleCfg = reactive({
  min_free_disk_gb: 150,
  max_concurrent_downloads: 5,
  max_inflight_tasks: 10,
  batch_submit_size: 3,
  chart_auto_import_enabled: false,
  chart_auto_import_sources: ['douban_top250', 'douban_tv_hot'],
  chart_auto_import_interval_hours: 24,
  chart_auto_import_min_rating: 0,
  chart_auto_import_genre: '',
  chart_auto_import_region: '',
  chart_auto_import_year: '',
  chart_auto_import_exclude_genres: ['演唱会', '纪录片', '真人秀', '脱口秀', '短片'],
})

// 探索选片状态（支持跨页累积勾选、豆瓣图片代理、非影视排除、30/60/90 每页可选）
const discoverOpen = ref(true)
const discoverLoading = ref(false)
const discoverEnqueuing = ref(false)
const discoverError = ref('')
const discoverItems = ref([])
const discoverSelectedMap = ref({})
const discoverExhausted = ref(false)
const discoverHasMore = ref(false)
const discoverTruncatedByBudget = ref(false)
const discoverStatusNote = ref('')
let discoverReqSeq = 0
const failedPosterKeys = ref({})
const discoverFilters = reactive({
  provider: 'douban',
  media_type: 'movie',
  sort: 'score',
  min_rating: 7.5,
  genre: '',
  region: '',
  year: '',
  exclude_genres: ['演唱会', '纪录片', '真人秀', '脱口秀', '短片'],
  count: 60,
  page: 1,
})

const EXCLUDE_GENRE_OPTIONS = [
  { title: '演唱会', value: '演唱会' },
  { title: '纪录片', value: '纪录片' },
  { title: '真人秀', value: '真人秀' },
  { title: '脱口秀', value: '脱口秀' },
  { title: '短片', value: '短片' },
  { title: '音乐', value: '音乐' },
]
const DISCOVER_COUNT_OPTIONS = [
  { title: '每页 30 部', value: 30 },
  { title: '每页 60 部', value: 60 },
  { title: '每页 90 部', value: 90 },
]

function posterSrc(rawUrl) {
  const clean = String(rawUrl || '').trim()
  if (!clean) return ''
  if (clean.startsWith('/api/v1/system/img')) return clean
  if (/doubanio\.com|douban\.com/i.test(clean)) {
    return `/api/v1/system/img/0?imgurl=${encodeURIComponent(clean)}&cache=true`
  }
  return clean
}

function onPosterError(item) {
  failedPosterKeys.value = { ...failedPosterKeys.value, [discoverKey(item)]: true }
}

const PROVIDER_OPTIONS = [
  { title: '豆瓣', value: 'douban' },
  { title: 'TMDB', value: 'tmdb' },
]
const MEDIA_TYPE_OPTIONS = [
  { title: '电影', value: 'movie' },
  { title: '电视剧', value: 'tv' },
]
const SORT_OPTIONS = [
  { title: '高分优先', value: 'score' },
  { title: '近期热度', value: 'hot' },
  { title: '首播/上映时间', value: 'time' },
]
const RATING_OPTIONS = [
  { title: '不限评分', value: 0 },
  { title: '≥ 6.0 分', value: 6.0 },
  { title: '≥ 7.0 分', value: 7.0 },
  { title: '≥ 7.5 分', value: 7.5 },
  { title: '≥ 8.0 分', value: 8.0 },
  { title: '≥ 8.5 分', value: 8.5 },
]
const GENRE_OPTIONS = [
  { title: '全部风格', value: '' },
  { title: '剧情', value: '剧情' },
  { title: '喜剧', value: '喜剧' },
  { title: '动作', value: '动作' },
  { title: '科幻', value: '科幻' },
  { title: '悬疑', value: '悬疑' },
  { title: '犯罪', value: '犯罪' },
  { title: '爱情', value: '爱情' },
  { title: '动画', value: '动画' },
  { title: '惊悚', value: '惊悚' },
  { title: '纪录片', value: '纪录片' },
  { title: '家庭', value: '家庭' },
]
const REGION_OPTIONS = [
  { title: '全部地区', value: '' },
  { title: '中国大陆', value: '中国大陆' },
  { title: '中国香港', value: '中国香港' },
  { title: '中国台湾', value: '中国台湾' },
  { title: '美国', value: '美国' },
  { title: '日本', value: '日本' },
  { title: '韩国', value: '韩国' },
  { title: '英国', value: '英国' },
  { title: '欧美', value: '欧美' },
]
const YEAR_OPTIONS = buildYearOptions()
const CHART_BUTTONS = [
  { key: 'douban_top250', label: '豆瓣电影 Top250', icon: 'mdi-movie-star-outline', count: 250, color: 'primary' },
  { key: 'douban_tv_hot', label: '豆瓣最近热门剧集（综合含外语）', icon: 'mdi-television-classic', count: 100, color: 'secondary' },
  { key: 'douban_tv_weekly_global', label: '豆瓣一周全球口碑剧集榜', icon: 'mdi-earth', count: 50, color: 'info' },
  { key: 'douban_tv_weekly_chinese', label: '豆瓣一周华语口碑剧集榜', icon: 'mdi-star-circle-outline', count: 50, color: 'primary' },
  { key: 'douban_show_hot', label: '豆瓣最近热门综艺', icon: 'mdi-microphone-variant', count: 100, color: 'warning' },
  { key: 'douban_movie_hot', label: '豆瓣最近热门电影', icon: 'mdi-fire', count: 100, color: 'info' },
]

const bp = computed(() => queueData.value?.backpressure || {})
const chartStatus = computed(() => queueData.value?.chart_status || { charts: {} })
const chartsMap = computed(() => chartStatus.value?.charts || {})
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

function discoverKey(item) {
  return `${item.media_type}:${item.tmdb_id}`
}

function isDiscoverSelectable(item) {
  return Boolean(item && !item.in_library && !item.in_queue && !item.subscribed)
}

const discoverSelectedCount = computed(() => Object.keys(discoverSelectedMap.value).length)
const selectableDiscoverItems = computed(() => discoverItems.value.filter(isDiscoverSelectable))
const allDiscoverSelected = computed(() => (
  selectableDiscoverItems.value.length > 0
  && selectableDiscoverItems.value.every(it => Boolean(discoverSelectedMap.value[discoverKey(it)]))
))

function isDiscoverChecked(item) {
  return Boolean(discoverSelectedMap.value[discoverKey(item)])
}

function toggleDiscoverSelect(item) {
  if (!isDiscoverSelectable(item)) return
  const key = discoverKey(item)
  const next = { ...discoverSelectedMap.value }
  if (next[key]) delete next[key]
  else next[key] = item
  discoverSelectedMap.value = next
}

function selectAllDiscover() {
  const next = { ...discoverSelectedMap.value }
  for (const it of selectableDiscoverItems.value) {
    next[discoverKey(it)] = it
  }
  discoverSelectedMap.value = next
}

function unselectPageDiscover() {
  const next = { ...discoverSelectedMap.value }
  for (const it of selectableDiscoverItems.value) {
    delete next[discoverKey(it)]
  }
  discoverSelectedMap.value = next
}

function clearDiscoverSelection() {
  discoverSelectedMap.value = {}
}

function chartInfo(key) {
  return chartsMap.value?.[key] || {}
}

function chartButtonText(btn) {
  const info = chartInfo(btn.key)
  if (info.all_covered) return `${btn.label} · 已导入（检查增量）`
  if (info.last_imported_at) return `${btn.label}（增量同步）`
  return `导入${btn.label}`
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
    queueData.value = res || { items: [], total: 0, total_pages: 0, status_counts: {}, backpressure: {}, chart_status: {} }
    if (configRes?.config) {
      Object.assign(scheduleCfg, configRes.config)
      if (!Array.isArray(scheduleCfg.chart_auto_import_sources)) {
        scheduleCfg.chart_auto_import_sources = ['douban_top250', 'douban_tv_hot']
      }
      if (!Array.isArray(scheduleCfg.chart_auto_import_exclude_genres)) {
        scheduleCfg.chart_auto_import_exclude_genres = ['演唱会', '纪录片', '真人秀', '脱口秀', '短片']
      }
    }
  } catch (err) {
    error.value = failure(err, '读取自动追片队列失败')
  } finally {
    loading.value = false
  }
}

async function runDiscover(resetPage = false) {
  if (resetPage) {
    discoverFilters.page = 1
    discoverSelectedMap.value = {}
  }
  const seq = ++discoverReqSeq
  const targetCount = Number(discoverFilters.count || 60)
  discoverLoading.value = true
  discoverError.value = ''
  discoverStatusNote.value = ''
  discoverExhausted.value = false
  discoverHasMore.value = false
  discoverTruncatedByBudget.value = false
  failedPosterKeys.value = {}
  try {
    const params = {
      provider: discoverFilters.provider,
      media_type: discoverFilters.media_type,
      sort: discoverFilters.sort,
      min_rating: discoverFilters.min_rating,
      genre: discoverFilters.genre,
      region: discoverFilters.region,
      year: discoverFilters.year,
      exclude_genres: (discoverFilters.exclude_genres || []).join(','),
      page: discoverFilters.page,
      count: targetCount,
    }
    let lastCount = -1
    const maxAutoContinue = 4
    for (let round = 0; round <= maxAutoContinue; round += 1) {
      const res = await api.get(url('/pt/schedule/discover'), {
        params,
        feedback: 'silent',
      })
      if (seq !== discoverReqSeq) return
      const items = Array.isArray(res?.items) ? res.items : []
      discoverItems.value = items
      discoverExhausted.value = Boolean(res?.exhausted)
      discoverHasMore.value = Boolean(res?.has_more)
      discoverTruncatedByBudget.value = Boolean(res?.truncated_by_budget)
      if (res?.error) {
        discoverError.value = res.error
        discoverStatusNote.value = ''
        break
      }
      if (!res?.truncated_by_budget || !res?.has_more || res?.exhausted || items.length >= targetCount) {
        discoverStatusNote.value = ''
        break
      }
      if (items.length <= lastCount) {
        discoverStatusNote.value = `筛选条件较严格，当前已加载 ${items.length}/${targetCount} 部（上游仍有更多结果，可点击「继续加载本页」续拉）`
        break
      }
      lastCount = items.length
      if (round < maxAutoContinue) {
        discoverStatusNote.value = `筛选条件较严格，正在自动续拉凑满本页（当前已找到 ${items.length}/${targetCount} 部）…`
      } else {
        discoverStatusNote.value = `筛选条件极严格，已自动续拉至 ${items.length}/${targetCount} 部（上游尚未耗尽，可点击「继续加载本页」继续搜索）`
      }
    }
  } catch (err) {
    if (seq === discoverReqSeq) {
      discoverError.value = failure(err, '探索选片查询失败')
    }
  } finally {
    if (seq === discoverReqSeq) {
      discoverLoading.value = false
    }
  }
}

async function enqueueDiscoverSelected() {
  const picked = Object.values(discoverSelectedMap.value).filter(isDiscoverSelectable)
  if (!picked.length) return
  discoverEnqueuing.value = true
  error.value = ''
  notice.value = ''
  try {
    const payloadItems = picked.map(it => ({
      source: it.source || `discover_${discoverFilters.provider}`,
      media_type: it.media_type,
      tmdb_id: it.tmdb_id,
      douban_id: it.douban_id || '',
      title: it.title,
      year: it.year,
      rating: it.rating,
    }))
    const res = await api.post(
      url('/pt/schedule/import'),
      { source: `discover_${discoverFilters.provider}`, items: payloadItems },
      { feedback: 'silent' },
    )
    const added = Number(res?.imported ?? 0)
    const skipLib = Number(res?.skipped_in_library ?? 0)
    const skipSub = Number(res?.skipped_subscribed ?? 0)
    const dups = Number(res?.duplicates ?? 0)
    notice.value = `探索选片入队完成：新增排队 ${added} 部，自动跳过 115 已有 ${skipLib} 部、已订阅 ${skipSub} 部、已在队列 ${dups} 部`
    const pickedKeys = new Set(picked.map(discoverKey))
    discoverSelectedMap.value = {}
    // 即时更新当前海报墙条目的在队列状态
    discoverItems.value = discoverItems.value.map(it => (
      pickedKeys.has(discoverKey(it)) ? { ...it, in_queue: true, queue_status: 'QUEUED' } : it
    ))
    await loadQueue()
  } catch (err) {
    error.value = failure(err, '批量加入追片队列失败')
  } finally {
    discoverEnqueuing.value = false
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
      chart_auto_import_enabled: Boolean(scheduleCfg.chart_auto_import_enabled),
      chart_auto_import_sources: Array.isArray(scheduleCfg.chart_auto_import_sources) ? scheduleCfg.chart_auto_import_sources : [],
      chart_auto_import_interval_hours: Number(scheduleCfg.chart_auto_import_interval_hours || 24),
      chart_auto_import_min_rating: Number(scheduleCfg.chart_auto_import_min_rating || 0),
      chart_auto_import_genre: String(scheduleCfg.chart_auto_import_genre || ''),
      chart_auto_import_region: String(scheduleCfg.chart_auto_import_region || ''),
      chart_auto_import_year: String(scheduleCfg.chart_auto_import_year || ''),
      chart_auto_import_exclude_genres: Array.isArray(scheduleCfg.chart_auto_import_exclude_genres) ? scheduleCfg.chart_auto_import_exclude_genres : [],
    }, { feedback: 'silent' })
    notice.value = '自动追片水位参数与榜单定时增量导入设置已保存'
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

async function importDouban(btn) {
  const source = typeof btn === 'string' ? btn : btn.key
  const label = typeof btn === 'string' ? source : btn.label
  const requestedCount = typeof btn === 'string' ? (source === 'douban_top250' ? 250 : 100) : btn.count
  importing.value = true
  importingSource.value = source
  error.value = ''
  notice.value = ''
  jobMessage.value = `正在后台拉取「${label}」并自动排除 115 已有与已订阅影片…`
  try {
    const start = await api.post(url('/pt/schedule/import'), { source, page: 1, count: requestedCount, async_mode: true }, { feedback: 'silent' })
    const job = start?.job_id
      ? await pollPtJob(api, props.pluginId, start.job_id, p => { jobMessage.value = p?.message || '片单导入去重中…' })
      : { result: start, progress: {} }
    const res = job?.result || start || {}
    const added = Number(res?.imported ?? 0)
    const total = Number(res?.total_received ?? 0)
    const skipLib = Number(res?.skipped_in_library ?? 0)
    const skipSub = Number(res?.skipped_subscribed ?? 0)
    const dups = Number(res?.duplicates ?? 0)
    if (total === 0) {
      notice.value = `「${label}」暂未拉取到条目，请检查豆瓣数据源连通性`
    } else if (added === 0) {
      notice.value = `「${label}」已全部覆盖（共 ${total} 部均已在 115 库/已订阅/追片队列，本次无新上榜：库内跳过 ${skipLib}、订阅跳过 ${skipSub}、队列已有 ${dups}）`
    } else {
      notice.value = `「${label}」增量导入完成：新增排队 ${added} 部，115 已有跳过 ${skipLib} 部，已在订阅跳过 ${skipSub} 部，队列已有 ${dups} 部`
    }
    await loadQueue()
  } catch (err) {
    error.value = failure(err, `导入「${label}」失败`)
  } finally {
    importing.value = false
    importingSource.value = ''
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
            保护线 ≥ {{ bp.min_free_disk_gb ?? 150 }} GB · 所在存储卷 {{ bp.disk_monitor_path || '/' }}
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
          <v-chip v-if="chartStatus.auto_enabled" color="info" variant="tonal" size="small" prepend-icon="mdi-clock-check-outline">
            榜单定时增量每 {{ chartStatus.interval_hours || 24 }} 小时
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
            title="开启后持续按设置调度队列"
            @click="toggleScheduler(true, false)"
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

    <!-- 追片与榜单定时增量导入设置 -->
    <v-expand-transition>
      <v-card v-if="settingsOpen" variant="outlined" rounded="lg" class="pa-4 mb-3">
        <div class="text-subtitle-1 font-weight-bold mb-1">自动追片与榜单定时增量设置</div>
        <div class="pt115-meta-text text-medium-emphasis mb-3">剩余空间按下载目录所在的整个存储卷统计。开启榜单定时增量导入后，新上榜影片将自动跳过 115 已有与已订阅并加入追片队列。</div>
        <v-row dense>
          <v-col cols="12" sm="6" md="3"><v-text-field v-model.number="scheduleCfg.min_free_disk_gb" type="number" min="1" label="最低剩余保护线（GB）" variant="outlined" density="compact" hide-details /></v-col>
          <v-col cols="12" sm="6" md="3"><v-text-field v-model.number="scheduleCfg.max_concurrent_downloads" type="number" min="1" max="50" label="同时下载上限" variant="outlined" density="compact" hide-details /></v-col>
          <v-col cols="12" sm="6" md="3"><v-text-field v-model.number="scheduleCfg.max_inflight_tasks" type="number" min="1" max="200" label="处理中任务上限" variant="outlined" density="compact" hide-details /></v-col>
          <v-col cols="12" sm="6" md="3"><v-text-field v-model.number="scheduleCfg.batch_submit_size" type="number" min="1" max="20" label="每轮最多提交数" variant="outlined" density="compact" hide-details /></v-col>
        </v-row>
        <v-divider class="my-3" />
        <v-row dense align="center">
          <v-col cols="12" sm="4">
            <v-switch
              v-model="scheduleCfg.chart_auto_import_enabled"
              color="primary"
              label="开启榜单定时增量导入"
              density="compact"
              hide-details
            />
          </v-col>
          <v-col cols="12" sm="5">
            <v-select
              v-model="scheduleCfg.chart_auto_import_sources"
              :items="CHART_BUTTONS.map(b => ({ title: b.label, value: b.key }))"
              label="定时导入榜单来源"
              multiple
              chips
              closable-chips
              variant="outlined"
              density="compact"
              hide-details
            />
          </v-col>
          <v-col cols="12" sm="3">
            <v-text-field
              v-model.number="scheduleCfg.chart_auto_import_interval_hours"
              type="number"
              min="1"
              max="168"
              label="定时导入周期（小时）"
              variant="outlined"
              density="compact"
              hide-details
            />
          </v-col>
        </v-row>
        <div class="pt115-meta-text text-medium-emphasis mt-3 mb-2">
          榜单定时导入筛选（复用探索选片口径；暂无评分的新片/新剧默认不被评分下限误杀，仅过滤已出分且低于下限的作品）：
        </div>
        <v-row dense class="mb-2">
          <v-col cols="6" sm="3">
            <v-select v-model="scheduleCfg.chart_auto_import_min_rating" :items="RATING_OPTIONS" label="评分下限" variant="outlined" density="compact" hide-details />
          </v-col>
          <v-col cols="6" sm="3">
            <v-select v-model="scheduleCfg.chart_auto_import_genre" :items="GENRE_OPTIONS" label="风格" variant="outlined" density="compact" hide-details />
          </v-col>
          <v-col cols="6" sm="3">
            <v-select v-model="scheduleCfg.chart_auto_import_region" :items="REGION_OPTIONS" label="地区" variant="outlined" density="compact" hide-details />
          </v-col>
          <v-col cols="6" sm="3">
            <v-select v-model="scheduleCfg.chart_auto_import_year" :items="YEAR_OPTIONS" label="年代" variant="outlined" density="compact" hide-details />
          </v-col>
        </v-row>
        <v-row dense class="mb-2">
          <v-col cols="12">
            <v-select
              v-model="scheduleCfg.chart_auto_import_exclude_genres"
              :items="EXCLUDE_GENRE_OPTIONS"
              label="排除非影视类型（默认排除演唱会/纪录片/真人秀/脱口秀/短片）"
              multiple
              chips
              closable-chips
              variant="outlined"
              density="compact"
              hide-details
            />
          </v-col>
        </v-row>
        <div v-if="Object.values(chartsMap).some(c => c.last_imported_at > 0)" class="d-flex flex-wrap ga-2 mt-2">
          <v-chip
            v-for="c in Object.values(chartsMap).filter(x => x.last_imported_at > 0)"
            :key="c.key"
            size="small"
            variant="tonal"
            color="info"
          >
            {{ c.label }}：入队 {{ c.last_imported || 0 }}
            <span v-if="c.last_skipped_low_rating"> · 低分 {{ c.last_skipped_low_rating }}</span>
            <span v-if="c.last_skipped_excluded_genre"> · 排除类型 {{ c.last_skipped_excluded_genre }}</span>
            <span v-if="c.last_skipped_filter_mismatch"> · 条件不符 {{ c.last_skipped_filter_mismatch }}</span>
            <span v-if="c.last_skipped_in_library"> · 115已有 {{ c.last_skipped_in_library }}</span>
            <span v-if="c.last_skipped_subscribed"> · 已订阅 {{ c.last_skipped_subscribed }}</span>
          </v-chip>
        </div>
        <div class="d-flex justify-end mt-3">
          <v-btn color="primary" prepend-icon="mdi-content-save" :loading="savingSettings" @click="saveScheduleSettings">保存追片设置</v-btn>
        </div>
      </v-card>
    </v-expand-transition>

    <!-- 核心模块：探索选片（海报墙） -->
    <v-card variant="outlined" rounded="lg" class="pa-3 mb-3">
      <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-2">
        <div class="pt115-section-title">
          <span class="pt115-icon-badge"><v-icon size="16" icon="mdi-compass-outline" /></span>
          <span>探索选片（豆瓣 / TMDB 海报墙，勾选一键入队）</span>
        </div>
        <v-btn size="small" variant="text" :prepend-icon="discoverOpen ? 'mdi-chevron-up' : 'mdi-chevron-down'" @click="discoverOpen = !discoverOpen">
          {{ discoverOpen ? '收起探索选片' : '展开探索选片' }}
        </v-btn>
      </div>

      <v-expand-transition>
        <div v-if="discoverOpen">
          <v-row dense class="mb-2 pt115-discover-filter-row" align="center">
            <v-col cols="6" sm="3" md="3">
              <v-select v-model="discoverFilters.provider" :items="PROVIDER_OPTIONS" label="数据源" variant="outlined" density="compact" hide-details />
            </v-col>
            <v-col cols="6" sm="3" md="3">
              <v-select v-model="discoverFilters.media_type" :items="MEDIA_TYPE_OPTIONS" label="类型" variant="outlined" density="compact" hide-details />
            </v-col>
            <v-col cols="6" sm="3" md="3">
              <v-select v-model="discoverFilters.sort" :items="SORT_OPTIONS" label="排序" variant="outlined" density="compact" hide-details />
            </v-col>
            <v-col cols="6" sm="3" md="3">
              <v-select v-model="discoverFilters.min_rating" :items="RATING_OPTIONS" label="评分下限" variant="outlined" density="compact" hide-details />
            </v-col>
          </v-row>

          <v-row dense class="mb-2 pt115-discover-filter-row" align="center">
            <v-col cols="6" sm="3" md="3">
              <v-select v-model="discoverFilters.genre" :items="GENRE_OPTIONS" label="风格" variant="outlined" density="compact" hide-details />
            </v-col>
            <v-col cols="6" sm="3" md="3">
              <v-select v-model="discoverFilters.region" :items="REGION_OPTIONS" label="地区" variant="outlined" density="compact" hide-details />
            </v-col>
            <v-col cols="6" sm="3" md="3">
              <v-select v-model="discoverFilters.year" :items="YEAR_OPTIONS" label="年代" variant="outlined" density="compact" hide-details />
            </v-col>
            <v-col cols="6" sm="3" md="3">
              <v-btn block color="primary" variant="flat" prepend-icon="mdi-magnify" class="pt115-action-btn pt115-discover-search-btn" :loading="discoverLoading" @click="runDiscover(true)">
                探索选片
              </v-btn>
            </v-col>
          </v-row>

          <v-row dense class="mb-2 pt115-discover-exclude-row" align="stretch">
            <v-col cols="12" sm="8" md="9">
              <v-select
                v-model="discoverFilters.exclude_genres"
                :items="EXCLUDE_GENRE_OPTIONS"
                label="默认排除非影视类型（防止演唱会/综艺霸榜）"
                multiple
                chips
                closable-chips
                variant="outlined"
                density="compact"
                hide-details
              />
            </v-col>
            <v-col cols="12" sm="4" md="3">
              <v-select
                v-model="discoverFilters.count"
                :items="DISCOVER_COUNT_OPTIONS"
                label="每页加载数量"
                variant="outlined"
                density="compact"
                hide-details
              />
            </v-col>
          </v-row>

          <v-alert v-if="discoverError" type="warning" variant="tonal" density="compact" class="mb-2">{{ discoverError }}</v-alert>
          <v-alert v-if="discoverStatusNote" type="info" variant="tonal" density="compact" class="mb-2">
            <div class="d-flex flex-wrap align-center justify-space-between ga-2">
              <span>{{ discoverStatusNote }}</span>
              <v-btn
                v-if="discoverTruncatedByBudget && discoverHasMore && !discoverLoading"
                size="x-small"
                color="primary"
                variant="tonal"
                @click="runDiscover(false)"
              >
                继续加载本页
              </v-btn>
            </div>
          </v-alert>

          <div v-if="discoverItems.length" class="d-flex flex-wrap align-center justify-space-between ga-2 mb-2">
            <div class="d-flex flex-wrap align-center ga-2">
              <span class="pt115-meta-text text-medium-emphasis">
                本页 {{ discoverItems.length }} 部（可入队 {{ selectableDiscoverItems.length }} 部，累计已选 {{ discoverSelectedCount }} 部·支持跨页）
              </span>
              <v-btn size="small" variant="outlined" :disabled="!selectableDiscoverItems.length" @click="allDiscoverSelected ? unselectPageDiscover() : selectAllDiscover()">
                {{ allDiscoverSelected ? '取消本页全选' : '全选本页可入队' }}
              </v-btn>
              <v-btn v-if="discoverSelectedCount > 0" size="small" variant="text" @click="clearDiscoverSelection">
                清空全部已选
              </v-btn>
              <v-btn
                size="small"
                color="primary"
                variant="flat"
                prepend-icon="mdi-playlist-plus"
                :loading="discoverEnqueuing"
                :disabled="!discoverSelectedCount"
                @click="enqueueDiscoverSelected"
              >
                一键加入追片队列 ({{ discoverSelectedCount }})
              </v-btn>
            </div>
            <div class="d-flex align-center ga-1">
              <v-btn size="x-small" variant="outlined" :disabled="discoverFilters.page <= 1 || discoverLoading" @click="discoverFilters.page -= 1; runDiscover(false)">上一页</v-btn>
              <span class="pt115-meta-text px-1">第 {{ discoverFilters.page }} 页</span>
              <v-btn size="x-small" variant="outlined" :disabled="discoverLoading || (discoverExhausted && !discoverHasMore)" @click="discoverFilters.page += 1; runDiscover(false)">下一页</v-btn>
            </div>
          </div>

          <div v-if="discoverLoading && !discoverItems.length" class="py-4">
            <v-skeleton-loader type="image, list-item-two-line" class="bg-transparent" />
          </div>
          <div v-else-if="discoverItems.length" class="pt115-poster-wall">
            <div
              v-for="item in discoverItems"
              :key="discoverKey(item)"
              class="pt115-poster-card"
              :class="{
                'pt115-poster-card--selected': isDiscoverChecked(item),
                'pt115-poster-card--disabled': !isDiscoverSelectable(item),
              }"
              @click="toggleDiscoverSelect(item)"
            >
              <div class="pt115-poster-media">
                <img
                  v-if="item.poster_url && !failedPosterKeys[discoverKey(item)]"
                  :src="posterSrc(item.poster_url)"
                  :alt="item.title"
                  loading="lazy"
                  referrerpolicy="no-referrer"
                  class="pt115-poster-img"
                  @error="onPosterError(item)"
                />
                <div v-else class="pt115-poster-fallback">
                  <v-icon icon="mdi-movie-open-outline" size="34" />
                </div>
                <div class="pt115-poster-check">
                  <input
                    type="checkbox"
                    class="pt115-checkbox"
                    :checked="isDiscoverChecked(item)"
                    :disabled="!isDiscoverSelectable(item)"
                    @click.stop
                    @change="toggleDiscoverSelect(item)"
                  />
                </div>
                <span v-if="item.rating" class="pt115-poster-rating">★ {{ item.rating }}</span>
                <span v-if="item.in_library" class="pt115-poster-status pt115-poster-status--lib">115 已有</span>
                <span v-else-if="item.subscribed" class="pt115-poster-status pt115-poster-status--sub">已订阅</span>
                <span v-else-if="item.in_queue" class="pt115-poster-status pt115-poster-status--queue">已在队列</span>
              </div>
              <div class="pt115-poster-info">
                <div class="pt115-poster-title" :title="item.title">{{ item.title }}</div>
                <div class="pt115-poster-sub">{{ item.year || '年份未知' }} · {{ item.media_type === 'tv' ? '剧集' : '电影' }}</div>
              </div>
            </div>
          </div>
          <div v-else class="pt115-meta-text text-medium-emphasis py-3 text-center">
            选择筛选条件后点击「探索」，即可直接浏览海报墙、勾选并一键加入追片队列。
          </div>
        </div>
      </v-expand-transition>
    </v-card>

    <!-- 手动添加追片（TMDB ID） -->
    <v-card variant="outlined" rounded="lg" class="pa-3 mb-3">
      <div class="pt115-section-title mb-2">
        <span class="pt115-icon-badge pt115-icon-badge--pink"><v-icon size="16" icon="mdi-movie-search-outline" /></span>
        <span>手动添加追片（TMDB ID，自动跳过 115 已有与已订阅）</span>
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
          <v-btn block color="primary" variant="flat" class="pt115-action-btn h-100" :loading="importing && !importingSource" @click="importManual">加入片单</v-btn>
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
.pt115-poster-wall {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(132px, 1fr));
  gap: 10px;
}
.pt115-poster-card {
  display: flex;
  flex-direction: column;
  border-radius: 12px;
  overflow: hidden;
  border: 1.5px solid rgba(var(--v-theme-on-surface), 0.12);
  background: rgba(var(--v-theme-surface), 0.9);
  cursor: pointer;
  transition: transform 0.15s ease, border-color 0.15s ease, box-shadow 0.15s ease;
}
.pt115-poster-card:hover:not(.pt115-poster-card--disabled) {
  transform: translateY(-2px);
  border-color: rgba(59, 130, 246, 0.55);
  box-shadow: 0 6px 16px rgba(37, 99, 235, 0.14);
}
.pt115-poster-card--selected {
  border-color: #2563eb;
  box-shadow: 0 0 0 2px rgba(37, 99, 235, 0.22);
}
.pt115-poster-card--disabled {
  opacity: 0.68;
  cursor: default;
}
.pt115-poster-media {
  position: relative;
  width: 100%;
  aspect-ratio: 2 / 3;
  background: rgba(var(--v-theme-on-surface), 0.06);
  overflow: hidden;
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
  opacity: 0.45;
}
.pt115-poster-check {
  position: absolute;
  top: 6px;
  left: 6px;
  background: rgba(255, 255, 255, 0.88);
  border-radius: 6px;
  padding: 2px;
  display: flex;
}
.pt115-poster-rating {
  position: absolute;
  top: 6px;
  right: 6px;
  padding: 2px 6px;
  border-radius: 999px;
  background: rgba(15, 23, 42, 0.78);
  color: #fbbf24;
  font-size: 0.72rem;
  font-weight: 700;
}
.pt115-poster-status {
  position: absolute;
  left: 6px;
  right: 6px;
  bottom: 6px;
  text-align: center;
  padding: 2px 6px;
  border-radius: 6px;
  font-size: 0.72rem;
  font-weight: 700;
  color: #fff;
}
.pt115-poster-status--lib { background: rgba(22, 163, 74, 0.88); }
.pt115-poster-status--sub { background: rgba(37, 99, 235, 0.88); }
.pt115-poster-status--queue { background: rgba(100, 116, 139, 0.88); }
.pt115-poster-info {
  padding: 6px 8px;
}
.pt115-poster-title {
  font-size: 0.82rem;
  font-weight: 600;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.pt115-poster-sub {
  font-size: 0.72rem;
  opacity: 0.7;
  margin-top: 2px;
}
.pt115-discover-filter-row {
  padding-top: 4px;
}
.pt115-discover-filter-row :deep(.v-field) {
  min-height: 42px;
}
.pt115-discover-search-btn {
  min-height: 42px;
}
.pt115-discover-exclude-row {
  padding-top: 4px;
}
.pt115-discover-exclude-row :deep(.v-input),
.pt115-discover-exclude-row :deep(.v-input__control),
.pt115-discover-exclude-row :deep(.v-field) {
  height: 100%;
  min-height: 44px;
}
</style>
