import { showPage } from '../../workspace'
import AccountView from '../AccountView.vue'

function mount(props) {
  showPage(AccountView, props)
}
export function renderAccount(tab) {
  mount(tab ? { initialTab: String(tab) } : {})
}
