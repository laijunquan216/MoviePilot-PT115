<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { apiFor, failure } from './feedback.js'
import { pollPtJob } from './ptJobPoll.js'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const api = apiFor(props)
const url = path => `plugin/${props.pluginId}${path}`

const loading = ref(false)
const syncing = ref(false)
const batchVerifying = ref(false)
const verifyingId = ref('')
const retryingId = ref('')
const retransferringId = ref('')
const dismissingId = ref('')
const batchDismissing = ref(false)
const error = ref('')
const notice = ref('')
const jobMessage = ref('')
let noticeTimer = null

watch(notice, value => {
  if (noticeTimer) {
    clearTimeout(noticeTimer)
    noticeTimer = null
  }
  if (value) {
    noticeTimer = setTimeout(() => {
      notice.value = ''
      noticeTimer = null
    }, 5000)
  }
})

onBeforeUnmount(() => {
  if (noticeTimer) {
    clearTimeout(noticeTimer)
    noticeTimer = null
  }
})

const activeGroup = ref('all')
const searchText = ref('')
const page = ref(1)
const pageSize = 20
const enableFfprobe = ref(false)
const expandedIds = ref(new Set())

const data = ref({
  items: [],
  total: 0,
  total_pages: 0,
  group_counts: { all: 0, in_progress: 0, pending_verify: 0, done_seeding: 0, abnormal: 0 },
})

const groupTabs = [
  { key: 'all', label: '全部', color: 'primary' },
  { key: 'in_progress', label: '进行中', color: 'info' },
  { key: 'pending_verify', label: '待核验', color: 'warning' },
  { key: 'done_seeding', label: '保种中 · 已完成', color: 'success' },
  { key: 'abnormal', label: '有异常', color: 'error' },
]

const groupBadgeMap = {
  in_progress: ['进行中', 'info'],
  pending_verify: ['待核验', 'warning'],
  done_seeding: ['保种中 · 已完成', 'success'],
  abnormal: ['有异常', 'error'],
}

const groupCounts = computed(() => data.value?.group_counts || {})
const inProgressBreakdown = computed(() => {
  const raw = data.value?.in_progress_breakdown || {}
  const labels = {
    DOWNLOADING: '下载中',
    DOWNLOADED: '已下载待整理/传115',
    TRANSFERRED: '已整理待传115',
    UPLOADING: '上传115中',
    SUBSCRIBED: '已订阅',
  }
  return Object.entries(raw)
    .filter(([, cnt]) => Number(cnt) > 0)
    .map(([st, cnt]) => `${labels[st] || st} ${cnt}`)
})
const items = computed(() => data.value?.items || [])

function fmtBytes(n) {
  const val = Number(n || 0)
  if (!Number.isFinite(val) || val <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let i = 0
  let v = val
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1 }
  return `${v >= 100 ? v.toFixed(1) : v.toFixed(2)} ${units[i]}`
}

// 第二期展示层：异常文案中的原始字节数格式化为 GB
function formatFriendlyError(text) {
  return String(text || '').replace(/\d{7,}/g, digits => fmtBytes(Number(digits)))
}

function stepColor(st) {
  if (st === 'done') return 'success'
  if (st === 'active') return 'primary'
  if (st === 'error') return 'error'
  return 'grey'
}

function stepIcon(st) {
  if (st === 'done') return 'mdi-check-circle'
  if (st === 'active') return 'mdi-progress-clock'
  if (st === 'error') return 'mdi-alert-circle'
  return 'mdi-circle-outline'
}

function toggleExpand(pid) {
  const next = new Set(expandedIds.value)
  if (next.has(pid)) next.delete(pid)
  else next.add(pid)
  expandedIds.value = next
}

async function loadTasks() {
  loading.value = true
  error.value = ''
  try {
    const res = await api.get(url('/pt/tasks'), {
      params: {
        group: activeGroup.value === 'all' ? '' : activeGroup.value,
        search: searchText.value.trim(),
        page: page.value,
        page_size: pageSize,
      },
      feedback: 'silent',
    })
    data.value = res || {
      items: [], total: 0, total_pages: 0,
      group_counts: { all: 0, in_progress: 0, pending_verify: 0, done_seeding: 0, abnormal: 0 },
    }
  } catch (err) {
    error.value = failure(err, '读取任务进度失败')
  } finally {
    loading.value = false
  }
}

async function syncState() {
  syncing.value = true
  error.value = ''
  notice.value = ''
  try {
    const res = await api.post(url('/pt/tasks/sync'), {}, { feedback: 'silent' })
    notice.value = `已同步最新任务进度：共 ${res?.synced_tasks ?? 0} 个任务`
    await loadTasks()
  } catch (err) {
    error.value = failure(err, '同步任务进度失败')
  } finally {
    syncing.value = false
  }
}

