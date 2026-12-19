<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import Feedback from './Feedback.vue'
import { failure, request } from './feedback.js'
import { DECISION_FILTERS, filterScreenedItems, formatUpgradeDelta } from './coreLoop.js'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const emit = defineEmits(['executed'])

const loading = ref(false)
const executing = ref(false)
const realWriteEnabled = ref(false)
const confirmLiveDialog = ref(false)
const feedback = ref(null)
const activeJob = ref(null)
const execJob = ref(null)
const decisionFilter = ref('')
const result = ref(null)
const selectedIds = ref([])

let pollTimer = null
let execPollTimer = null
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
const visibleActionableIds = computed(() => visibleItems.value
  .filter(row => row.decision === 'ADD' || row.decision === 'UPGRADE')
  .map(row => row.object_id))
const selectedTasks = computed(() => (result.value?.items || []).filter(
  row => selectedIds.value.includes(row.object_id) && (row.decision === 'ADD' || row.decision === 'UPGRADE'),
))
const selectedAddCount = computed(() => selectedTasks.value.filter(row => row.decision === 'ADD').length)
const selectedUpgradeCount = computed(() => selectedTasks.value.filter(row => row.decision === 'UPGRADE').length)

const allVisibleSelected = computed(() => (
  visibleActionableIds.value.length > 0
  && visibleActionableIds.value.every(id => selectedIds.value.includes(id))
))
const someVisibleSelected = computed(() => (
  visibleActionableIds.value.some(id => selectedIds.value.includes(id))
  && !allVisibleSelected.value
))

function selectAllVisible() {
  const next = new Set(selectedIds.value)
  for (const id of visibleActionableIds.value) next.add(id)
  selectedIds.value = Array.from(next)
}

function clearSelection() {
  selectedIds.value = []
}

function invertSelection() {
  const cur = new Set(selectedIds.value)
  for (const id of visibleActionableIds.value) {
    if (cur.has(id)) cur.delete(id)
    else cur.add(id)
  }
  selectedIds.value = Array.from(cur)
}

function toggleAllVisible() {
  if (allVisibleSelected.value) {
    const visibleSet = new Set(visibleActionableIds.value)
    selectedIds.value = selectedIds.value.filter(id => !visibleSet.has(id))
  } else {
    selectAllVisible()
  }
}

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

async function loadCoreConfigFlag() {
  try {
    const data = await request(props.api.get(`${base.value}/core/config`))
    realWriteEnabled.value = Boolean(data?.config?.real_115_write_enabled)
  } catch (_) {}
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

async function runExecute(live = false) {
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

function openLiveConfirm() {
  if (!realWriteEnabled.value || !selectedTasks.value.length) return
  confirmLiveDialog.value = true
}

function confirmLiveExecute() {
  confirmLiveDialog.value = false
  runExecute(true)
}

onMounted(async () => {
  await loadCoreConfigFlag()
  await restoreLatestJob()
})
onUnmounted(stopPolling)
</script>

<template>
  <v-card variant="outlined" class="pa-4">
    <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
      <div>
        <h2 class="text-h6">大包扫描与三态筛选</h2>
        <p class="text-body-2 text-medium-emphasis mb-0">
          后台异步递归扫描 115 资源大包，支持「沙箱演练（零磁盘/零云端写入）」与「真实执行（带二次确认与一键回滚）」。
        </p>
      </div>
      <div class="d-flex flex-wrap ga-2">
        <v-btn size="small" variant="tonal" prepend-icon="mdi-radar" :loading="loading" @click="runScreen">开始扫描筛选</v-btn>
        <v-btn
          size="small"
          color="secondary"
          variant="tonal"
          prepend-icon="mdi-play-box-outline"
          :disabled="!selectedTasks.length || loading || executing"
          :loading="executing && execJob?.status === 'running'"
          @click="runExecute(false)"
        >
          沙箱演练已选 ({{ selectedTasks.length }})
        </v-btn>
        <v-btn
          size="small"
          color="error"
          variant="flat"
          prepend-icon="mdi-rocket-launch-outline"
          :disabled="!realWriteEnabled || !selectedTasks.length || loading || executing"
          :loading="executing && execJob?.status === 'running'"
          :title="realWriteEnabled ? '对所选文件执行真实 115 移动、STRM 生成与 MP 刮削' : '请先在「4. 通用配置」中开启「启用真实 115 执行」开关并保存'"
          @click="openLiveConfirm"
        >
          真实执行已选 ({{ selectedTasks.length }})
        </v-btn>
      </div>
    </div>

    <div v-if="!realWriteEnabled" class="text-caption text-medium-emphasis mb-2">
      当前「启用真实 115 执行」开关未开启，「真实执行已选」按钮已禁用。如需真实移动 115 文件，请先在「4. 通用配置」开启并保存。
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

    <div v-if="executing && execJob" class="mb-3">
      <v-progress-linear indeterminate color="warning" class="mb-1" />
      <p class="text-caption text-medium-emphasis mb-0">{{ execJob.progress?.message || '后台正在执行选中任务（每 2 秒刷新进度）…' }}</p>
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

    <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
      <div class="d-flex flex-wrap ga-2">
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
      <div v-if="visibleActionableIds.length" class="d-flex flex-wrap align-center ga-1">
        <span class="text-caption text-medium-emphasis mr-1">批量勾选：</span>
        <v-btn size="x-small" variant="outlined" @click="selectAllVisible">全选</v-btn>
        <v-btn size="x-small" variant="outlined" @click="clearSelection">取消全选</v-btn>
        <v-btn size="x-small" variant="outlined" @click="invertSelection">反选</v-btn>
      </div>
    </div>

    <v-table v-if="visibleItems.length" density="compact">
      <thead>
        <tr>
          <th style="width: 48px">
            <input
              v-if="visibleActionableIds.length"
              type="checkbox"
              :checked="allVisibleSelected"
              :indeterminate.prop="someVisibleSelected"
              aria-label="全选或取消全选"
              @change="toggleAllVisible"
            />
          </th>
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

  <v-dialog v-model="confirmLiveDialog" max-width="560">
    <v-card>
      <v-card-title class="text-h6 text-error">确认开始真实 115 执行？</v-card-title>
      <v-card-text>
        <p class="text-body-2 mb-2">
          本次共选中 <strong>{{ selectedTasks.length }}</strong> 项（新增入库 {{ selectedAddCount }} 项，洗版替换 {{ selectedUpgradeCount }} 项）。
        </p>
        <p class="text-body-2 text-medium-emphasis mb-3">
          将对 115 云端执行真实移动与重命名（洗版旧文件仅移入暂存区绝不硬删），在本地生成 .strm 文件并触发 MP 刮削；执行后可在「3. 执行记录与回滚」一键逆序回滚并清理本地残留。
        </p>
        <v-list density="compact" class="bg-surface-variant rounded pa-2">
          <v-list-item
            v-for="task in selectedTasks.slice(0, 5)"
            :key="task.object_id"
            :title="task.name"
            :subtitle="`目标：${task.target?.target_path || ''}`"
          />
          <v-list-item
            v-if="selectedTasks.length > 5"
            :title="`…… 其余 ${selectedTasks.length - 5} 项`"
          />
        </v-list>
      </v-card-text>
      <v-card-actions class="justify-end ga-2 pa-3">
        <v-btn variant="text" @click="confirmLiveDialog = false">取消</v-btn>
        <v-btn color="error" variant="flat" @click="confirmLiveExecute">确认开始真实执行</v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>
