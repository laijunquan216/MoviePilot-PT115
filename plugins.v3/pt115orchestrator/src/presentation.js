const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB']

export function byteLabel(value) {
  if (value == null || !/^\d+$/.test(String(value))) return { label: '未知', exact: '' }
  const bytes = BigInt(value)
  let unit = 0
  let divisor = 1n
  while (unit < units.length - 1 && bytes >= divisor * 1024n) {
    divisor *= 1024n
    unit++
  }
  const exact = `${bytes.toLocaleString('zh-CN')} B`
  if (!unit) return { label: exact, exact }
  const scaled = (bytes * 100n + divisor / 2n) / divisor
  const whole = (scaled / 100n).toLocaleString('zh-CN')
  const fraction = String(scaled % 100n).padStart(2, '0').replace(/0+$/, '')
  return { label: `${whole}${fraction ? '.' + fraction : ''} ${units[unit]}`, exact }
}

export const downloads = {
  DOWNLOADING: ['下载中', 'info'], PAUSED: ['暂停', 'warning'], COMPLETE: ['下载完成', 'success'],
  SELECTION_COMPLETE: ['选集完成', 'success'], ERROR: ['错误', 'error'], MISSING: ['任务缺失', 'warning'],
  UNKNOWN: ['下载状态未知', undefined],
}

export const uploads = {
  PENDING: ['待上传', 'info'],
  UPLOADING: ['上传中', 'info'],
  SUCCESS: ['已观察成功', 'success'],
  ALL_OBSERVED_SUCCESS: ['保留文件均观察成功', 'success'],
  PARTIAL: ['部分成功', 'warning'],
  FAILED: ['失败', 'error'],
  TIMED_OUT: ['超时待核查', 'warning'],
  UNKNOWN: ['未知', undefined],
  NOT_OBSERVED: ['未接入观察数据源', undefined],
  NO_SOURCE: ['未接入观察数据源', undefined],
  NOT_REQUIRED: ['无需上传', undefined],
}
export const roles = {
  video: '主视频', subtitle: '字幕', audio: '音轨', nfo: 'NFO', checksum: '校验文件', attachment: '其他附属文件',
}
export const modes = { INSTANT: '直接秒传', NORMAL: '普通上传', NORMAL_TO_INSTANT: '普通转秒传' }

export function uploadDisplay(item, observing, task = false) {
  const reported = task ? item.upload_summary : item.upload_result
  if (reported && !['UNKNOWN', null].includes(reported)) return uploads[reported] || uploads.UNKNOWN
  if (!task && item.selected === 0) return uploads.NOT_REQUIRED
  return observing === false ? uploads.NOT_OBSERVED : uploads.UNKNOWN
}

export function asDate(value, timezone) {
  return value == null ? '—' : new Intl.DateTimeFormat('zh-CN', {
    dateStyle: 'medium', timeStyle: 'medium', hour12: false, timeZone: timezone,
  }).format(value)
}

export function ratio(value) {
  if (!value?.denominator) return '无可归属的终态样本'
  return `${(value.numerator * 100 / value.denominator).toFixed(1)}% · ${value.numerator}/${value.denominator}`
}

export function progress(item) {
  const total = item.selected_bytes ?? item.total_bytes
  if (item.completed_bytes == null || total == null || BigInt(total) <= 0n) return null
  return Math.min(100, Number(BigInt(item.completed_bytes) * 1000n / BigInt(total)) / 10)
}
