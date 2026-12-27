import assert from 'node:assert/strict'
import {
  CORE_TABS,
  DEFAULT_SCREEN_PAGE_SIZE,
  EXECUTE_BATCH_SIZE,
  KEEP_SUB_FILTERS,
  MAX_RENDER_PAGE_SIZE,
  PRIMARY_VIEW_FILTERS,
  appendUniquePath,
  buildCoreConfigPayload,
  buildYearOptions,
  chunkExecuteTasks,
  clampPageSize,
  filterScreenedItems,
  flattenDisplayRows,
  formatBytes,
  formatStorageOptions,
  formatUpgradeDelta,
  groupScreenedItems,
  isKeepSubFilterVisible,
  mergeImportedP115Helper,
  paginateRows,
  parseMultilinePaths,
  resolveKeepReasonCode,
  resolveViewLabel,
  screeningResultSignature,
  slimExecuteTask,
} from '../plugins.v3/pt115orchestrator/src/coreLoop.js'

assert.equal(CORE_TABS.length, 4)
assert.deepEqual(CORE_TABS.map(t => t.id), ['library', 'screening', 'executions', 'config'])

assert.deepEqual(parseMultilinePaths('/媒体库/电影\n\n /媒体库/电视剧 \n'), ['/媒体库/电影', '/媒体库/电视剧'])
assert.equal(appendUniquePath('/媒体库/电影', '/媒体库/电视剧'), '/媒体库/电影\n/媒体库/电视剧')
assert.equal(appendUniquePath('/媒体库/电影', '/媒体库/电影'), '/媒体库/电影')
assert.deepEqual(
  formatStorageOptions([{ id: 'st-1', name: '主力115' }], 'st-1'),
  [{ value: 'st-1', title: '主力115 (st-1)' }],
)
const merged = mergeImportedP115Helper(
  {
    u115_storage: 'st-1',
    u115_staging_root: '/PT115洗版暂存',
    priority_rule_group: '用户已选优先级规则组',
  },
  {
    u115_library_roots: ['/影视资源'],
    local_strm_root: '/网盘/STRM',
    strm_helper_origin: 'http://192.168.1.5:3000',
    strm_url_format: 'pickname',
    priority_rule_group: '',
  },
)
assert.equal(merged.u115_library_roots_text, '/影视资源')
assert.equal(merged.local_strm_root, '/网盘/STRM')
assert.equal(merged.strm_url_format, 'pickname')
assert.equal(merged.u115_staging_root, '/PT115洗版暂存')
assert.equal(merged.priority_rule_group, '用户已选优先级规则组')
assert.equal(formatUpgradeDelta({ upgrade_compare: { old_label: 'P7', new_label: 'P1' } }), '规则P7 → 规则P1')
assert.equal(formatUpgradeDelta({ priority: { label: 'P3' } }), '规则P3')

assert.equal(formatBytes(0), '—')
assert.equal(formatBytes(1024 * 1024 * 1024 * 18.5), '18.50 GB')

