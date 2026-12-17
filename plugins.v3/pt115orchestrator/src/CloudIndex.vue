<script setup>
import Feedback from './Feedback.vue'
import { apiFor, failure } from './feedback.js'
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import ByteValue from './ByteValue.vue'
import './workspace.css'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true }, embedded: Boolean })
const defaults = { role: '', name: '', file_id: '', tmdb_id: '' }
const draft = reactive({ ...defaults })
const filters = ref({ ...defaults })
const page = ref(1)
const pageSize = 20
const items = ref([])
const total = ref(0)
const displayed = computed(() => {
  const ids = new Set(items.value.map(item => item.id))
  return items.value.filter(item => item.adapter !== 'public' || !ids.has(item.parallel_observation?.id))
})
const roots = ref([])
const scans = ref([])
const enabled = ref(false)
const nativeEnabled = ref(false)
const nativeRpm = ref(12)
const diagnosticSearch = ref('')
const diagnostics = ref([])
const adapters = ref([])
const duplicateGroups = ref([])
const duplicatePage = ref(1)
const moreDuplicates = ref(false)
const nativeRequests = ref(null)
const root = ref('')
const target = ref('')
const loading = ref(false)
const submitting = ref(false)
const api = apiFor(props)
const report = ref(null)
const view = ref('all')
const focusRow = ref(null)
const advice = computed(() => focusRow.value?.version_advice)
const versionLabels = { skip: '跳过', add: '新增', coexist: '共存', review: '待审', upgrade: '升级', keep: '保留' }
const versionSummary = computed(() => {
  const rows = report.value?.items
  if (!rows?.length || rows.length !== report.value.total) return null
  const counts = Object.fromEntries(Object.keys(versionLabels).map(key => [key, 0]))
  let unverified = 0
  for (const row of rows) {
    const item = row.version_advice
    if (!item?.grade || !Object.hasOwn(counts, item.action)) return null
    counts[item.action]++
    if (['质量未知', '待核验'].includes(item.grade)) unverified++
  }
  return { counts, unverified }
})
const dimensions = {
  height: '分辨率高度', source: '片源', bit_depth: '位深', dynamic_range: '动态范围',
  codec: '视频编码', video_bps: '视频码率', audio_tracks: '音轨数', audio_codec: '音频编码',
  channels: '声道', audio: '音轨', subtitles: '字幕', external_subtitles: '外挂字幕',
  edition: '剪辑版本', size_bytes: '字节数', preferences: '偏好评分'
}
function evidenceText(value) {
  if (Array.isArray(value)) return value.join('、')
  if (value && typeof value === 'object') return JSON.stringify(value)
  return value
}
const views = {all:'全部作品', included:'已计入', excluded:'未计入', manual_review:'人工审核', version_review:'版本待审', difference:'识别差异'}
const visibleWorks = computed(() => (report.value?.items || []).filter(row =>
  view.value === 'all' || (view.value === 'excluded' ? !row.included : row[view.value])))
function selectView(key) {
  view.value = key
  focusRow.value = visibleWorks.value[0] || null
}
watch(() => props.pluginId, async (id, _, invalidate) => {
  report.value = null
  selectView('all')
  const controller = new AbortController()
  invalidate(() => controller.abort())
  try {
    const data = await api.get(`plugin/${id}/packages/sealed/report`,
      { signal: controller.signal, feedback: 'silent' })
    if (!controller.signal.aborted && data.available) report.value = data
  } catch {
    // 封存实验未开放时保留常规索引页面。
  }
}, { immediate: true })
const error = ref('')
const notice = ref('')
const selected = ref(null)
const details = ref(null)
const checking = ref(false)
let detailRequest
const warning = ref('')
const lastAttempt = ref('')
const checkNames = {last_range_success: '历史最近一次成功字节校验', locator: 'STRM 定位', storage_identity: '账号一致性', range: '媒体字节记录',
  redirect: 'HTTP 跳转', playback: 'Emby 播放', size: '容量', sha1: '内容摘要', upload_identity: '上传身份'}
const outcomes = {pass: '通过', fail: '失败', unknown: '未知'}
async function showDetails(id, verify = false) {
  if (checking.value) return
  if (selected.value !== id) lastAttempt.value = ''
  selected.value = id
  if (!verify && details.value?.id !== id) details.value = null
  detailRequest?.abort()
  const controller = new AbortController()
  detailRequest = controller
  checking.value = true
  warning.value = ''
  notice.value = ''
  error.value = ''
  try {
    const options = { signal: controller.signal, feedback: 'silent' }
    const result = verify ? await api.post(url(`items/${id}/verify`), undefined, {
      ...options, params: { remote: false },
    }) : await api.get(url(`items/${id}`), options)
    if (detailRequest !== controller || selected.value !== id) return
    if (result.id !== id || !Array.isArray(result.checks)) throw new Error('invalid_details')
    details.value = result
    if (verify) {
      const checks = result.attempt || []
      const outcome = checks.find(check => check.check_kind === 'locator')
      const problem = checks.find(check => check.outcome === 'fail')
      const ok = outcome?.outcome === 'pass' && !problem
      lastAttempt.value = `${formatDate(Date.now())} · 本地 · ${ok ? '通过' : '未通过或证据不足'} · ${problem?.reason || outcome?.reason || '未知'}`
      if (ok) notice.value = lastAttempt.value
      else warning.value = lastAttempt.value
    } else notice.value = '文件详情已刷新'
  } catch (cause) {
    if (!controller.signal.aborted && selected.value === id) {
      error.value = failure(cause, '读取或校验对象失败。')
      if (verify) lastAttempt.value = `${formatDate(Date.now())} · ${error.value} · 下方为此前记录`
    }
  } finally { if (detailRequest === controller) checking.value = false }
}
let active

