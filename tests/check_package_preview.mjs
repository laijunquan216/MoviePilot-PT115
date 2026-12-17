import { apiFor } from '../plugins.v3/pt115orchestrator/src/feedback.js'
import { previewReader, validRoot } from '../plugins.v3/pt115orchestrator/src/packagePreview.js'

function check(value, label) {
  if (!value) throw new Error(label)
}

const state = {}
const calls = []
const api = {
  get(url, options) {
    return new Promise((resolve, reject) => calls.push({ url, ...options, resolve, reject }))
  },
}
const reader = previewReader(api, state)
const entry = { position_id: '9007199254740993', last_seen: 1700000000000, name: 'private' }
const first = { directories: [entry], loose_files: [], next_cursor: '2.1.4' }
const last = { directories: [], loose_files: [entry], next_cursor: null }
const load = (cursor = '') => reader.load('instance42', '2', cursor)

check(validRoot('9223372036854775807'), '最大编号')
for (const id of ['9223372036854775808', '0', '01', '/packs', null]) {
  await reader.load('instance42', id)
  check(!calls.length && state.error, '非法根不发请求')
}

let pending = load()
check(calls[0].url === 'plugin/instance42/packages/preview' &&
  JSON.stringify(calls[0].params) === '{"root_id":"2","cursor":"","limit":20}', '实例与请求字段')
calls[0].resolve(first)
await pending
check(state.page.rows[0].id === entry.position_id && !JSON.stringify(state).includes('private'), '精度与脱敏')

pending = load(state.page.next)
check(!state.page && calls[1].params.cursor === first.next_cursor, '翻页立即清屏')
calls[1].reject({ response: { status: 403, data: 'private' } })
await pending
check(!state.page && state.error.includes('授权') && !state.error.includes('private'), '缺证或撤权')

const stale = load()
pending = load()
check(calls[2].signal.aborted, '取消旧请求')
calls[3].resolve(last)
await pending
calls[2].resolve(first)
await stale
check(state.page.rows[0].kind === '散文件' && !state.page.next, '迟到的首页不可覆盖末页')

pending = load()
reader.reset()
calls[4].resolve(first)
await pending
check(!state.page && !state.loading && !state.error, '离开页面后不可回填')

for (const cancellation of [{ code: 'ERR_CANCELED' }, { name: 'CanceledError' }, { name: 'AbortError' }]) {
  const prior = load()
  const previous = calls.at(-1)
  pending = load()
  const current = calls.at(-1)
  previous.reject({ ...cancellation, message: 'private' })
  await prior
  check(previous.signal.aborted && !current.signal.aborted && state.loading && !state.page && !state.error,
    '旧请求取消不得结束新请求或暴露详情')
  current.resolve(first)
  await pending
  check(!state.loading && !state.error && state.page?.next === first.next_cursor, '取消后仅展示新首页')
}

for (const invalid of [{ ...first, next_cursor: '3.1.4' }, { ...last, loose_files: [null] }]) {
  pending = load()
  calls.at(-1).resolve(invalid)
  await pending
  check(!state.page && state.error, '异常响应拒绝显示')
}

for (const oldDenied of [false, true]) {
  const prior = load(first.next_cursor)
  const previous = calls.at(-1)
  reader.reset()
  check(previous.signal.aborted && !state.loading && !state.page && !state.error, '切根立即清屏')
  pending = reader.load('instance42', '3')
  if (oldDenied) calls.at(-1).resolve(last)
  else calls.at(-1).reject({ response: { status: 403 } })
  await pending
  check(oldDenied ? state.page?.rows[0].kind === '散文件' : !state.page && state.error.includes('授权'),
    '新根结果生效')
  const snapshot = JSON.stringify(state)
  if (oldDenied) previous.reject({ response: { status: 403 } })
  else previous.resolve({ ...first, next_cursor: null })
  await prior
  check(JSON.stringify(state) === snapshot, '旧根迟到的续页或拒绝不得覆盖新根结果')
}

