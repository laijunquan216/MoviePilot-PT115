<script setup>
import { computed, onMounted, ref } from 'vue'
import { apiFor, failure } from './feedback.js'
import { pollPtJob } from './ptJobPoll.js'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const api = apiFor(props)
const url = path => `plugin/${props.pluginId}${path}`

const loading = ref(false)
const importing = ref(false)
const ticking = ref(false)
const toggling = ref(false)
const error = ref('')
const notice = ref('')
const jobMessage = ref('')

const statusFilter = ref('')
const page = ref(1)
const pageSize = 20
const manualMediaType = ref('movie')
const manualText = ref('')
const queueData = ref({ items: [], total: 0, total_pages: 0, status_counts: {}, backpressure: {} })

const bp = computed(() => queueData.value?.backpressure || {})
const items = computed(() => queueData.value?.items || [])
const counts = computed(() => queueData.value?.status_counts || {})

const statusMeta = {
  '': ['全部', 'primary'],
  QUEUED: ['待调度', 'info'],
  SUBMITTED: ['已提交订阅', 'success'],
  SKIPPED: ['已去重跳过', 'secondary'],
  FAILED: ['失败', 'error'],
}

async function loadQueue() {
  loading.value = true
  error.value = ''
  try {
    const res = await api.get(url('/pt/schedule/queue'), {
      params: { status: statusFilter.value, page: page.value, page_size: pageSize },
      feedback: 'silent',
    })
    queueData.value = res || { items: [], total: 0, total_pages: 0, status_counts: {}, backpressure: {} }
  } catch (err) {
    error.value = failure(err, '读取片单调度队列失败')
  } finally {
    loading.value = false
  }
}

async function toggleScheduler(enabled, paused) {
  toggling.value = true
  error.value = ''
  notice.value = ''
  try {
    const res = await api.post(url('/pt/schedule/toggle'), {
      schedule_enabled: enabled,
      schedule_paused: paused,
    }, { feedback: 'silent' })
    notice.value = res?.schedule_enabled && !res?.schedule_paused ? '片单自动调度已开启运行' : '片单自动调度已暂停'
    await loadQueue()
  } catch (err) {
    error.value = failure(err, '切换调度状态失败')
  } finally {
    toggling.value = false
  }
}

async function importDouban(source) {
  importing.value = true
  error.value = ''
  notice.value = ''
  jobMessage.value = '正在后台拉取豆瓣片单并执行 115/MP 双去重…'
  try {
    const start = await api.post(url('/pt/schedule/import'), { source, page: 1, count: 25, async_mode: true }, { feedback: 'silent' })
    const job = start?.job_id
      ? await pollPtJob(api, props.pluginId, start.job_id, p => { jobMessage.value = p?.message || '片单拉取去重中…' })
      : { result: start, progress: {} }
    const res = job?.result || start || {}
    notice.value = `片单导入完成：新增入队 ${res?.imported ?? 0}，已在115跳过 ${res?.skipped_in_library ?? 0}，已在MP订阅跳过 ${res?.skipped_subscribed ?? 0}，重复 ${res?.duplicates ?? 0}`
    await loadQueue()
  } catch (err) {
    error.value = failure(err, '导入豆瓣片单失败')
  } finally {
    importing.value = false
    jobMessage.value = ''
  }
}

async function importManual() {
  const lines = manualText.value.split(/\r?\n/).map(s => s.trim()).filter(Boolean)
  if (!lines.length) {
    error.value = '请先输入至少一行 TMDB ID（可选格式：TMDB_ID 或 TMDB_ID,片名,年份）'
    return
  }
  const parsed = lines.map(line => {
    const parts = line.split(/[,，\t]+/).map(s => s.trim())
    return {
      source: 'manual',
      media_type: manualMediaType.value,
      tmdb_id: parts[0],
      title: parts[1] || `TMDB-${parts[0]}`,
      year: parts[2] && /^\d{4}$/.test(parts[2]) ? Number(parts[2]) : null,
    }
  })
  importing.value = true
  error.value = ''
  notice.value = ''
  try {
    const res = await api.post(url('/pt/schedule/import'), { source: 'manual', items: parsed }, { feedback: 'silent' })
    notice.value = `手动导入完成：新增入队 ${res?.imported ?? 0}，已在115跳过 ${res?.skipped_in_library ?? 0}，已在订阅跳过 ${res?.skipped_subscribed ?? 0}`
    manualText.value = ''
    await loadQueue()
  } catch (err) {
    error.value = failure(err, '手动批量导入失败')
  } finally {
    importing.value = false
  }
}

