import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import federation from '@originjs/vite-plugin-federation'

export default defineConfig({
  plugins: [
    vue(),
    federation({
      name: 'PT115Orchestrator',
      filename: 'remoteEntry.js',
      exposes: {
        './Page': './src/Page.vue',
        './Config': './src/Config.vue',
        './AppPageCloudIndex': './src/CloudIndex.vue',
        './AppPagePackages': './src/Packages.vue',
      },
      shared: { vue: { requiredVersion: false, generate: false, singleton: true } },
    }),
  ],
  build: { target: 'esnext', rollupOptions: { input: {} } },
})
