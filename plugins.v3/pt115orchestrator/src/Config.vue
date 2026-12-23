<script setup>
import Feedback from './Feedback.vue'
import { apiFor, failure } from './feedback.js'
import { computed, reactive, ref, watch } from 'vue'
import { useThemeAdapter } from './useThemeAdapter.js'
import './workspace.css'

const props = defineProps({
  initialConfig: { type: Object, default: () => ({}) }, api: { required: true }, pluginId: String,
})
const emit = defineEmits(['save', 'close', 'switch'])
const { themeMode, isTransparent } = useThemeAdapter()
const activeGroup = ref('observe')
const defaults = {
  enabled: false, history_enabled: true, qb_enabled: true, upload_enabled: true,
  downloaders: '', log_timezone: 'Asia/Shanghai', history_days: 7, poll_seconds: 60, path_maps: '', upload_logs: '',
  package_tmdb_enabled: false, package_tmdb_titles: '',
  cloud_enabled: false, cloud_native: false, cloud_native_rpm: 12, cloud_roots_json: '', cloud_strm_origin: '',
  cloud_strm_probe: false, cloud_strm_redirects: '',
}
const form = reactive({ ...defaults })
const discovered = ref(null)
const api = apiFor(props)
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
const storages = ref([])
const storage = ref('')
const directory = ref(null)
const folders = ref([])
const nextFolderOffset = ref(null)
const rootRole = ref('library')
const strmRoot = ref('')
const browsing = ref(false)
const storageRoles = [
  { title: '正式影视库', value: 'library' }, { title: '待入库资源包', value: 'package' },
  { title: 'PT 上传目录', value: 'pt' },
]
const visualRoots = computed(() => {
  try {
    const values = JSON.parse(form.cloud_roots_json || '[]')
    return Array.isArray(values) ? values : null
  } catch { return null }
})
const cloudUrl = action => `plugin/${props.pluginId}/cloud/${action}`
const discovering = ref(false)
async function discoverStorages() {
  if (discovering.value) return
  discovering.value = true
  notice.value = ''
  error.value = ''
  try {
    const result = await api.get(cloudUrl('storages'), { feedback: 'silent' })
    if (!Array.isArray(result.items)) throw new Error('invalid_storages')
    if (storage.value && !result.items.some(item => item?.id === storage.value)) {
      storage.value = '' // 同步清空目录并使在途翻页失效，保留已编辑的配置草稿。
    }
    storages.value = result.items
    notice.value = '存储列表已刷新'
  } catch (cause) { error.value = failure(cause, '读取宿主存储配置失败') }
  finally { discovering.value = false }
}
let storageGeneration = 0
async function loadFolder(path = '/', offset = 0, expectedId = '0') {
  if (!storage.value || browsing.value) return
  const generation = storageGeneration
  const instance = storage.value
  browsing.value = true
  notice.value = ''
  error.value = ''
  try {
    const result = await api.get(cloudUrl('browse'), { params: { storage: instance, path, offset }, feedback: 'silent' })
    if (generation !== storageGeneration) return
    if (result.directory?.path !== path || !Array.isArray(result.items)) throw new Error('invalid_directory')
    const id = result.directory.id
    if (typeof id !== 'string' || !/^[A-Za-z0-9_-]{1,128}$/.test(id) ||
        id !== expectedId || (id === '0') !== (path === '/')) throw new Error('invalid_directory')
    const previous = offset ? folders.value : []
    const next = result.next_offset
    // 与 browse 的固定分页和单目录容量上限保持一致。
    const count = previous.length + result.items.length
    if (offset !== previous.length || result.items.length > 200 || count > 100000 ||
        (offset && !result.items.length) ||
        (next !== null && (result.items.length !== 200 || next !== count || count >= 100000))) {
      throw new Error('invalid_folder_page')
    }
    const ids = new Set(previous.map(item => item.id))
    const paths = new Set(previous.map(item => item.path))
    const prefix = path === '/' ? '/' : path + '/'
    const children = result.items.map(({ id: childId, path: childPath }) => {
      const name = typeof childPath === 'string' && childPath.startsWith(prefix) && childPath.slice(prefix.length)
      if (typeof childId !== 'string' || !/^[A-Za-z0-9_-]{1,128}$/.test(childId) ||
          childId === '0' || childId === id || ids.has(childId) || paths.has(childPath) ||
          !name || name === '.' || name === '..' || name.includes('/')) throw new Error('invalid_child')
      ids.add(childId)
      paths.add(childPath)
      return { id: childId, path: childPath }
    })
    directory.value = { id, path }
    folders.value = [...previous, ...children]
    nextFolderOffset.value = next
    notice.value = `目录已读取，共 ${folders.value.length} 个子目录`
  } catch (cause) {
    if (generation === storageGeneration) {
      directory.value = null
      folders.value = []
      nextFolderOffset.value = null
      error.value = failure(cause, '目录读取失败')
    }
  }
  finally { if (generation === storageGeneration) browsing.value = false }
}
watch(storage, () => {
  // 即使切回原实例，旧目录请求也已失效。
  storageGeneration++
  browsing.value = false
  directory.value = null
  folders.value = []
  nextFolderOffset.value = null
}, { flush: 'sync' })
function addRoot() {
  if (browsing.value || !visualRoots.value || !directory.value || directory.value.path === '/') return
  const current = { storage: storage.value, id: directory.value.id, path: directory.value.path, role: rootRole.value }
  if (strmRoot.value.trim()) current.strm_root = strmRoot.value.trim()
  error.value = ''
  notice.value = '已加入配置草稿，请验证并保存'
  form.cloud_roots_json = JSON.stringify([...visualRoots.value.filter(item =>
    item.storage !== current.storage || item.id !== current.id || item.role !== current.role), current], null, 2)
}
function removeRoot(index) {
  form.cloud_roots_json = JSON.stringify(visualRoots.value.filter((_, n) => n !== index), null, 2)
}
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
const refreshing = ref(false)
async function refresh() {
  if (refreshing.value) return
  refreshing.value = true
  notice.value = ''
  error.value = ''
  try {
    discovered.value = await api.get(url('discovery'), { feedback: 'silent' })
    notice.value = '数据源已刷新'
  } catch (cause) {
    error.value = failure(cause, '数据源自动发现暂不可用，可继续手动填写。')
  } finally { refreshing.value = false }
}
watch(() => [props.pluginId, props.api], ([id, api]) => {
  if (id && api) refresh()
}, { immediate: true })
async function action(key, body, params, receive) {
  if (busy.value) return
  busy.value = key
  notice.value = ''
  error.value = ''
  try {
    const response = await api.post(url(key), body, { params, feedback: 'silent' })
    receive(response)
    if (response.readable === false || response.connected === false) {
      error.value = notice.value
      notice.value = ''
    }
  } catch (cause) {
    error.value = failure(cause, key === 'validate' ? '配置校验失败' : '诊断失败')
  } finally { busy.value = '' }
}
function save() {
  const snapshot = { ...form }
  action('validate', snapshot, undefined, result => {
    if (JSON.stringify(snapshot) !== JSON.stringify(form)) {
      error.value = '校验期间配置已变化，请重新验证并保存'
    } else if (result.valid === true) {
      notice.value = '校验通过，已提交宿主保存'
      emit('save', snapshot)
    }
    else error.value = '配置校验未通过，请检查输入内容。'
  })
}
function addSuggestions() {
  form.path_maps = [...new Set([...split(form.path_maps), ...(discovered.value?.path_suggestions || [])])].join('\n')
}
</script>

