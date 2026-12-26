<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import Feedback from './Feedback.vue'
import { paginateRows } from './coreLoop.js'
import { failure, request } from './feedback.js'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const loading = ref(false)
const rolling = ref('')
const rollbackDialogRun = ref(null)
const feedback = ref(null)
const activeJob = ref(null)
const runs = ref([])
const runsPage = ref(1)
const stepPages = ref({})
const expandedRuns = ref({})
const pagedRuns = computed(() => paginateRows(runs.value, runsPage.value, 20))

function pagedStepsFor(run) {
  return paginateRows(run?.steps || [], stepPages.value[run.run_id] || 1, 50)
}
function setStepPage(runId, nextPage) {
  stepPages.value = { ...stepPages.value, [runId]: nextPage }
}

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
  if (status === 'failed') return { label: '失败', color: 'error' }
  if (status === 'cancelled') return { label: '已取消', color: 'warning' }
  if (status === 'interrupted') return { label: '已中断', color: 'warning' }
  return { label: status || '未知', color: 'default' }
}

function decisionMeta(decision) {
  const key = String(decision || '').toUpperCase()
  if (key === 'ADD') return { label: '新增入库', color: 'primary' }
  if (key === 'UPGRADE') return { label: '洗版替换', color: 'info' }
  if (key === 'KEEP_IN_PACKAGE') return { label: '留在原大包', color: 'default' }
  return { label: decision || '未知决策', color: 'default' }
}

function stepStatusMeta(status) {
  const key = String(status || '').toLowerCase()
  if (key === 'done' || key === 'completed') return { label: '已完成', color: 'success' }
  if (key === 'skipped_exists') return { label: '目标已存在·已入库', color: 'success' }
  if (key === 'source_missing') return { label: '源已缺失·已剔除', color: 'warning' }
  if (key === 'rolled_back') return { label: '已回滚', color: 'info' }
  if (key === 'pending_move' || key === 'pending') return { label: '待移动', color: 'warning' }
  if (key === 'running') return { label: '执行中', color: 'primary' }
  if (key === 'failed') return { label: '失败', color: 'error' }
  if (key === 'blocked') return { label: '探测拦截', color: 'warning' }
  if (key === 'skipped') return { label: '已跳过', color: 'default' }
  if (key === 'cancelled') return { label: '已取消', color: 'warning' }
  return { label: status || '未知状态', color: 'default' }
}

function modeMeta(mode) {
  if (mode === 'live') return { label: '真实执行', color: 'secondary', icon: 'mdi-rocket-launch-outline' }
  return { label: '沙箱模拟', color: 'secondary', icon: 'mdi-flask-outline' }
}

