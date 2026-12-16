<template>
  <div class="pl">
    <!-- ═══ 视图 A：触发记录列表（默认视图，每行一条独立触发） ═══ -->
    <template v-if="viewMode === 'list'">
      <div class="pl__list-hdr">
        <div>
          <div class="pl__flow-title">
            {{ t('pipeline.page_title') }} · {{ data.repo || '' }}
          </div>
          <div class="pl__flow-sub">按单次工作流触发记录查看；点击任意触发进入该次执行的拓扑与日志工作台</div>
        </div>
        <div class="pl__stats">
          <div class="pl__stat">
            <div class="v ok">{{ data.active_count || 0 }}</div>
            <div class="l">{{ t('pipeline.stat_active') }}</div>
          </div>
          <div class="pl__stat">
            <div class="v accent">{{ data.today_count || 0 }}</div>
            <div class="l">Flow 触发</div>
          </div>
          <div class="pl__stat">
            <div class="v err">{{ data.failed_count || 0 }}</div>
            <div class="l">{{ t('pipeline.stat_failed') }}</div>
          </div>
        </div>
      </div>

      <!-- 搜索框与状态筛选 -->
      <div class="pl__search-bar">
        <div class="pl__search-wrap">
          <span class="pl__search-ic">🔍</span>
          <input
            v-model="query"
            placeholder="搜索 Issue 编号、标题、触发事件、步骤或场景..."
            @input="applySearch"
            @keyup.enter="applySearch"
          />
        </div>
        <div class="pl__filter-chips" role="tablist">
          <button
            v-for="f in statusFilterOptions"
            :key="f.key"
            type="button"
            class="pl__fchip"
            :class="['is-' + f.key, { 'is-active': statusFilter === f.key }]"
            @click="setStatusFilter(f.key)"
          >
            <span>{{ f.label }}</span>
            <span class="pl__fchip-cnt">{{ f.count }}</span>
          </button>
        </div>
      </div>

      <!-- Flow 触发记录表格（每次触发一条） -->
      <div class="pl__table-card pl__table-card--full">
        <div class="pl__table-wrap">
          <table class="pl__table">
            <thead>
              <tr>
                <th>Issue</th>
                <th>{{ t('pipeline.th_title') }}</th>
                <th>触发事件</th>
                <th>当前步骤</th>
                <th>进度</th>
                <th>{{ t('pipeline.th_duration') }}</th>
                <th>{{ t('pipeline.th_scene') }}</th>
                <th style="width: 175px; text-align: right">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="fr in pageRuns"
                :key="fr.run_id"
                :class="{ sel: activeFlowRun && activeFlowRun.run_id === fr.run_id }"
                @click="openRunDetail(fr)"
              >
                <td>
                  <b>{{ fr.issue_id || '?' }}</b><br />
                  <span class="pl__run-badge is-sm" :class="'is-' + fr.status">{{ runStatusText(fr.status) }}</span>
                </td>
                <td>
                  <a
                    v-if="rowIssueUrl(fr)"
                    :href="rowIssueUrl(fr)"
                    target="_blank"
                    rel="noopener"
                    @click.stop
                  >{{ fr.title || '—' }}</a>
                  <span v-else>{{ fr.title || '—' }}</span>
                </td>
                <td><span class="pl__trig-pill">{{ fr.trigger_label || fr.trigger_event }}</span></td>
                <td>
                  <b>{{ fr.current_step_label || '—' }}</b>
                  <div v-if="runErrorPreview(fr)" class="pl__row-err" :title="runErrorPreview(fr)">
                    {{ runErrorPreview(fr) }}
                  </div>
                </td>
                <td>
                  <span class="pl__prog-txt">{{ fr.steps_completed }}/{{ fr.steps_total }}</span>
                </td>
                <td>{{ fmtDur(fr.duration) }}</td>
                <td>
                  <span v-if="fr.scene_name" class="tg tg-i">{{ fr.scene_name }}</span>
                  <span v-else class="dim">—</span>
                  <span v-if="isSceneDeletedForRun(fr)" class="pl__snap-mini" title="原工作流已删除，查看时使用执行快照">快照</span>
                </td>
                <td class="pl__act-cell" @click.stop>
                  <button
                    type="button"
                    class="pl__act-btn is-view"
                    title="进入本次触发详情工作台"
                    @click.stop="openRunDetail(fr)"
                  >
                    查看
                  </button>
                  <button
                    v-if="canStopRun(fr)"
                    type="button"
                    class="pl__act-btn is-stop"
                    :disabled="busyRunId === fr.run_id"
                    @click.stop="stopFlowRun(fr)"
                  >
                    {{ busyRunId === fr.run_id && busyAction === 'stop' ? '终止中…' : '终止' }}
                  </button>
                  <button
                    type="button"
                    class="pl__act-btn is-del"
                    :disabled="!canDeleteRun(fr) || busyRunId === fr.run_id"
                    :title="canDeleteRun(fr) ? '删除工作流记录' : '仅已完成、已中止或失败的工作流可删除'"
                    @click.stop="deleteFlowRun(fr)"
                  >
                    {{ busyRunId === fr.run_id && busyAction === 'delete' ? '删除中…' : '删除' }}
                  </button>
                </td>
              </tr>
              <tr v-if="pageRuns.length === 0" class="pl__empty-row">
                <td colspan="8">
                  <div class="pl__empty">
                    <div class="pl__empty-title">{{ emptyState.title }}</div>
                    <div v-if="emptyState.hint" class="pl__empty-hint">{{ emptyState.hint }}</div>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- 分页 -->
      <div v-if="totalPages > 1" class="pl__pager">
        <button class="pl__pbtn" :disabled="page <= 1" @click="prevPage()">‹</button>
        <template v-for="n in pageButtons" :key="n">
          <span v-if="n === '...'" class="dots">…</span>
          <button v-else :class="['pl__pbtn', { act: n === page }]" @click="goPage(n)">
            {{ n }}
          </button>
        </template>
        <button class="pl__pbtn" :disabled="page >= totalPages" @click="nextPage()">›</button>
        <span class="pager-info">
          {{
            t('pipeline.pagination_total', {
              total: totalRuns,
              page,
              pages: totalPages,
            })
          }}
        </span>
      </div>
    </template>

    <!-- ═══ 视图 B：单次触发详情工作台（严格以这一条触发为边界，支持已删除工作流快照还原） ═══ -->
    <template v-else>
      <div class="pl__detail-topbar">
        <button type="button" class="pl__back-btn" @click="backToList">
          ← 返回触发列表
        </button>
        <span v-if="isActiveSceneDeleted || props.snapshotOnly" class="pl__snap-banner">
          📸 快照只读视图 · 原工作流已删除或归档，当前按触发时快照还原
        </span>
        <span v-else-if="activeFlowRun && activeFlowRun.graph_snapshot" class="pl__snap-tag">
          📸 执行时快照
        </span>
      </div>

      <div v-if="activeFlowRun" class="pl__flow-card">
        <div class="pl__flow-hdr">
          <div>
            <div class="pl__flow-title">
              {{ activeFlowSceneName }}
              <span class="pl__run-badge" :class="'is-' + activeFlowRun.status">
                {{ runStatusText(activeFlowRun.status) }}
              </span>
            </div>
            <div class="pl__flow-sub">
              <a v-if="issueUrl" :href="issueUrl" target="_blank" rel="noopener">{{ activeFlowRun.issue_id }}</a>
              <template v-else>{{ activeFlowRun.issue_id || '#?' }}</template>
              <template v-if="activeFlowRun.title">
                · <span class="sub-title">{{ activeFlowRun.title }}</span>
              </template>
              · <span>触发: <b>{{ activeFlowRun.trigger_label }}</b></span>
              <template v-if="activeFlowRun.actor">
                · <span>触发人: <b>{{ activeFlowRun.actor }}</b></span>
              </template>
              · <span>当前步骤: <b>{{ activeFlowRun.current_step_label }}</b></span>
              · <span>进度: <b>{{ activeFlowRun.steps_completed }}/{{ activeFlowRun.steps_total }}</b></span>
              <template v-if="activeFlowRun.duration">
                · <span>耗时: <b>{{ fmtDur(activeFlowRun.duration) }}</b></span>
              </template>
              <template v-if="activeFlowRun.started_at || activeFlowRun.created_at">
                · <span>时间: <b>{{ fmtTime(activeFlowRun.started_at || activeFlowRun.created_at) }}</b></span>
              </template>
              <template v-if="activeFlowRun.run_id">
                · <button
                    type="button"
                    class="pl__runid-btn"
                    :title="'点击复制完整 Run ID: ' + activeFlowRun.run_id"
                    @click="copyRunId(activeFlowRun.run_id)"
                  >
                    Run {{ String(activeFlowRun.run_id).slice(0, 8) }}
                  </button>
              </template>
            </div>
          </div>
          <div v-if="!props.snapshotOnly" class="pl__flow-hdr-right">
            <div class="pl__flow-actions">
              <button
                v-if="canStopRun(activeFlowRun)"
                type="button"
                class="pl__act-btn is-stop is-lg"
                :disabled="busyRunId === activeFlowRun.run_id"
                @click="stopFlowRun(activeFlowRun)"
              >
                {{ busyRunId === activeFlowRun.run_id && busyAction === 'stop' ? '终止中…' : '⏹ 终止工作流' }}
              </button>
              <button
                type="button"
                class="pl__act-btn is-del is-lg"
                :disabled="!canDeleteRun(activeFlowRun) || busyRunId === activeFlowRun.run_id"
                :title="canDeleteRun(activeFlowRun) ? '删除工作流记录' : '仅已完成、已中止或失败的工作流可删除'"
                @click="deleteFlowRun(activeFlowRun)"
              >
                {{ busyRunId === activeFlowRun.run_id && busyAction === 'delete' ? '删除中…' : '🗑 删除记录' }}
              </button>
            </div>
          </div>
        </div>

        <!-- Flow Run 异常诊断条（失败/中止时一眼定位故障步骤） -->
        <div v-if="activeRunFailureSummary" class="pl__run-diagbar" :class="'is-' + activeRunFailureSummary.kind">
          <div class="pl__run-diag-main">
            <b>{{ activeRunFailureSummary.title }}</b>
            <span v-if="activeRunFailureSummary.reason" class="pl__run-diag-msg">{{ activeRunFailureSummary.reason }}</span>
          </div>
          <button
            v-if="activeRunFailureSummary.stepId"
            type="button"
            class="pl__run-diag-btn"
            @click="jumpToFailedStep(activeRunFailureSummary.stepId)"
          >
            🎯 定位到失败步骤
          </button>
        </div>

        <!-- 本次触发的 Flow 拓扑图（点击节点在本次触发内切换步骤） -->
        <div v-if="flowPreview && flowPreview.nodes.length" class="pl__flow-canvas-wrap">
          <div class="pl__flow-canvas-bar">
            <span class="pl__flow-scene-pill">🔀 {{ activeFlowSceneName }}</span>
            <span class="pl__flow-hint">点击本次触发的任意步骤节点查看执行结论与实时日志</span>
            <button
              v-if="!isActiveSceneDeleted && !props.snapshotOnly"
              type="button"
              class="pl__flow-edit-btn"
              @click="G.app && G.app.nav('dash')"
            >
              编辑 Flow 画布 →
            </button>
          </div>
          <div class="pl__flow-stage-scroll">
            <div
              class="pl__flow-stage"
              :style="{ width: flowPreview.width + 'px', height: flowPreview.height + 'px' }"
            >
              <svg class="pl__flow-svg" :width="flowPreview.width" :height="flowPreview.height">
                <defs>
                  <marker
                    id="pl-flow-arrow"
                    markerWidth="9"
                    markerHeight="7"
                    refX="8"
                    refY="3.5"
                    orient="auto"
                  >
                    <path d="M0,0 L9,3.5 L0,7 z" fill="currentColor" />
                  </marker>
                </defs>
                <g
                  v-for="e in flowPreview.edges"
                  :key="e.id"
                  class="pl__flow-edge"
                  :class="{ 'is-decide': e.isDecide, 'is-active': e.active }"
                >
                  <path :d="e.d" class="pl__flow-edge-line" marker-end="url(#pl-flow-arrow)" />
                  <g
                    v-if="e.pillText"
                    :transform="`translate(${e.mx}, ${e.my})`"
                    :class="['pl__flow-edge-pill-g', { 'is-clickable': e.isDecide }]"
                    @click.stop="e.isDecide && openDecisionFromEdge(e)"
                  >
                    <title v-if="e.isDecide">点击查看该节点的 Agent 思考过程与决策结果</title>
                    <rect
                      :x="-e.pillW / 2"
                      y="-10"
                      :width="e.pillW"
                      height="20"
                      rx="10"
                      class="pl__flow-edge-pill"
                    />
                    <text x="0" y="3.5" text-anchor="middle" class="pl__flow-edge-txt">
                      {{ e.pillText }}
                    </text>
                  </g>
                </g>
              </svg>

              <div
                v-for="fn in flowPreview.nodes"
                :key="fn.id"
                :class="[
                  'pl__fnd',
                  'is-' + fn.kind,
                  {
                    'is-dim': fn.status === 0,
                    'is-run': fn.status === 1,
                    'is-done': fn.status === 2,
                    'is-err': fn.status === 3,
                    'is-stopped': fn.status === 4,
                    'is-off': fn.enabled === false,
                    'is-selected': selectedStepId === fn.id,
                  },
                ]"
                :style="{
                  left: fn.px + 'px',
                  top: fn.py + 'px',
                  width: fn.w + 'px',
                  height: fn.h + 'px',
                }"
                :title="fn.error ? '失败原因: ' + fn.error : (fn.seq ? 'Event #' + fn.seq : fn.label)"
                @click="flowNodeClick(fn)"
              >
                <div v-if="fn.status === 1" class="pl__nd-radar" :style="fn.radarStyle"></div>
                <div class="pl__fnd-bar" :style="{ background: fn.barColor }"></div>
                <div class="pl__fnd-head">
                  <span class="pl__fnd-ic">{{ fn.icon }}</span>
                  <span class="pl__fnd-name" :title="fn.label">{{ fn.label }}</span>
                </div>
                <div class="pl__fnd-sub">{{ fn.sub }}</div>
                <div class="pl__fnd-status">
                  <span class="d" :style="{ background: fn.dotColor }"></span>
                  <span>{{ fn.statusText }}</span>
                  <span v-if="fn.seq" class="pl__fnd-meta">#{{ fn.seq }}</span>
                  <span v-if="fn.duration" class="pl__fnd-meta">{{ fmtDur(fn.duration) }}</span>
                </div>
              </div>
            </div>
          </div>

          <!-- 步骤工作台（严格限定在当前这一次触发的选中步骤内） -->
          <div v-if="selectedStep" class="pl__step-detail">
            <div class="pl__step-detail-hdr">
              <div class="pl__step-detail-title">
                <span class="pl__step-dot" :style="{ background: selectedStep.dotColor }"></span>
                <b>{{ selectedStep.label }}</b>
                <span class="pl__step-kind">{{ stepKindLabel(selectedStep.kind) }}</span>
                <span class="pl__step-st" :style="{ color: selectedStep.dotColor }">{{ selectedStep.statusText }}</span>
                <span v-if="selectedStep.seq" class="pl__step-seq">Event #{{ selectedStep.seq }}</span>
              </div>
              <div class="pl__step-detail-actions">
                <button
                  v-if="selectedStep.seq"
                  type="button"
                  class="pl__flow-edit-btn"
                  title="复制该步骤深链接"
                  @click="copyStepLink(selectedStep.seq)"
                >
                  🔗 复制链接
                </button>
                <button type="button" class="pl__step-close" @click="selectedStepId = ''">✕</button>
              </div>
            </div>

            <!-- 已产生 Event 的节点：统一单层 3-Tab EventView 工作台（结果 / 日志 / 上下文） -->
            <div v-if="selectedStep.seq" class="pl__step-workbench">
              <div
                v-if="selectedStepFullEvent && selectedStepFullEvent.loading"
                class="pl__step-muted pl__step-loading"
              >
                正在加载步骤 #{{ selectedStep.seq }} 工作台…
              </div>
              <div
                v-else-if="selectedStepFullEvent && selectedStepFullEvent.error"
                class="pl__step-err"
              >
                {{ selectedStepFullEvent.error }}
              </div>
              <EventView
                v-else-if="selectedStepFullEvent && selectedStepFullEvent.data"
                :key="selectedStep.seq"
                :initial-data="selectedStepFullEvent.data"
                :embedded="true"
                :step-context="selectedStep"
                :initial-tab="requestedEventTab"
                :initial-tab-tick="requestedEventTabTick"
                @select-seq="focusStepInActiveRun"
              />
            </div>

            <!-- 未执行或纯触发器节点：展示轻量元信息与上游上下文 -->
            <template v-else>
              <div class="pl__step-meta">
                <span v-if="selectedStep.skill">技能: <b>{{ selectedStep.skill }}</b></span>
                <span v-if="selectedStep.action_type">动作: <b>{{ selectedStep.action_type }}</b></span>
                <span v-if="selectedStep.started_at">开始: <b>{{ fmtTime(selectedStep.started_at) }}</b></span>
                <span v-if="selectedStep.completed_at">结束: <b>{{ fmtTime(selectedStep.completed_at) }}</b></span>
                <span v-if="selectedStep.duration">耗时: <b>{{ fmtDur(selectedStep.duration) }}</b></span>
              </div>
              <div class="pl__step-tabs">
                <button
                  type="button"
                  class="pl__step-tab"
                  :class="{ 'is-active': stepDetailTab === 'output' }"
                  @click="stepDetailTab = 'output'"
                >
                  📋 概览与执行日志
                </button>
                <button
                  v-if="selectedStep.input_context"
                  type="button"
                  class="pl__step-tab"
                  :class="{ 'is-active': stepDetailTab === 'context' }"
                  @click="stepDetailTab = 'context'"
                >
                  📥 上游上下文
                  <span v-if="(selectedStep.input_context.direct_upstreams || []).length" class="pl__ctx-badge">
                    {{ selectedStep.input_context.direct_upstreams.length }}
                  </span>
                </button>
              </div>
              <template v-if="stepDetailTab === 'output' || !selectedStep.input_context">
                <div v-if="selectedStep.summary" class="pl__step-summary">{{ selectedStep.summary }}</div>
                <div v-if="selectedStepDetail" class="pl__step-logs">
                  <div v-if="selectedStepDetail.error" class="pl__step-err">{{ selectedStepDetail.error }}</div>
                  <pre v-if="selectedStepDetail.output" class="pl__step-pre">{{ selectedStepDetail.output }}</pre>
                </div>
                <div v-else-if="!selectedStep.summary" class="pl__step-muted">该步骤尚未执行</div>
              </template>
              <div v-else-if="selectedStep.input_context" class="pl__ctx-box pl__ctx-box--tab">
                <div class="pl__ctx-body">
                  <div
                    v-if="
                      !(selectedStep.input_context.merged_artifacts && Object.keys(selectedStep.input_context.merged_artifacts).length) &&
                      !(selectedStep.input_context.direct_upstreams || []).length
                    "
                    class="pl__step-muted"
                  >
                    该节点为 Flow 首步执行节点（由触发事件直接启动），暂无上游 Agent 步骤产出或合并交付物。
                  </div>
                  <div
                    v-if="selectedStep.input_context.merged_artifacts && Object.keys(selectedStep.input_context.merged_artifacts).length"
                    class="pl__ctx-arts"
                  >
                    <div class="pl__ctx-lbl">结构化交付物 (Artifacts)</div>
                    <div class="pl__ctx-chips">
                      <span
                        v-for="(val, key) in selectedStep.input_context.merged_artifacts"
                        :key="key"
                        class="pl__ctx-chip"
                      >
                        <b>{{ key }}:</b> {{ typeof val === 'object' ? JSON.stringify(val) : val }}
                      </span>
                    </div>
                  </div>
                  <div
                    v-if="(selectedStep.input_context.direct_upstreams || []).length"
                    class="pl__ctx-sec"
                  >
                    <div class="pl__ctx-lbl">直接上游产出</div>
                    <div
                      v-for="u in selectedStep.input_context.direct_upstreams"
                      :key="u.step_id"
                      class="pl__ctx-item"
                    >
                      <div class="pl__ctx-item-hdr">
                        <b>{{ u.label || u.step_id }}</b>
                        <span v-if="u.event_seq" class="pl__ctx-meta">#{{ u.event_seq }}</span>
                      </div>
                      <div class="pl__ctx-item-txt">{{ u.summary }}</div>
                    </div>
                  </div>
                </div>
              </div>
              <details v-if="selectedStepRawJson" class="pl__ctx-raw pl__step-rawjson">
                <summary>🧪 原始步骤状态数据 (JSON)</summary>
                <pre class="pl__step-pre">{{ selectedStepRawJson }}</pre>
              </details>
            </template>
          </div>
        </div>

        <div v-else class="pl__flow-empty" style="padding: 16px; text-align: center; color: var(--c-text-3); font-size: 13px">
          暂无 Flow 流程拓扑快照
        </div>
      </div>

      <div v-else class="pl__flow-card" style="padding: 20px; text-align: center; color: var(--t3)">
        未找到该次触发记录
      </div>
    </template>
  </div>
