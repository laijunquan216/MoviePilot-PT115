<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import Feedback from './Feedback.vue'
import { failure, request } from './feedback.js'
import { DECISION_FILTERS, filterScreenedItems, formatUpgradeDelta } from './coreLoop.js'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const emit = defineEmits(['executed'])

const loading = ref(false)
const executing = ref(false)
const feedback = ref(null)
const activeJob = ref(null)
const decisionFilter = ref('')
const result = ref(null)
const selectedIds = ref([])

let pollTimer = null
let execPollTimer = null
const execJob = ref(null)
const base = computed(() => `plugin/${props.pluginId}`)
const jobProgress = computed(() => activeJob.value?.progress || {})
const jobStatusLabel = computed(() => {
  const status = activeJob.value?.status
  if (status === 'running') return '后台运行中'
  if (status === 'done') return '已完成'
  if (status === 'failed') return '执行失败'
  if (status === 'cancelled') return '已取消'
  return ''
})

const visibleItems = computed(() => filterScreenedItems(result.value?.items || [], decisionFilter.value))
const selectedTasks = computed(() => (result.value?.items || []).filter(
  row => selectedIds.value.includes(row.object_id) && (row.decision === 'ADD' || row.decision === 'UPGRADE'),
))

function stopPolling() {
  if (pollTimer !== null) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
  if (execPollTimer !== null) {
    clearTimeout(execPollTimer)
    execPollTimer = null
  }
}

function applyFinishedJob(job, { silentSuccess = false } = {}) {
  loading.value = false
  stopPolling()
  if (!job) return
  if (job.status === 'failed') {
    feedback.value = { type: 'error', text: `大包扫描筛选失败：${job.error || '未知错误'}` }
    return
  }
  if (job.status === 'cancelled') {
    feedback.value = { type: 'warning', text: job.error || '大包扫描筛选任务已取消' }
    return
  }
  if (job.result) {
    result.value = job.result
    selectedIds.value = (job.result.items || [])
      .filter(row => row.decision === 'ADD' || row.decision === 'UPGRADE')
      .map(row => row.object_id)
    const scan = job.result.scan || {}
    if (Number(job.result.summary?.total || 0) === 0) {
      feedback.value = {
        type: 'warning',
        text: scan.reason || `已扫描 ${scan.scanned_dirs || 0} 个目录、发现 ${scan.video_files || 0} 个视频，暂无可筛选项目。`,
      }
    } else if (!silentSuccess) {
      feedback.value = {
        type: 'success',
        text: `实时扫描完成：已扫 ${scan.scanned_dirs || 0} 个目录、发现 ${scan.video_files || 0} 个视频，新增 ${job.result.summary.add}、洗版 ${job.result.summary.upgrade}、留在原大包 ${job.result.summary.keep_in_package}。`,
      }
    }
  }
}

async function pollJob(jobId) {
  stopPolling()
  try {
    const job = await request(props.api.get(`${base.value}/core/jobs/${encodeURIComponent(jobId)}`))
    activeJob.value = job
    if (job.status === 'running') {
      loading.value = true
      pollTimer = setTimeout(() => pollJob(jobId), 2000)
      return
    }
    applyFinishedJob(job)
  } catch (error) {
    loading.value = false
    stopPolling()
    feedback.value = { type: 'error', text: failure(error, '查询大包扫描筛选进度') }
  }
}

async function restoreLatestJob() {
  try {
    const data = await request(props.api.get(`${base.value}/core/jobs/latest`, { params: { kind: 'package_screen' } }))
    const latestJob = data?.job || null
    const doneJob = data?.latest_done_job || (latestJob?.status === 'done' ? latestJob : null)
    if (doneJob?.result) {
      applyFinishedJob(doneJob, { silentSuccess: true })
    }
    if (!latestJob) return
    activeJob.value = latestJob
    if (latestJob.status === 'running') {
      loading.value = true
      pollTimer = setTimeout(() => pollJob(latestJob.job_id), 2000)
    } else if (latestJob.status === 'failed') {
      feedback.value = { type: 'error', text: `上次大包扫描筛选失败：${latestJob.error || '未知错误'}` }
    } else if (latestJob.status === 'cancelled') {
      feedback.value = { type: 'warning', text: latestJob.error || '上次大包扫描筛选任务已取消' }
    }
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '恢复大包扫描任务状态') }
  }
}

