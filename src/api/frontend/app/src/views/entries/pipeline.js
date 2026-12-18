import { showPage } from '../../workspace'
import Pipeline from '../Pipeline.vue'

export function renderPipeline(data, focusIssueNum, focusStage) {
  showPage(Pipeline, { data }, vm => {
    if (focusIssueNum) vm.focus?.(focusIssueNum, focusStage)
  })
}