</template>

<script setup>
import { ref, computed, watch, onMounted, onBeforeUnmount } from 'vue'
import { stripRepoPrefix } from '../lib/repo-key.js'
import EventView from './EventView.vue'

const G = globalThis

const props = defineProps({
  data: { type: Object, required: true },
  initialEventData: { type: Object, default: null },
  initialFocusSeq: { type: Number, default: 0 },
  snapshotOnly: { type: Boolean, default: false },
})

const viewMode = ref(props.initialFocusSeq || props.snapshotOnly ? 'detail' : 'list')
const repoFlowScenesLoaded = ref(false)

const PER_PAGE = 10
const pipeData = ref(props.data)
const repoFlowScenes = ref([])
let pollTimer = null

const FLOW_TRIGGER_ICONS = {
  issue_opened: '📥',
  pull_request_opened: '🔀',
  issue_comment: '💬',
  note_hook_pr: '💬',
  pull_request_merged: '🚀',
  a2a_message: '🔗',
  manual: '▶',
}
const FLOW_ACTION_ICONS = {
  vcs_comment: '💬',
  vcs_label: '🏷️',
  vcs_merge_pr: '✅',
  vcs_create_issue: '📝',
  http_post: '📡',
  vcs_create_branch: '🌿',
  vcs_create_pr: '🔀',
  vcs_fetch_comments: '📥',
  vcs_fetch_attachments: '📎',
  register_deploy_url: '🌐',
}
const FLOW_CAP_ICONS = {
  workspace: '📂',
  fetch_comments: '📥',
  fetch_attachments: '📎',
  create_branch: '🌿',
  create_pr: '🔀',
  register_deploy_url: '🌐',
}

