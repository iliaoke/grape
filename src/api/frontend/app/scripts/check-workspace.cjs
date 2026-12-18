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
const flowMetadata = {
  triggers: [
    { value: 'issue_opened', label: 'Issue', icon: '\u{1fce5}' },
    { value: 'pull_request_merged', label: 'PR merge', icon: '\u{1f680}' },
    { value: 'manual', label: 'Manual', icon: '\u25b6' },
  ],
  agent_capabilities: [{ id: 'workspace', label: 'Repository', icon: '\u{1f4c2}' }],
  builtin_skills: [
    { id: 'vcs-label', label: 'Label', icon: '\u{1f3f7}' },
    { id: 'vcs-create-pr', label: 'Create PR', icon: '\u{1f500}' },
    { id: 'manual-approval', label: 'Approval', icon: '\u270b' },
  ],
}
w.API = global.API = {
  get: async path => path === '/pipeline/flow-metadata' ? flowMetadata : [],
  post: async () => ({}),
}
w.app = global.app = { currentRepo: () => null, _blurValidateLogin: () => {} }
global.fetch = w.fetch = async () => ({ ok: true, json: async () => [] })
global._AGENT_TYPES = {}
for (const k of ['addEventListener', 'removeEventListener', 'dispatchEvent'])
  global[k] = w[k].bind(w)
