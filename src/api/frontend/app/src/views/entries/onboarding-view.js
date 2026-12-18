import { showPage } from '../../workspace'
import OnboardingView from '../OnboardingView.vue'

function mount(props) {
  showPage(OnboardingView, props)
}
export function renderOnboarding(props) {
  mount(props || {})
}