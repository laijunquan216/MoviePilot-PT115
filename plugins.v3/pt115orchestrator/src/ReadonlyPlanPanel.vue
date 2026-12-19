<script setup>
// V0.4.1 只读索引整理计划面板：按版本动作筛选并持久化本地人工复核状态。
import { computed, onMounted, ref } from 'vue'
import Feedback from './Feedback.vue'
import { failure, request } from './feedback.js'
import {
  ACTION_FILTERS,
  REVIEW_STATUS_OPTIONS,
  actionLabel,
  buildPlanQuery,
  buildReviewPayload,
  formatConflictSummary,
  normalizePlanResponse,
  reviewStatusLabel,
} from './readonlyPlan.js'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })

const loading = ref(false)
const savingId = ref('')
const feedback = ref(null)
const plan = ref(null)
const actionFilter = ref('')
const reviewFilter = ref('')
const page = ref(1)
const selectedItem = ref(null)
const pageSize = 20

const base = computed(() => `plugin/${props.pluginId}`)
const totalPages = computed(() => {
  const total = plan.value?.filteredTotal || 0
  return Math.max(1, Math.ceil(total / pageSize))
})

async function loadPlan(resetPage = false) {
  if (resetPage) page.value = 1
  loading.value = true
  feedback.value = null
  try {
    const raw = await request(props.api.get(`${base.value}/packages/readonly-plan`, {
      params: buildPlanQuery({
        action: actionFilter.value,
        reviewStatus: reviewFilter.value,
        page: page.value,
        pageSize,
      }),
    }))
    plan.value = normalizePlanResponse(raw)
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '加载只读整理计划') }
  } finally {
    loading.value = false
  }
}

async function updateReview(item, nextStatus) {
  const oid = String(item.object_id)
  savingId.value = oid
  feedback.value = null
  try {
    const payload = buildReviewPayload(oid, nextStatus, item.review_note || '')
    await request(props.api.post(`${base.value}/packages/readonly-plan/review`, payload))
    await loadPlan(false)
    if (selectedItem.value && String(selectedItem.value.object_id) === oid) {
      selectedItem.value = plan.value?.items.find(row => String(row.object_id) === oid) || null
    }
    feedback.value = { type: 'success', text: `对象 ${oid} 已标记为「${reviewStatusLabel(nextStatus)}」（仅保存本地复核状态，不执行任何写入）` }
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '保存人工复核状态') }
  } finally {
    savingId.value = ''
  }
}

onMounted(() => loadPlan(true))
</script>

