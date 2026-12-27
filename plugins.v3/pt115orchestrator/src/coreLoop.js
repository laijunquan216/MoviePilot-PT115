export const DECISION_FILTERS = [
  { value: '', label: '全部状态' },
  { value: 'PENDING', label: '待处理（待新增+待洗版）' },
  { value: 'ADD', label: '待新增入库' },
  { value: 'UPGRADE', label: '待洗版替换' },
  { value: 'EXECUTED', label: '已执行' },
  { value: 'KEEP_ALL', label: '留在原大包' },
  { value: 'KEEP_MISSING_NO_RULE', label: '库内缺失·未命中规则' },
  { value: 'KEEP_INTRA_DUP', label: '大包内重复·已有更优' },
  { value: 'KEEP_NOT_BETTER', label: '不优于现库' },
  { value: 'KEEP_UNRECOGNIZED', label: '未识别 / 规则排除' },
]

export const PRIMARY_VIEW_FILTERS = [
  { value: '', label: '全部', icon: 'mdi-view-grid-outline' },
  { value: 'PENDING', label: '待处理', icon: 'mdi-playlist-check' },
  { value: 'ADD', label: '待新增入库', icon: 'mdi-plus-circle-outline' },
  { value: 'UPGRADE', label: '待洗版替换', icon: 'mdi-arrow-up-bold-circle-outline' },
  { value: 'EXECUTED', label: '已执行完成', icon: 'mdi-check-circle-outline' },
  { value: 'KEEP_ALL', label: '留在原大包', icon: 'mdi-package-variant' },
]

export const KEEP_SUB_FILTERS = [
  { value: 'KEEP_MISSING_NO_RULE', label: '库内缺失·未命中规则' },
  { value: 'KEEP_INTRA_DUP', label: '大包内重复·已有更优' },
  { value: 'KEEP_NOT_BETTER', label: '不优于现库' },
  { value: 'KEEP_UNRECOGNIZED', label: '未识别 / 规则排除' },
]

export function isKeepSubFilterVisible(decision = '') {
  const val = String(decision || '')
  return val === 'KEEP_ALL' || val.startsWith('KEEP_')
}

export function formatRulePriorityLabel(label) {
  const raw = String(label || '').trim()
  if (!raw) return '未命中'
  if (/^P\d+$/i.test(raw)) return `规则${raw.toUpperCase()}`
  return raw
}

export function resolveViewLabel(decision = '') {
  const val = String(decision || '')
  if (!val) return '全部'
  if (val === 'PENDING') return '待处理（待新增 + 待洗版）'
  if (val === 'ADD') return '待新增入库'
  if (val === 'UPGRADE') return '待洗版替换'
  if (val === 'EXECUTED') return '已执行完成'
  if (val === 'KEEP_ALL') return '留在原大包（全部子类）'
  const sub = KEEP_SUB_FILTERS.find(item => item.value === val)
  if (sub) return `留在原大包 · ${sub.label}`
  return val
}

export const CORE_TABS = [
  { id: 'library', label: '1. 资源库清单' },
  { id: 'screening', label: '2. 大包扫描与筛选' },
  { id: 'executions', label: '3. 执行记录与回滚' },
  { id: 'config', label: '4. 通用配置' },
]

export function formatBytes(bytes) {
  const n = Number(bytes || 0)
  if (!Number.isFinite(n) || n <= 0) return '—'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let idx = 0
  let val = n
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024
    idx += 1
  }
  return `${val >= 100 || idx === 0 ? val.toFixed(0) : val.toFixed(2)} ${units[idx]}`
}

export function formatUpgradeDelta(item) {
  const cmp = item?.upgrade_compare
  if (!cmp) return item?.priority?.label ? formatRulePriorityLabel(item.priority.label) : '—'
  return `${formatRulePriorityLabel(cmp.old_label)} → ${formatRulePriorityLabel(cmp.new_label)}`
}

