<script setup>
import { computed, onMounted, ref } from 'vue'
import Feedback from './Feedback.vue'
import { failure, request } from './feedback.js'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const loading = ref(false)
const rolling = ref('')
const feedback = ref(null)
const runs = ref([])

const base = computed(() => `plugin/${props.pluginId}`)

async function loadRuns() {
  loading.value = true
  try {
    const data = await request(props.api.get(`${base.value}/core/executions`))
    runs.value = Array.isArray(data.items) ? data.items : []
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '加载执行记录') }
  } finally {
    loading.value = false
  }
}

async function rollbackRun(runId) {
  rolling.value = runId
  feedback.value = null
  try {
    const res = await request(props.api.post(`${base.value}/core/executions/${runId}/rollback`, {}))
    feedback.value = { type: 'success', text: `批次 ${res.run_id} 已按逆序回滚 ${res.reverted_work_keys.length} 项（真实 115 写入 = 0）` }
    await loadRuns()
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '逆序回滚批次') }
  } finally {
    rolling.value = ''
  }
}

defineExpose({ loadRuns })
onMounted(loadRuns)
</script>

<template>
  <v-card variant="outlined" class="pa-4">
    <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
      <div>
        <h2 class="text-h6">执行记录与一键逆序回滚</h2>
        <p class="text-body-2 text-medium-emphasis mb-0">记录每次 115 移动、洗版暂存、STRM 生成与 MP 刮削状态，支持事后按逆序完整回滚。</p>
      </div>
      <v-btn size="small" variant="tonal" :loading="loading" @click="loadRuns">刷新记录</v-btn>
    </div>

    <Feedback v-if="feedback" :type="feedback.type" :text="feedback.text" class="mb-3" />

    <div v-if="runs.length" class="d-flex flex-column ga-3">
      <v-card v-for="run in runs" :key="run.run_id" variant="tonal" class="pa-3">
        <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-2">
          <div>
            <strong>{{ run.run_id }}</strong>
            <v-chip size="x-small" class="ml-2">{{ run.status }}</v-chip>
            <span class="text-caption ml-2">完成 {{ run.done_steps }} / 失败 {{ run.failed_steps }} / 回滚 {{ run.rolled_back_steps }}</span>
          </div>
          <v-btn
            v-if="run.done_steps > 0"
            size="x-small"
            variant="outlined"
            :loading="rolling === run.run_id"
            @click="rollbackRun(run.run_id)"
          >
            逆序回滚本批次
          </v-btn>
        </div>
        <v-table v-if="run.steps?.length" density="compact">
          <thead>
            <tr>
              <th>#</th>
              <th>作品</th>
              <th>决策</th>
              <th>状态</th>
              <th>目标 / 暂存 / STRM</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="step in run.steps" :key="`${run.run_id}-${step.step_order}`">
              <td>{{ step.step_order }}</td>
              <td>{{ step.work_key }}</td>
              <td>{{ step.decision }}</td>
              <td>{{ step.status }}</td>
              <td class="text-caption">
                <div>目标：{{ step.target_path }}</div>
                <div v-if="step.staging_path">旧版暂存：{{ step.staging_path }}</div>
                <div v-if="step.strm_path">STRM：{{ step.strm_path }}（刮削={{ step.scraped ? '已触发' : '否' }}）</div>
              </td>
            </tr>
          </tbody>
        </v-table>
      </v-card>
    </div>
    <p v-else class="text-body-2 text-medium-emphasis mb-0">暂无执行记录。</p>
  </v-card>
</template>
