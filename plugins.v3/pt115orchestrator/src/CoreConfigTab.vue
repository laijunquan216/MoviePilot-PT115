<script setup>
import { computed, onMounted, ref } from 'vue'
import { failure, request } from './feedback.js'
import {
  appendUniquePath,
  buildCoreConfigPayload,
  formatStorageOptions,
  mergeImportedP115Helper,
} from './coreLoop.js'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const loading = ref(false)
const loaded = ref(false)
const saving = ref(false)
const importing = ref(false)
const feedback = ref(null)
const ruleGroups = ref([])
const storages = ref([])
const helperDetected = ref(false)
const form = ref({
  u115_storage: '',
  u115_library_roots_text: '',
  u115_package_roots_text: '',
  local_strm_root: '',
  u115_staging_root: '/PT115洗版暂存',
  priority_rule_group: '',
  strm_helper_origin: '',
  strm_url_format: 'pickcode',
  real_115_write_enabled: false,
})

const picker = ref({
  open: false,
  mode: 'cloud',
  field: '',
  multi: false,
  title: '',
  path: '/',
  parent: '/',
  items: [],
  loading: false,
  error: '',
})

const base = computed(() => `plugin/${props.pluginId}`)
const storageOptions = computed(() => formatStorageOptions(storages.value, form.value.u115_storage))
// 展示层下拉只显示存储名称，不展示 storage-<uuid>（value 不变）
const displayStorageOptions = computed(() => storageOptions.value.map(option => {
  const title = String(option.title || '').replace(/\s*\([^)]*\)\s*$/, '').trim()
  return { value: option.value, title: title && title !== option.value ? title : '115 存储实例' }
}))
const isStorageConnected = computed(() => Boolean(String(form.value.u115_storage || '').trim()))

function defaultOrigin() {
  try {
    if (typeof window !== 'undefined' && window.location?.origin?.startsWith('http')) {
      return window.location.origin
    }
  } catch (_) {}
  return 'http://127.0.0.1:3000'
}

async function loadConfig() {
  loading.value = true
  try {
    const data = await request(props.api.get(`${base.value}/core/config`))
    const cfg = data.config || {}
    const defaults = data.defaults || {}
    ruleGroups.value = Array.isArray(data.rule_groups) ? data.rule_groups : []
    storages.value = Array.isArray(data.storages) ? data.storages : []
    helperDetected.value = Boolean(data.p115_helper_detected)
    const fallbackStorage = storages.value.length ? String(storages.value[0].id || '') : ''
    form.value = {
      u115_storage: cfg.u115_storage || fallbackStorage,
      u115_library_roots_text: (cfg.u115_library_roots || []).join('\n'),
      u115_package_roots_text: (cfg.u115_package_roots || []).join('\n'),
      local_strm_root: cfg.local_strm_root || '',
      u115_staging_root: cfg.u115_staging_root || defaults.u115_staging_root || '/PT115洗版暂存',
      priority_rule_group: cfg.priority_rule_group || '',
      strm_helper_origin: cfg.strm_helper_origin || defaults.strm_helper_origin || defaultOrigin(),
      strm_url_format: cfg.strm_url_format || 'pickcode',
      real_115_write_enabled: Boolean(cfg.real_115_write_enabled),
    }
    loaded.value = true
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '加载通用配置') }
  } finally {
    loading.value = false
  }
}

async function importFromHelper() {
  importing.value = true
  feedback.value = null
  try {
    const data = await request(props.api.get(`${base.value}/core/import-p115-helper`))
    if (!data?.found) {
      feedback.value = { type: 'warning', text: data?.message || '未检测到已配置的 115网盘STRM助手 插件' }
      return
    }
    form.value = mergeImportedP115Helper(form.value, data.imported)
    feedback.value = { type: 'success', text: data.message || '已从 115网盘STRM助手 导入配置，请核对后点击保存' }
  } catch (error) {
    feedback.value = { type: 'error', text: failure(error, '导入 115网盘STRM助手 配置') }
  } finally {
    importing.value = false
  }
}

