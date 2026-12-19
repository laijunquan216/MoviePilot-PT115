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
  { object_id: '3', decision: 'KEEP_IN_PACKAGE', keep_reason_code: 'MISSING_NO_RULE', executed: false },
  { object_id: '4', decision: 'ADD', executed: true },
  { object_id: '5', decision: 'KEEP_IN_PACKAGE', keep_reason_code: 'INTRA_PACKAGE_DUP', executed: false },
  { object_id: '6', decision: 'KEEP_IN_PACKAGE', keep_reason_code: 'UNRECOGNIZED_OR_ISO', executed: false },
  { object_id: '7', decision: 'KEEP_IN_PACKAGE', keep_reason_code: 'NOT_BETTER_THAN_LIB', executed: false },
]
assert.equal(filterScreenedItems(rows, '').length, 7)
assert.equal(filterScreenedItems(rows, 'ADD').length, 1)
assert.equal(filterScreenedItems(rows, 'UPGRADE').length, 1)
assert.equal(filterScreenedItems(rows, 'EXECUTED').length, 1)
assert.equal(filterScreenedItems(rows, 'EXECUTED')[0].object_id, '4')
assert.equal(filterScreenedItems(rows, 'KEEP_MISSING_NO_RULE')[0].object_id, '3')
assert.equal(filterScreenedItems(rows, 'KEEP_INTRA_DUP')[0].object_id, '5')
assert.equal(filterScreenedItems(rows, 'KEEP_UNRECOGNIZED')[0].object_id, '6')
assert.equal(filterScreenedItems(rows, 'KEEP_NOT_BETTER')[0].object_id, '7')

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
