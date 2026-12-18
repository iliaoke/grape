import { createPinia, defineStore } from 'pinia'

export const pinia = createPinia()
const useWorkspace = defineStore('workspace', {
  state: () => ({
    view: '',
    param: null as unknown,
    managedRepoOrgMap: {} as Record<string, string>,
    managedRepoMap: {} as Record<string, string>,
    managedRepoFlags: {} as Record<string, boolean>,
    dashboardEditing: false,
    chatEditing: false,
    sceneListRepo: '',
    sceneListPage: 1,
    sceneListPageSize: 20,
    sceneListQ: '',
    skillDetailFrom: null as { view: string; param: unknown } | null,
    taskDetailFromScene: null as Record<string, unknown> | null,
    eventFromTask: null as { taskId: string | number } | null,
    eventNavFromTask: false,
    pendingIssueNumber: null as string | null,
    pendingTaskDetailId: null as string | number | null,
  }),
})
export const workspaceState = useWorkspace(pinia)
