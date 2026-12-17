<script setup>
import { onBeforeUnmount, onDeactivated, reactive, ref, watch } from 'vue'
import { apiFor } from './feedback.js'
import { asDate } from './presentation.js'
import { previewReader, statuses, validRoot } from './packagePreview.js'

const props = defineProps({ api: { required: true }, pluginId: String, timezone: String, showRoots: Boolean })
const root = ref('')
const state = reactive({ loading: false, page: null, error: '' })
const api = apiFor(props)
const reader = previewReader(api, state)
const roots = ref([])
const pending = ref(false)
let request

function reset() {
  request?.abort()
  request = null
  pending.value = false
  roots.value = []
  reader.reset()
}

async function refreshRoots() {
  reset()
  root.value = ''
  const controller = new AbortController()
  request = controller
  pending.value = true
  try {
    const { items } = await api.get(`plugin/${props.pluginId}/packages`, {
      signal: controller.signal, feedback: 'silent',
    })
    if (request !== controller) return
    const ids = new Set()
    if (!Array.isArray(items) || !items.length) throw new Error()
    roots.value = items.map(({ root_id: id, coverage_level: level, estimated_calls: calls }) => {
      if (!validRoot(id) || ids.has(id) || ![0, 1, 2, 3].includes(level) ||
          (calls !== null && (!Number.isSafeInteger(calls) || calls <= 0 || level < 2))) throw new Error()
      ids.add(id)
      return { id, level, calls }
    })
  } catch {
    if (request === controller) state.error = '无法读取授权根，请检查登录和服务端授权后重试。'
  } finally {
    if (request === controller) {
      request = null
      pending.value = false
    }
  }
}

function selectRoot(id) {
  root.value = id
  reader.load(props.pluginId, id)
}

watch(root, reader.reset, { flush: 'sync' })
watch(() => state.error, error => { if (error) roots.value = [] }, { flush: 'sync' })
watch([() => props.pluginId, () => props.api], reset, { flush: 'sync' })
onBeforeUnmount(reset)
onDeactivated(reset)
</script>

