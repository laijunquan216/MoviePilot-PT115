<script setup>
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import CloudIndex from './CloudIndex.vue'

const showCloud = ref(false)

const props = defineProps({ api: { type: Object, required: true }, pluginId: { type: String, required: true } })
const url = path => `plugin/${props.pluginId}${path}`
const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'Asia/Shanghai'
const emptyFilters = { resource: '', site: '', result: '', from_day: '', to_day: '' }
const draft = reactive({ ...emptyFilters })
const filters = ref({ ...emptyFilters })
const page = ref(1)
const detailPage = ref(1)
const selected = ref(null)
const status = ref(null)
const overview = ref(null)
const detail = ref(null)
const loading = ref(false)
const detailLoading = ref(false)
const error = ref('')
const detailError = ref('')
let request
let detailRequest
const pageSize = 20

const states = {
  PENDING: '待上传', UPLOADING: '上传中', SUCCESS: '已观察成功', FAILED: '失败',
  TIMED_OUT: '超时待检查', UNKNOWN: '未知',
}
const modes = { INSTANT: '直接秒传', NORMAL: '普通上传', NORMAL_TO_INSTANT: '普通转秒传', UNKNOWN: '方式未知' }
const downloadStates = {
  DOWNLOADING: '下载中', PAUSED: '暂停', COMPLETE: '全种完成', SELECTION_COMPLETE: '选集完成',
  UNKNOWN: '未知', ERROR: '错误', MISSING: '任务缺失',
}
const taskUploads = {
  PENDING: '待上传', PARTIAL: '部分成功', FAILED: '有文件失败',
  ALL_OBSERVED_SUCCESS: '保留文件均观察成功', UNKNOWN: '未知',
}
const collectionStates = {
  disabled: '已停用', configured: '已启用', invalid_config: '配置无效',
  storage_unavailable: '数据库不可用', stopping: '采集正在退出',
}
const summary = computed(() => overview.value?.summary)
const uploadCount = computed(() => Object.values(summary.value?.upload || {}).reduce((a, b) => a + b, 0))

function showBytes(value) {
  return value == null ? '未知' : `${BigInt(value).toLocaleString('zh-CN')} B`
}
function showRate(value) {
  if (!value?.denominator) return '无数据'
  const percent = new Intl.NumberFormat('zh-CN', { style: 'percent', maximumFractionDigits: 1 })
    .format(value.numerator / value.denominator)
  return `${percent}（${value.numerator}/${value.denominator}）`
}
function errorText(cause) {
  return cause?.response?.data?.detail || '读取 PT115 数据失败，请重试。'
}
async function load() {
  request?.abort()
  const controller = new AbortController()
  request = controller
  loading.value = true
  error.value = ''
  try {
    const params = { page: page.value, page_size: pageSize, timezone }
    for (const [key, value] of Object.entries(filters.value)) if (value) params[key] = value
    const options = { signal: controller.signal, feedback: 'silent' }
    const [health, result] = await Promise.all([
      props.api.get(url('/status'), options),
      props.api.get(url('/overview'), { ...options, params }),
    ])
    if (request === controller) {
      status.value = health
      overview.value = result
      if (page.value > 1 && !result.items.length) page.value = Math.max(1, Math.ceil(result.total / pageSize))
    }
  } catch (cause) {
    if (!controller.signal.aborted) error.value = errorText(cause)
  } finally {
    if (request === controller) loading.value = false
  }
}
async function loadDetail() {
  detailRequest?.abort()
  if (selected.value == null) {
    detailRequest = null
    detailLoading.value = false
    return
  }
  const controller = new AbortController()
  detailRequest = controller
  detailLoading.value = true
  detailError.value = ''
  try {
    const result = await props.api.get(url(`/tasks/${selected.value}/files`), {
      signal: controller.signal, feedback: 'silent', params: { page: detailPage.value, page_size: pageSize },
    })
    if (detailRequest === controller) detail.value = result
  } catch (cause) {
    if (!controller.signal.aborted) detailError.value = errorText(cause)
  } finally {
    if (detailRequest === controller) detailLoading.value = false
  }
}
function select(id) {
  detail.value = null
  const alreadyOnFirstPage = detailPage.value === 1
  detailPage.value = 1
  if (id === selected.value && id !== null && alreadyOnFirstPage) {
    loadDetail()
  } else {
    selected.value = id
  }
}
function apply() {
  select(null)
  page.value = 1
  filters.value = { ...draft }
}
watch([() => props.pluginId, page, filters], load, { immediate: true })
watch([selected, detailPage], loadDetail)
watch(() => props.pluginId, () => select(null))
onBeforeUnmount(() => {
  request?.abort()
  detailRequest?.abort()
})
</script>

