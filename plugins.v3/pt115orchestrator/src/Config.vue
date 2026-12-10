<script setup>
import { reactive, watch } from 'vue'

const props = defineProps({ initialConfig: { type: Object, default: () => ({}) } })
const emit = defineEmits(['save', 'close', 'switch'])
const defaults = {
  cloud_enabled: false, cloud_roots_json: '', cloud_strm_origin: '',
  enabled: false, downloaders: '', history_days: 7, poll_seconds: 60, path_maps: '', upload_logs: '',
}
const form = reactive({ ...defaults })
watch(() => props.initialConfig, config => {
  for (const [key, value] of Object.entries(defaults)) form[key] = config[key] ?? value
}, { immediate: true })
</script>

<template>
  <form class="pt115-config" @submit.prevent="emit('save', { ...form })">
    <label class="check"><input v-model="form.enabled" type="checkbox"> 启用只读观察</label>
    <label>下载器实例名（每行一个）<textarea v-model="form.downloaders" rows="2" maxlength="8192" /></label>
    <label>历史回补天数<input v-model.number="form.history_days" type="number" min="1" max="90" required></label>
    <label>轮询间隔（秒）<input v-model.number="form.poll_seconds" type="number" min="15" max="3600" required></label>
    <label>路径映射（每行 /来源 =&gt; /目标）<textarea v-model="form.path_maps" rows="2" maxlength="8192" /></label>
    <label>115 助手日志绝对路径（每行一个）<textarea v-model="form.upload_logs" rows="2" maxlength="8192" /></label>
    <label class="check"><input v-model="form.cloud_enabled" type="checkbox"> 启用云端索引扫描</label>
    <label>云端索引根（JSON 数组）<textarea v-model="form.cloud_roots_json" rows="4" maxlength="16384" /></label>
    <label>STRM 跳转源站<input v-model.trim="form.cloud_strm_origin" type="url" maxlength="1024"></label>
    <div class="actions">
      <button type="button" @click="emit('switch')">查看数据</button>
      <button type="button" @click="emit('close')">取消</button>
      <button type="submit">保存</button>
    </div>
  </form>
</template>

<style scoped>
.pt115-config { display: grid; gap: .85rem; padding: 1.25rem; }
label { display: grid; gap: .3rem; }
.check { display: flex; align-items: center; gap: .5rem; }
input:not([type="checkbox"]), textarea, button { border: 1px solid currentColor; border-radius: .35rem; padding: .4rem .6rem; }
textarea { resize: vertical; }
.actions { display: flex; gap: .5rem; justify-content: flex-end; flex-wrap: wrap; }
</style>