const KEEP_CODE_ALIASES = {
  missing_unmatched: 'missing_unmatched',
  MISSING_NO_RULE: 'missing_unmatched',
  duplicate_in_package: 'duplicate_in_package',
  INTRA_PACKAGE_DUP: 'duplicate_in_package',
  unrecognized_or_excluded: 'unrecognized_or_excluded',
  UNRECOGNIZED_OR_ISO: 'unrecognized_or_excluded',
  not_better_than_library: 'not_better_than_library',
  NOT_BETTER_THAN_LIB: 'not_better_than_library',
}

export function resolveKeepReasonCode(row) {
  if (!row || row.decision !== 'KEEP_IN_PACKAGE') return ''
  const raw = String(row.keep_reason_code || '').trim()
  if (raw && KEEP_CODE_ALIASES[raw]) return KEEP_CODE_ALIASES[raw]

  const reason = String(row.reason || '')
  const name = String(row.name || '')
  if (row.replaced_by || reason.includes('大包内同作品') || (reason.includes('已被') && reason.includes('替代'))) {
    return 'duplicate_in_package'
  }
  if (
    reason.includes('蓝光原盘')
    || reason.toLowerCase().includes('.iso')
    || name.toLowerCase().endsWith('.iso')
    || reason.includes('杜比视界')
    || reason.includes('!DOLBY')
    || reason.includes('!BLU')
    || reason.includes('触发规则组')
    || reason.includes('规则排除')
    || reason.includes('影视身份未确认')
    || reason.includes('未识别')
    || (!row.work_key && !reason.includes('完全重复') && !reason.includes('SHA1'))
  ) {
    return 'unrecognized_or_excluded'
  }
  if (reason.includes('未命中优先级规则组') || reason.includes('未命中规则')) {
    return row.existing ? 'not_better_than_library' : 'missing_unmatched'
  }
  return 'not_better_than_library'
}

/**
 * 归一化「留在原大包」折叠分组原因，将 .iso 蓝光原盘与 !BLU 蓝光原盘结构排除合并为同一组（兼容存量扫描结果）。
 */
export function normalizeKeepGroupReason(item) {
  const raw = String(item?.reason || '').trim()
  if (!raw) return ''
  const lower = raw.toLowerCase()
  const nameLower = String(item?.name || '').toLowerCase()
  if (
    raw.includes('蓝光原盘')
    || raw.includes('!BLU')
    || lower.includes('.iso')
    || nameLower.endsWith('.iso')
  ) {
    return '蓝光原盘已排除（.iso / !BLU 规则排除），留在原大包'
  }
  return raw
}

export function filterScreenedItems(items, decision = '') {
  const list = Array.isArray(items) ? items : []
  if (!decision) return list
  if (decision === 'PENDING') {
    return list.filter(row => !row.executed && (row.decision === 'ADD' || row.decision === 'UPGRADE'))
  }
  if (decision === 'EXECUTED') return list.filter(row => Boolean(row.executed))
  if (decision === 'ADD' || decision === 'UPGRADE') {
    return list.filter(row => row.decision === decision && !row.executed)
  }
  if (decision === 'KEEP_ALL') {
    return list.filter(row => !row.executed && row.decision === 'KEEP_IN_PACKAGE')
  }
  if (decision === 'KEEP_MISSING_NO_RULE') {
    return list.filter(row => !row.executed && row.decision === 'KEEP_IN_PACKAGE' && resolveKeepReasonCode(row) === 'missing_unmatched')
  }
  if (decision === 'KEEP_INTRA_DUP') {
    return list.filter(row => !row.executed && row.decision === 'KEEP_IN_PACKAGE' && resolveKeepReasonCode(row) === 'duplicate_in_package')
  }
  if (decision === 'KEEP_UNRECOGNIZED') {
    return list.filter(row => !row.executed && row.decision === 'KEEP_IN_PACKAGE' && resolveKeepReasonCode(row) === 'unrecognized_or_excluded')
  }
  if (decision === 'KEEP_NOT_BETTER') {
    return list.filter(row => !row.executed && row.decision === 'KEEP_IN_PACKAGE' && resolveKeepReasonCode(row) === 'not_better_than_library')
  }
  return list.filter(row => row.decision === decision && !row.executed)
}

