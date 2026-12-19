<script setup>
import { computed, ref } from 'vue'
import Feedback from './Feedback.vue'
import { failure, request } from './feedback.js'
import { DECISION_FILTERS, filterScreenedItems, formatUpgradeDelta } from './coreLoop.js'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const emit = defineEmits(['executed'])

const loading = ref(false)
const executing = ref(false)
const feedback = ref(null)
const decisionFilter = ref('')
const result = ref(null)
const selectedIds = ref([])

const base = computed(() => `plugin/${props.pluginId}`)
const visibleItems = computed(() => filterScreenedItems(result.value?.items || [], decisionFilter.value))
const selectedTasks = computed(() => (result.value?.items || []).filter(
  row => selectedIds.value.includes(row.object_id) && (row.decision === 'ADD' || row.decision === 'UPGRADE'),
))

async function runScreen() {
  loading.value = true
  feedback.value = null
  try {
    result.value = await request(props.api.post(`${base.value}/core/screen`, {}))
    selectedIds.value = (result.value.items || [])
      .filter(row => row.decision === 'ADD' || row.decision === 'UPGRADE')
      .map(row => row.object_id)
    const scan = result.value?.scan || {}
    if (Number(result.value?.summary?.total || 0) === 0) {
      feedback.value = {
        type: 'warning',
        text: scan.reason || `已扫描 ${scan.scanned_dirs || 0} 个目录、发现 ${scan.video_files || 0} 个视频，暂无可筛选项目。`,
      }
    } else {
      feedback.value = {
        type: 'success',
        text: `实时扫描完成：已扫描 ${scan.scanned_dirs || 0} 个目录、发现 ${scan.video_files || 0} 个视频，新增 ${result.value.summary.add}、洗版 ${result.value.summary.upgrade}、留在原大包 ${result.value.summary.keep_in_package}。`,
      }
    }
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '大包三态筛选') }
  } finally {
    loading.value = false
  }
}

async function runDryExecute() {
  if (!selectedTasks.value.length) return
  executing.value = true
  feedback.value = null
  try {
    const res = await request(props.api.post(`${base.value}/core/execute`, { tasks: selectedTasks.value }))
    feedback.value = { type: 'success', text: `沙箱演练批次 ${res.run_id} 完成（成功 ${res.counts.done}，真实 115 写入 = 0）` }
    emit('executed', res)
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '执行沙箱闭环') }
  } finally {
    executing.value = false
  }
}
</script>

<template>
  <v-card variant="outlined" class="pa-4">
    <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
      <div>
        <h2 class="text-h6">大包扫描与三态筛选</h2>
        <p class="text-body-2 text-medium-emphasis mb-0">
          实时递归扫描配置的 115 资源大包目录，调用 MP 原生识别与优先级规则组判定「新增入库 / 洗版替换 / 留在原大包」。
        </p>
      </div>
      <div class="d-flex ga-2">
        <v-btn size="small" variant="tonal" prepend-icon="mdi-radar" :loading="loading" @click="runScreen">开始扫描筛选</v-btn>
        <v-btn size="small" color="primary" :disabled="!selectedTasks.length || loading" :loading="executing" @click="runDryExecute">
          沙箱演练已选 ({{ selectedTasks.length }})
        </v-btn>
      </div>
    </div>

    <div v-if="loading" class="mb-3">
      <v-progress-linear indeterminate color="primary" class="mb-1" />
      <p class="text-caption text-medium-emphasis mb-0">正在实时递归扫描 115 大包目录并匹配优先级规则组（已启用 115 防风控节流），请稍候…</p>
    </div>

    <Feedback v-if="feedback" :type="feedback.type" :text="feedback.text" class="mb-3" />

    <div v-if="result" class="d-flex flex-wrap ga-2 mb-3">
      <v-chip v-if="result.scan" size="small" variant="outlined">已扫目录 {{ result.scan.scanned_dirs || 0 }}</v-chip>
      <v-chip v-if="result.scan" size="small" variant="outlined">视频数 {{ result.scan.video_files || 0 }}</v-chip>
      <v-chip size="small" variant="tonal">总计 {{ result.summary.total }}</v-chip>
      <v-chip size="small" color="success" variant="tonal">新增入库 {{ result.summary.add }}</v-chip>
      <v-chip size="small" color="info" variant="tonal">洗版替换 {{ result.summary.upgrade }}</v-chip>
      <v-chip size="small" variant="outlined">留在原大包 {{ result.summary.keep_in_package }}</v-chip>
    </div>

    <div class="d-flex flex-wrap ga-2 mb-3">
      <v-btn
        v-for="opt in DECISION_FILTERS"
        :key="opt.value || 'all'"
        size="x-small"
        :variant="decisionFilter === opt.value ? 'flat' : 'outlined'"
        @click="decisionFilter = opt.value"
      >
        {{ opt.label }}
      </v-btn>
    </div>

    <v-table v-if="visibleItems.length" density="compact">
      <thead>
        <tr>
          <th>选中</th>
          <th>文件</th>
          <th>三态判定</th>
          <th>档位对比</th>
          <th>决策说明 / 目标路径</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="item in visibleItems" :key="item.object_id">
          <td>
            <input
              v-if="item.decision === 'ADD' || item.decision === 'UPGRADE'"
              v-model="selectedIds"
              type="checkbox"
              :value="item.object_id"
            />
          </td>
          <td class="text-body-2">{{ item.name }}</td>
          <td><v-chip size="x-small" variant="tonal">{{ item.decision_label }}</v-chip></td>
          <td>{{ formatUpgradeDelta(item) }}</td>
          <td>
            <div class="text-body-2">{{ item.reason }}</div>
            <div v-if="item.target?.target_path" class="text-caption text-medium-emphasis">目标：{{ item.target.target_path }}</div>
            <div v-if="item.staging_path" class="text-caption text-medium-emphasis">旧版暂存：{{ item.staging_path }}</div>
          </td>
        </tr>
      </tbody>
    </v-table>
    <p v-else class="text-body-2 text-medium-emphasis mb-0">点击「开始扫描筛选」查看大包内各文件的三态判定结果。</p>
  </v-card>
</template>
