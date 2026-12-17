<script setup>
import { ref, onBeforeUnmount, onDeactivated, watch } from 'vue'
import { apiFor, failure } from './feedback.js'
import PackageQuality from './PackageQuality.vue'
import ByteValue from './ByteValue.vue'

const props = defineProps({ api: { required: true }, pluginId: String })
const api = apiFor(props)
const url = suffix => `plugin/${props.pluginId}/packages/${suffix}`
const options = ref(null), root = ref(null), proof = ref(null), folders = ref([]), cursor = ref(null)
const packages = ref([])
const task = ref(null), busy = ref(false), running = ref(false), page = ref(1)
const error = ref(''), duplicates = ref(null)
let epoch = 0

function reset() {
  epoch++
  running.value = busy.value = false
  options.value = root.value = proof.value = task.value = duplicates.value = cursor.value = null
  packages.value = []
  folders.value = []
  error.value = ''
}
onBeforeUnmount(reset)
onDeactivated(reset)
watch([() => props.pluginId, () => props.api], reset)

async function run(fn) {
  if (busy.value) return
  const current = epoch
  busy.value = true
  error.value = ''
  const check = () => { if (epoch !== current) throw new Error() }
  const post = async (action, params = {}) => {
    check()
    const result = await api.post(url('task'), undefined, {params: {action, root_id: root.value, ...params},
      feedback: 'silent', timeout: 180000})
    check()
    if (proof.value) proof.value.calls = result.calls
    return result
  }
  try {
    await fn(post, check)
  } catch (e) {
    if (current === epoch) {
      reset()
      error.value = failure(e, '操作已停止。请检查增强索引、存储授权和根目录后重新核验')
    }
  } finally {
    if (current === epoch) busy.value = running.value = false
  }
}
function load() {
  reset()
  run(async (_, check) => {
    const data = await api.get(url('scope'), {feedback: 'silent'})
    check()
    options.value = data
    root.value = data.items.find(x => x.role === 'package')?.id
  })
}
async function status(check, id = 0, number = 1) {
  const data = await api.get(url('task'), {params: {root_id: root.value, task: id, page: number}, feedback: 'silent'})
  check()
  packages.value = data.packages || []
  if (task.value?.id !== data.task?.id) duplicates.value = null
  task.value = data.task
  page.value = number
}
function authorize() {
  run(async (post, check) => {
    proof.value = await post('authorize', {approval: options.value.approval})
    await status(check)
  })
}
function browse(offset) {
  run(async post => {
    const data = await post('directories', {offset})
    folders.value = data.items
    cursor.value = data.cursor
    if (!data.items.length) error.value = '本页没有一级资源包目录。'
  })
}
function create(position) {
  run(async (post, check) => {
    const { id } = await post('create', {position})
    duplicates.value = null
    await status(check, id)
  })
}
function scan() {
  run(async (post, check) => {
    running.value = true
    const id = task.value.id
    await post('resume', {task: id})
    while (running.value) {
      await post('advance', {task: id})
      await status(check, id)
      if (task.value.paused || !['queued','running'].includes(task.value.state)) return
    }
    await post('pause', {task: id})
    await status(check, id)
  })
}
function showDuplicates() {
  run(async (_, check) => {
    const result = await api.get(`plugin/${props.pluginId}/cloud/native/duplicates`, {feedback: 'silent'})
    check()
    duplicates.value = result.items
  })
}
</script>

