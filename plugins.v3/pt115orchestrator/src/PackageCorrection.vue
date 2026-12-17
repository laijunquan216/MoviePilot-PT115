<script setup>
import { ref } from 'vue'
const props = defineProps(['row', 'busy'])
const emit = defineEmits(['correct'])
const draft = ref(null)
function edit() {
  const {title, year, tmdb_id, season, episode, media_type, category} = props.row
  const standardTitle = props.row.source === 'manual' ? title : props.row.recommendation?.title || title
  draft.value = {title:standardTitle, year, tmdb_id, season, episode, media_type: media_type || 'movie', category}
}
function save() {
  const data = {...draft.value}
  data.year = Number(data.year)
  if (data.media_type === 'tv') {
    data.season = data.season === '' || data.season == null ? null : Number(data.season)
    data.episode = Number(data.episode)
  }
  if (data.media_type === 'movie') {
    delete data.season
    delete data.episode
  }
  emit('correct', props.row, data)
}
</script>
<template>
  <p>{{ row.media_type === 'tv' ? '剧集' : row.media_type === 'movie' ? '电影' : '类型待核' }}
    {{ row.year }} · TMDB {{ row.tmdb_id || '待核' }}
    <span v-if="row.media_type === 'tv'">第 {{ row.season }} 季 第 {{ row.episode }} 集</span>
    {{ row.reasons.join(' · ') }}</p>
  <v-btn v-if="!draft" :disabled="busy" size="small" @click="edit">人工纠错</v-btn>
  <v-btn v-if="row.source === 'manual'" :disabled="busy" size="small" @click="emit('correct', row, null)">撤销纠错并重算</v-btn>
  <form v-if="draft" class="my-3" @submit.prevent="save">
    <v-text-field v-model.trim="draft.title" label="媒体名称" required maxlength="200" />
    <v-text-field v-model.number="draft.year" type="number" label="年份" required min="1000" max="9999" />
    <v-text-field v-model.trim="draft.tmdb_id" label="TMDB ID" required pattern="[1-9][0-9]{0,15}" />
    <v-select v-model="draft.media_type" @update:model-value="draft.category=null" label="媒体类型"
      :items="[{title:'电影', value:'movie'}, {title:'电视剧', value:'tv'}]" />
    <v-select v-model="draft.category" clearable label="管理员分类覆盖（随身份纠错保存）"
      :items="[{title:'动漫', value:'animation'}, {title:'纪录片', value:'documentary'},
          ...(draft.media_type === 'movie' ? [{title:'华语电影',value:'cn_movie'}, {title:'外语电影',value:'foreign_movie'}]
          : [{title:'国产剧',value:'cn_tv'}, {title:'欧美剧',value:'west_tv'}, {title:'日韩剧',value:'asia_tv'},
             {title:'国漫',value:'cn_animation'}, {title:'日番',value:'jp_animation'}, {title:'欧美动漫',value:'west_animation'}])]" />
    <template v-if="draft.media_type === 'tv'">
      <v-text-field v-model.number="draft.season" type="number" required min="0" max="999" label="季（特别篇填 0）" />
      <v-text-field v-model.number="draft.episode" type="number" required min="1" max="9999" label="集" />
    </template>
    <p>按当前已应用的偏好和分类重算整包。计划版本变化后须重新审核。</p>
    <v-btn type="submit" :disabled="busy">保存纠错并重新计算</v-btn>
    <v-btn :disabled="busy" @click="draft=null">取消</v-btn>
  </form>
</template>
