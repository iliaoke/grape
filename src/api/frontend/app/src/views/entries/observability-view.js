import { showPage } from '../../workspace'
import ObservabilityView from '../ObservabilityView.vue'

function mount(props) {
  showPage(ObservabilityView, props)
}
export function renderObservability(section) {
  mount({ initialSection: section || 'overview' })
}
