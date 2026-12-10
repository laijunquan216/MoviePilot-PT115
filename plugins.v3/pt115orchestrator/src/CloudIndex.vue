<script setup>
import { onBeforeUnmount, reactive, ref, watch } from 'vue'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const defaults = { role: '', name: '', file_id: '', tmdb_id: '' }
const draft = reactive({ ...defaults })
const filters = ref({ ...defaults })
const page = ref(1)
const pageSize = 20
const items = ref([])
const total = ref(0)
const roots = ref([])
const scans = ref([])
const enabled = ref(false)
const root = ref('')
const target = ref('')
const loading = ref(false)
const submitting = ref(false)
const error = ref('')
const notice = ref('')
let active

const roles = { library: '正式影视库', package: '待处理资源包', pt: 'PT 上传索引' }
const states = {
  queued: '排队中', running: '扫描中', complete: '覆盖已确认', partial: '部分覆盖',
  failed: '失败', cancelled: '已取消',
}
const verdicts = { candidate: '待校验', unknown: '未知', verified: '已验证', mismatch: '不匹配' }
const checks = { strm: 'STRM', pt_upload: 'PT 上传' }
const problems = {
  provider_coverage_unverified: '宿主列表缺少完整覆盖证据',
  page_total_mismatch: '可信总数和实际条目数不一致',
  provider_timeout: '存储请求超时',
  provider_unavailable: '存储暂不可用',
  snapshot_changed: '断点后的目录快照已变化',
  directory_identity_changed: '目录身份与配置不一致',
}
const url = tail => `plugin/${props.pluginId}/cloud/${tail}`
const formatDate = value => value ? new Date(value).toLocaleString('zh-CN') : '尚未扫描'
const tmdb = row => row.facts.find(fact => fact.field === 'tmdb_id')

async function refresh() {
  active?.abort()
  const controller = new AbortController()
  active = controller
  loading.value = true
  error.value = ''
  try {
    const params = { page: page.value, page_size: pageSize }
    for (const [key, value] of Object.entries(filters.value)) if (value) params[key] = value
    const options = { signal: controller.signal, feedback: 'silent' }
    const [index, coverage] = await Promise.all([
      props.api.get(url('items'), { ...options, params }),
      props.api.get(url('scans'), options),
    ])
    if (active !== controller) return
    items.value = index.items
    total.value = index.total
    roots.value = coverage.roots
    scans.value = coverage.scans
    enabled.value = coverage.enabled
    if (!coverage.roots.some(item => String(item.id) === root.value)) {
      root.value = coverage.roots.length ? String(coverage.roots[0].id) : ''
    }
    const lastPage = Math.max(1, Math.ceil(index.total / pageSize))
    if (page.value > lastPage) page.value = lastPage
  } catch {
    if (!controller.signal.aborted) error.value = '读取云端索引失败，可刷新重试。'
  } finally {
    if (active === controller) loading.value = false
  }
}

function apply() {
  page.value = 1
  filters.value = { ...draft }
}
function selectVersion(item) {
  Object.assign(draft, defaults)
  draft.tmdb_id = tmdb(item).value
  apply()
}
async function submit(mode) {
  if (!enabled.value || !root.value || submitting.value) return
  const instance = props.pluginId
  submitting.value = true
  notice.value = ''
  error.value = ''
  try {
    const request = await props.api.post(url('scans'), undefined, {
      params: { root_id: root.value, mode, ...(mode === 'rescan' && target.value ? { target_id: target.value } : {}) },
      feedback: 'silent',
    })
    if (instance !== props.pluginId) return
    await refresh()
    notice.value = `扫描任务 #${request.scan_id} 已提交`
  } catch {
    if (instance === props.pluginId) error.value = '扫描提交失败，请检查索引开关、目录 ID 和根目录范围。'
  } finally {
    submitting.value = false
  }
}
watch([() => props.pluginId, page, filters], refresh, { immediate: true })
watch(root, () => { target.value = '' })
onBeforeUnmount(() => active?.abort())
</script>