<template>
  <nav class="page-switch" aria-label="PT115 功能">
    <button type="button" :aria-pressed="!showCloud" @click="showCloud = false">观察统计</button>
    <button type="button" :aria-pressed="showCloud" @click="showCloud = true">云端索引</button>
  </nav>
  <CloudIndex v-if="showCloud" :api="api" :plugin-id="pluginId" />
  <section v-show="!showCloud" class="pt115-page" :aria-busy="loading">
    <p v-if="status">
      观察状态 {{ collectionStates[status.status] || status.status }}
      <span v-if="status.configuration_error"> · {{ status.configuration_error }}</span>
      <span v-else-if="status.collector === 'source_unavailable'"> · 有来源暂不可用</span>
      <span v-else-if="status.collector === 'storage_unavailable'"> · 数据库暂不可写</span>
    </p>
    <form class="filters" @submit.prevent="apply">
      <label>影视名称或资源 ID<input v-model.trim="draft.resource" maxlength="256"></label>
      <label>站点名称<input v-model.trim="draft.site" maxlength="256"></label>
      <label>上传结果<select v-model="draft.result" aria-label="上传结果"><option value="">全部</option>
        <option v-for="(label, value) in states" :key="value" :value="value">{{ label }}</option>
      </select></label>
      <label>起始日期<input v-model="draft.from_day" type="date"></label>
      <label>结束日期<input v-model="draft.to_day" type="date"></label>
      <button type="submit" :disabled="loading">查询</button>
    </form>
    <p class="muted">业务日期使用 {{ timezone }}</p>
    <p v-if="error" role="alert">{{ error }} <button type="button" @click="load">重试</button></p>
    <p v-else-if="loading && !overview" role="status">正在加载观察数据…</p>
    <p v-else-if="overview && !overview.available">数据库尚未初始化。启用只读观察后可查看数据。</p>
    <template v-if="overview?.available">
      <dl v-if="summary" class="summary">
        <div><dt>任务 / 已识别资源</dt><dd>{{ overview.total }} / {{ summary.resource_count }}</dd></div>
        <div><dt>预计 PT 消耗</dt><dd>{{ showBytes(summary.estimated_bytes) }}</dd></div>
        <div><dt>未知归属或倍率</dt><dd>{{ summary.unknown_tasks }} 个任务 · {{ showBytes(summary.unknown_bytes) }}</dd></div>
        <div><dt>历史基线</dt><dd>{{ showBytes(summary.baseline_bytes) }}</dd></div>
        <div><dt>免费 / 优惠下载</dt><dd>{{ showBytes(summary.free_bytes) }} / {{ showBytes(summary.discounted_bytes) }}</dd></div>
        <div><dt>已知完成量</dt><dd>{{ showBytes(summary.task_capacity.completed_bytes.bytes) }}</dd></div>
        <div><dt>上传成功率</dt><dd>{{ showRate(summary.upload_rate) }}</dd></div>
        <div><dt>秒传成功率</dt><dd>{{ showRate(summary.instant_rate) }}</dd></div>
      </dl>
      <section v-if="uploadCount" aria-label="文件上传结果分布" class="distribution">
        <div v-for="(label, key) in states" :key="key">
          <span>{{ label }}</span><meter :min="0" :max="uploadCount" :value="summary.upload[key] || 0" :aria-label="label" />
          <span>{{ summary.upload[key] || 0 }}</span>
        </div>
      </section>
      <p v-if="summary && uploadCount" class="muted">
        <span v-for="(label, value) in modes" :key="value">{{ label }} {{ summary.upload_modes[value] || 0 }}　</span>
      </p>
      <p class="muted">
        待 qB 观察 {{ summary.pending_qb }} 个任务 · 未归属上传结果 {{ overview.coverage.unassigned_upload_events }} 条 ·
        覆盖缺口 {{ overview.coverage.open_gaps }} 项 · 容量未知的计量区间 {{ summary.unknown_size_intervals }} 个
      </p>
      <details v-if="overview.coverage.gaps.length">
        <summary>查看覆盖缺口</summary>
        <ul><li v-for="gap in overview.coverage.gaps" :key="`${gap.source}-${gap.reason}`">{{ gap.source }} · {{ gap.reason }}</li></ul>
      </details>
      <p v-if="!overview.items.length">当前筛选没有已观察的下载任务。</p>
      <div v-else class="table-wrap">
        <table>
          <caption>下载任务</caption>
          <thead><tr><th>任务</th><th>下载器 / 站点</th><th>下载 / 上传</th><th>全种 / 选中 / 完成</th><th>文件</th></tr></thead>
          <tbody><tr v-for="task in overview.items" :key="task.id">
            <td>{{ task.title || task.info_hash }}<small>代次 {{ task.generation }}</small></td>
            <td>{{ task.downloader }} / {{ task.site_name || '未知' }}</td>
            <td>{{ downloadStates[task.status] || task.status }} / {{ taskUploads[task.upload_summary] }}</td>
            <td>{{ showBytes(task.total_bytes) }} / {{ showBytes(task.selected_bytes) }} / {{ showBytes(task.completed_bytes) }}</td>
            <td><button type="button" @click="select(task.id)">查看</button></td>
          </tr></tbody>
        </table>
      </div>
      <nav v-if="overview.total > pageSize" aria-label="下载任务分页">
        <button type="button" :disabled="page === 1 || loading" @click="page--">上一页</button>
        <span>{{ page }} / {{ Math.ceil(overview.total / pageSize) }}</span>
        <button type="button" :disabled="page * pageSize >= overview.total || loading" @click="page++">下一页</button>
      </nav>
    </template>
    <section v-if="selected !== null" class="detail" aria-label="任务文件" :aria-busy="detailLoading">
      <button type="button" @click="select(null)">关闭任务文件</button>
      <p v-if="detailError" role="alert">{{ detailError }} <button type="button" @click="loadDetail">重试</button></p>
      <p v-else-if="detailLoading && !detail" role="status">正在读取任务文件…</p>
      <p v-if="detail && !detail.total">暂无此任务的文件清单。</p>
      <div v-if="detail?.total" class="table-wrap">
        <table>
          <caption>{{ detail.task.title || detail.task.info_hash }} 的文件</caption>
          <thead><tr><th>文件</th><th>选中</th><th>容量</th><th>上传结果 / 方式</th></tr></thead>
          <tbody><tr v-for="file in detail.items" :key="file.file_key">
            <td>{{ file.name }}</td><td>{{ file.selected == null ? '未知' : file.selected ? '是' : '否' }}</td>
            <td>{{ showBytes(file.size) }}</td>
            <td>{{ states[file.upload_result] }} / {{ modes[file.upload_mode] || '方式未知' }}</td>
          </tr></tbody>
        </table>
      </div>
      <nav v-if="detail?.total > pageSize" aria-label="任务文件分页">
        <button type="button" :disabled="detailPage === 1 || detailLoading" @click="detailPage--">上一页</button>
        <span>{{ detailPage }} / {{ Math.ceil(detail.total / pageSize) }}</span>
        <button type="button" :disabled="detailPage * pageSize >= detail.total || detailLoading" @click="detailPage++">下一页</button>
      </nav>
    </section>
  </section>
