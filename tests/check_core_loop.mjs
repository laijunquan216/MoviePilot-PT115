import assert from 'node:assert/strict'
import {
  CORE_TABS,
  buildCoreConfigPayload,
  filterScreenedItems,
  formatUpgradeDelta,
  parseMultilinePaths,
} from '../plugins.v3/pt115orchestrator/src/coreLoop.js'

assert.equal(CORE_TABS.length, 4)
assert.deepEqual(CORE_TABS.map(t => t.id), ['library', 'screening', 'executions', 'config'])

assert.deepEqual(parseMultilinePaths('/媒体库/电影\n\n /媒体库/电视剧 \n'), ['/媒体库/电影', '/媒体库/电视剧'])
assert.equal(formatUpgradeDelta({ upgrade_compare: { old_label: 'P7', new_label: 'P1' } }), 'P7 → P1')
assert.equal(formatUpgradeDelta({ priority: { label: 'P3' } }), 'P3')

const rows = [
  { object_id: '1', decision: 'ADD' },
  { object_id: '2', decision: 'UPGRADE' },
  { object_id: '3', decision: 'KEEP_IN_PACKAGE' },
]
assert.equal(filterScreenedItems(rows, '').length, 3)
assert.equal(filterScreenedItems(rows, 'UPGRADE').length, 1)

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
