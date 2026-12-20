<script setup>
import { computed, onMounted, ref } from 'vue'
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
const error = ref('')
const notice = ref('')
const jobMessage = ref('')

const stateFilter = ref('')
const searchText = ref('')
const page = ref(1)
const pageSize = 20
const enableFfprobe = ref(true)
const expandedIds = ref(new Set())

const data = ref({ items: [], total: 0, total_pages: 0, state_counts: {} })

const stateLabels = {
  '': ['全部', 'primary'],
  DOWNLOADING: ['下载中', 'info'],
  DOWNLOADED: ['已下完', 'info'],
  TRANSFERRED: ['已整理', 'secondary'],
  UPLOADING: ['上传中', 'warning'],
  UPLOADED: ['已上传待核验', 'warning'],
  VERIFIED: ['校验通过', 'success'],
  LOCAL_CLEANED: ['本地已清', 'teal'],
  SEEDING: ['保种中', 'success'],
  TORRENT_CLEANED: ['已删种', 'grey'],
  FAILED: ['失败', 'error'],
}

const stateCounts = computed(() => data.value?.state_counts || {})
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
        state: stateFilter.value,
        search: searchText.value.trim(),
        page: page.value,
        page_size: pageSize,
      },
      feedback: 'silent',
    })
    data.value = res || { items: [], total: 0, total_pages: 0, state_counts: {} }
  } catch (err) {
    error.value = failure(err, '读取流水线任务失败')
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
    notice.value = `状态机已同步：${res?.synced_tasks ?? 0} 个任务、${res?.synced_files ?? 0} 个文件`
    await loadTasks()
  } catch (err) {
    error.value = failure(err, '同步状态机失败')
  } finally {
    syncing.value = false
  }
}

async function verifyOne(item) {
  verifyingId.value = item.pipeline_id
  error.value = ''
  notice.value = ''
  jobMessage.value = '正在提交后台串行校验任务…'
  try {
    const start = await api.post(
      url(`/pt/tasks/${encodeURIComponent(item.pipeline_id)}/verify`),
      { enable_ffprobe: enableFfprobe.value, sync_ledger: true, async_mode: true },
      { feedback: 'silent' },
    )
    const job = start?.job_id
      ? await pollPtJob(api, props.pluginId, start.job_id, p => { jobMessage.value = p?.message || '校验进行中…' })
      : { result: start, progress: {} }
    const res = job?.result || start || {}
    if (res?.circuit_broken) {
      error.value = `校验遇 115 风控已自动熔断：${res.last_error || '请稍后重试'}`
    } else {
      notice.value = job?.progress?.message || `「${item.title || item.info_hash}」校验完成：状态 ${res?.state}（通过 ${res?.verified_files}/${res?.total_files}，回写账本 ${res?.ledger_synced ?? 0} 项）`
    }
    await loadTasks()
  } catch (err) {
    error.value = failure(err, '校验任务失败')
  } finally {
    verifyingId.value = ''
    jobMessage.value = ''
  }
}

async function verifyPending() {
  batchVerifying.value = true
  error.value = ''
  notice.value = ''
  jobMessage.value = '正在提交后台批量串行校验任务…'
  try {
    const start = await api.post(
      url('/pt/tasks/verify-pending'),
      { limit: 10, enable_ffprobe: enableFfprobe.value, sync_ledger: true, async_mode: true },
      { feedback: 'silent' },
    )
    const job = start?.job_id
      ? await pollPtJob(api, props.pluginId, start.job_id, p => { jobMessage.value = p?.message || '批量校验进行中…' })
      : { result: start, progress: {} }
    const res = job?.result || start || {}
    if (res?.circuit_broken) {
      error.value = `批量校验遇 115 风控已自动熔断：${res.circuit_reason || '请稍后重试'}`
    } else {
      notice.value = job?.progress?.message || `批量校验完成：检查 ${res?.checked ?? 0} 项，通过 ${res?.verified ?? 0} 项，失败 ${res?.failed ?? 0} 项，回写账本 ${res?.ledger_synced ?? 0} 项`
    }
    await loadTasks()
  } catch (err) {
    error.value = failure(err, '批量校验失败')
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
    notice.value = `已重置「${item.title || item.info_hash}」以重新进入流水线`
    await loadTasks()
  } catch (err) {
    error.value = failure(err, '重试失败')
  } finally {
    retryingId.value = ''
  }
}