function loadRepoFlowScenes() {
  const repo = stripRepoPrefix((pipeData.value && pipeData.value.repo) || (props.data && props.data.repo) || '')
  if (!repo || !G.API) return
  G.API.get('/scenes/with-pipeline?repo=' + encodeURIComponent(repo) + '&page=1&page_size=20')
    .then(function (d) {
      repoFlowScenes.value = (d && d.scenes) || []
      repoFlowScenesLoaded.value = true
    })
    .catch(function () {
      repoFlowScenesLoaded.value = true
    })
}

const flowRuns = computed(function () {
  const d = pipeData.value || {}
  return Array.isArray(d.flow_runs) ? d.flow_runs : []
})
const activeRunIdx = ref(0)
const activeFlowRun = computed(function () {
  const list = flowRuns.value
  if (!list.length) return null
  return list[activeRunIdx.value] || list[0]
})
const selectedStepId = ref('')
const stepDetailTab = ref('output')
const requestedEventTab = ref('')
const requestedEventTabTick = ref(0)
const stepFullEventCache = ref(
  props.initialEventData && props.initialEventData.seq
    ? { [String(props.initialEventData.seq)]: { loading: false, data: props.initialEventData, error: '' } }
    : {}
)

function runStatusText(st) {
  if (st === 'awaiting_approval') return '✋ 待批准'
  if (st === 'running') return '运行中'
  if (st === 'completed') return '已完成'
  if (st === 'stopped') return '已中止'
  if (st === 'failed') return '失败'
  return '等待中'
}
function stepKindLabel(kind) {
  if (kind === 'trigger') return '触发器'
  if (kind === 'action') return '动作节点'
  return 'Agent 步骤'
}
function fmtTime(ts) {
  if (!ts) return '—'
  return String(ts).replace('T', ' ').slice(0, 19)
}

function isSceneDeletedForRun(fr) {
  if (!fr || !repoFlowScenesLoaded.value) return false
  const sid = String(fr.scene_id || '').trim()
  if (!sid || sid === 'builtin' || sid === '__builtin_flow__') return false
  return !(repoFlowScenes.value || []).some((s) => String(s.id || '') === sid)
}

const isActiveSceneDeleted = computed(function () {
  return isSceneDeletedForRun(activeFlowRun.value)
})

const activeFlowScene = computed(function () {
  const list = repoFlowScenes.value || []
  if (!list.length) return null
  const fr = activeFlowRun.value
  const sid = fr && fr.scene_id
  // 严格按本次触发的 scene_id 匹配，绝不张冠李戴套用其他工作流画布
  if (sid) {
    const hit = list.find((s) => s.id === sid)
    if (hit && hit.pipeline && hit.pipeline.flow_graph && (hit.pipeline.flow_graph.nodes || []).length) {
      return hit
    }
  }
  return null
})

const activeFlowSceneName = computed(function () {
  const fr = activeFlowRun.value
  if (fr && fr.scene_name) return fr.scene_name
  const sc = activeFlowScene.value
  return sc ? sc.display_name || sc.name || sc.id : 'Flow 流程'
})

function flowStatusColor(sc) {
  return sc === 2
    ? '#22c55e'
    : sc === 1
      ? '#3b82f6'
      : sc === 4
        ? '#f59e0b'
        : sc === 3
          ? '#ef4444'
          : '#94a3b8'
}

function flowStatusLabel(sc, kind) {
  if (kind === 'trigger') return sc >= 2 ? '已触发' : '监听中'
  if (sc === 1) return '进行中'
  if (sc === 2) return '已完成'
  if (sc === 4) return '已中止'
  if (sc === 3) return '失败'
  return '待处理'
}

function synthesizeSnapshotGraph(fr) {
  const states = (fr && fr.step_states) || {}
  const entries = Object.values(states).filter((s) => s && s.id)
  if (!entries.length) return null
  entries.sort((a, b) => (Number(a.seq) || 0) - (Number(b.seq) || 0))
  const nodes = entries.map((st, idx) => ({
    id: st.id,
    kind: st.kind || 'agent_step',
    label: st.label || st.id,
    skill: st.skill || '',
    action_type: st.action_type || '',
    event_type: fr.trigger_event || '',
    x: idx * 320,
    y: 0,
  }))
  const edges = []
  for (let i = 0; i < nodes.length - 1; i++) {
    edges.push({ id: `snap_e_${i}`, from: nodes[i].id, to: nodes[i + 1].id })
  }
  return { nodes, edges }
}

const flowPreview = computed(function () {
  const fr = activeFlowRun.value
  const sc = activeFlowScene.value
  // 严格优先使用本次触发固化的 flow_graph 快照；仅当旧记录无快照且原场景仍存在时回退场景定义；
  // 若原场景已被删除且无 flow_graph，则从 step_states 自动合成只读快照链路。
  const fg =
    fr && fr.flow_graph && Array.isArray(fr.flow_graph.nodes) && fr.flow_graph.nodes.length
      ? fr.flow_graph
      : (sc && sc.pipeline && sc.pipeline.flow_graph) || synthesizeSnapshotGraph(fr)
  if (!fg || !Array.isArray(fg.nodes) || !fg.nodes.length) return null

  const stepStates = (fr && fr.step_states) || {}
  const rawNodes = fg.nodes
  let minX = Infinity
  let minY = Infinity
  for (const n of rawNodes) {
    minX = Math.min(minX, Number(n.x || 0))
    minY = Math.min(minY, Number(n.y || 0))
  }
  if (!isFinite(minX)) minX = 0
  if (!isFinite(minY)) minY = 0

  const SCALE_X = 0.68
  const SCALE_Y = 0.62
  const PAD = 18

  const mapped = rawNodes.map((n) => {
    const kind = n.kind || 'agent_step'
    const w = kind === 'trigger' ? 154 : 186
    const h = 84
    const px = Math.round((Number(n.x || 0) - minX) * SCALE_X) + PAD
    const py = Math.round((Number(n.y || 0) - minY) * SCALE_Y) + PAD
    const ss = stepStates[n.id] || {}
    const status = typeof ss.status === 'number' ? ss.status : 0

    let icon = '🤖'
    let barColor = '#3b82f6'
    let sub = '—'

    if (kind === 'trigger') {
      icon = FLOW_TRIGGER_ICONS[n.event_type] || '⚡'
      barColor = 'linear-gradient(90deg, #f59e0b, #ef4444)'
      sub = n.event_type || 'trigger'
    } else if (kind === 'action') {
      icon = FLOW_ACTION_ICONS[n.action_type] || '📡'
      barColor =
        n.action_type === 'http_post'
          ? 'linear-gradient(90deg, #8b5cf6, #0ea5e9)'
          : 'linear-gradient(90deg, #10b981, #14b8a6)'
      sub = n.action_type === 'http_post' ? (n.config && n.config.url) || 'HTTP POST' : n.action_type || 'action'
    } else {
      icon = '🤖'
      barColor = 'linear-gradient(90deg, #2563eb, #3b82f6)'
      const caps = Array.isArray(n.capabilities) ? n.capabilities : []
      const capStr = caps.map((c) => FLOW_CAP_ICONS[c] || '').join('')
      sub = (n.skill_display_name || n.skill || (n.custom_prompt ? n.custom_prompt.slice(0, 18) : '主 Agent')) + (capStr ? ' ' + capStr : '')
    }

    return {
      id: n.id,
      kind,
      label: n.label || n.id,
      enabled: n.enabled !== false,
      px,
      py,
      w,
      h,
      status,
      icon,
      barColor,
      sub,
      seq: ss.seq || 0,
      started_at: ss.started_at || '',
      completed_at: ss.completed_at || '',
      duration: ss.duration || null,
      summary: ss.summary || '',
      result: ss.result || '',
      error: ss.error || '',
      input_context: ss.input_context || null,
      artifacts: ss.artifacts || null,
      routing_mode: ss.routing_mode || 'auto',
      route_decision: ss.route_decision || null,
      candidates: Array.isArray(ss.candidates) ? ss.candidates : [],
      task_id: ss.task_id || '',
      skill: ss.skill || n.skill_display_name || n.skill || '',
      action_type: ss.action_type || n.action_type || '',
      dotColor: flowStatusColor(status),
      statusText: flowStatusLabel(status, kind),
      radarStyle: {
        background: 'conic-gradient(from 0deg, transparent 0deg, #3b82f626 40deg, transparent 90deg)',
      },
    }
  })

  // 防止同列节点在缩放后垂直重叠
  const sortedByPos = mapped.slice().sort((a, b) => a.py - b.py || a.px - b.px)
  for (let i = 0; i < sortedByPos.length; i++) {
    const cur = sortedByPos[i]
    for (let j = 0; j < i; j++) {
      const prev = sortedByPos[j]
      const xOverlap = cur.px < prev.px + prev.w + 16 && cur.px + cur.w + 16 > prev.px
      if (xOverlap && cur.py < prev.py + prev.h + 14) {
        cur.py = prev.py + prev.h + 14
      }
    }
  }

  const byId = {}
  let maxW = 560
  let maxH = 124
  for (const fn of mapped) {
    byId[fn.id] = fn
    maxW = Math.max(maxW, fn.px + fn.w + PAD)
    maxH = Math.max(maxH, fn.py + fn.h + PAD)
  }

  const edges = (fg.edges || [])
    .map((e) => {
      const s = byId[e.from]
      const d = byId[e.to]
      if (!s || !d) return null
      const x1 = s.px + s.w
      const y1 = s.py + s.h / 2
      const x2 = d.px
      const y2 = d.py + d.h / 2
      const dx = Math.max(36, Math.abs(x2 - x1) * 0.45)
      const pathD = `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`
      const isDecide = e.route_mode === 'agent_decide'
      const cond = String(e.condition || '').trim()
      const pillText = cond ? (cond.length > 8 ? cond.slice(0, 8) + '…' : cond) : isDecide ? '🤖 决策' : ''
      const pillW = pillText ? Math.max(54, pillText.length * 10 + 14) : 0
      return {
        id: e.id,
        fromId: e.from,
        toId: e.to,
        d: pathD,
        mx: (x1 + x2) / 2,
        my: (y1 + y2) / 2,
        isDecide,
        active: s.status >= 1 && d.status >= 1,
        pillText,
        pillW,
      }
    })
    .filter(Boolean)

  return {
    nodes: mapped,
    edges,
    width: maxW,
    height: maxH,
  }
})