for (const oldDenied of [false, true]) {
  const prior = load()
  const previous = calls.at(-1)
  reader.reset()
  check(previous.signal.aborted, '离开标签取消在途首页')
  const fresh = {}
  const reopened = previewReader(api, fresh)
  pending = reopened.load('instance42', '2')
  if (oldDenied) calls.at(-1).resolve(last)
  else calls.at(-1).reject({ response: { status: 403 } })
  await pending
  check(oldDenied ? fresh.page?.rows[0].kind === '散文件' : !fresh.page && fresh.error.includes('授权'),
    '重入同根后使用新请求结果')
  const snapshot = JSON.stringify(fresh)
  if (oldDenied) previous.reject({ response: { status: 403 } })
  else previous.resolve(first)
  await prior
  check(!state.loading && !state.page && !state.error, '卸载后迟到的首页及拒绝均不回填')
  check(JSON.stringify(fresh) === snapshot, '重入后不受旧标签响应影响')
}

for (const oldDenied of [false, true]) {
  const prior = load(first.next_cursor)
  const previous = calls.at(-1)
  reader.reset()
  const fresh = {}
  const switched = previewReader(api, fresh)
  pending = switched.load('instance43', '2')
  const current = calls.at(-1)
  check(previous.signal.aborted && !current.signal.aborted &&
    current.url === 'plugin/instance43/packages/preview' &&
    current.params.root_id === '2' && current.params.cursor === '', '新实例同根从首页开始')
  if (oldDenied) previous.reject({ response: { status: 403 } })
  else previous.resolve(last)
  await prior
  check(!state.loading && !state.page && !state.error, '旧实例续页不得回填')
  check(fresh.loading && !fresh.page && !fresh.error && !current.signal.aborted, '新实例请求仍在等待')
  if (oldDenied) current.resolve(first)
  else current.reject({ response: { status: 403 } })
  await pending
  check(!fresh.loading && (oldDenied ? fresh.page?.next === first.next_cursor :
    !fresh.page && fresh.error.includes('授权')), '仅展示新实例结果')
}

for (const [failure, expected] of [
  [{ response: { status: 401, data: { detail: 'private' } } }, '登录已失效'],
  [{ status: 401, message: 'private' }, '登录已失效'],
  [{ response: { status: 422, data: { detail: [{ loc: ['query', 'cursor'], msg: 'private' }] } } }, '读取失败'],
  [{ response: { status: 500, data: 'private' } }, '读取失败'],
  [null, '读取失败'],
]) {
  pending = load()
  calls.at(-1).resolve(first)
  await pending
  pending = load(state.page.next)
  const request = calls.at(-1)
  check(state.loading && !state.page && !state.error && request.feedback === 'silent', '续页静默清屏')
  if (failure) request.reject(failure)
  else request.resolve({ ...last, loose_files: [{ ...entry, position_id: '8' }], next_cursor: first.next_cursor })
  await pending
  check(!state.loading && !state.page && state.error.includes(expected) &&
    !JSON.stringify(state).includes('private'), '失效或异常续页仅保留安全提示')
  pending = load()
  check(!state.error && state.loading && calls.at(-1).params.cursor === '', '恢复时重读首页')
  calls.at(-1).resolve(last)
  await pending
  check(!state.loading && !state.error && state.page.rows[0].kind === '散文件' &&
    state.page.next === null, '恢复后仅显示新结果')
}

const other = { ...entry, position_id: '8' }
for (const [after, next, accepted] of [
  ['2.1.10', '2.1.9', false],
  ['2.1.19', '2.1.18', false],
  ['2.1.9', '2.2.10', false],
  ['2.1.9', '2.1.10', true],
  ['2.1.9007199254740992', '2.1.9007199254740993', true],
]) {
  pending = load(after)
  calls.at(-1).resolve({ ...first, directories: [other], next_cursor: next })
  await pending
  check(accepted ? state.page?.next === next && !state.error : !state.page && state.error.includes('读取失败'),
    '同代对象编号必须严格递增 ' + next)
}

for (const invalid of [
  { ...first, directories: [] },
  { ...first, directories: [entry, entry] },
  { ...first, loose_files: [entry] },
]) {
  pending = load()
  calls.at(-1).resolve(invalid)
  await pending
  check(!state.page && state.error.includes('读取失败'), '拒绝空页续翻和页内重复位置')
}

for (const row of [entry, other]) {
  pending = load()
  calls.at(-1).resolve(first)
  await pending
  pending = load(state.page.next)
  calls.at(-1).resolve({ ...last, loose_files: [row] })
  await pending
  check(row === entry ? !state.page && state.error.includes('读取失败') :
    state.page?.rows[0].id === other.position_id && !state.error, '相邻页位置可倒序但不可重复')
}

