import { computed, reactive, ref } from 'vue'
import { createSessionPoller } from './pollGuard.js'

export function formatApprovalTime(ts) {
  if (!ts) return ''
  try {
    const d = new Date(ts)
    if (Number.isNaN(d.getTime())) return String(ts)
    const pad = (n) => String(n).padStart(2, '0')
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
  } catch {
    return String(ts)
  }
}

export function useApprovals({ api, getRepo, canPoll, onSessionExpired, onDecision, onError }) {
  const approvalsList = ref([])
  const pendingApprovalCount = ref(0)
  const approvalStatusFilter = ref('pending')
  const approvalComments = reactive({})
  const approvalDeciding = reactive({})
  let approvalRequest = null
  const approvalPoller = createSessionPoller({
    intervalMs: 15000,
    subscribe: false,
    tick: loadApprovals,
    onSessionExpired,
  })

  function approvalRepoKey() {
    const repo = getRepo()
    return repo?.repoKey || repo?.fullName || ''
  }

  function loadApprovals() {
    if (!canPoll()) return
    const repoKey = approvalRepoKey()
    if (approvalRequest?.repoKey === repoKey) return approvalRequest.promise
    const request = { repoKey }
    approvalRequest = request
    const params = new URLSearchParams({ status: approvalStatusFilter.value || 'pending' })
    if (repoKey) params.set('repo_key', repoKey)
    request.promise = api()
      .get('/approvals?' + params.toString())
      .then((data) => {
        if (approvalRequest !== request || approvalRepoKey() !== repoKey || !data?.ok) return
        approvalPoller.noteSuccess()
        approvalsList.value = Array.isArray(data.approvals) ? data.approvals : []
        pendingApprovalCount.value = Number(data.pending_count || 0)
      })
      .catch((err) => {
        if (approvalRequest === request) approvalPoller.noteError(err)
      })
      .finally(() => {
        if (approvalRequest === request) approvalRequest = null
      })
    return request.promise
  }

  async function decideApproval(ap, decision) {
    if (!ap || !ap.id || approvalDeciding[ap.id]) return
    approvalDeciding[ap.id] = decision
    try {
      const comment = (approvalComments[ap.id] || '').trim()
      const data = await api().post('/approvals/' + encodeURIComponent(ap.id) + '/decide', {
        decision,
        comment,
      })
      if (!data.ok) {
        onError(data.detail || '审批提交失败')
        return
      }
      delete approvalComments[ap.id]
      // A read started before the decision can still contain the pending item.
      await approvalRequest?.promise
      await loadApprovals()
      onDecision()
    } catch (e) {
      onError('审批请求异常：' + (e && e.message ? e.message : e))
    } finally {
      delete approvalDeciding[ap.id]
    }
  }

  const pendingApprovalsList = computed(() =>
    (approvalsList.value || []).filter((ap) => ap && ap.status === 'pending')
  )

  function start() {
    approvalPoller.start()
    loadApprovals()
  }

  function stop() {
    approvalRequest = null
    approvalPoller.stop()
  }

  return {
    pendingApprovalCount,
    pendingApprovalsList,
    approvalComments,
    approvalDeciding,
    loadApprovals,
    decideApproval,
    start,
    pause: approvalPoller.stop,
    stop,
    dispose: approvalPoller.dispose,
  }
}
