<script>
let _cachedFlowMeta = null
let _pendingFlowMeta = null

function fetchFlowMetadataOnce() {
  if (_cachedFlowMeta) return Promise.resolve(_cachedFlowMeta)
  if (_pendingFlowMeta) return _pendingFlowMeta
  const api = globalThis && globalThis.API
  if (!api || typeof api.get !== 'function') return Promise.resolve(null)
  _pendingFlowMeta = api
    .get('/pipeline/flow-metadata')
    .then((data) => {
      if (data && typeof data === 'object') _cachedFlowMeta = data
      return _cachedFlowMeta
    })
    .catch(() => null)
    .finally(() => {
      _pendingFlowMeta = null
    })
  return _pendingFlowMeta
}
</script>

<script setup>
import AGIcon from './ui/AGIcon.vue'
import { computed, ref, onMounted, onBeforeUnmount } from 'vue'

const props = defineProps({
  modelValue: { type: Object, required: true },
  editing: { type: Boolean, default: false },
  fullscreen: { type: Boolean, default: false },
  showSave: { type: Boolean, default: false },
  saving: { type: Boolean, default: false },
  dirty: { type: Boolean, default: false },
  engineLabel: { type: Function, default: () => '' },
  roleColor: { type: Function, default: () => '#3b82f6' },
  roleLabel: { type: Function, default: (r) => r },
})

const emit = defineEmits([
  'update:modelValue',
  'save',
  'pick-main-engine',
  'pick-skill',
  'pick-soul',
])

// 首帧降级兜底；挂载后从 /api/pipeline/flow-metadata 权威覆盖（SSOT）
const TRIGGER_OPTIONS = ref([
  { value: 'issue_opened', label: '监听 Issue' },
  { value: 'issue_comment', label: '监听 Issue 评论' },
  { value: 'pull_request_opened', label: '监听 PR' },
  { value: 'note_hook_pr', label: '监听 PR 评论' },
  { value: 'pull_request_merged', label: 'PR 合并' },
  { value: 'a2a_message', label: '监听跨仓 A2A' },
  { value: 'manual', label: '手动触发' },
])

const AGENT_CAPABILITIES = ref([
  { id: 'workspace', label: '代码仓库', fields: [] },
])

const BUILTIN_SKILL_CHIPS = ref([])

const FLOW_ICONS = {
  issue_opened: 'inbox',
  issue_comment: 'message',
  pull_request_opened: 'pull-request',
  note_hook_pr: 'message',
  pull_request_merged: 'merge',
  a2a_message: 'link',
  manual: 'play',
  workspace: 'folder',
  'vcs-comment': 'message',
  'vcs-label': 'tag',
  'vcs-fetch-comments': 'inbox',
  'vcs-fetch-attachments': 'attachment',
  'vcs-create-branch': 'branch',
  'vcs-create-pr': 'pull-request',
  'vcs-merge-pr': 'merge',
  'vcs-create-issue': 'edit',
  'http-post': 'send',
  'register-deploy-url': 'globe',
  'manual-approval': 'hand',
  'a2a-send': 'link',
}

function flowIcon(item) {
  return FLOW_ICONS[item.value || item.id] || item.icon
}

const CONTEXT_KEY_OPTIONS = ref([
  { key: 'issue.title', label: 'Issue 标题' },
  { key: 'issue.body', label: 'Issue 正文' },
  { key: 'upstream.summary', label: '上游结论' },
])

onMounted(() => {
  fetchFlowMetadataOnce().then((meta) => {
    if (!meta) return
    if (Array.isArray(meta.triggers) && meta.triggers.length) {
      TRIGGER_OPTIONS.value = meta.triggers
    }
    if (Array.isArray(meta.agent_capabilities) && meta.agent_capabilities.length) {
      AGENT_CAPABILITIES.value = meta.agent_capabilities
    }
    if (Array.isArray(meta.builtin_skills) && meta.builtin_skills.length) {
      BUILTIN_SKILL_CHIPS.value = meta.builtin_skills.map((s) => ({
        id: s.id,
        label: s.label || s.id,
        icon: s.icon || 'bolt',
      }))
    }
    if (Array.isArray(meta.context_keys) && meta.context_keys.length) {
      CONTEXT_KEY_OPTIONS.value = meta.context_keys
    }
  })
})

const TRIGGER_W = 212
const TRIGGER_H = 96
const STEP_W = 276
const STEP_H = 340
const LAYOUT_PAD_X = 36
const LAYOUT_EDGE_GAP = 168
const LAYOUT_ROW_GAP = 64

const paletteOpen = ref(true)
const linkingFrom = ref(null)
const linkError = ref('')
const selectedEdgeId = ref(null)
const dragState = ref(null)
const panState = ref(null)
const zoom = ref(1)
const pan = ref({ x: 0, y: 0 })

function validateConnection(src, dst, edges) {
  if (!src || !dst) return { ok: false, reason: '节点不存在' }
  if (src.id === dst.id) return { ok: false, reason: '不能连接节点自身' }
  if (dst.kind === 'trigger') {
    return { ok: false, reason: '事件监听节点只能作为流程起点，不能作为连线目标' }
  }
  if ((edges || []).some((e) => e.from === src.id && e.to === dst.id)) {
    return { ok: false, reason: '这两个节点之间已存在连线' }
  }

  // 有向无环图检测：从 dst.id BFS 检查是否能回到 src.id
  const adj = {}
  for (const e of edges || []) {
    if (!adj[e.from]) adj[e.from] = []
    adj[e.from].push(e.to)
  }
  const seen = new Set([dst.id])
  const q = [dst.id]
  while (q.length) {
    const cur = q.shift()
    for (const nxt of adj[cur] || []) {
      if (nxt === src.id) {
        return { ok: false, reason: '不允许形成循环连线（工作流必须为无环图）' }
      }
      if (!seen.has(nxt)) {
        seen.add(nxt)
        q.push(nxt)
      }
    }
  }

  return { ok: true, reason: '' }
}

function canLinkTarget(node) {
  if (!props.editing || !linkingFrom.value || linkingFrom.value === node.id) return false
  const src = nodeMap.value[linkingFrom.value]
  return validateConnection(src, node, graph.value.edges).ok
}

const graph = computed(() => {
  const g = props.modelValue || {}
  return {
    version: g.version || 1,
    mode: 'flow',
    main_agent: g.main_agent || {
      name: '项目主 Agent',
      engine_runtime_ids: [],
      engine_runtime_uids: [],
      engine_selector: {},
      shared_skills: [],
    },
    nodes: Array.isArray(g.nodes) ? g.nodes : [],
    edges: Array.isArray(g.edges) ? g.edges : [],
  }
})

function cloneGraph() {
  return JSON.parse(JSON.stringify(graph.value))
}

function commitGraph(next) {
  emit('update:modelValue', next)
}

function triggerMeta(ev) {
  return TRIGGER_OPTIONS.value.find((o) => o.value === ev) || { value: ev, label: ev, icon: 'bolt' }
}

function nodeDims(node) {
  if (node.kind === 'trigger') return { w: TRIGGER_W, h: TRIGGER_H }
  return { w: STEP_W, h: STEP_H }
}

