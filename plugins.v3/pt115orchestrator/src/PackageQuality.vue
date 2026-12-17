<script setup>
import PackageMatching from './PackageMatching.vue'
import { syncBody, mergeSync } from './packageMatching.js'
import PackageCorrection from './PackageCorrection.vue'
import { ref } from 'vue'

const props = defineProps(['api', 'url', 'root', 'task', 'files', 'busy'])
const emit = defineEmits(['run'])
const report = ref(null)
const labels = {height:'高度 (px)', source:'来源', dynamic_range:'动态范围', codec:'视频编码',
  video_bps:'视频码率 (bps)', audio_codec:'音频编码', audio:'音轨语言及标记', channels:'声道', bit_depth:'视频位深 (bit)', audio_tracks:'音轨数',
  subtitles:'字幕', edition:'版本', size_bytes:'文件大小 (字节)', external_subtitles:'外挂字幕'}
const sources = {filename:'文件名推断', directory:'父目录推断', mp_path:'MP 路径推断', nfo:'NFO 元数据', ffprobe:'FFprobe 实测', index:'索引'}
const scopes = {internal:'包内', package:'其他包', library:'正式库', plan:'模拟计划', download:'下载中', upload:'上传中'}
const kinds = {exact:'文件完全重复', index_hit:'索引命中待核验', work:'同一作品', episode:'同季同集',
  content_claim:'相同内容已占用', work_hint:'作品线索待核验'}
const preferences = ref({height:'', source:'', dynamic_range:'', codec:'', audio:'', subtitles:''})
const options = ref({min_height:0, max_bytes:0, mp_group:'', protect:true, multiple:false, upgrade:false})
const relations = {first_higher:'本项更优', second_higher:'对方更优', tie:'同分', overlap:'分数区间重叠', unscored:'未设置偏好'}
const applied = ref(null)
const categories = {movie:'电影（华语电影、外语电影）', animated_movie:'电影/动画电影',
  animation:'动漫（国漫、日番、欧美动漫）', tv:'电视剧（国产剧、欧美剧、日韩剧）', documentary:'纪录片'}
const routes = ref({})
const activeRoutes = ref(null)
function screen(simulate = false) {
  const values = Object.entries(preferences.value).filter(([, v]) => v.trim())
    .map(([k,v]) => [k, v.split('>').map(x => x.trim())])
  load(1, true, {...options.value, min_height:Number(options.value.min_height), max_bytes:Number(options.value.max_bytes), preferences:Object.fromEntries(values)},
    simulate ? Object.fromEntries(Object.entries(routes.value).filter(([,v]) => v)) : null, {})
}
const selected = ref([]), filters = ref({}), activeFilters = ref({})
const syncIds = ref([]), confirmed = ref(false)
const counters = {search:'搜索', detail:'详情', confirmed:'核实', reused:'作品复用', season_hits:'季缓存命中', series_hits:'跨请求作品复用',
  file_hits:'文件缓存命中', invalidated:'缓存失效', episode_checks:'逐集检查', episode_misses:'单集未命中',
  skipped:'跳过', empty:'空返回（可能连接失败）', ambiguous:'歧义', failed:'请求失败'}
function syncSeason(row) {
  const ids = row.season_ids
  if (!confirmed.value || !ids?.includes(row.object_id)) return
  analyze({action:'public_sync', object_ids:ids})
}
function synchronize() {
  const request = syncBody(report.value.items, syncIds.value)
  if (confirmed.value && request) analyze(request)
}
function analyze(request) {
  load(report.value.page, false, null, null, {}, null, null, request)
}
const message = ref('')
const metrics = {videos:'有效视频', recognized:'识别成功（含纠错）', automatic:'自动核验', manual:'人工确认', failed:'识别失败或待确认', exact:'完全重复命中',
  versions:'不同版本', recommended:'建议入库', upgrades:'建议升级', protected:'保留特殊版本',
  pending:'待人工确认', checked:'已核对', revise:'需修订'}
