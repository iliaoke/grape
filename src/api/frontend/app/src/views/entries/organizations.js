import { mountSurface, showPage } from '../../workspace'
import Organizations from '../Organizations.vue'

export function renderOrganizations(orgId, createOnly) {
  showPage(Organizations, {
    initialDetailId: orgId ? String(orgId) : null,
    initialCreate: !!createOnly,
  })
}

// 全局「创建组织」悬浮弹窗：任意页面点击「＋ 创建组织」直接在当前页面弹出，
// 不切到 #organizations/__create__，关闭后原地留在当前页面。
let _createApp = null
let _createHost = null

function _closeCreateModal() {
  const app = _createApp
  const host = _createHost
  _createApp = null
  _createHost = null
  if (app) {
    try {
      app.unmount()
    } catch (e) {
      /* ignore */
    }
  }
  if (host && host.parentNode) host.parentNode.removeChild(host)
}

export function openCreateOrgModal() {
  if (_createApp) return
  const host = document.createElement('div')
  host.id = 'globalCreateOrgHost'
  document.body.appendChild(host)
  _createHost = host
  _createApp = mountSurface(host, Organizations, {
    modalOnly: true,
    initialCreate: true,
    onClose: _closeCreateModal,
    onCreated: function (org) {
      const newId = org && (org.id || org.org_id)
      _closeCreateModal()
      if (newId && window.app && typeof window.app.switchOrg === 'function') {
        window.app.switchOrg(String(newId))
      }
    },
  })
}
