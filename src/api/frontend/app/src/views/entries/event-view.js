import { workspaceState } from '../../lib/workspaceState'
import { getApi } from '../../lib/viewRuntime'
import { showPage } from '../../workspace'
import EventView from '../EventView.vue'
import Pipeline from '../Pipeline.vue'

let _renderToken = 0

function mountComponent(Comp, props) {
  showPage(Comp, props)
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
  if (data && data.flow_run && data.repo_key && data.seq && getApi()) {
    getApi().get('/pipeline/flow-runs?repo_key=' + encodeURIComponent(data.repo_key))
      .then(function (pipeData) {
        if (token !== _renderToken || workspaceState.view !== 'event') return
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
        if (token !== _renderToken || workspaceState.view !== 'event') return
        mountSnapshotOrFallback(data)
      })
    return
  }
  mountComponent(EventView, { initialData: data })
}
export { entryRender as renderEventDetail }