<template>
  <section :aria-busy="state.loading || pending">
    <div v-if="showRoots" class="mb-4">
      <v-btn :loading="pending" @click="refreshRoots">读取授权根</v-btn>
      <template v-if="roots.length">
        <p>本地预览无需云端调用。补扫估算参考最近一次整根扫描的原生调用数，实际消耗可能变化。</p>
        <div v-for="item in roots" :key="item.id" class="my-2">
          <v-btn :disabled="state.loading" @click="selectRoot(item.id)">预览根 {{ item.id }}</v-btn>
          覆盖 C{{ item.level }} · 补扫{{ item.calls === null ? '成本未知' : '约 ' + item.calls + ' 次' }}
        </div>
      </template>
    </div>
    <h2>资源包只读预览</h2>
    <p>从「115 资源索引」复制增强目录的本地根编号。每页重新核验授权，仅显示索引中已观察到的直属条目，不代表资源包完整。</p>
    <v-text-field v-model="root" :disabled="pending" label="本地根编号" inputmode="numeric" clearable
                  :error-messages="root && !validRoot(root) ? '请输入有效的正整数编号' : ''" />
    <v-btn color="primary" :disabled="pending || !validRoot(root)" :loading="state.loading"
           @click="reader.load(pluginId, root)">读取首页</v-btn>
    <v-alert v-if="state.error" type="warning" variant="tonal" role="alert">{{ state.error }}</v-alert>
    <template v-if="state.page">
      <div v-if="state.page.selection">
        一级包位置 {{ state.page.selection }} · {{ state.page.manifest ? '封存清单' : '仅显示直属条目' }}
        <v-btn v-if="state.page.manifest" @click="reader.load(pluginId, root, '', state.page.selection)">返回直属条目</v-btn>
        <v-btn v-else @click="reader.load(pluginId, root, '', state.page.selection, true)">查看清单与分组</v-btn>
        <v-btn @click="reader.load(pluginId, root)">返回根首页</v-btn>
      </div>
      <template v-if="state.page.manifest">
        <p v-if="!state.page.snapshot">当前授权和位置下暂无封存快照。</p>
        <p v-else>最近封存快照 {{ state.page.snapshot }} · 包含子目录，分组仅供核验，不代表当前完整性。</p>
        <template v-if="state.page.changes">
          <v-btn @click="reader.load(pluginId, root, '', state.page.selection, true)">返回清单与分组</v-btn>
          <p v-if="state.page.snapshot && !state.page.baseline">暂无同范围的上一轮完整快照。</p>
          <template v-if="state.page.baseline">
            <p>对照快照 {{ state.page.baseline }} · 未再看到不表示已删除。</p>
            <p v-if="!state.page.rows.length">两轮清单无差异。</p>
            <v-table v-else density="compact">
              <thead><tr><th>本地对象编号</th><th>变化类型</th></tr></thead>
              <tbody><tr v-for="row in state.page.rows" :key="row.id">
                <td>{{ row.id }}</td><td>{{ row.change }}</td>
              </tr></tbody>
            </v-table>
          </template>
        </template>
        <template v-else-if="state.page.snapshot">
          <p v-if="state.page.plan">
            最近模拟计划 {{ state.page.plan.id }} · {{ state.page.plan.state }} ·
            本包拟入库 {{ state.page.plan.proposed }} 项，保留 {{ state.page.plan.retained }} 项。
            计数覆盖整包，历史结果不代表审批或执行。
            生成计划时，{{ state.page.plan.library }}。
            <strong v-if="state.page.plan.scanChanged">所选正式库的扫描记录、索引成员或内容完整性已变化，冻结结果仅供回查。</strong>
            本页未重新核对当前全局重复情况。
          </p>
          <p v-else>当前快照暂无可展示的模拟计划。</p>
          <template v-if="state.page.decisions">
            <v-btn @click="reader.load(pluginId, root, '', state.page.selection, true)">返回清单与分组</v-btn>
            <label>处置筛选
              <select :value="state.page.filter" @change="reader.load(pluginId, root, '', state.page.selection, true, $event.target.value)">
                <option value="all">全部处置</option>
                <option value="proposed">拟入库</option>
                <option value="retain">保留</option>
                <option value="missing">文件证据不足或冲突</option>
              </select>
            </label>
            <p v-if="!state.page.rows.length">没有符合该处置条件的成员。</p>
            <v-table v-else density="compact">
              <thead><tr><th>本地对象编号</th><th>类型</th><th>模拟处置</th><th>处置理由</th><th>冻结文件证据</th></tr></thead>
              <tbody><tr v-for="row in state.page.rows" :key="row.id">
                <td>{{ row.id }}</td><td>{{ row.role }}</td><td>{{ row.action }}</td>
                <td>{{ row.reason }}</td><td>{{ row.evidence }}</td>
              </tr></tbody>
            </v-table>
          </template>
          <template v-else>
            <v-btn v-if="state.page.plan" @click="reader.load(pluginId, root, '', state.page.selection, true, 'all')">查看模拟处置</v-btn>
            <v-btn @click="reader.load(pluginId, root, '', state.page.selection, true, 'changes')">查看清单差异</v-btn>
            <label>归组筛选
              <select :value="state.page.filter" @change="reader.load(pluginId, root, '', state.page.selection, true, $event.target.value)">
                <option value="">全部状态</option>
                <option v-for="[value, label] in statuses" :key="value" :value="value">{{ label }}</option>
              </select>
            </label>
            <p v-if="state.page.filter && !state.page.rows.length">没有符合该归组状态的成员。</p>
            <v-table v-if="state.page.rows.length" density="compact">
              <thead><tr><th>本地对象编号</th><th>类型</th><th>归组结果</th><th>关联对象编号</th></tr></thead>
              <tbody>
                <tr v-for="row in state.page.rows" :key="row.id">
                  <td>{{ row.id }}</td><td>{{ row.role }}</td><td>{{ row.status }}</td><td>{{ row.anchor || '—' }}</td>
                </tr>
              </tbody>
            </v-table>
          </template>
        </template>
      </template>
      <p role="status">本页 {{ state.page.rows.length }} 条{{ state.page.next ? '' : '，已到末页' }}</p>
      <v-table v-if="!state.page.manifest && state.page.rows.length" density="compact">
        <thead><tr><th>类型</th><th>本地位置编号</th><th>最后观察</th></tr></thead>
        <tbody>
          <tr v-for="row in state.page.rows" :key="row.id">
            <td>
              <v-btn v-if="showRoots && !state.page.selection && row.kind === '目录'"
                     size="small" @click="reader.load(pluginId, root, '', row.id)">预览目录</v-btn>
              <template v-else>{{ state.page.selection && row.kind === '散文件' ? '文件' : row.kind }}</template>
            </td><td>{{ row.id }}</td><td>{{ asDate(row.seen, timezone) }}</td>
          </tr>
        </tbody>
      </v-table>
      <v-btn v-if="state.page.next" @click="reader.load(pluginId, root, state.page.next, state.page.selection, state.page.manifest, state.page.filter)">下一页</v-btn>
    </template>
  </section>
</template>
