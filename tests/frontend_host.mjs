import { init } from '@module-federation/enhanced/runtime'
import { getFederationRemote, setFederationRemote, unwrapFederationDefault } from 'pt115-host-federation'

export async function load(entry, expose, vue) {
  const pluginId = 'PT115Orchestrator'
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
  setFederationRemote(pluginId, { format: 'esm', from: 'vite', url: async () => entry })
  return unwrapFederationDefault(await getFederationRemote(pluginId, expose))
}