function parentDirOf(path) {
  const clean = String(path || '/').replace(/\/+$/, '') || '/'
  if (clean === '/') return '/'
  const idx = clean.lastIndexOf('/')
  return idx <= 0 ? '/' : clean.slice(0, idx)
}

async function loadPickerDir(targetPath = '/', fallbackToRoot = false) {
  picker.value.loading = true
  picker.value.error = ''
  try {
    if (picker.value.mode === 'local') {
      const data = await request(props.api.get(`${base.value}/core/browse-local`, { params: { path: targetPath } }))
      picker.value.path = data?.directory?.path || targetPath
      picker.value.parent = data?.directory?.parent || parentDirOf(picker.value.path)
      picker.value.items = Array.isArray(data?.items) ? data.items : []
    } else {
      const storageId = String(form.value.u115_storage || '').trim()
      if (!storageId) {
        picker.value.error = '请先选择 115 存储实例'
        picker.value.items = []
        return
      }
      const data = await request(props.api.get(`${base.value}/cloud/browse`, {
        params: { storage: storageId, path: targetPath },
      }))
      picker.value.path = data?.directory?.path || targetPath
      picker.value.parent = parentDirOf(picker.value.path)
      picker.value.items = (Array.isArray(data?.items) ? data.items : []).map(item => ({
        name: item.name || String(item.path || '').split('/').filter(Boolean).pop() || item.path,
        path: item.path,
      }))
    }
  } catch (error) {
    if (fallbackToRoot && targetPath !== '/') {
      return loadPickerDir('/', false)
    }
    picker.value.error = failure(error, picker.value.mode === 'local' ? '读取本地目录' : '读取 115 云端目录')
    picker.value.items = []
  } finally {
    picker.value.loading = false
  }
}

function openPicker(mode, field, title, multi = false) {
  picker.value = {
    open: true,
    mode,
    field,
    multi,
    title,
    path: '/',
    parent: '/',
    items: [],
    loading: false,
    error: '',
  }
  const seed = !multi ? String(form.value[field] || '').trim() : ''
  const startPath = seed.startsWith('/') ? seed : '/'
  loadPickerDir(startPath, startPath !== '/')
}

function confirmPickerPath() {
  const chosen = String(picker.value.path || '').trim()
  if (!chosen) return
  if (picker.value.multi) {
    form.value[picker.value.field] = appendUniquePath(form.value[picker.value.field], chosen)
  } else {
    form.value[picker.value.field] = chosen
  }
  picker.value.open = false
}