const roles = { library: '正式影视库', package: '待处理资源包', pt: 'PT 上传索引' }
const states = {
  queued: '排队中', running: '扫描中', complete: '覆盖已确认', partial: '部分覆盖',
  failed: '失败', cancelled: '已取消', unscanned: '未扫描', invalidated: '覆盖证据失效', changed: '目录发生变化',
}
const verdicts = { candidate: '综合证据不全', unknown: '未知', verified: '已验证', mismatch: '不匹配' }
const checks = { strm: 'STRM', pt_upload: 'PT 上传' }
const problems = {
  provider_coverage_unverified: '宿主列表缺少完整覆盖证据',
  page_total_mismatch: '可信总数和实际条目数不一致',
  provider_timeout: '存储请求超时',
  provider_unavailable: '存储暂不可用',
  snapshot_changed: '断点后的目录快照已变化',
  directory_identity_changed: '目录身份与配置不一致',
  existing_exact_client_unavailable: '等待宿主初始化，增强扫描可申请宿主初始化',
  host_u115_symbols_unavailable: '宿主文件管理模块尚未就绪',
  host_authorization_in_progress: '宿主正在交互式授权',
  host_authorization_or_refresh_busy: '宿主正在维护授权',
  host_cooldown: '宿主风控冷却',
  provider_account_changed: '授权账号已变化，旧索引继续隔离',
  native_duplicate_entry: '分页出现重复对象',
  native_budget_backoff: '增强请求暂缓',
  native_page_parameters: '原生分页返回参数不一致',
  native_page_length: '原生分页返回条目数不一致',
  native_terminal_unconfirmed: '终点回执未确认',
}
const url = tail => `plugin/${props.pluginId}/cloud/${tail}`
const yesNo = value => value == null ? '未知' : value ? '是' : '否'
const formatDate = value => value ? new Date(value).toLocaleString('zh-CN') : '尚未扫描'
const tmdb = row => row.facts.find(fact => fact.field === 'tmdb_id')
const ranges = [{ value: '', title: '全部范围' }, ...Object.entries(roles).map(([value, title]) => ({ value, title }))]
const rootOptions = computed(() => roots.value.map(item => ({
  value: String(item.id), title: [roles[item.role], item.adapter === 'native' ? '增强' : '公开', item.path, item.storage].join(' · '),
})))
const columns = definitions => definitions.map(([key, title]) => ({ key, title, sortable: false }))
const indexColumns = columns([
  ['name', '文件 / 目录'], ['provider_id', '文件 ID'], ['size', '大小'], ['sha1', 'SHA1'],
  ['facts', '媒体信息'], ['links', '关联校验'],
])
const scanColumns = columns([
  ['id', '任务'], ['target_path', '目录'], ['state', '状态'],
  ['observed', '已观察 / 待扫目录'], ['problem', '说明'],
])

const controlling = ref(false)
const refreshing = ref(false)
const nativeBusy = ref(false)
const diagnosticTime = ref(null)
const duplicateTime = ref(null)
const scanError = ref('')
const running = computed(() => scans.value.filter(item => !item.paused && item.state === 'running').length)
const queued = computed(() => scans.value.filter(item => !item.paused && item.state === 'queued').length)
let disposed = false
let scanVersion = 0
let timer
let poll
function updateScans(coverage) {
  if (!Array.isArray(coverage.roots) || !Array.isArray(coverage.scans)) throw new Error('invalid_scans')
  roots.value = coverage.roots
  scans.value = coverage.scans
  enabled.value = coverage.enabled
  nativeEnabled.value = !!coverage.native_enabled
  nativeRpm.value = coverage.native_rpm ?? 12
  nativeRequests.value = coverage.native_sha1 ?? null
  if (!coverage.roots.some(item => String(item.id) === root.value)) {
    root.value = coverage.roots.length ? String(coverage.roots[0].id) : ''
  }
  scanError.value = ''
  schedule()
}
function schedule() {
  clearTimeout(timer)
  if (!disposed && !document.hidden && running.value + queued.value) timer = setTimeout(() => refreshScans(true), 4000)
}
function visibility() {
  if (document.hidden) poll?.abort()
  schedule()
}
document.addEventListener('visibilitychange', visibility)
async function refreshScans(silent = false) {
  if (disposed) return
  if (silent && (document.hidden || controlling.value || submitting.value || loading.value)) return schedule()
  clearTimeout(timer)
  poll?.abort()
  const controller = new AbortController()
  poll = controller
  const version = ++scanVersion
  refreshing.value = !silent
  if (!silent) warning.value = error.value = notice.value = ''
  try {
    const result = await api.get(url('scans'), { signal: controller.signal, feedback: 'silent' })
    if (controller.signal.aborted || version !== scanVersion) return
    updateScans(result)
    if (!silent) notice.value = '扫描状态已刷新'
    return true
  } catch (cause) {
    if (!controller.signal.aborted && version === scanVersion) {
      scanError.value = failure(cause, '任务刷新失败，显示上次状态')
      if (!silent) error.value = scanError.value
    }
  } finally {
    if (poll === controller) {
      refreshing.value = false
      if (!controller.signal.aborted && scanError.value && !document.hidden && !disposed &&
          (running.value || queued.value)) timer = setTimeout(() => refreshScans(true), 15000)
    }
  }
}
async function refresh() {
  const version = ++scanVersion
  poll?.abort()
  active?.abort()
  const controller = new AbortController()
  active = controller
  loading.value = true
  warning.value = ''
  notice.value = ''
  error.value = ''
  try {
    const params = { page: page.value, page_size: pageSize }
    for (const [key, value] of Object.entries(filters.value)) if (value) params[key] = value
    const options = { signal: controller.signal, feedback: 'silent' }
    const [index, coverage] = await Promise.all([
      api.get(url('items'), { ...options, params }),
      api.get(url('scans'), options),
    ])
    if (active !== controller || controller.signal.aborted) return
    if (!Array.isArray(index.items) || !Number.isInteger(index.total)) throw new Error('invalid_index')
    items.value = index.items
    total.value = index.total
    if (version === scanVersion) updateScans(coverage)
    notice.value = `索引已刷新，共 ${index.total} 条来源记录`
    const lastPage = Math.max(1, Math.ceil(index.total / pageSize))
    if (page.value > lastPage) page.value = lastPage
  } catch (cause) {
    if (!controller.signal.aborted) error.value = failure(cause, '读取云端索引失败，保留上次结果')
  } finally {
    if (active === controller) {
      loading.value = false
      schedule()
    }
  }
}