<template>
  <section
    class="pt115-workspace config-workspace"
    :data-pt115-theme="themeMode"
    :data-pt115-transparent="isTransparent ? 'true' : 'false'"
  >
    <div class="pt115-aurora" />
    <Feedback :error="error" :notice="notice" :pending="!!(busy || browsing || discovering || refreshing)" />
    <header class="workspace-header">
      <div class="pt115-header-brand">
        <div class="pt115-squircle-icon">
          <v-icon icon="mdi-cog-outline" size="21" />
        </div>
        <div class="pt115-header-titles">
          <div class="d-flex align-center ga-2">
            <h1>PT115 设置</h1>
            <span class="pt115-badge" :class="form.enabled ? 'pt115-badge--green' : 'pt115-badge--neutral'">
              <span class="pt115-badge-dot" />
              {{ form.enabled ? '已启用' : '已停用' }}
            </span>
          </div>
          <div class="pt115-header-subtitle">配置 MoviePilot、下载器及 115 助手的只读观察范围</div>
        </div>
      </div>
      <div class="pt115-header-actions">
        <v-btn size="small" variant="outlined" prepend-icon="mdi-refresh" :loading="refreshing" @click="refresh">刷新数据源</v-btn>
        <v-btn size="small" variant="tonal" color="primary" prepend-icon="mdi-arrow-left" @click="emit('switch')">查看数据</v-btn>
      </div>
    </header>

    <div class="pt115-tab-scroll">
      <div v-if="discovered" class="health-chips mb-3">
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

      <v-form id="pt115-plugin-config-form" class="pt115-config-split" @submit.prevent="save">
        <aside class="pt115-config-rail" aria-label="设置分组导航">
          <div class="pt115-rail-title">设置分组</div>
          <button type="button" class="pt115-rail-item" :class="{ 'pt115-rail-item--active': activeGroup === 'observe' }" @click="activeGroup = 'observe'">
            <span class="pt115-icon-badge pt115-icon-badge--green"><v-icon size="16" icon="mdi-eye-outline" /></span>
            <span class="pt115-rail-label">观察开关</span>
            <span class="pt115-badge" :class="form.enabled ? 'pt115-badge--green' : 'pt115-badge--neutral'">{{ form.enabled ? '开' : '关' }}</span>
          </button>
          <button type="button" class="pt115-rail-item" :class="{ 'pt115-rail-item--active': activeGroup === 'downloader' }" @click="activeGroup = 'downloader'">
            <span class="pt115-icon-badge"><v-icon size="16" icon="mdi-download-network-outline" /></span>
            <span class="pt115-rail-label">下载器与路径</span>
            <span class="pt115-badge pt115-badge--blue">{{ selectedDownloaders.length || 0 }}</span>
          </button>
          <button type="button" class="pt115-rail-item" :class="{ 'pt115-rail-item--active': activeGroup === 'logs' }" @click="activeGroup = 'logs'">
            <span class="pt115-icon-badge pt115-icon-badge--amber"><v-icon size="16" icon="mdi-text-box-search-outline" /></span>
            <span class="pt115-rail-label">115 助手日志</span>
            <span class="pt115-badge pt115-badge--amber">{{ selectedLogs.length || 0 }}</span>
          </button>
          <button type="button" class="pt115-rail-item" :class="{ 'pt115-rail-item--active': activeGroup === 'cloud' }" @click="activeGroup = 'cloud'">
            <span class="pt115-icon-badge pt115-icon-badge--pink"><v-icon size="16" icon="mdi-cloud-search-outline" /></span>
            <span class="pt115-rail-label">115 资源索引</span>
            <span class="pt115-badge" :class="form.cloud_enabled ? 'pt115-badge--pink' : 'pt115-badge--neutral'">{{ form.cloud_enabled ? '开' : '关' }}</span>
          </button>
        </aside>

        <div class="pt115-config-main">
          <v-card v-show="activeGroup === 'observe'" variant="outlined">
            <v-card-title class="d-flex align-center ga-2">
              <span class="pt115-icon-badge pt115-icon-badge--green"><v-icon size="16" icon="mdi-eye-outline" /></span>
              <span>观察开关</span>
            </v-card-title>
            <v-card-text>
              <div v-if="discovered?.sources" class="health-chips mb-3">
                <v-chip v-for="(label, name) in sourceLabels" :key="name" variant="outlined" size="small">
                  {{ label }} · {{ discovered.sources[name] ? '已配置' : '未接入' }}
                </v-chip>
              </div>
              <v-switch v-model="form.enabled" label="启用只读观察" color="primary" hide-details />
              <div class="source-grid mt-2">
                <v-switch v-model="form.history_enabled" label="MoviePilot 历史" :disabled="!form.enabled" color="primary" hide-details />
                <v-switch v-model="form.qb_enabled" label="qBittorrent 采集" :disabled="!form.enabled" color="primary" hide-details />
                <v-switch v-model="form.upload_enabled" label="115 助手日志" :disabled="!form.enabled" color="primary" hide-details />
              </div>
            </v-card-text>
          </v-card>

          <v-card v-show="activeGroup === 'downloader'" variant="outlined">
            <v-card-title class="d-flex align-center ga-2">
              <span class="pt115-icon-badge"><v-icon size="16" icon="mdi-download-network-outline" /></span>
              <span>MoviePilot 与下载器</span>
            </v-card-title>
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

          <v-card v-show="activeGroup === 'logs'" variant="outlined">
            <v-card-title class="d-flex align-center ga-2">
              <span class="pt115-icon-badge pt115-icon-badge--amber"><v-icon size="16" icon="mdi-text-box-search-outline" /></span>
              <span>115 助手日志</span>
            </v-card-title>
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

          <v-card v-show="activeGroup === 'cloud'" variant="outlined">
            <v-card-title class="d-flex align-center ga-2">
              <span class="pt115-icon-badge pt115-icon-badge--pink"><v-icon size="16" icon="mdi-cloud-search-outline" /></span>
              <span>115 资源索引</span>
            </v-card-title>
            <v-card-text>
              <v-switch v-model="form.package_tmdb_enabled" label="允许手动查询 TMDB（联网）" color="primary" />
              <v-textarea v-model="form.package_tmdb_titles" label="仅填已核实的公开片名，每行一项，禁止路径和隐私" />
              <v-switch v-model="form.cloud_enabled" label="启用云端索引扫描" color="primary" />
              <v-switch v-model="form.cloud_native" :disabled="!form.cloud_enabled" label="启用宿主增强索引" color="primary" />
              <v-text-field v-if="form.cloud_native" v-model.number="form.cloud_native_rpm"
                            label="增强索引每分钟请求上限" type="number" :min="3" :max="30" />
              <div class="config-group">
                <v-btn variant="tonal" :loading="discovering" @click="discoverStorages">读取已配置的 115 存储</v-btn>
                <div v-if="storages.length" class="storage-picker">
                  <v-select v-model="storage" label="115 存储实例" :items="storages"
                            item-title="name" item-value="id" hint="账号身份需独立验收；选择后可按需读取当前目录。" persistent-hint />
                </div>
                <v-btn v-if="storage" :loading="browsing" variant="text" @click="loadFolder()">打开根目录</v-btn>
                <template v-if="directory">
                  <strong class="folder-path">{{ directory.path }}</strong>
                  <v-list v-if="folders.length" density="compact" class="folder-list">
                    <v-list-item v-for="folder in folders" :key="folder.id" :title="folder.path"
                                 :disabled="browsing" prepend-icon="mdi-folder-outline" @click="loadFolder(folder.path, 0, folder.id)" />
                  </v-list>
                  <v-btn v-if="nextFolderOffset !== null" variant="text" :loading="browsing"
                         @click="loadFolder(directory.path, nextFolderOffset, directory.id)">更多子目录</v-btn>
                  <v-select v-model="rootRole" label="索引目录用途" :items="storageRoles" hide-details />
                  <v-text-field v-model="strmRoot" label="对应 NAS 本地 STRM 根路径" maxlength="1024" hide-details />
                  <v-btn variant="tonal" :disabled="browsing || directory.path === '/' || !visualRoots" @click="addRoot">加入当前目录</v-btn>
                </template>
                <v-list v-if="visualRoots?.length" density="compact">
                  <v-list-item v-for="(item, index) in visualRoots" :key="index">
                    <span class="folder-path">{{ item.storage }} · {{ item.path }}</span>
                    <template #append><v-btn icon="mdi-close" variant="text" size="small" aria-label="移除索引根" @click="removeRoot(index)" /></template>
                  </v-list-item>
                </v-list>
                <v-expansion-panels>
                  <v-expansion-panel title="高级 JSON 配置">
                    <v-expansion-panel-text>
                      <v-textarea v-model="form.cloud_roots_json" label="云端索引根（JSON 数组）" rows="3" maxlength="16384" />
                    </v-expansion-panel-text>
                  </v-expansion-panel>
                </v-expansion-panels>
              </div>
              <v-text-field v-model.trim="form.cloud_strm_origin" label="STRM 跳转源站" type="url" maxlength="1024" class="mt-3" />
              <v-alert type="info" variant="tonal" class="mt-2">r2 已停用远程字节校验。助手跳转可能创建和清理副本。仍可本地校验 STRM，历史结果保留。</v-alert>
              <v-switch v-if="form.cloud_strm_probe" v-model="form.cloud_strm_probe" color="warning"
                        label="旧版网络校验开关（当前无效，可关闭后保存）" />
            </v-card-text>
          </v-card>

          <v-alert v-if="error" type="error" variant="tonal" density="comfortable">{{ error }}</v-alert>
        </div>
      </v-form>
    </div>

    <footer class="pt115-window-footer">
      <div class="pt115-footer-meta">
        <span>修改后请点击右侧「验证并保存」生效</span>
      </div>
      <div class="action-row">
        <v-btn type="button" size="small" variant="outlined" @click="emit('close')">取消</v-btn>
        <v-btn type="submit" form="pt115-plugin-config-form" size="small" color="primary" variant="flat" :loading="busy === 'validate'">验证并保存</v-btn>
      </div>
    </footer>
  </section>
</template>

<style scoped>
.config-form,.config-group { display:grid; gap:.9rem; }
.health-chips,.action-row { display:flex; flex-wrap:wrap; gap:.45rem; }
.action-row { justify-content:flex-end; }
.source-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(9rem,1fr)); gap:.65rem; }
.diagnose-row { display:grid; grid-template-columns:minmax(0,1fr) max-content; gap:.7rem; align-items:center; }
.scope-hint { font-size:.8rem; opacity:.8; }
.folder-list { max-height:16rem; overflow-y:auto; }
.folder-path { overflow-wrap:anywhere; }
</style>
