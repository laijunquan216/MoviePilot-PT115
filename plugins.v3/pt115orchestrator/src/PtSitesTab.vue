<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { apiFor, failure } from './feedback.js'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const api = apiFor(props)
const url = path => `plugin/${props.pluginId}${path}`

const loading = ref(false)
const syncing = ref(false)
const savingConfig = ref(false)
const retryingId = ref(null)
const error = ref('')
const notice = ref('')
const days = ref(0)

const stats = ref({ summary: {}, sites: [] })
const failedItems = ref([])
const configOpen = ref(false)
const siteRulesText = ref('{}')
const cfg = reactive({
  observe_all_qb_torrents: true,
  count_ordinary_1x: true,
  min_seed_hours: 168,
  seed_buffer_hours: 2,
  min_ratio: 0,
  delay_cleanup_minutes: 60,
  min_free_disk_gb: 150,
  max_concurrent_downloads: 5,
  max_inflight_tasks: 10,
  pt_monthly_budget_gb: 0,
  batch_submit_size: 3,
})

const summary = computed(() => stats.value?.summary || {})
const sites = computed(() => stats.value?.sites || [])

function fmtBytes(n) {
  const val = Number(n || 0)
  if (!Number.isFinite(val) || val <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB']
  let idx = 0
  let v = val
  while (v >= 1024 && idx < units.length - 1) {
    v /= 1024
    idx += 1
  }
  return `${v >= 100 ? v.toFixed(1) : v.toFixed(2)} ${units[idx]}`
}

function fmtHours(h) {
  const val = Number(h || 0)
  if (val < 1) return `${Math.round(val * 60)} 分钟`
  if (val >= 24) return `${(val / 24).toFixed(1)} 天 (${val.toFixed(1)}h)`
  return `${val.toFixed(1)} 小时`
}

async function loadAll() {
  loading.value = true
  error.value = ''
  try {
    const [sRes, fRes, cRes] = await Promise.all([
      api.get(url('/pt/sites/stats'), { params: { days: days.value }, feedback: 'silent' }),
      api.get(url('/pt/tasks/failed'), { params: { limit: 50 }, feedback: 'silent' }),
      api.get(url('/pt/config'), { feedback: 'silent' }),
    ])
    stats.value = sRes || { summary: {}, sites: [] }
    failedItems.value = fRes?.items || []
    if (cRes?.config) {
      Object.assign(cfg, cRes.config)
      siteRulesText.value = JSON.stringify(cRes.config.site_seed_rules || {}, null, 2)
    }
  } catch (err) {
    error.value = failure(err, '读取 PT 站点与流量数据失败')
  } finally {
    loading.value = false
  }
}

async function syncPipeline() {
  syncing.value = true
  error.value = ''
  notice.value = ''
  try {
    const res = await api.post(url('/pt/tasks/sync'), {}, { feedback: 'silent' })
    notice.value = `状态机已同步：共 ${res?.synced_tasks ?? 0} 个任务、${res?.synced_files ?? 0} 个文件`
    await loadAll()
  } catch (err) {
    error.value = failure(err, '同步 PT 流水线状态机失败')
  } finally {
    syncing.value = false
  }
}

async function retryTask(item) {
  retryingId.value = item.pipeline_id
  error.value = ''
  notice.value = ''
  try {
    const res = await api.post(url(`/pt/tasks/${encodeURIComponent(item.pipeline_id)}/retry`), {}, { feedback: 'silent' })
    const task = res?.task || res || {}
    notice.value = `已重置「${item.title || item.info_hash}」至 ${task.state || 'DOWNLOADED'}（第 ${task.retry_count ?? 1} 次重试）`
    await loadAll()
  } catch (err) {
    error.value = failure(err, '重试任务失败')
  } finally {
    retryingId.value = null
  }
}

async function saveConfig() {
  savingConfig.value = true
  error.value = ''
  notice.value = ''
  let parsedRules = {}
  try {
    parsedRules = siteRulesText.value.trim() ? JSON.parse(siteRulesText.value) : {}
  } catch {
    savingConfig.value = false
    error.value = '按站点保种规则 JSON 格式无效，请检查括号与引号'
    return
  }
  try {
    const payload = { ...cfg, site_seed_rules: parsedRules }
    await api.post(url('/pt/config'), payload, { feedback: 'silent' })
    notice.value = 'PT 自动化策略参数已保存'
    await loadAll()
  } catch (err) {
    error.value = failure(err, '保存 PT 自动化策略失败')
  } finally {
    savingConfig.value = false
  }
}

function setDays(val) {
  if (days.value === val) return
  days.value = val
  loadAll()
}

onMounted(loadAll)
</script>

<template>
  <div class="pt-sites-root pt-card-root">
    <v-alert v-if="error" type="error" variant="tonal" closable class="mb-3" @click:close="error = ''">
      {{ error }}
    </v-alert>
    <v-alert v-if="notice" type="success" variant="tonal" closable class="mb-3" @click:close="notice = ''">
      {{ notice }}
    </v-alert>

    <!-- 顶部操作栏 -->
    <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
      <div class="d-flex flex-wrap align-center ga-2">
        <v-btn
          :variant="days === 0 ? 'flat' : 'tonal'"
          :color="days === 0 ? 'primary' : 'default'"
          rounded="pill"
          class="pt115-pill-btn"
          @click="setDays(0)"
        >全部周期</v-btn>
        <v-btn
          :variant="days === 7 ? 'flat' : 'tonal'"
          :color="days === 7 ? 'primary' : 'default'"
          rounded="pill"
          class="pt115-pill-btn"
          @click="setDays(7)"
        >近 7 天</v-btn>
        <v-btn
          :variant="days === 30 ? 'flat' : 'tonal'"
          :color="days === 30 ? 'primary' : 'default'"
          rounded="pill"
          class="pt115-pill-btn"
          @click="setDays(30)"
        >近 30 天</v-btn>
      </div>
      <div class="d-flex flex-wrap align-center ga-2">
        <v-btn
          color="primary"
          variant="flat"
          prepend-icon="mdi-sync"
          class="pt115-action-btn"
          :loading="syncing"
          @click="syncPipeline"
        >同步状态机</v-btn>
        <v-btn
          variant="tonal"
          prepend-icon="mdi-refresh"
          class="pt115-action-btn"
          :loading="loading"
          @click="loadAll"
        >刷新统计</v-btn>
        <v-btn
          variant="outlined"
          :prepend-icon="configOpen ? 'mdi-chevron-up' : 'mdi-tune'"
          class="pt115-action-btn"
          @click="configOpen = !configOpen"
        >{{ configOpen ? '收起策略参数' : '保种与预算参数' }}</v-btn>
      </div>
    </div>

    <!-- KPI 概览卡片 -->
    <v-row dense class="mb-3">
      <v-col cols="12" sm="6" md="3">
        <v-card variant="outlined" rounded="lg" class="pa-3 h-100">
          <div class="pt115-kpi-label">站点 / 活跃任务</div>
          <div class="pt115-kpi-value mt-1">{{ summary.site_count || 0 }} 站 · {{ summary.task_count || 0 }} 项</div>
          <div class="pt115-meta-text text-medium-emphasis mt-1">
            做种中 {{ summary.seeding_count || 0 }} · 已校验 {{ summary.verified_count || 0 }}
          </div>
        </v-card>
      </v-col>
      <v-col cols="12" sm="6" md="3">
        <v-card variant="outlined" rounded="lg" class="pa-3 h-100">
          <div class="pt115-kpi-label">总下载 / 预计 PT 消耗</div>
          <div class="pt115-kpi-value mt-1">{{ fmtBytes(summary.downloaded_bytes) }}</div>
          <div class="pt115-meta-text text-warning mt-1">
            计入账户约 {{ fmtBytes(summary.estimated_pt_usage_bytes) }}（Free {{ fmtBytes(summary.free_download_bytes) }}）
          </div>
        </v-card>
      </v-col>
      <v-col cols="12" sm="6" md="3">
        <v-card variant="outlined" rounded="lg" class="pa-3 h-100">
          <div class="pt115-kpi-label">总上传贡献 & 综合分享率</div>
          <div class="pt115-kpi-value text-success mt-1">{{ fmtBytes(summary.uploaded_bytes) }}</div>
          <div class="pt115-meta-text text-medium-emphasis mt-1">
            综合分享率 {{ Number(summary.overall_ratio || 0).toFixed(2) }}
          </div>
        </v-card>
      </v-col>
      <v-col cols="12" sm="6" md="3">
        <v-card variant="outlined" rounded="lg" class="pa-3 h-100">
          <div class="pt115-kpi-label">已释放磁盘 / 失败待重试</div>
          <div class="pt115-kpi-value mt-1">
            <span class="text-info">{{ fmtBytes(summary.actual_freed_bytes) }}</span>
            <span v-if="summary.failed_count > 0" class="text-error ml-2">· {{ summary.failed_count }} 失败</span>
          </div>
          <div class="pt115-meta-text text-medium-emphasis mt-1">
            逻辑删除 {{ fmtBytes(summary.logical_cleanup_bytes) }} · 已删种 {{ summary.torrent_cleaned_count || 0 }}
          </div>
        </v-card>
      </v-col>
    </v-row>

    <!-- 可展开策略配置卡片 -->
    <v-expand-transition>
      <v-card v-if="configOpen" variant="outlined" rounded="lg" class="pa-4 mb-3">
        <div class="text-subtitle-1 font-weight-bold mb-3">PT 自动化保种与背压默认参数（清理与自动订阅默认安全关闭）</div>
        <v-row dense>
          <v-col cols="12" sm="6" md="3">
            <v-switch v-model="cfg.observe_all_qb_torrents" label="观察 qB 全量保种" color="primary" hide-details density="comfortable" />
          </v-col>
          <v-col cols="12" sm="6" md="3">
            <v-switch v-model="cfg.count_ordinary_1x" label="普通种按 1x 计入 PT 消耗" color="primary" hide-details density="comfortable" />
          </v-col>
          <v-col cols="12" sm="6" md="3">
            <v-text-field v-model.number="cfg.min_seed_hours" type="number" label="默认最低保种时长（小时）" variant="outlined" density="comfortable" hide-details />
          </v-col>
          <v-col cols="12" sm="6" md="3">
            <v-text-field v-model.number="cfg.seed_buffer_hours" type="number" label="保种安全缓冲（小时）" variant="outlined" density="comfortable" hide-details />
          </v-col>
          <v-col cols="12" sm="6" md="3">
            <v-text-field v-model.number="cfg.min_ratio" type="number" step="0.1" label="最低分享率要求（0=不限）" variant="outlined" density="comfortable" hide-details />
          </v-col>
          <v-col cols="12" sm="6" md="3">
            <v-text-field v-model.number="cfg.min_free_disk_gb" type="number" label="磁盘最低剩余保护（GB）" variant="outlined" density="comfortable" hide-details />
          </v-col>
          <v-col cols="12" sm="6" md="3">
            <v-text-field v-model.number="cfg.max_concurrent_downloads" type="number" label="最大并发下载数" variant="outlined" density="comfortable" hide-details />
          </v-col>
          <v-col cols="12" sm="6" md="3">
            <v-text-field v-model.number="cfg.max_inflight_tasks" type="number" label="在途任务上限" variant="outlined" density="comfortable" hide-details />
          </v-col>
          <v-col cols="12" sm="6" md="3">
            <v-text-field v-model.number="cfg.pt_monthly_budget_gb" type="number" label="月度 PT 下载预算（GB，0=不限）" variant="outlined" density="comfortable" hide-details />
          </v-col>
          <v-col cols="12" sm="6" md="3">
            <v-text-field v-model.number="cfg.delay_cleanup_minutes" type="number" label="清理延迟冷却（分钟）" variant="outlined" density="comfortable" hide-details />
          </v-col>
          <v-col cols="12" md="6">
            <v-textarea
              v-model="siteRulesText"
              rows="2"
              variant="outlined"
              density="comfortable"
              label='按站点覆盖规则 JSON（如 {"M-Team": {"min_seed_hours": 168, "min_ratio": 1.0}}）'
              hide-details
            />
          </v-col>
        </v-row>
        <div class="d-flex justify-end mt-3">
          <v-btn color="primary" prepend-icon="mdi-content-save" class="pt115-action-btn" :loading="savingConfig" @click="saveConfig">
            保存策略参数
          </v-btn>
        </div>
      </v-card>
    </v-expand-transition>

    <!-- PT 站点贡献排行 -->
    <v-card variant="outlined" rounded="lg" class="mb-3">
      <v-card-title class="d-flex align-center justify-space-between py-3 px-4">
        <span class="text-subtitle-1 font-weight-bold">PT 站点流量与保种贡献排行</span>
        <v-chip size="small" color="primary" variant="tonal">{{ sites.length }} 个站点</v-chip>
      </v-card-title>
      <v-divider />
      <v-card-text v-if="!sites.length && !loading" class="text-center py-8 text-medium-emphasis">
        暂无 PT 站点下载/保种数据。请确认已在「辅助/观察」或插件配置中启用 qBittorrent 观察，然后点击上方「同步状态机」。
      </v-card-text>
      <div v-else class="pa-3 d-flex flex-column ga-2">
        <v-card
          v-for="site in sites"
          :key="site.site_name"
          variant="tonal"
          rounded="lg"
          class="pa-3"
        >
          <div class="d-flex flex-wrap align-center justify-space-between ga-2">
            <div class="d-flex align-center ga-2">
              <v-icon icon="mdi-server-network" color="primary" />
              <strong class="text-body-1">{{ site.site_name }}</strong>
              <v-chip size="small" color="info" variant="flat">{{ site.task_count }} 种子</v-chip>
              <v-chip v-if="site.seeding_count" size="small" color="success" variant="tonal">做种 {{ site.seeding_count }}</v-chip>
              <v-chip v-if="site.failed_count" size="small" color="error" variant="tonal">失败 {{ site.failed_count }}</v-chip>
            </div>
            <div class="d-flex flex-wrap align-center ga-3 pt115-meta-text">
              <span>下载 <strong>{{ fmtBytes(site.downloaded_bytes) }}</strong></span>
              <span class="text-success">上传 <strong>{{ fmtBytes(site.uploaded_bytes) }}</strong></span>
              <span class="text-warning">预计消耗 <strong>{{ fmtBytes(site.estimated_pt_usage_bytes) }}</strong></span>
              <span>分享率 <strong>{{ Number(site.avg_ratio || 0).toFixed(2) }}</strong></span>
              <span>累计保种 <strong>{{ fmtHours(site.total_seed_hours) }}</strong></span>
            </div>
          </div>
          <div v-if="site.free_download_bytes || site.discount_download_bytes" class="pt115-meta-text text-medium-emphasis mt-1">
            Free 流量 {{ fmtBytes(site.free_download_bytes) }} · 优惠流量 {{ fmtBytes(site.discount_download_bytes) }} · 种子总容量 {{ fmtBytes(site.total_size_bytes) }}
          </div>
        </v-card>
      </div>
    </v-card>

    <!-- 失败任务聚合与一键重试 -->
    <v-card variant="outlined" rounded="lg">
      <v-card-title class="d-flex align-center justify-space-between py-3 px-4">
        <span class="text-subtitle-1 font-weight-bold">失败任务聚合与一键重试</span>
        <v-chip size="small" :color="failedItems.length ? 'error' : 'success'" variant="tonal">
          {{ failedItems.length ? `${failedItems.length} 项待处理` : '全部正常' }}
        </v-chip>
      </v-card-title>
      <v-divider />
      <v-card-text v-if="!failedItems.length" class="text-center py-6 text-medium-emphasis">
        当前无上传失败、整理失败或校验失败的任务。
      </v-card-text>
      <div v-else class="pa-3 d-flex flex-column ga-2">
        <v-card
          v-for="item in failedItems"
          :key="item.pipeline_id"
          variant="outlined"
          rounded="lg"
          class="pa-3"
        >
          <div class="d-flex flex-wrap align-center justify-space-between ga-2">
            <div>
              <div class="d-flex flex-wrap align-center ga-2">
                <v-chip size="small" color="error" variant="flat">{{ item.state }}</v-chip>
                <strong class="text-body-1 pt-wrap-text">{{ item.title || item.info_hash }}</strong>
                <v-chip v-if="item.site_name" size="small" variant="tonal">{{ item.site_name }}</v-chip>
                <v-chip v-if="item.retry_count" size="small" color="warning" variant="tonal">已重试 {{ item.retry_count }} 次</v-chip>
              </div>
              <div class="pt115-meta-text text-error mt-1">
                失败原因：{{ item.last_error || '未知原因' }}
              </div>
            </div>
            <v-btn
              color="warning"
              variant="flat"
              size="small"
              prepend-icon="mdi-restart"
              class="pt115-action-btn"
              :loading="retryingId === item.pipeline_id"
              @click="retryTask(item)"
            >一键重试</v-btn>
          </div>
        </v-card>
      </div>
    </v-card>
  </div>
</template>
