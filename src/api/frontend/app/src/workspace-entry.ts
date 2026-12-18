import { workspace } from './workspace'
import { workspaceState } from './lib/workspaceState'
import { selectRepo } from './lib/selectRepo'
import { renderRepoSelection, renderSettings } from './views/entries/repos-view'
import { renderOrganizations, openCreateOrgModal } from './views/entries/organizations'
import { openFeedbackDialog } from './views/entries/feedback-dialog'
import { renderOnboarding } from './views/entries/onboarding-view'
import './views/entries/login-view.js'

Object.assign(window, {
  grapeWorkspace: {
    ...workspace,
    state: workspaceState,
    selectRepo,
    renderRepoSelection,
    renderSettings,
    renderOrganizations,
    openCreateOrgModal,
    openFeedbackDialog,
    renderOnboarding,
  },
})