const canvasSize = computed(() => {
  let maxX = 1380
  let maxY = 720
  for (const n of graph.value.nodes) {
    const { w, h } = nodeDims(n)
    maxX = Math.max(maxX, (n.x || 0) + w + 200)
    maxY = Math.max(maxY, (n.y || 0) + h + 180)
  }
  return { width: maxX, height: maxY }
})

const nodeMap = computed(() => {
  const m = {}
  for (const n of graph.value.nodes) m[n.id] = n
  return m
})

const dragPreview = ref(null)
let dragRafId = 0

function nodePos(node) {
  const dp = dragPreview.value
  if (dp && node && dp.nodeId === node.id) {
    return { x: dp.x, y: dp.y }
  }
  return { x: (node && node.x) || 0, y: (node && node.y) || 0 }
}

function portOut(node) {
  const { w, h } = nodeDims(node)
  const pos = nodePos(node)
  return { x: pos.x + w, y: pos.y + h / 2 }
}

function portIn(node) {
  const { h } = nodeDims(node)
  const pos = nodePos(node)
  return { x: pos.x, y: pos.y + h / 2 }
}

const renderedEdges = computed(() => {
  const map = nodeMap.value
  return graph.value.edges
    .map((e) => {
      const src = map[e.from]
      const dst = map[e.to]
      if (!src || !dst) return null
      const p1 = portOut(src)
      const p2 = portIn(dst)
      const dx = Math.max(60, Math.abs(p2.x - p1.x) * 0.48)
      const d = `M ${p1.x} ${p1.y} C ${p1.x + dx} ${p1.y}, ${p2.x - dx} ${p2.y}, ${p2.x} ${p2.y}`
      const isDecide = e.route_mode === 'agent_decide'
      const condText = isDecide ? String(e.condition || '').trim() : ''
      const pillText = condText
        ? (condText.length > 10 ? condText.slice(0, 10) + '…' : condText)
        : isDecide
        ? `决策·${(e.pass_context || []).length}`
        : `上下文·${(e.pass_context || []).length}`
      const pillW = Math.max(76, Math.min(148, pillText.length * 11 + 20))
      return {
        ...e,
        d,
        mx: (p1.x + p2.x) / 2,
        my: (p1.y + p2.y) / 2,
        isDecide,
        pillText,
        pillW,
        ctxCount: (e.pass_context || []).length,
      }
    })
    .filter(Boolean)
})

const selectedEdge = computed(() =>
  graph.value.edges.find((e) => e.id === selectedEdgeId.value) || null
)

function addTriggerContextKeys(set, eventType) {
  const ev = String(eventType || '')
  if (ev === 'a2a_message') {
    set.add('a2a.source_repo')
    set.add('a2a.topic')
    set.add('a2a.summary')
    set.add('a2a.payload')
    return
  }
  if (ev.startsWith('pull_request') || ev === 'note_hook_pr') {
    set.add('pr.diff')
    set.add('issue.title')
    set.add('issue.body')
    return
  }
  set.add('issue.title')
  set.add('issue.body')
}

function allowedContextKeysForEdge(edge, nodes, edges) {
  const allowed = new Set(['repo.metadata'])
  if (!edge) return allowed
  const byId = {}
  const incoming = {}
  for (const n of nodes || []) {
    byId[n.id] = n
    incoming[n.id] = []
  }
  for (const e of edges || []) {
    if (incoming[e.to]) incoming[e.to].push(e.from)
  }
  const src = byId[edge.from]
  if (!src) return new Set(CONTEXT_KEY_OPTIONS.value.map((o) => o.key))

  if (src.kind === 'trigger') {
    addTriggerContextKeys(allowed, src.event_type || src.event)
    return allowed
  }

  // 上游为 agent_step：可传递上游结论与产物，并沿上游链路反推真实可达的事件/祖先上下文
  allowed.add('upstream.summary')
  allowed.add('upstream.artifacts')

  const visited = new Set([src.id])
  const queue = [src.id]
  let hasEarlierAgentStep = false
  let hasPrSkill = nodeSkills(src).includes('vcs-create-pr')
  const foundTriggers = []

  while (queue.length) {
    const cur = queue.shift()
    for (const prevId of incoming[cur] || []) {
      if (visited.has(prevId)) continue
      visited.add(prevId)
      const prevNode = byId[prevId]
      if (!prevNode) continue
      if (prevNode.kind === 'trigger') {
        foundTriggers.push(prevNode)
      } else if (prevNode.kind === 'agent_step') {
        hasEarlierAgentStep = true
        if (nodeSkills(prevNode).includes('vcs-create-pr')) {
          hasPrSkill = true
        }
        queue.push(prevId)
      }
    }
  }

  if (hasEarlierAgentStep) {
    allowed.add('upstream.ancestors')
  }
  for (const tr of foundTriggers) {
    addTriggerContextKeys(allowed, tr.event_type || tr.event)
  }
  if (hasPrSkill) {
    allowed.add('pr.diff')
  }
  return allowed
}

const selectedEdgeContextOptions = computed(() => {
  const edge = selectedEdge.value
  if (!edge) return []
  const allowed = allowedContextKeysForEdge(edge, graph.value.nodes, graph.value.edges)
  const selected = new Set(edge.pass_context || [])
  return CONTEXT_KEY_OPTIONS.value.filter((opt) => allowed.has(opt.key) || selected.has(opt.key)).map(
    (opt) => ({
      ...opt,
      stale: !allowed.has(opt.key),
    })
  )
})

function nextRowY(nodes) {
  if (!nodes.length) return 44
  let bottom = 0
  for (const n of nodes) {
    const { h } = nodeDims(n)
    bottom = Math.max(bottom, (n.y || 0) + h)
  }
  return bottom + 48
}

function uid(prefix) {
  return `${prefix}_${Date.now().toString(36).slice(-4)}_${Math.random().toString(36).slice(2, 5)}`
}

function addTriggerNode(preferredEvent) {
  const next = cloneGraph()
  const triggers = next.nodes.filter((n) => n.kind === 'trigger')
  const used = new Set(triggers.map((n) => n.event_type))
  const pick =
    (preferredEvent && TRIGGER_OPTIONS.value.find((o) => o.value === preferredEvent)) ||
    TRIGGER_OPTIONS.value.find((o) => !used.has(o.value)) ||
    TRIGGER_OPTIONS.value[0]
  next.nodes.push({
    id: uid(`trigger_${pick.value}`),
    kind: 'trigger',
    event_type: pick.value,
    label: pick.label,
    x: 40,
    y: triggers.length ? nextRowY(triggers) : 48,
  })
  commitGraph(next)
}

