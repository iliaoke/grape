import { showPage } from '../../workspace'
import ReposView from '../ReposView.vue'
import SettingsView from '../SettingsView.vue'

export function renderRepoSelection(repos) {
  showPage(ReposView, { initialRepos: repos || [] })
}

export function renderSettings(tab) {
  showPage(SettingsView, { initialTab: tab })
}
