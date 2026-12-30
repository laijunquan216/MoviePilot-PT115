<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { apiFor, failure } from './feedback.js'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const api = apiFor(props)
const url = path => `plugin/${props.pluginId}${path}`

const loading = ref(false)
const syncing = ref(false)
const resetting = ref(false)
const savingConfig = ref(false)
const error = ref('')
const notice = ref('')
const days = ref(0)

const stats = ref({ summary: {}, sites: [], stats_since_ms: 0 })
const configOpen = ref(false)
const siteRulesText = ref('{}')
const aliasesText = ref('{}')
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
const statsSinceLabel = computed(() => {
  const ms = Number(stats.value?.stats_since_ms || 0)
  if (!ms) return ''
  try {
    return new Date(ms).toLocaleString('zh-CN', { hour12: false })
  } catch {
    return ''
  }
})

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
  if (val >= 24) return `${(val / 24).toFixed(1)} 天`
  return `${val.toFixed(1)} 小时`
}

async function loadAll() {
  loading.value = true
  error.value = ''
  try {
    const [sRes, cRes] = await Promise.all([
      api.get(url('/pt/sites/stats'), { params: { days: days.value }, feedback: 'silent' }),
      api.get(url('/pt/config'), { feedback: 'silent' }),
    ])
    stats.value = sRes || { summary: {}, sites: [] }
    if (cRes?.config) {
      Object.assign(cfg, cRes.config)
      siteRulesText.value = JSON.stringify(cRes.config.site_seed_rules || {}, null, 2)
      aliasesText.value = JSON.stringify(cRes.config.tracker_site_aliases || {}, null, 2)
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
    notice.value = `已同步最新数据：共 ${res?.synced_tasks ?? 0} 个种子任务`
    await loadAll()
  } catch (err) {
    error.value = failure(err, '同步数据失败')
  } finally {
    syncing.value = false
  }
}

async function resetBaseline(clear = false) {
  resetting.value = true
  error.value = ''
  notice.value = ''
  try {
    await api.post(url('/pt/sites/stats/reset'), { clear }, { feedback: 'silent' })
    notice.value = clear ? '已恢复统计全部历史数据' : '已重置统计起点，现在起仅统计此后新增的下载与上传流量'
    await loadAll()
  } catch (err) {
    error.value = failure(err, '重置统计起点失败')
  } finally {
    resetting.value = false
  }
}

async function saveConfig() {
  savingConfig.value = true
  error.value = ''
  notice.value = ''
  let parsedRules = {}
  let parsedAliases = {}
  try {
    parsedRules = siteRulesText.value.trim() ? JSON.parse(siteRulesText.value) : {}
  } catch {
    savingConfig.value = false
    error.value = '按站点保种规则 JSON 格式有误，请检查括号与引号'
    return
  }
  try {
    parsedAliases = aliasesText.value.trim() ? JSON.parse(aliasesText.value) : {}
  } catch {
    savingConfig.value = false
    error.value = 'Tracker 域名合并映射 JSON 格式有误，请检查括号与引号'
    return
  }
  try {
    const payload = {
      observe_all_qb_torrents: cfg.observe_all_qb_torrents,
      count_ordinary_1x: cfg.count_ordinary_1x,
      min_seed_hours: cfg.min_seed_hours,
      min_ratio: cfg.min_ratio,
      delay_cleanup_minutes: cfg.delay_cleanup_minutes,
      min_free_disk_gb: cfg.min_free_disk_gb,
      max_concurrent_downloads: cfg.max_concurrent_downloads,
      max_inflight_tasks: cfg.max_inflight_tasks,
      pt_monthly_budget_gb: cfg.pt_monthly_budget_gb,
      batch_submit_size: cfg.batch_submit_size,
      site_seed_rules: parsedRules,
      tracker_site_aliases: parsedAliases,
    }
    await api.post(url('/pt/config'), payload, { feedback: 'silent' })
    notice.value = '保种与流量策略已保存'
    await loadAll()
  } catch (err) {
    error.value = failure(err, '保存策略失败')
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
        <v-btn :variant="days === 0 ? 'flat' : 'tonal'" :color="days === 0 ? 'primary' : 'default'" rounded="pill" class="pt115-pill-btn" @click="setDays(0)">全部时间</v-btn>
        <v-btn :variant="days === 7 ? 'flat' : 'tonal'" :color="days === 7 ? 'primary' : 'default'" rounded="pill" class="pt115-pill-btn" @click="setDays(7)">近 7 天</v-btn>
        <v-btn :variant="days === 30 ? 'flat' : 'tonal'" :color="days === 30 ? 'primary' : 'default'" rounded="pill" class="pt115-pill-btn" @click="setDays(30)">近 30 天</v-btn>
      </div>
      <div class="d-flex flex-wrap align-center ga-2">
        <v-btn color="primary" variant="flat" prepend-icon="mdi-sync" class="pt115-action-btn" :loading="syncing" @click="syncPipeline">同步最新数据</v-btn>
        <v-menu>
          <template #activator="{ props: menuProps }">
            <v-btn variant="text" prepend-icon="mdi-dots-horizontal" class="pt115-action-btn" :loading="resetting" v-bind="menuProps">更多操作</v-btn>
          </template>
          <v-list density="compact">
            <v-list-item prepend-icon="mdi-clock-start" title="重置统计起点" :disabled="resetting" @click="resetBaseline(false)" />
            <v-list-item v-if="statsSinceLabel" prepend-icon="mdi-history" title="恢复全部历史" :disabled="resetting" @click="resetBaseline(true)" />
          </v-list>
        </v-menu>
        <v-btn variant="tonal" prepend-icon="mdi-refresh" class="pt115-action-btn" :loading="loading" @click="loadAll">刷新</v-btn>
        <v-btn variant="outlined" :prepend-icon="configOpen ? 'mdi-chevron-up' : 'mdi-tune'" class="pt115-action-btn" @click="configOpen = !configOpen">
          {{ configOpen ? '收起站点与保种设置' : '站点归并与保种设置' }}
        </v-btn>
      </div>
    </div>
    <div v-if="statsSinceLabel" class="mb-2">
      <v-chip size="small" color="info" variant="tonal" prepend-icon="mdi-calendar-clock">
        当前统计起点：{{ statsSinceLabel }} 起（仅统计此后新增任务）
      </v-chip>
    </div>

    <v-card v-if="!sites.length && loading" variant="outlined" rounded="lg" class="pa-5 mb-3 pt115-stage-placeholder">
      <v-skeleton-loader type="heading, list-item-two-line, list-item-two-line" class="bg-transparent" />
    </v-card>
    <v-card v-else-if="!sites.length && !loading" variant="outlined" rounded="lg" class="pa-6 text-center mb-3 pt115-stage-placeholder">
      <v-icon icon="mdi-chart-bar" size="36" color="primary" class="mb-2" />
      <div class="text-subtitle-1 font-weight-bold mb-1">暂无站点统计数据</div>
      <div class="pt115-meta-text text-medium-emphasis mb-3">请确认已启用 qBittorrent 观察，然后同步最新数据。<span v-if="summary.actual_freed_bytes">已累计腾出本地空间 {{ fmtBytes(summary.actual_freed_bytes) }}。</span></div>
      <div><v-btn color="primary" variant="flat" prepend-icon="mdi-sync" class="pt115-action-btn" :loading="syncing" @click="syncPipeline">同步最新数据</v-btn></div>
    </v-card>

    <!-- KPI 概览卡片 -->
    <v-row v-if="sites.length || loading" dense class="mb-3">
      <v-col cols="12" sm="6" md="3">
        <v-card variant="outlined" rounded="lg" class="pa-3 h-100">
          <div class="pt115-kpi-label">已统计站点与种子</div>
          <div class="pt115-kpi-value mt-1">{{ summary.site_count || 0 }} 站 · {{ summary.task_count || 0 }} 个</div>
          <div class="pt115-meta-text text-medium-emphasis mt-1">
            正在做种 {{ summary.seeding_count || 0 }} 个 · 已核验 {{ summary.verified_count || 0 }} 个
          </div>
        </v-card>
      </v-col>
      <v-col cols="12" sm="6" md="3">
        <v-card variant="outlined" rounded="lg" class="pa-3 h-100">
          <div class="pt115-kpi-label">总下载 / 免费·计费·未知拆解</div>
          <div class="pt115-kpi-value mt-1">{{ fmtBytes(summary.downloaded_bytes) }}</div>
          <div class="pt115-meta-text mt-1">
            <span class="text-success">免费 {{ fmtBytes(summary.confirmed_free_bytes) }}</span> ·
            <span class="text-warning">{{ summary.has_estimated_billing ? '计费(估算)' : '计费' }} {{ fmtBytes(summary.billed_download_bytes) }}</span> ·
            <span class="text-medium-emphasis">未知 {{ fmtBytes(summary.unknown_promo_bytes) }}</span>
          </div>
          <div v-if="summary.discount_waived_bytes > 0" class="pt115-meta-text text-medium-emphasis">
            含确认优惠减免 {{ fmtBytes(summary.discount_waived_bytes) }}
          </div>
        </v-card>
      </v-col>
      <v-col cols="12" sm="6" md="3">
        <v-card variant="outlined" rounded="lg" class="pa-3 h-100">
          <div class="pt115-kpi-label">累计上传 & 综合分享率</div>
          <div class="pt115-kpi-value mt-1">{{ fmtBytes(summary.uploaded_bytes) }}</div>
          <div class="pt115-meta-text text-medium-emphasis mt-1">
            综合分享率 {{ Number(summary.overall_ratio || 0).toFixed(2) }}
          </div>
        </v-card>
      </v-col>
      <v-col cols="12" sm="6" md="3">
        <v-card variant="outlined" rounded="lg" class="pa-3 h-100">
          <div class="pt115-kpi-label">已腾出本地空间</div>
          <div class="pt115-kpi-value mt-1">{{ fmtBytes(summary.actual_freed_bytes) }}</div>
          <div class="pt115-meta-text text-medium-emphasis mt-1">
            逻辑清理 {{ fmtBytes(summary.logical_cleanup_bytes) }} · 已清旧种 {{ summary.torrent_cleaned_count || 0 }} 个
          </div>
        </v-card>
      </v-col>
    </v-row>

    <!-- 可展开保种与预算参数 -->
    <v-expand-transition>
      <v-card v-if="configOpen" variant="outlined" rounded="lg" class="pa-4 mb-3">
        <div class="text-subtitle-1 font-weight-bold mb-3">保种规则与流量预算设置</div>
        <v-row dense>
          <v-col cols="12" sm="6" md="3">
            <v-switch v-model="cfg.observe_all_qb_torrents" label="统计 qB 中全部保种" color="primary" hide-details density="comfortable" />
          </v-col>
          <v-col cols="12" sm="6" md="3">
            <v-switch v-model="cfg.count_ordinary_1x" label="普通种按 1 倍算消耗" color="primary" hide-details density="comfortable" />
          </v-col>
          <v-col cols="12" sm="6" md="3">
            <v-text-field v-model.number="cfg.min_seed_hours" type="number" label="默认最低保种（小时）" variant="outlined" density="comfortable" hide-details />
          </v-col>
          <v-col cols="12" sm="6" md="3">
            <v-text-field v-model.number="cfg.seed_buffer_hours" type="number" label="安全缓冲时长（小时）" variant="outlined" density="comfortable" hide-details />
          </v-col>
          <v-col cols="12" sm="6" md="3">
            <v-text-field v-model.number="cfg.min_ratio" type="number" step="0.1" label="最低分享率（0=不限）" variant="outlined" density="comfortable" hide-details />
          </v-col>
          <v-col cols="12" sm="6" md="3">
            <v-text-field v-model.number="cfg.min_free_disk_gb" type="number" label="硬盘最低剩余保护（GB）" variant="outlined" density="comfortable" hide-details />
          </v-col>
          <v-col cols="12" sm="6" md="3">
            <v-text-field v-model.number="cfg.max_concurrent_downloads" type="number" label="最多同时下载数" variant="outlined" density="comfortable" hide-details />
          </v-col>
          <v-col cols="12" sm="6" md="3">
            <v-text-field v-model.number="cfg.max_inflight_tasks" type="number" label="处理中任务上限" variant="outlined" density="comfortable" hide-details />
          </v-col>
          <v-col cols="12" sm="6" md="3">
            <v-text-field v-model.number="cfg.pt_monthly_budget_gb" type="number" label="每月下载预算（GB，0=不限）" variant="outlined" density="comfortable" hide-details />
          </v-col>
          <v-col cols="12" sm="6" md="3">
            <v-text-field v-model.number="cfg.delay_cleanup_minutes" type="number" label="核验后冷静期（分钟）" variant="outlined" density="comfortable" hide-details />
          </v-col>
          <v-col cols="12" md="6">
            <v-textarea
              v-model="siteRulesText"
              rows="2"
              variant="outlined"
              density="comfortable"
              label='按站点单独设保种规则 JSON（如 {"天空": {"min_seed_hours": 168, "min_ratio": 1.0}}）'
              hide-details
            />
          </v-col>
          <v-col cols="12" md="6">
            <v-textarea
              v-model="aliasesText"
              rows="2"
              variant="outlined"
              density="comfortable"
              label='自定义 Tracker 域名合并映射 JSON（如 {"chdbits.xyz": "彩虹岛", "cinefiles.info": "CineFiles"}）'
              hide-details
            />
          </v-col>
        </v-row>
        <div class="d-flex justify-end mt-3">
          <v-btn color="primary" prepend-icon="mdi-content-save" class="pt115-action-btn" :loading="savingConfig" @click="saveConfig">
            保存设置
          </v-btn>
        </div>
      </v-card>
    </v-expand-transition>

    <!-- PT 站点贡献排行 -->
    <v-card v-if="sites.length || loading" variant="outlined" rounded="lg">
      <v-card-title class="d-flex align-center justify-space-between py-3 px-4">
        <span class="pt115-section-title">
          <span class="pt115-icon-badge"><v-icon size="16" icon="mdi-chart-bar" /></span>
          <span>PT 站点下载 / 上传 / 分享率 / 保种排行</span>
        </span>
        <v-chip size="small" color="primary" variant="tonal">{{ sites.length }} 个站点</v-chip>
      </v-card-title>
      <v-divider />
      <v-card-text v-if="!sites.length && !loading" class="text-center py-8 text-medium-emphasis">
        暂无站点统计数据。请确认已启用 qBittorrent 观察，然后点击上方「同步最新数据」。
      </v-card-text>
      <div v-else class="pa-3 d-flex flex-column ga-2">
        <v-card v-for="site in sites" :key="site.site_name" variant="tonal" rounded="lg" class="pa-3">
          <div class="d-flex flex-wrap align-center justify-space-between ga-2">
            <div class="d-flex flex-wrap align-center ga-2">
              <v-icon icon="mdi-server-network" color="primary" />
              <strong class="text-body-1 pt-wrap-text">{{ site.site_name }}</strong>
              <v-chip size="small" color="info" variant="flat">{{ site.task_count }} 个种子</v-chip>
              <v-chip v-if="site.seeding_count" size="small" color="success" variant="tonal">做种中 {{ site.seeding_count }}</v-chip>
              <v-chip
                size="small"
                :color="site.ratio_risk === 'high' ? 'error' : (site.ratio_risk === 'medium' ? 'warning' : (site.ratio_risk === 'historical' ? 'secondary' : 'success'))"
                variant="tonal"
              >
                {{ site.ratio_risk === 'high' ? '分享率偏低' : (site.ratio_risk === 'medium' ? '分享率需关注' : (site.ratio_risk === 'historical' ? '历史老种' : '分享率健康')) }}
              </v-chip>
            </div>
            <div class="d-flex flex-wrap align-center ga-4 pt115-meta-text">
              <span>总下载 <strong>{{ fmtBytes(site.downloaded_bytes) }}</strong></span>
              <span class="text-success">确认免费 <strong>{{ fmtBytes(site.confirmed_free_bytes) }}</strong></span>
              <span class="text-warning">{{ site.has_estimated_billing ? '计费下载(估算)' : '计费下载' }} <strong>{{ fmtBytes(site.billed_download_bytes) }}</strong></span>
              <span v-if="site.unknown_promo_bytes > 0" class="text-medium-emphasis">未知 <strong>{{ fmtBytes(site.unknown_promo_bytes) }}</strong></span>
              <span class="text-success">已上传 <strong>{{ fmtBytes(site.uploaded_bytes) }}</strong></span>
              <span>分享率 <strong>{{ Number(site.avg_ratio || 0).toFixed(2) }}</strong></span>
              <span>保种 <strong>{{ fmtHours(site.total_seed_hours) }}</strong></span>
            </div>
          </div>
          <div v-if="site.discount_waived_bytes > 0" class="pt115-meta-text text-medium-emphasis mt-1">
            其中确认优惠减免（计入免费）：{{ fmtBytes(site.discount_waived_bytes) }}（免费 + 计费 + 未知 = 总下载）
          </div>
          <div v-else-if="site.unknown_promo_bytes > 0" class="pt115-meta-text text-medium-emphasis mt-1">
            未知促销流量（无促销证据，未打折估算）：{{ fmtBytes(site.unknown_promo_bytes) }}
          </div>
        </v-card>
      </div>
    </v-card>
  </div>
</template>