function addAgentStepNode(customLabel = '') {
  const next = cloneGraph()
  const steps = next.nodes.filter((n) => n.kind === 'agent_step')
  next.nodes.push({
    id: uid('agent'),
    kind: 'agent_step',
    label: customLabel || `项目主 Agent ${steps.length + 1}`,
    custom_prompt: '',
    capabilities: ['workspace'],
    needs_workspace: true,
    skills: [],
    enabled: true,
    skill: '',
    skill_id: 0,
    skill_display_name: '',
    soul: '',
    soul_name: '',
    inherit_main_engine: true,
    engine_runtime_ids: [],
    engine_runtime_uids: [],
    engine_selector: {},
    context_mode: 'structured',
    x: LAYOUT_PAD_X + TRIGGER_W + LAYOUT_EDGE_GAP + (steps.length % 3) * (STEP_W + LAYOUT_EDGE_GAP),
    y: 48 + Math.floor(steps.length / 3) * (STEP_H + LAYOUT_ROW_GAP),
  })
  commitGraph(next)
}

function addNewLane() {
  const next = cloneGraph()
  const baseY = nextRowY(next.nodes)
  const existingEvents = new Set(
    next.nodes.filter((n) => n.kind === 'trigger').map((n) => n.event_type)
  )
  const pickTrigger =
    TRIGGER_OPTIONS.value.find((o) => !existingEvents.has(o.value)) || TRIGGER_OPTIONS.value[1]
  const isPr = pickTrigger.value.startsWith('pull_request') || pickTrigger.value === 'note_hook_pr'
  const trigId = uid('trigger')
  const stepId = uid('agent')

  next.nodes.push(
    {
      id: trigId,
      kind: 'trigger',
      event_type: pickTrigger.value,
      label: pickTrigger.label,
      x: LAYOUT_PAD_X,
      y: baseY + Math.round((STEP_H - TRIGGER_H) / 2),
    },
    {
      id: stepId,
      kind: 'agent_step',
      label: isPr ? 'PR 审查 Agent' : '项目主 Agent',
      custom_prompt: '',
      capabilities: ['workspace'],
      needs_workspace: true,
      skills: isPr ? ['vcs-comment'] : ['vcs-create-branch', 'vcs-create-pr', 'vcs-comment'],
      enabled: true,
      skill: '',
      skill_id: 0,
      skill_display_name: '',
      soul: '',
      soul_name: '',
      inherit_main_engine: true,
      engine_runtime_ids: [],
      engine_runtime_uids: [],
      engine_selector: {},
      context_mode: 'structured',
      x: LAYOUT_PAD_X + TRIGGER_W + LAYOUT_EDGE_GAP,
      y: baseY,
    }
  )

  next.edges.push({
    id: uid('e'),
    from: trigId,
    to: stepId,
    pass_context: defaultContextForSource({ kind: 'trigger', event_type: pickTrigger.value }),
    label: '上下文',
  })
  commitGraph(next)
}

function removeNode(nodeId) {
  const next = cloneGraph()
  next.nodes = next.nodes.filter((n) => n.id !== nodeId)
  next.edges = next.edges.filter((e) => e.from !== nodeId && e.to !== nodeId)
  if (linkingFrom.value === nodeId) linkingFrom.value = null
  commitGraph(next)
}

function pruneInvalidEdges(next) {
  const byId = {}
  for (const n of next.nodes) byId[n.id] = n
  const kept = []
  const droppedReasons = []
  for (const e of next.edges) {
    const src = byId[e.from]
    const dst = byId[e.to]
    if (!src || !dst) continue
    const chk = validateConnection(src, dst, kept)
    if (chk.ok) kept.push(e)
    else droppedReasons.push(chk.reason)
  }
  next.edges = kept
  if (droppedReasons.length) {
    linkError.value = `已自动移除不兼容的连线：${droppedReasons[0]}`
  }
}

function updateTriggerType(nodeId, eventType) {
  const next = cloneGraph()
  const node = next.nodes.find((n) => n.id === nodeId)
  if (!node) return
  const previousDefaults = defaultContextForSource(node)
  node.event_type = eventType
  node.label = triggerMeta(eventType).label
  pruneInvalidEdges(next)
  for (const e of next.edges) {
    const allowed = allowedContextKeysForEdge(e, next.nodes, next.edges)
    const keys = e.pass_context || []
    const filtered = keys.filter((k) => allowed.has(k))
    const usesDefaults = keys.length === previousDefaults.length && previousDefaults.every(k => keys.includes(k))
    if (e.from === nodeId && (usesDefaults || !filtered.length)) {
      e.pass_context = defaultContextForSource(node)
    } else if (e.from === nodeId && filtered.length < keys.length && filtered.every(k => k === 'repo.metadata')) {
      e.pass_context = [...new Set([...defaultContextForSource(node), ...filtered])]
    } else if (filtered.length !== keys.length) {
      e.pass_context = filtered
    }
  }
  commitGraph(next)
}

function nodeCapabilities(node) {
  if (Array.isArray(node.capabilities)) return node.capabilities
  return node.needs_workspace ? ['workspace'] : []
}

function nodeSkills(node) {
  return Array.isArray(node.skills) ? node.skills : []
}

function toggleNodeSkill(nodeId, skillId) {
  const next = cloneGraph()
  const node = next.nodes.find((n) => n.id === nodeId)
  if (!node) return
  const list = Array.isArray(node.skills) ? [...node.skills] : []
  const idx = list.indexOf(skillId)
  if (idx >= 0) {
    list.splice(idx, 1)
  } else {
    list.push(skillId)
  }
  node.skills = list
  commitGraph(next)
}

function toggleNodeCapability(nodeId, capId) {
  const next = cloneGraph()
  const node = next.nodes.find((n) => n.id === nodeId)
  if (!node) return
  const cur = new Set(nodeCapabilities(node))
  if (cur.has(capId)) cur.delete(capId)
  else cur.add(capId)
  node.capabilities = Array.from(cur)
  node.needs_workspace = cur.has('workspace')
  commitGraph(next)
}

function updateStepField(nodeId, field, value) {
  const next = cloneGraph()
  const node = next.nodes.find((n) => n.id === nodeId)
  if (!node) return
  node[field] = value
  commitGraph(next)
}

function toggleNodeEnabled(nodeId) {
  const next = cloneGraph()
  const node = next.nodes.find((n) => n.id === nodeId)
  if (!node) return
  node.enabled = node.enabled === false ? true : false
  commitGraph(next)
}

function startLink(nodeId) {
  if (!props.editing) return
  linkError.value = ''
  linkingFrom.value = linkingFrom.value === nodeId ? null : nodeId
}

function defaultContextForSource(src) {
  if (!src) return ['issue.title', 'issue.body']
  if (src.kind === 'trigger') {
    const ev = String(src.event_type || src.event || '')
    if (ev === 'a2a_message') {
      return ['a2a.source_repo', 'a2a.topic', 'a2a.summary', 'a2a.payload']
    }
    if (ev.startsWith('pull_request') || ev === 'note_hook_pr') {
      return ['pr.diff', 'repo.metadata']
    }
    return ['issue.title', 'issue.body']
  }
  return ['upstream.summary', 'upstream.artifacts']
}

function completeLink(targetId) {
  if (!props.editing || !linkingFrom.value || linkingFrom.value === targetId) return
  const src = nodeMap.value[linkingFrom.value]
  const dst = nodeMap.value[targetId]
  const chk = validateConnection(src, dst, graph.value.edges)
  if (!chk.ok) {
    linkError.value = chk.reason
    return
  }
  linkError.value = ''
  const next = cloneGraph()
  const newId = uid('e')
  next.edges.push({
    id: newId,
    from: linkingFrom.value,
    to: targetId,
    pass_context: defaultContextForSource(src),
    route_mode: 'always',
    condition: '',
    label: '上下文',
  })
  selectedEdgeId.value = newId
  commitGraph(next)
  linkingFrom.value = null
}

