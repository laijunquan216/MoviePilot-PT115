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
const expandedRuns = ref({})

let pollTimer = null
const base = computed(() => `plugin/${props.pluginId}`)

const liveRunsCount = computed(() => runs.value.filter(r => r.mode === 'live').length)
const dryRunsCount = computed(() => runs.value.filter(r => r.mode !== 'live').length)
const totalDoneSteps = computed(() => runs.value.reduce((acc, r) => acc + Number(r.done_steps || 0), 0))

function toggleRun(runId) {
  expandedRuns.value = {
    ...expandedRuns.value,
    [runId]: !expandedRuns.value[runId],
  }
}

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
  <v-card rounded="lg" variant="outlined" class="pa-3 pa-sm-4">
    <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
      <div class="d-flex align-center ga-2">
        <v-avatar color="info" variant="tonal" size="36" rounded="lg">
          <v-icon icon="mdi-history" />
        </v-avatar>
        <div>
          <h2 class="text-subtitle-1 font-weight-bold mb-0">执行记录与一键逆序回滚</h2>
          <p class="text-caption text-medium-emphasis mb-0">默认折叠为单行批次摘要，点击可展开逐条明细，回滚自动清理本地 .strm、刮削文件与空目录。</p>
        </div>
      </div>
      <v-btn size="small" variant="tonal" prepend-icon="mdi-refresh" :loading="loading" @click="loadRuns">刷新记录</v-btn>
    </div>

    <div class="pt115-kpi-grid mb-3">
      <v-card variant="tonal" rounded="lg" class="pa-2 px-3">
        <div class="text-caption text-medium-emphasis">总批次数</div>
        <div class="text-h6 font-weight-bold">{{ runs.length }}</div>
      </v-card>
      <v-card variant="tonal" color="error" rounded="lg" class="pa-2 px-3">
        <div class="text-caption">真实执行批次</div>
        <div class="text-h6 font-weight-bold">{{ liveRunsCount }}</div>
      </v-card>
      <v-card variant="tonal" color="secondary" rounded="lg" class="pa-2 px-3">
        <div class="text-caption">沙箱模拟批次</div>
        <div class="text-h6 font-weight-bold">{{ dryRunsCount }}</div>
      </v-card>
      <v-card variant="tonal" color="success" rounded="lg" class="pa-2 px-3">
        <div class="text-caption">累计完成步骤</div>
        <div class="text-h6 font-weight-bold">{{ totalDoneSteps }}</div>
      </v-card>
    </div>

    <v-card v-if="activeJob && activeJob.status === 'running'" variant="tonal" color="primary" rounded="lg" class="pa-3 mb-3">
      <v-progress-linear indeterminate color="primary" rounded class="mb-1" />
      <p class="text-caption mb-0 pt115-wrap">{{ activeJob.progress?.message || '后台任务正在执行中（每 2 秒刷新进度）…' }}</p>
    </v-card>

    <Feedback v-if="feedback" :type="feedback.type" :text="feedback.text" class="mb-3" />

    <div v-if="runs.length" class="d-flex flex-column ga-2">
      <v-card v-for="run in runs" :key="run.run_id" variant="outlined" rounded="lg" class="pa-2 pa-sm-3">
        <div class="d-flex flex-wrap align-center justify-space-between ga-2">
          <div class="d-flex flex-wrap align-center ga-2 cursor-pointer" @click="toggleRun(run.run_id)">
            <v-btn
              size="x-small"
              variant="text"
              density="compact"
              :icon="expandedRuns[run.run_id] ? 'mdi-chevron-down' : 'mdi-chevron-right'"
              @click.stop="toggleRun(run.run_id)"
            />
            <strong class="text-body-2">{{ run.run_id }}</strong>
            <v-chip size="x-small" :color="modeMeta(run.mode).color" variant="flat">{{ modeMeta(run.mode).label }}</v-chip>
            <v-chip size="x-small" :color="statusMeta(run.status).color" variant="tonal">{{ statusMeta(run.status).label }}</v-chip>
            <span class="text-caption text-medium-emphasis">完成 {{ run.done_steps }} · 失败 {{ run.failed_steps }} · 回滚 {{ run.rolled_back_steps }}</span>
          </div>
          <div class="d-flex flex-wrap align-center ga-2">
            <v-btn
              v-if="run.steps?.length"
              size="x-small"
              variant="text"
              @click="toggleRun(run.run_id)"
            >
              {{ expandedRuns[run.run_id] ? '收起明细' : `展开明细 (${run.steps.length})` }}
            </v-btn>
            <v-btn
              v-if="run.done_steps > 0"
              size="x-small"
              color="warning"
              variant="tonal"
              prepend-icon="mdi-undo-variant"
              :loading="rolling === run.run_id"
              @click="rollbackRun(run.run_id)"
            >
              逆序回滚本批次
            </v-btn>
          </div>
        </div>

        <div v-if="expandedRuns[run.run_id] && run.steps?.length" class="d-flex flex-column ga-2 mt-3 pt-2 border-t">
          <v-card v-for="step in run.steps" :key="`${run.run_id}-${step.step_order}`" variant="tonal" rounded="lg" class="pa-2">
            <div class="d-flex flex-wrap align-center ga-2 mb-1">
              <v-chip size="x-small" variant="outlined">#{{ step.step_order }}</v-chip>
              <strong class="text-caption">{{ step.work_key }}</strong>
              <v-chip size="x-small" :color="step.decision === 'UPGRADE' ? 'info' : 'primary'" variant="tonal">{{ step.decision }}</v-chip>
              <v-chip size="x-small" :color="step.status === 'done' ? 'success' : step.status === 'rolled_back' ? 'info' : 'error'" variant="tonal">{{ step.status }}</v-chip>
            </div>
            <div class="text-caption pt115-wrap"><strong>目标：</strong>{{ step.target_path }}</div>
            <div v-if="step.staging_path" class="text-caption text-warning pt115-wrap"><strong>旧版暂存：</strong>{{ step.staging_path }}</div>
            <div v-if="step.strm_path" class="text-caption text-medium-emphasis pt115-wrap">
              <strong>STRM：</strong>{{ step.strm_path }}（刮削：{{ step.scraped ? '已触发' : '否' }}）
            </div>
            <div v-if="step.error" class="text-caption text-error pt115-wrap"><strong>错误：</strong>{{ step.error }}</div>
          </v-card>
        </div>
      </v-card>
    </div>
    <v-card v-else variant="tonal" rounded="lg" class="pa-6 text-center">
      <v-icon size="32" color="medium-emphasis" icon="mdi-history" class="mb-2" />
      <p class="text-body-2 text-medium-emphasis mb-0">暂无执行记录。</p>
    </v-card>
  </v-card>
</template>

<style scoped>
.pt115-kpi-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(135px, 1fr));
  gap: 8px;
}
.pt115-wrap {
  overflow-wrap: anywhere;
  word-break: break-word;
}
</style>
