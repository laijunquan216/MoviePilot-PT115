import assert from 'node:assert/strict'
import {
  CORE_TABS,
  appendUniquePath,
  buildCoreConfigPayload,
  filterScreenedItems,
  formatBytes,
  formatStorageOptions,
  formatUpgradeDelta,
  mergeImportedP115Helper,
  parseMultilinePaths,
  resolveKeepReasonCode,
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
assert.equal(formatUpgradeDelta({ upgrade_compare: { old_label: 'P7', new_label: 'P1' } }), 'P7 → P1')
assert.equal(formatUpgradeDelta({ priority: { label: 'P3' } }), 'P3')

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