async function runTick() {
  ticking.value = true
  error.value = ''
  notice.value = ''
  jobMessage.value = '正在后台执行背压感知分批订阅调度…'
  try {
    const start = await api.post(url('/pt/schedule/tick'), { async_mode: true }, { feedback: 'silent' })
    const job = start?.job_id
      ? await pollPtJob(api, props.pluginId, start.job_id, p => { jobMessage.value = p?.message || '分批调度执行中…' })
      : { result: start, progress: {} }
    const res = job?.result || start || {}
    if (res?.blocked) {
      notice.value = `调度已拦截：${(res.reasons || []).join('；')}`
    } else {
      notice.value = `本轮调度完成：成功提交订阅 ${res?.submitted ?? 0}，跳过 ${res?.skipped ?? 0}，失败 ${res?.failed ?? 0}`
    }
    await loadQueue()
  } catch (err) {
    error.value = failure(err, '触发调度失败')
  } finally {
    ticking.value = false
    jobMessage.value = ''
  }
}

async function removeItem(id) {
  try {
    await api.post(url(`/pt/schedule/queue/${id}/remove`), {}, { feedback: 'silent' })
    await loadQueue()
  } catch (err) {
    error.value = failure(err, '移除队列条目失败')
  }
}

function selectStatus(st) {
  statusFilter.value = st
  page.value = 1
  loadQueue()
}

onMounted(loadQueue)
</script>

