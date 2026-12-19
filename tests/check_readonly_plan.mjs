import assert from 'node:assert/strict'
import {
  actionLabel,
  buildPlanQuery,
  buildReviewPayload,
  formatConflictSummary,
  normalizePlanResponse,
  reviewStatusLabel,
} from '../plugins.v3/pt115orchestrator/src/readonlyPlan.js'

assert.equal(actionLabel('coexist'), '建议共存 (coexist)')
assert.equal(reviewStatusLabel('approved'), '已核对')

assert.deepEqual(
  buildPlanQuery({ action: 'skip', reviewStatus: 'pending', manualReviewOnly: true, page: 2, pageSize: 20 }),
  { page: 2, page_size: 20, action: 'skip', review_status: 'pending', manual_review_only: true },
)
assert.deepEqual(buildPlanQuery({ action: 'invalid', reviewStatus: 'bad' }), { page: 1, page_size: 50 })

assert.deepEqual(buildReviewPayload(42, 'approved', ' 已核验版本 '), {
  object_id: '42',
  status: 'approved',
  note: '已核验版本',
})
assert.throws(() => buildReviewPayload('', 'approved'))
assert.throws(() => buildReviewPayload('1', 'unknown'))

assert.throws(() => normalizePlanResponse({ readonly: false, writes: 0 }))
assert.throws(() => normalizePlanResponse({ readonly: true, writes: 1 }))

const normalized = normalizePlanResponse({
  schema: 'readonly-index-plan:v1',
  readonly: true,
  writes: 0,
  file_content_reads: 0,
  indexed_counts: { total_files: 145 },
  summary: { total_items: 91, allowed: 0 },
  review_counts: { pending: 90, approved: 1, needs_revision: 0 },
  page: 1,
  page_size: 20,
  filtered_total: 1,
  items: [{
    object_id: 10,
    allowed: true,
    actual_eligible: 0,
    review_status: 'approved',
    conflict_reason: '命中完全重复对象',
  }],
})
assert.equal(normalized.items[0].allowed, false)
assert.equal(normalized.filteredTotal, 1)
assert.equal(formatConflictSummary(normalized.items[0]), '命中完全重复对象')
assert.equal(formatConflictSummary({ version_advice: { reason: '版本待核' } }), '版本待核')
