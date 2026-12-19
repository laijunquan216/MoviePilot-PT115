const VALID_MODES = new Set(['run', 'rollback', 'reconcile'])

export function parseItemIds(text) {
  const parts = String(text ?? '')
    .split(/[\s,，]+/)
    .map(item => item.trim())
    .filter(Boolean)
  return [...new Set(parts)]
}

export function buildDryRunPayload({
  planId = '',
  itemIds = [],
  mode = 'run',
  failIds = [],
  unknownIds = [],
} = {}) {
  const pid = String(planId).trim()
  if (!/^[A-Za-z0-9_-]{1,64}$/.test(pid)) throw new Error('invalid_plan_id')
  if (!VALID_MODES.has(mode)) throw new Error('invalid_mode')
  const items = Array.isArray(itemIds) ? itemIds.map(v => String(v).trim()).filter(Boolean) : parseItemIds(itemIds)
  if (!items.length || items.length > 100) throw new Error('invalid_item_ids')
  return {
    plan_id: pid,
    item_ids: [...new Set(items)],
    mode,
    fail_ids: Array.isArray(failIds) ? failIds.map(v => String(v).trim()).filter(Boolean) : parseItemIds(failIds),
    unknown_ids: Array.isArray(unknownIds) ? unknownIds.map(v => String(v).trim()).filter(Boolean) : parseItemIds(unknownIds),
  }
}

export function normalizeCheckpointList(raw) {
  if (!raw || typeof raw !== 'object' || raw.dry_run !== true || raw.writes !== 0) {
    throw new Error('invalid_checkpoint_response')
  }
  const items = Array.isArray(raw.items) ? raw.items : []
  return items.map(row => ({
    plan_id: String(row.plan_id || ''),
    updated_at: Number(row.updated_at || 0),
    done: Array.isArray(row.done) ? row.done : [],
    failed: Array.isArray(row.failed) ? row.failed : [],
    unknown: Array.isArray(row.unknown) ? row.unknown : [],
    log: Array.isArray(row.log) ? row.log : [],
    rollback_preview: Array.isArray(row.rollback_preview) ? row.rollback_preview : [],
    counts: row.counts || { done: 0, failed: 0, unknown: 0, log: 0 },
  }))
}

export function formatRollbackPreview(row) {
  const order = Array.isArray(row?.rollback_preview) ? row.rollback_preview : []
  return order.length ? order.join(' → ') : '无待回滚项'
}
