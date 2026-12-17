<script setup>
import { computed } from 'vue'
import { candidateRows, selectionBody } from './packageMatching.js'
const props = defineProps(['row', 'busy', 'selectable'])
const emit = defineEmits(['choose'])
const entries = computed(() => candidateRows(props.row))
const states = {absent:'无关联附件', unread:'未读取', invalid:'无效', ambiguous:'关联不明确',
  conflict:'冲突', unverified:'证据不足', consistent:'一致'}
const names = {typed_id:'带类型编号', movie_nfo:'电影 NFO', tv_nfo:'剧级 NFO', chinese:'中文名',
  original:'原名或别名', year:'年份', type:'类型', episode:'季集', parent_filename:'目录与文件名一致',
  mp_history:'MP 历史', mp_path:'MP 路径', mp_media:'宿主媒体', manual:'人工确认',
  search_mismatch:'无相符候选', search_ambiguous:'候选并列', type_conflict:'类型冲突', id_conflict:'编号冲突',
  title_conflict:'片名冲突', year_conflict:'年份冲突', number_conflict:'季集冲突', group_conflict:'分组冲突',
  path_id_conflict:'路径编号冲突', nfo_conflict:'NFO 冲突', no_candidate:'没有候选', type_unknown:'类型未知',
  identity_anchor_missing:'缺少年份或独立身份依据', public_unconfirmed:'公开身份未核实', work_unconfirmed:'作品待核', episode_unconfirmed:'单集待核',
  version_year_review:'版本年份不能确认首映年', manual_sync_conflict:'人工身份与公开结果冲突',
  manual_sync_pending:'人工身份待核验', manual_sync_unapproved:'纠错片名未列入白名单',
  group_year_inferred:'年份由分组推断', protected_group:'受保护分组', missing_metadata:'元数据不足',
  number_missing:'缺少季集', number_review:'编号待核', special_numbering:'特殊编号', episode_range:'多集区间',
  season_range:'多季区间', recognition_failed:'识别失败', upload_unverified:'上传线索待核'}
const clues = {cn_name:'中文名', en_name:'英文名', original_title:'原名', years:'年份', version_years:'版本年份', seasons:'季', episodes:'集',
  tmdb_ids:'TMDB', imdb_ids:'IMDb', editions:'版本', release_group:'发布组'}
const describe = codes => codes?.map(code => names[code] || code).join('、') || '—'
const automatic = computed(() => props.row.automatic || props.row)
</script>
<template>
  <section class="my-3" style="overflow-wrap:anywhere">
    <strong>当前依据 · {{ names[row.source] || row.source }}</strong>
    <p v-if="row.selected_candidate">已人工选择 {{ row.selected_candidate.title }} · {{ describe(row.selected_candidate.basis) }}</p>
    <p>路径线索
      <template v-for="(label,key) in clues" :key="key">
        <span v-if="row.path_clues?.[key]?.length"> · {{ label }} {{ [].concat(row.path_clues[key]).join('、') }}</span>
      </template>
    </p>
    <p>自动身份 · {{ automatic.identity_confirmed ? '已核验' : '待确认' }} · {{ describe(automatic.identity_reasons) }}</p>
    <p v-if="row.identity_status === 'manual'">当前使用人工身份 · 自动结果保留供核对</p>
    <p v-if="row.manual_sync === 'verified'">人工身份已通过公开核验</p>
    <p>整理待核项 {{ describe(row.reasons) }} · 冲突 {{ describe(automatic.conflicts) }}</p>
    <p v-for="(record,index) in automatic.history" :key="index">MP 历史 · {{ record.title || '片名未知' }} · {{ record.year || '年份未知' }}</p>
    <p v-if="row.id_hint">路径编号线索 {{ row.id_hint }} · 仅供核对</p>
    <p v-if="row.upload_candidate">上传编号线索 {{ row.upload_candidate }}（待核）</p>
    <p>NFO {{ states[row.nfo_status] || '未知' }} · 仅展示已有核验记录</p>
    <p v-for="doc in row.nfo_evidence" :key="doc.object_id">{{ doc.scope }}
      <span v-for="(values,key) in doc.fields" :key="key"> · {{ key }} {{ values.join('、') }}</span>
    </p>
    <details v-if="row.previous_candidates?.length">
      <summary>上次查询候选已失效，仅供查看</summary>
      <p v-for="(item,index) in row.previous_candidates" :key="index">{{ item.title }} · {{ item.year }} · TMDB {{ item.tmdb_id }}</p>
    </details>
    <p v-if="!row.recommendation">暂无唯一推荐匹配</p>
    <p v-if="row.candidates.length && !selectable">请在「媒体识别与质量分析」重新核验后选择候选。</p>
    <div v-for="entry in entries" :key="entry.index" class="my-2">
      <strong>{{ entry.recommended ? '推荐匹配' : '其他候选' }} · {{ entry.item.title }}</strong>
      {{ entry.item.original_title }} · {{ entry.item.year }} · {{ entry.item.media_type === 'tv' ? '剧集' : '电影' }}
      · TMDB {{ entry.item.tmdb_id }}
      <span v-if="entry.item.media_type === 'tv'"> · {{ entry.item.episode_match === true ? '季集匹配' : entry.item.episode_match === false ? '季集不匹配' : '季集未核实' }}</span>
      <p>依据 {{ describe(entry.item.basis) }} · 冲突 {{ describe(entry.item.conflicts) }}</p>
      <template v-if="entry.index >= 0">
        {{ entry.item.verified ? '详情已核验' : '详情待核验' }}
        <v-btn v-if="selectable" size="small" :disabled="busy || !selectionBody(row, entry.index)"
          @click="emit('choose', row, selectionBody(row, entry.index))">人工选定并重算</v-btn>
      </template>
    </div>
  </section>
</template>
