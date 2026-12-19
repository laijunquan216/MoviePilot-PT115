export const DECISION_FILTERS = [
  { value: '', label: '全部状态' },
  { value: 'ADD', label: '待新增入库' },
  { value: 'UPGRADE', label: '待洗版替换' },
  { value: 'EXECUTED', label: '已执行' },
  { value: 'KEEP_MISSING_NO_RULE', label: '库内缺失·未命中规则' },
  { value: 'KEEP_INTRA_DUP', label: '大包内重复·已有更优' },
  { value: 'KEEP_NOT_BETTER', label: '不优于现库' },
  { value: 'KEEP_UNRECOGNIZED', label: '未识别 / 原盘排除' },
]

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
  if (!cmp) return item?.priority?.label || '—'
  return `${cmp.old_label} → ${cmp.new_label}`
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

export function filterScreenedItems(items, decision = '') {
  const list = Array.isArray(items) ? items : []
  if (!decision) return list
  if (decision === 'EXECUTED') return list.filter(row => Boolean(row.executed))
  if (decision === 'ADD' || decision === 'UPGRADE') {
    return list.filter(row => row.decision === decision && !row.executed)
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