function selectEdge(edgeId) {
  if (!props.editing) return
  selectedEdgeId.value = selectedEdgeId.value === edgeId ? null : edgeId
}

function updateEdgeField(edgeId, field, value) {
  const next = cloneGraph()
  const edge = next.edges.find((e) => e.id === edgeId)
  if (!edge) return
  edge[field] = value
  if (field === 'route_mode' && value !== 'agent_decide') {
    edge.condition = ''
  }
  commitGraph(next)
}

function toggleEdgeContextKey(edgeId, key) {
  const next = cloneGraph()
  const edge = next.edges.find((e) => e.id === edgeId)
  if (!edge) return
  const cur = new Set(edge.pass_context || [])
  if (cur.has(key)) cur.delete(key)
  else cur.add(key)
  edge.pass_context = Array.from(cur)
  commitGraph(next)
}

function deleteEdge(edgeId) {
  const next = cloneGraph()
  next.edges = next.edges.filter((e) => e.id !== edgeId)
  if (selectedEdgeId.value === edgeId) selectedEdgeId.value = null
  commitGraph(next)
}

function autoLayout() {
  const next = cloneGraph()
  const adjUndir = {}
  const adjDir = {}
  for (const n of next.nodes) {
    adjUndir[n.id] = []
    adjDir[n.id] = []
  }
  for (const e of next.edges) {
    if (adjDir[e.from] && adjUndir[e.to]) {
      adjDir[e.from].push(e.to)
      adjUndir[e.from].push(e.to)
      adjUndir[e.to].push(e.from)
    }
  }
  const visited = new Set()
  const lanes = []
  for (const n of next.nodes) {
    if (visited.has(n.id)) continue
    const comp = []
    const q = [n.id]
    visited.add(n.id)
    while (q.length) {
      const u = q.shift()
      comp.push(u)
      for (const v of adjUndir[u] || []) {
        if (!visited.has(v)) {
          visited.add(v)
          q.push(v)
        }
      }
    }
    lanes.push(comp)
  }

  const byId = {}
  for (const n of next.nodes) byId[n.id] = n

  let cursorY = 36
  for (const comp of lanes) {
    const compSet = new Set(comp)
    const layer = {}
    const localIndeg = {}
    for (const id of comp) localIndeg[id] = 0
    for (const e of next.edges) {
      if (compSet.has(e.from) && compSet.has(e.to)) localIndeg[e.to] += 1
    }
    const q = []
    for (const id of comp) {
      if (byId[id].kind === 'trigger' || localIndeg[id] === 0) {
        layer[id] = byId[id].kind === 'trigger' ? 0 : 1
        q.push(id)
      }
    }
    while (q.length) {
      const u = q.shift()
      for (const v of adjDir[u] || []) {
        if (!compSet.has(v)) continue
        layer[v] = Math.max(layer[v] || 0, (layer[u] || 0) + 1)
        localIndeg[v] -= 1
        if (localIndeg[v] <= 0) q.push(v)
      }
    }
    const byLayer = {}
    let maxRows = 1
    for (const id of comp) {
      const lv = layer[id] !== undefined ? layer[id] : 1
      if (!byLayer[lv]) byLayer[lv] = []
      byLayer[lv].push(byId[id])
      maxRows = Math.max(maxRows, byLayer[lv].length)
    }
    const rowStep = STEP_H + LAYOUT_ROW_GAP
    const triggerOffsetY = Math.round((STEP_H - TRIGGER_H) / 2)
    for (const lvKey of Object.keys(byLayer)) {
      const lv = Number(lvKey)
      const list = byLayer[lv]
      list.forEach((n, idx) => {
        n.x =
          lv === 0
            ? LAYOUT_PAD_X
            : LAYOUT_PAD_X + TRIGGER_W + LAYOUT_EDGE_GAP + (lv - 1) * (STEP_W + LAYOUT_EDGE_GAP)
        n.y = cursorY + idx * rowStep + (n.kind === 'trigger' ? triggerOffsetY : 0)
      })
    }
    cursorY += maxRows * rowStep + 28
  }
  pan.value = { x: 0, y: 0 }
  commitGraph(next)
}

const MIN_ZOOM = 0.3
const MAX_ZOOM = 2.0

function clampZoom(v) {
  return Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, Math.round(v * 100) / 100))
}

function zoomIn() {
  zoom.value = clampZoom(zoom.value + 0.1)
}
function zoomOut() {
  zoom.value = clampZoom(zoom.value - 0.1)
}
function resetView() {
  zoom.value = 1
  pan.value = { x: 0, y: 0 }
}

function onStageWheel(ev) {
  const modified = ev.ctrlKey || ev.metaKey
  if (!ev.deltaY || (!modified && (ev.shiftKey || Math.abs(ev.deltaX) > Math.abs(ev.deltaY)))) return
  const textarea = ev.target?.closest?.('textarea')
  if (!modified && textarea && textarea.scrollHeight > textarea.clientHeight) return

  const oldZoom = zoom.value || 1
  const factor = ev.deltaY < 0 ? 1.1 : 1 / 1.1
  const nextZoom = clampZoom(oldZoom * factor)
  if (modified || nextZoom !== oldZoom) ev.preventDefault()
  if (nextZoom === oldZoom) return

  const el = ev.currentTarget
  if (el && el.getBoundingClientRect) {
    const rect = el.getBoundingClientRect()
    const cursorX = ev.clientX - rect.left + el.scrollLeft
    const cursorY = ev.clientY - rect.top + el.scrollTop
    const worldX = (cursorX - pan.value.x) / oldZoom
    const worldY = (cursorY - pan.value.y) / oldZoom
    zoom.value = nextZoom
    pan.value = {
      x: Math.round(cursorX - worldX * nextZoom),
      y: Math.round(cursorY - worldY * nextZoom),
    }
  } else {
    zoom.value = nextZoom
  }
}

function onStagePointerDown(ev) {
  if (ev.target.closest('.sfc-node, .sfc-edge-g, button, input, select, textarea')) return
  linkingFrom.value = null
  selectedEdgeId.value = null
  panState.value = {
    startX: ev.clientX,
    startY: ev.clientY,
    origX: pan.value.x,
    origY: pan.value.y,
  }
  window.addEventListener('pointermove', onPointerMove)
  window.addEventListener('pointerup', onPointerUp)
}

function onNodePointerDown(ev, node) {
  if (!props.editing) return
  if (ev.target.closest('button, input, select, textarea, .sfc-port')) return
  if (linkingFrom.value && linkingFrom.value !== node.id && node.kind !== 'trigger') {
    completeLink(node.id)
    return
  }
  dragState.value = {
    nodeId: node.id,
    startX: ev.clientX,
    startY: ev.clientY,
    origX: node.x || 0,
    origY: node.y || 0,
  }
  window.addEventListener('pointermove', onPointerMove)
  window.addEventListener('pointerup', onPointerUp)
}

