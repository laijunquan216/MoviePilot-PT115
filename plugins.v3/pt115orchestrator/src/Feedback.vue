<script setup>
import { onMounted, ref, watch } from 'vue'
const props = defineProps({ error: String, notice: String, pending: Boolean, warning: String })
const open = ref(false)
const serial = ref(0)
const font = ref('"Noto Sans SC", "Microsoft YaHei", sans-serif')
onMounted(() => {
  const app = document.querySelector('.v-application')
  if (app) font.value = `${getComputedStyle(app).fontFamily}, ${font.value}`
})
watch(() => [props.error, props.notice, props.pending, props.warning], () => {
  serial.value++
  open.value = Boolean(props.pending || props.error || props.warning || props.notice)
}, { immediate: true })
</script>

<template>
  <v-snackbar v-model="open" :key="serial" location="top center" :z-index="10000"
    :timeout="pending ? -1 : error || warning ? 12000 : 3500"
    :color="pending ? 'info' : error ? 'error' : warning ? 'warning' : 'success'">
    <span :style="{ fontFamily: font }">{{ pending ? '处理中…' : error || warning || notice }}</span>
    <template #actions><v-btn color="white" :style="{ fontFamily: font, color: 'white' }" variant="text" @click="open = false">关闭通知</v-btn></template>
  </v-snackbar>
</template>
