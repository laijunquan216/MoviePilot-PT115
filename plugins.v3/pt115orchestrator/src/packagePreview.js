export function validRoot(value) {
  return typeof value === 'string' && /^[1-9][0-9]{0,18}$/.test(value) &&
    (value.length < 19 || value <= '9223372036854775807')
}

function decode(result, root, cursor, positions, selection) {
  const { directories, loose_files, next_cursor: next } = result
  if (!Array.isArray(directories) || !Array.isArray(loose_files) ||
      directories.length + loose_files.length > 20) throw new Error('invalid_page')
  if (next !== null) {
    const parts = typeof next === 'string' ? next.split('.') : []
    if (parts.length !== (selection ? 4 : 3) || (selection && parts[2] !== selection) || !parts.every(validRoot) || parts[0] !== root ||
        directories.length + loose_files.length === 0) throw new Error('invalid_cursor')
    if (cursor) {
      // 游标按对象编号递增，与位置编号无关。避免转换为 Number 丢失精度。
      const previous = cursor.split('.')
      const version = previous[1]
      const after = previous.at(-1)
      const id = parts.at(-1)
      if (parts[1] !== version || id.length < after.length ||
          (id.length === after.length && id <= after)) throw new Error('invalid_cursor')
    }
  }
  const rows = []
  for (const [kind, items] of [['目录', directories], ['散文件', loose_files]]) {
    for (const { position_id: id, last_seen: seen } of items) {
      if (!validRoot(id) || positions.has(id) || !Number.isSafeInteger(seen) || !Number.isFinite(new Date(seen).getTime()))
        throw new Error('invalid_entry')
      positions.add(id)
      rows.push({ kind, id, seen })
    }
  }
  return { rows, next, selection }
}

const roles = new Map(Object.entries({
  directory: '目录', primary: '主视频', subtitle: '字幕', audio: '外音', other: '其他',
}))
export const statuses = new Map(Object.entries({
  primary: '主视频', separate: '独立', protected: '保护组待审', matched: '已归组',
  unmatched: '未匹配', ambiguous: '多个候选',
}))

const marks = new Map(Object.entries({
  primary: 'p', separate: 's', protected: 'r', matched: 'm', unmatched: 'u', ambiguous: 'a',
}))

const changeLabels = new Map([['added', '新增'], ['changed', '变化'], ['not_seen', '未再看到']])

const decisionMarks = new Map([['all', 't'], ['proposed', 'i'], ['retain', 'k'], ['missing', 'e']])
const reasons = new Map(Object.entries({
  selected_primary: '选中主视频', matched_attachment: '匹配的附件', directory: '目录',
  unselected_group: '未选中的组', separate: '独立成员', unmatched: '未匹配附件', ambiguous: '多个候选',
  disc_tree: '原盘目录保护', iso: '镜像保护', sample: '样片保护', extra: '附加内容保护',
  disc_conflict: '碟号冲突', disc_missing: '缺碟', disc_uncertain: '碟号不明确', disc_unverified: '分碟待核验',
}))
const gaps = new Map(Object.entries({
  stale_member: '成员证据已失效', digest_conflict: '摘要冲突', digest_unknown: '摘要未知',
  source_untrusted: '来源未核实', size_unknown: '大小未知', size_conflict: '大小冲突', unavailable: '无冻结证据',
}))
const evidenceLabels = new Map([...gaps, ['exact', '包间精确匹配'],
  ['no_package_match', '包间未匹配'], ['not_applicable', '不适用']])
const actions = new Map([['proposed', '拟入库'], ['retain', '保留']])

const frozenLibrary = new Map([
  ['no_evidence', '未记录正式库扫描依据'],
  ['gaps', '所选正式库的扫描记录有缺口'],
  ['recorded', '所选正式库的扫描记录未标明缺口'],
])

const planStates = new Map([
  ['unreleased', '未释放'], ['expired', '已过期'], ['withdrawn', '已撤回'],
  ['invalidated', '已失效'], ['clock_invalid', '时钟异常'],
])

function planLabel(state, claim) {
  const label = planStates.get(state)
  if (claim === undefined) return label + '（占用未核验）'
  if (state === 'unreleased' && claim === 'held') return '占用中'
  if (state === 'expired' && claim === 'expired_held') return '已过期，占用未释放'
  if (['expired', 'withdrawn', 'invalidated'].includes(state) && claim === 'released')
    return label + '，占用已释放'
  throw new Error('claim_status_mismatch')
}

function planSeparator(summary) {
  if (summary.claim_status === 'expired_held') return 'h'
  if (summary.claim_status === 'released')
    return { expired: 'x', withdrawn: 'w', invalidated: 'v' }[summary.state]
  return '.'
}