function apply() {
  if (loading.value) return
  page.value = 1
  filters.value = { ...draft }
}
function selectVersion(item) {
  Object.assign(draft, defaults)
  draft.tmdb_id = tmdb(item).value
  apply()
}
async function submit(mode) {
  if (!enabled.value || !root.value || submitting.value) return
  const instance = props.pluginId
  submitting.value = true
  warning.value = ''
  notice.value = ''
  error.value = ''
  try {
    const request = await api.post(url('scans'), undefined, {
      params: { root_id: root.value, mode, ...(mode === 'rescan' && target.value ? { target_id: target.value } : {}) },
      feedback: 'silent',
    })
    if (disposed || instance !== props.pluginId) return
    if (!Number.isInteger(request.scan_id)) throw new Error('invalid_scan_id')
    if (await refreshScans()) notice.value = `扫描任务 #${request.scan_id} 已提交`
    else if (scanError.value) error.value = `任务 #${request.scan_id} 已提交，${scanError.value}`
  } catch (cause) {
    if (instance === props.pluginId) error.value = failure(cause, '扫描提交失败')
  } finally {
    submitting.value = false
  }
}
async function loadNative(nextPage = 1) {
  if (nativeBusy.value) return
  nativeBusy.value = true
  warning.value = error.value = notice.value = ''
  const instance = props.pluginId
  try {
    const [diagnostic, groups] = await Promise.allSettled([
      api.get(url('native/diagnostics'), { params: { reason: diagnosticSearch.value }, feedback: 'silent' }),
      api.get(url('native/duplicates'), { params: { page: nextPage }, feedback: 'silent' }),
    ])
    if (disposed || instance !== props.pluginId) return
    const problems = []
    if (diagnostic.status === 'fulfilled' && Array.isArray(diagnostic.value.items)) {
      diagnostics.value = diagnostic.value.items
      adapters.value = diagnostic.value.adapters || []
      diagnosticTime.value = Date.now()
    } else problems.push(failure(diagnostic.reason, '诊断失败，保留上次结果'))
    if (groups.status === 'fulfilled' && Array.isArray(groups.value.items)) {
      duplicateGroups.value = groups.value.items
      moreDuplicates.value = groups.value.has_more
      duplicatePage.value = nextPage
      duplicateTime.value = Date.now()
    } else problems.push(failure(groups.reason, '候选刷新失败，保留上次结果'))
    error.value = problems.join('；')
    const count = duplicateGroups.value.reduce((sum, group) => sum + group.files, 0)
    if (!error.value) notice.value = `诊断及精确重复候选已刷新，本页 ${duplicateGroups.value.length} 组、${count} 个候选文件`
  } finally { nativeBusy.value = false }
}
async function control(item) {
  if (controlling.value) return
  controlling.value = true
  warning.value = error.value = notice.value = ''
  const paused = !item.paused
  try {
    const result = await api.post(url(`scans/${item.id}/control`), undefined, {params: {paused}, feedback: 'silent'})
    if (result.paused !== paused) throw new Error('invalid_control')
    if (await refreshScans()) notice.value = `任务 #${item.id} 已${paused ? '暂停' : '续扫'}`
  } catch (cause) { error.value = failure(cause, '任务状态变更失败，请刷新') }
  finally { controlling.value = false }
}
async function detailNative() {
  const id = selected.value
  if (!id || checking.value) return
  checking.value = true
  try {
    const result = await api.post(url(`native/items/${id}/detail`), undefined, {feedback: 'silent'})
    const summary = problems[result.reason] || ({matched:'列表与详情摘要一致', detail_only:'已取得详情摘要',
      mismatch:'列表与详情摘要冲突', unknown:'详情摘要未知'}[result.outcome])
    if (selected.value !== id) return
    checking.value = false
    await showDetails(id)
    if (!error.value && selected.value === id) {
      if (['matched', 'detail_only'].includes(result.outcome)) notice.value = summary
      else warning.value = summary || '详情暂时无法确认'
    }
  } catch (cause) { error.value = failure(cause, '当前无法校验增强文件详情。') }
  finally { checking.value = false }
}
watch([() => props.pluginId, page, filters], refresh, { immediate: true })
watch(root, () => { target.value = '' })
onBeforeUnmount(() => {
  disposed = true
  clearTimeout(timer); poll?.abort(); active?.abort(); detailRequest?.abort()
  document.removeEventListener('visibilitychange', visibility) })
