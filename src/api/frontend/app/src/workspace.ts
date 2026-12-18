import { createApp, h, shallowReactive, Teleport, type Component } from 'vue'
import { pinia } from './lib/workspaceState'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import { workspaceRoutes } from './router/workspace'

type Surface = {
  id: number
  component: Component
  props: Record<string, unknown>
  ready?: (instance: any) => void
  exposed?: Record<string, unknown>
}

const surfaces = shallowReactive(new Map<HTMLElement, Surface>())
let serial = 0

// The shell owns browser history, including the repository snapshot on each entry.
const pageHost = document.getElementById('pageContent')!
const outlet = {
  setup() {
    return () => {
      const page = surfaces.get(pageHost)
      return page ? renderSurface(pageHost, page) : null
    }
  },
}
const router = createRouter({ history: createMemoryHistory(), routes: workspaceRoutes(outlet) })

function release(host: HTMLElement) {
  surfaces.delete(host)
}

export function mountSurface(
  host: HTMLElement,
  component: Component,
  props = {},
  ready?: Surface['ready']
) {
  const id = ++serial
  release(host)
  host.replaceChildren()
  surfaces.set(host, { id, component, props, ready })
  return {
    unmount() {
      if (surfaces.get(host)?.id === id) release(host)
    },
  }
}

export function showPage(component: Component, props = {}, ready?: Surface['ready']) {
  const host = document.getElementById('pageContent')
  if (host) return mountSurface(host, component, props, ready)
}

function renderSurface(host: HTMLElement, surface: Surface) {
  return h(Teleport, { to: host, key: surface.id }, [
    h(surface.component, {
      ...surface.props,
      onVnodeMounted: ({ component }: any) => {
        if (surfaces.get(host) === surface) {
          surface.exposed = component.exposed
          surface.ready?.(component.exposed ?? component.proxy)
        }
      },
    }),
  ])
}

const root = createApp({
  setup() {
    return () => [
      h(RouterView),
      ...Array.from(surfaces, ([host, surface]) =>
        host === pageHost ? null : renderSurface(host, surface)
      ),
    ]
  },
})
root.use(pinia).use(router).mount('#workspaceRoot')

let navigation: AbortController | undefined
export const workspace = {
  getSignal() {
    return navigation?.signal
  },
  beginNavigation() {
    navigation?.abort()
    navigation = new AbortController()
    return navigation.signal
  },
  activePage() {
    return surfaces.get(pageHost)?.exposed
  },
  hasPage() {
    return surfaces.has(pageHost)
  },
  leave() {
    navigation?.abort()
    navigation = undefined
    const host = document.getElementById('pageContent')
    if (host) release(host)
  },
  async navigate(view: string, param?: unknown) {
    const query = param == null ? {} : { param: String(param) }
    await router.replace({ path: '/' + encodeURIComponent(view), query })
    const getPage = router.currentRoute.value.meta.getPage
    return typeof getPage === 'function' ? getPage() : null
  },
}