global.requestAnimationFrame = w.requestAnimationFrame = (fn) => setTimeout(fn, 1)
const append = w.document.head.appendChild.bind(w.document.head)
w.document.head.appendChild = (el) => {
  if (el.href?.includes('/static-vue/'))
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
  {
    ws.leave()
    const pipeline = await ws.navigate('pipe')
    ws.state.view = 'pipe'
    const oldVcsUrl = global._vcsUrl
    const oldEventGet = w.API.get
    w.API.get = async path => {
      if (path === '/events/detail/42') return { seq: 42, status: 'completed', task: { task_id: 'test-log-task', task_status: 'completed' }, agent_type: 'coding', result: 'Completed task' }
      if (path === '/task-logs/test-log-task/info') return { agent_name: 'test agent', model: 'test model', prompt: 'Long prompt line\n'.repeat(300) + 'END OF PROMPT' }
      if (path === '/task-logs/test-log-task/messages?since=0') return [
        { seq: 1, type: 'log', content: '\u23f3 Preparing workspace', created_at: '2026-12-18 11:00:00' },
        { seq: 2, type: 'log', content: '\u2705 Workspace ready', created_at: '2026-12-18 11:00:01' },
        { seq: 3, type: 'step_start', content: 'Step 1' },
        { seq: 4, type: 'tool_use', tool: 'grep', input: { pattern: 'needle' } },
        { seq: 5, type: 'text', content: '\u{1f680} User output' },
      ]
      return oldEventGet(path)
    }
    global._vcsUrl = (_, suffix) => 'https://example.invalid' + suffix
    const run = (id, title, status) => ({
      run_id: id, issue_id: '#' + id, title, status, current_step_id: 'code',
      current_step_label: 'Coding', steps_completed: 0, steps_total: 1,
      flow_graph: { nodes: [{ id: 'code', kind: 'agent_step', label: 'Coding' }], edges: [] },
      step_states: { code: { id: 'code', status: status === 'failed' ? 3 : 1, seq: id === '1' ? 42 : 0 } },
    })
    pipeline.renderPipeline({ flow_runs: [run('1', 'First task', 'running'), run('2', 'Second task', 'failed')] })
    await tick()
    assert(host.querySelector('.pl__search-ic .ui-icon--search'))
    assert(host.querySelector('.pl__preview-header').textContent.includes('First task'))
    host.querySelector('.pl__fchip.is-failed').click()
    await tick()
    assert(host.querySelector('.pl__preview-header').textContent.includes('Second task'))
    host.querySelector('.pl__fchip.is-all').click()
    await tick()
    host.querySelector('.pl__task-select').click()
    await tick()
    assert(host.querySelector('.pl__preview-header').textContent.includes('First task'))
    host.querySelector('.pl__preview-actions button').click()
    await tick()
    assert(host.querySelector('.pl__detail-topbar'))
    assert(!host.querySelector('.pl__preview'))
    assert(host.querySelector('.pl__flow-title').textContent.includes('First task'))
    assert(host.querySelector('.pl__flow-meta'))
    assert(host.querySelector('.pl__fnd[aria-pressed="true"]'))
    host.querySelector('.pl__fnd').click()
    await tick()
    assert(!host.querySelector('.ev--embedded'))
    host.querySelector('.pl__fnd').dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))
    await tick()
    await tick()
    const embedded = host.querySelector('.ev--embedded')
    assert(embedded)
    const tabs = embedded.querySelectorAll('.ev__tab')
    assert.equal(tabs.length, 3)
    tabs[2].click()
    await tick()
    assert.equal(tabs[2].getAttribute('aria-selected'), 'true')
    const css = require('postcss').parse(fs.readFileSync('../static-dist/assets/css/workspace.css', 'utf8'))
    const contextStyles = document.createElement('style')
    contextStyles.textContent = css.nodes.filter(rule => rule.type === 'rule' && /ev__grid|ev__main|ev__tabbody|ev__promptbody|ev__prompt-dialog|ev__promptcontent|ev__upctx-card-txt|ev__rawjson-pre|ev__io-out-txt/.test(rule.selector)).map(rule => rule.toString()).join('\n')
    document.head.appendChild(contextStyles)
    embedded.querySelector('.ev__prompt-toggle').click()
    await tick()
    assert.equal(embedded.querySelector('.ev__prompt-toggle').getAttribute('aria-expanded'), 'true')
    assert(embedded.querySelector('.ev__promptcontent').textContent.endsWith('END OF PROMPT'))
    assert.equal(w.getComputedStyle(embedded.querySelector('.ev__grid')).height, 'auto')
    assert.equal(w.getComputedStyle(embedded.querySelector('.ev__grid')).overflow, 'visible')
    assert.equal(w.getComputedStyle(embedded.querySelector('.ev__main')).overflow, 'visible')
    assert.equal(w.getComputedStyle(embedded.querySelector('.ev__tabbody')).overflow, 'visible')
    assert.equal(w.getComputedStyle(embedded.querySelector('.ev__promptbody')).maxHeight, 'none')
    const prompt = embedded.querySelector('.ev__promptcontent').textContent
    let copiedPrompt = ''
    Object.defineProperty(w.navigator, 'clipboard', {
      configurable: true,
      value: { writeText: async (text) => { copiedPrompt = text } },
    })
    embedded.querySelector('.ev__prompt-card .ev__prompt-btn:has(.ui-icon--clipboard)').click()
    await tick()
    assert.equal(copiedPrompt, prompt)
    embedded.querySelector('.ev__prompt-card .ev__prompt-btn:has(.ui-icon--maximize)').click()
    await tick()
    const promptDialog = embedded.querySelector('.ev__prompt-dialog')
    assert(promptDialog.hasAttribute('open'))
    assert.equal(promptDialog.querySelector('.ev__promptcontent').textContent, prompt)
    assert.equal(w.getComputedStyle(promptDialog.querySelector('.ev__promptbody')).overflowY, 'auto')
    promptDialog.querySelector('.ev__prompt-btn:has(.ui-icon--minimize)').click()
    await tick()
    assert(!promptDialog.hasAttribute('open'))
    assert.equal(embedded.querySelector('.ev__prompt-toggle').getAttribute('aria-expanded'), 'true')
    embedded.querySelector('.ev__prompt-card .ev__prompt-btn:has(.ui-icon--maximize)').click()
    document.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await tick()
    assert(!promptDialog.hasAttribute('open'))
    delete w.navigator.clipboard
    tabs[0].click()
    await tick()
    assert.equal(tabs[0].getAttribute('aria-selected'), 'true')
    tabs[1].click()
    await tick()
    await tick()
    assert.equal(w.getComputedStyle(embedded.querySelector('.ev__grid')).height, '580px')
    contextStyles.remove()
    const viewer = embedded.querySelector('.tlv')
    assert(viewer.querySelector('.ev__tl-row.is-success .ui-icon--check'))
    assert(viewer.querySelector('.ev__tl-row.is-muted .ui-icon--clock'))
    assert(viewer.textContent.includes('Workspace ready'))
    assert(!viewer.textContent.includes('\u2705 Workspace ready'))
    assert(viewer.textContent.includes('\u{1f680} User output'))
    assert(viewer.querySelector('.ev__tl-tooldet summary').textContent.includes('grep'))
    const toolFilter = viewer.querySelector('.ev__tl-fchip:has(.ui-icon--tool)')
    toolFilter.click()
    await tick()
    assert.equal(toolFilter.getAttribute('aria-pressed'), 'true')
    assert(!viewer.querySelector('.ev__tl-row.is-success'))
    const search = viewer.querySelector('.ev__tl-search')
    search.value = 'no match'
    search.dispatchEvent(new w.Event('input', { bubbles: true }))
    await tick()
    assert(viewer.querySelector('.ev__tl-empty'))
    const fullscreen = viewer.querySelector('.ev__tl-btn:has(.ui-icon--maximize)')
    fullscreen.click()
    await tick()
    assert(viewer.classList.contains('tlv--fs'))
    w.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Escape' }))
    await tick()
    assert(!viewer.classList.contains('tlv--fs'))
    ws.leave()
    w.API.get = oldEventGet
    global._vcsUrl = oldVcsUrl
    console.log('pipeline selection, filters and details OK')
  }
  const dashboard = await ws.navigate('dash')
  ws.state.view = 'dash'
  const persisted = {
    main: {
      id: 'main-canvas',
      flow_graph: { nodes: [{ id: 'a', kind: 'agent_step', label: 'A' }], edges: [], active_branch: 'main' },
    },
  }
  const apiGet = w.API.get
  const apiPost = w.API.post
  const apiPut = w.API.put
  const canvasPath = '/scenes/branch-canvases?repo=o%2Fr'
  w.API.get = async path => path === canvasPath
    ? { canvases: structuredClone(persisted) }
    : apiGet(path)
  w.API.post = async (path, body) => path === '/scenes/branch-canvases/reconcile?repo=o%2Fr'
    ? {
        branches: ['release', 'main', 'dev'].map(name => ({ name })),
        default_branch: 'main',
        truncated: false,
        deleted_canvases: [],
      }
    : apiPost(path, body)
  const saveCanvas = async (path, graph) => {
    assert(path.startsWith(canvasPath + '&branch='))
    assert(!('branch_graphs' in graph))
    const branch = new URLSearchParams(path.split('?')[1]).get('branch')
    assert(branch === 'main' || branch === 'dev')
    persisted[branch] = {
      id: branch + '-canvas',
      flow_graph: { ...JSON.parse(JSON.stringify(graph)), active_branch: branch },
    }
    return structuredClone(persisted[branch])
  }
  w.API.put = saveCanvas
  const openCanvas = async () => {
    dashboard.renderDashboard({ repo: 'o/r', _scenes: [], _pipelines: {} })
    await tick()
  }
  const names = () => Array.from(host.querySelectorAll('.dbv-branch-name'), el => el.textContent.trim())
  const nodeCount = () => host.querySelectorAll('.sfc-node').length
  const dirty = () => !!host.querySelector('.sfc-dirty-dot')
  const pick = async name => {
    host.querySelectorAll('.dbv-branch-tab')[names().indexOf(name)].click()
    await tick()
    assert.deepEqual(names(), ['main', 'dev', 'release'])
  }
  const addLane = async () => {
    host.querySelector('.sfc-btn-lane').click()
    await tick()
  }
  const save = async () => {
    host.querySelector('.sfc-btn-save').click()
    await tick()
  }
  await openCanvas()
  assert.deepEqual(names(), ['main', 'dev', 'release'])
  assert.equal(nodeCount(), 1)
  assert(host.querySelector('.sfc-pal-item .ui-icon--merge'))
  const skillGrid = host.querySelector('.sfc-cap-grid--skills')
  assert.equal(skillGrid.children.length, flowMetadata.builtin_skills.length)
  const labelSkill = skillGrid.querySelector('.sfc-cap-chip:has(.ui-icon--tag)')
  assert(labelSkill)
  assert(!/\p{Extended_Pictographic}/u.test(labelSkill.textContent))
  const pressed = labelSkill.getAttribute('aria-pressed')
  labelSkill.click()
  await tick()
  assert.notEqual(labelSkill.getAttribute('aria-pressed'), pressed)
  labelSkill.click()
  await tick()
  assert.equal(labelSkill.getAttribute('aria-pressed'), pressed)
  assert(host.querySelector('.sfc-cap-grid--environment .ui-icon--folder'))
  await addLane()
  assert.equal(nodeCount(), 3)
  assert(dirty())
  await pick('dev')
  assert.equal(nodeCount(), 0)
  await addLane()
  await save()
  assert.equal(persisted.dev.flow_graph.nodes.length, 2)
  assert.equal(persisted.main.flow_graph.nodes.length, 1)
  assert(!dirty())
  await pick('main')
  assert.equal(nodeCount(), 3)
  assert(dirty())
  await save()
  assert.equal(persisted.main.flow_graph.nodes.length, 3)
  assert(!dirty())
  await pick('dev')
  ws.leave()
  await tick()
  await openCanvas()
  assert.equal(nodeCount(), 2)
  await pick('main')
  assert.equal(nodeCount(), 3)
  w.API.put = async () => { throw new Error('save failed') }
  await addLane()
  await save()
  assert(dirty())
  assert.equal(nodeCount(), 5)
  assert.equal(persisted.main.flow_graph.nodes.length, 3)
  w.API.put = saveCanvas
  await save()
  assert(!dirty())
  assert.equal(persisted.main.flow_graph.nodes.length, 5)
  sessionStorage.clear()
  w.API.get = apiGet
  w.API.post = apiPost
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