</script>

<template>
  <section :class="['cloud-index', { 'pt115-workspace': !embedded }]" :aria-busy="loading">
    <Feedback :warning="warning" :error="error" :notice="notice" :pending="!!(loading || submitting || checking || controlling || refreshing || nativeBusy)" />
    <header v-if="!embedded" class="workspace-header"><h1>115 云端资源索引</h1></header>
    <section v-if="report" data-testid="sealed-report" class="sealed-report">
      <h2>封存副本 · 媒体识别与模拟整理</h2>
      <p>仅查看本次完成的结果 · 不重新查询 · 确认率不代表准确率</p>
      <div class="sealed-grid">
        <article>
          <h3>身份识别</h3>
          <strong>{{ report.confirmed }} / {{ report.total }} 自动确认</strong>
          <p>有候选 {{ report.candidates }} · 身份待核 {{ report.identity_review }}</p>
          <p>电影视频 {{ report.movies }} · 逐集核验 {{ report.episodes }}</p>
        </article>
        <article>
          <h3>整理审核保护</h3>
          <strong>{{ report.protected }} 项受保护</strong>
          <p>多版本涉及 {{ report.variants }} 项</p>
          <p>包内精确重复涉及 {{ report.exact }} 项</p>
        </article>
        <article>
          <h3>模拟入库</h3>
          <strong>模拟纳入 {{ report.included }} 项</strong>
          <p v-if="report.library?.complete">双库快照已比对 · 共 {{ report.library.files }} 个文件</p>
          <p v-else>正式库覆盖未知</p>
          <p>未移动或删除文件</p>
        </article>
      </div>
      <div data-testid="decision-summary">
        <p>MP 匹配 {{ report.mp_matched }} · 作品缓存 {{ report.mp_cache_hits }}（跨页 {{ report.mp_page_hits }}）
          · 已完成分类 {{ report.classified }} · 模拟目标路径 {{ report.targets }}</p>
        <p v-if="report.library?.complete">模拟主要动作（每个视频一项） · 模拟建议新增 {{ report.items.filter(r => r.action === 'add').length }}
          · 精确重复跳过 {{ report.items.filter(r => r.action === 'skip' && r.exact_keys?.length).length }}
          · 主要待审 {{ report.items.filter(r => r.action === 'review').length }}
          · 其他动作 {{ report.items.filter(r => !['add','review'].includes(r.action) && !(r.action === 'skip' && r.exact_keys?.length)).length }}</p>
        <p>可重叠标签 · 人工审核 {{ report.manual_review }} · 版本待审核 {{ report.version_review }}
          · 跨库证据不足 {{ report.uncovered }} · 实际执行资格 {{ report.eligible }}</p>
        <p v-if="report.library?.complete">人工审核中，跳过仍需复核 {{ report.items.filter(r => r.action === 'skip' && r.manual_review).length }} 项。模拟不执行网盘操作。</p>
      </div>
      <section data-testid="preflight-plan" class="pa-4 my-3 rounded border">
        <h3>执行前只读预检</h3>
        <p>仅展示预检计划，不允许执行网盘操作 · 写入次数 {{ report.preflight_write_count ?? 0 }}</p>
        <div v-if="report.preflight && Object.keys(report.preflight).length">
          <p>对象 {{ Object.keys(report.preflight).length }} 项 · 全部等待实时对象、父链和目标范围核验</p>
          <ul><li v-for="(item, id) in report.preflight" :key="id">{{ id }} · {{ item.action }} · {{ item.allowed ? '允许执行' : '禁止执行' }} · {{ item.reason }}</li></ul>
        </div><p v-else>预检数据不可用</p>
      </section>
      <section data-testid="version-summary" class="pa-4 my-3 rounded border">
        <h3>版本建议（独立于模拟动作）</h3>
        <template v-if="versionSummary">
          <div class="d-flex flex-wrap ga-4 my-2">
            <span v-for="(label, key) in versionLabels" :key="key">
              {{ label }} <b :data-testid="'version-count-' + key">{{ versionSummary.counts[key] }}</b>
            </span>
          </div>
          <p>人工审核标签（可重叠） <b data-testid="manual-count">{{ report.manual_review ?? '未知' }}</b>
            · 质量未知或待核验 <b data-testid="quality-unverified">{{ versionSummary.unverified }}</b></p>
        </template>
        <p v-else>版本建议数据不完整，统计未知</p>
        <p>实际执行资格 <b data-testid="eligible">{{ report.eligible ?? '未知' }}</b>
          · {{ report.dry_run === true ? '只读模拟，无网盘写入' : '模拟写入状态未知' }}</p>
      </section>
      <div class="d-flex flex-wrap ga-2 my-3">
        <v-btn v-for="(label, key) in views" :key="key" :data-testid="'view-' + key"
          :variant="view === key ? 'flat' : 'outlined'" @click="selectView(key)">{{ label }}</v-btn>
      </div>
      <div class="sealed-grid">
        <div style="max-height:360px;overflow:auto" data-testid="works">
          <button v-for="row in visibleWorks" :key="row.object_id ?? row.original" :data-object="row.object_id" type="button" class="work-row"
            :aria-pressed="focusRow === row" @click="focusRow = row">
            {{ row.standard_title || '身份待核' }} {{ row.year }}
            <span v-if="row.episode">第 {{ row.season }} 季 第 {{ row.episode }} 集</span>
            · {{ row.decision || (row.included ? '已计入' : row.suggestion) }}
          </button>
          <p v-if="!visibleWorks.length">此筛选暂无作品</p>
        </div>
        <div v-if="focusRow" data-testid="mapping" style="grid-column:span 2;overflow-wrap:anywhere">
          <h3>标准作品 {{ focusRow.standard_title || '待确认' }} {{ focusRow.year }}</h3>
          <p>MP 识别 {{ focusRow.mp_status }} {{ focusRow.mp_type }} {{ focusRow.mp_tmdb_id }} {{ focusRow.mp_year }}
            → 最终 {{ focusRow.media_type }} {{ focusRow.tmdb_id || '待核' }} {{ focusRow.difference }}</p>
          <p>原位置 {{ focusRow.original }}（已脱敏）</p>
          <p>分类依据 {{ focusRow.category_source }} {{ focusRow.basis.join(' · ') }}</p>
          <p>命名来源 {{ focusRow.naming_source || '未生成' }} {{ focusRow.naming_error }}</p>
          <div v-if="focusRow.target" data-testid="tree">
            <strong>模拟目录树</strong>
            <div v-for="(part,i) in focusRow.target.split('/').slice(1)" :key="i" :style="{paddingLeft:i+'em'}">└ {{ part }}</div>
          </div>
          <p v-else data-testid="no-target">未生成目标</p>
          <p>重复 {{ focusRow.duplicates.join('、') || '包内暂无命中' }} · {{ focusRow.version_review ? '版本待审' : '无版本待审' }}
            · {{ focusRow.protected ? '受保护' : '无特殊保护' }} {{ focusRow.quality_conflict ? '质量冲突' : '' }}</p>
          <p v-if="focusRow.action">模拟主要动作 <span data-testid="simulation-action">{{ focusRow.action }}</span> · {{ focusRow.decision }} · {{ focusRow.reason }} · {{ focusRow.manual_review ? '需人工审核' : '无需人工审核' }}</p>
          <p>{{ focusRow.cross_library }} · 禁止实际执行</p>
          <strong>{{ focusRow.included ? '已模拟计入' : '未计入原因' }}</strong>
          <p>{{ focusRow.excluded.join(' · ') }} {{ focusRow.reasons.join(' · ') }}</p>
          <section v-if="advice" data-testid="version-advice">
            <h4>只读版本建议 · <span data-testid="version-action">{{ advice.action }}</span> · {{ advice.relation }} · {{ advice.grade }}</h4>
            <p>依据 {{ advice.reason }}</p>
            <p>风险 {{ advice.risk }}</p>
            <p>人工复核 {{ advice.review_reason }}</p>
            <p>关联编号 {{ advice.peers.join('、') || '无' }}</p>
            <table>
              <thead><tr><th>维度</th><th>证据</th><th>来源</th></tr></thead>
              <tbody>
                <tr v-for="(item, key) in advice.evidence" :key="key" :data-dimension="key">
                  <th>{{ dimensions[key] || key }}</th>
                  <td>{{ evidenceText(item.value) }}</td>
                  <td><span data-testid="version-source">{{ item.source }}</span>
                    <div v-if="item.source === '冲突'">
                      <div v-for="(values, origin) in item.details" :key="origin">{{ origin }} {{ evidenceText(values) }}</div>
                    </div>
                  </td>
                </tr>
              </tbody>
            </table>
          </section>
        </div>
        <p v-else>选择作品查看识别差异、模拟目录和审核依据。</p>
      </div>
    </section>
    <v-alert v-if="error" type="error" variant="tonal" role="alert">{{ error }}</v-alert>
    <v-alert v-if="!enabled && !loading && !error" type="info" variant="tonal">
      扫描未启用。启用插件设置中的云端索引后可提交扫描。
    </v-alert>
    <v-card variant="outlined">
      <v-card-title>扫描与覆盖</v-card-title>
      <v-card-text>{{ running }} 扫描中 · {{ queued }} 排队 · 增强预算 {{ nativeRpm }} 次/分钟
        <v-alert v-if="scanError" type="warning">{{ scanError }}</v-alert>
      </v-card-text>
      <v-card-text>
        <div class="scan-fields">
          <v-select v-model="root" label="扫描根目录" :items="rootOptions" :disabled="!roots.length" hide-details>
            <template #selection="{ item }"><span class="root-path">{{ item.title }}</span></template>
            <template #item="{ props: option, item }">
              <v-list-item v-bind="option" :title="undefined"><span class="root-path">{{ item.title }}</span></v-list-item>
            </template>
          </v-select>
          <v-text-field v-model.trim="target" label="重扫目录 ID" maxlength="128" :disabled="!enabled"
                        placeholder="留空重扫根目录" hide-details />
        </div>
        <div class="scan-actions">
          <v-btn variant="tonal" :disabled="!enabled || !root || submitting" @click="submit('incremental')">增量扫描</v-btn>
          <v-btn variant="tonal" :disabled="!enabled || !root || submitting" @click="submit('rescan')">重新扫描</v-btn>
          <v-btn variant="text" :loading="refreshing" @click="refreshScans()">刷新状态</v-btn>
        </div>
      </v-card-text>
      <v-list v-if="roots.length" density="compact">
        <v-list-item v-for="item in roots" :key="item.id">
          <strong>{{ item.path }}</strong> <small v-if="item.adapter === 'native'">本地根编号 {{ item.id }}</small>
          <small>{{ roles[item.role] }} · {{ item.adapter === 'native' ? '增强 · C' + item.coverage_level : '公开' }} · {{ item.account_identity === 'confirmed' ? '账号已确认' : '账号待确认' }} · {{ formatDate(item.updated_at) }}</small>
          <small v-if="item.adapter === 'public' && item.coverage === 'partial'">{{ problems[item.problem] || problems.provider_coverage_unverified }}</small>
          <template #append><v-chip size="small" variant="tonal">{{ item.paused && ['queued','running'].includes(item.coverage) ? '已暂停' : states[item.coverage] || '未扫描' }}</v-chip></template>
        </v-list-item>
      </v-list>
      <template v-if="scans.length">
        <v-card-subtitle>最近扫描</v-card-subtitle>
        <v-data-table :headers="scanColumns" :items="scans" :items-per-page="-1" hide-default-footer>
          <template #item.id="{ item }">#{{ item.id }} · {{ roots.find(r => r.id === item.root_id)?.adapter === 'native' ? '增强' : '公开' }}</template>
          <template #item.state="{ item }">
            <v-chip size="small" variant="tonal">{{ item.paused ? '已暂停' : states[item.state] || item.state }}</v-chip>
            <v-btn v-if="['queued','running'].includes(item.state)" size="small" variant="text"
                   :disabled="controlling" @click="control(item)">{{ item.paused ? '续扫' : '暂停' }}</v-btn>
          </template>
          <template #item.observed="{ item }">{{ item.observed ?? '未知' }} / {{ item.pending ?? '未知' }}
            <small v-if="item.reader_batches != null">{{ item.directories }} 个目录 · {{ item.files ?? '未知' }} 个文件 · <ByteValue :value="item.known_bytes" /></small>
            <small v-if="item.reader_batches != null">{{ item.reader_batches }} 次领取 <template v-if="roots.find(r => r.id === item.root_id)?.adapter === 'native'">· {{ item.committed_pages ?? '未知' }} 页已提交 · {{ item.native_requests ?? '未知' }} 次已计原生调用</template> · {{ item.failure_count }} 次异常</small></template>
          <template #item.problem="{ item }">{{ problems[item.problem] || item.problem || '—' }}</template>
        </v-data-table>
      </template>
    </v-card>
    <v-card variant="outlined">
      <v-card-title>查询索引</v-card-title>
      <v-card-text>
        <v-form class="cloud-controls" @submit.prevent="apply">
          <v-select v-model="draft.role" label="索引范围" :items="ranges" hide-details />
          <v-text-field v-model.trim="draft.name" label="文件名" maxlength="256" hide-details />
          <v-text-field v-model.trim="draft.file_id" label="文件或目录 ID" maxlength="128" hide-details />
          <v-text-field v-model.trim="draft.tmdb_id" label="TMDB ID" maxlength="16" inputmode="numeric" hide-details />
          <v-btn type="submit" color="primary" :loading="loading">查询索引</v-btn>
        </v-form>
      </v-card-text>
      <v-card-text>共 {{ total }} 条来源记录，本页按同存储、ID、路径与大小对照展示。跨页分别保留，重复候选以增强索引为准。</v-card-text>
      <v-data-table-server v-if="items.length" class="index-table" :headers="indexColumns" :items="displayed"
                           :items-length="total" :items-per-page="pageSize" :page="page" hide-default-footer>
        <template #item.name="{ item }">
          <v-btn variant="text" size="small" class="file-link" @click="showDetails(item.id)">{{ item.name }}</v-btn><small>{{ item.storage }} · {{ item.path }}</small>
          <small>{{ item.adapter === 'native' ? '增强' : '公开' }} · {{ item.account_identity === 'confirmed' ? '账号已确认' : '账号待确认' }}</small>
          <v-btn v-if="item.parallel_observation" variant="text" size="small" class="file-link"
            @click="showDetails(item.parallel_observation.id)">对照{{ item.adapter === 'native' ? '公开' : '增强' }}记录 · 跨来源归属待核实</v-btn>
          <small v-if="item.path_conflict" class="text-warning">同路径有多个对象，待复核</small>
          <small v-if="item.original_path && item.original_path !== item.path">初见路径 {{ item.original_path }}</small>
          <small v-if="item.last_seen">最后观察 {{ formatDate(item.last_seen) }}</small>
        </template>
        <template #item.provider_id="{ item }"><code>{{ item.provider_id }}</code></template>
        <template #item.size="{ item }"><ByteValue :value="item.size" /></template>
        <template #item.sha1="{ item }">
          <template v-if="item.kind === 'file'">
            <code v-if="item.parallel_observation?.native_sha1">增强 {{ item.parallel_observation.native_sha1 }}</code>
            <code v-else-if="item.sha1">{{ item.sha1 }}</code>
            {{ item.known_duplicates == null ? '摘要或大小未知' : '同摘要同大小条目 ' + item.known_duplicates }}
          </template>
          <span v-else>目录</span>
        </template>
        <template #item.facts="{ item }">
          <template v-if="tmdb(item)">
            <small>TMDB {{ tmdb(item).value }}{{ tmdb(item).source.includes('candidate') ? '（候选）' : '' }}</small>
            <v-btn size="small" variant="text" @click="selectVersion(item)">同 TMDB 版本</v-btn>
          </template>
          <small v-for="fact in item.facts.filter(fact => fact.field !== 'tmdb_id')" :key="fact.field">
            {{ fact.field }} {{ fact.value }}
          </small>
          <small v-if="item.kind === 'file' && !item.facts.some(fact => fact.field !== 'tmdb_id')">质量未采集</small>
        </template>
        <template #item.links="{ item }">
          <small v-for="link in item.links" :key="link.kind + link.status">
            {{ checks[link.kind] }} {{ verdicts[link.status] }} × {{ link.count }}
          </small>
          <span v-if="!item.links.length">待关联</span>
        </template>
      </v-data-table-server>
      <v-empty-state v-else-if="!loading && !error" icon="mdi-database-search-outline" compact title="当前筛选没有已索引对象" />
      <v-pagination v-if="total > pageSize" v-model="page" :length="Math.ceil(total / pageSize)"
                    :total-visible="5" density="comfortable" aria-label="云端索引分页" />
    </v-card>
    <v-card v-if="selected !== null" variant="outlined" aria-label="云端文件详情">
      <v-card-title>文件详情 <span v-if="details">· {{ details.adapter === 'native' ? '增强索引' : '公开索引' }}</span></v-card-title>
      <v-progress-linear v-if="checking" indeterminate />
      <v-card-text v-if="details" class="detail-body">
        <strong>{{ details.path }}</strong>
        <div>{{ details.storage }} · ID {{ details.provider_id }} · 上级 ID {{ details.parent_provider_id || '未知' }}</div>
        <div><ByteValue :value="details.size" /> · 当前索引账号 {{ details.account_identity === 'unknown' ? '未知' : details.account_identity === 'confirmed' ? '已确认' : '待确认' }}</div>
        <small>首次观察 {{ formatDate(details.first_seen) }} · 最后观察 {{ formatDate(details.last_seen) }}</small>
        <small>SHA1 {{ details.sha1 || '未知' }}{{ details.sha1_source ? ' · ' + details.sha1_source + ' · ' + formatDate(details.sha1_checked_at) : '' }}</small>
        <small>PickCode {{ details.has_pickcode ? '已记录（隐藏）' : '未知' }}</small>
        <div class="scan-actions" v-if="details.kind === 'file'">
          <v-btn v-if="details.adapter === 'native'" variant="tonal" :loading="checking" @click="detailNative">校验原生文件详情</v-btn>
          <v-chip v-if="details.detail_check" size="small">{{ ({matched:'已匹配', mismatch:'不一致', detail_only:'仅详情', unknown:'未知'})[details.detail_check] || '待核对' }}</v-chip>
          <v-btn variant="tonal" :disabled="checking" @click="showDetails(selected, true)">本地校验</v-btn>
        </div>
        <v-alert variant="tonal" type="info">远程字节校验已停用，助手跳转可能操作网盘副本。历史字节通过仅代表当时的范围请求成功。助手与索引账号一致性未知。</v-alert>
        <v-alert v-if="lastAttempt" variant="tonal">最近尝试 {{ lastAttempt }}</v-alert>
        <v-list v-if="details.checks?.length" density="compact">
          <v-list-item v-for="check in details.checks" :key="check.kind + check.reference + check.check_kind">
            <small v-if="check.kind === 'strm' && check.check_kind === 'locator'">STRM 综合状态 · {{ verdicts[check.status] || '未知' }}</small>
            <strong>{{ checkNames[check.check_kind] || check.check_kind }} · {{ outcomes[check.outcome] }}</strong>
            <small>{{ check.reason }} · {{ formatDate(check.checked_at) }}</small>
            <small v-if="check.kind === 'strm'">{{ check.reference }}</small>
          </v-list-item>
        </v-list>
        <v-expansion-panels>
          <v-expansion-panel title="路径和内容修订">
            <v-expansion-panel-text>
              <small v-for="entry in details.paths" :key="entry.since + entry.path">{{ entry.path }} · {{ formatDate(entry.since) }}</small>
              <small v-for="entry in details.revisions" :key="entry.id">修订 {{ entry.id }} · <ByteValue :value="entry.size" /> · {{ formatDate(entry.observed_at) }}</small>
            </v-expansion-panel-text>
          </v-expansion-panel>
        </v-expansion-panels>
      </v-card-text>
      <v-card-actions><v-btn @click="selected = null">关闭详情</v-btn></v-card-actions>
    </v-card>
    <v-card v-if="nativeEnabled" variant="outlined">
      <v-card-title>115 增强索引</v-card-title>
      <v-card-text>
        <div>{{ nativeRpm }} 次/分钟 · C2 为分页遍历证据 · C3 为两次遍历一致</div>
        <div v-if="nativeRequests">可信 SHA1 {{ nativeRequests.known }} / {{ nativeRequests.files }} 个增强文件</div>
        <v-text-field v-model.trim="diagnosticSearch" label="搜索诊断原因" clearable @keyup.enter="loadNative()" />
        <v-btn variant="text" :loading="nativeBusy" @click="loadNative()">读取诊断与精确重复候选</v-btn>
        <small>诊断 {{ formatDate(diagnosticTime) }} · 候选 {{ formatDate(duplicateTime) }}</small>
        <v-chip v-for="(adapter, position) in adapters" :key="position" size="small" variant="tonal">
          {{ adapter.state === 'ready' ? '宿主可用' : problems[adapter.reason] || adapter.reason }}
        </v-chip>
        <small v-for="(adapter, i) in adapters" :key="i">实例 {{ i+1 }} · 精确配置 {{ yesNo(adapter.checks?.exact_configured) }} · 客户端存在 {{ yesNo(adapter.checks?.instance_present) }} · 绑定 {{ yesNo(adapter.checks?.binding_matches) }} {{ adapter.reason || '' }}</small>
        <v-list v-if="diagnostics.length" density="compact">
          <v-list-item v-for="entry in diagnostics" :key="entry.id"
            :title="problems[entry.reason] || entry.reason" :subtitle="formatDate(entry.checked_at)" />
        </v-list>
        <v-list v-if="duplicateGroups.length" density="compact">
          <v-list-item v-for="group in duplicateGroups" :key="group.example_id">
            <strong>{{ group.files }} 个相同内容候选 · <ByteValue :value="group.size" /></strong>
            <small>{{ group.sha1 }}</small>
            <v-btn v-for="member in group.members" :key="member.id" variant="text" size="small"
                   class="text-truncate" @click="showDetails(member.id)">{{ member.path }}</v-btn>
          </v-list-item>
        </v-list>
        <v-btn v-if="duplicatePage > 1" variant="text" @click="loadNative(duplicatePage - 1)">上一页</v-btn>
        <v-btn v-if="moreDuplicates" variant="text" @click="loadNative(duplicatePage + 1)">下一页</v-btn>
      </v-card-text>
    </v-card>
  </section>