const fields = {identity:'识别结果', quality:'质量', suggestion:'建议分类', review:'审核状态'}
function review(decision) {
  const {revision, serial} = report.value.simulation
  load(report.value.page, true, applied.value, activeRoutes.value, activeFilters.value.review ? {} : activeFilters.value,
    {revision, serial, ids:[...selected.value], decision})
}
function correct(row, correction) {
  choose(row, {object_id:row.object_id, correction})
}
function choose(row, body) {
  if (!body) return
  load(row.original_page || report.value.page, true, applied.value || {}, activeRoutes.value || {}, {}, null, body)
}
function load(page, global = report.value?.packages != null, policy = applied.value,
              paths = policy ? activeRoutes.value : null, query = paths ? activeFilters.value : {}, batch, fix, request = null) {
  const criteria = Object.fromEntries(Object.entries(query).filter(([,v]) => v))
  emit('run', async (_, check) => {
    const post = body => props.api.post(props.url, body, {
      params: {root_id: props.root, task: props.task, page}, feedback: 'silent', timeout: 180000})
    message.value = ''
    confirmed.value = false
    const prior = report.value?.simulation?.revision
    if (fix) {
      await post(fix)
      check()
      report.value = null
      message.value = '人工决定已保存，请重新生成模拟计划'
    }
    let data
    if (request?.action === 'public_sync') {
      let items = report.value.items
      const totals = {}
      for (let i=0; i<request.object_ids.length; i+=50) {
        const ids = request.object_ids.slice(i, i+50)
        data = await post({action:'public_sync', object_ids:ids})
        check()
        items = mergeSync(items, ids, data.items)
        for (const [key, count] of Object.entries(data.public_lookup)) totals[key] = (totals[key] || 0) + count
        report.value = {...data, items, public_lookup:totals}
        if (data.public_lookup.failed) {
          message.value = '查询失败，已停止后续批次，请复核已保存结果'
          return
        }
      }
      data = report.value
    } else {
      data = await post(paths ? {action:'simulate', policy, routes:paths, filters:criteria, ...(batch ? {batch} : {})}
        : policy ? {action:'screen', policy} : global ? {action:'duplicates'} : request || {})
      check()
    }
    syncIds.value = []
    message.value = fix?.selection != null ? '已人工选定，计划已重新计算' : fix ? '纠错已保存，计划已重新计算' : batch ? '已保存 ' + batch.ids.length + ' 条审核意见'
      : data.simulation ? '模拟计算完成' : '分析完成'
    if (prior && data.simulation && prior !== data.simulation.revision) message.value += ' · 计划版本变化，请重新核对'
    selected.value = []
    filters.value = {...criteria}
    activeFilters.value = criteria
    activeRoutes.value = paths
    applied.value = policy
    report.value = data
  })
}
</script>

