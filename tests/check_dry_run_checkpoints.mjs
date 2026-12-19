import assert from 'node:assert/strict'
import {
  buildDryRunPayload,
  formatRollbackPreview,
  normalizeCheckpointList,
  parseItemIds,
} from '../plugins.v3/pt115orchestrator/src/dryRunCheckpoints.js'

assert.deepEqual(parseItemIds('item-1, item-2，item-1 item-3'), ['item-1', 'item-2', 'item-3'])
assert.deepEqual(
  buildDryRunPayload({ planId: 'dry-1', itemIds: 'a, b', mode: 'rollback', unknownIds: 'b' }),
  { plan_id: 'dry-1', item_ids: ['a', 'b'], mode: 'rollback', fail_ids: [], unknown_ids: ['b'] },
)
assert.throws(() => buildDryRunPayload({ planId: 'bad id!', itemIds: ['a'] }))
assert.throws(() => buildDryRunPayload({ planId: 'ok-1', itemIds: ['a'], mode: 'delete' }))
assert.throws(() => normalizeCheckpointList({ dry_run: false, writes: 0 }))
assert.throws(() => normalizeCheckpointList({ dry_run: true, writes: 1 }))

const list = normalizeCheckpointList({
  dry_run: true,
  writes: 0,
  items: [{
    plan_id: 'dry-1',
    updated_at: 1000,
    done: ['a', 'b'],
    failed: [],
    unknown: [],
    rollback_preview: ['b', 'a'],
    counts: { done: 2, failed: 0, unknown: 0, log: 2 },
  }],
})
assert.equal(list.length, 1)
assert.equal(formatRollbackPreview(list[0]), 'b → a')
assert.equal(formatRollbackPreview({ rollback_preview: [] }), '无待回滚项')