<template>
  <section class="cloud-index" :aria-busy="loading">
    <h2>115 云端资源索引</h2>
    <p v-if="!enabled">扫描未启用。启用插件设置中的云端索引后可提交扫描。</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-if="notice" role="status">{{ notice }}</p>
    <form class="controls" @submit.prevent="apply">
      <label>索引范围
        <select v-model="draft.role" aria-label="索引范围">
          <option value="">全部范围</option>
          <option v-for="(label, value) in roles" :key="value" :value="value">{{ label }}</option>
        </select>
      </label>
      <label>文件名<input v-model.trim="draft.name" maxlength="256"></label>
      <label>文件或目录 ID<input v-model.trim="draft.file_id" maxlength="128"></label>
      <label>TMDB ID<input v-model.trim="draft.tmdb_id" maxlength="16" inputmode="numeric"></label>
      <button type="submit" :disabled="loading">查询索引</button>
    </form>
    <div class="controls">
      <label>扫描根目录
        <select v-model="root" aria-label="扫描根目录" :disabled="!roots.length">
          <option v-for="item in roots" :key="item.id" :value="String(item.id)">
            {{ roles[item.role] }} · {{ item.storage }} · {{ item.path }}
          </option>
        </select>
      </label>
      <label>重扫目录 ID（留空重扫根目录）<input v-model.trim="target" maxlength="128" :disabled="!enabled"></label>
      <button type="button" :disabled="!enabled || !root || submitting" @click="submit('incremental')">增量扫描</button>
      <button type="button" :disabled="!enabled || !root || submitting" @click="submit('rescan')">重新扫描</button>
      <button type="button" :disabled="loading" @click="refresh">刷新状态</button>
    </div>
    <div v-if="roots.length" class="table-wrap">
      <table>
        <caption>索引覆盖</caption>
        <thead><tr><th>路径</th><th>范围</th><th>覆盖状态</th><th>更新时间</th></tr></thead>
        <tbody><tr v-for="item in roots" :key="item.id">
          <td>{{ item.path }}</td><td>{{ roles[item.role] }}</td>
          <td>{{ states[item.coverage] || '未扫描' }}</td><td>{{ formatDate(item.updated_at) }}</td>
        </tr></tbody>
      </table>
    </div>
    <div v-if="items.length" class="table-wrap">
      <table>
        <caption>已索引对象，当前筛选 {{ total }} 项</caption>
        <thead><tr><th>文件 / 目录</th><th>文件 ID</th><th>大小</th><th>SHA1</th><th>媒体信息</th><th>关联校验</th></tr></thead>
        <tbody><tr v-for="item in items" :key="item.id">
          <td>
            <strong>{{ item.name }}</strong><small>{{ item.storage }} · {{ item.path }}</small>
            <small v-if="item.path_conflict">同路径有多个对象，待复核</small>
            <small v-if="item.original_path && item.original_path !== item.path">初见路径 {{ item.original_path }}</small>
            <small v-if="item.last_seen">最后观察 {{ formatDate(item.last_seen) }}</small>
          </td>
          <td>{{ item.provider_id }}</td>
          <td>{{ item.size == null ? '未知' : BigInt(item.size).toLocaleString('zh-CN') + ' B' }}</td>
          <td v-if="item.kind === 'file'">
            <small v-if="item.sha1">{{ item.sha1 }}</small>
            {{ item.known_duplicates == null ? '摘要或大小未知' : '同摘要同大小条目 ' + item.known_duplicates }}
          </td>
          <td v-else>目录</td>
          <td>
            <template v-if="tmdb(item)">
              <span>TMDB {{ tmdb(item).value }}{{ tmdb(item).source.includes('candidate') ? '（候选）' : '' }}</span>
              <button type="button" @click="selectVersion(item)">同 TMDB 版本</button>
            </template>
            <small v-for="fact in item.facts.filter(fact => fact.field !== 'tmdb_id')" :key="fact.field">
              {{ fact.field }} {{ fact.value }}
            </small>
            <small v-if="item.kind === 'file' && !item.facts.some(fact => fact.field !== 'tmdb_id')">质量未采集</small>
          </td>
          <td>
            <small v-for="link in item.links" :key="link.kind + link.status">
              {{ checks[link.kind] }} {{ verdicts[link.status] }} × {{ link.count }}
            </small>
            <span v-if="!item.links.length">待关联</span>
          </td>
        </tr></tbody>
      </table>
    </div>
    <p v-else-if="!loading && !error">当前筛选没有已索引对象。</p>
    <nav v-if="total > pageSize" aria-label="云端索引分页">
      <button type="button" :disabled="page === 1 || loading" @click="page--">上一页</button>
      <span>{{ page }} / {{ Math.ceil(total / pageSize) }}</span>
      <button type="button" :disabled="page * pageSize >= total || loading" @click="page++">下一页</button>
    </nav>
    <div v-if="scans.length" class="table-wrap">
      <table>
        <caption>最近扫描</caption>
        <thead><tr><th>任务</th><th>目录</th><th>状态</th><th>已观察 / 待扫目录</th><th>说明</th></tr></thead>
        <tbody><tr v-for="item in scans" :key="item.id">
          <td>#{{ item.id }}</td><td>{{ item.target_path }}</td><td>{{ states[item.state] || item.state }}</td>
          <td>{{ item.observed ?? 0 }} / {{ item.pending }}</td>
          <td>{{ problems[item.problem] || item.problem || '—' }}</td>
        </tr></tbody>
      </table>
    </div>
  </section>
</template>

<style scoped>
.cloud-index { display: grid; gap: 1rem; padding: 1rem; }
.controls { display: flex; flex-wrap: wrap; align-items: end; gap: .75rem; }
label { display: grid; gap: .3rem; }
input, select, button { border: 1px solid currentColor; border-radius: .35rem; padding: .4rem .6rem; }
button:disabled { opacity: .5; }
.table-wrap { overflow-x: auto; }
table { width: 100%; text-align: left; border-collapse: collapse; }
caption { text-align: left; font-weight: 600; padding: .35rem 0; }
th, td { padding: .55rem; border-bottom: 1px solid rgba(var(--v-theme-on-surface), .2); overflow-wrap: anywhere; }
small { display: block; opacity: .8; }
nav { display: flex; gap: .75rem; align-items: center; }
</style>
