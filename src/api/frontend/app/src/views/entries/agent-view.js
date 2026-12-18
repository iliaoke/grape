import { showPage } from '../../workspace'
import AgentView from '../AgentView.vue'

export function renderAgent(name, data) {
  showPage(AgentView, { name, data })
}
