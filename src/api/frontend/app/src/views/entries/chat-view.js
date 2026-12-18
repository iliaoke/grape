import { showPage } from '../../workspace'
import ChatView from '../ChatView.vue'

export function renderChat(openConvId) {
  showPage(ChatView, openConvId ? { openConvId: String(openConvId) } : {})
}