function decodeManifest({ summary, snapshot, previous: baseline, items, next_cursor: next }, root, cursor, selection, filter) {
  if (!selection || !Array.isArray(items) || items.length > 20 ||
      (snapshot === null ? items.length || next !== null || cursor : !validRoot(snapshot))) throw new Error()
  const prefix = [root, cursor ? cursor.split('.')[1] : next?.split('.')[1], selection, snapshot]
  const changes = filter === 'changes'
  if (changes && (baseline === null ? items.length || next !== null || cursor :
      !validRoot(baseline) || !snapshot || BigInt(baseline) >= BigInt(snapshot))) throw new Error()
  const decisions = decisionMarks.has(filter)
  if (decisions && !summary) throw new Error()
  const mark = decisions ? decisionMarks.get(filter) + summary.id + planSeparator(summary) : changes ? 'd' + baseline + '.' : filter ? marks.get(filter) : '.'
  let start = prefix.join('.') + mark
  if (!changes && (cursor || next)) {
    const stamp = (cursor || next).slice(start.length, start.length + 65)
    if (!/^[a-f0-9]{64}\.$/.test(stamp)) throw new Error()
    start += stamp
  }
  if (!mark || (cursor && !cursor.startsWith(start))) throw new Error()
  let previous = cursor.slice(start.length)
  const rows = items.map(({ id, role, status, anchor, change, disposition, reason, evidence }) => {
    if (!validRoot(id) || id.length < previous.length || (id.length === previous.length && id <= previous)) throw new Error()
    previous = id
    if (decisions) {
      if (!roles.has(role) || !actions.has(disposition) || !reasons.has(reason) || !evidenceLabels.has(evidence) ||
          (role === 'directory') !== (evidence === 'not_applicable') ||
          (filter === 'missing' ? !gaps.has(evidence) : filter !== 'all' && disposition !== filter)) throw new Error()
      return { id, role: roles.get(role), action: actions.get(disposition),
        reason: reasons.get(reason), evidence: evidenceLabels.get(evidence) }
    }
    if (changes) {
      if (!changeLabels.has(change)) throw new Error()
      return { id, change: changeLabels.get(change) }
    }
    if (!roles.has(role) || !statuses.has(status) || (filter && status !== filter) ||
        (['matched', 'protected'].includes(status) ? !validRoot(anchor) : anchor !== null)) throw new Error()
    return { id, role: roles.get(role), status: statuses.get(status), anchor }
  })
  if (next !== null && (!rows.length || !prefix.every(validRoot) || next !== start + previous))
    throw new Error()
  let plan = null
  if (summary != null) {
    const { id, state, proposed, retained, missing } = summary
    if (changes || !snapshot || !validRoot(id) || !planStates.has(state) ||
        ![proposed, retained].every(n => Number.isInteger(n) && n >= 0) ||
        (missing !== undefined && (!Number.isInteger(missing) || missing < 0 || missing > proposed + retained)) ||
        proposed + retained < 1 || proposed + retained > 10000) throw new Error()
    if (summary.library_scan_changed !== undefined && summary.library_scan_changed !== true)
      throw new Error('invalid_scan_change')
    plan = { id, scanChanged: summary.library_scan_changed === true, state: planLabel(state, summary.claim_status), proposed, retained, missing,
      library: frozenLibrary.get(summary.frozen_library) ?? '正式库扫描依据未知' }
  }
  return { manifest: true, plan, filter, decisions, changes, baseline, snapshot, selection, rows, next }
}

export function previewReader(api, state) {
  let active
  function reset() {
    active?.abort()
    active = null
    Object.assign(state, { loading: false, page: null, error: '' })
  }
  async function load(pluginId, root, cursor = '', selection = '', manifest = false, filter = '') {
    const prior = cursor && state.page?.next === cursor ? state.page : null
    const positions = new Set(prior ? prior.rows.map(row => row.id) : [])
    reset()
    if (!validRoot(root) || (selection && !validRoot(selection))) {
      state.error = '请输入有效的增强索引本地根编号。'
      return
    }
    const controller = new AbortController()
    active = controller
    state.loading = true
    try {
      const result = await api.get(`plugin/${pluginId}/packages/preview`, {
        params: { root_id: root, cursor, limit: 20, ...(decisionMarks.has(filter) ? { disposition: filter } : filter === 'changes' ? { changes: true } : filter ? { group_status: filter } : {}), ...(manifest ? { manifest: true } : {}), ...(selection ? { position_id: selection } : {}) }, signal: controller.signal, feedback: 'silent',
      })
      if (active !== controller) return
      const page = manifest ? decodeManifest(result, root, cursor, selection, filter)
        : decode(result, root, cursor, positions, selection)
      if (manifest && cursor && (!prior?.manifest || prior.filter !== filter ||
          prior.selection !== selection || prior.snapshot !== page.snapshot ||
          ['id', 'state', 'proposed', 'retained', 'missing', 'library', 'scanChanged'].some(key => prior.plan?.[key] !== page.plan?.[key]))) {
        throw new Error('manifest_changed')
      }
      if (page.decisions) {
        const counts = { proposed: 0, retain: 0, ...prior?.counts }
        for (const item of result.items) counts[item.disposition]++
        const proposed = page.plan.proposed - counts.proposed
        const retained = page.plan.retained - counts.retain
        const knownMissing = filter === 'missing' && page.plan.missing !== undefined
        const remaining = knownMissing ? page.plan.missing - counts.proposed - counts.retain
          : filter === 'retain' ? retained : filter === 'proposed' ? proposed : proposed + retained
        // 旧摘要缺少缺证总量，仅检查两类处置的上界。
        if (proposed < 0 || retained < 0 || (cursor && !page.rows.length) ||
            (page.next ? remaining <= 0 : (knownMissing || filter !== 'missing') && remaining !== 0)) {
          throw new Error('decision_count_mismatch')
        }
        page.counts = counts
      }
      state.page = page
    } catch (error) {
      if (active !== controller) return
      const status = error?.response?.status ?? error?.status
      state.error = status === 403 && manifest && cursor ? '清单或授权可能已变化，请重新读取首页。'
        : status === 403 ? '预览不可用，请检查管理员权限、增强索引和服务端根授权。'
        : status === 401 ? '登录已失效，请重新登录。' : manifest ? '封存清单不可用，请重新读取首页并核验快照。' : '读取失败，请检查根编号并重新读取首页。'
    } finally {
      if (active === controller) {
        active = null
        state.loading = false
      }
    }
  }
  return { load, reset }
}
