const http = {401: '登录已失效，请重新登录', 403: '需要管理员权限', 404: '找不到请求的资源',
  409: '当前状态不允许执行', 422: '参数校验失败', 429: '请求受限', 503: '服务暂不可用'}
const reasons = {rate_limited: '请求受限', host_cooldown: '宿主风控冷却',
  authentication_required: '登录已失效', administrator_required: '需要管理员权限'}

function safeText(value) {
  if (typeof value !== 'string') return ''
  if (value === '路径映射格式为 /来源 => /目标') return '路径映射格式错误，请按来源、空格、箭头、空格、目标填写'
  if (Object.hasOwn(reasons, value)) return reasons[value]
  if (!/[\u4e00-\u9fff]/.test(value) || /[\/\\@=？?\r\n]|token|cookie|secret|bearer|password|pickcode|密钥|密码|[\w-]{25,}/i.test(value)) return ''
  return value.slice(0, 120)
}

export function failure(cause, fallback) {
  const status = cause?.response?.status ?? cause?.status
  const body = cause?.payload ?? cause?.response?.data ?? cause
  const detail = body?.detail
  const reason = [body?.message, detail?.message, detail, body?.msg, detail?.code, body?.code, body?.reason, body?.data?.code, body?.data?.message]
    .map(safeText).find(Boolean)
  const retry = body?.retry_after ?? body?.data?.retry_after ?? detail?.retry_after ?? cause?.response?.headers?.['retry-after']
  const wait = status === 429 && /^\d{1,5}$/.test(String(retry)) && !reason?.includes('秒') ? `，请等待 ${retry} 秒` : ''
  const label = status ? `HTTP ${status} ${http[status] || '请求失败'}` : cause?.request ? '网络异常' : ''
  return [fallback, label, reason].filter(Boolean).join(' · ') + wait
}

export async function request(promise) {
  let body = await promise
  if (body && Object.hasOwn(body, 'success')) {
    if (body.success !== true || !Object.hasOwn(body, 'data') ||
        Object.keys(body).some(key => !['success', 'data', 'message'].includes(key))) throw body
    body = body.data
  }
  if (body && Object.hasOwn(body, 'code')) {
    if (body.code !== 0 || !Object.hasOwn(body, 'data') ||
        Object.keys(body).some(key => !['code', 'data', 'msg'].includes(key))) throw body
    body = body.data
  }
  if (!body || typeof body !== 'object') throw new Error('invalid_response')
  return body
}

export function apiFor(props) {
  return {
    get: (...args) => request(props.api.get(...args)),
    post: (...args) => request(props.api.post(...args)),
  }
}