const rows = [
  { object_id: '1', decision: 'ADD', executed: false },
  { object_id: '2', decision: 'UPGRADE', executed: false },
  { object_id: '3', decision: 'KEEP_IN_PACKAGE', keep_reason_code: 'missing_unmatched', executed: false },
  { object_id: '4', decision: 'ADD', executed: true },
  { object_id: '5', decision: 'KEEP_IN_PACKAGE', keep_reason_code: 'duplicate_in_package', executed: false },
  { object_id: '6', decision: 'KEEP_IN_PACKAGE', keep_reason_code: 'unrecognized_or_excluded', executed: false },
  { object_id: '7', decision: 'KEEP_IN_PACKAGE', keep_reason_code: 'not_better_than_library', executed: false },
  // 旧缓存记录（无 keep_reason_code）按 reason 精准兜底归类
  { object_id: '8', decision: 'KEEP_IN_PACKAGE', work_key: 'movie:99', existing: null, reason: '未命中优先级规则组「通用」，留在原大包', executed: false },
  { object_id: '9', decision: 'KEEP_IN_PACKAGE', work_key: 'movie:99', reason: '大包内同作品存在更优版本，已被「X」替代，留在原大包', executed: false },
  { object_id: '10', decision: 'KEEP_IN_PACKAGE', name: 'Disc.iso', reason: '蓝光原盘 (.iso) 已排除，留在原大包', executed: false },
]
assert.equal(filterScreenedItems(rows, '').length, 10)
assert.equal(filterScreenedItems(rows, 'ADD').length, 1)
assert.equal(filterScreenedItems(rows, 'UPGRADE').length, 1)
assert.equal(filterScreenedItems(rows, 'EXECUTED').length, 1)
assert.equal(filterScreenedItems(rows, 'EXECUTED')[0].object_id, '4')
assert.deepEqual(filterScreenedItems(rows, 'KEEP_MISSING_NO_RULE').map(r => r.object_id), ['3', '8'])
assert.deepEqual(filterScreenedItems(rows, 'KEEP_INTRA_DUP').map(r => r.object_id), ['5', '9'])
assert.deepEqual(filterScreenedItems(rows, 'KEEP_UNRECOGNIZED').map(r => r.object_id), ['6', '10'])
assert.deepEqual(filterScreenedItems(rows, 'KEEP_NOT_BETTER').map(r => r.object_id), ['7'])
assert.equal(resolveKeepReasonCode({ decision: 'KEEP_IN_PACKAGE', keep_reason_code: 'MISSING_NO_RULE' }), 'missing_unmatched')
assert.equal(resolveKeepReasonCode({ decision: 'KEEP_IN_PACKAGE', reason: '触发规则组排除项（!DOLBY：杜比视界已排除）' }), 'unrecognized_or_excluded')

// 剧集按 (tmdb_id + 三态) 折叠验证
const tvRows = [
  { object_id: 'm1', media_type: 'movie', tmdb_id: '10', title: '电影A', decision: 'ADD', size: 5000, executed: false },
  { object_id: 'e1', media_type: 'tv', tmdb_id: '20', title: '国产剧B', year: 2025, season: 1, episode: 1, decision: 'ADD', size: 1000, priority: { pri_order: 98, label: 'P3' }, executed: false },
  { object_id: 'e2', media_type: 'tv', tmdb_id: '20', title: '国产剧B', year: 2025, season: 1, episode: 2, decision: 'ADD', size: 2000, priority: { pri_order: 95, label: 'P6' }, executed: false },
]
const folded = groupScreenedItems(tvRows, { grouped: true })
assert.equal(folded.length, 2)
assert.equal(folded[0].is_series_group, false)
assert.equal(folded[1].is_series_group, true)
assert.equal(folded[1].episode_count, 2)
assert.equal(folded[1].total_size, 3000)
assert.equal(folded[1].priority_label, 'P3')
assert.equal(groupScreenedItems(tvRows, { grouped: false }).length, 3)

const cfg = buildCoreConfigPayload({
  u115_storage: 'u115-test',
  u115_library_roots_text: '/库/电影\n/库/剧集',
  u115_package_roots_text: '/大包/01',
  local_strm_root: '/strm',
  u115_staging_root: '/暂存',
  priority_rule_group: '通用影视洗版规则组',
  strm_helper_origin: 'http://127.0.0.1:3000',
  strm_url_format: 'pickname',
})
assert.deepEqual(cfg.u115_library_roots, ['/库/电影', '/库/剧集'])
assert.equal(cfg.strm_url_format, 'pickname')
assert.equal(cfg.real_115_write_enabled, false)

// v0.9.34 大数据量分页、折叠懒渲染与跨页勾选语义测试（模拟线上 14,185 条：1305 ADD + 23 UPGRADE + 12857 KEEP）
assert.equal(DEFAULT_SCREEN_PAGE_SIZE, 50)
assert.equal(MAX_RENDER_PAGE_SIZE, 100)
assert.equal(clampPageSize(500), 100)
assert.equal(clampPageSize(0), 50)

