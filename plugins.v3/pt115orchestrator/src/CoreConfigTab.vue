<script setup>
import { computed, onMounted, ref } from 'vue'
import Feedback from './Feedback.vue'
import { failure, request } from './feedback.js'
import { buildCoreConfigPayload } from './coreLoop.js'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const loading = ref(false)
const saving = ref(false)
const feedback = ref(null)
const ruleGroups = ref([])
const form = ref({
  u115_storage: '',
  u115_library_roots_text: '',
  u115_package_roots_text: '',
  local_strm_root: '',
  u115_staging_root: '',
  priority_rule_group: '',
  strm_helper_origin: '',
  strm_url_format: 'pickcode',
  real_115_write_enabled: false,
})

const base = computed(() => `plugin/${props.pluginId}`)

async function loadConfig() {
  loading.value = true
  try {
    const data = await request(props.api.get(`${base.value}/core/config`))
    const cfg = data.config || {}
    ruleGroups.value = Array.isArray(data.rule_groups) ? data.rule_groups : []
    form.value = {
      u115_storage: cfg.u115_storage || '',
      u115_library_roots_text: (cfg.u115_library_roots || []).join('\n'),
      u115_package_roots_text: (cfg.u115_package_roots || []).join('\n'),
      local_strm_root: cfg.local_strm_root || '',
      u115_staging_root: cfg.u115_staging_root || '',
      priority_rule_group: cfg.priority_rule_group || '',
      strm_helper_origin: cfg.strm_helper_origin || '',
      strm_url_format: cfg.strm_url_format || 'pickcode',
      real_115_write_enabled: Boolean(cfg.real_115_write_enabled),
    }
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '加载通用配置') }
  } finally {
    loading.value = false
  }
}

async function saveConfig() {
  saving.value = true
  feedback.value = null
  try {
    const payload = buildCoreConfigPayload(form.value)
    await request(props.api.post(`${base.value}/core/config`, payload))
    feedback.value = {
      type: 'success',
      text: payload.real_115_write_enabled
        ? '通用配置已保存（已显式开启真实 115 执行，洗版旧文件仅移入暂存区不硬删）'
        : '通用配置已保存（当前为安全 Dry-Run 模拟模式）',
    }
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '保存通用配置') }
  } finally {
    saving.value = false
  }
}

onMounted(loadConfig)
</script>

<template>
  <v-card variant="outlined" class="pa-4">
    <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
      <div>
        <h2 class="text-h6">通用核心配置（零硬编码）</h2>
        <p class="text-body-2 text-medium-emphasis mb-0">自由配置 115 根目录、大包目录、本地 STRM 输出目录、洗版暂存区及 MP 优先级规则组。</p>
      </div>
      <v-btn size="small" color="primary" :loading="saving" @click="saveConfig">保存配置</v-btn>
    </div>

    <Feedback v-if="feedback" :type="feedback.type" :text="feedback.text" class="mb-3" />

    <div class="d-flex flex-column ga-3">
      <v-text-field v-model="form.u115_storage" label="115 存储实例 ID（来自 MP 存储配置）" density="compact" variant="outlined" hide-details />
      <v-textarea v-model="form.u115_library_roots_text" label="115 资源库根目录（每行一个绝对路径）" rows="2" density="compact" variant="outlined" hide-details />
      <v-textarea v-model="form.u115_package_roots_text" label="待扫描 115 资源大包目录（每行一个绝对路径）" rows="2" density="compact" variant="outlined" hide-details />
      <v-text-field v-model="form.local_strm_root" label="本地 STRM 输出根目录" density="compact" variant="outlined" hide-details />
      <v-text-field v-model="form.u115_staging_root" label="洗版旧文件暂存目录（绝不硬删）" density="compact" variant="outlined" hide-details />
      <v-select
        v-model="form.priority_rule_group"
        :items="ruleGroups.map(g => g.name)"
        label="MoviePilot 优先级规则组（动态读取）"
        density="compact"
        variant="outlined"
        hide-details
      />
      <v-text-field v-model="form.strm_helper_origin" label="115网盘STRM助手地址（如 http://127.0.0.1:3000）" density="compact" variant="outlined" hide-details />
      <v-select
        v-model="form.strm_url_format"
        :items="['pickcode', 'pickname']"
        label="P115StrmHelper .strm 链接格式"
        density="compact"
        variant="outlined"
        hide-details
      />
      <v-switch
        v-model="form.real_115_write_enabled"
        color="warning"
        label="启用真实 115 执行（默认关闭为安全 Dry-Run 模拟；开启后仅执行所选移动重命名，洗版旧文件移入暂存区绝不硬删）"
        density="compact"
        hide-details
      />
    </div>
  </v-card>
</template>
