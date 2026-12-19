export const ACTION_FILTERS = [
  { value: '', label: '全部动作' },
  { value: 'skip', label: '跳过/重复 (skip)' },
  { value: 'review', label: '待人工核验 (review)' },
  { value: 'coexist', label: '建议共存 (coexist)' },
  { value: 'upgrade', label: '建议升级 (upgrade)' },
  { value: 'keep', label: '保留旧版 (keep)' },
  { value: 'add', label: '独立新增 (add)' },
  { value: 'episode', label: '剧集补集 (episode)' },
]

export const REVIEW_STATUS_OPTIONS = [
  { value: 'pending', label: '待复核' },
  { value: 'approved', label: '已核对' },
  { value: 'needs_revision', label: '需修订' },
]

const VALID_ACTIONS = new Set(ACTION_FILTERS.map(item => item.value).filter(Boolean))
const VALID_REVIEW_STATUSES = new Set(REVIEW_STATUS_OPTIONS.map(item => item.value))

export function actionLabel(action) {
  const found = ACTION_FILTERS.find(item => item.value === action)
  return found ? found.label : (action || '未知')
}

export function reviewStatusLabel(status) {
  const found = REVIEW_STATUS_OPTIONS.find(item => item.value === status)
  return found ? found.label : '待复核'
}

export function buildPlanQuery({
  action = '',
  fileRole = '',
  reviewStatus = '',
  manualReviewOnly = false,
  page = 1,
  pageSize = 50,
} = {}) {
  const params = { page, page_size: pageSize }
  if (action && VALID_ACTIONS.has(action)) params.action = action
  if (fileRole) params.file_role = fileRole
  if (reviewStatus && VALID_REVIEW_STATUSES.has(reviewStatus)) params.review_status = reviewStatus
  if (manualReviewOnly) params.manual_review_only = true
  return params
}

export function buildReviewPayload(objectId, status, note = '') {
  const oid = String(objectId ?? '').trim()
  if (!oid) throw new Error('missing_object_id')
  if (!VALID_REVIEW_STATUSES.has(status)) throw new Error('invalid_review_status')
  const cleanNote = String(note ?? '').trim()
  if (cleanNote.length > 200) throw new Error('note_too_long')
  return { object_id: oid, status, note: cleanNote }
}

export function normalizePlanResponse(raw) {
  if (!raw || typeof raw !== 'object' || raw.readonly !== true || raw.writes !== 0) {
    throw new Error('invalid_readonly_plan')
  }
  const items = Array.isArray(raw.items) ? raw.items : []
  return {
    schema: raw.schema || 'readonly-index-plan:v1',
    readonly: true,
    writes: 0,
    fileContentReads: Number(raw.file_content_reads || 0),
    indexedCounts: raw.indexed_counts || {},
    summary: raw.summary || {},
    reviewCounts: raw.review_counts || { pending: 0, approved: 0, needs_revision: 0 },
    page: Number(raw.page || 1),
    pageSize: Number(raw.page_size || 50),
    filteredTotal: Number(raw.filtered_total ?? items.length),
    items: items.map(item => ({
      ...item,
      allowed: false,
      actual_eligible: Number(item.actual_eligible || 0),
      review_status: VALID_REVIEW_STATUSES.has(item.review_status) ? item.review_status : 'pending',
    })),
  }
}

export function formatConflictSummary(item) {
  const conflict = String(item?.conflict_reason || '').trim()
  const adviceReason = String(item?.version_advice?.reason || '').trim()
  if (conflict) return conflict
  if (adviceReason) return adviceReason
  return '仅生成只读计划（未开放执行）'
}
