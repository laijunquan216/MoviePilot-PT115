export const DECISION_FILTERS = [
  { value: '', label: '全部状态' },
  { value: 'ADD', label: '新增入库 (ADD)' },
  { value: 'UPGRADE', label: '洗版替换 (UPGRADE)' },
  { value: 'KEEP_IN_PACKAGE', label: '留在原大包 (KEEP)' },
]

export const CORE_TABS = [
  { id: 'library', label: '1. 资源库清单' },
  { id: 'screening', label: '2. 大包扫描与筛选' },
  { id: 'executions', label: '3. 执行记录与回滚' },
  { id: 'config', label: '4. 通用配置' },
]

export function formatUpgradeDelta(item) {
  const cmp = item?.upgrade_compare
  if (!cmp) return item?.priority?.label || '—'
  return `${cmp.old_label} → ${cmp.new_label}`
}

export function filterScreenedItems(items, decision = '') {
  const list = Array.isArray(items) ? items : []
  if (!decision) return list
  return list.filter(row => row.decision === decision)
}

export function parseMultilinePaths(text) {
  return String(text ?? '')
    .split(/\r?\n/)
    .map(line => line.trim())
    .filter(Boolean)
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
