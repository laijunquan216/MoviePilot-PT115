<script setup>
import { computed } from 'vue'
import { byteLabel } from './presentation.js'
const props = defineProps({ value: { default: null }, missing: { type: String, default: '未获得可用证据' } })
const text = computed(() => byteLabel(props.value))
</script>

<template>
  <span class="byte-value" :title="text.exact || missing" :aria-label="text.exact || missing">{{ text.label }}</span>
</template>

<style scoped>
.byte-value { white-space: nowrap; font-variant-numeric: tabular-nums; }
</style>
