<script setup>
import { computed, onMounted, ref } from 'vue'
import { apiFor, failure } from './feedback.js'
import { pollPtJob } from './ptJobPoll.js'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const api = apiFor(props)
const url = path => `plugin/${props.pluginId}${path}`

const loading = ref(false)
const running = ref(false)
const savingMode = ref(false)
const verifyingId = ref('')
const confirmLiveDialog = ref(false)
const error = ref('')
const notice = ref('')
const jobMessage = ref('')

const phase = ref('local_temp')
const preview = ref({ items: [], eligible_count: 0, blocked_count: 0, total_candidates: 0, cleanup_enabled: false, cleanup_dry_run: true })
const runs = ref([])
const expandedIds = ref(new Set())

const isLiveMode = computed(() => Boolean(preview.value.cleanup_enabled && !preview.value.cleanup_dry_run))
const eligibleItems = computed(() => (preview.value.items || []).filter(i => i.eligible))
const blockedItems = computed(() => (preview.value.items || []).filter(i => !i.eligible))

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
    runs.value = rRes?.items || []
  } catch (err) {
    error.value = failure(err, '读取空间清理预检失败')
  } finally {
    loading.value = false
  }
}

async function switchSafetyMode(allowReal) {
  if (allowReal === isLiveMode.value) return
  savingMode.value = true
  error.value = ''
  notice.value = ''
  try {
    await api.post(url('/pt/config'), {
      cleanup_enabled: allowReal,
      cleanup_dry_run: !allowReal,
    }, { feedback: 'silent' })
    notice.value = allowReal ? '已切换为「允许真实清理」模式，请确认列表后再执行' : '已切换为「仅预览，不真删」安全模式'
    await loadAll()
  } catch (err) {
    error.value = failure(err, '切换清理模式失败')
  } finally {
    savingMode.value = false
  }
}

async function quickVerify(item) {
  verifyingId.value = item.pipeline_id
  error.value = ''
  notice.value = ''
  jobMessage.value = `正在核验「${item.title}」的 115 云端与 STRM 完整性…`
  try {
    const start = await api.post(
      url(`/pt/tasks/${encodeURIComponent(item.pipeline_id)}/verify`),
      { enable_ffprobe: true, sync_ledger: true, async_mode: true },
      { feedback: 'silent' },
    )
    const job = start?.job_id
      ? await pollPtJob(api, props.pluginId, start.job_id, p => { jobMessage.value = p?.message || '核验中…' })
      : { result: start, progress: {} }
    const res = job?.result || start || {}
    if (res?.circuit_broken) {
      error.value = `核验遇到 115 限流保护已暂停：${res.last_error || '请稍后再试'}`
    } else {
      notice.value = `「${item.title}」核验完成，已自动刷新可清理状态`
    }
    await loadAll()
  } catch (err) {
    error.value = failure(err, '快捷核验失败')
  } finally {
    verifyingId.value = ''
    jobMessage.value = ''
  }
}

