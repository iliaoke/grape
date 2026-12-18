import { showPage } from '../../workspace'
import AutopilotView from '../AutopilotView.vue'

function mount(props) {
  showPage(AutopilotView, props)
}
export function renderAutopilot() {
  mount()
}
export function renderAutopilotDetail(id) {
  mount({ initialDetailId: id })
}
