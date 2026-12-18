import { showPage } from '../../workspace'
import SkillsView from '../SkillsView.vue'

function mount(props) {
  showPage(SkillsView, props)
}
export function renderSkills() {
  mount()
}
export function renderSkillDetail(d) {
  // 组件自身处理 huawei-cloud 分包路由
  mount({ initialDetail: d })
}
