<script setup>
import { computed, onMounted, ref, watch } from 'vue'
const props = defineProps({
  error: String,
  notice: String,
  pending: Boolean,
  warning: String,
  type: String,
  text: String,
})
const open = ref(false)
const serial = ref(0)
const font = ref('"Noto Sans SC", "Microsoft YaHei", sans-serif')
const resolvedError = computed(() => props.error || (props.type === 'error' ? props.text : ''))
const resolvedWarning = computed(() => props.warning || (props.type === 'warning' ? props.text : ''))
const resolvedNotice = computed(() => props.notice || (props.text && props.type !== 'error' && props.type !== 'warning' ? props.text : ''))
const resolvedColor = computed(() => {
  if (props.pending) return 'info'
  if (resolvedError.value) return 'error'
  if (resolvedWarning.value) return 'warning'
  if (props.type === 'info') return 'info'
  return 'success'
})
onMounted(() => {
  const app = document.querySelector('.v-application')
  if (app) font.value = `${getComputedStyle(app).fontFamily}, ${font.value}`
})
watch(() => [props.error, props.notice, props.pending, props.warning, props.type, props.text], () => {
  serial.value++
  open.value = Boolean(props.pending || resolvedError.value || resolvedWarning.value || resolvedNotice.value)
}, { immediate: true })
</script>

<template>
  <v-snackbar v-model="open" :key="serial" location="top center" :z-index="10000"
    :timeout="pending ? -1 : resolvedError || resolvedWarning ? 12000 : 3500"
    :color="resolvedColor">
    <span :style="{ fontFamily: font }">{{ pending ? '处理中…' : resolvedError || resolvedWarning || resolvedNotice }}</span>
    <template #actions><v-btn color="white" :style="{ fontFamily: font, color: 'white' }" variant="text" @click="open = false">关闭通知</v-btn></template>
  </v-snackbar>
</template>