export function groupScreenedItems(items, { grouped = true } = {}) {
  const list = Array.isArray(items) ? items : []
  if (!grouped) {
    return list.map(row => ({ ...row, is_series_group: false }))
  }
  const bucketKeyOf = row => {
    if (row?.executed) return 'EXECUTED'
    if (row?.decision === 'ADD' || row?.decision === 'UPGRADE') return row.decision
    return `KEEP:${resolveKeepReasonCode(row)}`
  }

  const tvBuckets = new Map()
  const order = []
  for (const row of list) {
    if (row?.media_type === 'tv' && row?.tmdb_id) {
      const gkey = `tv:${row.tmdb_id}:${bucketKeyOf(row)}`
      if (!tvBuckets.has(gkey)) {
        tvBuckets.set(gkey, [])
        order.push({ kind: 'tv', gkey })
      }
      tvBuckets.get(gkey).push(row)
    } else {
      order.push({ kind: 'single', row })
    }
  }

  const out = []
  for (const entry of order) {
    if (entry.kind === 'single') {
      out.push({ ...entry.row, is_series_group: false })
      continue
    }
    const eps = tvBuckets.get(entry.gkey) || []
    if (eps.length < 2) {
      out.push({ ...eps[0], is_series_group: false })
      continue
    }
    const sorted = [...eps].sort(
      (a, b) => (Number(a.season || 0) - Number(b.season || 0))
        || (Number(a.episode || 0) - Number(b.episode || 0))
        || String(a.name || '').localeCompare(String(b.name || '')),
    )
    const head = sorted[0]
    const totalSize = sorted.reduce((acc, e) => acc + Number(e.size || 0), 0)
    const bestPrioEp = sorted
      .filter(e => Number(e.priority?.pri_order || 0) > 0)
      .sort((a, b) => Number(b.priority?.pri_order || 0) - Number(a.priority?.pri_order || 0))[0]
    const bestResEp = sorted
      .filter(e => Number(e.resolution || 0) > 0)
      .sort((a, b) => Number(b.resolution || 0) - Number(a.resolution || 0))[0]
    const targetPaths = sorted
      .map(e => e.executed_target_path || e.target?.target_path || e.manual_target?.target_path || '')
      .filter(Boolean)
    let commonDir = ''
    if (targetPaths.length) {
      const splitDirs = targetPaths.map(p => String(p).split('/').slice(0, -1))
      const minLen = Math.min(...splitDirs.map(parts => parts.length))
      const common = []
      for (let i = 0; i < minLen; i += 1) {
        const seg = splitDirs[0][i]
        if (splitDirs.every(parts => parts[i] === seg)) common.push(seg)
        else break
      }
      commonDir = common.join('/')
    }
    out.push({
      is_series_group: true,
      group_key: entry.gkey,
      object_id: entry.gkey,
      media_type: 'tv',
      tmdb_id: String(head.tmdb_id),
      title: head.title || head.name,
      name: head.title || head.name,
      year: head.year,
      decision: head.decision,
      keep_reason_code: resolveKeepReasonCode(head),
      executed: Boolean(head.executed),
      executed_run_id: head.executed_run_id || '',
      episode_count: sorted.length,
      total_size: totalSize,
      size: totalSize,
      priority: bestPrioEp?.priority || null,
      priority_label: bestPrioEp?.priority?.label || '未命中',
      resolution: bestResEp?.resolution || 0,
      resolution_label: bestResEp?.resolution_label || '',
      reason: head.reason || '',
      common_target_dir: commonDir,
      episodes: sorted,
    })
  }
  return out
}

export function parseMultilinePaths(text) {
  return String(text ?? '')
    .split(/\r?\n/)
    .map(line => line.trim())
    .filter(Boolean)
}

export function appendUniquePath(text, newPath) {
  const clean = String(newPath || '').trim()
  if (!clean) return String(text || '')
  const existing = parseMultilinePaths(text)
  if (!existing.includes(clean)) existing.push(clean)
  return existing.join('\n')
}