async function runScreen() {
  loading.value = true
  feedback.value = null
  try {
    const job = await request(props.api.post(`${base.value}/core/screen`, {}))
    activeJob.value = job
    if (job.already_running) {
      feedback.value = { type: 'info', text: '已有大包扫描筛选任务在后台运行，已自动续接实时进度。' }
    }
    if (job.status === 'running' && job.job_id) {
      pollTimer = setTimeout(() => pollJob(job.job_id), 2000)
    } else {
      applyFinishedJob(job)
    }
  } catch (error) {
    loading.value = false
    feedback.value = { type: 'error', text: failure(error, '启动大包三态筛选') }
  }
}

async function pollExecJob(jobId) {
  if (execPollTimer !== null) {
    clearTimeout(execPollTimer)
    execPollTimer = null
  }
  try {
    const job = await request(props.api.get(`${base.value}/core/jobs/${encodeURIComponent(jobId)}`))
    execJob.value = job
    if (job.status === 'running') {
      executing.value = true
      execPollTimer = setTimeout(() => pollExecJob(jobId), 2000)
      return
    }
    executing.value = false
    if (job.status === 'failed') {
      feedback.value = { type: 'error', text: `执行失败：${job.error || '未知错误'}` }
      return
    }
    const res = job.result || {}
    const modeText = res.mode === 'live' ? '真实执行' : '沙箱模拟（未动真实文件）'
    feedback.value = {
      type: 'success',
      text: `${modeText}批次 ${res.run_id || ''} 完成（完成 ${res.counts?.done || 0} / 失败 ${res.counts?.failed || 0}，真实 115 写入 = ${res.real_115_writes || 0}）`,
    }
    emit('executed', res)
  } catch (error) {
    executing.value = false
    feedback.value = { type: 'error', text: failure(error, '查询执行任务进度') }
  }
}

async function runDryExecute(live = false) {
  if (!selectedTasks.value.length) return
  const isLive = live === true
  executing.value = true
  feedback.value = null
  try {
    const job = await request(props.api.post(`${base.value}/core/execute`, {
      tasks: selectedTasks.value,
      live: isLive,
      dry_run: !isLive,
    }))
    execJob.value = job
    if (job.status === 'running' && job.job_id) {
      execPollTimer = setTimeout(() => pollExecJob(job.job_id), 2000)
    } else {
      executing.value = false
      const res = job.result || job
      feedback.value = {
        type: 'success',
        text: `批次 ${res.run_id || ''} 完成（完成 ${res.counts?.done || 0}，真实 115 写入 = ${res.real_115_writes || 0}）`,
      }
      emit('executed', res)
    }
  } catch (error) {
    executing.value = false
    feedback.value = { type: 'error', text: failure(error, isLive ? '启动真实执行' : '启动沙箱模拟执行') }
  }
}

onMounted(restoreLatestJob)
onUnmounted(stopPolling)
</script>