const hugeItems = []
for (let i = 0; i < 1305; i += 1) {
  hugeItems.push({ object_id: `add-${i}`, decision: 'ADD', executed: false, name: `Movie ADD ${i}`, work_key: `movie:${i}` })
}
for (let i = 0; i < 23; i += 1) {
  hugeItems.push({ object_id: `upg-${i}`, decision: 'UPGRADE', executed: false, name: `Movie UPG ${i}`, work_key: `movie:u${i}` })
}
for (let i = 0; i < 12857; i += 1) {
  hugeItems.push({
    object_id: `keep-${i}`,
    decision: 'KEEP_IN_PACKAGE',
    keep_reason_code: 'unrecognized_or_excluded',
    reason: '蓝光原盘 (.iso) 已排除，留在原大包',
    executed: false,
    name: `Keep ${i}.iso`,
  })
}
assert.equal(hugeItems.length, 14185)

const hugeSections = [
  ...hugeItems.slice(0, 1328).map((item, idx) => ({
    key: item.object_id,
    grouped: false,
    kind: 'single',
    items: [item],
    showPartitionHead: idx === 0,
  })),
  {
    key: 'reason:蓝光原盘 (.iso) 已排除，留在原大包',
    grouped: true,
    kind: 'reason',
    reason: '蓝光原盘 (.iso) 已排除，留在原大包',
    items: hugeItems.slice(1328),
    showPartitionHead: true,
  },
]

// 未展开折叠组时：仅 1328 张待处理卡 + 1 个折叠组头 = 1329 个可分页节点（绝不挂载 12,857 张子卡）
const collapsedRows = flattenDisplayRows(hugeSections, {})
assert.equal(collapsedRows.length, 1329)
assert.equal(collapsedRows[collapsedRows.length - 1].rowType, 'group-head')

// 首屏默认分页渲染严格为 50 个节点（<= 100 上限）
const page1 = paginateRows(collapsedRows, 1, DEFAULT_SCREEN_PAGE_SIZE)
assert.equal(page1.items.length, 50)
assert.equal(page1.totalPages, Math.ceil(1329 / 50))
assert.equal(page1.start, 1)
assert.equal(page1.end, 50)

// 即使展开包含 12,857 条的折叠组，单页也严格受 <= 100 项上限约束
const expandedRows = flattenDisplayRows(hugeSections, { 'reason:蓝光原盘 (.iso) 已排除，留在原大包': true })
assert.equal(expandedRows.length, 14186)
const expandedPage1 = paginateRows(expandedRows, 1, 999)
assert.equal(expandedPage1.items.length, 100)
assert.equal(expandedPage1.pageSize, 100)

// 跨页勾选语义：全选 = 当前视图全部可选项（1328），切页后已选集合与执行任务不受分页影响
const allSelectable = hugeItems.filter(r => r.decision === 'ADD' || r.decision === 'UPGRADE').map(r => r.object_id)
const selectedSet = new Set(allSelectable)
const page2 = paginateRows(collapsedRows, 2, 50)
assert.equal(page2.items.length, 50)
assert.equal(selectedSet.size, 1328)
assert.equal(page2.items.every(r => selectedSet.has(r.item.object_id)), true)
// 在第 2 页取消勾选 1 项，全量已选精准变为 1327
selectedSet.delete(page2.items[0].item.object_id)
assert.equal(selectedSet.size, 1327)

// 轮询差分指纹：相同数据指纹一致，变更状态后指纹立即变化
const sig1 = screeningResultSignature({ items: hugeItems, summary: { total: 14185, add: 1305, upgrade: 23, keep_in_package: 12857 } })
const sig2 = screeningResultSignature({ items: hugeItems, summary: { total: 14185, add: 1305, upgrade: 23, keep_in_package: 12857 } })
assert.equal(sig1, sig2)
hugeItems[0].executed = true
const sig3 = screeningResultSignature({ items: hugeItems, summary: { total: 14185, add: 1304, upgrade: 23, keep_in_package: 12857 } })
assert.notEqual(sig1, sig3)