export function formatStorageOptions(storages, currentId = '') {
  const list = Array.isArray(storages) ? storages : []
  const options = list
    .filter(item => item && item.id)
    .map(item => ({
      value: String(item.id),
      title: item.name && item.name !== item.id ? `${item.name} (${item.id})` : String(item.id),
    }))
  const cur = String(currentId || '').trim()
  if (cur && !options.some(item => item.value === cur)) {
    options.push({ value: cur, title: `${cur}（已保存）` })
  }
  return options
}

export function mergeImportedP115Helper(form, imported) {
  const next = { ...(form || {}) }
  const data = imported || {}
  if (Array.isArray(data.u115_library_roots) && data.u115_library_roots.length) {
    next.u115_library_roots_text = data.u115_library_roots.join('\n')
  }
  if (data.local_strm_root) {
    next.local_strm_root = String(data.local_strm_root)
  }
  if (data.strm_helper_origin) {
    next.strm_helper_origin = String(data.strm_helper_origin)
  }
  if (data.strm_url_format === 'pickname' || data.strm_url_format === 'pickcode') {
    next.strm_url_format = data.strm_url_format
  }
  return next
}

export function buildCoreConfigPayload(form) {
  return {
    u115_storage: String(form?.u115_storage || '').trim(),
    u115_library_roots: Array.isArray(form?.u115_library_roots)
      ? form.u115_library_roots
      : parseMultilinePaths(form?.u115_library_roots_text),
    u115_package_roots: Array.isArray(form?.u115_package_roots)
      ? form.u115_package_roots
      : parseMultilinePaths(form?.u115_package_roots_text),
    local_strm_root: String(form?.local_strm_root || '').trim(),
    u115_staging_root: String(form?.u115_staging_root || '').trim(),
    priority_rule_group: String(form?.priority_rule_group || '').trim(),
    strm_helper_origin: String(form?.strm_helper_origin || '').trim(),
    strm_url_format: form?.strm_url_format === 'pickname' ? 'pickname' : 'pickcode',
    real_115_write_enabled: Boolean(form?.real_115_write_enabled),
  }
}

export const MAX_RENDER_PAGE_SIZE = 100
export const DEFAULT_SCREEN_PAGE_SIZE = 50

export function clampPageSize(pageSize, fallback = DEFAULT_SCREEN_PAGE_SIZE) {
  const n = Number(pageSize)
  if (!Number.isFinite(n) || n <= 0) return Math.min(MAX_RENDER_PAGE_SIZE, fallback)
  return Math.max(1, Math.min(MAX_RENDER_PAGE_SIZE, Math.floor(n)))
}

/**
 * 将分组后的筛选 section 扁平化为可分页的渲染节点列表：
 * - 未展开的折叠组（section.grouped && !expandedReasonGroups[section.key]）仅产出 1 个组头节点，绝不挂载其子卡片 DOM；
 * - 已展开的折叠组产出组头 + 子卡片节点，并受统一分页上限约束。
 */
export function flattenDisplayRows(sections, expandedReasonGroups = {}) {
  const list = Array.isArray(sections) ? sections : []
  const expanded = expandedReasonGroups || {}
  const rows = []
  for (const section of list) {
    if (!section) continue
    if (section.grouped) {
      rows.push({
        rowType: 'group-head',
        key: `head:${section.key}`,
        section,
        showPartitionHead: Boolean(section.showPartitionHead),
      })
      if (expanded[section.key] && Array.isArray(section.items)) {
        for (const item of section.items) {
          const itemKey = item?.is_series_group ? item.group_key : item?.object_id
          rows.push({
            rowType: 'card',
            key: `card:${section.key}:${itemKey}`,
            section,
            item,
            showPartitionHead: false,
          })
        }
      }
    } else if (Array.isArray(section.items) && section.items.length) {
      section.items.forEach((item, idx) => {
        const itemKey = item?.is_series_group ? item.group_key : item?.object_id
        rows.push({
          rowType: 'card',
          key: `card:${itemKey}`,
          section,
          item,
          showPartitionHead: idx === 0 && Boolean(section.showPartitionHead),
        })
      })
    }
  }
  return rows
}

/**
 * 通用前端列表分页切片（单页硬上限 <= 100 项），保证渲染节点数有界。
 */