<template>
  <v-card variant="outlined" class="pa-4">
    <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
      <div>
        <h2 class="text-h6">大包扫描与三态筛选</h2>
        <p class="text-body-2 text-medium-emphasis mb-0">
          后台异步递归扫描配置的 115 资源大包目录（不受 60 秒反代超时限制），切页或刷新自动恢复进度与最新结果。
        </p>
      </div>
      <div class="d-flex ga-2">
        <v-btn size="small" variant="tonal" prepend-icon="mdi-radar" :loading="loading" @click="runScreen">开始扫描筛选</v-btn>
        <v-btn size="small" color="primary" :disabled="!selectedTasks.length || loading" :loading="executing" @click="runDryExecute(false)">
          沙箱演练已选 ({{ selectedTasks.length }})
        </v-btn>
      </div>
    </div>

    <div v-if="activeJob && (loading || activeJob.status === 'running')" class="mb-3">
      <v-progress-linear indeterminate color="primary" class="mb-2" />
      <div class="d-flex flex-wrap align-center ga-2 mb-1">
        <v-chip size="x-small" color="primary" variant="tonal">{{ jobStatusLabel }}</v-chip>
        <v-chip size="x-small" variant="outlined">已扫目录 {{ jobProgress.scanned_dirs || 0 }}</v-chip>
        <v-chip size="x-small" variant="outlined">发现视频 {{ jobProgress.video_files || 0 }}</v-chip>
        <v-chip size="x-small" variant="outlined">已识别 {{ jobProgress.recognized || 0 }}</v-chip>
      </div>
      <p class="text-caption text-medium-emphasis mb-0">{{ jobProgress.message || '后台正在递归扫描 115 大包目录并匹配优先级规则组（每 2 秒刷新进度）…' }}</p>
    </div>

    <Feedback v-if="feedback" :type="feedback.type" :text="feedback.text" class="mb-3" />

    <div v-if="result" class="d-flex flex-wrap ga-2 mb-3">
      <v-chip v-if="result.scan" size="small" variant="outlined">已扫目录 {{ result.scan.scanned_dirs || 0 }}</v-chip>
      <v-chip v-if="result.scan" size="small" variant="outlined">视频数 {{ result.scan.video_files || 0 }}</v-chip>
      <v-chip size="small" variant="tonal">总计 {{ result.summary.total }}</v-chip>
      <v-chip size="small" color="success" variant="tonal">新增入库 {{ result.summary.add }}</v-chip>
      <v-chip size="small" color="info" variant="tonal">洗版替换 {{ result.summary.upgrade }}</v-chip>
      <v-chip size="small" variant="outlined">留在原大包 {{ result.summary.keep_in_package }}</v-chip>
    </div>

    <div class="d-flex flex-wrap ga-2 mb-3">
      <v-btn
        v-for="opt in DECISION_FILTERS"
        :key="opt.value || 'all'"
        size="x-small"
        :variant="decisionFilter === opt.value ? 'flat' : 'outlined'"
        @click="decisionFilter = opt.value"
      >
        {{ opt.label }}
      </v-btn>
    </div>

    <v-table v-if="visibleItems.length" density="compact">
      <thead>
        <tr>
          <th>选中</th>
          <th>文件</th>
          <th>三态判定</th>
          <th>档位对比</th>
          <th>决策说明 / 目标路径</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="item in visibleItems" :key="item.object_id">
          <td>
            <input
              v-if="item.decision === 'ADD' || item.decision === 'UPGRADE'"
              v-model="selectedIds"
              type="checkbox"
              :value="item.object_id"
            />
          </td>
          <td class="text-body-2">{{ item.name }}</td>
          <td><v-chip size="x-small" variant="tonal">{{ item.decision_label }}</v-chip></td>
          <td>{{ formatUpgradeDelta(item) }}</td>
          <td>
            <div class="text-body-2">{{ item.reason }}</div>
            <div v-if="item.target?.target_path" class="text-caption text-medium-emphasis">目标：{{ item.target.target_path }}</div>
            <div v-if="item.staging_path" class="text-caption text-medium-emphasis">旧版暂存：{{ item.staging_path }}</div>
          </td>
        </tr>
      </tbody>
    </v-table>
    <p v-else class="text-body-2 text-medium-emphasis mb-0">点击「开始扫描筛选」查看大包内各文件的三态判定结果。</p>
  </v-card>
</template>