check(calls.every(request => request.feedback === 'silent' && request.signal instanceof AbortSignal),
  '所有实例的首页、续页与重试均须静默且可取消')

// 经专页实际使用的 API 包装层，模拟响应前复核失败及首页恢复。
{
  const view = {}
  const wrapped = previewReader(apiFor({ api }), view)
  const open = (cursor = '') => wrapped.load('instance42', '2', cursor)
  const initial = open()
  calls.at(-1).resolve(first)
  await initial
  const next = open(view.page.next)
  const request = calls.at(-1)
  check(request.params.cursor === first.next_cursor && request.feedback === 'silent' &&
    view.loading && !view.page, '复核期间隐藏旧页')
  request.reject({ response: { status: 503, data: { detail: 'private ' + first.next_cursor } } })
  await next
  check(!view.loading && view.page === null && view.error === '读取失败，请检查根编号并重新读取首页。',
    '503 仅显示固定提示，不回显正文、旧行或游标')
  const retry = open()
  check(calls.at(-1).params.cursor === '' && !view.error && !view.page, '503 后重读首页')
  calls.at(-1).resolve({ directories: [other], loose_files: [], next_cursor: null })
  await retry
  check(!view.loading && !view.error && view.page.rows.length === 1 &&
    view.page.rows[0].id === other.position_id && view.page.next === null, '恢复后只显示新首页')
}

// 同一组件与实例复用读取器，手动触发专页同步 watcher 的 reset。
for (const denied of [false, true]) {
  const props = { api }
  const view = {}
  const shared = previewReader(apiFor(props), view)
  const open = cursor => shared.load('instance42', '2', cursor)
  const initial = open()
  calls.at(-1).resolve(first)
  await initial
  const pendingOld = open(view.page.next)
  const old = calls.at(-1)
  const replacements = []
  props.api = { get(url, options) {
    return new Promise(resolve => replacements.push({ url, ...options, resolve }))
  } }
  shared.reset()
  check(old.signal.aborted && !view.loading && !view.page && !view.error, '替换 API 取消旧续页')
  const fresh = open()
  const current = replacements[0]
  check(current?.url === old.url && current.params.root_id === '2' && current.params.cursor === '' &&
    current.feedback === 'silent' && !current.signal.aborted, '同实例同根通过新 API 重读首页')
  if (denied) old.reject({ response: { status: 403 } })
  else old.resolve(last)
  await pendingOld
  check(view.loading && !view.page && !view.error && !current.signal.aborted, '旧 API 结果不干扰新请求')
  current.resolve({ success: true, data: first })
  await fresh
  check(!view.loading && !view.error && view.page.next === first.next_cursor, '仅新 API 可回填')
}

// KeepAlive 停用期间没有新请求接替旧续页，恢复时复用同一读取器。
for (const denied of [false, true]) {
  const initial = load()
  calls.at(-1).resolve(first)
  await initial
  const prior = load(state.page.next)
  const previous = calls.at(-1)
  reader.reset()
  check(previous.signal.aborted && !state.loading && !state.page && !state.error, '停用立即取消续页')
  if (denied) previous.reject({ response: { status: 403 } })
  else previous.resolve({ ...last, loose_files: [other] })
  await prior
  check(!state.loading && !state.page && !state.error, '停用期间迟到结果不得回填')
  const resumed = load()
  check(calls.at(-1).params.cursor === '', '恢复后同根从首页开始')
  calls.at(-1).resolve(first)
  await resumed
  check(state.page?.next === first.next_cursor && !state.error, '恢复后可重新分页')
}