// 第二期展示层：批次标题人话化，run id 降为小字（不改任何字段用法）
function runTitle(run) {
  const stamp = Number(run.created_at) || Number(String(run.run_id || '').match(/^run-(\d+)-/)?.[1]) || 0
  const when = stamp ? new Date(stamp) : null
  const time = when && !Number.isNaN(when.getTime())
    ? `${when.getMonth() + 1}月${when.getDate()}日 ${String(when.getHours()).padStart(2, '0')}:${String(when.getMinutes()).padStart(2, '0')}`
    : '未知时间'
  const total = Number(run.total_steps ?? run.steps?.length ?? 0)
  return `${time} · ${modeMeta(run.mode).label} · ${total} 项`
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

function requestRollback(run) {
  rollbackDialogRun.value = run
}

async function confirmRollbackRun() {
  const run = rollbackDialogRun.value
  rollbackDialogRun.value = null
  if (!run?.run_id) return
  await rollbackRun(run.run_id)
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
      <h2 class="pt115-section-title">
        <span class="pt115-icon-badge pt115-icon-badge--pink"><v-icon size="16" icon="mdi-history" /></span>
        <span>执行记录与一键逆序回滚</span>
      </h2>
      <v-btn class="pt115-action-btn" variant="outlined" prepend-icon="mdi-refresh" :loading="loading" @click="loadRuns">刷新记录</v-btn>
    </div>

    <div class="pt115-kpi-grid mb-4">
      <v-card variant="tonal" rounded="lg" class="pa-3">
        <div class="pt115-kpi-label">总批次数</div>
        <div class="pt115-kpi-value">{{ runs.length }}</div>
      </v-card>
      <v-card variant="tonal" color="error" rounded="lg" class="pa-3">
        <div class="pt115-kpi-label">真实执行批次</div>
        <div class="pt115-kpi-value">{{ liveRunsCount }}</div>
      </v-card>
      <v-card variant="tonal" color="secondary" rounded="lg" class="pa-3">
        <div class="pt115-kpi-label">沙箱模拟批次</div>
        <div class="pt115-kpi-value">{{ dryRunsCount }}</div>
      </v-card>
      <v-card variant="tonal" color="success" rounded="lg" class="pa-3">
        <div class="pt115-kpi-label">累计完成步骤</div>
        <div class="pt115-kpi-value">{{ totalDoneSteps }}</div>
      </v-card>
    </div>

    <v-card v-if="activeJob && activeJob.status === 'running'" variant="tonal" color="primary" rounded="lg" class="pa-3 mb-3">
      <v-progress-linear indeterminate color="primary" rounded class="mb-1" />
      <p class="text-body-2 mb-0 pt115-wrap">{{ activeJob.progress?.message || '后台任务正在执行中（每 2 秒刷新进度）…' }}</p>
    </v-card>

    <Feedback v-if="feedback" :type="feedback.type" :text="feedback.text" class="mb-3" />

    <v-card v-if="loading && !runs.length" variant="tonal" rounded="lg" class="pa-5 pt115-stage-placeholder">
      <v-skeleton-loader type="list-item-two-line, list-item-two-line" class="bg-transparent" />
    </v-card>
    <div v-else-if="pagedRuns.items.length" class="d-flex flex-column ga-2">
      <v-card v-for="run in pagedRuns.items" :key="run.run_id" variant="outlined" rounded="lg" class="pa-3">
        <div class="d-flex flex-wrap align-center justify-space-between ga-2">
          <div class="d-flex flex-wrap align-center ga-2 cursor-pointer" @click="toggleRun(run.run_id)">
            <v-btn
              size="small"
              variant="text"
              density="compact"
              :icon="expandedRuns[run.run_id] ? 'mdi-chevron-down' : 'mdi-chevron-right'"
              @click.stop="toggleRun(run.run_id)"
            />
            <span class="d-flex flex-column">
              <strong class="text-subtitle-1">{{ runTitle(run) }}</strong>
              <small class="text-medium-emphasis">{{ run.run_id }}</small>
            </span>
            <v-chip size="small" :color="modeMeta(run.mode).color" variant="tonal" :prepend-icon="modeMeta(run.mode).icon">{{ modeMeta(run.mode).label }}</v-chip>
            <v-chip size="small" :color="statusMeta(run.status).color" variant="tonal">{{ statusMeta(run.status).label }}</v-chip>
            <span class="text-body-2 text-medium-emphasis">完成 {{ run.done_steps }} · 失败 {{ run.failed_steps }} · 回滚 {{ run.rolled_back_steps }}</span>
          </div>
          <div class="d-flex flex-wrap align-center ga-2">
            <v-btn
              v-if="run.steps?.length"
              class="pt115-pill-btn"
              variant="text"
              @click="toggleRun(run.run_id)"
            >
              {{ expandedRuns[run.run_id] ? '收起明细' : `展开明细 (${run.steps.length})` }}
            </v-btn>
          </div>
        </div>

        <div v-if="expandedRuns[run.run_id] && run.steps?.length" class="d-flex flex-column ga-2 mt-3 pt-3 border-t">
          <div
            v-if="run.done_steps > 0 && run.status !== 'rolled_back' && run.status !== 'running'"
            class="d-flex flex-wrap align-center justify-end ga-2 pb-1"
          >
            <v-btn
              size="small"
              color="error"
              variant="outlined"
              prepend-icon="mdi-undo-variant"
              :loading="rolling === run.run_id"
              @click="requestRollback(run)"
            >
              逆序回滚本批次
            </v-btn>
          </div>
          <v-card v-for="step in pagedStepsFor(run).items" :key="`${run.run_id}-${step.step_order}`" variant="tonal" rounded="lg" class="pa-3">
            <div class="d-flex flex-wrap align-center ga-2 mb-1">
              <v-chip size="small" variant="outlined">#{{ step.step_order }}</v-chip>
              <strong class="text-body-2">{{ step.work_key }}</strong>
              <v-chip size="small" :color="decisionMeta(step.decision).color" variant="tonal">{{ decisionMeta(step.decision).label }}</v-chip>
              <v-chip size="small" :color="stepStatusMeta(step.status).color" variant="tonal">{{ stepStatusMeta(step.status).label }}</v-chip>
            </div>
            <div class="pt115-path-text pt115-wrap"><strong>目标：</strong>{{ step.target_path }}</div>
            <div v-if="step.staging_path" class="pt115-path-text text-warning pt115-wrap"><strong>旧版暂存：</strong>{{ step.staging_path }}</div>
            <div v-if="step.strm_path" class="pt115-path-text text-medium-emphasis pt115-wrap">
              <strong>STRM：</strong>{{ step.strm_path }}（刮削：{{ step.scraped ? '已触发' : '否' }}）
            </div>
            <div v-if="step.error" class="pt115-path-text text-error pt115-wrap"><strong>错误：</strong>{{ step.error }}</div>
          </v-card>
          <div v-if="pagedStepsFor(run).totalPages > 1" class="pt115-list-pager">
            <span class="pt115-meta-text text-medium-emphasis">步骤第 {{ pagedStepsFor(run).page }} / {{ pagedStepsFor(run).totalPages }} 页（共 {{ pagedStepsFor(run).total }} 步）</span>
            <v-pagination
              :model-value="pagedStepsFor(run).page"
              :length="pagedStepsFor(run).totalPages"
              :total-visible="5"
              density="compact"
              @update:model-value="p => setStepPage(run.run_id, p)"
            />
          </div>
        </div>
      </v-card>
      <div v-if="pagedRuns.totalPages > 1" class="pt115-list-pager">
        <span class="pt115-meta-text text-medium-emphasis">第 {{ pagedRuns.page }} / {{ pagedRuns.totalPages }} 页（共 {{ pagedRuns.total }} 批次）</span>
        <v-pagination v-model="runsPage" :length="pagedRuns.totalPages" :total-visible="5" density="compact" />
      </div>
    </div>
    <v-card v-else variant="tonal" rounded="lg" class="pa-8 text-center pt115-stage-placeholder">
      <v-icon size="38" color="medium-emphasis" icon="mdi-history" class="mb-2" />
      <p class="text-body-1 text-medium-emphasis mb-0">暂无执行记录。</p>
    </v-card>

    <v-dialog :model-value="Boolean(rollbackDialogRun)" max-width="460" @update:model-value="v => { if (!v) rollbackDialogRun = null }">
      <v-card rounded="lg" class="pa-4">
        <div class="text-subtitle-1 font-weight-bold mb-2">确认逆序回滚本批次？</div>
        <p class="text-body-2 text-medium-emphasis mb-3">
          将逆序撤销批次「{{ rollbackDialogRun ? runTitle(rollbackDialogRun) : '' }}」（{{ rollbackDialogRun?.run_id }}）中已完成的
          <strong>{{ rollbackDialogRun?.done_steps || 0 }}</strong> 项变更，并恢复旧版文件与账本。此操作不可撤销，请确认继续。
        </p>
        <div class="d-flex justify-end ga-2">
          <v-btn variant="text" @click="rollbackDialogRun = null">取消</v-btn>
          <v-btn color="error" variant="flat" prepend-icon="mdi-undo-variant" @click="confirmRollbackRun">确认逆序回滚</v-btn>
        </div>
      </v-card>
    </v-dialog>
  </v-card>
</template>

<style scoped>
.pt115-kpi-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 10px;
}
.pt115-wrap {
  overflow-wrap: anywhere;
  word-break: break-word;
}
</style>
