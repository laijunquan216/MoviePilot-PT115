<script setup>
import Feedback from './Feedback.vue'
import { apiFor, failure } from './feedback.js'
import { onBeforeUnmount, reactive, ref, watch } from 'vue'
import ByteValue from './ByteValue.vue'
import { asDate } from './presentation.js'

const props = defineProps({ api: { required: true }, pluginId: String, timezone: String })
const reports = ref([])
const items = ref([])
const total = ref(0)
const page = ref(1)
const unassigned = ref(true)
const dates = reactive({ from_day: '', to_day: '' })
const applied = ref({})
const search = ref('')
const api = apiFor(props)
const busy = ref('')
const error = ref('')
const notice = ref('')
let request
const size = 20
const labels = {
  instant: '秒传日志', normal: '普通上传日志', normal_to_instant: '普通转秒传日志',
  success: '目录上传成功', failure: '目录上传失败', pending: '等待文件稳定', begin: '开始上传',
  strm: '生成 STRM', metadata: '复制元数据', metadata_failure: '元数据复制失败',
  delete_intent: '助手删除源文件意图', delete_directory_intent: '助手清理空目录意图',
  delete_empty_directory: '助手清理空目录意图', redirect_resolved: '播放地址解析 · 不计上传',
  redirect_address: '播放地址解析 · 不计上传', driver_failure: '底层上传失败',
}
const states = {
  disabled: '观察已停用', waiting: '等待采集', replaying: '历史回补中',
  catching_up: '正在读取积压', caught_up: '已读到当前边界', unavailable: '主日志不可读',
}
const problems = {
  log_missing: '主日志暂不可用', log_permission_denied: '日志读取权限不足',
  log_read_error: '日志读取失败', log_database_error: '日志记录写入失败',
  log_state_error: '游标状态无效', previous_rotation_unavailable: '前一轮转文件缺失',
  log_replay_prefix_unverified: '历史前缀无法验证，已跳过对应区间',
  rotation_limit: '轮转数量超过读取上限', log_truncated_or_replaced: '日志截断或更换',
}
const url = action => `plugin/${props.pluginId}/${action}`
const queryDates = () => Object.fromEntries(Object.entries(dates).filter(([, value]) => value))
const percent = row => {
  const end = row.replay_target ?? row.size
  const start = row.replay_offset ?? row.offset
  return end > 0 ? Math.min(100, start / end * 100) : null
}
const columns = [
  { title: '时间', key: 'occurred_at', sortable: false },
  { title: '类型及归属', key: 'kind', sortable: false },
  { title: '文件证据', key: 'paths', sortable: false },
]
function apply() {
  if (reading.value) return
  page.value = 1
  applied.value = { ...queryDates(), ...(search.value.trim() ? { search: search.value.trim() } : {}) }
}
const reading = ref(false)
async function refresh(silent = false) {
  reading.value = !silent
  if (!silent) notice.value = ''
  request?.abort()
  const controller = new AbortController()
  request = controller
  if (!silent) error.value = ''
  const options = { signal: controller.signal, feedback: 'silent' }
  try {
    const [report, evidence] = await Promise.all([
      api.get(url('sources'), options),
      api.get(url('upload-events'), { ...options, params: {
        ...applied.value, unassigned: unassigned.value, page: page.value, page_size: size,
      } }),
    ])
    if (request === controller) {
      reports.value = report.items
      items.value = evidence.items
      total.value = evidence.total
      if (!silent) notice.value = '日志证据已刷新'
    }
  } catch (cause) {
    if (!controller.signal.aborted) error.value = failure(cause, '读取日志诊断或证据失败。')
  } finally { if (request === controller) reading.value = false }
}
async function replay(row) {
  if (busy.value) return
  const instance = props.pluginId
  busy.value = row.path
  error.value = ''
  notice.value = ''
  try {
    const receipt = await api.post(url('sources/replay'), undefined, {
      params: { source: row.path, ...queryDates() }, feedback: 'silent',
    })
    if (receipt.status !== 'queued') throw new Error('invalid_replay_receipt')
    if (props.pluginId === instance) {
      await refresh()
      notice.value = '历史重扫已排队。刷新诊断可查看进度。'
    }
  } catch (cause) {
    if (props.pluginId === instance) error.value = failure(cause, '重扫提交失败，日志可能已有回补任务。')
  } finally { busy.value = '' }
}
async function cancel(row) {
  if (busy.value) return
  busy.value = row.path
  error.value = notice.value = ''
  try {
    await api.post(url('sources/replay/cancel'), undefined, {params: {source: row.path}, feedback: 'silent'})
    await refresh()
    notice.value = '已请求取消。当前批次提交后停止。'
  } catch (cause) { error.value = failure(cause, '无法取消重扫') }
  finally { busy.value = '' }
}
watch([() => props.pluginId, page, unassigned, applied], () => refresh(), { immediate: true })
watch(unassigned, () => { page.value = 1 })
const refreshTimer = window.setInterval(() => {
  if (!reading.value && !busy.value && !document.hidden && reports.value.some(row => row.replay_job?.pending || row.backfill === 'replaying')) refresh(true)
}, 4000)
onBeforeUnmount(() => { request?.abort(); window.clearInterval(refreshTimer) })
</script>