const selectedStep = computed(function () {
  if (!selectedStepId.value || !flowPreview.value) return null
  return flowPreview.value.nodes.find((n) => n.id === selectedStepId.value) || null
})

const selectedStepDetail = computed(function () {
  const st = selectedStep.value
  if (!st || st.seq) return null
  if (st.result || st.error) {
    return { output: st.result || '', error: st.error || '' }
  }
  return null
})

const selectedStepFullEvent = computed(function () {
  const st = selectedStep.value
  if (!st || !st.seq) return null
  return stepFullEventCache.value[String(st.seq)] || null
})

function fetchStepFullEvent(seq, silent) {
  const key = String(seq || '')
  if (!key || !G.API) return
  const existing = stepFullEventCache.value[key]
  if (!silent && existing && (existing.loading || existing.data)) return
  if (!existing || !existing.data) {
    stepFullEventCache.value = Object.assign({}, stepFullEventCache.value, {
      [key]: { loading: true, data: null, error: '' },
    })
  }
  G.API.get('/events/detail/' + encodeURIComponent(key))
    .then(function (d) {
      stepFullEventCache.value = Object.assign({}, stepFullEventCache.value, {
        [key]: { loading: false, data: d || null, error: d ? '' : '事件详情为空' },
      })
    })
    .catch(function (err) {
      if (silent && existing && existing.data) return
      stepFullEventCache.value = Object.assign({}, stepFullEventCache.value, {
        [key]: { loading: false, data: null, error: (err && err.message) || '加载事件详情失败' },
      })
    })
}

function copyStepLink(seq) {
  if (!seq) return
  const url = location.origin + location.pathname + '#event/' + seq
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(url).then(function () {
      if (G.app && G.app.showToast) G.app.showToast('已复制步骤链接 #' + seq)
    }).catch(function () {})
  }
}

function flowNodeClick(fn) {
  if (!fn) return
  selectedStepId.value = selectedStepId.value === fn.id ? '' : fn.id
  requestedEventTab.value = ''
  if (selectedStepId.value && fn.seq) {
    fetchStepFullEvent(fn.seq)
  }
}

function openDecisionFromEdge(edge) {
  if (!edge || !edge.fromId) return
  selectedStepId.value = edge.fromId
  requestedEventTab.value = 'result'
  requestedEventTabTick.value++
  const st = flowPreview.value && flowPreview.value.nodes.find((n) => n.id === edge.fromId)
  if (st && st.seq) {
    fetchStepFullEvent(st.seq)
  }
}

function pickBestStepForRun(fr) {
  if (!fr || !fr.step_states) return ''
  if (fr.current_step_id && fr.step_states[fr.current_step_id] && fr.step_states[fr.current_step_id].seq) {
    return fr.current_step_id
  }
  let bestId = ''
  let bestSeq = 0
  for (const [sid, ss] of Object.entries(fr.step_states)) {
    const sq = Number(ss && ss.seq) || 0
    if (sq > bestSeq) {
      bestSeq = sq
      bestId = sid
    }
  }
  return bestId || fr.current_step_id || ''
}

function selectFlowRun(fr) {
  if (!fr) return
  const idx = flowRuns.value.findIndex((r) => r.run_id === fr.run_id)
  if (idx >= 0) activeRunIdx.value = idx
  const stepId = pickBestStepForRun(fr)
  selectedStepId.value = stepId
  if (stepId && fr.step_states && fr.step_states[stepId] && fr.step_states[stepId].seq) {
    fetchStepFullEvent(fr.step_states[stepId].seq)
  }
}

function openRunDetail(fr) {
  selectFlowRun(fr)
  viewMode.value = 'detail'
}

function backToList() {
  if (props.snapshotOnly) {
    if (G.app && G.app.nav) G.app.nav('pipe')
    return
  }
  viewMode.value = 'list'
}

function focusStepInActiveRun(seq) {
  const target = Number(seq) || 0
  const fr = activeFlowRun.value
  if (!target || !fr || !fr.step_states) return
  for (const [sid, ss] of Object.entries(fr.step_states)) {
    if (Number(ss && ss.seq) === target) {
      selectedStepId.value = sid
      fetchStepFullEvent(target)
      return
    }
  }
}

function runErrorPreview(fr) {
  if (!fr) return ''
  const st = String(fr.status || '')
  if (st !== 'failed' && st !== 'stopped') return ''
  const states = fr.step_states || {}
  for (const ss of Object.values(states)) {
    if (!ss) continue
    if (Number(ss.status) === 3 || ss.error) {
      const msg = String(ss.error || ss.summary || '').replace(/\s+/g, ' ').trim()
      if (msg) {
        const prefix = ss.label ? `[${ss.label}] ` : ''
        const full = prefix + msg
        return full.length > 68 ? full.slice(0, 68) + '…' : full
      }
    }
  }
  const reason = String(fr.error || fr.stop_reason || '').replace(/\s+/g, ' ').trim()
  if (reason) return reason.length > 68 ? reason.slice(0, 68) + '…' : reason
  return ''
}

const activeRunFailureSummary = computed(function () {
  const fr = activeFlowRun.value
  if (!fr) return null
  const states = fr.step_states || {}
  const failedSteps = []
  for (const [sid, ss] of Object.entries(states)) {
    if (ss && (Number(ss.status) === 3 || ss.error)) {
      failedSteps.push({
        id: sid,
        label: ss.label || sid,
        seq: ss.seq || 0,
        error: String(ss.error || ss.summary || '').trim(),
      })
    }
  }
  if (failedSteps.length) {
    const first = failedSteps[0]
    const msg = first.error
    return {
      kind: 'err',
      title: `❌ 步骤「${first.label}」执行失败` + (failedSteps.length > 1 ? `（共 ${failedSteps.length} 个步骤异常）` : ''),
      reason: msg ? (msg.length > 180 ? msg.slice(0, 180) + '…' : msg) : '点击右侧按钮查看该步骤的详细失败原因与完整日志',
      stepId: first.id,
    }
  }
  if (fr.status === 'failed' || fr.status === 'stopped') {
    return {
      kind: fr.status === 'failed' ? 'err' : 'warn',
      title: fr.status === 'failed' ? '❌ 本次工作流执行失败' : '⏹ 本次工作流已中止',
      reason: String(fr.error || fr.stop_reason || '请点击下方对应步骤节点查看上下文与日志'),
      stepId: fr.current_step_id || '',
    }
  }
  return null
})

function jumpToFailedStep(stepId) {
  if (!stepId || !flowPreview.value) return
  const target = flowPreview.value.nodes.find((n) => n.id === stepId)
  if (target) flowNodeClick(target)
  else selectedStepId.value = stepId
}

const selectedStepRawJson = computed(function () {
  const fr = activeFlowRun.value
  const sid = selectedStepId.value
  if (!fr || !sid || !fr.step_states || !fr.step_states[sid]) return ''
  try {
    return JSON.stringify(fr.step_states[sid], null, 2)
  } catch (_) {
    return ''
  }
})

function copyRunId(runId) {
  const val = String(runId || '')
  if (!val) return
  if (G.navigator && G.navigator.clipboard && G.navigator.clipboard.writeText) {
    G.navigator.clipboard.writeText(val).then(function () {
      if (G.app && G.app.showToast) G.app.showToast('已复制 Run ID')
    })
  }
}

