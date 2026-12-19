<script setup>
import PackageScan from './PackageScan.vue'
import PackagePreview from './PackagePreview.vue'
import ReadonlyPlanPanel from './ReadonlyPlanPanel.vue'
import DryRunCheckpointPanel from './DryRunCheckpointPanel.vue'
import './workspace.css'

defineProps({ api: { required: true }, pluginId: { type: String, required: true } })
</script>

<template>
  <section class="pt115-workspace">
    <header class="workspace-header">
      <div>
        <h1>PT115 资源包</h1>
        <p>手动核验范围、扫描单个目录或查看本地索引。不会移动或删除文件。</p>
      </div>
    </header>
    <PackageScan :key="pluginId" :api="api" :plugin-id="pluginId" />
    <ReadonlyPlanPanel :key="pluginId" :api="api" :plugin-id="pluginId" />
    <DryRunCheckpointPanel :key="pluginId" :api="api" :plugin-id="pluginId" />
    <v-card variant="outlined" class="pa-4">
      <PackagePreview show-roots :key="pluginId" :api="api" :plugin-id="pluginId" />
    </v-card>
  </section>
</template>