export function paginateRows(rows, page = 1, pageSize = DEFAULT_SCREEN_PAGE_SIZE) {
  const list = Array.isArray(rows) ? rows : []
  const size = clampPageSize(pageSize)
  const total = list.length
  const totalPages = Math.max(1, Math.ceil(total / size))
  const safePage = Math.max(1, Math.min(totalPages, Math.floor(Number(page) || 1)))
  const start = (safePage - 1) * size
  const end = Math.min(total, start + size)
  return {
    items: list.slice(start, end),
    page: safePage,
    pageSize: size,
    total,
    totalPages,
    start: total > 0 ? start + 1 : 0,
    end,
  }
}

/**
 * 计算大包筛选结果的轻量指纹，供轮询刷新差分比对：数据未变化时跳过整表替换与重渲染。
 */
export function screeningResultSignature(res) {
  if (!res || typeof res !== 'object') return ''
  const items = Array.isArray(res.items) ? res.items : []
  const s = res.summary || {}
  let executedCount = 0
  let probedCount = 0
  for (let i = 0; i < items.length; i += 1) {
    const row = items[i]
    if (row?.executed) executedCount += 1
    if (row?.probe_info) probedCount += 1
  }
  const firstId = items.length ? String(items[0]?.object_id || '') : ''
  const lastId = items.length ? String(items[items.length - 1]?.object_id || '') : ''
  return [
    items.length,
    Number(s.total ?? items.length),
    Number(s.add ?? 0),
    Number(s.upgrade ?? 0),
    Number(s.keep_in_package ?? 0),
    executedCount,
    probedCount,
    firstId,
    lastId,
    String(res.scan?.scanned_dirs ?? ''),
    String(res.scan?.video_files ?? ''),
  ].join('|')
}

export const EXECUTE_BATCH_SIZE = 100

const _SLIM_EXEC_KEYS = [
  'object_id', 'provider_id', 'id', 'pickcode', 'work_key', 'decision', 'force_execute',
  'media_type', 'type', 'category', 'tmdb_id', 'title', 'name', 'year', 'season', 'episode',
  'size', 'sha1', 'source_path', 'target', 'manual_target', 'manual_eligible',
  'keep_reason_code', 'existing', 'priority', 'probe_info', 'poster_url',
]

/**
 * 精简单条执行任务载荷（仅保留 core_executor 实际读取的字段），防止大批量提交触发 HTTP 413。
 */
export function slimExecuteTask(row) {
  if (!row || typeof row !== 'object') return {}
  const out = {}
  for (const key of _SLIM_EXEC_KEYS) {
    if (row[key] !== undefined && row[key] !== null) {
      out[key] = row[key]
    }
  }
  return out
}

/**
 * 将已选执行任务按 batchSize（默认 100）切分为多个小批次，避免单次 POST 请求体超过反代限制（HTTP 413）。
 */
export function chunkExecuteTasks(tasks, batchSize = EXECUTE_BATCH_SIZE) {
  const list = Array.isArray(tasks) ? tasks : []
  const size = Math.max(1, Math.min(200, Math.floor(Number(batchSize) || EXECUTE_BATCH_SIZE)))
  const chunks = []
  for (let i = 0; i < list.length; i += size) {
    chunks.push(list.slice(i, i + size).map(slimExecuteTask))
  }
  return chunks
}

/**
 * 动态生成探索选片与榜单筛选的年代选项（当年往前逐年至 2020 + 2010年代/2000年代/90年代/80年代），跨年自动出现新年份。
 */
export function buildYearOptions(currentYear = new Date().getFullYear()) {
  const cur = Number.isFinite(Number(currentYear)) ? Math.max(2020, Math.floor(Number(currentYear))) : new Date().getFullYear()
  const opts = [{ title: '全部年代', value: '' }]
  for (let y = cur; y >= 2020; y -= 1) {
    opts.push({ title: String(y), value: String(y) })
  }
  opts.push(
    { title: '2010年代', value: '2010年代' },
    { title: '2000年代', value: '2000年代' },
    { title: '90年代', value: '90年代' },
    { title: '80年代', value: '80年代' },
  )
  return opts
}
