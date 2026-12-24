<script setup>
import Page from './Page.vue'

defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
</script>

<template>
  <!-- 左侧「PT115 资源包」独立页面直接复用完整 5 页签工作台（含内部固定滚动区 .pt115-body，解决清单滚动截断） -->
  <Page :api="api" :plugin-id="pluginId" />
</template>