// 同一封存轮次和计划编号并不保证两次读取之间的计划状态一致。
const frozen = { id: '5', state: 'unreleased', proposed: 1, retained: 2, frozen_library: 'recorded' }
const reportStamp = "a".repeat(64)
async function dispositionPage(cursor, summary, filter = 'all', more = !cursor, action = 'retain', stamp = reportStamp) {
  const request = reader.load('instance42', '2', cursor, '3', true, filter)
  const call = calls.at(-1)
  check(call.params.disposition === filter && call.params.manifest, '处置页请求')
  const id = cursor ? String(Number(cursor.match(/[0-9]+$/)[0]) + 1) : '6'
  const mark = { all: 't', proposed: 'i', retain: 'k', missing: 'e' }[filter]
  const separator = summary.claim_status === 'expired_held' ? 'h' :
    summary.claim_status === 'released' ? (summary.state === 'invalidated' ? 'v' : 'x') : '.'
  call.resolve({ snapshot: '4', summary, next_cursor: more ? `2.1.3.4${mark}5${separator}${stamp}.${id}` : null,
    items: [{ id, role: 'primary', disposition: action,
      reason: 'selected_primary', evidence: filter === 'missing' ? 'digest_unknown' : 'exact' }] })
  await request
}
const expired = { ...frozen, state: 'expired', claim_status: 'expired_held' }
await dispositionPage('', expired)
check(state.page.plan.state === '已过期，占用未释放', '过期仍占用')
await dispositionPage(state.page.next, { ...expired, claim_status: 'released' }, 'all', true)
check(!state.page && state.error.includes('首页'), '同为过期但占用已释放')
await dispositionPage('', { ...expired, claim_status: 'released' })
check(state.page.plan.state === '已过期，占用已释放', '过期已释放')
for (const claim_status of ['held', 'missing', null]) {
  await dispositionPage('', { ...expired, claim_status })
  check(!state.page && state.error, '拒绝矛盾或缺失占用')
}
await dispositionPage('', frozen)
check(state.page.plan.state.includes('占用未核验'), '旧摘要无占用证据')
for (const delta of [{ state: 'expired' }, { state: 'withdrawn' }, { frozen_library: 'gaps' },
  { frozen_library: undefined }, { proposed: 2 }, { retained: 3 }]) {
  await dispositionPage('', frozen)
  check(state.page.plan.library === '所选正式库的扫描记录未标明缺口', '冻结提示')
  await dispositionPage(state.page.next, { ...frozen, ...delta })
  check(!state.page && state.error.includes('首页'), '摘要改变必须重读首页')
}
await dispositionPage('', { ...frozen, frozen_library: undefined })
check(state.page.plan.library === '正式库扫描依据未知', '旧响应保守显示')
await dispositionPage(state.page.next, { ...frozen, frozen_library: undefined }, 'all', true)
check(state.page?.rows[0].id === '7' && !state.error, '相同摘要允许续页')

await dispositionPage(state.page.next, { ...frozen, frozen_library: undefined }, 'all', false, 'proposed')
check(state.page?.rows[0].id === '8', '三页逐类守恒')
for (const stamp of [reportStamp, reportStamp, 'b'.repeat(64)]) {
  const cursor = state.page?.manifest && !state.page.decisions ? state.page.next : ''
  const id = cursor ? String(Number(cursor.split('.').at(-1)) + 1) : '6'
  const pending = reader.load('instance42', '2', cursor, '3', true)
  calls.at(-1).resolve({ snapshot: '4', summary: frozen, next_cursor: `2.1.3.4.${stamp}.${id}`,
    items: [{ id, role: 'primary', status: 'primary', anchor: null }] })
  await pending
  if (stamp === reportStamp) check(state.page?.next, '普通清单可按同一报告翻页')
  else check(!state.page && state.error.includes('首页'), '普通清单拒绝报告指纹变化')
}
for (const [before, after] of [[null, frozen], [frozen, null], [frozen, { ...frozen, id: '8' }]]) {
  const groupCursor = `2.1.3.4.${reportStamp}.6`
  for (const [cursor, summary] of [['', before], [groupCursor, after]]) {
    const pending = reader.load('instance42', '2', cursor, '3', true)
    calls.at(-1).resolve({ snapshot: '4', summary, next_cursor: cursor ? null : groupCursor,
      items: [{ id: cursor ? '7' : '6', role: 'primary', status: 'primary', anchor: null }] })
    await pending
    if (!cursor) check(state.page?.next, '普通清单首页有效')
  }
  check(!state.page && state.error.includes('首页'), '普通清单续页计划出现、消失或替换')
}