function onPointerMove(ev) {
  if (panState.value) {
    const st = panState.value
    pan.value = {
      x: Math.round(st.origX + (ev.clientX - st.startX)),
      y: Math.round(st.origY + (ev.clientY - st.startY)),
    }
    return
  }
  if (!dragState.value) return
  const st = dragState.value
  const scale = zoom.value || 1
  const nx = Math.max(16, Math.round(st.origX + (ev.clientX - st.startX) / scale))
  const ny = Math.max(16, Math.round(st.origY + (ev.clientY - st.startY) / scale))
  st.latestX = nx
  st.latestY = ny
  if (!dragRafId) {
    dragRafId = window.requestAnimationFrame(() => {
      dragRafId = 0
      if (!dragState.value) return
      dragPreview.value = {
        nodeId: dragState.value.nodeId,
        x: dragState.value.latestX,
        y: dragState.value.latestY,
      }
    })
  }
}

function onPointerUp() {
  if (dragRafId) {
    window.cancelAnimationFrame(dragRafId)
    dragRafId = 0
  }
  const st = dragState.value
  dragState.value = null
  panState.value = null
  dragPreview.value = null
  window.removeEventListener('pointermove', onPointerMove)
  window.removeEventListener('pointerup', onPointerUp)
  if (st && (st.latestX !== undefined || st.latestY !== undefined)) {
    const next = cloneGraph()
    const target = next.nodes.find((n) => n.id === st.nodeId)
    if (target) {
      target.x = st.latestX !== undefined ? st.latestX : st.origX
      target.y = st.latestY !== undefined ? st.latestY : st.origY
      commitGraph(next)
    }
  }
}

onBeforeUnmount(() => {
  if (dragRafId) {
    window.cancelAnimationFrame(dragRafId)
    dragRafId = 0
  }
  window.removeEventListener('pointermove', onPointerMove)
  window.removeEventListener('pointerup', onPointerUp)
})
</script>

