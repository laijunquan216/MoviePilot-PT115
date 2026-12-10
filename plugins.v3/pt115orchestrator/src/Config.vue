<script setup>
import { computed, reactive, ref, watch } from 'vue'
import './workspace.css'

const props = defineProps({
  initialConfig: { type: Object, default: () => ({}) }, api: { required: true }, pluginId: String,
})
const emit = defineEmits(['save', 'close', 'switch'])
const defaults = {
  enabled: false, history_enabled: true, qb_enabled: true, upload_enabled: true,
  downloaders: '', log_timezone: 'Asia/Shanghai', history_days: 7, poll_seconds: 60, path_maps: '', upload_logs: '',
  cloud_enabled: false, cloud_roots_json: '', cloud_strm_origin: '',
}
const form = reactive({ ...defaults })
const discovered = ref(null)
const error = ref('')
const notice = ref('')
const busy = ref('')
const testName = ref('')
const testLog = ref('')
const split = value => String(value || '').split('\n').map(line => line.trim()).filter(Boolean)
const listModel = key => computed({
  get: () => split(form[key]),
  set: values => { form[key] = [...new Set(values.map(value => String(value).trim()).filter(Boolean))].join('\n') },
})
const selectedDownloaders = listModel('downloaders')
const selectedLogs = listModel('upload_logs')
const url = action => `plugin/${props.pluginId}/settings/${action}`
const collectorStates = {
  starting: ['等待采集', 'info'], observing: ['采集器已运行', 'success'],
  source_unavailable: ['部分数据源读取异常', 'warning'], storage_unavailable: ['数据库写入异常', 'error'],
}
const sourceLabels = { mp_history: 'MP 历史', qb: 'qB 下载器', upload: '115 日志' }
const logs = computed(() => [...new Set([...(discovered.value?.logs || []), ...selectedLogs.value])])

watch(() => props.initialConfig, config => {
  for (const [key, value] of Object.entries(defaults)) form[key] = config[key] ?? value
}, { immediate: true })
async function refresh() {
  error.value = ''
  try {
    discovered.value = await props.api.get(url('discovery'), { feedback: 'silent' })
  } catch {
    error.value = '数据源自动发现暂不可用，可继续手动填写。'
  }
}
watch(() => [props.pluginId, props.api], ([id, api]) => {
  if (id && api) refresh()
}, { immediate: true })
async function action(key, body, params, receive) {
  if (busy.value) return
  busy.value = key
  error.value = ''
  notice.value = ''
  try {
    const response = await props.api.post(url(key), body, { params, feedback: 'silent' })
    receive(response)
  } catch (cause) {
    error.value = cause?.response?.data?.detail || '诊断失败，请检查配置或重试。'
  } finally { busy.value = '' }
}
function save() {
  const snapshot = { ...form }
  action('validate', snapshot, undefined, result => {
    if (result.valid) emit('save', snapshot)
    else error.value = '配置校验未通过，请检查输入内容。'
  })
}
function addSuggestions() {
  form.path_maps = [...new Set([...split(form.path_maps), ...(discovered.value?.path_suggestions || [])])].join('\n')
}
</script>

