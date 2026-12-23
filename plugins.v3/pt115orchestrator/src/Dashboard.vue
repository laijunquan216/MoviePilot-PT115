<script setup>
import { computed } from 'vue'
import ByteValue from './ByteValue.vue'
import { modes, ratio } from './presentation.js'

const props = defineProps({ summary: { type: Object, required: true }, coverage: { type: Object, required: true }, globalUpload: Object })
const metrics = computed(() => [
  { label: '已观察任务', icon: 'mdi-download-outline', color: 'primary', value: props.summary.task_count,
    detail: `${props.summary.resource_count} 个已识别影视资源` },
  { label: '历史基线', icon: 'mdi-timeline-clock-outline', color: 'info', bytes: props.summary.baseline_bytes,
    detail: props.summary.baseline_bytes == null ? '首次样本没有可用下载计数' : '加入观察时已有的数据量' },
  { label: '观察期实际下载增量', icon: 'mdi-chart-timeline-variant', color: 'success',
    bytes: props.summary.download_increment_bytes,
    detail: props.summary.download_increment_bytes == null ? '缺少连续的 qB 下载计数'
      : `${props.summary.download_increment_intervals} 个计数区间` },
  { label: '预计 PT 消耗', icon: 'mdi-chart-donut', color: 'warning', bytes: props.summary.estimated_bytes,
    detail: ({ no_tasks: '当前范围无任务', baseline_only: '仅有历史基线，尚无可归因增量',
      no_attributable_discount: '缺少站点倍率或区间归因证据' })[props.summary.estimated_reason]
      || '按有证据的优惠倍率估算' },
])
const counts = computed(() => props.summary.upload || {})
const total = computed(() => Object.values(counts.value).reduce((sum, n) => sum + n, 0))
const breakdown = [
  ['SUCCESS', '已观察成功', 'success'], ['UPLOADING', '上传中', 'info'],
  ['FAILED', '失败', 'error'], ['TIMED_OUT', '超时待核查', 'warning'], ['UNKNOWN', '未知', 'secondary'],
]
</script>

