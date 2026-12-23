import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

/**
 * 宿主多主题自适应 Composable（仿 P115StrmHelper V3，零外部依赖）
 * 兼容 MoviePilot V3 浅色 (light)、深色 (dark)、紫色暗色 (purple) 与透明毛玻璃 (transparent) 主题
 */
export function useThemeAdapter() {
  const domDark = ref(false)
  const domTransparent = ref(false)
  let observer = null
  let mediaQuery = null

  const syncFromDom = () => {
    if (typeof document === 'undefined') return
    const html = document.documentElement
    const body = document.body
    const app = document.querySelector('.v-application')
    const dataTheme = (
      html?.getAttribute('data-theme') ||
      body?.getAttribute('data-theme') ||
      ''
    ).toLowerCase()
    const classStr = `${html?.className || ''} ${body?.className || ''} ${app?.className || ''}`.toLowerCase()

    domTransparent.value =
      dataTheme === 'transparent' ||
      classStr.includes('theme--transparent')

    domDark.value =
      dataTheme === 'dark' ||
      dataTheme === 'purple' ||
      classStr.includes('theme--dark') ||
      classStr.includes('theme--purple')
  }

  onMounted(() => {
    syncFromDom()
    if (typeof MutationObserver !== 'undefined' && typeof document !== 'undefined') {
      observer = new MutationObserver(syncFromDom)
      observer.observe(document.documentElement, {
        attributes: true,
        attributeFilter: ['data-theme', 'class', 'style'],
      })
      if (document.body) {
        observer.observe(document.body, {
          attributes: true,
          attributeFilter: ['data-theme', 'class'],
        })
      }
      const app = document.querySelector('.v-application')
      if (app) {
        observer.observe(app, {
          attributes: true,
          attributeFilter: ['class'],
        })
      }
    }
    if (typeof window !== 'undefined' && window.matchMedia) {
      mediaQuery = window.matchMedia('(prefers-color-scheme: dark)')
      mediaQuery.addEventListener?.('change', syncFromDom)
    }
  })

  onBeforeUnmount(() => {
    if (observer) {
      observer.disconnect()
      observer = null
    }
    if (mediaQuery) {
      mediaQuery.removeEventListener?.('change', syncFromDom)
      mediaQuery = null
    }
  })

  const isDark = computed(() => domDark.value)
  const isTransparent = computed(() => domTransparent.value)
  const themeMode = computed(() => (isDark.value ? 'dark' : 'light'))

  return {
    isDark,
    isTransparent,
    themeMode,
  }
}