<template>
  <section class="pt115-workspace config-workspace">
    <header class="workspace-header">
      <div><h1>PT115 设置</h1><p>配置 MoviePilot、下载器及 115 助手的只读观察范围</p></div>
      <v-btn variant="tonal" prepend-icon="mdi-refresh" @click="refresh">刷新数据源</v-btn>
    </header>
    <div v-if="discovered" class="health-chips">
      <v-chip variant="tonal" :color="discovered.database?.status === 'readable' ? 'success' : 'secondary'"
              prepend-icon="mdi-database-outline">
        {{ ({ readable: '数据库可读', not_initialized: '数据库尚未初始化', unavailable: '数据库不可读' })[discovered.database?.status] }}
        {{ discovered.database?.version ? ' · V' + discovered.database.version : '' }}
      </v-chip>
      <v-chip variant="tonal" :color="discovered.assistant_installed ? 'success' : 'secondary'" prepend-icon="mdi-cloud-outline">
        {{ discovered.assistant_installed == null ? '助手安装状态未知' : discovered.assistant_installed ? 'P115StrmHelper 已安装' : '未发现 P115StrmHelper' }}
      </v-chip>
      <v-chip variant="tonal" prepend-icon="mdi-pulse" :color="collectorStates[discovered.collector]?.[1]">
        {{ collectorStates[discovered.collector]?.[0] || '采集器未运行' }}
      </v-chip>
    </div>
    <v-alert v-if="error" type="error" variant="tonal" density="comfortable">{{ error }}</v-alert>
    <v-alert v-if="notice" type="info" variant="tonal" density="comfortable" role="status">{{ notice }}</v-alert>
    <v-form class="config-form" @submit.prevent="save">
      <v-card variant="outlined">
        <v-card-title>观察开关</v-card-title>
        <v-card-text>
          <div v-if="discovered?.sources" class="health-chips">
            <v-chip v-for="(label, name) in sourceLabels" :key="name" variant="outlined" size="small">
              {{ label }} · {{ discovered.sources[name] ? '已配置' : '未接入' }}
            </v-chip>
          </div>
          <v-switch v-model="form.enabled" label="启用只读观察" color="primary" hide-details />
          <div class="source-grid">
            <v-switch v-model="form.history_enabled" label="MoviePilot 历史" :disabled="!form.enabled" hide-details />
            <v-switch v-model="form.qb_enabled" label="qBittorrent 采集" :disabled="!form.enabled" hide-details />
            <v-switch v-model="form.upload_enabled" label="115 助手日志" :disabled="!form.enabled" hide-details />
          </div>
        </v-card-text>
      </v-card>
      <v-card variant="outlined">
        <v-card-title>MoviePilot 与下载器</v-card-title>
        <v-card-text class="config-group">
          <v-combobox v-model="selectedDownloaders" label="qBittorrent 实例" :items="discovered?.downloaders || []"
                      multiple chips closable-chips hint="复用 MoviePilot 中已配置的连接。也可输入现有实例名称。" persistent-hint />
          <div class="source-grid">
            <v-text-field v-model.number="form.history_days" label="历史回补天数" type="number" min="1" max="90" />
            <v-text-field v-model.number="form.poll_seconds" label="轮询间隔（秒）" type="number" min="15" max="3600" />
          </div>
          <div class="scope-hint">qB 采集范围沿用已知的 MoviePilot 下载记录和已观察任务。</div>
          <div class="diagnose-row">
            <v-select v-model="testName" :items="discovered?.downloaders || []" label="连接检查实例" hide-details />
            <v-btn variant="tonal" :disabled="!testName" :loading="busy === 'test-downloader'"
              @click="action('test-downloader', undefined, {name: testName}, result => {
                notice = result.connected ? '下载器只读连接检查通过' : '下载器无法读取版本，请在 MoviePilot 中检查连接'
              })">测试下载器</v-btn>
          </div>
          <v-textarea v-model="form.path_maps" label="路径映射" rows="2" hint="每行 /来源 => /目标" persistent-hint />
          <v-btn v-if="discovered?.path_suggestions?.length" variant="text" size="small" @click="addSuggestions">填入 MoviePilot 路径映射建议</v-btn>
        </v-card-text>
      </v-card>
      <v-card variant="outlined">
        <v-card-title>115 助手日志</v-card-title>
        <v-card-text class="config-group">
          <v-text-field v-model="form.log_timezone" label="日志时区（IANA）" maxlength="80" />
          <v-select v-if="logs.length" v-model="selectedLogs" label="发现的日志" :items="logs" multiple chips closable-chips />
          <v-textarea v-model="form.upload_logs" rows="2" label="日志绝对路径" hint="每行一个当前日志。轮转文件由采集器自动处理。" persistent-hint />
          <div class="diagnose-row">
            <v-combobox v-model="testLog" :items="logs" label="可读性检查路径" hide-details />
            <v-btn variant="tonal" :disabled="!testLog" :loading="busy === 'test-log'"
              @click="action('test-log', undefined, {path: testLog}, result => {
                notice = result.readable ? '日志可读' : '日志不可读或不是普通文件'
              })">测试日志</v-btn>
          </div>
        </v-card-text>
      </v-card>
      <v-card variant="outlined">
        <v-card-title>115 资源索引</v-card-title>
        <v-card-text>
          <v-switch v-model="form.cloud_enabled" label="启用云端索引扫描" color="primary" />
          <v-textarea v-model="form.cloud_roots_json" label="云端索引根（JSON 数组）" rows="3" maxlength="16384" />
          <v-text-field v-model.trim="form.cloud_strm_origin" label="STRM 跳转源站" type="url" maxlength="1024" />
        </v-card-text>
      </v-card>
      <div class="action-row">
        <v-btn type="button" variant="text" @click="emit('switch')">查看数据</v-btn>
        <v-btn type="button" variant="text" @click="emit('close')">取消</v-btn>
        <v-btn type="submit" color="primary" :loading="busy === 'validate'">验证并保存</v-btn>
      </div>
    </v-form>
  </section>
</template>

<style scoped>
.config-form,.config-group { display:grid; gap:.9rem; }
.health-chips,.action-row { display:flex; flex-wrap:wrap; gap:.45rem; }
.action-row { justify-content:flex-end; }
.source-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(9rem,1fr)); gap:.65rem; }
.diagnose-row { display:grid; grid-template-columns:minmax(0,1fr) max-content; gap:.7rem; align-items:center; }
.scope-hint { font-size:.8rem; opacity:.8; }
</style>