<template>
  <div class="summary-grid">
    <v-card v-for="metric in metrics" :key="metric.label" variant="tonal" :color="metric.color" class="summary-card">
      <v-card-text>
        <div class="metric-heading"><span>{{ metric.label }}</span><v-icon :icon="metric.icon" size="21" /></div>
        <div class="metric-value">
          <ByteValue v-if="'bytes' in metric" :value="metric.bytes" :missing="metric.detail" />
          <span v-else>{{ metric.value ?? '—' }}</span>
        </div>
        <div class="metric-note">{{ metric.detail }}</div>
      </v-card-text>
    </v-card>
  </div>
  <div class="summary-columns">
    <v-card variant="outlined">
      <v-card-title>
        <span class="pt115-section-title">
          <span class="pt115-icon-badge"><v-icon size="16" icon="mdi-cloud-upload-outline" /></span>
          <span>PT 关联上传观察</span>
        </span>
      </v-card-title>
      <v-card-text>
        <div class="ratio-row">
          <div><small>视频上传成功率</small><strong>{{ ratio(summary.video_upload_rate) }}</strong></div>
          <div><small>已归属秒传成功率</small><strong>{{ ratio(summary.instant_rate) }}</strong></div>
        </div>
        <div v-if="total" class="distribution" aria-label="文件上传结果分布">
          <div v-for="[key, label, color] in breakdown" :key="key" class="distribution-row">
            <span>{{ label }}</span>
            <v-progress-linear :model-value="(counts[key] || 0) / total * 100" :color="color" bg-color="on-surface" :bg-opacity=".12" rounded height="7"
              :aria-label="label" />
            <strong>{{ counts[key] || 0 }}</strong>
          </div>
        </div>
        <v-empty-state v-else compact headline="当前没有文件观察样本" />
        <div v-if="summary.upload_rate?.numerator" class="mode-summary">
          <v-chip v-for="(label, key) in { ...modes, UNKNOWN: '方式未知' }" :key="key" size="small" variant="tonal">
            {{ label }} {{ summary.upload_modes?.[key] || 0 }}
          </v-chip>
        </div>
      </v-card-text>
    </v-card>
    <v-card variant="outlined">
      <v-card-title>
        <span class="pt115-section-title">
          <span class="pt115-icon-badge pt115-icon-badge--pink"><v-icon size="16" icon="mdi-radar" /></span>
          <span>观察覆盖</span>
        </span>
      </v-card-title>
      <v-card-text>
        <v-list density="compact" class="coverage-list">
          <v-list-item title="待 qB 观察" :subtitle="`${summary.pending_qb} 个任务`" prepend-icon="mdi-cloud-download-outline" />
          <v-list-item title="无法归属的上传结果" :subtitle="`${coverage.unassigned_upload_events} 条`" prepend-icon="mdi-link-off" />
          <v-list-item title="PT 倍率或归因未知" :subtitle="`${summary.unknown_tasks} 个任务 · ${summary.unknown_size_intervals} 个容量未知区间`" prepend-icon="mdi-percent-outline" />
          <v-list-item title="来源覆盖缺口" :subtitle="`${coverage.open_gaps} 项`" prepend-icon="mdi-information-outline" />
        </v-list>
        <v-expansion-panels v-if="coverage.gaps?.length" variant="accordion">
          <v-expansion-panel title="查看缺口">
            <v-expansion-panel-text>
              <p v-for="gap in coverage.gaps" :key="`${gap.source}-${gap.reason}`">{{ gap.source }} · {{ gap.reason }}</p>
            </v-expansion-panel-text>
          </v-expansion-panel>
        </v-expansion-panels>
      </v-card-text>
    </v-card>
  </div>
  <v-expansion-panels variant="accordion" class="dashboard-detail">
    <v-expansion-panel title="详细证据（全局上传观察与容量明细）">
      <v-expansion-panel-text>
  <v-card v-if="globalUpload" variant="outlined">
    <v-card-title>全局 115 上传观察</v-card-title>
    <v-card-text class="capacity-grid">
      <div><small>观察到的视频尝试</small>{{ globalUpload.attempts }}</div>
      <div><small>成功 / 失败 / 上传中</small>{{ globalUpload.results.SUCCESS || 0 }} / {{ globalUpload.results.FAILED || 0 }} / {{ globalUpload.results.UPLOADING || 0 }}</div>
      <div><small>视频终态成功率（成功 / 成功与失败）</small>{{ ratio(globalUpload.success_rate) }}</div>
      <div><small>视频成功终态 · 确认普通 / 方式未知</small>{{ globalUpload.modes.NORMAL || 0 }} / {{ globalUpload.modes.UNKNOWN || 0 }}</div>
      <div><small>实际唯一文件数</small>{{ globalUpload.unique_files ?? '未知，重试可能重复' }}</div>
      <div><small>确定秒传及转秒传</small>未知，缺少可靠尝试标识</div>
      <div><small>直接秒传 / 转秒传日志（所有类型）</small>{{ globalUpload.instant_markers ?? '未知' }} / {{ globalUpload.converted_markers ?? '未知' }}</div>
      <div><small>302 地址解析（不计上传）</small>{{ globalUpload.redirect_markers ?? '未知' }}</div>
      <div><small>秒传标记合计（含转秒传，按日志条数）</small>{{ globalUpload.instant_evidence }}</div>
      <div><small>已关联 / 未归属视频终态</small>{{ globalUpload.linked_terminals }} / {{ globalUpload.unassigned_terminals }}</div>
      <div><small>可确认的上传容量</small><ByteValue :value="globalUpload.confirmed_bytes" /></div>
      <div><small>已记录日志范围</small>{{ globalUpload.window.start || globalUpload.window.end ? '应用当前日期筛选' : '全部已记录日期' }} · {{ globalUpload.open_gaps }} 项缺口</div>
    </v-card-text>
  </v-card>
  <v-card variant="outlined" class="capacity-card">
    <v-card-title>容量明细</v-card-title>
    <v-card-text class="capacity-grid">
      <div v-for="[key, label] in [['total_bytes', '全种容量'], ['selected_bytes', '选中文件'], ['completed_bytes', '已知完成量']]" :key="key">
        <small>{{ label }}</small>
        <ByteValue :value="summary.task_capacity?.[key]?.bytes" />
      </div>
      <div><small>免费种下载</small><ByteValue :value="summary.attributed_intervals ? summary.free_bytes : null" /></div>
      <div><small>优惠种下载</small><ByteValue :value="summary.attributed_intervals ? summary.discounted_bytes : null" /></div>
      <div><small>归属未知的可计量下载</small><ByteValue :value="summary.unknown_tasks ? summary.unknown_bytes : null" /></div>
    </v-card-text>
  </v-card>
      </v-expansion-panel-text>
    </v-expansion-panel>
  </v-expansion-panels>
</template>

<style scoped>
.summary-grid { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:12px; }
.summary-columns { display:grid; grid-template-columns: minmax(0, 1.35fr) minmax(0, 1fr); gap:12px; align-items:start; }
.metric-heading { display:flex; align-items:center; justify-content:space-between; gap:4px; font-size:.875rem; }
.metric-value { margin:.6rem 0 .45rem; font-size:clamp(1.25rem,2.4vw,2rem); font-weight:700; font-variant-numeric:tabular-nums; line-height:1.15; white-space:nowrap; }
.metric-note { font-size:.79rem; min-height:2.55em; }
.ratio-row { display:flex; flex-wrap:wrap; gap:.75rem 1.5rem; }
.ratio-row strong,.ratio-row small { display:block; }
.distribution { display:grid; gap:.65rem; margin-top:1rem; }
.distribution-row { display:grid; grid-template-columns:6rem minmax(0,1fr) 2rem; gap:.45rem; align-items:center; }
.mode-summary { display:flex; flex-wrap:wrap; gap:.3rem; margin-top:.85rem; }
.capacity-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(8rem,1fr)); gap:.8rem; }
.capacity-grid small { display:block; opacity:.8; }
.coverage-list { background:transparent; }
.dashboard-detail { margin-top:12px; }
.dashboard-detail :deep(.v-expansion-panel-text__wrapper) { display:grid; gap:12px; padding:12px; }
:deep(.v-expansion-panel-text__wrapper) { overflow-wrap:anywhere; }
@media(max-width:850px) { .summary-grid {grid-template-columns:repeat(2,minmax(0,1fr));} }
@media(max-width:560px) { .summary-columns {grid-template-columns:1fr;} .metric-heading{font-size:.77rem;} }
</style>
