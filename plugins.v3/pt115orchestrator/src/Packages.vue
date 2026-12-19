<script setup>
import { ref } from 'vue'
import CoreLibraryTab from './CoreLibraryTab.vue'
import CoreScreeningTab from './CoreScreeningTab.vue'
import CoreExecutionsTab from './CoreExecutionsTab.vue'
import CoreConfigTab from './CoreConfigTab.vue'
import { CORE_TABS } from './coreLoop.js'
import './workspace.css'

defineProps({ api: { required: true }, pluginId: { type: String, required: true } })

const activeTab = ref('library')
const executionsRef = ref(null)

function onExecuted() {
  activeTab.value = 'executions'
  executionsRef.value?.loadRuns?.()
}
</script>

<template>
  <section class="pt115-workspace">
    <header class="workspace-header">
      <div>
        <h1>PT115 核心闭环工作台</h1>
        <p>统一管理 115 资源库账本、大包三态筛选（新增入库 / 洗版替换 / 留在原大包）、执行回滚与通用配置。</p>
      </div>
    </header>

    <v-tabs v-model="activeTab" density="compact" class="mb-3">
      <v-tab v-for="tab in CORE_TABS" :key="tab.id" :value="tab.id">{{ tab.label }}</v-tab>
    </v-tabs>

    <CoreLibraryTab v-if="activeTab === 'library'" :key="`lib-${pluginId}`" :api="api" :plugin-id="pluginId" />
    <CoreScreeningTab v-else-if="activeTab === 'screening'" :key="`scr-${pluginId}`" :api="api" :plugin-id="pluginId" @executed="onExecuted" />
    <CoreExecutionsTab v-else-if="activeTab === 'executions'" ref="executionsRef" :key="`exe-${pluginId}`" :api="api" :plugin-id="pluginId" />
    <CoreConfigTab v-else :key="`cfg-${pluginId}`" :api="api" :plugin-id="pluginId" />
  </section>
</template>
