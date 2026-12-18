import { showPage } from '../../workspace'
import RuntimesView from '../RuntimesView.vue'

function mount(props) {
  showPage(RuntimesView, props)
}
export function renderRuntimes() {
  mount()
}
