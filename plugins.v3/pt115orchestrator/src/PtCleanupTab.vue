<script setup>
import { computed, onMounted, ref } from 'vue'
import { apiFor, failure } from './feedback.js'
import { pollPtJob } from './ptJobPoll.js'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const api = apiFor(props)
const url = path => `plugin/${props.pluginId}${path}`

const loading = ref(false)
const running = ref(false)
const savingSafety = ref(false)
const confirmLiveDialog = ref(false)
const error = ref('')
const notice = ref('')
const jobMessage = ref('')

const phase = ref('local_temp')
const preview = ref({ items: [], eligible_count: 0, blocked_count: 0, total_candidates: 0, cleanup_enabled: false, cleanup_dry_run: true })
const runs = ref([])
const expandedIds = ref(new Set())

const cleanupEnabled = ref(false)
const cleanupDryRun = ref(true)

const canLiveExecute = computed(() => Boolean(preview.value.cleanup_enabled && !preview.value.cleanup_dry_run))

function fmtBytes(n) {
  const val = Number(n || 0)
  if (!Number.isFinite(val) || val <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let i = 0
  let v = val
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1 }
  return `${v >= 100 ? v.toFixed(1) : v.toFixed(2)} ${units[i]}`
}

function toggleExpand(pid) {
  const next = new Set(expandedIds.value)
  if (next.has(pid)) next.delete(pid)
  else next.add(pid)
  expandedIds.value = next
}

async function loadAll() {
  loading.value = true
  error.value = ''
  try {
    const [pRes, rRes] = await Promise.all([
      api.get(url('/pt/cleanup/preview'), { params: { phase: phase.value }, feedback: 'silent' }),
      api.get(url('/pt/cleanup/runs'), { params: { limit: 20 }, feedback: 'silent' }),
    ])
    preview.value = pRes || { items: [], eligible_count: 0, blocked_count: 0, total_candidates: 0 }
    cleanupEnabled.value = Boolean(preview.value.cleanup_enabled)
    cleanupDryRun.value = preview.value.cleanup_dry_run !== false
    runs.value = rRes?.items || []
  } catch (err) {
    error.value = failure(err, '读取清理预检失败')
  } finally {
    loading.value = false
  }
}

async function saveSafetyMode() {
  savingSafety.value = true
  error.value = ''
  notice.value = ''
  try {
    await api.post(url('/pt/config'), {
      cleanup_enabled: cleanupEnabled.value,
      cleanup_dry_run: cleanupDryRun.value,
    }, { feedback: 'silent' })
    notice.value = canLiveExecute.value ? '已更新清理开关' : '清理安全保护模式已更新'
    await loadAll()
  } catch (err) {
    error.value = failure(err, '保存清理保护开关失败')
  } finally {
    savingSafety.value = false
  }
}

async function runCleanup(isDryRun) {
  confirmLiveDialog.value = false
  running.value = true
  error.value = ''
  notice.value = ''
  jobMessage.value = isDryRun ? '正在后台执行 Dry-Run 模拟演练…' : '正在后台执行受控清理…'
  try {
    const start = await api.post(url('/pt/cleanup/run'), {
      phase: phase.value,
      dry_run: isDryRun,
      async_mode: true,
    }, { feedback: 'silent' })
    const job = start?.job_id
      ? await pollPtJob(api, props.pluginId, start.job_id, p => { jobMessage.value = p?.message || '清理任务执行中…' })
      : { result: start, progress: {} }
    const res = job?.result || start || {}
    const label = isDryRun ? 'Dry-Run 模拟演练' : '真实清理执行'
    notice.value = `${label}完成：符合条件 ${res?.eligible_count ?? 0} 项，阻断 ${res?.blocked_count ?? 0} 项，逻辑删除 ${fmtBytes(res?.logical_bytes)}，实际释放磁盘 ${fmtBytes(res?.freed_bytes)}`
    await loadAll()
  } catch (err) {
    error.value = failure(err, '执行清理失败')
  } finally {
    running.value = false
    jobMessage.value = ''
  }
}

function switchPhase(val) {
  if (phase.value === val) return
  phase.value = val
  loadAll()
}

onMounted(loadAll)
</script>