<template>
  <div class="sfc-wrap" :class="{ 'is-fullscreen': fullscreen }">
    <!-- 顶部 Flow 工具栏 -->
    <div class="sfc-mainbar">
      <div class="sfc-main-left">
        <button
          v-if="editing"
          type="button"
          class="sfc-btn"
          @click="paletteOpen = !paletteOpen"
        >
          {{ paletteOpen ? '◧ 收起模块库' : '◧ 模块库' }}
        </button>
        <span class="sfc-main-dot"></span>
        <span class="sfc-main-title">{{ graph.main_agent.name || '项目主 Agent' }}</span>
        <span class="sfc-main-badge">{{ engineLabel(graph.main_agent) || '自动调度' }}</span>
        <button
          v-if="editing"
          type="button"
          class="sfc-btn"
          @click="emit('pick-main-engine')"
        >
          主引擎
        </button>
      </div>

      <div class="sfc-main-actions">
        <template v-if="editing">
          <button type="button" class="sfc-btn sfc-btn-lane" @click="addNewLane()">
            + 新建工作流
          </button>
          <slot name="workflow-actions" />
          <button type="button" class="sfc-btn" @click="autoLayout()">自动排布</button>
        </template>

        <div class="sfc-zoom-group">
          <button type="button" class="sfc-zoom-btn" title="缩小" @click="zoomOut">−</button>
          <button type="button" class="sfc-zoom-val" title="重置视图" @click="resetView">
            {{ Math.round(zoom * 100) }}%
          </button>
          <button type="button" class="sfc-zoom-btn" title="放大" @click="zoomIn">+</button>
        </div>

        <button
          v-if="showSave"
          type="button"
          class="sfc-btn sfc-btn-save"
          :disabled="saving"
          @click="emit('save')"
        >
          <span v-if="dirty" class="sfc-dirty-dot"></span>
          {{ saving ? '保存中...' : '保存画布' }}
        </button>
      </div>
    </div>

    <!-- 选中连线的路由与上下文配置条 -->
    <div v-if="editing && selectedEdge" class="sfc-edgebar">
      <template v-if="nodeMap[selectedEdge.from]?.kind === 'agent_step'">
        <span class="sfc-edgebar-lbl">触发：</span>
        <select
          class="sfc-select sfc-edge-sel"
          :value="selectedEdge.route_mode || 'always'"
          @change="updateEdgeField(selectedEdge.id, 'route_mode', $event.target.value)"
        >
          <option value="always">自动流转</option>
          <option value="agent_decide"> Agent 决策</option>
        </select>
        <input
          v-if="selectedEdge.route_mode === 'agent_decide'"
          class="sfc-input-sm sfc-edge-cond"
          :value="selectedEdge.condition || ''"
          placeholder="分支条件（如：发现安全漏洞时）"
          @input="updateEdgeField(selectedEdge.id, 'condition', $event.target.value)"
        />
      </template>
      <span class="sfc-edgebar-lbl">上下文：</span>
      <label
        v-for="opt in selectedEdgeContextOptions"
        :key="opt.key"
        class="sfc-ctx-chip"
        :class="{
          active: (selectedEdge.pass_context || []).includes(opt.key),
          'is-stale': opt.stale,
        }"
        :title="opt.stale ? '当前上游线路不会产生此字段，点击可取消勾选' : opt.key"
      >
        <input
          type="checkbox"
          :checked="(selectedEdge.pass_context || []).includes(opt.key)"
          @change="toggleEdgeContextKey(selectedEdge.id, opt.key)"
        />
        {{ opt.label }}<span v-if="opt.stale" class="sfc-ctx-stale-tag">（当前线路无此项）</span>
      </label>
      <button
        type="button"
        class="sfc-btn sfc-btn-danger"
        @click="deleteEdge(selectedEdge.id)"
      >
        删除连线
      </button>
    </div>

    <!-- 连线提示条与拦截原因 -->
    <div v-if="editing && linkError" class="sfc-linkbar is-error">
      <span><AGIcon name="warning" /> {{ linkError }}</span>
      <button type="button" class="sfc-icon-btn" @click="linkError = ''">✕</button>
    </div>
    <div v-else-if="editing && linkingFrom" class="sfc-linkbar">
      正在连线：仅高亮显示的节点可合法连接，点击目标节点建立连接，点击空白处取消
    </div>

    <!-- 主体：左侧可插拔模块库 + 右侧交互画布 -->
    <div class="sfc-body">
      <aside v-if="editing && paletteOpen" class="sfc-palette">
        <div class="sfc-pal-sec">
          <div class="sfc-pal-title">事件监听</div>
          <div class="sfc-pal-grid">
            <button
              v-for="tr in TRIGGER_OPTIONS"
              :key="tr.value"
              type="button"
              class="sfc-pal-item is-trigger"
              @click="addTriggerNode(tr.value)"
            >
              <AGIcon :name="flowIcon(tr)" />
              <span>{{ tr.label }}</span>
            </button>
          </div>
        </div>

        <div class="sfc-pal-sec">
          <div class="sfc-pal-title">核心 Agent</div>
          <div class="sfc-pal-grid">
            <button
              type="button"
              class="sfc-pal-item is-agent"
              @click="addAgentStepNode('项目主 Agent')"
            >
              <AGIcon name="agent" />
              <span>主 Agent 节点</span>
            </button>
          </div>
        </div>
      </aside>

      <!-- Flow 交互画布 -->
      <div
        class="sfc-stage-scroll"
        :class="{ 'is-panning': !!panState }"
        @pointerdown="onStagePointerDown"
        @wheel="onStageWheel"
      >
        <div
          class="sfc-viewport"
          :style="{
            transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom})`,
            transformOrigin: '0 0',
          }"
        >
          <div
            class="sfc-stage"
            :style="{ width: canvasSize.width + 'px', height: canvasSize.height + 'px' }"
          >
            <!-- SVG 贝塞尔连线层 -->
            <svg class="sfc-svg" :width="canvasSize.width" :height="canvasSize.height">
              <defs>
                <marker
                  id="sfc-arrow"
                  markerWidth="10"
                  markerHeight="8"
                  refX="8"
                  refY="4"
                  orient="auto"
                >
                  <path d="M0,0 L10,4 L0,8 z" fill="currentColor" />
                </marker>
              </defs>
              <g
                v-for="edge in renderedEdges"
                :key="edge.id"
                class="sfc-edge-g"
                :class="{
                  selected: selectedEdgeId === edge.id,
                  editable: editing,
                  'is-decide': edge.isDecide,
                }"
                @click.stop="selectEdge(edge.id)"
              >
                <path :d="edge.d" class="sfc-edge-hit" />
                <path :d="edge.d" class="sfc-edge-line" marker-end="url(#sfc-arrow)" />
                <g :transform="`translate(${edge.mx}, ${edge.my})`">
                  <rect
                    :x="-edge.pillW / 2"
                    y="-11"
                    :width="edge.pillW"
                    height="22"
                    rx="11"
                    class="sfc-edge-pill"
                  />
                  <text x="0" y="4" text-anchor="middle" class="sfc-edge-txt">
                    {{ edge.pillText }}
                  </text>
                </g>
              </g>
            </svg>

            <!-- HTML 节点层 -->
            <div
              v-for="node in graph.nodes"
              :key="node.id"
              class="sfc-node"
              :class="[
                node.kind === 'trigger' ? 'is-trigger' : 'is-step',
                {
                  'is-off': node.enabled === false,
                  'is-linking': linkingFrom === node.id,
                  'can-link-target': canLinkTarget(node),
                  'is-link-blocked':
                    editing && linkingFrom && linkingFrom !== node.id && !canLinkTarget(node),
                },
              ]"
              :style="{
                left: nodePos(node).x + 'px',
                top: nodePos(node).y + 'px',
                width: nodeDims(node).w + 'px',
              }"
              @pointerdown="onNodePointerDown($event, node)"
            >
              <!-- 左侧输入端口 -->
              <button
                v-if="node.kind !== 'trigger'"
                type="button"
                class="sfc-port sfc-port-in"
                :class="{ 'is-ready': canLinkTarget(node) }"
                title="连接输入"
                @click.stop="completeLink(node.id)"
              ></button>

              <!-- 1. 事件监听节点 -->
              <template v-if="node.kind === 'trigger'">
                <div class="sfc-node-bar sfc-bar-trigger"></div>
                <div class="sfc-node-head">
                  <span class="sfc-node-icon"><AGIcon :name="flowIcon(triggerMeta(node.event_type))" /></span>
                  <select
                    v-if="editing"
                    class="sfc-select"
                    :value="node.event_type"
                    @change="updateTriggerType(node.id, $event.target.value)"
                  >
                    <option v-for="o in TRIGGER_OPTIONS" :key="o.value" :value="o.value">
                      {{ o.label }}
                    </option>
                  </select>
                  <span v-else class="sfc-node-title">
                    {{ node.label || triggerMeta(node.event_type).label }}
                  </span>
                  <button
                    v-if="editing"
                    type="button"
                    class="sfc-icon-btn"
                    title="删除"
                    @click.stop="removeNode(node.id)"
                  >
                    ✕
                  </button>
                </div>
                <div class="sfc-trigger-sub">{{ node.event_type }}</div>
              </template>

              <!-- 2. 项目主 Agent 节点 -->
              <template v-else>
                <div class="sfc-node-bar sfc-bar-agent"></div>
                <div class="sfc-node-head">
                  <span class="sfc-node-icon"><AGIcon name="agent" /></span>
                  <input
                    v-if="editing"
                    class="sfc-title-input"
                    :value="node.label"
                    placeholder="主 Agent 名称"
                    @input="updateStepField(node.id, 'label', $event.target.value)"
                  />
                  <span v-else class="sfc-node-title">{{ node.label || '项目主 Agent' }}</span>
                  <span
                    v-if="node.soul"
                    class="sfc-soul-tag"
                    @click.stop="editing && emit('pick-soul', node)"
                  >
                    Soul
                  </span>
                  <button
                    v-if="editing"
                    type="button"
                    class="sfc-icon-btn"
                    :title="node.enabled === false ? '启用' : '停用'"
                    @click.stop="toggleNodeEnabled(node.id)"
                  >
                    <AGIcon :name="node.enabled === false ? 'check' : 'pause'" />
                  </button>
                  <button
                    v-if="editing"
                    type="button"
                    class="sfc-icon-btn"
                    title="删除"
                    @click.stop="removeNode(node.id)"
                  >
                    ✕
                  </button>
                </div>

                <div class="sfc-row sfc-row-col">
                  <span class="sfc-lbl">自定义提示词</span>
                  <textarea
                    v-if="editing"
                    class="sfc-textarea"
                    rows="2"
                    :value="node.custom_prompt || ''"
                    placeholder="输入该主 Agent 的任务要求或角色提示词..."
                    @input="updateStepField(node.id, 'custom_prompt', $event.target.value)"
                  ></textarea>
                  <span v-else class="sfc-val sfc-muted">
                    {{ node.custom_prompt || '默认' }}
                  </span>
                </div>

                <div class="sfc-row">
                  <span class="sfc-lbl">技能</span>
                  <button
                    v-if="editing"
                    type="button"
                    class="sfc-chip-btn"
                    @click.stop="emit('pick-skill', node)"
                  >
                    {{ node.skill_display_name || node.skill || (node.soul ? 'Soul' : '选择技能') }}
                  </button>
                  <span v-else class="sfc-val">
                    {{ node.skill_display_name || node.skill || (node.soul ? 'Soul' : '未配置') }}
                  </span>
                </div>

                <div class="sfc-row sfc-row-col">
                  <span class="sfc-lbl">运行环境</span>
                  <div class="sfc-cap-grid sfc-cap-grid--environment">
                    <button
                      v-for="cap in AGENT_CAPABILITIES"
                      :key="cap.id"
                      type="button"
                      class="sfc-cap-chip"
                      :class="{ active: nodeCapabilities(node).includes(cap.id) }"
                      :aria-pressed="nodeCapabilities(node).includes(cap.id)"
                      :title="cap.label"
                      :disabled="!editing"
                      @click.stop="editing && toggleNodeCapability(node.id, cap.id)"
                    >
                      <AGIcon :name="flowIcon(cap)" />
                      <span>{{ cap.label }}</span>
                    </button>
                  </div>
                </div>

                <div class="sfc-row sfc-row-col">
                  <span class="sfc-lbl">能力 Skill</span>
                  <div class="sfc-cap-grid sfc-cap-grid--skills">
                    <button
                      v-for="sk in BUILTIN_SKILL_CHIPS"
                      :key="sk.id"
                      type="button"
                      class="sfc-cap-chip"
                      :class="{ active: nodeSkills(node).includes(sk.id) }"
                      :aria-pressed="nodeSkills(node).includes(sk.id)"
                      :title="sk.label"
                      :disabled="!editing"
                      @click.stop="editing && toggleNodeSkill(node.id, sk.id)"
                    >
                      <AGIcon :name="flowIcon(sk)" />
                      <span>{{ sk.label }}</span>
                    </button>
                  </div>
                </div>
              </template>

              <!-- 右侧输出端口 -->
              <button
                type="button"
                class="sfc-port sfc-port-out"
                :class="{ 'is-active': linkingFrom === node.id }"
                title="点击后选择下游节点建立连线"
                @click.stop="startLink(node.id)"
              ></button>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.sfc-wrap {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.sfc-wrap.is-fullscreen {
  height: calc(100vh - 116px);
  min-height: 620px;
}
.sfc-mainbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  padding: 8px 12px;
  border-radius: 10px;
  border: 1px solid var(--c-border);
  background: var(--c-bg-elevated);
}
.sfc-main-left {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.sfc-main-dot {
  width: 9px;
  height: 9px;
  border-radius: 50%;
  background: #22c55e;
  box-shadow: 0 0 0 3px rgba(34, 197, 94, 0.18);
}
.sfc-main-title {
  font-weight: 600;
  font-size: 13px;
}
.sfc-main-badge {
  font-size: 12px;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--c-accent-soft);
  color: var(--c-accent);
}
.sfc-main-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
:slotted(.sfc-btn),
.sfc-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 5px 10px;
  border-radius: 7px;
  border: 1px solid var(--c-border);
  background: var(--c-bg-elevated);
  color: var(--c-text);
  font-size: 12px;
  cursor: pointer;
}
.sfc-btn-lane {
  border-color: rgba(139, 92, 246, 0.45);
  color: #6d28d9;
  background: rgba(139, 92, 246, 0.09);
}
.sfc-btn-save {
  border-color: var(--c-accent);
  background: var(--c-accent);
  color: #fff;
  font-weight: 600;
}
.sfc-btn-save:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}
.sfc-dirty-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #fde047;
}
.sfc-btn-danger {
  border-color: rgba(239, 68, 68, 0.4);
  color: #dc2626;
  background: rgba(239, 68, 68, 0.06);
}
.sfc-zoom-group {
  display: inline-flex;
  align-items: center;
  border: 1px solid var(--c-border);
  border-radius: 7px;
  overflow: hidden;
  background: var(--c-bg-elevated);
}
.sfc-zoom-btn,
.sfc-zoom-val {
  border: none;
  background: transparent;
  color: var(--c-text);
  font-size: 12px;
  padding: 4px 7px;
  cursor: pointer;
}
.sfc-zoom-val {
  min-width: 44px;
  border-left: 1px solid var(--c-border);
  border-right: 1px solid var(--c-border);
}
.sfc-edgebar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 7px 12px;
  border-radius: 8px;
  border: 1px dashed rgba(59, 130, 246, 0.45);
  background: rgba(59, 130, 246, 0.05);
  font-size: 12px;
}
.sfc-linkbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 6px 12px;
  border-radius: 8px;
  background: var(--c-accent-soft);
  color: var(--c-accent);
  font-size: 12px;
  font-weight: 500;
}
.sfc-linkbar.is-error {
  background: rgba(239, 68, 68, 0.1);
  color: #b91c1c;
}
.sfc-edgebar-lbl {
  font-weight: 600;
}
.sfc-edge-sel {
  flex: 0 0 auto;
  max-width: 126px;
}
.sfc-edge-cond {
  flex: 0 1 180px;
  font-family: inherit;
}
.sfc-ctx-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid var(--c-border);
  background: var(--c-bg-elevated);
  cursor: pointer;
}
.sfc-ctx-chip.active {
  border-color: var(--c-accent);
  background: var(--c-accent-soft);
  color: var(--c-accent);
}
.sfc-ctx-chip.is-stale {
  border-style: dashed;
  border-color: #d97706;
  background: rgba(245, 158, 11, 0.1);
  color: #b45309;
}
.sfc-ctx-stale-tag {
  font-size: 11px;
  opacity: 0.85;
}
.sfc-body {
  display: flex;
  flex: 1;
  min-height: 460px;
  gap: 8px;
  overflow: hidden;
}
.sfc-palette {
  width: 196px;
  flex-shrink: 0;
  overflow-y: auto;
  padding: 10px;
  border-radius: var(--r-card);
  border: 1px solid var(--c-border);
  background: var(--c-bg-elevated);
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.sfc-pal-sec {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.sfc-pal-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--c-text-2);
  padding: 0 6px;
}
.sfc-pal-grid {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.sfc-pal-item {
  display: flex;
  align-items: center;
  gap: 9px;
  width: 100%;
  min-height: 32px;
  text-align: left;
  padding: 6px 8px;
  border-radius: var(--r-control);
  border: 1px solid transparent;
  background: transparent;
  color: var(--c-text);
  font-size: 12px;
  cursor: pointer;
  transition: border-color 0.12s ease, background 0.12s ease;
}
.sfc-pal-item .ui-icon {
  width: 15px;
  height: 15px;
  color: var(--c-text-2);
}
.sfc-pal-item:hover {
  border-color: var(--c-border);
  background: var(--hover-row);
}
.sfc-pal-item:active {
  background: var(--c-accent-soft);
  color: var(--c-accent);
}
.sfc-pal-item.is-agent {
  border-color: var(--c-border);
}
.sfc-pal-item.is-agent .ui-icon {
  color: var(--c-accent);
}
.sfc-pal-item:focus-visible,
.sfc-cap-chip:focus-visible {
  outline: 2px solid var(--c-accent);
  outline-offset: 2px;
}
.sfc-stage-scroll {
  position: relative;
  flex: 1;
  overflow: auto;
  border-radius: var(--r-card);
  border: 1px solid var(--c-border);
  background-color: var(--c-bg);
  background-image: radial-gradient(var(--c-border) 1px, transparent 1px);
  background-size: 20px 20px;
  cursor: grab;
}
.sfc-stage-scroll.is-panning {
  cursor: grabbing;
}
.sfc-viewport {
  width: fit-content;
  height: fit-content;
}
.sfc-stage {
  position: relative;
}
.sfc-svg {
  position: absolute;
  inset: 0;
  pointer-events: none;
}
.sfc-edge-g {
  color: #64748b;
}
.sfc-edge-g.editable {
  pointer-events: all;
  cursor: pointer;
}
.sfc-edge-g.selected {
  color: var(--c-accent);
}
.sfc-edge-g.is-decide {
  color: #7c3aed;
}
.sfc-edge-g.is-decide .sfc-edge-line {
  stroke-dasharray: 6 4;
}
.sfc-edge-hit {
  fill: none;
  stroke: transparent;
  stroke-width: 14;
}
.sfc-edge-line {
  fill: none;
  stroke: currentColor;
  stroke-width: 2;
}
.sfc-edge-pill {
  fill: var(--c-bg-elevated);
  stroke: currentColor;
  stroke-width: 1;
}
.sfc-edge-txt {
  font-size: 11px;
  fill: currentColor;
  user-select: none;
}
.sfc-node {
  position: absolute;
  border-radius: var(--r-card);
  border: 1px solid var(--c-border);
  background: var(--c-bg-elevated);
  box-shadow: var(--sh);
  padding: 10px 12px;
  user-select: none;
  cursor: move;
  transition: box-shadow 0.15s ease, border-color 0.15s ease;
}
.sfc-node.is-off {
  opacity: 0.52;
}
.sfc-node.is-linking {
  border-color: var(--c-accent);
  box-shadow: 0 0 0 3px var(--c-accent-soft);
}
.sfc-node.can-link-target {
  border-style: dashed;
  border-color: var(--c-accent);
  box-shadow: 0 0 0 3px var(--c-accent-soft);
}
.sfc-node.is-link-blocked {
  opacity: 0.36;
  cursor: not-allowed;
}
.sfc-node-bar {
  position: absolute;
  left: 0;
  right: 0;
  top: 0;
  height: 4px;
  border-radius: var(--r-card) var(--r-card) 0 0;
}
.sfc-bar-trigger {
  background: var(--y);
}
.sfc-bar-agent {
  background: var(--a);
}
.sfc-node-head {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 2px;
  margin-bottom: 8px;
}
.sfc-node-icon {
  font-size: 14px;
}
.sfc-node-title {
  flex: 1;
  font-weight: 600;
  font-size: 13px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.sfc-title-input {
  flex: 1;
  min-width: 0;
  font-weight: 600;
  font-size: 12px;
  padding: 2px 6px;
  border-radius: 6px;
  border: 1px solid var(--c-border);
  background: var(--c-bg);
  color: inherit;
}
.sfc-trigger-sub {
  font-size: 11px;
  color: var(--c-text-3);
  font-family: monospace;
}
.sfc-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  margin-top: 6px;
  font-size: 12px;
}
.sfc-row-col {
  flex-direction: column;
  align-items: stretch;
  gap: 4px;
}
.sfc-lbl {
  color: var(--c-text-3);
  flex-shrink: 0;
  font-size: 11px;
}
.sfc-val {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 500;
}
.sfc-mono {
  font-family: monospace;
  font-size: 11px;
}
.sfc-muted {
  color: var(--c-text-2);
}
.sfc-select {
  flex: 1;
  min-width: 0;
  font-size: 12px;
  padding: 2px 6px;
  border-radius: 6px;
  border: 1px solid var(--c-border);
  background: var(--c-bg-elevated);
  color: inherit;
}
.sfc-select-sm {
  max-width: 142px;
}
.sfc-input-sm {
  flex: 1;
  min-width: 0;
  font-size: 11px;
  padding: 3px 6px;
  border-radius: 6px;
  border: 1px solid var(--c-border);
  background: var(--c-bg);
  color: inherit;
  font-family: monospace;
}
.sfc-textarea {
  width: 100%;
  box-sizing: border-box;
  font-size: 11px;
  padding: 4px 6px;
  border-radius: 6px;
  border: 1px solid var(--c-border);
  background: var(--c-bg);
  color: inherit;
  font-family: monospace;
  resize: vertical;
}
.sfc-chip-btn {
  max-width: 162px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  padding: 2px 8px;
  border-radius: 6px;
  border: 1px solid var(--c-border);
  background: var(--c-bg);
  color: inherit;
  font-size: 11px;
  cursor: pointer;
}
.sfc-chip-muted {
  color: var(--c-accent);
  border-color: rgba(59, 130, 246, 0.3);
}
.sfc-chip-decide {
  color: #6d28d9;
  border-color: rgba(124, 58, 237, 0.45);
  background: rgba(124, 58, 237, 0.1);
  font-weight: 600;
}
.sfc-cap-grid {
  gap: 4px;
}
.sfc-cap-grid--environment {
  display: flex;
  flex-wrap: wrap;
}
.sfc-cap-grid--skills {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
}
.sfc-cap-chip {
  display: flex;
  align-items: center;
  justify-content: flex-start;
  min-width: 0;
  min-height: 28px;
  gap: 4px;
  padding: 4px;
  border-radius: var(--r-control);
  border: 1px solid var(--c-border);
  background: var(--c-bg-elevated);
  color: var(--c-text-2);
  font-size: 11px;
  line-height: 1.25;
  text-align: left;
  cursor: pointer;
}
.sfc-cap-chip .ui-icon {
  width: 13px;
  height: 13px;
}
.sfc-cap-chip > span:not(.ui-icon) {
  min-width: 0;
  overflow-wrap: anywhere;
}
.sfc-cap-chip:not(:disabled):hover {
  border-color: var(--c-accent);
  background: var(--hover-row);
}
.sfc-cap-chip.active {
  border-color: var(--c-accent);
  background: var(--c-accent-soft);
  color: var(--c-accent);
  font-weight: 500;
}
.sfc-cap-chip:disabled {
  cursor: default;
  opacity: 1;
}
.sfc-cap-chip:disabled:not(.active) {
  color: var(--c-text-3);
}
.sfc-cap-params {
  display: flex;
  flex-direction: column;
  gap: 4px;
  margin-top: 4px;
  padding: 6px 7px;
  border-radius: 7px;
  background: var(--c-bg);
  border: 1px dashed var(--c-border);
}
.sfc-cap-prow {
  display: flex;
  align-items: center;
  gap: 6px;
}
.sfc-cap-sel {
  max-width: 112px;
  font-size: 11px;
  padding: 2px 5px;
}
.sfc-cap-num {
  max-width: 64px;
}
.sfc-target-wrap {
  display: flex;
  align-items: center;
  gap: 5px;
  flex: 1;
  justify-content: flex-end;
}
.sfc-soul-tag {
  font-size: 10px;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(168, 85, 247, 0.14);
  color: #9333ea;
  cursor: pointer;
}
.sfc-icon-btn {
  border: none;
  background: transparent;
  color: var(--c-text-3);
  cursor: pointer;
  padding: 2px 4px;
  font-size: 12px;
}
.sfc-port {
  position: absolute;
  top: 50%;
  transform: translateY(-50%);
  width: 13px;
  height: 13px;
  border-radius: 50%;
  border: 2px solid #64748b;
  background: var(--c-bg-elevated);
  cursor: pointer;
  padding: 0;
}
.sfc-port-in {
  left: -7px;
}
.sfc-port-out {
  right: -7px;
}
.sfc-port.is-active,
.sfc-port.is-ready {
  border-color: var(--c-accent);
  background: var(--c-accent);
  box-shadow: 0 0 0 4px var(--c-accent-soft);
}
</style>