await dispositionPage('', frozen)
await dispositionPage(state.page.next, frozen)
check(!state.page && state.error.includes('首页'), '末页缺少建议项')
await dispositionPage('', frozen, 'retain', false)
check(!state.page && state.error, '保留筛选末页缺行')
await dispositionPage('', frozen, 'proposed', true, 'proposed')
check(!state.page && state.error, '建议已读完却仍有续页')
await dispositionPage('', frozen, 'all', true, 'proposed')
await dispositionPage(state.page.next, frozen, 'all', true, 'proposed')
check(!state.page && state.error, '总数未超但建议超额')
await dispositionPage('', frozen, 'missing', false)
check(state.page?.rows.length === 1, '缺证仅为子集')
await dispositionPage('', { ...frozen, retained: 0 }, 'missing', false)
check(!state.page && state.error, '缺证子集也不能超额')
const twoMissing = { ...frozen, missing: 2 }
await dispositionPage('', twoMissing, 'missing', false)
check(!state.page && state.error, '缺证末页提前结束')
await dispositionPage('', twoMissing, 'missing')
await dispositionPage(state.page.next, twoMissing, 'missing')
check(state.page?.rows.length === 1, '缺证分页数量吻合')
await dispositionPage('', twoMissing, 'missing')
await dispositionPage(state.page.next, frozen, 'missing')
check(!state.page && state.error, '续页丢失缺证总量')
await dispositionPage('', { ...frozen, missing: 1 }, 'missing', true)
check(!state.page && state.error, '缺证数量已满仍有续页')
for (const missing of [null, -1, 0, 1.5, 4]) {
  await dispositionPage('', { ...frozen, missing }, 'missing', false)
  check(!state.page && state.error, '缺证总量非法或超额')
}

const invalidated = { ...frozen, state: 'invalidated', claim_status: 'released' }
await dispositionPage('', invalidated)
check(state.page.next === `2.1.3.4t5v${reportStamp}.6`, '重扫失效后刷新使用新的状态分隔符')
await dispositionPage(state.page.next, invalidated, 'all', true)
check(state.page.next === `2.1.3.4t5v${reportStamp}.7`, '允许翻阅已失效的冻结记录')

await dispositionPage('', frozen)
await dispositionPage(state.page.next, frozen, 'all', true, 'retain', 'b'.repeat(64))
check(!state.page && state.error, '拒绝处置续页报告指纹变化')
await dispositionPage('', frozen, 'all', true, 'retain', 'a'.repeat(63))
check(!state.page && state.error, '拒绝截断的报告指纹')

await dispositionPage('', { ...frozen, library_scan_changed: true })
check(state.page.plan.scanChanged && state.page.plan.library.includes('未标明缺口'), '区分重扫和冻结覆盖')
await dispositionPage(state.page.next, frozen, 'all', true)
check(!state.page && state.error, '拒绝跨页混用扫描提示')
await dispositionPage('', { ...frozen, library_scan_changed: 'true' })
check(!state.page && state.error, '拒绝错误类型的扫描提示')

import {candidateRows, selectionBody, syncBody, mergeSync} from '../plugins.v3/pt115orchestrator/src/packageMatching.js'

// 识别页交互
function checkMatching() {
  const movie = {media_type:'movie', tmdb_id:'7', verified:false}
  const tv = {media_type:'tv', tmdb_id:'7', verified:true}
  const row = {object_id:1, candidates:[movie,tv], recommendation:tv, revision:'test'}
  const entries = candidateRows(row)
  check(entries[0].recommended && entries[0].index === 1 && !entries[1].recommended, '推荐排序保留原始下标')
  check(JSON.stringify(selectionBody(row,1)) === JSON.stringify({object_id:1, selection:1, revision:'test'}), '仅提交选择和版本')
  check(!selectionBody(row,0) && !selectionBody(row,2), '拒绝未核实和越界候选')
  row.revision = null
  check(!selectionBody(row,1), '无版本不能选定')
  row.candidates = []
  check(candidateRows(row)[0].index === -1, '直接编号推荐不可选择')
  const rows = [row,{object_id:2},{object_id:3}]
  check(!syncBody(rows,[]) && !syncBody(rows,[1,1]) && !syncBody(rows,[4]), '拒绝空、重复和跨页请求')
  const ids = [3,1]
  const request = syncBody(rows,ids)
  ids.pop()
  check(request.action === 'public_sync' && request.object_ids.length === 2, '冻结选中范围')
  const updates = [{object_id:3},{object_id:1}]
  const merged = mergeSync(rows,request.object_ids,updates)
  check(merged[0] === updates[1] && merged[1] === rows[1] && merged[2] === updates[0], '仅更新选中行并保持顺序')
  var rejected = false
  try { mergeSync(rows,[1,2],updates) } catch (error) { rejected = true }
  check(rejected, '拒绝错位响应')
}
checkMatching()
