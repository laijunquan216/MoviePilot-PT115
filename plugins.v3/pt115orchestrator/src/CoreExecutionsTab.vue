<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import Feedback from './Feedback.vue'
import { failure, request } from './feedback.js'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const loading = ref(false)
const rolling = ref('')
const feedback = ref(null)
const activeJob = ref(null)
const runs = ref([])

let pollTimer = null
const base = computed(() => `plugin/${props.pluginId}`)

function stopPolling() {
  if (pollTimer !== null) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

function statusMeta(status) {
  if (status === 'completed') return { label: '已完成', color: 'success' }
  if (status === 'partial') return { label: '部分完成', color: 'warning' }
  if (status === 'rolled_back') return { label: '已回滚', color: 'info' }
  if (status === 'running') return { label: '执行中', color: 'primary' }
  return { label: status || '未知', color: 'default' }
}

function modeMeta(mode) {
  if (mode === 'live') return { label: '真实执行', color: 'error' }
  return { label: '沙箱模拟（未动真实文件）', color: 'secondary' }
}

async function loadRuns() {
  loading.value = true
  try {
    const data = await request(props.api.get(`${base.value}/core/executions`))
    runs.value = Array.isArray(data.items) ? data.items : []
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '加载执行记录') }
  } finally {
    loading.value = false
  }
}

async function pollJob(jobId) {
  stopPolling()
  try {
    const job = await request(props.api.get(`${base.value}/core/jobs/${encodeURIComponent(jobId)}`))
    activeJob.value = job
    if (job.status === 'running') {
      pollTimer = setTimeout(() => pollJob(jobId), 2000)
      return
    }
    rolling.value = ''
    if (job.status === 'failed') {
      feedback.value = { type: 'error', text: `后台任务失败：${job.error || '未知错误'}` }
    } else if (job.kind === 'core_rollback') {
      const res = job.result || {}
      feedback.value = {
        type: 'success',
        text: `批次 ${res.run_id || ''} 已按逆序回滚 ${(res.reverted_work_keys || []).length} 项（真实 115 写入 = ${res.real_115_writes || 0}）`,
      }
    } else {
      feedback.value = { type: 'success', text: job.progress?.message || '后台执行任务已完成' }
    }
    await loadRuns()
  } catch (error) {
    rolling.value = ''
    stopPolling()
    feedback.value = { type: 'error', text: failure(error, '查询后台执行进度') }
  }
}

async function restoreRunningJobs() {
  for (const kind of ['core_execute', 'core_rollback']) {
    try {
      const data = await request(props.api.get(`${base.value}/core/jobs/latest`, { params: { kind } }))
      if (data?.job?.status === 'running') {
        activeJob.value = data.job
        pollTimer = setTimeout(() => pollJob(data.job.job_id), 2000)
        break
      }
    } catch (_) {}
  }
}

async function rollbackRun(runId) {
  rolling.value = runId
  feedback.value = null
  try {
    const job = await request(props.api.post(`${base.value}/core/executions/${runId}/rollback`, {}))
    activeJob.value = job
    if (job.status === 'running' && job.job_id) {
      pollTimer = setTimeout(() => pollJob(job.job_id), 2000)
    } else {
      rolling.value = ''
      const res = job.result || job
      feedback.value = {
        type: 'success',
        text: `批次 ${res.run_id || runId} 已按逆序回滚 ${(res.reverted_work_keys || []).length} 项（真实 115 写入 = ${res.real_115_writes || 0}）`,
      }
      await loadRuns()
    }
  } catch (error) {
    rolling.value = ''
    feedback.value = { type: 'error', text: failure(error, '逆序回滚批次') }
  }
}

defineExpose({ loadRuns })
onMounted(async () => {
  await loadRuns()
  await restoreRunningJobs()
})
onUnmounted(stopPolling)
</script>

<template>
  <v-card variant="outlined" class="pa-4">
    <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
      <div>
        <h2 class="text-h6">执行记录与一键逆序回滚</h2>
        <p class="text-body-2 text-medium-emphasis mb-0">区分「沙箱模拟（未动真实文件）」与「真实执行」，后台异步执行与回滚防止 60 秒反代超时。</p>
      </div>
      <v-btn size="small" variant="tonal" :loading="loading" @click="loadRuns">刷新记录</v-btn>
    </div>

    <div v-if="activeJob && activeJob.status === 'running'" class="mb-3">
      <v-progress-linear indeterminate color="primary" class="mb-1" />
      <p class="text-caption text-medium-emphasis mb-0">{{ activeJob.progress?.message || '后台任务正在执行中（每 2 秒刷新进度）…' }}</p>
    </div>

    <Feedback v-if="feedback" :type="feedback.type" :text="feedback.text" class="mb-3" />

    <div v-if="runs.length" class="d-flex flex-column ga-3">
      <v-card v-for="run in runs" :key="run.run_id" variant="tonal" class="pa-3">
        <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-2">
          <div class="d-flex flex-wrap align-center ga-2">
            <strong>{{ run.run_id }}</strong>
            <v-chip size="x-small" :color="modeMeta(run.mode).color" variant="flat">{{ modeMeta(run.mode).label }}</v-chip>
            <v-chip size="x-small" :color="statusMeta(run.status).color" variant="tonal">{{ statusMeta(run.status).label }}</v-chip>
            <span class="text-caption">完成 {{ run.done_steps }} / 失败 {{ run.failed_steps }} / 回滚 {{ run.rolled_back_steps }}</span>
          </div>
          <v-btn
            v-if="run.done_steps > 0"
            size="x-small"
            variant="outlined"
            :loading="rolling === run.run_id"
            @click="rollbackRun(run.run_id)"
          >
            逆序回滚本批次
          </v-btn>
        </div>
        <v-table v-if="run.steps?.length" density="compact">
          <thead>
            <tr>
              <th>#</th>
              <th>作品</th>
              <th>决策</th>
              <th>状态</th>
              <th>目标 / 暂存 / STRM</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="step in run.steps" :key="`${run.run_id}-${step.step_order}`">
              <td>{{ step.step_order }}</td>
              <td>{{ step.work_key }}</td>
              <td>{{ step.decision }}</td>
              <td>{{ step.status }}</td>
              <td class="text-caption">
                <div>目标：{{ step.target_path }}</div>
                <div v-if="step.staging_path">旧版暂存：{{ step.staging_path }}</div>
                <div v-if="step.strm_path">STRM：{{ step.strm_path }}（刮削={{ step.scraped ? '已触发' : '否' }}）</div>
                <div v-if="step.error" class="text-error">错误：{{ step.error }}</div>
              </td>
            </tr>
          </tbody>
        </v-table>
      </v-card>
    </div>
    <p v-else class="text-body-2 text-medium-emphasis mb-0">暂无执行记录。</p>
  </v-card>
</template>
