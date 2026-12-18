import { showPage } from '../../workspace'
import IssuesView from '../IssuesView.vue'

function mount(props) {
  showPage(IssuesView, props)
}
export function renderTasks(param) {
  mount({ initialParam: param === undefined ? null : param })
}
