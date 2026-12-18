import { showPage } from '../../workspace'
import MyFeedbackDetail from '../MyFeedbackDetail.vue'

export function renderMyFeedbackDetail(feedbackId) {
  showPage(MyFeedbackDetail, { feedbackId: feedbackId })
}