<template>
  <v-card variant="outlined" class="pa-4">
    <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
      <div>
        <h2 class="text-h6">只读索引整理计划（V0.4.1）</h2>
        <p class="text-body-2 text-medium-emphasis mb-0">
          严格只读预览（真实 115 写入 = 0，全部条目禁止自动执行），支持按版本动作筛选与本地 SQLite 人工复核状态流转。
        </p>
      </div>
      <v-btn variant="tonal" size="small" :loading="loading" @click="loadPlan(false)">刷新计划</v-btn>
    </div>

    <Feedback v-if="feedback" :type="feedback.type" :text="feedback.text" class="mb-3" />

    <div v-if="plan" class="d-flex flex-wrap ga-2 mb-3">
      <v-chip size="small" variant="tonal">索引文件 {{ plan.indexedCounts.total_files || 0 }}</v-chip>
      <v-chip size="small" variant="tonal">待处理 {{ plan.summary.total_items || 0 }}</v-chip>
      <v-chip size="small" variant="tonal">精确重复 {{ plan.summary.exact_duplicates || 0 }}</v-chip>
      <v-chip size="small" variant="tonal">疑似重复 {{ plan.summary.suspected_duplicates || 0 }}</v-chip>
      <v-chip size="small" variant="tonal">建议共存 {{ plan.summary.version_coexist || 0 }}</v-chip>
      <v-chip size="small" variant="tonal" color="warning">待复核 {{ plan.reviewCounts.pending || 0 }}</v-chip>
      <v-chip size="small" variant="tonal" color="success">已核对 {{ plan.reviewCounts.approved || 0 }}</v-chip>
      <v-chip size="small" variant="tonal" color="error">需修订 {{ plan.reviewCounts.needs_revision || 0 }}</v-chip>
      <v-chip size="small" variant="outlined">允许执行 {{ plan.summary.allowed || 0 }}</v-chip>
    </div>

    <div class="d-flex flex-wrap ga-2 mb-3">
      <v-btn
        v-for="opt in ACTION_FILTERS"
        :key="opt.value || 'all'"
        size="x-small"
        :variant="actionFilter === opt.value ? 'flat' : 'outlined'"
        @click="actionFilter = opt.value; loadPlan(true)"
      >
        {{ opt.label }}
      </v-btn>
    </div>

    <div class="d-flex flex-wrap ga-2 mb-3">
      <v-btn
        size="x-small"
        :variant="reviewFilter === '' ? 'flat' : 'outlined'"
        @click="reviewFilter = ''; loadPlan(true)"
      >
        全部复核状态
      </v-btn>
      <v-btn
        v-for="opt in REVIEW_STATUS_OPTIONS"
        :key="opt.value"
        size="x-small"
        :variant="reviewFilter === opt.value ? 'flat' : 'outlined'"
        @click="reviewFilter = opt.value; loadPlan(true)"
      >
        {{ opt.label }}
      </v-btn>
    </div>

    <v-table v-if="plan && plan.items.length" density="compact">
      <thead>
        <tr>
          <th>对象</th>
          <th>动作 / 关系</th>
          <th>冲突与预检原因</th>
          <th>执行门禁</th>
          <th>人工复核</th>
          <th>操作</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="item in plan.items" :key="item.object_id">
          <td>
            <div class="font-weight-medium">{{ item.name }}</div>
            <div class="text-caption text-medium-emphasis">#{{ item.object_id }} · {{ item.file_role }}</div>
          </td>
          <td>
            <div>{{ actionLabel(item.version_advice?.action) }}</div>
            <div class="text-caption text-medium-emphasis">{{ item.version_advice?.relation || '未知' }}</div>
          </td>
          <td class="text-body-2">{{ formatConflictSummary(item) }}</td>
          <td>
            <v-chip size="x-small" variant="outlined">
              {{ item.actual_eligible ? '只读禁止' : '资格=0 禁止' }}
            </v-chip>
          </td>
          <td>
            <v-chip size="x-small" variant="tonal">{{ reviewStatusLabel(item.review_status) }}</v-chip>
          </td>
          <td>
            <div class="d-flex flex-wrap ga-1">
              <v-btn size="x-small" variant="text" @click="selectedItem = item">证据</v-btn>
              <v-btn
                size="x-small"
                variant="tonal"
                :loading="savingId === String(item.object_id)"
                @click="updateReview(item, 'approved')"
              >
                已核对
              </v-btn>
              <v-btn
                size="x-small"
                variant="outlined"
                :loading="savingId === String(item.object_id)"
                @click="updateReview(item, 'needs_revision')"
              >
                需修订
              </v-btn>
            </div>
          </td>
        </tr>
      </tbody>
    </v-table>
    <p v-else-if="plan" class="text-body-2 text-medium-emphasis mb-0">当前筛选条件下暂无只读计划条目。</p>

    <div v-if="plan && totalPages > 1" class="d-flex align-center justify-end ga-2 mt-3">
      <v-btn size="x-small" variant="outlined" :disabled="page <= 1" @click="page -= 1; loadPlan(false)">上一页</v-btn>
      <span class="text-caption">{{ page }} / {{ totalPages }}</span>
      <v-btn size="x-small" variant="outlined" :disabled="page >= totalPages" @click="page += 1; loadPlan(false)">下一页</v-btn>
    </div>

    <v-alert v-if="selectedItem" type="info" variant="tonal" class="mt-3">
      <div class="d-flex justify-space-between align-center mb-1">
        <strong>对象 #{{ selectedItem.object_id }} 版本与预检证据</strong>
        <v-btn size="x-small" variant="text" @click="selectedItem = null">关闭</v-btn>
      </div>
      <div class="text-body-2">版本说明：{{ selectedItem.version_advice?.reason || '无' }}</div>
      <div class="text-body-2">冲突原因：{{ selectedItem.conflict_reason || '无冲突（仅只读禁止执行）' }}</div>
      <div class="text-body-2">建议目标：{{ selectedItem.target || '未分配目标路径' }}</div>
      <div class="text-caption mt-1">
        精确重复（库/包）：{{ selectedItem.duplicates?.exact_library?.length || 0 }} / {{ selectedItem.duplicates?.exact_package?.length || 0 }}
        · 疑似重复（库/包）：{{ selectedItem.duplicates?.suspected_library?.length || 0 }} / {{ selectedItem.duplicates?.suspected_package?.length || 0 }}
      </div>
    </v-alert>
  </v-card>
</template>
