import { init } from '@module-federation/enhanced/runtime'
import { addCollection } from '@iconify/vue'
import mdi from '@iconify-json/mdi/icons.json'
import * as vue from 'vue'
import { VApp, VMain } from 'vuetify/components'
import 'vuetify/styles'
import vuetify from '@/plugins/vuetify'
import { getGlassThemePalette } from '@/utils/themePalette'
import { getFederationRemote, setFederationRemote, unwrapFederationDefault } from '@/utils/federationRuntime'

export async function mount(entry, expose, props, dark) {
  const id = 'PT115Orchestrator'
  let releaseStyles
  if (PT115_HOST_STYLE_GUARD) {
    // Official hosted plugin surfaces acquire this lease through usePluginHostSDK.
    const styles = await import('@/utils/pluginStyleGuard')
    styles.installPluginStyleGuard()
    releaseStyles = styles.acquirePluginStyleLease([id])
  }
  addCollection(mdi)
  init({
    name: 'MoviePilot',
    remotes: [],
    shared: {
      vue: {
        version: vue.version,
        scope: ['default'],
        shareConfig: { singleton: true, requiredVersion: vue.version },
        get: () => Promise.resolve(() => vue),
      },
    },
  })
  setFederationRemote(id, { format: 'esm', from: 'vite', url: async () => entry })
  const component = unwrapFederationDefault(await getFederationRemote(id, expose))
  const palette = vuetify.theme.themes.value.plain
  vuetify.theme.themes.value.plain = { ...palette, ...getGlassThemePalette(dark ? 'dark' : 'light') }
  const app = vue.createApp({
    render: () => vue.h(VApp, null, () => vue.h(VMain, null, () => vue.h(component, props))),
  })
  if (releaseStyles) app.onUnmount(releaseStyles)
  app.use(vuetify)
  app.mount('#app')
}
