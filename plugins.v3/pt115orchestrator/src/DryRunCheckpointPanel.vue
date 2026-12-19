<script setup>
// V0.4.1-T2 交互式 Dry-Run 模拟执行与 SQLite 断点/逆序回滚预览面板。
import { computed, onMounted, ref } from 'vue'
import Feedback from './Feedback.vue'
import { failure, request } from './feedback.js'
import {
  buildDryRunPayload,
  formatRollbackPreview,
  normalizeCheckpointList,
} from './dryRunCheckpoints.js'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })

const loading = ref(false)
const running = ref(false)
const feedback = ref(null)
const checkpoints = ref([])
const planId = ref('dryrun-demo-1')
const itemIdsText = ref('item-1, item-2, item-3')
const failIdsText = ref('')
const unknownIdsText = ref('')

const base = computed(() => `plugin/${props.pluginId}`)

async function loadCheckpoints() {
  loading.value = true
  try {
    const raw = await request(props.api.get(`${base.value}/packages/checkpoints`))
    checkpoints.value = normalizeCheckpointList(raw)
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '加载断点检查点') }
  } finally {
    loading.value = false
  }
}

async function runMode(mode) {
  running.value = true
  feedback.value = null
  try {
    const payload = buildDryRunPayload({
      planId: planId.value,
      itemIds: itemIdsText.value,
      mode,
      failIds: failIdsText.value,
      unknownIds: unknownIdsText.value,
    })
    await request(props.api.post(`${base.value}/packages/checkpoints/dry-run`, payload))
    await loadCheckpoints()
    const labels = { run: 'Dry-Run 模拟执行', rollback: '逆序回滚演练', reconcile: '未知项对账收敛' }
    feedback.value = { type: 'success', text: `${labels[mode]}已完成（仅写本地 SQLite 检查点，真实 115 写入 = 0）` }
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '运行 Dry-Run 演练') }
  } finally {
    running.value = false
  }
}

onMounted(loadCheckpoints)
</script>

<template>
  <v-card variant="outlined" class="pa-4">
    <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
      <div>
        <h2 class="text-h6">Dry-Run 模拟与断点回滚视图</h2>
        <p class="text-body-2 text-medium-emphasis mb-0">
          可视化查看 SQLite 检查点、失败恢复续跑与逆序回滚顺序。全程纯内存演练，真实 115 写入 = 0。
        </p>
      </div>
      <v-btn variant="tonal" size="small" :loading="loading" @click="loadCheckpoints">刷新检查点</v-btn>
    </div>

    <Feedback v-if="feedback" :type="feedback.type" :text="feedback.text" class="mb-3" />

    <div class="d-flex flex-wrap ga-2 mb-3">
      <v-text-field v-model="planId" label="模拟计划 ID" density="compact" variant="outlined" hide-details />
      <v-text-field v-model="itemIdsText" label="条目 ID（逗号分隔）" density="compact" variant="outlined" hide-details />
      <v-text-field v-model="failIdsText" label="模拟失败项（可选）" density="compact" variant="outlined" hide-details />
      <v-text-field v-model="unknownIdsText" label="保留 unknown 项（可选）" density="compact" variant="outlined" hide-details />
    </div>

    <div class="d-flex flex-wrap ga-2 mb-3">
      <v-btn size="small" variant="tonal" :loading="running" @click="runMode('run')">执行 / 续跑 Dry-Run</v-btn>
      <v-btn size="small" variant="outlined" :loading="running" @click="runMode('rollback')">逆序回滚演练</v-btn>
      <v-btn size="small" variant="text" :loading="running" @click="runMode('reconcile')">对账收敛 unknown</v-btn>
    </div>

    <v-table v-if="checkpoints.length" density="compact">
      <thead>
        <tr>
          <th>计划 ID</th>
          <th>已完成</th>
          <th>失败</th>
          <th>保留 unknown</th>
          <th>逆序回滚预览</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in checkpoints" :key="row.plan_id">
          <td class="font-weight-medium">{{ row.plan_id }}</td>
          <td>{{ row.counts.done }}</td>
          <td>{{ row.counts.failed }}</td>
          <td>{{ row.counts.unknown }}</td>
          <td class="text-body-2">{{ formatRollbackPreview(row) }}</td>
        </tr>
      </tbody>
    </v-table>
    <p v-else class="text-body-2 text-medium-emphasis mb-0">暂无持久化模拟检查点。</p>
  </v-card>
</template>