async function verifyOne(item) {
  verifyingId.value = item.pipeline_id
  error.value = ''
  notice.value = ''
  jobMessage.value = enableFfprobe.value ? '正在后台抽检视频画质…' : ''
  try {
    const start = await api.post(
      url(`/pt/tasks/${encodeURIComponent(item.pipeline_id)}/verify`),
      { enable_ffprobe: enableFfprobe.value, sync_ledger: true, async_mode: enableFfprobe.value },
      { feedback: 'silent' },
    )
    if (start?.already_running && start?.progress?.pipeline_id && start.progress.pipeline_id !== item.pipeline_id) {
      error.value = `后台正在核验其他任务（${start.progress.pipeline_id}），请稍候完成后再试`
      return
    }
    const job = start?.job_id
      ? await pollPtJob(api, props.pluginId, start.job_id, p => { jobMessage.value = p?.message || '核验进行中…' })
      : { result: start, progress: {} }
    const res = job?.result || start || {}
    if (res?.circuit_broken) {
      error.value = `核验遇到 115 限流保护已自动暂停：${res.last_error || '请稍后再试'}`
    } else {
      notice.value = job?.progress?.message || `「${item.title || item.info_hash}」核对完成：${res?.ready_summary || `已就绪 ${res?.verified_files}/${res?.total_files}`}`
    }
    await loadTasks()
  } catch (err) {
    error.value = failure(err, '核验任务失败')
  } finally {
    verifyingId.value = ''
    jobMessage.value = ''
  }
}

async function verifyPending() {
  batchVerifying.value = true
  error.value = ''
  notice.value = ''
  jobMessage.value = enableFfprobe.value ? '正在后台依次抽检待核验任务…' : ''
  try {
    const start = await api.post(
      url('/pt/tasks/verify-pending'),
      { limit: 100, enable_ffprobe: enableFfprobe.value, sync_ledger: true, async_mode: enableFfprobe.value },
      { feedback: 'silent' },
    )
    const job = start?.job_id
      ? await pollPtJob(api, props.pluginId, start.job_id, p => { jobMessage.value = p?.message || '批量核验进行中…' })
      : { result: start, progress: {} }
    const res = job?.result || start || {}
    if (res?.circuit_broken) {
      error.value = `批量核验遇到 115 限流保护已自动暂停：${res.circuit_reason || '请稍后再试'}`
    } else {
      notice.value = job?.progress?.message || `一键本地核对完成：共检查 ${res?.checked ?? 0} 个，已就绪可清理 ${res?.verified ?? 0} 个`
    }
    await loadTasks()
  } catch (err) {
    error.value = failure(err, '批量核验失败')
  } finally {
    batchVerifying.value = false
    jobMessage.value = ''
  }
}

async function retryOne(item) {
  retryingId.value = item.pipeline_id
  error.value = ''
  notice.value = ''
  try {
    await api.post(url(`/pt/tasks/${encodeURIComponent(item.pipeline_id)}/retry`), {}, { feedback: 'silent' })
    notice.value = `已重置「${item.title || item.info_hash}」，请等待下轮同步或手动核验`
    await loadTasks()
  } catch (err) {
    error.value = failure(err, '重试失败')
  } finally {
    retryingId.value = ''
  }
}

async function retransferOne(item) {
  retransferringId.value = item.pipeline_id
  error.value = ''
  notice.value = ''
  try {
    const res = await api.post(url(`/pt/tasks/${encodeURIComponent(item.pipeline_id)}/retransfer`), {}, { feedback: 'silent' })
    const okCount = Number(res?.succeeded ?? 0)
    const failCount = Number(res?.failed ?? 0)
    if (failCount > 0 && okCount === 0) {
      const firstMsg = res?.results?.[0]?.message || '补整理未成功'
      error.value = `「${item.title || item.info_hash}」补整理失败：${firstMsg}`
    } else if (okCount > 0) {
      notice.value = `「${item.title || item.info_hash}」已触发 MP 补整理（成功 ${okCount} / 失败 ${failCount}），请稍候同步上传`
    } else {
      notice.value = `「${item.title || item.info_hash}」当前未发现待补整理文件`
    }
    await loadTasks()
  } catch (err) {
    error.value = failure(err, '触发补整理失败')
  } finally {
    retransferringId.value = ''
  }
}