</template>

<style scoped>
.page-switch { padding: .75rem 1rem 0; }
.pt115-page { display: grid; gap: 1rem; padding: 1rem; }
.filters, .summary { display: grid; grid-template-columns: repeat(auto-fit, minmax(9rem, 1fr)); gap: .75rem; align-items: end; }
label { display: grid; gap: .3rem; }
input, select, button { border: 1px solid currentColor; border-radius: .35rem; padding: .4rem .6rem; }
button:disabled { opacity: .5; }
.summary div { border: 1px solid rgba(var(--v-theme-on-surface), .2); border-radius: .55rem; padding: .7rem; }
.summary dd { font-weight: 600; overflow-wrap: anywhere; }
.muted, small { opacity: .75; }
.table-wrap { overflow-x: auto; }
table { width: 100%; text-align: left; border-collapse: collapse; }
caption { text-align: left; font-weight: 600; padding: .35rem 0; }
th, td { padding: .55rem; border-bottom: 1px solid rgba(var(--v-theme-on-surface), .2); overflow-wrap: anywhere; }
small { display: block; }
nav { display: flex; gap: .8rem; align-items: center; }
.distribution { display: grid; gap: .2rem; }
.distribution div { display: grid; grid-template-columns: 7rem minmax(5rem, 15rem) 2rem; gap: .4rem; align-items: center; }
meter { width: 100%; }
.detail { display: grid; gap: .7rem; align-items: start; justify-items: start; }
.detail .table-wrap { width: 100%; }
</style>