function selectState(st) {
  stateFilter.value = st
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

    <!-- 顶部操作栏 -->
    <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
      <div class="d-flex flex-wrap align-center ga-2" style="min-width: 240px; flex: 1;">
        <v-text-field
          v-model="searchText"
          placeholder="搜索片名 / Hash / 站点 / TMDB..."
          variant="outlined"
          density="compact"
          hide-details
          clearable
          style="max-width: 320px;"
          @keyup.enter="page = 1; loadTasks()"
          @click:clear="searchText = ''; page = 1; loadTasks()"
        />
        <v-switch v-model="enableFfprobe" label="启用 ffprobe 抽检" color="primary" hide-details density="compact" />
      </div>
      <div class="d-flex flex-wrap align-center ga-2">
        <v-btn color="primary" variant="flat" prepend-icon="mdi-shield-check" class="pt115-action-btn" :loading="batchVerifying" @click="verifyPending">
          批量校验待核验
        </v-btn>
        <v-btn variant="tonal" prepend-icon="mdi-sync" class="pt115-action-btn" :loading="syncing" @click="syncState">
          同步状态机
        </v-btn>
        <v-btn variant="outlined" prepend-icon="mdi-refresh" class="pt115-action-btn" :loading="loading" @click="loadTasks">
          刷新
        </v-btn>
      </div>
    </div>

    <!-- 状态胶囊筛选 -->
    <div class="d-flex flex-wrap ga-2 mb-3">
      <v-btn
        v-for="([label, color], key) in stateLabels"
        :key="key"
        :color="stateFilter === key ? color : 'default'"
        :variant="stateFilter === key ? 'flat' : 'tonal'"
        rounded="pill"
        class="pt115-pill-btn"
        @click="selectState(key)"
      >
        {{ label }}
        <span v-if="key === ''" class="ml-1">({{ data.total || 0 }})</span>
        <span v-else-if="stateCounts[key]" class="ml-1">({{ stateCounts[key] }})</span>
      </v-btn>
    </div>

    <v-card v-if="!items.length && !loading" variant="outlined" rounded="lg" class="pa-8 text-center text-medium-emphasis">
      当前筛选条件下暂无 PT 流水线任务。
    </v-card>

    <div v-else class="d-flex flex-column ga-2">
      <v-card v-for="item in items" :key="item.pipeline_id" variant="outlined" rounded="lg" class="pa-3">
        <div class="d-flex flex-wrap align-center justify-space-between ga-2">
          <div class="d-flex flex-wrap align-center ga-2">
            <v-chip :color="(stateLabels[item.state] || ['', 'secondary'])[1]" size="small" variant="flat">
              {{ (stateLabels[item.state] || [item.state])[0] }}
            </v-chip>
            <strong class="text-body-1 pt-wrap-text">{{ item.title || item.info_hash }}</strong>
            <v-chip v-if="item.site_name" size="small" variant="tonal">{{ item.site_name }}</v-chip>
            <v-chip v-if="item.transfer_mode" size="small" color="info" variant="tonal">{{ item.transfer_mode }}</v-chip>
          </div>
          <div class="d-flex flex-wrap align-center ga-2">
            <v-btn
              size="small"
              color="primary"
              variant="tonal"
              prepend-icon="mdi-check-decagram-outline"
              :loading="verifyingId === item.pipeline_id"
              @click="verifyOne(item)"
            >立即校验</v-btn>
            <v-btn
              v-if="item.state === 'FAILED' || item.state === 'BLOCKED'"
              size="small"
              color="warning"
              variant="tonal"
              prepend-icon="mdi-restart"
              :loading="retryingId === item.pipeline_id"
              @click="retryOne(item)"
            >重试</v-btn>
            <v-btn
              size="small"
              variant="text"
              :prepend-icon="expandedIds.has(item.pipeline_id) ? 'mdi-chevron-up' : 'mdi-chevron-down'"
              @click="toggleExpand(item.pipeline_id)"
            >文件明细 ({{ (item.files || []).length }})</v-btn>
          </div>
        </div>

        <div class="d-flex flex-wrap ga-4 pt115-meta-text text-medium-emphasis mt-2">
          <span>大小：{{ fmtBytes(item.total_bytes) }}</span>
          <span>上传：{{ fmtBytes(item.uploaded_bytes) }}（分享率 {{ Number(item.ratio || 0).toFixed(2) }}）</span>
          <span>保种：{{ item.seeding_hours || 0 }} 小时</span>
          <span v-if="item.tmdb_id">TMDB: {{ item.tmdb_id }}</span>
        </div>
        <div v-if="item.last_error" class="pt115-meta-text text-error mt-1">
          错误：{{ item.last_error }}
        </div>

        <v-expand-transition>
          <div v-if="expandedIds.has(item.pipeline_id)" class="mt-3 pt-2" style="border-top: 1px solid rgba(var(--v-theme-on-surface), .12);">
            <div v-if="!(item.files || []).length" class="pt115-meta-text text-medium-emphasis">暂无文件级映射记录。</div>
            <div v-else class="d-flex flex-column ga-2">
              <v-card v-for="f in item.files" :key="f.id" variant="tonal" rounded="md" class="pa-2">
                <div class="d-flex flex-wrap align-center justify-space-between ga-2">
                  <div class="pt115-path-text font-weight-medium" style="word-break: break-all;">
                    {{ f.cloud_path || f.transfer_dest_path || f.local_src_path || f.file_key }}
                  </div>
                  <div class="d-flex flex-wrap ga-1">
                    <v-chip size="x-small" :color="f.verify_status === 'VERIFIED' ? 'success' : (f.verify_status === 'FAILED' ? 'error' : 'warning')" variant="flat">
                      {{ f.verify_status }}
                    </v-chip>
                    <v-chip size="x-small" :color="f.verify_detail?.sha1_ok ? 'success' : 'default'" variant="tonal">
                      SHA1 {{ f.verify_detail?.sha1_ok ? '一致' : '待核' }}
                    </v-chip>
                    <v-chip size="x-small" :color="f.verify_detail?.strm?.matches_cloud ? 'success' : 'default'" variant="tonal">
                      STRM {{ f.verify_detail?.strm?.matches_cloud ? '正常' : '待核' }}
                    </v-chip>
                    <v-chip size="x-small" :color="f.verify_detail?.ffprobe?.ok ? 'success' : 'default'" variant="tonal">
                      ffprobe {{ f.verify_detail?.ffprobe?.ok ? '通过' : '待核' }}
                    </v-chip>
                    <v-chip size="x-small" :color="f.verify_detail?.metadata?.ok ? 'success' : 'default'" variant="tonal">
                      元数据 {{ f.verify_detail?.metadata?.ok ? '齐全' : '待补' }}
                    </v-chip>
                  </div>
                </div>
                <div v-if="f.verify_detail?.reasons?.length" class="pt115-meta-text text-error mt-1">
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
