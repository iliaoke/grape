// inject view css + bridge tokens + shared AG css (legacy shell has no new-engine tokens)
;(function () {
  ;['bridge.css', 'ag-ui.css', 'viewcss/event-view.css', 'viewcss/pipeline.css'].forEach(function (f) {
    var link = document.createElement('link')
    link.rel = 'stylesheet'
    link.href = '/static-vue/assets/' + f + '?v=89'
    document.head.appendChild(link)
  })
})()
import { createApp } from 'vue'
import EventView from '../EventView.vue'
import Pipeline from '../Pipeline.vue'

// Batch 8 (events): legacy shell contract —
//   renderEventDetail(data): app.js nav('event', param) loads then injects.
//   navEvent(seq): local re-render without full route (called from within).
// 融合工作台：若该事件属于 Flow 流水线，自动挂载一体化 Pipeline+Event 工作台并定位到该节点；
// 孤立/历史非 Flow 事件则回退独立 EventView。
let _app = null
let _renderToken = 0

function mountComponent(Comp, props) {
  const el = document.getElementById('pageContent')
  if (!el) return
  if (_app) {
    try {
      _app.unmount()
    } catch (e) {
      /* 未挂载/已卸载则忽略 */
    }
    _app = null
  }
  el.innerHTML = ''
  _app = createApp(Comp, props || {})
  _app.mount(el)
  window.renderEventDetail = entryRender
}

function hasSeqInPipeData(pipeData, seq) {
  const target = Number(seq) || 0
  if (!target || !pipeData || !Array.isArray(pipeData.flow_runs)) return false
  return pipeData.flow_runs.some(function (fr) {
    const states = (fr && fr.step_states) || {}
    return Object.values(states).some(function (ss) {
      return Number(ss && ss.seq) === target
    })
  })
}

function buildSnapshotPipeData(data) {
  const fr = (data && data.flow_run) || null
  if (!fr) return null
  return {
    repo: (data && data.repo_key) || '',
    repo_key: (data && data.repo_key) || '',
    flow_runs: [Object.assign({ graph_snapshot: true }, fr)],
    active_count: 0,
    today_count: 1,
    failed_count: fr.status === 'failed' ? 1 : 0,
  }
}

function mountSnapshotOrFallback(data) {
  const snapPipe = buildSnapshotPipeData(data)
  if (snapPipe) {
    mountComponent(Pipeline, {
      data: snapPipe,
      initialEventData: data,
      initialFocusSeq: Number(data.seq) || 0,
      snapshotOnly: true,
    })
    return
  }
  mountComponent(EventView, { initialData: data })
}

function entryRender(data) {
  const token = ++_renderToken
  if (data && data.flow_run && data.repo_key && data.seq && window.API) {
    window.API.get('/pipeline/flow-runs?repo_key=' + encodeURIComponent(data.repo_key))
      .then(function (pipeData) {
        if (token !== _renderToken || window._currentView !== 'event') return
        if (hasSeqInPipeData(pipeData, data.seq)) {
          mountComponent(Pipeline, {
            data: pipeData,
            initialEventData: data,
            initialFocusSeq: Number(data.seq) || 0,
          })
          return
        }
        // 原工作流或触发记录已删除/归档：通过事件内固化的 flow_run 快照只读还原
        mountSnapshotOrFallback(data)
      })
      .catch(function () {
        if (token !== _renderToken || window._currentView !== 'event') return
        mountSnapshotOrFallback(data)
      })
    return
  }
  mountComponent(EventView, { initialData: data })
}
window.renderEventDetail = entryRender
// navEvent is called from inside the view via API; expose for cross-module use
window.navEvent = function (seq) {
  // fresh mount path: load then mount
  const api = window.API
  if (!api) return
  api
    .get('/events/detail/' + seq)
    .then(function (data) {
      window.renderEventDetail(data)
      var titleEl = document.getElementById('pageTitle')
      if (titleEl) titleEl.textContent = window.I18N.t('events.page_title_prefix', { seq: seq })
    })
    .catch(function (e) {
      var status = (e && e.status) || 0
      if (status === 403) {
        window.app.showToast(window.I18N.t('events.nav_forbidden', { seq: seq }))
        return
      }
      var detail = (e && e.detail) || {}
      if (detail.max_seq && detail.max_seq > 0 && detail.max_seq !== seq)
        window.navEvent(detail.max_seq)
    })
}