async function dismissOne(item) {
  dismissingId.value = item.pipeline_id
  error.value = ''
  notice.value = ''
  try {
    await api.post(url(`/pt/tasks/${encodeURIComponent(item.pipeline_id)}/dismiss`), {}, { feedback: 'silent' })
    notice.value = `已忽略并移除任务记录：「${item.title || item.info_hash}」`
    await loadTasks()
  } catch (err) {
    error.value = failure(err, '清除异常失败')
  } finally {
    dismissingId.value = ''
  }
}

async function dismissAbnormalAll() {
  batchDismissing.value = true
  error.value = ''
  notice.value = ''
  try {
    const res = await api.post(url('/pt/tasks/dismiss-abnormal'), {}, { feedback: 'silent' })
    const count = Number(res?.dismissed_count ?? 0)
    notice.value = count > 0
      ? `已一键忽略 ${count} 条已删种/缺失异常任务`
      : '当前没有可一键忽略的已删种/缺失异常任务'
    await loadTasks()
  } catch (err) {
    error.value = failure(err, '批量忽略异常失败')
  } finally {
    batchDismissing.value = false
  }
}

function selectGroup(key) {
  activeGroup.value = key
  page.value = 1
  loadTasks()
}

onMounted(loadTasks)
</script>

<template>
  <div class="pt-tasks-root pt-card-root">
    <v-alert v-if="error" type="error" variant="tonal" closable class="mb-3" @click:close="error = ''">{{ error }}</v-alert>
    <v-alert v-if="notice" type="success" variant="tonal" closable class="mb-3" @click:close="notice = ''">{{ notice }}</v-alert>
    <v-alert v-if="jobMessage" type="info" variant="tonal" class="mb-3">
      <div class="d-flex align-center ga-2">
        <v-progress-circular indeterminate size="18" width="2" color="primary" />
        <span class="pt-wrap-text">{{ jobMessage }}</span>
      </div>
    </v-alert>

    <!-- 顶部搜索与快捷操作 -->
    <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
      <div class="d-flex flex-wrap align-center ga-2" style="min-width: 240px; flex: 1;">
        <v-text-field
          v-model="searchText"
          placeholder="搜索片名 / 站点 / TMDB..."
          variant="outlined"
          density="compact"
          hide-details
          clearable
          style="max-width: 300px;"
          @keyup.enter="page = 1; loadTasks()"
          @click:clear="searchText = ''; page = 1; loadTasks()"
        />
        <v-switch v-model="enableFfprobe" label="顺带抽检视频画质（默认关·零115请求）" color="primary" hide-details density="compact" />
      </div>
      <div class="d-flex flex-wrap align-center ga-2">
        <v-btn color="primary" variant="flat" prepend-icon="mdi-shield-check" class="pt115-action-btn" :loading="batchVerifying" @click="verifyPending">
          一键核验待核验
        </v-btn>
        <v-btn variant="tonal" prepend-icon="mdi-sync" class="pt115-action-btn" :loading="syncing" @click="syncState">同步状态</v-btn>
        <v-btn variant="outlined" prepend-icon="mdi-refresh" class="pt115-action-btn" :loading="loading" @click="loadTasks">刷新</v-btn>
      </div>
    </div>

    <!-- 5 个通俗状态标签 -->
    <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
      <div class="d-flex flex-wrap ga-2">
        <v-btn
          v-for="tab in groupTabs"
          :key="tab.key"
          :color="activeGroup === tab.key ? tab.color : 'default'"
          :variant="activeGroup === tab.key ? 'flat' : 'tonal'"
          rounded="pill"
          class="pt115-pill-btn"
          @click="selectGroup(tab.key)"
        >
          {{ tab.label }} ({{ groupCounts[tab.key] || 0 }})
        </v-btn>
      </div>
      <v-btn
        v-if="activeGroup === 'abnormal'"
        color="error"
        variant="tonal"
        prepend-icon="mdi-broom"
        class="pt115-action-btn"
        :loading="batchDismissing"
        :disabled="!(groupCounts.abnormal > 0)"
        @click="dismissAbnormalAll"
      >
        一键忽略全部已删种/缺失异常
      </v-btn>
      <div v-else-if="activeGroup === 'in_progress' && inProgressBreakdown.length" class="pt115-meta-text text-medium-emphasis">
        进行中构成：{{ inProgressBreakdown.join(' · ') }}
      </div>
    </div>

    <v-card v-if="!items.length && loading" variant="outlined" rounded="lg" class="pa-5 pt115-stage-placeholder">
      <v-skeleton-loader type="list-item-two-line, list-item-two-line, list-item-two-line" class="bg-transparent" />
    </v-card>
    <v-card v-else-if="!items.length && !loading" variant="outlined" rounded="lg" class="pa-8 text-center text-medium-emphasis pt115-stage-placeholder">
      该分类下暂无任务。
    </v-card>

    <div v-else class="d-flex flex-column ga-2">
      <v-card v-for="item in items" :key="item.pipeline_id" variant="outlined" rounded="lg" class="pa-3">
        <!-- 第 1 行：仅放状态徽章 + 片名 + 站点 + 集数/洗版归档徽章 -->
        <div class="d-flex flex-wrap align-center ga-2 pt-task-row-1" style="min-width: 0;">
          <strong class="text-body-1 font-weight-bold pt-wrap-text">{{ item.title || item.info_hash }}</strong>
          <v-chip :color="(groupBadgeMap[item.friendly_group] || ['', 'secondary'])[1]" size="small" variant="flat">
            {{ (groupBadgeMap[item.friendly_group] || ['进行中'])[0] }}
          </v-chip>
          <v-chip v-if="item.site_name" size="small" variant="tonal">{{ item.site_name }}</v-chip>
          <v-chip
            v-if="item.replacement_archived"
            size="small"
            color="info"
            variant="tonal"
            prepend-icon="mdi-archive-check-outline"
          >
            已洗版归档
          </v-chip>
          <v-chip
            v-else-if="item.total_files > 0"
            size="small"
            :color="(item.cloud_verified_files ?? item.ready_files) === item.total_files ? 'success' : 'warning'"
            variant="tonal"
          >
            云端核实 {{ item.cloud_verified_files ?? item.ready_files ?? 0 }}/{{ item.total_files }} {{ item.media_type === 'tv' ? '集' : '个' }}
          </v-chip>
          <v-chip
            v-if="item.local_matched_files > 0 && (item.cloud_verified_files ?? 0) < item.total_files"
            size="small"
            color="info"
            variant="tonal"
          >
            本地匹配 {{ item.local_matched_files }}/{{ item.total_files }}
          </v-chip>
          <v-chip
            v-if="item.untransferred_count > 0"
            size="small"
            color="warning"
            variant="flat"
            prepend-icon="mdi-file-alert-outline"
          >
            漏整理 {{ item.untransferred_count }} 个
          </v-chip>
        </div>

        <!-- 第 2 行：左侧 4 步进度条，右侧固定右对齐操作按钮 -->
        <div class="d-flex flex-wrap align-center justify-space-between ga-2 mt-3 mb-2 pt-task-row-2">
          <div class="d-flex flex-wrap align-center ga-1">
            <template v-for="(step, idx) in (item.progress_steps || [])" :key="step.key">
              <v-chip
                size="small"
                :color="stepColor(step.status)"
                :variant="step.status === 'done' || step.status === 'active' || step.status === 'error' ? 'tonal' : 'outlined'"
                :prepend-icon="stepIcon(step.status)"
              >
                {{ step.label }}
              </v-chip>
              <v-icon v-if="idx < (item.progress_steps || []).length - 1" icon="mdi-arrow-right" size="16" class="text-medium-emphasis" />
            </template>
          </div>
          <div class="d-flex flex-wrap align-center justify-end ga-2 ms-auto">
            <v-btn
              v-if="item.untransferred_count > 0"
              size="small"
              color="warning"
              variant="flat"
              prepend-icon="mdi-folder-move-outline"
              :loading="retransferringId === item.pipeline_id"
              @click="retransferOne(item)"
            >补整理 ({{ item.untransferred_count }})</v-btn>
            <v-btn
              v-if="item.friendly_group !== 'done_seeding'"
              size="small"
              color="primary"
              variant="tonal"
              prepend-icon="mdi-check-decagram-outline"
              :loading="verifyingId === item.pipeline_id"
              @click="verifyOne(item)"
            >核验完整</v-btn>
            <v-btn
              v-if="item.friendly_group === 'abnormal'"
              size="small"
              color="warning"
              variant="flat"
              prepend-icon="mdi-restart"
              :loading="retryingId === item.pipeline_id"
              @click="retryOne(item)"
            >重试</v-btn>
            <v-btn
              size="small"
              color="secondary"
              variant="tonal"
              prepend-icon="mdi-eye-off-outline"
              :loading="dismissingId === item.pipeline_id"
              @click="dismissOne(item)"
            >忽略/移除</v-btn>
            <v-btn
              size="small"
              variant="text"
              :prepend-icon="expandedIds.has(item.pipeline_id) ? 'mdi-chevron-up' : 'mdi-chevron-down'"
              @click="toggleExpand(item.pipeline_id)"
            >文件明细 ({{ (item.files || []).length }})</v-btn>
          </div>
        </div>

        <!-- 第 3 行：大小 / 上传 / 保种指标 -->
        <div class="d-flex flex-wrap ga-4 pt115-meta-text text-medium-emphasis pt-task-row-3">
          <span>大小：{{ fmtBytes(item.total_bytes) }}</span>
          <span>已上传：{{ fmtBytes(item.uploaded_bytes) }}（分享率 {{ Number(item.ratio || 0).toFixed(2) }}）</span>
          <span>已保种：{{ item.seeding_hours || 0 }} 小时</span>
        </div>

        <!-- 漏整理告警提示 -->
        <v-alert v-if="item.untransferred_warning" type="warning" variant="tonal" density="compact" class="mt-2">
          <span class="pt-wrap-text">{{ item.untransferred_warning }}</span>
        </v-alert>

        <!-- 大白话异常提示 -->
        <v-alert v-if="item.friendly_error" type="error" variant="tonal" density="compact" class="mt-2">
          <span class="pt-wrap-text">{{ formatFriendlyError(item.friendly_error) }}</span>
        </v-alert>

        <!-- 文件明细折叠 -->
        <v-expand-transition>
          <div v-if="expandedIds.has(item.pipeline_id)" class="mt-3 pt-2" style="border-top: 1px solid rgba(var(--v-theme-on-surface), .12);">
            <div v-if="!(item.files || []).length" class="pt115-meta-text text-medium-emphasis">暂无文件级记录。</div>
            <div v-else class="d-flex flex-column ga-2">
              <v-card v-for="f in item.files" :key="f.id" variant="tonal" rounded="md" class="pa-2">
                <div class="d-flex flex-wrap align-center justify-space-between ga-2">
                  <div class="pt115-path-text font-weight-medium">
                    {{ f.cloud_path || f.transfer_dest_path || f.local_src_path || f.file_key }}
                  </div>
                  <div v-if="item.replacement_archived || f.verify_detail?.replacement_archived" class="d-flex flex-wrap ga-1">
                    <v-chip size="x-small" color="info" variant="tonal" prepend-icon="mdi-archive-check-outline">
                      已洗版归档
                    </v-chip>
                  </div>
                  <div v-else class="d-flex flex-wrap ga-1">
                    <v-chip v-if="f.untransferred" size="x-small" color="warning" variant="flat">
                      未整理
                    </v-chip>
                    <v-chip
                      size="x-small"
                      :color="f.verify_detail?.sha1_ok ? 'success' : (f.verify_detail?.sha1_mode === 'pickcode_size' && f.verify_detail?.evidence_ok !== false ? 'info' : 'default')"
                      variant="tonal"
                    >
                      {{ f.verify_detail?.sha1_ok ? '指纹一致' : (f.verify_detail?.sha1_mode === 'pickcode_size' && f.verify_detail?.evidence_ok !== false ? 'pickcode+大小' : '指纹待核') }}
                    </v-chip>
                    <v-chip size="x-small" :color="f.verify_detail?.strm?.matches_cloud ? 'success' : 'default'" variant="tonal">
                      STRM {{ f.verify_detail?.strm?.matches_cloud ? '正常' : '待核' }}
                    </v-chip>
                    <v-chip size="x-small" :color="f.verify_detail?.ffprobe?.ok ? 'success' : 'default'" variant="tonal">
                      画质抽检 {{ f.verify_detail?.ffprobe?.ok ? '通过' : '待核' }}
                    </v-chip>
                  </div>
                </div>
                <div
                  v-if="item.replacement_archived || f.verify_detail?.replacement_archived"
                  class="pt115-meta-text text-info mt-1"
                >
                  {{ f.verify_detail?.replacement_note || '该作品已被更高版本洗版替换，资源库与STRM已指向新版，旧PT记录已自动归档' }}
                </div>
                <div v-else-if="f.untransferred_reason" class="pt115-meta-text text-warning mt-1">
                  {{ f.untransferred_reason }}
                </div>
                <div v-else-if="f.verify_detail?.reasons?.length" class="pt115-meta-text text-error mt-1">
                  {{ f.verify_detail.reasons.join('；') }}
                </div>
              </v-card>
            </div>
          </div>
        </v-expand-transition>
      </v-card>
    </div>

    <div v-if="(data.total_pages || 0) > 1" class="d-flex justify-center mt-4">
      <v-pagination v-model="page" :length="data.total_pages" @update:model-value="loadTasks" />
    </div>
  </div>
</template>
