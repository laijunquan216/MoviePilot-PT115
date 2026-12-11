import assert from 'node:assert/strict'
import { request, failure } from '../plugins.v3/pt115orchestrator/src/feedback.js'

const sample = { running: true }
for (const data of [sample, {code: 0, msg: '', data: sample}]) {
  assert.deepEqual(await request(data), sample)
  assert.deepEqual(await request({success: true, data}), sample)
}
for (const body of [{success: false}, {success: true}, {code: false, data: {}}, {code: 2, data: sample}]) {
  await assert.rejects(request(body))
}
for (const key of ['detail', 'message', 'msg']) {
  const error = {response: {status: 429, data: {[key]: '当前请求受限', retry_after: 7}}}
  assert.match(failure(error, '校验'), /429.*当前请求受限.*7 秒/)
  error.response.data[key] = '凭据 Bearer hidden'
  assert.doesNotMatch(failure(error, '校验'), /hidden/)
}
assert.match(failure({payload: {message: '参数无效'}, status: 422}, '提交'), /422.*参数无效/)
assert.match(failure({payload: {detail: {code: 'host_cooldown'}}}, '提交'), /宿主风控冷却/)
assert.match(failure({response: {status: 401}}, '提交'), /登录已失效/)
assert.match(failure({response: {status: 403}}, '提交'), /管理员权限/)
assert.match(failure({response: {status: 404}}, '提交'), /找不到/)
assert.match(failure({request: {}}, '提交'), /网络异常/)
