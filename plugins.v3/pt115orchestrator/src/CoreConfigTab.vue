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
const activeSection = ref('overview')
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
// 第二期展示层：下拉只显示存储名称，不展示 storage-<uuid>（value 不变）
const displayStorageOptions = computed(() => storageOptions.value.map(option => {
  const title = String(option.title || '').replace(/\s*\([^)]*\)\s*$/, '').trim()
  return { value: option.value, title: title && title !== option.value ? title : '115 存储实例' }
}))
const libraryRootList = computed(() =>
  String(form.value.u115_library_roots_text || '').split('\n').map(s => s.trim()).filter(Boolean)
)
const packageRootList = computed(() =>
  String(form.value.u115_package_roots_text || '').split('\n').map(s => s.trim()).filter(Boolean)
)
const configSections = computed(() => [
  {
    key: 'overview',
    label: '模块概览与拓扑',
    icon: 'mdi-view-grid-outline',
    tone: 'blue',
    badge: loaded.value ? '就绪' : '加载中',
    badgeTone: loaded.value ? 'blue' : 'neutral',
  },
  {
    key: 'storage',
    label: '115 存储与目录',
    icon: 'mdi-cloud-outline',
    tone: 'blue',
    badge: libraryRootList.value.length ? `${libraryRootList.value.length} 路径` : '待配置',
    badgeTone: libraryRootList.value.length ? 'green' : 'amber',
  },
  {
    key: 'strm',
    label: '规则组与 STRM',
    icon: 'mdi-tune-variant',
    tone: 'pink',
    badge: form.value.local_strm_root ? '已配置' : '待配置',
    badgeTone: form.value.local_strm_root ? 'green' : 'amber',
  },
  {
    key: 'safety',
    label: '安全与执行模式',
    icon: 'mdi-shield-lock-outline',
    tone: form.value.real_115_write_enabled ? 'red' : 'green',
    badge: form.value.real_115_write_enabled ? '真实写入' : '模拟安全',
    badgeTone: form.value.real_115_write_enabled ? 'red' : 'green',
  },
])
const moduleTiles = computed(() => [
  {
    section: 'storage',
    title: '115 存储实例',
    desc: form.value.u115_storage ? '已绑定 MoviePilot 115 存储' : '尚未选择 115 存储实例',
    icon: 'mdi-cloud-check-outline',
    tone: 'blue',
    enabled: Boolean(form.value.u115_storage),
    statusText: form.value.u115_storage ? '已启用' : '未配置',
  },
  {
    section: 'storage',
    title: '资源库与大包目录',
    desc: `资源库 ${libraryRootList.value.length} 个 · 大包 ${packageRootList.value.length} 个`,
    icon: 'mdi-folder-multiple-outline',
    tone: 'blue',
    enabled: libraryRootList.value.length > 0,
    statusText: libraryRootList.value.length > 0 ? '已启用' : '未配置',
  },
  {
    section: 'strm',
    title: 'STRM 输出与规则组',
    desc: form.value.priority_rule_group || `格式：${form.value.strm_url_format || 'pickcode'}`,
    icon: 'mdi-file-link-outline',
    tone: 'pink',
    enabled: Boolean(form.value.local_strm_root),
    statusText: form.value.local_strm_root ? '已启用' : '未配置',
  },
  {
    section: 'safety',
    title: '真实 115 写入执行',
    desc: form.value.real_115_write_enabled ? '已开启移动重命名，旧版移入暂存区' : '默认关闭，当前为安全 Dry-Run',
    icon: 'mdi-shield-check-outline',
    tone: form.value.real_115_write_enabled ? 'amber' : 'green',
    enabled: Boolean(form.value.real_115_write_enabled),
    statusText: form.value.real_115_write_enabled ? '已启用' : '已禁用',
  },
])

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
        picker.value.error = '请先在上方选择 115 存储实例'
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
  <div class="pt115-config-split">
    <!-- 左侧分组导航（图标 + 名称 + 状态徽标） -->
    <aside class="pt115-config-rail" aria-label="通用配置分组导航">
      <div class="pt115-rail-title">配置分组</div>
      <button
        v-for="sec in configSections"
        :key="sec.key"
        type="button"
        class="pt115-rail-item"
        :class="{ 'pt115-rail-item--active': activeSection === sec.key }"
        @click="activeSection = sec.key"
      >
        <span class="pt115-icon-badge" :class="`pt115-icon-badge--${sec.tone}`">
          <v-icon :icon="sec.icon" size="16" />
        </span>
        <span class="pt115-rail-label">{{ sec.label }}</span>
        <span class="pt115-badge" :class="`pt115-badge--${sec.badgeTone}`">{{ sec.badge }}</span>
      </button>

      <div class="mt-2 pt-2" style="border-top: 1px solid var(--pt115-border);">
        <v-btn
          block
          size="small"
          variant="tonal"
          color="secondary"
          prepend-icon="mdi-import"
          :loading="importing"
          @click="importFromHelper"
        >
          从 STRM 助手导入
        </v-btn>
      </div>
    </aside>

    <!-- 右侧内容区 -->
    <div class="pt115-config-main">
      <v-alert
        v-if="feedback"
        :type="feedback.type"
        variant="tonal"
        density="compact"
        rounded="lg"
        closable
        @click:close="feedback = null"
      >
        {{ feedback.text }}
      </v-alert>

      <v-card v-if="loading && !loaded" variant="outlined" class="pa-5 pt115-stage-placeholder">
        <v-skeleton-loader type="heading, paragraph, actions" class="bg-transparent" />
      </v-card>

      <template v-else>
        <!-- 分组 0：模块概览与路径拓扑 -->
        <template v-if="activeSection === 'overview'">
          <v-card variant="outlined" class="pa-4">
            <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
              <h2 class="pt115-section-title">
                <span class="pt115-icon-badge"><v-icon size="16" icon="mdi-view-grid-outline" /></span>
                <span>功能模块状态总览</span>
              </h2>
              <span class="pt115-badge pt115-badge--blue">点击模块直达配置</span>
            </div>
            <div class="pt115-module-grid">
              <button
                v-for="tile in moduleTiles"
                :key="tile.title"
                type="button"
                class="pt115-module-tile"
                @click="activeSection = tile.section"
              >
                <div class="d-flex align-center ga-3" style="min-width: 0;">
                  <span class="pt115-icon-badge" :class="`pt115-icon-badge--${tile.tone}`">
                    <v-icon :icon="tile.icon" size="17" />
                  </span>
                  <div style="min-width: 0;">
                    <div class="text-body-2 font-weight-bold pt-wrap-text">{{ tile.title }}</div>
                    <div class="pt115-path-text pt-wrap-text">{{ tile.desc }}</div>
                  </div>
                </div>
                <span class="pt115-badge" :class="tile.enabled ? 'pt115-badge--green' : 'pt115-badge--neutral'">
                  <span class="pt115-badge-dot" />
                  {{ tile.statusText }}
                </span>
              </button>
            </div>
          </v-card>

          <v-card variant="outlined" class="pa-4">
            <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
              <h2 class="pt115-section-title">
                <span class="pt115-icon-badge pt115-icon-badge--pink"><v-icon size="16" icon="mdi-sitemap-outline" /></span>
                <span>路径拓扑映射</span>
              </h2>
              <span class="pt115-badge" :class="helperDetected ? 'pt115-badge--green' : 'pt115-badge--neutral'">
                <span class="pt115-badge-dot" />
                {{ helperDetected ? '已检测到 STRM 助手' : '独立配置模式' }}
              </span>
            </div>
            <div class="pt115-topology-flow">
              <div class="pt115-topology-node">
                <div class="pt115-topology-label">
                  <v-icon size="14" color="primary" icon="mdi-package-variant-closed" />
                  <span>115 源目录（大包 / 库）</span>
                </div>
                <div class="pt115-topology-path" :title="packageRootList[0] || libraryRootList[0] || '未配置'">
                  {{ packageRootList[0] || libraryRootList[0] || '尚未配置 115 目录' }}
                </div>
              </div>
              <div class="pt115-topology-arrow"><v-icon size="18" icon="mdi-arrow-right-circle-outline" /></div>
              <div class="pt115-topology-node">
                <div class="pt115-topology-label">
                  <v-icon size="14" color="warning" icon="mdi-archive-outline" />
                  <span>洗版旧版暂存区</span>
                </div>
                <div class="pt115-topology-path" :title="form.u115_staging_root || '/PT115洗版暂存'">
                  {{ form.u115_staging_root || '/PT115洗版暂存' }}
                </div>
              </div>
              <div class="pt115-topology-arrow"><v-icon size="18" icon="mdi-arrow-right-circle-outline" /></div>
              <div class="pt115-topology-node">
                <div class="pt115-topology-label">
                  <v-icon size="14" color="secondary" icon="mdi-folder-play-outline" />
                  <span>本地 STRM 输出根</span>
                </div>
                <div class="pt115-topology-path" :title="form.local_strm_root || '未配置'">
                  {{ form.local_strm_root || '尚未配置本地 STRM 根目录' }}
                </div>
              </div>
            </div>
          </v-card>
        </template>

        <!-- 分组 1：115 存储与目录配置 -->
        <v-card v-if="activeSection === 'storage'" variant="outlined" class="pa-4">
          <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-3">
            <h2 class="pt115-section-title">
              <span class="pt115-icon-badge"><v-icon size="16" icon="mdi-cloud-outline" /></span>
              <span>115 存储与目录配置</span>
            </h2>
            <v-btn
              size="small"
              variant="tonal"
              color="secondary"
              prepend-icon="mdi-import"
              :loading="importing"
              @click="importFromHelper"
            >
              一键从 115网盘STRM助手 导入
            </v-btn>
          </div>
          <div class="d-flex flex-column ga-3">
            <v-select
              v-model="form.u115_storage"
              :items="displayStorageOptions"
              item-title="title"
              item-value="value"
              label="115 存储实例（自动读取 MP 已配置存储）"
              :hint="storageOptions.length ? '已自动加载 MoviePilot 中的 115 存储实例' : '未检测到 MP 中的 115 存储，请先在 MoviePilot 存储设置中添加 115 网盘'"
              persistent-hint
              density="compact"
              variant="outlined"
            />

            <div class="d-flex align-start ga-2">
              <v-textarea
                v-model="form.u115_library_roots_text"
                label="115 资源库根目录（每行一个绝对路径）"
                rows="2"
                density="compact"
                variant="outlined"
                hide-details
                class="flex-grow-1"
              />
              <v-btn
                size="small"
                variant="outlined"
                prepend-icon="mdi-folder-search-outline"
                class="mt-1"
                @click="openPicker('cloud', 'u115_library_roots_text', '选择 115 资源库根目录（可多次添加）', true)"
              >
                浏览 115
              </v-btn>
            </div>

            <div class="d-flex align-start ga-2">
              <v-textarea
                v-model="form.u115_package_roots_text"
                label="待扫描 115 资源大包目录（每行一个绝对路径）"
                rows="2"
                density="compact"
                variant="outlined"
                hide-details
                class="flex-grow-1"
              />
              <v-btn
                size="small"
                variant="outlined"
                prepend-icon="mdi-folder-search-outline"
                class="mt-1"
                @click="openPicker('cloud', 'u115_package_roots_text', '选择待扫描 115 资源大包目录（可多次添加）', true)"
              >
                浏览 115
              </v-btn>
            </div>

            <div class="d-flex align-start ga-2">
              <v-text-field
                v-model="form.u115_staging_root"
                label="洗版旧文件暂存目录（绝不硬删）"
                density="compact"
                variant="outlined"
                hide-details
                class="flex-grow-1"
              />
              <v-btn
                size="small"
                variant="outlined"
                prepend-icon="mdi-folder-search-outline"
                class="mt-1"
                @click.stop="openPicker('cloud', 'u115_staging_root', '选择 115 洗版旧文件暂存目录', false)"
              >
                浏览 115
              </v-btn>
            </div>
          </div>
        </v-card>

        <!-- 分组 2：规则组与本地 STRM 输出 -->
        <v-card v-if="activeSection === 'strm'" variant="outlined" class="pa-4">
          <div class="d-flex align-center ga-2 mb-3">
            <h2 class="pt115-section-title">
              <span class="pt115-icon-badge pt115-icon-badge--pink"><v-icon size="16" icon="mdi-tune-variant" /></span>
              <span>规则组与本地 STRM 输出</span>
            </h2>
          </div>
          <div class="d-flex flex-column ga-3">
            <div class="d-flex align-start ga-2">
              <v-text-field
                v-model="form.local_strm_root"
                label="本地 STRM 输出根目录（NAS 本地路径）"
                density="compact"
                variant="outlined"
                hide-details
                class="flex-grow-1"
              />
              <v-btn
                size="small"
                variant="outlined"
                prepend-icon="mdi-folder-search-outline"
                class="mt-1"
                @click.stop="openPicker('local', 'local_strm_root', '选择 NAS 本地 STRM 输出根目录', false)"
              >
                选择目录
              </v-btn>
            </div>

            <v-select
              v-model="form.priority_rule_group"
              :items="ruleGroups.map(g => g.name)"
              label="MoviePilot 优先级规则组（动态读取）"
              density="compact"
              variant="outlined"
              hide-details
            />

            <v-text-field
              v-model="form.strm_helper_origin"
              label="MoviePilot 访问地址（用于生成 .strm 302 播放链接，默认自动探测）"
              density="compact"
              variant="outlined"
              hide-details
            />

            <v-select
              v-model="form.strm_url_format"
              :items="['pickcode', 'pickname']"
              label="P115StrmHelper .strm 链接格式"
              density="compact"
              variant="outlined"
              hide-details
            />
          </div>
        </v-card>

        <!-- 分组 3：安全与执行模式 -->
        <v-card v-if="activeSection === 'safety'" variant="outlined" class="pa-4">
          <div class="d-flex align-center ga-2 mb-3">
            <h2 class="pt115-section-title">
              <span class="pt115-icon-badge" :class="form.real_115_write_enabled ? 'pt115-icon-badge--red' : 'pt115-icon-badge--green'">
                <v-icon size="16" icon="mdi-shield-lock-outline" />
              </span>
              <span>安全护栏与真实执行开关</span>
            </h2>
          </div>
          <v-switch
            v-model="form.real_115_write_enabled"
            color="error"
            label="启用真实 115 执行（默认关闭为安全 Dry-Run 模拟；开启后仅执行所选移动重命名，洗版旧文件移入暂存区绝不硬删）"
            density="compact"
            hide-details
          />
        </v-card>
      </template>

      <!-- 底部固定操作栏（保存按钮固定右下角） -->
      <div class="pt115-sticky-save">
        <span class="pt115-inline-note">
          {{ form.real_115_write_enabled ? '当前：真实执行模式（旧版移入暂存区）' : '当前：安全 Dry-Run 模拟模式' }}
        </span>
        <v-btn
          class="pt115-action-btn ms-auto"
          color="primary"
          variant="flat"
          prepend-icon="mdi-content-save-outline"
          :loading="saving"
          :disabled="saving || !loaded"
          @click="saveConfig"
        >
          保存配置
        </v-btn>
      </div>
    </div>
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
