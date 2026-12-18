import type { RouteRecordRaw } from 'vue-router'
import type { Component } from 'vue'

const loaders = [
  ['dash scene-detail-local', () => import('../views/entries/dashboard-view.js')],
  ['pipe', () => import('../views/entries/pipeline.js')],
  ['coding', () => import('../views/entries/agent-view.js')],
  ['event', () => import('../views/entries/event-view.js')],
  ['chat', () => import('../views/entries/chat-view.js')],
  ['im-channel', () => import('../views/entries/im-channel.js')],
  ['tasks', () => import('../views/entries/issues-view.js')],
  ['account', () => import('../views/entries/account-view.js')],
  ['scene-market scene-detail', () => import('../views/entries/scene-market.js')],
  ['skills skill skill-sub', () => import('../views/entries/skills-view.js')],
  ['knowledge', () => import('../views/entries/knowledge-view.js')],
  ['runtimes', () => import('../views/entries/runtimes-view.js')],
  ['observability', () => import('../views/entries/observability-view.js')],
  ['my-feedback', () => import('../views/entries/my-feedback.js')],
  ['my-feedback-detail', () => import('../views/entries/my-feedback-detail.js')],
  ['autopilot autopilot-detail', () => import('../views/entries/autopilot-view.js')],
  ['sandbox', () => import('../views/entries/sandbox-view.js')],
] as const

export function workspaceRoutes(outlet: Component): RouteRecordRaw[] {
  const routes: RouteRecordRaw[] = loaders.flatMap(([names, load]) =>
    names.split(' ').map((name) => {
      let page: Awaited<ReturnType<typeof load>>
      return {
        path: '/' + name,
        name,
        meta: { getPage: () => page },
        component: async () => {
          page = await load()
          return outlet
        },
      }
    })
  )
  routes.push({ path: '/:pathMatch(.*)*', component: outlet })
  return routes
}