<template>
  <div class="log-workspace">
    <v-alert v-if="error" type="error" variant="tonal" role="alert">{{ error }}</v-alert>
    <Feedback :error="error" :notice="notice" :pending="!!busy || reading" />
    <v-card variant="outlined">
      <v-card-title>
        <span class="pt115-section-title">
          <span class="pt115-icon-badge"><v-icon size="16" icon="mdi-text-box-search-outline" /></span>
          <span>115 日志采集诊断</span>
        </span>
      </v-card-title>
      <v-card-text>
        <v-form class="log-filters" @submit.prevent="apply">
          <v-text-field v-model="dates.from_day" label="日志起始日期" type="date" variant="outlined" density="compact" hide-details />
          <v-text-field v-model="dates.to_day" label="日志结束日期" type="date" variant="outlined" density="compact" hide-details />
          <v-text-field v-model="search" label="文件名或路径" maxlength="256" variant="outlined" density="compact" hide-details />
          <v-btn type="submit" color="primary" variant="tonal" class="pt115-action-btn">筛选日志证据</v-btn>
          <v-btn variant="text" prepend-icon="mdi-refresh" :loading="reading" @click="refresh()">刷新诊断</v-btn>
        </v-form>
        <small>按 {{ timezone || '插件配置时区' }} 解释日期。历史重扫使用上方日期范围，留空读取可验证的保留区间。</small>
        <v-empty-state v-if="!reports.length && !error" compact headline="尚无已配置的助手日志" />
        <v-list v-else density="compact">
          <v-list-item v-for="row in reports" :key="row.path" class="log-source">
            <strong class="log-path">{{ row.path }}</strong>
            <div class="log-tags">
              <v-chip size="small" variant="tonal" :color="row.readable ? 'success' : 'warning'">{{ states[row.backfill] || '状态未知' }}</v-chip>
              <v-chip size="small" variant="outlined">{{ row.recognized }} 条已入库 · {{ row.unassigned }} 条终态未归属（本日志源全部类型）</v-chip>
            </div>
            <v-progress-linear v-if="percent(row) !== null" :model-value="percent(row)" color="primary" :bg-opacity=".12"
                               aria-label="日志读取进度" rounded />
            <small>主日志偏移 <ByteValue :value="row.offset" /> / <ByteValue :value="row.size" />
              · 最近入库 {{ asDate(row.last_commit, timezone) }}</small>
            <small v-if="row.replay_offset != null">历史回补 <ByteValue :value="row.replay_offset" /> / <ByteValue :value="row.replay_target" /></small>
            <small v-if="row.scanning_file">{{ row.scanning_file }}</small>
            <div v-if="row.replay_job" class="replay-receipt">
              <strong>最近重扫 · {{ ({queued: '排队中', running: '执行中', complete: '已完成',
                failed: '失败', cancelled: '已取消'})[row.replay_job.phase] || '历史状态未知' }}</strong>
              <small v-if="row.replay_job.start == null && row.replay_job.end == null">可验证的保留日志范围</small>
              <small v-else>{{ asDate(row.replay_job.start, timezone) }} 至 {{ asDate(row.replay_job.end, timezone) }}（结束边界不含）</small>
              <small>申请 {{ asDate(row.replay_job.requested_at, timezone) }} · {{ row.replay_job.cancel_requested ? '已申请取消' : row.replay_job.pending ? '尚未结束' : '已结束' }}</small>
              <small>开始 {{ asDate(row.replay_job.started_at, timezone) }} · 完成 {{ asDate(row.replay_job.finished_at, timezone) }}</small>
              <small>本次扫描 <ByteValue :value="row.replay_job.bytes" /> · {{ row.replay_job.lines ?? '未知' }} 行</small>
              <small>新增事件 {{ row.replay_job.events ?? '未知' }} · 新增尝试 {{ row.replay_job.attempts ?? '未知' }} · 去重 {{ row.replay_job.duplicates ?? '未知' }}</small>
              <small>末批检查 {{ row.replay_job.examined_batch ?? '未知' }} 条事件 · 重新关联 {{ row.replay_job.reassociated ?? '未知' }} · 本源全部类型未归属终态 {{ row.replay_job.unassigned_terminals ?? '未知' }}</small>
              <small>重新关联每批最多检查 128 条事件，后台继续轮询。末批结果不代表全量关联数。</small>
              <small v-if="row.replay_job.error">{{ problems[row.replay_job.error] || row.replay_job.error }}</small>
            </div>
            <small v-if="row.lines">累计读取 {{ row.lines }} 行 · 无关 {{ row.irrelevant ?? '未知' }} · 疑似业务 {{ row.suspected ?? '未知' }} · 损坏编码 {{ row.malformed ?? '未知' }}</small>
            <small v-if="row.rotation">日志代次 {{ row.rotation }}</small>
            <small v-if="row.last_error || row.error" :class="{ 'text-warning': !row.last_error?.resolved_at }">
              {{ row.last_error?.resolved_at ? '已恢复 · ' : '' }}{{ problems[row.last_error?.reason || row.error] || row.last_error?.reason || row.error }}
            </small>
            <v-btn variant="tonal" size="small" :loading="busy === row.path"
                   :disabled="!row.enabled || row.backfill === 'replaying'" @click="replay(row)">重扫历史日志</v-btn>
            <v-btn v-if="row.replay_job?.pending" variant="text" size="small" @click="cancel(row)">取消重扫</v-btn>
          </v-list-item>
        </v-list>
      </v-card-text>
    </v-card>
    <v-card variant="outlined">
      <v-card-title>
        <span class="pt115-section-title">
          <span class="pt115-icon-badge pt115-icon-badge--pink"><v-icon size="16" icon="mdi-file-document-outline" /></span>
          <span>助手日志证据</span>
        </span>
      </v-card-title>
      <v-card-text>包含上传、辅助操作和播放地址解析。日志条数不能代表上传文件数。</v-card-text>
      <v-card-text><v-switch v-model="unassigned" label="仅显示未归属证据" hide-details color="primary" /></v-card-text>
      <v-empty-state v-if="!items.length && !error" compact headline="当前范围没有日志证据" />
      <v-data-table-server v-else class="log-table" :headers="columns" :items="items" :items-length="total" :page="page"
                           :items-per-page="size" hide-default-footer>
        <template #item.occurred_at="{ item }">{{ asDate(item.occurred_at, timezone) }}</template>
        <template #item.kind="{ item }">
          <v-chip size="small" variant="tonal">{{ labels[item.kind] || item.kind }}</v-chip>
          <small>{{ item.task_id ? '任务 #' + item.task_id : '未归属' }}</small>
        </template>
        <template #item.paths="{ item }">
          <div class="log-path">{{ item.src || item.name || item.dest || '无文件定位信息' }}</div>
          <small v-if="item.src && item.dest" class="log-path">{{ item.dest }}</small>
        </template>
      </v-data-table-server>
      <v-list v-if="items.length" class="log-mobile" density="compact">
        <v-list-item v-for="item in items" :key="item.id">
          <div class="log-tags">
            <v-chip size="small" variant="tonal">{{ labels[item.kind] || item.kind }}</v-chip>
            <small>{{ item.task_id ? '任务 #' + item.task_id : '未归属' }}</small>
          </div>
          <div class="log-path">{{ item.src || item.name || item.dest || '无文件定位信息' }}</div>
          <small v-if="item.src && item.dest" class="log-path">{{ item.dest }}</small>
          <small>{{ asDate(item.occurred_at, timezone) }}</small>
        </v-list-item>
      </v-list>
      <v-pagination v-if="total > size" v-model="page" :length="Math.ceil(total / size)" :total-visible="4" />
    </v-card>
  </div>
</template>

<style scoped>
.log-workspace { display:grid; gap:.75rem; min-width:0; font-size:.9rem; }
.log-filters { display:grid; grid-template-columns:repeat(auto-fit,minmax(9rem,1fr)); gap:.65rem; align-items:center; }
.log-path { overflow-wrap:anywhere; white-space:normal; font-size:.9rem; line-height:1.45; }
strong.log-path { font-weight:600; }
.log-tags { display:flex; flex-wrap:wrap; gap:.4rem; margin:.4rem 0; }
.log-source { padding-block:.7rem; }
.log-workspace small { display:block; opacity:.82; margin:.2rem 0; font-size:.82rem; line-height:1.5; }
.log-mobile { display:none; }
@media (max-width:720px) {
  .log-table { display:none; }
  .log-mobile { display:block; }
  .log-mobile .v-list-item + .v-list-item { border-top:1px solid rgba(var(--v-theme-on-surface),.13); }
}
.replay-receipt { padding:.55rem 0; overflow-wrap:anywhere; }
</style>