</template>

<style scoped>
.cloud-index { display: grid; gap: 1rem; min-width: 0; }
.cloud-index :deep(.v-list-item__content) { min-width: 0; overflow-wrap: anywhere; }
.cloud-index :deep(.v-list-item__content .v-btn) { max-width: 100%; }
.scan-fields { display:grid; gap:.7rem; grid-template-columns:minmax(0,2fr) minmax(10rem,1fr); }
@media (max-width:640px) { .scan-fields { grid-template-columns:minmax(0,1fr); } }
.root-path { white-space:normal; overflow-wrap:anywhere; font-family:inherit; }
.scan-fields :deep(.v-select__selection) { max-width:100%; min-width:0; }
.cloud-controls { display: grid; grid-template-columns: repeat(auto-fit,minmax(9rem,1fr)); gap: .65rem; align-items: center; }
.scan-actions { display: flex; flex-wrap: wrap; gap: .5rem; margin-top: .75rem; }
.index-table :deep(.v-table__wrapper table) { min-width: 40rem; }
.index-table :deep(td) { padding-block: .4rem; overflow-wrap: anywhere; }
code { display:block; white-space:nowrap; user-select:all; overflow-x:auto; max-width:min(24rem,65vw); }
small { display: block; opacity: .8; }
.file-link { max-width:100%; height:auto; }
.file-link :deep(.v-btn__content),.detail-body { white-space:normal; overflow-wrap:anywhere; }
</style>

<style scoped>
.work-row { display:block; width:100%; text-align:left; padding:10px; border-bottom:1px solid #8884; }
.work-row[aria-pressed=true] { background:rgba(var(--v-theme-primary),.14); }
[data-testid="version-advice"] table { width: 100%; text-align: left; overflow-wrap: anywhere; }
[data-testid="version-advice"] th { text-align: left; padding-right: 10px; }
.sealed-report { padding: 24px; background: rgb(var(--v-theme-surface)); border-radius: 12px; }
.sealed-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 16px; }
.sealed-grid article { padding: 18px; border-radius: 10px; background: rgba(var(--v-theme-primary), .07); }
.sealed-grid strong { font-size: 1.4rem; display: block; margin: 12px 0; color: rgb(var(--v-theme-primary)); }
</style>
