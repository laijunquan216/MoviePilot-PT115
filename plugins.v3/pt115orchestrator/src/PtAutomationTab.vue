<script setup>
import { ref } from 'vue'
import PtSitesTab from './PtSitesTab.vue'
import PtTasksTab from './PtTasksTab.vue'
import PtCleanupTab from './PtCleanupTab.vue'
import PtScheduleTab from './PtScheduleTab.vue'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const subTab = ref('sites')
</script>

<template>
  <div class="pt-automation-wrapper">
    <v-tabs v-model="subTab" color="primary" density="compact" class="pt115-sub-tabs mb-2" aria-label="PT 自动化子功能">
      <v-tab value="sites" prepend-icon="mdi-chart-bar">站点与流量</v-tab>
      <v-tab value="tasks" prepend-icon="mdi-progress-check">任务进度</v-tab>
      <v-tab value="cleanup" prepend-icon="mdi-broom">空间清理</v-tab>
      <v-tab value="schedule" prepend-icon="mdi-movie-search-outline">自动追片</v-tab>
    </v-tabs>

    <PtSitesTab v-if="subTab === 'sites'" :api="props.api" :plugin-id="pluginId" />
    <PtTasksTab v-else-if="subTab === 'tasks'" :api="props.api" :plugin-id="pluginId" />
    <PtCleanupTab v-else-if="subTab === 'cleanup'" :api="props.api" :plugin-id="pluginId" />
    <PtScheduleTab v-else :api="props.api" :plugin-id="pluginId" />
  </div>
</template>