// v0.9.35 主视图切换、留在原大包子类条件显示与一键回待处理路径测试
hugeItems[0].executed = false
assert.deepEqual(
  PRIMARY_VIEW_FILTERS.map(v => v.value),
  ['', 'PENDING', 'ADD', 'UPGRADE', 'EXECUTED', 'KEEP_ALL'],
)
assert.equal(KEEP_SUB_FILTERS.length, 4)

// 从任意留在原大包子类切换回 PENDING（待处理），准确拿到 1305 + 23 = 1328 条
assert.equal(filterScreenedItems(hugeItems, 'KEEP_ALL').length, 12857)
assert.equal(filterScreenedItems(hugeItems, 'KEEP_UNRECOGNIZED').length, 12857)
assert.equal(filterScreenedItems(hugeItems, 'PENDING').length, 1328)
assert.equal(filterScreenedItems(hugeItems, 'ADD').length, 1305)
assert.equal(filterScreenedItems(hugeItems, 'UPGRADE').length, 23)
assert.equal(filterScreenedItems(hugeItems, 'EXECUTED').length, 0)

// 子类筛选栏仅在「留在原大包及子类」视图显示（全部/待处理等视图不显示）
assert.equal(isKeepSubFilterVisible(''), false)
assert.equal(isKeepSubFilterVisible('KEEP_ALL'), true)
assert.equal(isKeepSubFilterVisible('KEEP_MISSING_NO_RULE'), true)
assert.equal(isKeepSubFilterVisible('PENDING'), false)
assert.equal(isKeepSubFilterVisible('ADD'), false)
assert.equal(isKeepSubFilterVisible('UPGRADE'), false)
assert.equal(isKeepSubFilterVisible('EXECUTED'), false)

// 列表头当前视图中文名
assert.equal(resolveViewLabel(''), '全部')
assert.equal(resolveViewLabel('PENDING'), '待处理（待新增 + 待洗版）')
assert.equal(resolveViewLabel('KEEP_ALL'), '留在原大包（全部子类）')
assert.equal(resolveViewLabel('KEEP_MISSING_NO_RULE'), '留在原大包 · 库内缺失·未命中规则')

// v0.9.47 分批执行与载荷精简（1328 项切为 14 批，每批 <= 100，剔除冗余大字段防 HTTP 413）
assert.equal(EXECUTE_BATCH_SIZE, 100)
const sample1328 = Array.from({ length: 1328 }, (_, i) => ({
  object_id: `obj-${i}`,
  decision: 'ADD',
  source_path: `/pkg/movie-${i}.mkv`,
  target: { target_path: `/lib/movie-${i}.mkv` },
  reasons: ['冗余超长文本'.repeat(50)],
  extra_bloat: 'x'.repeat(2000),
}))
const execChunks = chunkExecuteTasks(sample1328, EXECUTE_BATCH_SIZE)
assert.equal(execChunks.length, 14)
assert.equal(execChunks[0].length, 100)
assert.equal(execChunks[13].length, 28)
assert.equal(execChunks[0][0].extra_bloat, undefined)
assert.equal(execChunks[0][0].reasons, undefined)
assert.equal(slimExecuteTask(sample1328[0]).object_id, 'obj-0')

// v0.9.72 动态年代选项（自动含 2026 及跨年自动扩展）
const years2026 = buildYearOptions(2026)
assert.equal(years2026[0].value, '')
assert.equal(years2026[1].value, '2026')
assert.ok(years2026.some(o => o.value === '2020'))
assert.ok(years2026.some(o => o.value === '2010年代'))
assert.ok(years2026.some(o => o.value === '90年代'))
const years2027 = buildYearOptions(2027)
assert.equal(years2027[1].value, '2027')
assert.equal(years2027[2].value, '2026')