<template>
  <v-btn :disabled="busy" variant="tonal" @click="load(1, false, null)">媒体识别与质量分析</v-btn>
  <v-btn class="ms-2" :disabled="busy" variant="tonal" @click="load(1, true, null)">全局查重</v-btn>
  <details class="my-2">
    <summary style="cursor:pointer">质量筛选偏好</summary>
    <p>0 表示不限。按证据中的写法用 &gt; 从优到次排列，如 2160 &gt; 1080 或 REMUX &gt; WEB-DL。留空不计分。</p>
    <v-text-field v-model.number="options.min_height" type="number" label="最低高度 (px)" />
    <v-text-field v-model.number="options.max_bytes" type="number" label="单文件上限 (字节)" />
    <v-text-field v-model="options.mp_group" label="MP 通用纯分辨率规则组名称（与高度偏好二选一）" />
    <v-text-field v-for="(_, key) in preferences" :key="key" v-model="preferences[key]" :label="labels[key] + '偏好'" />
    <v-checkbox v-model="options.multiple" label="允许保留多版本" hide-details />
    <v-checkbox v-model="options.protect" label="保护特殊版本（关闭转人工）" hide-details />
    <v-checkbox v-model="options.upgrade" label="允许建议升级" hide-details />
    <v-btn :disabled="busy" variant="tonal" @click="screen()">自动筛选</v-btn>
  </details>
  <details class="my-2">
    <summary style="cursor:pointer">模拟分类设置</summary>
    <p>默认从路径匹配分类，不能确定时待核。填写后覆盖整包对应类型，使用影视资源下的相对目录，如 电影/华语电影。</p>
    <v-text-field v-for="(label,key) in categories" :key="key" v-model="routes[key]" :label="label" />
  </details>
  <v-btn :disabled="busy" variant="tonal" @click="screen(true)">生成模拟整理计划</v-btn>
  <div v-if="report" class="my-3">
    <section v-if="report.packages == null" class="my-2">
      <v-btn :disabled="busy" @click="analyze({refresh:true})">本页离线重算</v-btn>
      <p>离线重算保留人工结论。解析依据未变时保留查询候选，重新核对历史和附件。</p>
      <details>
        <summary style="cursor:pointer">手动联网核验与批量同步</summary>
        <p>须在配置中启用手动查询并填写公开片名白名单。仅查询公开片名、年份、类型及公开编号。
          每次最多搜索 10 次、详情 10 次。勾选下方视频可强制刷新本页选中项（最多 50 项）。人工纠错项按纠错片名核验，须在白名单内。冲突时保留人工记录并转审核。</p>
        <v-btn :disabled="busy" @click="syncIds=report.items.map(r => r.object_id); confirmed=false">选择本页视频</v-btn>
        <v-btn :disabled="busy" @click="syncIds=[]; confirmed=false">清空同步选择</v-btn>
        <v-checkbox v-model="confirmed" :disabled="busy" label="确认本次通过宿主联网查询白名单媒体" hide-details />
        <v-btn :disabled="busy || !confirmed || !report.items.length" @click="analyze({action:'public_lookup'})">本页联网核验</v-btn>
        <v-btn :disabled="busy || !confirmed || !syncBody(report.items,syncIds)" @click="synchronize">强制同步选中 {{ syncIds.length }} 项</v-btn>
      </details>
      <div v-if="report.public_lookup" role="status">
        本次查询及缓存统计
        <v-chip v-for="(label,key) in counters" :key="key" class="ma-1">{{ label }} {{ report.public_lookup[key] }}</v-chip>
      </div>
    </section>
    <v-alert v-if="report.packages" :type="report.library_covered ? 'info' : 'warning'" variant="tonal">
      比较了 {{ report.packages }} 个已封存包。{{ report.library_covered ? '已核验授权库快照' : '正式库覆盖不完整' }}，未命中不能证明全库唯一。
      在途仅为作品线索。文件完全重复依据 SHA1 和大小，不含附件，不执行删除。
    </v-alert>
    <p v-if="report.simulation">整包模拟计入 {{ report.simulation.count }} 个主视频，共 {{ report.simulation.bytes }} 字节（含待核建议）。翻页重新计算，仅模拟，不移动或覆盖。计划 {{ report.simulation.revision.slice(0, 10) }}</p>
    <section v-if="report.simulation" class="my-3">
      <h3>整包统计</h3>
      <div class="d-flex flex-wrap ga-2 my-2">
        <v-chip>扫描文件 {{ files }}</v-chip>
        <v-chip v-for="(label,key) in metrics" :key="key">{{ label }} {{ report.simulation.stats[key] }}</v-chip>
      </div>
      <p>预计节省 {{ report.simulation.saved_bytes }} 字节。仅估算避免重复入库的主视频，包内同组留一份，外包或库有副本时全计。实际释放为 0。</p>
      <p>审核只记录意见，不改变建议、冲突或容量。待人工确认包括未核对的待核建议及需修订项。</p>
      <div class="d-flex flex-wrap ga-2 my-2">
        <v-select v-for="(label,key) in fields" :key="key" v-model="filters[key]" :label="label"
          :items="report.simulation.facets[key]" style="min-width:160px" clearable hide-details />
      </div>
      <v-btn :disabled="busy" @click="load(1,true,applied,activeRoutes,filters)">应用筛选</v-btn>
      <v-btn :disabled="busy" @click="load(1,true,applied,activeRoutes,{})">清除筛选</v-btn>
      <div class="d-flex flex-wrap align-center ga-2 my-2">
        <v-btn :disabled="busy || !report.items.length" @click="selected=report.items.map(r => r.object_id)">本页全选</v-btn>
        <v-btn :disabled="busy" @click="selected=[]">取消选择</v-btn>
        已选 {{ selected.length }} 项
        <v-btn v-for="decision in ['已核对','需修订','未审核']" :key="decision"
          variant="tonal" :disabled="busy || !selected.length" @click="review(decision)">标为{{ decision }}</v-btn>
      </div>
    </section>
    <p role="status">{{ busy ? '处理中…' : message }}</p>
    <p v-if="report.policy">已应用 {{ report.policy }}。各项等权，首选 1 分，按名次等距递减，未列出 0 分，未知待核。仅模拟，全部保留原位。</p>
    <p>当前结果共 {{ report.total }} 个主视频 · 第 {{ report.page }} 页。空白证据显示为 —，推断仅供参考。未读取云端媒体。</p>
    <v-btn size="small" :disabled="busy || report.page <= 1" @click="load(report.page-1)">上一页视频</v-btn>
    <v-btn size="small" :disabled="busy || report.page*report.page_size >= report.total" @click="load(report.page+1)">下一页视频</v-btn>
    <div v-for="row in report.items" :key="row.object_id + '-' + (report.simulation?.revision || row.status)" class="my-2">
      <v-checkbox v-if="report.packages == null" v-model="syncIds" :disabled="busy" :value="row.object_id"
        @update:model-value="confirmed=false" :label="'加入同步 · ' + (row.title || row.relative_path)" hide-details />
      <v-checkbox v-if="row.target" v-model="selected" :disabled="busy" :value="row.object_id"
        :label="'#' + row.object_id + ' · ' + row.decision" hide-details />
      <details>
      <summary style="cursor:pointer;overflow-wrap:anywhere">{{ row.relative_path }} · {{ row.title || '未知' }}
        · {{ row.identity_confirmed ? '已识别' : '待确认' }}
        <span v-if="row.status === 'review'"> · 整理待审核</span>
        <strong v-if="row.duplicates"> · {{ row.duplicates.kinds.map(k => kinds[k]).join('、') || '暂无命中' }}
          {{ row.duplicates.review ? ' · 需复核' : '' }}</strong>
        <strong v-if="row.suggestion"> · {{ row.suggestion.label }} {{ row.suggestion.manual_review ? '（待人工审核）' : '' }}</strong>
        <strong v-if="row.quality.conflicts.length"> · 质量冲突</strong>
      </summary>
      <p>MP {{ row.mp_status || '未查询' }} · {{ row.mp_title }} {{ row.mp_year }} {{ row.mp_type }} {{ row.mp_tmdb_id }}
        → 标准作品 {{ row.source === 'manual' ? row.title : row.identity_confirmed ? row.recommendation?.title : '待核' }} {{ row.year }} · {{ row.source === 'manual' ? '管理员覆盖' : '自动结果' }}</p>
      <v-btn v-if="row.season_ids?.length" :disabled="busy || !confirmed"
        @click="syncSeason(row)">整季同步 · 本快照已确认同季 {{ row.season_ids.length }} 项</v-btn>
      <p v-if="row.season_ids?.length">须先确认联网。仅同步已识别的同一 TMDB 剧集和季，每批最多 50 项，失败即停止，已完成批次保留。</p>
      <PackageMatching :row="row" :busy="busy" :selectable="report.packages == null" @choose="choose" />
      <PackageCorrection :row="row" :busy="busy" @correct="correct" />
      <div v-if="row.target" style="overflow-wrap:anywhere">
        <p>{{ row.year || '年份待核' }} · TMDB {{ row.tmdb_id || '待核' }} · {{ row.target.included ? '预计入库' : '暂不入库' }} {{ row.target.bytes }} 字节</p>
        <p>分类 {{ row.category_source }} · {{ row.classification?.basis.join(' · ') }}</p>
        <p>{{ row.target.cross_library }} · {{ row.version_review ? '版本待审' : '无版本待审' }} · 禁止实际执行</p>
        <p v-if="!row.target.included">未计入 {{ row.suggestion.label }} · {{ row.naming_error }}</p>
        <p>原路径 {{ row.source_path }} · {{ row.naming }}</p>
        <p>预计目录 {{ row.target.directory || '待核' }} · 文件名 {{ row.target.filename || '待核' }}</p>
        <p>{{ row.target.conflicts.join(' · ') }}</p>
      </div>
      <p v-if="row.suggestion"><strong v-if="row.suggestion.protected">受保护 · </strong>{{ row.suggestion.reasons.join(' · ') }} · 本项得分 {{ row.suggestion.points }}</p>
      <div v-if="row.duplicates">
        <p v-if="row.duplicates.issues.length">待核对项 {{ row.duplicates.issues.join('、') }}</p>
        <p v-if="row.duplicates.keeper">完全重复，建议保留
          {{ row.duplicates.keeper.current ? '本项' : scopes[row.duplicates.keeper.scope] }}
          快照 #{{ row.duplicates.keeper.task }} 文件 #{{ row.duplicates.keeper.object_id }}。附件另核，全部原位保留。</p>
        <p v-for="peer in row.duplicates.pending" :key="peer.task + '-' + peer.object_id">
          路径片名、年份相同，身份待核（不计入命中，最多展示 30 条）
          {{ scopes[peer.scope] }} 快照 #{{ peer.task }} 文件 #{{ peer.object_id }} · 本项 / 对方
          <span v-for="(pair, field) in peer.differences" :key="field">
            · {{ labels[field] || field }} {{ pair[0]?.join('、') || '未知' }} / {{ pair[1]?.join('、') || '未知' }}
          </span>
        </p>
        <p>命中 {{ row.duplicates.count }} 条证据，最多展示 30 条。差异按本文件与对方列出，未知项仅供参考。</p>
        <ul class="ms-5">
          <li v-for="(hit, i) in row.duplicates.hits" :key="i">
            {{ scopes[hit.scope] }} {{ kinds[hit.kind] }}
            <span v-if="hit.relation">{{ relations[hit.relation] }} · 对方得分 {{ hit.points }}</span>
            <span v-if="hit.scope === 'library' && hit.traits">正式库版本 {{ hit.traits }}</span>
            <span v-if="hit.task">快照 #{{ hit.task }}</span>
            <span v-if="hit.object_id">文件 #{{ hit.object_id }}</span>
            <span v-if="hit.plan">计划 #{{ hit.plan }}</span>
            <span v-for="(pair, field) in hit.differences" :key="field">
              · {{ labels[field] || field }} {{ pair[0]?.join('、') || '未知' }} / {{ pair[1]?.join('、') || '未知' }}
            </span>
          </li>
        </ul>
      </div>
      <v-table density="compact">
        <thead><tr><th>质量项</th><th v-for="name in sources" :key="name">{{ name }}</th></tr></thead>
        <tbody>
          <tr v-for="(label, field) in labels" v-show="field !== 'external_subtitles'" :key="field">
            <td>{{ label }} {{ row.quality.conflicts.includes(field) ? '冲突' : row.quality.unknown.includes(field) ? '未知' : '' }}</td>
            <td v-for="(_, key) in sources" :key="key">{{ row.quality.sources[key]?.[field]?.join('、') ?? '—' }}</td>
          </tr>
        </tbody>
      </v-table>
      <p v-for="sub in row.quality.external_subtitles" :key="sub.object_id">外挂字幕 {{ sub.name }} · {{ sub.labels.join('、') || '语言待确认' }}</p>
      </details>
    </div>
  </div>
</template>