<template>
  <div class="pt-cleanup-root pt-card-root">
    <v-alert v-if="error" type="error" variant="tonal" closable class="mb-3" @click:close="error = ''">{{ error }}</v-alert>
    <v-alert v-if="notice" type="success" variant="tonal" closable class="mb-3" @click:close="notice = ''">{{ notice }}</v-alert>
    <v-alert v-if="jobMessage" type="info" variant="tonal" class="mb-3">
      <div class="d-flex align-center ga-2">
        <v-progress-circular indeterminate size="18" width="2" color="primary" />
        <span class="pt-wrap-text">{{ jobMessage }}</span>
      </div>
    </v-alert>

    <!-- 安全模式保护横幅 -->
    <v-card variant="outlined" rounded="lg" class="pa-3 mb-3">
      <div class="d-flex flex-wrap align-center justify-space-between ga-3">
        <div class="d-flex flex-wrap align-center ga-3">
          <v-chip :color="canLiveExecute ? 'error' : 'success'" variant="flat" prepend-icon="mdi-shield-lock-outline">
            {{ canLiveExecute ? '真实删除已解锁（谨慎操作）' : '安全保护中：仅允许 Dry-Run 演练' }}
          </v-chip>
          <v-switch v-model="cleanupEnabled" label="启用自动/受控清理" color="warning" hide-details density="compact" />
          <v-switch v-model="cleanupDryRun" label="强制 Dry-Run 保护" color="primary" hide-details density="compact" />
        </div>
        <v-btn color="primary" variant="tonal" class="pt115-action-btn" :loading="savingSafety" @click="saveSafetyMode">
          保存安全开关
        </v-btn>
      </div>
    </v-card>

    <!-- 阶段切换与执行按钮 -->
    <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
      <div class="d-flex flex-wrap ga-2">
        <v-btn
          :color="phase === 'local_temp' ? 'primary' : 'default'"
          :variant="phase === 'local_temp' ? 'flat' : 'tonal'"
          rounded="pill"
          class="pt115-pill-btn"
          @click="switchPhase('local_temp')"
        >阶段 A：清理非做种临时副本</v-btn>
        <v-btn
          :color="phase === 'seeding_torrent' ? 'warning' : 'default'"
          :variant="phase === 'seeding_torrent' ? 'flat' : 'tonal'"
          rounded="pill"
          class="pt115-pill-btn"
          @click="switchPhase('seeding_torrent')"
        >阶段 B：保种达标受控删种</v-btn>
      </div>
      <div class="d-flex flex-wrap ga-2">
        <v-btn color="primary" variant="flat" prepend-icon="mdi-flask-outline" class="pt115-action-btn" :loading="running" @click="runCleanup(true)">
          Dry-Run 模拟演练
        </v-btn>
        <v-btn
          color="error"
          variant="flat"
          prepend-icon="mdi-delete-alert-outline"
          class="pt115-action-btn"
          :disabled="!canLiveExecute || preview.eligible_count === 0"
          :loading="running"
          @click="confirmLiveDialog = true"
        >真实执行清理 ({{ preview.eligible_count || 0 }})</v-btn>
        <v-btn variant="outlined" prepend-icon="mdi-refresh" class="pt115-action-btn" :loading="loading" @click="loadAll">刷新预检</v-btn>
      </div>
    </div>

    <!-- 13 项安全硬门禁逐任务评估 -->
    <v-card variant="outlined" rounded="lg" class="mb-3">
      <v-card-title class="d-flex align-center justify-space-between py-3 px-4">
        <span class="text-subtitle-1 font-weight-bold">13 项安全硬门禁预检结果</span>
        <div class="d-flex ga-2">
          <v-chip size="small" color="success" variant="tonal">通过 {{ preview.eligible_count || 0 }}</v-chip>
          <v-chip size="small" color="warning" variant="tonal">阻断 {{ preview.blocked_count || 0 }}</v-chip>
        </div>
      </v-card-title>
      <v-divider />
      <v-card-text v-if="!(preview.items || []).length" class="text-center py-6 text-medium-emphasis">
        当前无待清理评估的已上传/已校验任务。
      </v-card-text>
      <div v-else class="pa-3 d-flex flex-column ga-2">
        <v-card v-for="item in preview.items" :key="item.pipeline_id" variant="tonal" rounded="lg" class="pa-3">
          <div class="d-flex flex-wrap align-center justify-space-between ga-2">
            <div class="d-flex flex-wrap align-center ga-2">
              <v-chip :color="item.eligible ? 'success' : 'error'" size="small" variant="flat">
                {{ item.eligible ? '13/13 全部通过' : `${item.passed_count}/${item.total_gates} 已阻断` }}
              </v-chip>
              <strong class="text-body-1 pt-wrap-text">{{ item.title }}</strong>
              <v-chip v-if="item.site_name" size="small" variant="outlined">{{ item.site_name }}</v-chip>
            </div>
            <v-btn size="small" variant="text" :prepend-icon="expandedIds.has(item.pipeline_id) ? 'mdi-chevron-up' : 'mdi-chevron-down'" @click="toggleExpand(item.pipeline_id)">
              13 项门禁详情
            </v-btn>
          </div>
          <div v-if="!item.eligible && item.blocked_reasons?.length" class="pt115-meta-text text-error mt-1">
            阻断项：{{ item.blocked_reasons.slice(0, 4).join('；') }}<span v-if="item.blocked_reasons.length > 4"> 等 {{ item.blocked_reasons.length }} 项</span>
          </div>
          <v-expand-transition>
            <div v-if="expandedIds.has(item.pipeline_id)" class="mt-2 pt-2 d-flex flex-wrap ga-2" style="border-top: 1px solid rgba(var(--v-theme-on-surface), .12);">
              <v-chip
                v-for="g in item.gates"
                :key="g.key"
                size="small"
                :color="g.passed ? 'success' : 'error'"
                variant="tonal"
              >
                {{ g.passed ? '✓' : '✗' }} {{ g.label }}：{{ g.detail }}
              </v-chip>
            </div>
          </v-expand-transition>
        </v-card>
      </div>
    </v-card>

    <!-- 清理审计记录 -->
    <v-card variant="outlined" rounded="lg">
      <v-card-title class="py-3 px-4 text-subtitle-1 font-weight-bold">清理演练与执行审计记录（区分逻辑删除与实际释放）</v-card-title>
      <v-divider />
      <v-card-text v-if="!runs.length" class="text-center py-6 text-medium-emphasis">暂无清理审计记录。</v-card-text>
      <div v-else class="pa-3 d-flex flex-column ga-2">
        <v-card v-for="r in runs" :key="r.run_id" variant="outlined" rounded="lg" class="pa-3">
          <div class="d-flex flex-wrap align-center justify-space-between ga-2">
            <div class="d-flex flex-wrap align-center ga-2">
              <v-chip size="small" :color="r.mode === 'live' ? 'error' : 'info'" variant="flat">
                {{ r.mode === 'live' ? '真实执行' : 'Dry-Run 模拟' }}
              </v-chip>
              <v-chip size="small" variant="tonal">
                {{ r.phase === 'seeding_torrent' ? '阶段 B：删种' : '阶段 A：删临时副本' }}
              </v-chip>
              <strong class="text-body-2">{{ r.run_id }}</strong>
            </div>
            <div class="d-flex flex-wrap ga-3 pt115-meta-text">
              <span>通过 {{ r.eligible_count }} / 阻断 {{ r.blocked_count }}</span>
              <span>逻辑删除 <strong>{{ fmtBytes(r.logical_bytes) }}</strong></span>
              <span class="text-success">实际释放 <strong>{{ fmtBytes(r.freed_bytes) }}</strong></span>
            </div>
          </div>
        </v-card>
      </div>
    </v-card>

    <!-- 二次确认对话框 -->
    <v-dialog v-model="confirmLiveDialog" max-width="480">
      <v-card rounded="lg">
        <v-card-title class="text-error font-weight-bold">确认执行真实清理？</v-card-title>
        <v-card-text>
          即将对通过全部 13 项安全门禁的 <strong>{{ preview.eligible_count }}</strong> 个任务执行
          <strong>{{ phase === 'seeding_torrent' ? '阶段 B（删除 qB 种子与做种文件）' : '阶段 A（删除非做种本地临时副本）' }}</strong>。
          此操作不可逆，但 115 云端文件与 STRM 均已核验一致且不会受影响。
        </v-card-text>
        <v-card-actions class="justify-end">
          <v-btn variant="text" @click="confirmLiveDialog = false">取消</v-btn>
          <v-btn color="error" variant="flat" @click="runCleanup(false)">确认真实执行</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </div>
</template>
