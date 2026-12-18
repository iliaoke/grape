import { workspaceState } from './workspaceState'

export function selectRepo(fullName, owner, name, repoKey) {
  // Issue #5483：大厅选仓时先带上仓库归属（托管清单已知时），并等 initSidebarRepos
  // 回填 orgId / 反向对齐顶栏组织后再 nav('dash')。此前立即 nav 会让
  // ensureCurrentRepo 在组织对齐前用旧组织默认仓覆盖本次选择（大厅选 B 又回 A）。
  const orgMap = workspaceState.managedRepoOrgMap
  const orgId = orgMap[repoKey] || orgMap[fullName] || ''
  const state = { fullName, owner, name, repoKey: repoKey || '' }
  if (orgId) state.orgId = orgId
  sessionStorage.setItem('currentRepo', JSON.stringify(state))
  // 路径跟随仓库：进入项目后地址栏必须是 /app/<owner>/<repo>/，否则深链分享出去指错仓
  if (window.app && typeof window.app.syncAppPath === 'function') {
    window.app.syncAppPath(owner, name)
  }
  const sidebar = document.getElementById('sidebar')
  const mainView = document.getElementById('mainView')
  const tb = document.getElementById('tb')
  const title = document.getElementById('pageTitle')
  if (mainView) {
    mainView.style.position = ''
    mainView.style.inset = ''
    mainView.style.zIndex = ''
    mainView.style.display = 'flex'
  }
  if (sidebar) sidebar.style.display = 'flex'
  if (tb) tb.style.display = 'flex'
  if (title) title.textContent = globalThis.I18N.t('app.nav.dashboard')
  const showDash = () => globalThis.app.nav('dash')
  const ready =
    globalThis.app && typeof globalThis.app.initSidebarRepos === 'function'
      ? globalThis.app.initSidebarRepos()
      : null
  if (ready && typeof ready.then === 'function') {
    ready.then(showDash).catch(function (e) {
      // 对齐失败不阻塞进入工作台，但要留痕，避免组织回填/对齐异常被静默吞没。
      if (globalThis.console && typeof globalThis.console.warn === 'function') {
        globalThis.console.warn('[selectRepo] initSidebarRepos failed:', e)
      }
      showDash()
    })
  } else showDash()
}
