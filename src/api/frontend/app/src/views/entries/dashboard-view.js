import { showPage } from '../../workspace'
import DashboardView from '../DashboardView.vue'

function mount(props) {
  showPage(DashboardView, props)
}
export function renderDashboard(data) {
  mount({ initialData: data })
}
export function renderSceneDetailLocal(sceneId) {
  mount({ initialDetailId: sceneId })
}
