const { JSDOM } = require('jsdom'),
  fs = require('fs'),
  assert = require('assert')
const dom = new JSDOM(fs.readFileSync('../shell/index.html', 'utf8'), {
  url: 'http://localhost:3000/',
  runScripts: 'outside-only',
})
const w = dom.window
for (const k of [
  'window',
  'document',
  'localStorage',
  'sessionStorage',
  'location',
  'history',
  'Node',
  'Element',
  'HTMLElement',
  'SVGElement',
  'Event',
  'MutationObserver',
  'CustomEvent',
  'DocumentFragment',
])
  global[k] = w[k]
w.I18N = global.I18N = { t: (k) => k, getLang: () => 'zh' }
w.API = global.API = { get: async () => [], post: async () => ({}) }
w.app = global.app = { currentRepo: () => null }
global.fetch = w.fetch = async () => ({ ok: true, json: async () => [] })
global._AGENT_TYPES = {}
for (const k of ['addEventListener', 'removeEventListener', 'dispatchEvent'])
  global[k] = w[k].bind(w)
global.requestAnimationFrame = w.requestAnimationFrame = (fn) => setTimeout(fn, 1)
const append = w.document.head.appendChild.bind(w.document.head)
w.document.head.appendChild = (el) => {
  if (el.href.includes('/static-vue/'))
    assert(fs.existsSync('../static-dist/' + el.href.split('/static-vue/')[1]), el.href)
  const r = append(el)
  setTimeout(() => el.dispatchEvent(new Event('load')), 1)
  return r
}
const tick = () => new Promise((r) => setImmediate(r))
const errors = []
const report = console.error
console.error = (...args) => errors.push(args.map(String).join(' '))
;(async () => {
  const file = JSON.parse(fs.readFileSync('../static-dist/viewjs/scripts.json'))['workspace.js']
  await import('../../static-dist/viewjs/' + file)
  await tick()
  const ws = w.grapeWorkspace
  assert(ws)
  const host = document.getElementById('pageContent')
  for (const name of [
    'dash',
    'pipe',
    'tasks',
    'event',
    'coding',
    'chat',
    'account',
    'im-channel',
    'skills',
    'knowledge',
    'my-feedback',
    'my-feedback-detail',
    'observability',
    'sandbox',
    'scene-market',
    'autopilot',
    'runtimes',
    'repos',
  ]) {
    await ws.navigate(name)
    assert.strictEqual(ws, w.grapeWorkspace)
  }
  console.log('routes OK')
  ;(await ws.navigate('my-feedback')).renderMyFeedback()
  await tick()
  console.log('feedback', host.children.length)
  assert(host.children.length)
  ws.leave()
  await tick()
  assert.equal(host.children.length, 0)
  console.log('leave OK')
  global.app = w.app = { ...w.app, showToast: () => {}, nav: () => {}, currentUser: () => ({}) }
  w.API = global.API = new Proxy(w.API, { get: (t, k) => t[k] || (() => Promise.resolve({})) })
  global.I18N = w.I18N = new Proxy(w.I18N, { get: (t, k) => t[k] || (() => k) })
  global.ResizeObserver = w.ResizeObserver = class {
    observe() {}
    disconnect() {}
  }
  global.matchMedia = w.matchMedia = () => ({
    matches: false,
    addEventListener() {},
    removeEventListener() {},
  })
  for (const [route, render, arg] of [
    ['repos', 'RepoSelection', []],
    ['tasks', 'Tasks'],
    ['knowledge', 'Knowledge'],
    ['my-feedback', 'MyFeedback'],
    ['pipe', 'Pipeline', { flow_runs: [] }],
    ['chat', 'Chat'],
    ['account', 'Account'],
    ['organizations', 'Organizations'],
    ['skills', 'Skills'],
    ['im-channel', 'ImChannel'],
    ['dash', 'Dashboard', {}],
    ['my-feedback-detail', 'MyFeedbackDetail', 1],
    ['scene-market', 'SceneMarket'],
    ['runtimes', 'Runtimes'],
    ['settings', 'Settings', 'gitcode'],
    ['autopilot', 'Autopilot'],
    ['sandbox', 'Sandbox'],
    ['observability', 'Observability'],
    ['coding', 'Agent', 'coding'],
    ['event', 'EventDetail', { seq: 1 }],
  ]) {
    ws.state.view = route

    ws.leave()
    host.innerHTML = '<div>Loading</div>'
    const page = await ws.navigate(route)
    ;(page || ws)['render' + render](arg, {})
    await tick()
    assert(host.children.length, route)
    assert.notEqual(host.textContent, 'Loading')
    assert.strictEqual(ws, w.grapeWorkspace)
  }
  const dashboard = await ws.navigate('dash')
  ws.state.view = 'dash'
  let persisted = { nodes: [{ id: 'a', kind: 'agent_step', label: 'A' }], edges: [] }
  const apiGet = w.API.get
  const apiPut = w.API.put
  w.API.get = async path => path.startsWith('/scenes/branches/')
    ? { branches: ['main', 'dev', 'release'].map(name => ({ name })) }
    : apiGet(path)
  w.API.put = async (path, body) => {
    assert(path.includes('/scenes/example?'))
    persisted = structuredClone(body.flow_graph)
    return { flow_graph: structuredClone(persisted) }
  }
  const openCanvas = async () => {
    const pipeline = { flow_graph: structuredClone(persisted) }
    dashboard.renderDashboard({ repo: 'o/r',
      _scenes: [{ id: 'example', name: 'Example', work_branch: 'main', pipeline }],
      _pipelines: { example: pipeline } })
    await tick()
  }
  const names = () => Array.from(host.querySelectorAll('.dbv-branch-name'), el => el.textContent.trim())
  const pick = async name => {
    host.querySelectorAll('.dbv-branch-tab')[names().indexOf(name)].click()
    await tick()
    assert.deepEqual(names(), ['main', 'dev', 'release'])
  }
  await openCanvas()
  assert.deepEqual(names(), ['main', 'dev', 'release'])
  host.querySelector('.sfc-btn-lane').click()
  await tick()
  await pick('dev')
  host.querySelector('.sfc-btn-lane').click()
  await tick()
  host.querySelector('.sfc-btn-save').click()
  await tick()
  assert.equal(persisted.active_branch, 'dev')
  assert.equal(persisted.branch_graphs.main.nodes.length, 3)
  assert.equal(persisted.branch_graphs.dev.nodes.length, 6)
  assert(!Object.keys(sessionStorage).some(key => key.startsWith('grape_flow_canvas_draft:')))
  sessionStorage.clear()
  await openCanvas()
  assert.equal(host.querySelectorAll('.sfc-node').length, 6)
  await pick('main')
  assert.equal(host.querySelectorAll('.sfc-node').length, 3)
  w.API.put = async () => ({ message: 'ok' })
  host.querySelector('.sfc-btn-lane').click()
  await tick()
  host.querySelector('.sfc-btn-save').click()
  await tick()
  assert(Object.keys(sessionStorage).some(key => key.startsWith('grape_flow_canvas_draft:')))
  assert.equal(persisted.branch_graphs.main.nodes.length, 3)
  sessionStorage.clear()
  w.API.get = apiGet
  w.API.put = apiPut
  ws.leave()
  await tick()
  console.log('branch order and saved canvases OK')
  w.fmtLocalTime = String
  w.eval(fs.readFileSync('../shell-dist/js/app.js', 'utf8'))
  global.app = w.app
  sessionStorage.setItem('currentRepo', JSON.stringify({ fullName: 'o/r', owner: 'o', name: 'r' }))
  const agent = await ws.navigate('coding')
  for (const [data, target] of [[{}, '#pipe'], [{ highlight_issue_id: '#42' }, '#pipe/42']]) {
    w.history.replaceState({ view: 'event', param: 99 }, '', '#event/99')
    w.history.pushState({ view: 'coding' }, '', '#coding')
    ws.state.view = 'coding'
    agent.renderAgent('coding', data)
    await tick()
    host.querySelector('.ag__back').click()
    await tick()
    assert.equal(w.location.hash, target)
    assert.equal(ws.state.view, 'pipe')
  }
  const run = { run_id: 'flow-1', issue_number: 42, step_states: { build: { seq: 99 } } }
  const event = { seq: 99, repo_key: 'o/r', flow_run: run }
  const originalGet = w.API.get
  w.API.get = async (path) => {
    if (path === '/events/detail/99') return event
    if (path.startsWith('/pipeline/flow-runs?')) return { flow_runs: [run] }
    return originalGet(path)
  }
  for (const [view, id] of [['event', 99], ['pipe', 42]]) {
    await w.app.nav(view, id)
    await tick()
    assert.equal(w.location.hash, '#' + view + '/' + id)
    host.querySelector('.pl__back-btn').click()
    await tick()
    assert.equal(w.location.hash, '#pipe')
    assert.equal(w.history.state.view, 'pipe')
    assert.equal(w.history.state.param, null)
    assert.equal(ws.state.view, 'pipe')
    assert(!host.querySelector('.pl__back-btn'))
  }
  w.API.get = originalGet
  await w.app.nav('plugins')
  await tick()
  assert.equal(ws.state.view.split(':')[0], 'skills')
  assert(ws.hasPage())
  await Promise.all([w.app.nav('my-feedback'), w.app.nav('tasks', 42)])
  await tick()
  assert.equal(ws.state.view, 'tasks')
  assert.equal(w.location.hash, '#tasks/42')
  assert(ws.hasPage())
  ws.openFeedbackDialog({})
  await tick()
  assert(document.querySelector('#feedbackVueHost'))
  const navSignal = ws.getSignal()
  ws.state.managedRepoOrgMap['github:o/r'] = 'org1'
  w.app.showLogin()
  await tick()
  assert(navSignal.aborted)
  assert.equal(host.children.length, 0)
  assert.equal(ws.state.view, '')
  assert.equal(ws.state.param, null)
  assert.deepEqual(ws.state.managedRepoOrgMap, {})
  const calls = []
  global.app = w.app = {
    syncAppPath: (owner, name) => calls.push([owner, name]),
    initSidebarRepos: async () => calls.push('sidebar'),
    nav: view => calls.push(view),
  }
  ws.state.managedRepoOrgMap['github:o/r'] = 'org2'
  ws.selectRepo('o/r', 'o', 'r', 'github:o/r')
  await tick()
  assert.deepEqual(calls, [['o', 'r'], 'sidebar', 'dash'])
  assert.equal(JSON.parse(sessionStorage.getItem('currentRepo')).orgId, 'org2')
  for (const name of ['_currentView', '_currentParam', '_navSignal', 'renderRepoSelection', 'selectRepo', 'openFeedbackDialog']) {
    assert(!(name in w), name)
  }
  assert.deepEqual(errors, [])
  console.log('workspace routes and dialog OK')
  process.exit(0)
})().catch((e) => {
  report(e)
  process.exit(1)
})