function focusEventSeq(seq) {
  const target = Number(seq) || 0
  if (!target) return
  for (let i = 0; i < flowRuns.value.length; i++) {
    const fr = flowRuns.value[i]
    const states = (fr && fr.step_states) || {}
    for (const [sid, ss] of Object.entries(states)) {
      if (Number(ss && ss.seq) === target) {
        activeRunIdx.value = i
        selectedStepId.value = sid
        viewMode.value = 'detail'
        fetchStepFullEvent(target)
        return
      }
    }
  }
}

const query = ref('')
const appliedQuery = ref('')
const statusFilter = ref('all')
const page = ref(1)

const statusFilterOptions = computed(function () {
  const list = flowRuns.value
  const cnt = { all: list.length, running: 0, completed: 0, failed: 0, stopped: 0 }
  for (const fr of list) {
    const st = fr.status || ''
    if (st === 'running' || st === 'pending' || st === 'awaiting_approval') cnt.running++
    else if (st === 'completed') cnt.completed++
    else if (st === 'failed') cnt.failed++
    else if (st === 'stopped') cnt.stopped++
  }
  return [
    { key: 'all', label: '全部', count: cnt.all },
    { key: 'running', label: '进行中', count: cnt.running },
    { key: 'completed', label: '已完成', count: cnt.completed },
    { key: 'failed', label: '失败', count: cnt.failed },
    { key: 'stopped', label: '已中止', count: cnt.stopped },
  ]
})

function setStatusFilter(key) {
  statusFilter.value = key
  page.value = 1
  clampPage()
}

function t(key, params) {
  return G.I18N.t(key, params)
}

const filteredRuns = computed(function () {
  let list = flowRuns.value
  if (statusFilter.value !== 'all') {
    list = list.filter(function (fr) {
      const st = fr.status || ''
      if (statusFilter.value === 'running') {
        return st === 'running' || st === 'pending' || st === 'awaiting_approval'
      }
      return st === statusFilter.value
    })
  }
  const q = String(appliedQuery.value || '').toLowerCase().trim()
  if (!q) return list
  return list.filter(function (fr) {
    const haystack = [
      String(fr.issue_id || ''),
      fr.title || '',
      fr.trigger_label || '',
      fr.trigger_event || '',
      fr.current_step_label || '',
      fr.scene_id || '',
      fr.scene_name || '',
      fr.actor || '',
    ]
      .join(' ')
      .toLowerCase()
    return haystack.includes(q)
  })
})
const totalRuns = computed(function () {
  return filteredRuns.value.length
})
const totalPages = computed(function () {
  return Math.max(1, Math.ceil(totalRuns.value / PER_PAGE))
})
const pageRuns = computed(function () {
  const s = (page.value - 1) * PER_PAGE
  return filteredRuns.value.slice(s, s + PER_PAGE)
})
const pageButtons = computed(function () {
  if (totalPages.value <= 1) return []
  let s = Math.max(1, page.value - 3)
  let e = Math.min(totalPages.value, s + 6)
  if (e - s < 6) s = Math.max(1, e - 6)
  const out = []
  if (s > 1) {
    out.push(1)
    if (s > 2) out.push('...')
  }
  for (let i = s; i <= e; i++) out.push(i)
  if (e < totalPages.value) {
    if (e < totalPages.value - 1) out.push('...')
    out.push(totalPages.value)
  }
  return out
})