<template>
  <div class="pt-schedule-root pt-card-root">
    <v-alert v-if="error" type="error" variant="tonal" closable class="mb-3" @click:close="error = ''">{{ error }}</v-alert>
    <v-alert v-if="notice" type="success" variant="tonal" closable class="mb-3" @click:close="notice = ''">{{ notice }}</v-alert>
    <v-alert v-if="jobMessage" type="info" variant="tonal" class="mb-3">
      <div class="d-flex align-center ga-2">
        <v-progress-circular indeterminate size="18" width="2" color="primary" />
        <span class="pt-wrap-text">{{ jobMessage }}</span>
      </div>
    </v-alert>

    <!-- 四项背压水位 KPI -->
    <v-row dense class="mb-3">
      <v-col cols="12" sm="6" md="3">
        <v-card variant="outlined" rounded="lg" class="pa-3 h-100">
          <div class="pt115-kpi-label">本地磁盘剩余保护</div>
          <div class="pt115-kpi-value mt-1" :class="bp.disk_ok === false ? 'text-error' : 'text-success'">
            {{ Number(bp.disk_free_gb || 0).toFixed(1) }} GB
          </div>
          <div class="pt115-meta-text text-medium-emphasis mt-1">阈值 ≥ {{ bp.min_free_disk_gb ?? 150 }} GB</div>
        </v-card>
      </v-col>
      <v-col cols="12" sm="6" md="3">
        <v-card variant="outlined" rounded="lg" class="pa-3 h-100">
          <div class="pt115-kpi-label">并发下载水位</div>
          <div class="pt115-kpi-value mt-1" :class="bp.concurrency_ok === false ? 'text-warning' : ''">
            {{ bp.active_downloads ?? 0 }} / {{ bp.max_concurrent_downloads ?? 5 }}
          </div>
          <div class="pt115-meta-text text-medium-emphasis mt-1">默认最大并发 5</div>
        </v-card>
      </v-col>
      <v-col cols="12" sm="6" md="3">
        <v-card variant="outlined" rounded="lg" class="pa-3 h-100">
          <div class="pt115-kpi-label">在途任务队列上限</div>
          <div class="pt115-kpi-value mt-1" :class="bp.inflight_ok === false ? 'text-warning' : ''">
            {{ bp.inflight_tasks ?? 0 }} / {{ bp.max_inflight_tasks ?? 10 }}
          </div>
          <div class="pt115-meta-text text-medium-emphasis mt-1">默认在途上限 10</div>
        </v-card>
      </v-col>
      <v-col cols="12" sm="6" md="3">
        <v-card variant="outlined" rounded="lg" class="pa-3 h-100">
          <div class="pt115-kpi-label">近30天 PT 预算消耗</div>
          <div class="pt115-kpi-value mt-1" :class="bp.budget_ok === false ? 'text-error' : ''">
            {{ Number(bp.monthly_pt_usage_gb || 0).toFixed(1) }} GB
          </div>
          <div class="pt115-meta-text text-medium-emphasis mt-1">
            {{ bp.pt_monthly_budget_gb > 0 ? `预算上限 ${bp.pt_monthly_budget_gb} GB` : '未设月度上限' }}
          </div>
        </v-card>
      </v-col>
    </v-row>

    <!-- 调度总控栏 -->
    <v-card variant="outlined" rounded="lg" class="pa-3 mb-3">
      <div class="d-flex flex-wrap align-center justify-space-between ga-2">
        <div class="d-flex flex-wrap align-center ga-2">
          <v-chip :color="bp.schedule_enabled && !bp.schedule_paused ? 'success' : 'warning'" variant="flat">
            {{ bp.schedule_enabled && !bp.schedule_paused ? '自动调度运行中' : '默认安全暂停中' }}
          </v-chip>
          <span v-if="bp.block_reasons?.length" class="pt115-meta-text text-error">
            背压拦截：{{ bp.block_reasons.join('；') }}
          </span>
        </div>
        <div class="d-flex flex-wrap ga-2">
          <v-btn
            v-if="!bp.schedule_enabled || bp.schedule_paused"
            color="success"
            variant="flat"
            prepend-icon="mdi-play"
            class="pt115-action-btn"
            :loading="toggling"
            @click="toggleScheduler(true, false)"
          >恢复 / 开启调度</v-btn>
          <v-btn
            v-else
            color="warning"
            variant="flat"
            prepend-icon="mdi-pause"
            class="pt115-action-btn"
            :loading="toggling"
            @click="toggleScheduler(true, true)"
          >一键暂停调度</v-btn>
          <v-btn color="primary" variant="tonal" prepend-icon="mdi-skip-next-circle-outline" class="pt115-action-btn" :loading="ticking" @click="runTick">
            立即调度一轮
          </v-btn>
          <v-btn variant="outlined" prepend-icon="mdi-refresh" class="pt115-action-btn" :loading="loading" @click="loadQueue">刷新</v-btn>
        </div>
      </div>
    </v-card>

    <!-- 片单导入面板 -->
    <v-card variant="outlined" rounded="lg" class="pa-3 mb-3">
      <div class="text-subtitle-1 font-weight-bold mb-2">导入片单池（自动对照 115 资源库账本与 MP 订阅去重）</div>
      <div class="d-flex flex-wrap ga-2 mb-3">
        <v-btn color="primary" variant="tonal" prepend-icon="mdi-movie-star-outline" class="pt115-action-btn" :loading="importing" @click="importDouban('douban_top250')">
          拉取豆瓣电影 Top250
        </v-btn>
        <v-btn color="secondary" variant="tonal" prepend-icon="mdi-television-classic" class="pt115-action-btn" :loading="importing" @click="importDouban('douban_tv_hot')">
          拉取豆瓣热门剧集
        </v-btn>
      </div>
      <v-row dense align="center">
        <v-col cols="12" sm="3">
          <v-select
            v-model="manualMediaType"
            :items="[{ title: '电影', value: 'movie' }, { title: '电视剧', value: 'tv' }]"
            label="类型"
            variant="outlined"
            density="comfortable"
            hide-details
          />
        </v-col>
        <v-col cols="12" sm="7">
          <v-textarea
            v-model="manualText"
            rows="2"
            variant="outlined"
            density="comfortable"
            label="手动批量导入 TMDB ID（每行一条，支持：278,肖申克的救赎,1994）"
            hide-details
          />
        </v-col>
        <v-col cols="12" sm="2">
          <v-btn block color="primary" variant="flat" class="pt115-action-btn" :loading="importing" @click="importManual">
            批量入队
          </v-btn>
        </v-col>
      </v-row>
    </v-card>

    <!-- 队列列表 -->
    <div class="d-flex flex-wrap ga-2 mb-3">
      <v-btn
        v-for="([label, color], key) in statusMeta"
        :key="key"
        :color="statusFilter === key ? color : 'default'"
        :variant="statusFilter === key ? 'flat' : 'tonal'"
        rounded="pill"
        class="pt115-pill-btn"
        @click="selectStatus(key)"
      >
        {{ label }}
        <span v-if="key === ''" class="ml-1">({{ queueData.total || 0 }})</span>
        <span v-else-if="counts[key]" class="ml-1">({{ counts[key] }})</span>
      </v-btn>
    </div>

    <v-card v-if="!items.length" variant="outlined" rounded="lg" class="pa-8 text-center text-medium-emphasis">
      当前筛选下暂无片单队列条目。
    </v-card>
    <div v-else class="d-flex flex-column ga-2">
      <v-card v-for="item in items" :key="item.id" variant="outlined" rounded="lg" class="pa-3">
        <div class="d-flex flex-wrap align-center justify-space-between ga-2">
          <div class="d-flex flex-wrap align-center ga-2">
            <v-chip :color="(statusMeta[item.status] || ['', 'secondary'])[1]" size="small" variant="flat">
              {{ (statusMeta[item.status] || [item.status])[0] }}
            </v-chip>
            <strong class="text-body-1 pt-wrap-text">{{ item.title }}</strong>
            <v-chip v-if="item.year" size="small" variant="tonal">{{ item.year }}</v-chip>
            <v-chip size="small" variant="outlined">{{ item.media_type === 'tv' ? '剧集' : '电影' }} · TMDB {{ item.tmdb_id }}</v-chip>
            <v-chip v-if="item.rating" size="small" color="amber" variant="tonal">★ {{ item.rating }}</v-chip>
          </div>
          <v-btn size="small" variant="text" color="error" icon="mdi-delete-outline" @click="removeItem(item.id)" />
        </div>
        <div v-if="item.skip_reason" class="pt115-meta-text text-medium-emphasis mt-1">
          说明：{{ item.skip_reason }}
        </div>
      </v-card>
    </div>
  </div>
</template>