async function saveConfig() {
  if (!loaded.value) {
    feedback.value = { type: 'warning', text: '配置尚未加载完成，禁止保存以防默认值覆盖' }
    return
  }
  saving.value = true
  feedback.value = null
  try {
    const payload = buildCoreConfigPayload(form.value)
    const data = await request(props.api.post(`${base.value}/core/config`, payload))
    if (data?.config?.u115_staging_root) {
      form.value.u115_staging_root = data.config.u115_staging_root
    }
    feedback.value = {
      type: 'success',
      text: payload.real_115_write_enabled
        ? '通用配置已保存（已显式开启真实 115 执行，洗版旧文件仅移入暂存区不硬删）'
        : '通用配置已保存（当前为安全模拟模式）',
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
  <div class="pt115-flow-config">
    <v-alert
      v-if="feedback"
      :type="feedback.type"
      variant="tonal"
      density="compact"
      rounded="lg"
      closable
      class="mb-2"
      @click:close="feedback = null"
    >
      {{ feedback.text }}
    </v-alert>

    <!-- 顶部栏：PT115 / 通用配置 + 从 STRM 助手导入 + 刷新状态 -->
    <div class="pt115-flow-topbar mb-1">
      <div class="d-flex align-center ga-2">
        <span class="pt115-flow-brand-icon">
          <v-icon icon="mdi-cloud-outline" size="16" />
        </span>
        <h2 class="pt115-flow-title">PT115 / 通用配置</h2>
      </div>
      <div class="d-flex flex-wrap align-center ga-2">
        <v-btn
          size="x-small"
          variant="tonal"
          color="secondary"
          rounded="pill"
          prepend-icon="mdi-import"
          class="pt115-flow-import-btn"
          :loading="importing"
          @click="importFromHelper"
        >
          从 STRM 助手导入
        </v-btn>
        <v-btn
          size="x-small"
          variant="outlined"
          rounded="pill"
          prepend-icon="mdi-refresh"
          :loading="loading"
          @click="loadConfig"
        >
          刷新状态
        </v-btn>
      </div>
    </div>

    <v-card v-if="loading && !loaded" variant="outlined" class="pa-5 pt115-stage-placeholder">
      <v-skeleton-loader type="heading, paragraph, actions" class="bg-transparent" />
    </v-card>

    <template v-else>
      <!-- 双泳道流程图：左（大包整理·存量） / 右（PT 追片·新增），紧凑一屏排布 -->
      <div class="pt115-swimlanes">
        <!-- 左泳道：大包整理 · 存量 -->
        <div class="pt115-lane">
          <div class="pt115-lane-banner pt115-lane-banner--blue">
            <v-icon icon="mdi-cube-outline" size="15" />
            <span>大包整理 · 存量</span>
          </div>

          <!-- 节点 1：115 存储实例 -->
          <div class="pt115-flow-node">
            <div class="pt115-node-icon pt115-node-icon--blue">
              <v-icon icon="mdi-server-network" size="16" />
            </div>
            <div class="pt115-node-body">
              <div class="pt115-node-head">
                <span class="pt115-node-title">115 存储实例</span>
                <span class="pt115-node-desc">选择用于资源库和大包整理的 115 网盘</span>
              </div>
              <div class="d-flex align-center ga-1 mt-1">
                <v-select
                  v-model="form.u115_storage"
                  :items="displayStorageOptions"
                  item-title="title"
                  item-value="value"
                  placeholder="请选择 115 存储实例"
                  density="compact"
                  variant="outlined"
                  hide-details
                  class="flex-grow-1"
                />
                <span
                  class="pt115-conn-chip"
                  :class="isStorageConnected ? 'pt115-conn-chip--ok' : 'pt115-conn-chip--idle'"
                >
                  <v-icon :icon="isStorageConnected ? 'mdi-check-circle' : 'mdi-alert-circle-outline'" size="13" />
                  <span>{{ isStorageConnected ? '已连接' : '未配置' }}</span>
                </span>
              </div>
            </div>
          </div>

          <div class="pt115-arrow pt115-arrow--blue" aria-hidden="true">
            <v-icon icon="mdi-arrow-down" size="14" />
          </div>

          <!-- 节点 2：115 大包目录 -->
          <div class="pt115-flow-node">
            <div class="pt115-node-icon pt115-node-icon--blue">
              <v-icon icon="mdi-folder-outline" size="16" />
            </div>
            <div class="pt115-node-body">
              <div class="pt115-node-head">
                <span class="pt115-node-title">115 大包目录</span>
                <span class="pt115-node-desc">存量文件入口（每行一个 115 路径）</span>
              </div>
              <div class="d-flex align-start ga-1 mt-1">
                <v-textarea
                  v-model="form.u115_package_roots_text"
                  rows="1"
                  auto-grow
                  placeholder="/刮削完电影"
                  density="compact"
                  variant="outlined"
                  hide-details
                  class="flex-grow-1"
                />
                <v-btn
                  size="x-small"
                  color="primary"
                  variant="tonal"
                  prepend-icon="mdi-magnify"
                  class="pt115-browse-btn"
                  @click.stop="openPicker('cloud', 'u115_package_roots_text', '添加 115 大包目录', true)"
                >
                  浏览 115
                </v-btn>
              </div>
            </div>
          </div>

          <div class="pt115-arrow pt115-arrow--blue" aria-hidden="true">
            <v-icon icon="mdi-arrow-down" size="14" />
          </div>

          <!-- 节点 3：优先级规则组 -->
          <div class="pt115-flow-node">
            <div class="pt115-node-icon pt115-node-icon--blue">
              <v-icon icon="mdi-cog-outline" size="16" />
            </div>
            <div class="pt115-node-body">
              <div class="pt115-node-head">
                <span class="pt115-node-title">优先级规则组</span>
                <span class="pt115-node-desc">不符合规则的文件留在原目录</span>
              </div>
              <div class="mt-1">
                <v-select
                  v-model="form.priority_rule_group"
                  :items="ruleGroups.map(g => g.name)"
                  placeholder="请选择 MoviePilot 优先级规则组"
                  density="compact"
                  variant="outlined"
                  hide-details
                />
              </div>
            </div>
          </div>

          <!-- 蓝线分叉连接器 -->
          <div class="pt115-fork-connector" aria-hidden="true">
            <svg viewBox="0 0 240 20" preserveAspectRatio="none" class="pt115-fork-svg">
              <path d="M120 0 V7 Q120 10 112 10 H62 Q54 10 54 13 V19" fill="none" stroke="currentColor" stroke-width="2" />
              <path d="M120 7 Q120 10 128 10 H178 Q186 10 186 13 V19" fill="none" stroke="currentColor" stroke-width="2" />
              <polyline points="50,15 54,19 58,15" fill="none" stroke="currentColor" stroke-width="2" />
              <polyline points="182,15 186,19 190,15" fill="none" stroke="currentColor" stroke-width="2" />
            </svg>
          </div>

          <!-- 分叉节点：左 洗版旧文件目录 / 右 入库资源 -->
          <div class="pt115-fork-grid">
            <div class="pt115-flow-node pt115-flow-node--compact">
              <div class="pt115-node-icon pt115-node-icon--blue">
                <v-icon icon="mdi-archive-outline" size="15" />
              </div>
              <div class="pt115-node-body">
                <div class="pt115-node-head">
                  <span class="pt115-node-title">洗版旧文件目录</span>
                  <span class="pt115-node-desc">仅暂存，不删除</span>
                </div>
                <div class="d-flex align-center ga-1 mt-1">
                  <v-text-field
                    v-model="form.u115_staging_root"
                    placeholder="/PT115洗版暂存"
                    density="compact"
                    variant="outlined"
                    hide-details
                    class="flex-grow-1"
                  />
                  <v-btn
                    size="x-small"
                    color="primary"
                    variant="tonal"
                    prepend-icon="mdi-magnify"
                    class="pt115-browse-btn"
                    @click.stop="openPicker('cloud', 'u115_staging_root', '选择 115 洗版暂存目录', false)"
                  >
                    浏览
                  </v-btn>
                </div>
              </div>
            </div>

            <div class="pt115-flow-node pt115-flow-node--compact">
              <div class="pt115-node-icon pt115-node-icon--blue">
                <v-icon icon="mdi-layers-triple-outline" size="15" />
              </div>
              <div class="pt115-node-body">
                <div class="pt115-node-title">入库资源</div>
                <div class="pt115-node-desc">新增资源与洗版新版</div>
              </div>
            </div>
          </div>
        </div>

        <!-- 右泳道：PT 追片 · 新增 -->
        <div class="pt115-lane">
          <div class="pt115-lane-banner pt115-lane-banner--pink">
            <v-icon icon="mdi-movie-open-play-outline" size="15" />
            <span>PT 追片 · 新增</span>
          </div>

          <div class="pt115-flow-node pt115-flow-node--static">
            <div class="pt115-node-icon pt115-node-icon--pink">
              <v-icon icon="mdi-clapperboard-open-outline" size="16" />
            </div>
            <div class="pt115-node-body">
              <div class="pt115-node-head">
                <span class="pt115-node-title">订阅追片</span>
                <span class="pt115-node-desc">MoviePilot 自动追片 / 手动订阅</span>
              </div>
            </div>
          </div>

          <div class="pt115-arrow pt115-arrow--pink" aria-hidden="true">
            <v-icon icon="mdi-arrow-down" size="14" />
          </div>

          <div class="pt115-flow-node pt115-flow-node--static">
            <div class="pt115-node-icon pt115-node-icon--pink">
              <v-icon icon="mdi-download-outline" size="16" />
            </div>
            <div class="pt115-node-body">
              <div class="pt115-node-head">
                <span class="pt115-node-title">qBittorrent 下载</span>
                <span class="pt115-node-desc">本地源文件，自动观察下载状态</span>
              </div>
            </div>
          </div>

          <div class="pt115-arrow pt115-arrow--pink" aria-hidden="true">
            <v-icon icon="mdi-arrow-down" size="14" />
          </div>

          <div class="pt115-flow-node pt115-flow-node--static">
            <div class="pt115-node-icon pt115-node-icon--pink">
              <v-icon icon="mdi-layers-outline" size="16" />
            </div>
            <div class="pt115-node-body">
              <div class="pt115-node-head">
                <span class="pt115-node-title">资源源文件</span>
                <span class="pt115-node-desc">本地下载目录，插件自动观察文件状态</span>
              </div>
            </div>
          </div>

          <div class="pt115-arrow pt115-arrow--pink" aria-hidden="true">
            <v-icon icon="mdi-arrow-down" size="14" />
          </div>

          <div class="pt115-flow-node pt115-flow-node--static">
            <div class="pt115-node-icon pt115-node-icon--pink">
              <v-icon icon="mdi-link-variant" size="16" />
            </div>
            <div class="pt115-node-body">
              <div class="pt115-node-head">
                <span class="pt115-node-title">硬链接和刮削</span>
                <span class="pt115-node-desc">MoviePilot 硬链接与刮削，115 STRM 助手上传</span>
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- 双泳道汇入中心箭头 -->
      <div class="pt115-merge-connector" aria-hidden="true">
        <svg viewBox="0 0 600 20" preserveAspectRatio="none" class="pt115-merge-svg">
          <defs>
            <linearGradient id="pt115MergeGrad" x1="0%" y1="0%" x2="100%" y2="0%">
              <stop offset="0%" stop-color="#2563eb" />
              <stop offset="50%" stop-color="#6366f1" />
              <stop offset="100%" stop-color="#ec4899" />
            </linearGradient>
          </defs>
          <path d="M225 0 V7 Q225 11 237 11 H292 Q300 11 300 15 V19" fill="none" stroke="url(#pt115MergeGrad)" stroke-width="2" />
          <path d="M450 0 V7 Q450 11 438 11 H308 Q300 11 300 15 V19" fill="none" stroke="url(#pt115MergeGrad)" stroke-width="2" />
          <polyline points="295,15 300,19 305,15" fill="none" stroke="#6366f1" stroke-width="2" />
        </svg>
      </div>

      <!-- 汇合通栏节点：115 资源库 -->
      <div class="pt115-flow-node pt115-flow-node--library">
        <div class="pt115-node-icon pt115-node-icon--blue">
          <v-icon icon="mdi-server-outline" size="18" />
        </div>
        <div class="pt115-node-body">
          <div class="pt115-node-head">
            <span class="pt115-node-title">115 资源库</span>
            <span class="pt115-node-desc">两条线的最终落点，媒体库本体（支持多根目录，每行一个）</span>
          </div>
          <div class="d-flex flex-wrap align-start ga-2 mt-1">
            <span class="pt115-field-label">资源库根目录</span>
            <v-textarea
              v-model="form.u115_library_roots_text"
              rows="1"
              auto-grow
              placeholder="/影视资源"
              density="compact"
              variant="outlined"
              hide-details
              class="flex-grow-1"
            />
            <v-btn
              size="x-small"
              color="primary"
              variant="tonal"
              prepend-icon="mdi-magnify"
              class="pt115-browse-btn"
              @click.stop="openPicker('cloud', 'u115_library_roots_text', '添加 115 资源库根目录', true)"
            >
              浏览 115
            </v-btn>
          </div>
        </div>
      </div>

      <div class="pt115-arrow pt115-arrow--blue" aria-hidden="true">
        <v-icon icon="mdi-arrow-down" size="14" />
      </div>

      <!-- 下游通栏节点：本地 STRM 输出 -->
      <div class="pt115-flow-node">
        <div class="pt115-node-icon pt115-node-icon--purple">
          <v-icon icon="mdi-link-variant-plus" size="18" />
        </div>
        <div class="pt115-node-body">
          <div class="pt115-node-head">
            <span class="pt115-node-title">本地 STRM 输出</span>
            <span class="pt115-node-desc">生成 .strm 播放链接，供本地播放器读取</span>
          </div>
          <div class="pt115-strm-row mt-1">
            <div class="pt115-strm-field pt115-strm-field--dir">
              <span class="pt115-field-label">输出目录</span>
              <v-text-field
                v-model="form.local_strm_root"
                placeholder="/网盘/STRM"
                density="compact"
                variant="outlined"
                hide-details
                class="flex-grow-1"
              />
              <v-btn
                size="x-small"
                color="primary"
                variant="tonal"
                prepend-icon="mdi-folder-search-outline"
                class="pt115-browse-btn"
                @click.stop="openPicker('local', 'local_strm_root', '选择 NAS 本地 STRM 输出根目录', false)"
              >
                选择目录
              </v-btn>
            </div>
            <div class="pt115-strm-field pt115-strm-field--origin">
              <span class="pt115-field-label">MoviePilot 地址</span>
              <v-text-field
                v-model="form.strm_helper_origin"
                placeholder="自动探测"
                density="compact"
                variant="outlined"
                hide-details
                class="flex-grow-1"
              />
            </div>
            <div class="pt115-strm-field pt115-strm-field--fmt">
              <span class="pt115-field-label">链接格式</span>
              <v-select
                v-model="form.strm_url_format"
                :items="['pickcode', 'pickname']"
                density="compact"
                variant="outlined"
                hide-details
                style="min-width: 108px;"
              />
            </div>
          </div>
        </div>
      </div>

      <!-- 底部操作栏：真实执行开关 + 保存配置 -->
      <div class="pt115-flow-footer mt-2">
        <div class="d-flex flex-wrap align-center ga-3">
          <div class="pt115-live-toggle">
            <v-icon
              icon="mdi-shield-alert-outline"
              :color="form.real_115_write_enabled ? 'error' : 'primary'"
              size="19"
            />
            <strong class="text-body-2 pt115-live-label">真实执行</strong>
            <v-switch
              v-model="form.real_115_write_enabled"
              color="error"
              density="compact"
              inline
              hide-details
              aria-label="启用真实 115 执行"
              class="pt115-live-switch"
            />
          </div>
          <span class="pt115-footer-divider d-none d-sm-inline" />
          <span class="text-body-2 text-medium-emphasis">
            关闭时仅模拟，洗版旧文件仅移入暂存区。
          </span>
        </div>
        <v-btn
          size="small"
          class="pt115-action-btn pt115-save-gradient-btn ms-auto"
          color="primary"
          variant="flat"
          rounded="pill"
          prepend-icon="mdi-content-save-outline"
          :loading="saving"
          :disabled="saving || !loaded"
          @click="saveConfig"
        >
          保存配置
        </v-btn>
      </div>
    </template>
  </div>

  <v-dialog v-model="picker.open" max-width="640">
    <v-card rounded="lg">
      <v-card-title class="d-flex align-center justify-space-between">
        <span>{{ picker.title }}</span>
        <v-btn icon="mdi-close" size="small" variant="text" @click="picker.open = false" />
      </v-card-title>
      <v-card-subtitle class="d-flex align-center justify-space-between ga-2 pb-2">
        <span class="text-truncate">当前路径：<strong>{{ picker.path }}</strong></span>
        <v-btn
          size="x-small"
          variant="tonal"
          prepend-icon="mdi-arrow-up"
          :disabled="picker.path === '/' || picker.loading"
          @click="loadPickerDir(picker.parent)"
        >
          返回上级
        </v-btn>
      </v-card-subtitle>
      <v-divider />
      <v-card-text style="max-height: 360px; overflow-y: auto">
        <v-progress-linear v-if="picker.loading" indeterminate color="primary" class="mb-2" />
        <v-alert v-if="picker.error" type="error" variant="tonal" density="compact" class="mb-2">
          {{ picker.error }}
        </v-alert>
        <v-list v-if="picker.items.length" density="compact">
          <v-list-item
            v-for="item in picker.items"
            :key="item.path"
            prepend-icon="mdi-folder-outline"
            :title="item.name"
            :subtitle="item.path"
            @click="loadPickerDir(item.path)"
          />
        </v-list>
        <div v-else-if="!picker.loading && !picker.error" class="text-body-2 text-medium-emphasis py-4 text-center">
          当前目录下没有子文件夹，可直接点击下方「选择当前目录」。
        </div>
      </v-card-text>
      <v-divider />
      <v-card-actions class="justify-end ga-2 pa-3">
        <v-btn variant="text" @click="picker.open = false">取消</v-btn>
        <v-btn color="primary" variant="flat" @click="confirmPickerPath">
          {{ picker.multi ? '添加当前目录' : '选择当前目录' }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<style scoped>
.pt115-flow-config {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.pt115-flow-config :deep(.v-field) {
  --v-input-control-height: 34px;
  min-height: 34px;
  font-size: 0.84rem;
}
.pt115-flow-config :deep(.v-field__input) {
  min-height: 34px;
  padding-top: 4px;
  padding-bottom: 4px;
}
.pt115-flow-topbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.pt115-flow-brand-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  border-radius: 9px;
  background: linear-gradient(135deg, #3b82f6, #60a5fa);
  color: #fff;
  box-shadow: 0 3px 8px rgba(59, 130, 246, 0.24);
}
.pt115-flow-title {
  margin: 0;
  font-size: 0.98rem;
  font-weight: 700;
}
.pt115-swimlanes {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
  align-items: stretch;
}
.pt115-lane {
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.pt115-lane-banner {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 6px 12px;
  border-radius: 10px;
  font-weight: 700;
  font-size: 0.85rem;
  margin-bottom: 8px;
}
.pt115-lane-banner--blue {
  background: linear-gradient(90deg, rgba(59, 130, 246, 0.16), rgba(96, 165, 250, 0.24));
  color: #1d4ed8;
  border: 1px solid rgba(59, 130, 246, 0.25);
}
.pt115-lane-banner--pink {
  background: linear-gradient(90deg, rgba(236, 72, 153, 0.14), rgba(244, 114, 182, 0.22));
  color: #be185d;
  border: 1px solid rgba(236, 72, 153, 0.24);
}
.pt115-flow-node {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 9px 12px;
  border-radius: 12px;
  background: rgba(var(--v-theme-surface), 0.9);
  border: 1px solid rgba(var(--v-theme-on-surface), 0.1);
  box-shadow: 0 3px 10px rgba(15, 23, 42, 0.04);
}
.pt115-flow-node--static {
  flex: 1 1 auto;
  align-items: center;
}
.pt115-flow-node--compact {
  padding: 8px 10px;
  gap: 8px;
}
.pt115-flow-node--library {
  border-color: rgba(59, 130, 246, 0.45);
  background: linear-gradient(180deg, rgba(59, 130, 246, 0.05), rgba(var(--v-theme-surface), 0.94));
}
.pt115-node-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  border-radius: 9px;
  flex-shrink: 0;
}
.pt115-node-icon--blue {
  background: rgba(59, 130, 246, 0.12);
  color: #2563eb;
}
.pt115-node-icon--pink {
  background: rgba(236, 72, 153, 0.12);
  color: #db2777;
}
.pt115-node-icon--purple {
  background: rgba(124, 58, 237, 0.12);
  color: #7c3aed;
}
.pt115-node-body {
  flex: 1 1 auto;
  min-width: 0;
}
.pt115-node-head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 8px;
}
.pt115-node-title {
  font-weight: 700;
  font-size: 0.88rem;
  line-height: 1.3;
  white-space: nowrap;
}
.pt115-node-desc {
  font-size: 0.75rem;
  opacity: 0.72;
  line-height: 1.25;
}
.pt115-conn-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 9px;
  border-radius: 999px;
  font-size: 0.74rem;
  font-weight: 600;
  white-space: nowrap;
  flex-shrink: 0;
}
.pt115-conn-chip--ok {
  background: rgba(34, 197, 94, 0.14);
  color: #15803d;
  border: 1px solid rgba(34, 197, 94, 0.3);
}
.pt115-conn-chip--idle {
  background: rgba(148, 163, 184, 0.16);
  color: #475569;
  border: 1px solid rgba(148, 163, 184, 0.3);
}
.pt115-arrow {
  display: flex;
  justify-content: center;
  align-items: center;
  height: 16px;
}
.pt115-arrow--blue { color: #3b82f6; }
.pt115-arrow--pink { color: #ec4899; }
.pt115-fork-connector {
  height: 18px;
  color: #3b82f6;
}
.pt115-fork-svg {
  width: 100%;
  height: 18px;
  display: block;
}
.pt115-fork-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.45fr) minmax(0, 0.9fr);
  gap: 10px;
}
.pt115-merge-connector {
  height: 20px;
}
.pt115-merge-svg {
  width: 100%;
  height: 20px;
  display: block;
}
.pt115-field-label {
  font-size: 0.78rem;
  font-weight: 600;
  white-space: nowrap;
  align-self: center;
  opacity: 0.82;
}
.pt115-browse-btn {
  flex-shrink: 0;
  height: 34px !important;
}
.pt115-strm-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
}
.pt115-strm-field {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.pt115-strm-field--dir { flex: 1.5 1 260px; }
.pt115-strm-field--origin { flex: 1 1 180px; }
.pt115-strm-field--fmt { flex: 0 0 auto; }
.pt115-flow-footer {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 8px 14px;
  border-radius: 12px;
  background: rgba(var(--v-theme-surface), 0.92);
  border: 1px solid rgba(var(--v-theme-on-surface), 0.1);
  box-shadow: 0 3px 10px rgba(15, 23, 42, 0.05);
}
.pt115-live-toggle {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}
.pt115-live-label {
  white-space: nowrap;
  flex-shrink: 0;
}
.pt115-live-switch {
  flex: 0 0 auto !important;
  margin-left: 4px;
}
.pt115-live-switch :deep(.v-selection-control) {
  min-height: 28px;
}
.pt115-footer-divider {
  width: 1px;
  height: 16px;
  background: rgba(var(--v-theme-on-surface), 0.18);
}
.pt115-save-gradient-btn {
  min-width: 112px;
  background: linear-gradient(135deg, #2563eb, #3b82f6) !important;
  color: #fff !important;
}
@media (max-width: 900px) {
  .pt115-swimlanes {
    grid-template-columns: 1fr;
  }
  .pt115-fork-grid {
    grid-template-columns: 1fr;
  }
}
</style>