<template>
  <v-card variant="outlined" class="pa-4 mb-4">
    <h2>单包扫描</h2>
    <p class="mb-3">先在插件配置中启用增强索引，添加用途为「待入库资源包」的父目录。仅扫描选中的一级子目录。</p>
    <v-btn variant="tonal" :disabled="busy" @click="load">查看已配置范围</v-btn>
    <v-alert v-if="error" class="mt-3" type="warning" variant="tonal">{{ error }}</v-alert>
    <template v-if="options">
      <div v-for="r in options.items" :key="r.id" class="my-2 scope">
        <v-btn v-if="r.role === 'package'" :disabled="busy || !!proof" :color="r.id === root ? 'primary' : undefined"
          variant="tonal" @click="root = r.id">包根 {{ r.id }}</v-btn>
        <span v-else>{{ r.role === 'library' ? '正式库' : '其他根' }}</span>
        {{ r.storage }} · {{ r.path }} · ID {{ r.provider_id }}
      </div>
      <template v-if="!proof">
        <p>仅支持同一存储的包根和正式库根。确认后读取账号身份、上述根及祖先目录元数据，不列举祖先或正式库内容。每次核验限 30 分钟、60 次宿主调用。</p>
        <v-btn color="primary" :disabled="!root" :loading="busy" @click="authorize">批准并核验范围</v-btn>
      </template>
      <template v-else>
        <p class="my-2">范围已核验 · 授权版本 {{ proof.version }} · 账号代次 {{ proof.generation }} · 本次调用 {{ proof.calls }}/60</p>
        <v-btn variant="tonal" :disabled="busy" @click="browse(0)">读取一级目录</v-btn>
        <v-btn v-if="cursor" :disabled="busy" @click="browse(cursor)">下一页目录</v-btn>
        <div v-for="folder in folders" :key="folder.position" class="my-2 scope">
          {{ folder.path }} · ID {{ folder.directory }}
          <v-btn size="small" :disabled="busy || ['queued','running'].includes(task?.state)"
            @click="create(folder.position)">创建任务</v-btn>
        </div>
      </template>
    </template>
    <v-progress-linear v-if="busy" indeterminate class="my-3" color="primary" />
    <template v-if="task">
      <v-select v-if="packages.length" label="选择已封存资源包（最近 100 包）"
        :items="packages" item-title="path" item-value="id" :model-value="task.id"
        :disabled="busy || ['queued','running'].includes(task.state)"
        @update:model-value="id => run((_, check) => status(check, id))" />
      <h3 class="mt-4 scope">任务 #{{ task.id }} · {{ task.target_path }}</h3>
      <div class="my-3 d-flex flex-wrap ga-2">
        <v-chip :color="task.complete ? 'success' : 'warning'">{{ task.complete ? '完整清单已封存' : task.paused ? '已暂停 · 不完整' : '未封存 · 不完整' }}</v-chip>
        <v-chip>{{ task.files }} 个文件</v-chip><v-chip>{{ task.dirs }} 个子目录</v-chip>
        <v-chip>已知容量 <ByteValue :value="task.bytes" /></v-chip>
        <v-chip v-if="task.unknown_sizes">{{ task.unknown_sizes }} 个大小未知</v-chip>
      </div>
      <p>成功收录 {{ task.members }} 项 · 失败 {{ task.failure_count }} 页 · 扫描请求 {{ task.request_count }} 页 · 宿主调用 {{ task.native_requests }} 次</p>
      <p v-if="task.problem">停止原因 {{ task.problem }}</p>
      <div class="my-2 d-flex flex-wrap ga-2">
        <v-btn v-if="running" @click="running = false">本页后暂停</v-btn>
        <v-btn v-else-if="['queued','running'].includes(task.state)" :disabled="busy" color="primary" @click="scan">{{ task.members ? '继续扫描' : '启动只读扫描' }}</v-btn>
        <v-btn :disabled="busy" variant="text" @click="run((_, check) => status(check, task.id, page))">刷新进度</v-btn>
        <v-btn v-if="task.complete" :disabled="busy" variant="tonal" @click="showDuplicates">索引精确重复候选</v-btn>
      </div>
      <p v-if="!task.complete">请保持页面打开。离开后仅保留已提交的分页，重新核验后可继续。</p>
      <PackageQuality v-if="task.complete" :key="task.id" :api="api" :url="url('recognize')"
        :root="root" :task="task.id" :files="task.files" :busy="busy" @run="run" />
      <div v-if="duplicates">
        <p>统一增强索引前 20 组 · 同存储、大小和 SHA1 一致 · 共显示 {{ duplicates.length }} 组</p>
        <p class="scope" v-for="g in duplicates" :key="g.example_id">{{ g.files }} 份 · {{ g.members.map(m => m.path).join('、') }}</p>
      </div>
      <div v-if="task.members" class="d-flex align-center ga-2 my-2">
        <v-btn size="small" :disabled="busy || page === 1" @click="run((_,check) => status(check,task.id,page-1))">上一页成员</v-btn>
        {{ page }} / {{ Math.ceil(task.members / 50) }}
        <v-btn size="small" :disabled="busy || page*50 >= task.members" @click="run((_,check) => status(check,task.id,page+1))">下一页成员</v-btn>
      </div>
      <v-table v-if="task.members" height="320" fixed-header density="compact">
        <thead><tr><th>相对路径</th><th>对象 ID</th><th>父目录 ID</th><th>字节</th><th>SHA1</th></tr></thead>
        <tbody><tr v-for="i in task.items" :key="i.provider_id"><td>{{ i.relative_path }}{{ i.kind === 'dir' ? '/' : '' }}</td>
          <td>{{ i.provider_id }}</td><td>{{ i.parent_provider_id }}</td><td>{{ i.size ?? '—' }}</td><td>{{ i.sha1 || '—' }}</td></tr></tbody>
      </v-table>
    </template>
  </v-card>
</template>

<style scoped>
.scope { overflow-wrap: anywhere; }
td { white-space: nowrap; }
</style>