const issueUrl = computed(function () {
  const fr = activeFlowRun.value
  if (!fr || !props.data.repo_key) return ''
  const num = String(fr.issue_id || '').replace(/^#/, '')
  return G._vcsUrl(props.data.repo_key, '/issues/' + num)
})

// Issue #4236：表格空态与顶部提示条同源——数量 N 直接取 tasks_without_events
const tweTotal = computed(function () {
  return (props.data.tasks_without_events || []).length
})
const hasTasksWithoutEvents = computed(function () {
  return !!props.data.has_tasks_without_events || tweTotal.value > 0
})
const hasAppliedQuery = computed(function () {
  return !!String(appliedQuery.value || '').trim()
})
const emptyState = computed(function () {
  if (pageRuns.value.length > 0) return { title: '', hint: '' }
  if (hasTasksWithoutEvents.value) {
    return {
      title: t('pipeline.empty_no_events_title'),
      hint: t('pipeline.empty_no_events_hint', { count: tweTotal.value }),
    }
  }
  if (hasAppliedQuery.value) {
    return {
      title: t('pipeline.empty_no_match_title'),
      hint: t('pipeline.empty_no_match_hint'),
    }
  }
  return { title: t('pipeline.empty_no_records_title'), hint: '' }
})

function applySearch() {
  appliedQuery.value = query.value
  page.value = 1
  clampPage()
}
function ownerRepo() {
  let rk = (pipeData.value && pipeData.value.repo_key) || (props.data && props.data.repo_key) || ''
  rk = stripRepoPrefix(rk)
  const i = rk.indexOf('/')
  if (i < 0) return ['', '']
  return [rk.slice(0, i), rk.slice(i + 1)]
}
function rkQuery() {
  const rk = (pipeData.value && pipeData.value.repo_key) || (props.data && props.data.repo_key) || ''
  return String(rk).indexOf(':') > 0 ? '?repo_key=' + encodeURIComponent(rk) : ''
}

const busyRunId = ref('')
const busyAction = ref('')

function canStopRun(fr) {
  return !!(fr && (fr.status === 'running' || fr.status === 'pending' || fr.status === 'awaiting_approval'))
}

function canDeleteRun(fr) {
  return !!(fr && (fr.status === 'completed' || fr.status === 'stopped' || fr.status === 'failed'))
}

function stopFlowRun(fr) {
  if (!fr || !fr.run_id || busyRunId.value) return
  const pair = ownerRepo()
  if (!pair[0] || !pair[1]) return
  const label = (fr.issue_id || fr.run_id) + (fr.title ? ' · ' + fr.title : '')
  if (
    !window.confirm(
      '确定立即终止工作流 ' + label + ' 吗？运行中的 Agent 任务将被停止，后续步骤不会继续执行。'
    )
  ) {
    return
  }
  busyRunId.value = fr.run_id
  busyAction.value = 'stop'
  G.API.post(
    '/pipeline/' +
      encodeURIComponent(pair[0]) +
      '/' +
      encodeURIComponent(pair[1]) +
      '/flow-runs/' +
      encodeURIComponent(fr.run_id) +
      '/stop' +
      rkQuery(),
    {}
  )
    .then(function () {
      const d = pipeData.value || {}
      const updated = (d.flow_runs || []).map(function (item) {
        if (item.run_id !== fr.run_id) return item
        const nextStates = Object.assign({}, item.step_states || {})
        Object.keys(nextStates).forEach(function (k) {
          if (nextStates[k] && nextStates[k].status === 1) {
            nextStates[k] = Object.assign({}, nextStates[k], { status: 4 })
          }
        })
        return Object.assign({}, item, { status: 'stopped', step_states: nextStates })
      })
      pipeData.value = Object.assign({}, d, {
        flow_runs: updated,
        active_count: updated.filter(function (x) {
          return x.status === 'running' || x.status === 'pending' || x.status === 'awaiting_approval'
        }).length,
      })
      if (G.app && G.app.showToast) G.app.showToast('工作流已终止')
      refreshFirstScreen()
    })
    .catch(function (err) {
      const msg = (err && err.message) || '终止工作流失败'
      if (G.app && G.app.showToast) G.app.showToast(msg)
    })
    .finally(function () {
      busyRunId.value = ''
      busyAction.value = ''
    })
}

function deleteFlowRun(fr) {
  if (!fr || !fr.run_id || busyRunId.value || !canDeleteRun(fr)) return
  const pair = ownerRepo()
  if (!pair[0] || !pair[1]) return
  const label = (fr.issue_id || fr.run_id) + (fr.title ? ' · ' + fr.title : '')
  if (!window.confirm('确定删除工作流记录 ' + label + ' 吗？此操作不可恢复。')) {
    return
  }
  busyRunId.value = fr.run_id
  busyAction.value = 'delete'
  G.API.del(
    '/pipeline/' +
      encodeURIComponent(pair[0]) +
      '/' +
      encodeURIComponent(pair[1]) +
      '/flow-runs/' +
      encodeURIComponent(fr.run_id) +
      rkQuery()
  )
    .then(function () {
      const d = pipeData.value || {}
      const remaining = (d.flow_runs || []).filter(function (item) {
        return item.run_id !== fr.run_id
      })
      pipeData.value = Object.assign({}, d, {
        flow_runs: remaining,
        active_count: remaining.filter(function (x) {
          return x.status === 'running' || x.status === 'pending' || x.status === 'awaiting_approval'
        }).length,
        today_count: remaining.length,
        failed_count: remaining.filter(function (x) {
          return x.status === 'failed'
        }).length,
      })
      if (activeRunIdx.value >= remaining.length) {
        activeRunIdx.value = Math.max(0, remaining.length - 1)
      }
      selectedStepId.value = ''
      viewMode.value = 'list'
      clampPage()
      if (G.app && G.app.showToast) G.app.showToast('工作流记录已删除')
      refreshFirstScreen()
    })
    .catch(function (err) {
      const msg = (err && err.message) || '删除工作流记录失败'
      if (G.app && G.app.showToast) G.app.showToast(msg)
    })
    .finally(function () {
      busyRunId.value = ''
      busyAction.value = ''
    })
}
// ── 静默轮询——重派/新终态到达后卡片状态自动刷新 ──
function anyRunning() {
  return flowRuns.value.some(function (fr) {
    return fr.status === 'running' || fr.status === 'pending' || fr.status === 'awaiting_approval'
  })
}
function refreshFirstScreen() {
  const d = pipeData.value
  if (!d) return
  const pair = ownerRepo()
  if (!pair[0] || !pair[1]) return
  const rk = d.repo_key || (pair[0] + '/' + pair[1])
  const prevRunId = activeFlowRun.value && activeFlowRun.value.run_id
  G.API.get('/pipeline/flow-runs?repo_key=' + encodeURIComponent(rk))
    .then(function (r) {
      if ((G.window._currentView !== 'pipe' && G.window._currentView !== 'event') || !r) return
      const nextRuns = Array.isArray(r.flow_runs) ? r.flow_runs : d.flow_runs || []
      pipeData.value = Object.assign({}, d, {
        flow_runs: nextRuns,
        active_count: r.active_count !== undefined ? r.active_count : d.active_count,
        today_count: r.today_count !== undefined ? r.today_count : d.today_count,
        failed_count: r.failed_count !== undefined ? r.failed_count : d.failed_count,
      })
      if (prevRunId) {
        const nextIdx = nextRuns.findIndex((x) => x && x.run_id === prevRunId)
        if (nextIdx >= 0) {
          activeRunIdx.value = nextIdx
        } else if (activeRunIdx.value >= nextRuns.length) {
          activeRunIdx.value = Math.max(0, nextRuns.length - 1)
        }
      } else if (activeRunIdx.value >= nextRuns.length) {
        activeRunIdx.value = Math.max(0, nextRuns.length - 1)
      }
      // 若当前选中的步骤正在执行或刚切入终态，静默刷新其事件详情（原地更新，绝不卸载 EventView 或清空日志）
      const st = selectedStep.value
      if (st && st.seq) {
        const cached = stepFullEventCache.value[String(st.seq)]
        const cachedSt = cached && cached.data && cached.data.status
        const stepDone = st.status === 2 || st.status === 3 || st.status === 4
        if (cached && cached.data && (cachedSt === 'running' || cachedSt === 'pending' || (stepDone && cachedSt !== 'completed' && cachedSt !== 'failed' && cachedSt !== 'stopped'))) {
          fetchStepFullEvent(st.seq, true)
        }
      }
    })
    .catch(function () {
      /* 静默：下一轮再试 */
    })
}
function goPage(p) {
  page.value = Math.min(Math.max(1, p), totalPages.value)
  clampPage()
}
function prevPage() {
  goPage(page.value - 1)
}
function nextPage() {
  goPage(page.value + 1)
}
function clampPage() {
  if (page.value > totalPages.value) page.value = 1
  if (page.value < 1) page.value = 1
}

function fmtDur(d) {
  return d ? (d >= 60 ? Math.floor(d / 60) + 'm ' + Math.round(d % 60) + 's' : d + 's') : '—'
}
function rowIssueUrl(p) {
  const prMatch = String(p.issue_id || '').match(/^PR#(\d+)$/)
  const num = String(p.issue_id || '').replace(/^#/, '')
  if (prMatch) return G._vcsUrl(props.data.repo_key || '', '/pull/' + prMatch[1])
  if (num) return G._vcsUrl(props.data.repo_key || '', '/issues/' + num)
  return ''
}
// focusIssueNum parity: preselect the issue's Flow run and optionally highlight step
function focus(num, stage) {
  const target = String(num || '').replace(/^#/, '')
  const rIdx = flowRuns.value.findIndex(function (fr) {
    return (
      String(fr.issue_number || '').replace(/^#/, '') === target ||
      String(fr.issue_id || '').replace(/^#/, '') === target
    )
  })
  if (rIdx >= 0) {
    activeRunIdx.value = rIdx
    const fr = flowRuns.value[rIdx]
    const fIdx = filteredRuns.value.indexOf(fr)
    if (fIdx >= 0) page.value = Math.floor(fIdx / PER_PAGE) + 1
    clampPage()
    if (stage && fr && fr.step_states && fr.step_states[stage]) {
      selectedStepId.value = stage
      if (fr.step_states[stage].seq) fetchStepFullEvent(fr.step_states[stage].seq)
    } else {
      selectFlowRun(fr)
    }
    viewMode.value = 'detail'
  }
}
defineExpose({ focus, focusEventSeq })
// 换数据源（重新 renderPipeline）时重置分页与选中
watch(
  () => props.data,
  function (d) {
    pipeData.value = d
    page.value = 1
    activeRunIdx.value = 0
    loadRepoFlowScenes()
  }
)
onMounted(function () {
  loadRepoFlowScenes()
  if (props.initialFocusSeq) {
    focusEventSeq(props.initialFocusSeq)
  } else if (props.snapshotOnly && activeFlowRun.value) {
    selectFlowRun(activeFlowRun.value)
    viewMode.value = 'detail'
  }
  // 有进行中的工作流时每 5s 静默刷新，确保多节点与整体状态实时共享
  pollTimer = setInterval(function () {
    if (props.snapshotOnly) return
    if (G.window._currentView !== 'pipe' && G.window._currentView !== 'event') return
    if (anyRunning()) refreshFirstScreen()
  }, 5000)
})
onBeforeUnmount(function () {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = null
  }
})
</script>

<style scoped>
.pl {
  display: flex;
  flex-direction: column;
  min-height: calc(100vh - 120px);
  height: auto;
  overflow: visible;
  gap: 12px;
  padding-bottom: 24px;
  font-family: var(--f-family);
}
.pl__flow-card {
  background: var(--c-bg-elevated);
  border: 1px solid var(--glass-border);
  border-radius: 18px;
  box-shadow: var(--shadow-1);
  flex-shrink: 0;
  overflow: hidden;
}
.pl__flow-hdr {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 14px 24px 6px;
}
.pl__flow-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--c-text);
}
.pl__flow-title a,
.pl__flow-sub a {
  color: var(--c-accent);
  text-decoration: underline;
}
.pl__flow-sub {
  font-size: 11px;
  color: var(--c-text-3);
  margin-top: 3px;
}
.pl__flow-sub .sub-title {
  color: var(--c-text-2);
  font-weight: 500;
}
.pl__flow-sub b {
  color: var(--c-accent);
}
.pl__stats {
  display: flex;
  gap: 6px;
}
.pl__stat {
  text-align: center;
  padding: 4px 14px;
  background: var(--c-bg);
  border-radius: 10px;
  min-width: 56px;
}
.pl__stat .v {
  font-size: 16px;
  font-weight: 700;
  line-height: 1.1;
}
.pl__stat .v.ok {
  color: var(--c-success);
}
.pl__stat .v.accent {
  color: var(--c-accent);
}
.pl__stat .v.err {
  color: var(--c-danger);
}
.pl__stat .l {
  font-size: 9px;
  color: var(--c-text-3);
  margin-top: 1px;
}
.pl__nd-radar {
  position: absolute;
  inset: 0;
  border-radius: 14px;
  pointer-events: none;
  z-index: 0;
  animation: plRadar 3s linear infinite;
}
@keyframes plRadar {
  from {
    transform: rotate(0deg);
  }
  to {
    transform: rotate(360deg);
  }
}
.pl__search-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
  flex-shrink: 0;
  padding: 6px 24px;
}
.pl__filter-chips {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
.pl__fchip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 4px 10px;
  border-radius: 999px;
  border: 1px solid var(--glass-border);
  background: var(--c-bg-elevated);
  color: var(--c-text-2);
  font-size: 12px;
  cursor: pointer;
  transition: all 0.15s;
}
.pl__fchip:hover {
  border-color: var(--c-accent);
  color: var(--c-accent);
}
.pl__fchip.is-active {
  background: var(--c-accent);
  border-color: var(--c-accent);
  color: var(--on-accent, #fff);
  font-weight: 600;
}
.pl__fchip.is-active .pl__fchip-cnt {
  background: rgba(255, 255, 255, 0.22);
  color: inherit;
}
.pl__fchip-cnt {
  font-size: 10px;
  padding: 0 5px;
  border-radius: 999px;
  background: rgba(120, 120, 128, 0.14);
}
.pl__search-wrap {
  position: relative;
  flex: 0 1 300px;
}
.pl__search-ic {
  position: absolute;
  left: 10px;
  top: 50%;
  transform: translateY(-50%);
  font-size: 12px;
  color: var(--c-text-3);
  pointer-events: none;
}
.pl__search-wrap input {
  width: 100%;
  padding: 5px 10px 5px 30px;
  border: 1px solid var(--glass-border);
  border-radius: 8px;
  font-size: 12px;
  background: var(--c-bg-elevated);
  color: var(--c-text);
  outline: none;
  transition:
    border-color 0.2s,
    box-shadow 0.2s;
}
.pl__search-wrap input:focus {
  border-color: var(--c-accent);
}
.pl__table-card {
  background: var(--c-bg-elevated);
  border: 1px solid var(--glass-border);
  border-radius: 18px;
  box-shadow: var(--shadow-1);
  display: flex;
  flex-direction: column;
  flex: 0 0 auto;
  overflow: hidden;
  min-height: 220px;
  max-height: 460px;
}
.pl__table-wrap {
  flex: 1;
  overflow-y: auto;
  overflow-x: auto;
  min-height: 0;
}
.pl__table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
}
.pl__table th {
  text-align: left;
  padding: 10px 14px;
  font-weight: 500;
  color: var(--c-text-3);
  border-bottom: 1px solid var(--glass-border);
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: 0.4px;
  position: sticky;
  top: 0;
  background: var(--c-bg-elevated);
  z-index: 1;
}
.pl__table td {
  padding: 10px 14px;
  border-bottom: 1px solid var(--glass-border);
}
.pl__table tbody tr {
  cursor: pointer;
  transition: background 0.12s;
}
.pl__table tbody tr:hover td {
  background: var(--c-bg);
}
/* Issue #4236：表格空态行不参与选中/hover 交互 */
.pl__table tbody tr.pl__empty-row {
  cursor: default;
}
.pl__table tbody tr.pl__empty-row:hover td {
  background: transparent;
}
.pl__empty {
  padding: 40px 16px;
  text-align: center;
}
.pl__empty-title {
  font-size: 13px;
  font-weight: 500;
  color: var(--c-text-2);
}
.pl__empty-hint {
  margin-top: 6px;
  font-size: 11px;
  color: var(--c-text-3);
}
.pl__table tbody tr.sel td {
  background: var(--c-accent-soft);
  font-weight: 500;
}
.pl__table tbody tr:last-child td {
  border-bottom: none;
}
.pl__table a {
  color: var(--c-accent);
  text-decoration: underline;
  font-size: 11px;
}
.pl__table .dim {
  color: var(--c-text-3);
}
.pl__table .tg {
  font-size: 10px;
  margin-right: 2px;
}
.pl__pager {
  display: flex;
  align-items: center;
  gap: 3px;
  flex-shrink: 0;
  justify-content: flex-end;
  padding: 0 24px 4px;
}
.pl__pbtn {
  padding: 2px 7px;
  border-radius: 6px;
  border: 1px solid var(--glass-border);
  font-size: 10px;
  background: var(--c-bg-elevated);
  color: var(--c-text-2);
  cursor: pointer;
  transition: all 0.12s;
  line-height: 1.4;
}
.pl__pbtn:hover {
  border-color: var(--c-accent);
  color: var(--c-accent);
}
.pl__pbtn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
.pl__pbtn.act {
  border-color: var(--c-accent);
  background: var(--c-accent);
  color: var(--on-accent);
  font-weight: 600;
}
.pl__pager .dots {
  color: var(--c-text-3);
  padding: 0 2px;
}
.pl__pager .pager-info {
  color: var(--c-text-3);
  margin-left: 8px;
  font-size: 10px;
}

/* 暗色档徽章（2026-11-20 主人反馈：issue 号 / 场景 / agent 一栏在暗色下不像一套语言）
 * 旧档来自 legacy app.css：20% 低透底（片底/卡片对比只有 1.08–1.20 = 无形）+ 400 档亮粉字，
 * 深色卡片上只剩「发光小字」，既没有形状也不是这套深色语言。
 * 改成与运行时页同一套口径：同色相 18% 底 + 34% 同色 inset 环 + 55%↔白提亮字；
 * 浅色档一个字节不动（仍由 app.css 的 pastel 档负责）。 */
:root[data-theme-mode='dark'] .pl .tg-v { --pl-tag: #e86aa8; }
:root[data-theme-mode='dark'] .pl .tg-i { --pl-tag: #ff7a70; }
:root[data-theme-mode='dark'] .pl .tg-c { --pl-tag: #6fb4ff; }
:root[data-theme-mode='dark'] .pl .tg-q { --pl-tag: #b39bf2; }
:root[data-theme-mode='dark'] .pl .tg-s { --pl-tag: #ffc66e; }
:root[data-theme-mode='dark'] .pl .tg-ch { --pl-tag: #67cbe8; }
:root[data-theme-mode='dark'] .pl :is(.tg-v, .tg-i, .tg-c, .tg-q, .tg-s, .tg-ch) {
  background: color-mix(in srgb, var(--pl-tag) 18%, transparent) !important;
  box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--pl-tag) 34%, transparent);
  color: color-mix(in srgb, var(--pl-tag) 55%, #fff) !important;
}
@media (prefers-color-scheme: dark) {
  :root[data-theme-mode='auto'] .pl .tg-v { --pl-tag: #e86aa8; }
  :root[data-theme-mode='auto'] .pl .tg-i { --pl-tag: #ff7a70; }
  :root[data-theme-mode='auto'] .pl .tg-c { --pl-tag: #6fb4ff; }
  :root[data-theme-mode='auto'] .pl .tg-q { --pl-tag: #b39bf2; }
  :root[data-theme-mode='auto'] .pl .tg-s { --pl-tag: #ffc66e; }
  :root[data-theme-mode='auto'] .pl .tg-ch { --pl-tag: #67cbe8; }
  :root[data-theme-mode='auto'] .pl :is(.tg-v, .tg-i, .tg-c, .tg-q, .tg-s, .tg-ch) {
    background: color-mix(in srgb, var(--pl-tag) 18%, transparent) !important;
    box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--pl-tag) 34%, transparent);
    color: color-mix(in srgb, var(--pl-tag) 55%, #fff) !important;
  }
}
/* 流水线顶部动态 Flow 图 */
.pl__flow-canvas-wrap {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.pl__flow-canvas-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.pl__flow-scene-pill {
  font-size: 12px;
  font-weight: 600;
  padding: 2px 10px;
  border-radius: 999px;
  background: rgba(59, 130, 246, 0.1);
  color: #2563eb;
}
.pl__flow-edit-btn {
  border: 1px solid var(--bd, rgba(0, 0, 0, 0.12));
  background: var(--bg1, #fff);
  color: var(--t2, #475569);
  font-size: 12px;
  padding: 3px 10px;
  border-radius: 7px;
  cursor: pointer;
}
.pl__flow-stage-scroll {
  overflow: auto;
  border-radius: 10px;
  border: 1px solid var(--bd, rgba(0, 0, 0, 0.08));
  background: var(--bg2, rgba(15, 23, 42, 0.02));
  background-image: radial-gradient(rgba(100, 116, 139, 0.18) 1px, transparent 1px);
  background-size: 16px 16px;
}
.pl__flow-stage {
  position: relative;
}
.pl__flow-svg {
  position: absolute;
  inset: 0;
  pointer-events: none;
}
.pl__flow-edge {
  color: #94a3b8;
}
.pl__flow-edge.is-active {
  color: #2563eb;
}
.pl__flow-edge.is-decide {
  color: #7c3aed;
}
.pl__flow-edge.is-decide .pl__flow-edge-line {
  stroke-dasharray: 5 4;
}
.pl__flow-edge-line {
  fill: none;
  stroke: currentColor;
  stroke-width: 1.8;
}
.pl__flow-edge-pill {
  fill: var(--bg1, #fff);
  stroke: currentColor;
  stroke-width: 1;
}
.pl__flow-edge-txt {
  font-size: 10px;
  fill: currentColor;
}
.pl__fnd {
  position: absolute;
  border-radius: 10px;
  border: 1px solid var(--bd, rgba(0, 0, 0, 0.1));
  background: var(--bg1, #fff);
  padding: 9px 11px;
  box-shadow: 0 3px 10px rgba(15, 23, 42, 0.06);
  overflow: hidden;
  cursor: pointer;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
}
.pl__fnd.is-dim {
  opacity: 0.62;
}
.pl__fnd.is-run {
  border-color: rgba(59, 130, 246, 0.55);
  box-shadow: 0 0 0 2px rgba(59, 130, 246, 0.16);
}
.pl__fnd.is-done {
  border-color: rgba(34, 197, 94, 0.45);
}
.pl__fnd.is-err {
  border-color: rgba(239, 68, 68, 0.5);
}
.pl__fnd.is-off {
  opacity: 0.38;
}
.pl__fnd.is-selected {
  border-color: #2563eb;
  box-shadow: 0 0 0 2px rgba(37, 99, 235, 0.28);
}
.pl__run-badge {
  display: inline-block;
  margin-left: 6px;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  background: var(--bg2, #f1f5f9);
  color: var(--t2, #475569);
}
.pl__run-badge.is-sm {
  margin-left: 0;
  margin-top: 3px;
  padding: 1px 6px;
  font-size: 10px;
}
.pl__run-badge.is-running {
  background: rgba(59, 130, 246, 0.12);
  color: #2563eb;
}
.pl__run-badge.is-completed {
  background: rgba(34, 197, 94, 0.12);
  color: #15803d;
}
.pl__run-badge.is-stopped {
  background: rgba(245, 158, 11, 0.14);
  color: #b45309;
}
.pl__run-badge.is-failed {
  background: rgba(239, 68, 68, 0.12);
  color: #dc2626;
}
.pl__flow-hint {
  font-size: 11px;
  color: var(--t3, #64748b);
}
.pl__step-detail {
  margin-top: 12px;
  padding: 12px 14px;
  border-radius: 10px;
  border: 1px solid var(--bd, rgba(0, 0, 0, 0.08));
  background: var(--bg1, #fff);
}
.pl__step-detail-hdr {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}
.pl__step-detail-title {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
}
.pl__step-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
}
.pl__step-kind {
  font-size: 11px;
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--bg2, #f1f5f9);
  color: var(--t2, #475569);
}
.pl__step-st {
  font-size: 12px;
  font-weight: 600;
}
.pl__step-detail-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}
.pl__step-close {
  border: none;
  background: transparent;
  cursor: pointer;
  color: var(--t3, #64748b);
  font-size: 13px;
  padding: 2px 6px;
}
.pl__step-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 14px;
  font-size: 12px;
  color: var(--t2, #475569);
  margin-bottom: 8px;
}
.pl__step-summary {
  font-size: 12px;
  color: var(--t1, #1e293b);
  background: var(--bg2, #f8fafc);
  border-radius: 8px;
  padding: 8px 10px;
  white-space: pre-wrap;
  word-break: break-word;
}
.pl__step-pre {
  margin: 8px 0 0;
  padding: 10px;
  border-radius: 8px;
  background: #0f172a;
  color: #e2e8f0;
  font-size: 11px;
  max-height: 220px;
  overflow: auto;
  white-space: pre-wrap;
  word-break: break-word;
}
.pl__step-muted {
  font-size: 12px;
  color: var(--t3, #64748b);
  margin-top: 6px;
}
.pl__step-err {
  font-size: 12px;
  color: #dc2626;
  margin-top: 6px;
}
.pl__trig-pill {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 6px;
  font-size: 11px;
  background: rgba(245, 158, 11, 0.1);
  color: #b45309;
}
.pl__prog-txt {
  font-size: 12px;
  font-weight: 600;
  color: var(--t2, #475569);
}
.pl__fnd-bar {
  position: absolute;
  left: 0;
  right: 0;
  top: 0;
  height: 3px;
}
.pl__fnd-head {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: 12px;
  font-weight: 600;
}
.pl__fnd-ic {
  font-size: 13px;
  flex-shrink: 0;
}
.pl__fnd-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.pl__fnd-sub {
  font-size: 11px;
  color: var(--t3, #64748b);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.pl__fnd-status {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: 11px;
  color: var(--t2, #475569);
}
.pl__fnd-status .d {
  width: 6px;
  height: 6px;
  border-radius: 50%;
}
.pl__flow-hdr-right {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-shrink: 0;
}
.pl__flow-actions {
  display: flex;
  align-items: center;
  gap: 6px;
}
.pl__act-cell {
  white-space: nowrap;
  text-align: right;
}
.pl__act-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 9px;
  border-radius: 7px;
  font-size: 11px;
  font-weight: 500;
  cursor: pointer;
  border: 1px solid transparent;
  background: transparent;
  transition: background 0.15s, border-color 0.15s, opacity 0.15s;
}
.pl__act-btn + .pl__act-btn {
  margin-left: 5px;
}
.pl__act-btn.is-lg {
  padding: 5px 11px;
  font-size: 12px;
  border-radius: 8px;
}
.pl__act-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
.pl__act-btn.is-stop {
  color: #b45309;
  border-color: rgba(245, 158, 11, 0.4);
  background: rgba(245, 158, 11, 0.1);
}
.pl__act-btn.is-stop:hover:not(:disabled) {
  background: rgba(245, 158, 11, 0.2);
  border-color: rgba(245, 158, 11, 0.65);
}
.pl__act-btn.is-del {
  color: #dc2626;
  border-color: rgba(239, 68, 68, 0.35);
  background: rgba(239, 68, 68, 0.08);
}
.pl__act-btn.is-del:hover:not(:disabled) {
  background: rgba(239, 68, 68, 0.16);
  border-color: rgba(239, 68, 68, 0.6);
}
.pl__fnd.is-stopped {
  border-color: rgba(245, 158, 11, 0.55);
  background: rgba(245, 158, 11, 0.06);
}
.pl__ctx-box {
  margin-top: 8px;
  border: 1px solid var(--bd, rgba(0, 0, 0, 0.08));
  border-radius: 8px;
  background: var(--bg2, #f8fafc);
  padding: 6px 10px;
  font-size: 12px;
}
.pl__ctx-badge {
  font-size: 10px;
  font-weight: 500;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(59, 130, 246, 0.12);
  color: #2563eb;
}
.pl__ctx-body {
  margin-top: 8px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.pl__ctx-lbl {
  font-size: 11px;
  font-weight: 600;
  color: var(--t2, #475569);
  margin-bottom: 4px;
}
.pl__ctx-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}
.pl__ctx-chip {
  font-size: 11px;
  padding: 2px 7px;
  border-radius: 6px;
  background: var(--bg1, #fff);
  border: 1px solid var(--bd, rgba(0, 0, 0, 0.08));
  color: var(--t1, #1e293b);
  word-break: break-all;
}
.pl__ctx-item {
  background: var(--bg1, #fff);
  border: 1px solid var(--bd, rgba(0, 0, 0, 0.06));
  border-radius: 6px;
  padding: 6px 8px;
  margin-bottom: 5px;
}
.pl__ctx-item-hdr {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  margin-bottom: 3px;
}
.pl__ctx-meta {
  color: var(--t3, #64748b);
  font-family: monospace;
  font-size: 10px;
}
.pl__ctx-item-txt {
  font-size: 11px;
  color: var(--t2, #475569);
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 120px;
  overflow: auto;
}
.pl__ctx-raw > summary {
  cursor: pointer;
  font-size: 11px;
  color: #2563eb;
  user-select: none;
}
.pl__step-tabs {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 8px 0;
  border-bottom: 1px solid var(--glass-border, rgba(0, 0, 0, 0.08));
  padding-bottom: 6px;
}
.pl__step-tab {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 4px 10px;
  border-radius: 7px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--c-text-2, #6e6e73);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  transition: all 0.15s;
}
.pl__step-tab:hover {
  background: color-mix(in srgb, var(--c-accent, #0071e3) 8%, transparent);
  color: var(--c-text, #1d1d1f);
}
.pl__step-tab.is-active {
  background: color-mix(in srgb, var(--c-accent, #0071e3) 12%, transparent);
  border-color: color-mix(in srgb, var(--c-accent, #0071e3) 30%, transparent);
  color: var(--c-accent, #0071e3);
  font-weight: 600;
}
.pl__ctx-box--tab {
  margin-top: 4px;
}
.pl__act-btn.is-view {
  border-color: color-mix(in srgb, var(--c-accent, #0071e3) 40%, transparent);
  color: var(--c-accent, #0071e3);
  background: transparent;
}
.pl__act-btn.is-view:hover {
  background: var(--c-accent, #0071e3);
  color: #fff;
}
.pl__step-seq {
  font-size: 11px;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  color: var(--c-text-3, #86868b);
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(120, 120, 128, 0.12);
}
.pl__step-workbench {
  margin-top: 8px;
  min-width: 0;
  max-width: 100%;
}
.pl__flow-edge-pill-g.is-clickable {
  cursor: pointer;
}
.pl__flow-edge-pill-g.is-clickable:hover .pl__flow-edge-pill {
  stroke: var(--c-accent, #0071e3);
  stroke-width: 1.5;
}
.pl__ctx-sub {
  font-size: 11px;
  font-weight: 600;
  color: var(--t3, #64748b);
  margin: 6px 0 4px;
}
.pl__ctx-out-sec {
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px dashed var(--bd, rgba(0, 0, 0, 0.1));
}
.pl__dec-pill {
  font-size: 10px;
  padding: 1px 6px;
  border-radius: 999px;
  font-weight: 600;
}
.pl__dec-pill.is-pass {
  background: rgba(16, 185, 129, 0.14);
  color: #059669;
}
.pl__dec-pill.is-fail {
  background: rgba(239, 68, 68, 0.14);
  color: #dc2626;
}
.pl__dec-pill.is-wait {
  background: rgba(245, 158, 11, 0.14);
  color: #d97706;
}
.pl__dec-box {
  display: flex;
  flex-direction: column;
  gap: 10px;
  margin-top: 6px;
}
.pl__dec-banner {
  border-radius: 10px;
  padding: 10px 12px;
  border: 1px solid var(--bd, rgba(0, 0, 0, 0.08));
  background: var(--bg2, #f8fafc);
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.pl__dec-banner.is-pass {
  border-color: rgba(16, 185, 129, 0.35);
  background: rgba(16, 185, 129, 0.07);
}
.pl__dec-banner.is-fail {
  border-color: rgba(239, 68, 68, 0.35);
  background: rgba(239, 68, 68, 0.07);
}
.pl__dec-banner.is-wait {
  border-color: rgba(245, 158, 11, 0.35);
  background: rgba(245, 158, 11, 0.07);
}
.pl__dec-banner-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.pl__dec-verdict {
  font-size: 13px;
  font-weight: 700;
}
.pl__dec-mode {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(120, 120, 128, 0.12);
  color: var(--t2, #475569);
}
.pl__dec-row {
  font-size: 12px;
  color: var(--t1, #1e293b);
  line-height: 1.5;
}
.pl__dec-k {
  color: var(--t3, #64748b);
}
.pl__ctx-chip.is-hit {
  border-color: rgba(16, 185, 129, 0.5);
  background: rgba(16, 185, 129, 0.12);
  color: #047857;
  font-weight: 600;
}
.pl__dec-think-sec {
  border: 1px solid var(--bd, rgba(0, 0, 0, 0.08));
  border-radius: 10px;
  padding: 10px 12px;
  background: var(--bg2, #f8fafc);
}
.pl__dec-thought-item {
  background: var(--bg1, #fff);
  border: 1px solid var(--bd, rgba(0, 0, 0, 0.06));
  border-radius: 8px;
  padding: 8px 10px;
  margin-top: 6px;
}
.pl__dec-thought-idx {
  font-size: 11px;
  font-weight: 600;
  color: #2563eb;
  margin-bottom: 4px;
}
.pl__dec-thought-pre {
  margin: 0;
  font-size: 12px;
  line-height: 1.55;
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 260px;
  overflow: auto;
  font-family: inherit;
  color: var(--t1, #1e293b);
}
.pl__dec-thought-fallback {
  background: var(--bg1, #fff);
  border: 1px solid var(--bd, rgba(0, 0, 0, 0.06));
  border-radius: 8px;
  padding: 8px 10px;
  margin-top: 6px;
}
.pl__step-loading {
  padding: 20px;
  text-align: center;
}
.pl__list-hdr {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
  padding: 14px 20px;
  background: var(--c-bg-elevated);
  border: 1px solid var(--glass-border);
  border-radius: 16px;
  box-shadow: var(--shadow-1);
}
.pl__table-card--full {
  flex: 1;
  max-height: none;
  min-height: 360px;
}
.pl__detail-topbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
}
.pl__back-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 5px 12px;
  border-radius: 999px;
  border: 1px solid var(--glass-border);
  background: var(--c-bg-elevated);
  color: var(--c-text);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  transition: border-color 0.15s, color 0.15s;
}
.pl__back-btn:hover {
  border-color: var(--c-accent);
  color: var(--c-accent);
}
.pl__snap-banner {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 12px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 600;
  background: rgba(245, 158, 11, 0.14);
  color: #b45309;
  border: 1px solid rgba(245, 158, 11, 0.3);
}
.pl__snap-tag {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 10px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 500;
  background: rgba(59, 130, 246, 0.1);
  color: #1d4ed8;
}
.pl__snap-mini {
  display: inline-block;
  margin-left: 4px;
  padding: 1px 5px;
  border-radius: 4px;
  font-size: 10px;
  font-weight: 600;
  background: rgba(245, 158, 11, 0.14);
  color: #b45309;
}
.pl__row-err {
  margin-top: 2px;
  font-size: 11px;
  color: #dc2626;
  max-width: 240px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.pl__runid-btn {
  display: inline-flex;
  align-items: center;
  padding: 1px 6px;
  border-radius: 5px;
  border: 1px solid var(--glass-border);
  background: transparent;
  color: var(--c-text-2, #6e6e73);
  font-size: 11px;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  cursor: pointer;
}
.pl__runid-btn:hover {
  border-color: var(--c-accent);
  color: var(--c-accent);
}
.pl__run-diagbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
  padding: 10px 14px;
  margin: 0 0 12px;
  border-radius: 12px;
  font-size: 12px;
  line-height: 1.5;
}
.pl__run-diagbar.is-err {
  background: rgba(239, 68, 68, 0.09);
  border: 1px solid rgba(239, 68, 68, 0.28);
  color: #b91c1c;
}
.pl__run-diagbar.is-warn {
  background: rgba(245, 158, 11, 0.1);
  border: 1px solid rgba(245, 158, 11, 0.3);
  color: #b45309;
}
.pl__run-diag-main {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
  flex: 1;
}
.pl__run-diag-msg {
  font-size: 11px;
  opacity: 0.9;
  word-break: break-word;
}
.pl__run-diag-btn {
  padding: 4px 10px;
  border-radius: 8px;
  border: 1px solid currentColor;
  background: transparent;
  color: inherit;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
}
.pl__run-diag-btn:hover {
  background: rgba(0, 0, 0, 0.06);
}
.pl__fnd-meta {
  margin-left: auto;
  font-size: 10px;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  color: var(--c-text-3, #86868b);
}
.pl__step-rawjson {
  margin-top: 10px;
}
</style>
