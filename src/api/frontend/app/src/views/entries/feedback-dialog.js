import { mountSurface } from '../../workspace'
import FeedbackDialog from '../FeedbackDialog.vue'

let dialog
export function openFeedbackDialog(opts) {
  if (dialog) return dialog.show(opts || {})
  const host = document.createElement('div')
  host.id = 'feedbackVueHost'
  document.body.appendChild(host)
  mountSurface(host, FeedbackDialog, {}, vm => {
    dialog = vm
    vm.show(opts || {})
  })
}