async function runCleanup(isDryRun) {
  confirmLiveDialog.value = false
  running.value = true
  error.value = ''
  notice.value = ''
  jobMessage.value = isDryRun ? '正在演练预览可释放空间（不会删除任何文件）…' : '正在后台执行安全空间清理…'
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
    const label = isDryRun ? '模拟预览' : '真实清理'
    notice.value = `${label}完成：可清理 ${res?.eligible_count ?? 0} 项，暂不能清理 ${res?.blocked_count ?? 0} 项，预计/实际腾出硬盘空间 ${fmtBytes(res?.freed_bytes)}`
    await loadAll()
  } catch (err) {
    error.value = failure(err, '执行空间清理失败')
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

    <!-- 单一清晰模式切换 -->
    <v-card variant="outlined" rounded="lg" class="pa-3 mb-3">
      <div class="d-flex flex-wrap align-center justify-space-between ga-3">
        <div class="d-flex flex-wrap align-center ga-2">
          <strong class="text-body-1">运行模式：</strong>
          <v-btn
            :color="!isLiveMode ? 'success' : 'default'"
            :variant="!isLiveMode ? 'flat' : 'tonal'"
            rounded="pill"
            prepend-icon="mdi-shield-check-outline"
            class="pt115-pill-btn"
            :loading="savingMode"
            @click="switchSafetyMode(false)"
          >仅预览，不真删（推荐）</v-btn>
          <v-btn
            :color="isLiveMode ? 'error' : 'default'"
            :variant="isLiveMode ? 'flat' : 'tonal'"
            rounded="pill"
            prepend-icon="mdi-delete-alert-outline"
            class="pt115-pill-btn"
            :loading="savingMode"
            @click="switchSafetyMode(true)"
          >允许真实清理</v-btn>
        </div>
        <span class="pt115-meta-text text-medium-emphasis">
          {{ isLiveMode ? '已解锁真实删除，点下方红色按钮并二次确认后生效' : '当前为安全保护状态，绝不会删除任何本地文件或种子' }}
        </span>
      </div>
    </v-card>

    <!-- 清理对象切换与执行按钮 -->
    <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
      <div class="d-flex flex-wrap ga-2">
        <v-btn
          :color="phase === 'local_temp' ? 'primary' : 'default'"
          :variant="phase === 'local_temp' ? 'flat' : 'tonal'"
          rounded="pill"
          class="pt115-pill-btn"
          @click="switchPhase('local_temp')"
        >清理本地多余副本（不伤做种）</v-btn>
        <v-btn
          :color="phase === 'seeding_torrent' ? 'warning' : 'default'"
          :variant="phase === 'seeding_torrent' ? 'flat' : 'tonal'"
          rounded="pill"
          class="pt115-pill-btn"
          @click="switchPhase('seeding_torrent')"
        >清理满保种旧种子（腾空间）</v-btn>
      </div>
      <div class="d-flex flex-wrap ga-2">
        <v-btn color="primary" variant="flat" prepend-icon="mdi-eye-check-outline" class="pt115-action-btn" :loading="running" @click="runCleanup(true)">
          模拟预览空间
        </v-btn>
        <v-btn
          v-if="isLiveMode"
          color="error"
          variant="flat"
          prepend-icon="mdi-broom"
          class="pt115-action-btn"
          :disabled="eligibleItems.length === 0"
          :loading="running"
          @click="confirmLiveDialog = true"
        >真实清理可安全项 ({{ eligibleItems.length }})</v-btn>
        <v-btn variant="outlined" prepend-icon="mdi-refresh" class="pt115-action-btn" :loading="loading" @click="loadAll">刷新</v-btn>
      </div>
    </div>

    <!-- 分组 1：可安全清理 -->
    <v-card variant="outlined" rounded="lg" class="mb-3">
      <v-card-title class="d-flex align-center justify-space-between py-3 px-4">
        <span class="text-subtitle-1 font-weight-bold text-success">可安全清理</span>
        <v-chip size="small" color="success" variant="flat">{{ eligibleItems.length }} 项</v-chip>
      </v-card-title>
      <v-divider />
      <v-card-text v-if="!eligibleItems.length" class="text-center py-5 text-medium-emphasis">
        当前没有满足全部安全条件、可立刻清理的项目。
      </v-card-text>
      <div v-else class="pa-3 d-flex flex-column ga-2">
        <v-card v-for="item in eligibleItems" :key="item.pipeline_id" variant="tonal" color="success" rounded="lg" class="pa-3">
          <div class="d-flex flex-wrap align-center justify-space-between ga-2">
            <div class="d-flex flex-wrap align-center ga-2" style="min-width: 0;">
              <v-icon icon="mdi-check-circle" color="success" />
              <strong class="text-body-1 pt-wrap-text">{{ item.title }}</strong>
              <v-chip v-if="item.site_name" size="small" variant="outlined">{{ item.site_name }}</v-chip>
            </div>
            <v-btn size="small" variant="text" :prepend-icon="expandedIds.has(item.pipeline_id) ? 'mdi-chevron-up' : 'mdi-chevron-down'" @click="toggleExpand(item.pipeline_id)">
              技术详情
            </v-btn>
          </div>
          <div class="pt115-meta-text mt-1">{{ item.summary_reason }}</div>
          <v-expand-transition>
            <div v-if="expandedIds.has(item.pipeline_id)" class="mt-2 pt-2 d-flex flex-wrap ga-2" style="border-top: 1px solid rgba(var(--v-theme-on-surface), .12);">
              <v-chip v-for="g in item.gates" :key="g.key" size="small" color="success" variant="tonal">
                ✓ {{ g.label }}：{{ g.detail }}
              </v-chip>
            </div>
          </v-expand-transition>
        </v-card>
      </div>
    </v-card>

    <!-- 分组 2：暂不能清理 -->
    <v-card variant="outlined" rounded="lg" class="mb-3">
      <v-card-title class="d-flex align-center justify-space-between py-3 px-4">
        <span class="text-subtitle-1 font-weight-bold">暂不能清理（安全保护中）</span>
        <v-chip size="small" color="warning" variant="tonal">{{ blockedItems.length }} 项</v-chip>
      </v-card-title>
      <v-divider />
      <v-card-text v-if="!blockedItems.length" class="text-center py-5 text-medium-emphasis">
        暂无被安全规则拦截的项目。
      </v-card-text>
      <div v-else class="pa-3 d-flex flex-column ga-2">
        <v-card v-for="item in blockedItems" :key="item.pipeline_id" variant="outlined" rounded="lg" class="pa-3">
          <div class="d-flex flex-wrap align-center justify-space-between ga-2">
            <div style="min-width: 0; flex: 1;">
              <div class="d-flex flex-wrap align-center ga-2">
                <strong class="text-body-1 pt-wrap-text">{{ item.title }}</strong>
                <v-chip v-if="item.site_name" size="small" variant="tonal">{{ item.site_name }}</v-chip>
              </div>
              <div class="pt115-meta-text text-warning mt-1">
                原因：{{ item.summary_reason }}
              </div>
            </div>
            <div class="d-flex flex-wrap align-center ga-2">
              <v-btn
                v-if="item.quick_action === 'verify'"
                size="small"
                color="primary"
                variant="flat"
                prepend-icon="mdi-shield-check-outline"
                :loading="verifyingId === item.pipeline_id"
                @click="quickVerify(item)"
              >去核验</v-btn>
              <v-btn size="small" variant="text" :prepend-icon="expandedIds.has(item.pipeline_id) ? 'mdi-chevron-up' : 'mdi-chevron-down'" @click="toggleExpand(item.pipeline_id)">
                技术详情 ({{ item.passed_count }}/{{ item.total_gates }})
              </v-btn>
            </div>
          </div>
          <v-expand-transition>
            <div v-if="expandedIds.has(item.pipeline_id)" class="mt-2 pt-2 d-flex flex-wrap ga-2" style="border-top: 1px solid rgba(var(--v-theme-on-surface), .12);">
              <v-chip v-for="g in item.gates" :key="g.key" size="small" :color="g.passed ? 'success' : 'error'" variant="tonal">
                {{ g.passed ? '✓' : '✗' }} {{ g.label }}：{{ g.detail }}
              </v-chip>
            </div>
          </v-expand-transition>
        </v-card>
      </div>
    </v-card>

    <!-- 清理历史记录 -->
    <v-card variant="outlined" rounded="lg">
      <v-card-title class="py-3 px-4 text-subtitle-1 font-weight-bold">清理记录</v-card-title>
      <v-divider />
      <v-card-text v-if="!runs.length" class="text-center py-5 text-medium-emphasis">暂无清理记录。</v-card-text>
      <div v-else class="pa-3 d-flex flex-column ga-2">
        <v-card v-for="r in runs" :key="r.run_id" variant="outlined" rounded="lg" class="pa-3">
          <div class="d-flex flex-wrap align-center justify-space-between ga-2">
            <div class="d-flex flex-wrap align-center ga-2">
              <v-chip size="small" :color="r.mode === 'live' ? 'error' : 'info'" variant="flat">
                {{ r.mode === 'live' ? '真实清理' : '仅预览' }}
              </v-chip>
              <v-chip size="small" variant="tonal">
                {{ r.phase === 'seeding_torrent' ? '清理满保种旧种子' : '清理本地多余副本' }}
              </v-chip>
            </div>
            <div class="d-flex flex-wrap ga-3 pt115-meta-text">
              <span>可清 {{ r.eligible_count }} / 暂留 {{ r.blocked_count }}</span>
              <span>逻辑删除 <strong>{{ fmtBytes(r.logical_bytes) }}</strong></span>
              <span class="text-success">实际腾出 <strong>{{ fmtBytes(r.freed_bytes) }}</strong></span>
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
          即将清理 <strong>{{ eligibleItems.length }}</strong> 个已通过全部安全检查的项目（<strong>{{ phase === 'seeding_torrent' ? '删除满保种旧种子与本地做种文件' : '删除非做种的本地多余副本' }}</strong>）。
          115 云端影片与 STRM 文件均已核验一致，不会被删除。
        </v-card-text>
        <v-card-actions class="justify-end">
          <v-btn variant="text" @click="confirmLiveDialog = false">取消</v-btn>
          <v-btn color="error" variant="flat" @click="runCleanup(false)">确认真实清理</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </div>
</template>
