<script setup>
import { ref } from 'vue'
import PtSitesTab from './PtSitesTab.vue'

const props = defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
const subTab = ref('sites')
</script>

<template>
  <div class="pt-automation-wrapper">
    <v-tabs v-model="subTab" color="primary" density="comfortable" class="mb-3" aria-label="PT 自动化子功能">
      <v-tab value="sites" prepend-icon="mdi-chart-bar">站点与流量</v-tab>
      <v-tab value="tasks" prepend-icon="mdi-playlist-check">任务与校验</v-tab>
      <v-tab value="cleanup" prepend-icon="mdi-broom">安全清理</v-tab>
      <v-tab value="schedule" prepend-icon="mdi-calendar-clock">片单调度</v-tab>
    </v-tabs>

    <PtSitesTab v-if="subTab === 'sites'" :api="props.api" :plugin-id="pluginId" />
    <v-card v-else-if="subTab === 'tasks'" variant="outlined" rounded="lg" class="pa-6 text-center">
      <v-icon icon="mdi-shield-check-outline" size="42" color="primary" class="mb-2" />
      <div class="text-h6 font-weight-bold">任务与校验（Phase P2 即将上线）</div>
      <div class="pt115-meta-text text-medium-emphasis mt-1">
        将展示统一流水线状态机、本地分块 SHA1 与 115 云端校验、STRM 核验、限速 ffprobe 抽检及 115 资源库账本自动回写。
      </div>
    </v-card>
    <v-card v-else-if="subTab === 'cleanup'" variant="outlined" rounded="lg" class="pa-6 text-center">
      <v-icon icon="mdi-broom" size="42" color="warning" class="mb-2" />
      <div class="text-h6 font-weight-bold">安全清理（Phase P3 即将上线）</div>
      <div class="pt115-meta-text text-medium-emphasis mt-1">
        默认 Dry-Run 演练，内置 13 项安全硬门禁与硬链引用计数保护，分阶段清理非做种临时副本与达标保种任务。
      </div>
    </v-card>
    <v-card v-else variant="outlined" rounded="lg" class="pa-6 text-center">
      <v-icon icon="mdi-calendar-clock" size="42" color="info" class="mb-2" />
      <div class="text-h6 font-weight-bold">片单调度（Phase P4 即将上线）</div>
      <div class="pt115-meta-text text-medium-emphasis mt-1">
        复用 MoviePilot 豆瓣 Top / 高分片单与订阅能力，结合磁盘保护、并发上限与 PT 预算背压自动分批提交。
      </div>
    </v-card>
  </div>
</template>
