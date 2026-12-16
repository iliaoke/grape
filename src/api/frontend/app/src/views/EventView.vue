<template>
  <div class="ev" :class="{ 'ev--embedded': props.embedded }">
    <!-- Issue #3812：会话失效软横幅（保留页面，给明确的重新登录入口） -->
    <div v-if="sessionExpired && !props.embedded" class="ev-session-banner">
      <span>⚠ {{ tb('session_expired') }}</span>
      <button class="bt bt-p bt-s" @click="relogin">{{ tb('relogin') }}</button>
    </div>
    <template v-if="!props.embedded">
      <button v-if="backToTask" class="bt bt-o bt-s ev__back" @click="goBackToTask">
        ← {{ t('back_to_requirement') }}
      </button>
      <button v-else class="bt bt-o bt-s ev__back" @click="G.window.history.back()">
        ← {{ tc('back') }}
      </button>
    </template>

    <div
      id="evDetailGrid"
      class="ev__grid"
      :class="{ 'ev__grid--with-conv': convPanelVisible && convDrawerOpen }"
    >
      <!-- 左栏大框 -->
      <div class="cd ev__main">
        <!-- 顶部导航栏（内嵌单次触发工作台时隐藏跨触发历史翻页，严格限定在当前触发内） -->
        <div class="ev__navbar">
          <button
            v-if="!props.embedded"
            class="bt bt-o bt-s"
            :disabled="!data.prev_seq"
            :title="t('prev_event_title', { name: data.prev_agent || agentName })"
            @click="navEvent(data.prev_seq)"
          >
            ‹
          </button>
          <span class="ts t3 ev__seq"
            >Event #{{ data.seq || '—' }}
            <button
              v-if="data.seq"
              class="ev__seqcopy"
              :title="t('seq_copy_title')"
              @click="copySeq"
            >
              ⧉
            </button></span
          >
          <!-- Flow 事件：展示当前 Flow 节点与进度；非 Flow 历史事件回退旧五阶段 -->
          <template v-if="flowRun">
            <span class="ev__stagebadge ev__stagebadge--flow">
              <span
                class="ev__stagedot"
                :style="{ background: flowStatusColor(data.status) }"
              ></span>
              🤖 {{ agentName }}
            </span>
            <span class="ev__flowprogress">
              {{ flowRun.scene_name || 'Flow 流程' }} · {{ flowRun.steps_completed || 0 }}/{{ flowRun.steps_total || 0 }}
            </span>
          </template>
          <template v-else-if="isPipelineEvent">
            <span
              class="ev__stagebadge"
              :style="{ color: stageBadgeColor, borderColor: stageBadgeColor }"
              :title="stageHoverTitle"
            >
              <span class="ev__stagedot" :style="{ background: stageBadgeColor }"></span>
              {{ stageBadgeLabel }}
            </span>
            <span
              class="ev__ministage"
              :title="t('stage_progress_title')"
            >
              <span
                v-for="(node, i) in stageNodes"
                :key="nodeTag(node) || i"
                :class="['ev__minidot', 'ev__minidot--' + miniKind(node, i)]"
                :style="{ background: miniColor(node, i) }"
                :title="miniTitle(node)"
              ></span>
            </span>
          </template>
          <span v-else class="ev__nonpipeline">{{ t('non_pipeline_event') }}</span>
          <span v-if="!props.embedded && data.nav_scope === 'issue' && data.nav_issue_id" class="ts t3 ev__navscope"
            >{{ t('nav_same_issue', { id: data.nav_issue_id }) }}</span
          >
          <button
            v-if="!props.embedded"
            class="bt bt-o bt-s"
            :disabled="!data.next_seq"
            :title="t('next_event_title', { name: data.next_agent || agentName })"
            @click="navEvent(data.next_seq)"
          >
            ›
          </button>
          <span class="ev__navactions">
            <button
              v-if="data.status === 'failed'"
              class="bt bt-o bt-s"
              :title="t('btn_feedback_title')"
              @click="openFeedback"
            >
              {{ t('btn_feedback') }}
            </button>
            <button
              v-if="isPipelineEvent && !props.embedded"
              class="bt bt-o bt-s ev__pipelink"
              @click="goPipeline"
            >
              {{ t('pipeline_entry') }}
            </button>
          </span>
        </div>

        <!-- Flow 紧凑步骤条（独立 Event 页展示；嵌入 Pipeline 工作台时由上方 DAG 承担） -->
        <div v-if="flowAgentSteps.length && !props.embedded" class="ev__stepper">
          <div class="ev__stepper-meta">
            <span class="ev__stepper-scene">🤖 {{ (flowRun && flowRun.scene_name) || 'Flow 流程' }}</span>
            <span
              class="ev__fp-badge"
              :class="'is-' + ((flowRun && flowRun.status) || 'pending')"
            >
              {{ flowOverallStatusLabel }}
            </span>
            <span class="ts t3">
              {{ (flowRun && flowRun.steps_completed) || 0 }}/{{ (flowRun && flowRun.steps_total) || 0 }}
              <template v-if="flowRun && flowRun.duration"> · {{ flowRun.duration }}s</template>
            </span>
          </div>
          <div class="ev__stepper-track">
            <template v-for="(st, idx) in flowAgentSteps" :key="st.id">
              <span v-if="idx > 0" class="ev__stepper-arrow">→</span>
              <button
                type="button"
                class="ev__steppill"
                :class="[
                  'is-' + st.statusKey,
                  { 'is-current': st.isCurrent, 'is-clickable': st.seq > 0 },
                ]"
                :disabled="!(st.seq > 0 && !st.isCurrent)"
                :title="st.conclusionPreview || st.label"
                @click="st.seq > 0 && !st.isCurrent && navEvent(st.seq)"
              >
                <span class="ev__steppill-dot"></span>
                <span class="ev__steppill-idx">{{ st.index }}</span>
                <span class="ev__steppill-name">{{ st.label }}</span>
                <span v-if="st.duration != null" class="ev__steppill-dur">{{ st.duration }}s</span>
              </button>
            </template>
          </div>
        </div>

        <!-- 主工作区 3 Tab 栏（结果 / 日志 / 上下文） -->
        <div class="ev__tabs" role="tablist">
          <button
            type="button"
            role="tab"
            class="ev__tab"
            :class="{ 'is-active': activeTab === 'result' }"
            @click="switchTab('result')"
          >
            📋 结果
            <span class="ev__tab-pill" :class="'is-' + currentStatusKey">{{ currentStatusLabel }}</span>
          </button>
          <button
            type="button"
            role="tab"
            class="ev__tab"
            :class="{ 'is-active': activeTab === 'logs' }"
            @click="switchTab('logs')"
          >
            📜 日志
            <span v-if="data.status === 'running'" class="ev__tab-live">LIVE</span>
            <span v-else-if="taskLog.items.length" class="ev__tab-cnt">{{ taskLog.items.length }}</span>
          </button>
          <button
            type="button"
            role="tab"
            class="ev__tab"
            :class="{ 'is-active': activeTab === 'context' }"
            @click="switchTab('context')"
          >
            🔗 上下文
            <span v-if="stepContextBadgeCount > 0" class="ev__tab-cnt">{{ stepContextBadgeCount }}</span>
          </button>
          <button
            v-if="convPanelVisible"
            type="button"
            class="ev__tab-convbtn"
            :class="{ 'is-active': convDrawerOpen }"
            @click="convDrawerOpen = !convDrawerOpen"
          >
            💬 对话
            <span v-if="convMessages.length" class="ev__tab-cnt">{{ convMessages.length }}</span>
          </button>
        </div>

        <!-- 单一主滚动内容区（消除多层嵌套滚动条） -->
        <div class="ev__tabbody">
          <!-- Tab 1：结果（含内联路由决策卡 + 最终结论与产出） -->
          <div v-show="activeTab === 'result'" class="ev__tabpanel">
            <div v-if="showDecisionTab" class="ev__dec-banner" :class="'is-' + stepDecisionView.verdictKind" style="margin-bottom: 12px">
              <div class="ev__dec-banner-top">
                <span class="ev__dec-verdict">{{ stepDecisionView.verdictText }}</span>
                <div style="display: flex; align-items: center; gap: 8px">
                  <span class="ev__dec-mode">
                    {{ stepDecisionView.routingMode === 'agent_decide' ? '🤖 Agent 自主决策' : '⚡ 自动流转' }}
                  </span>
                  <button
                    v-if="resolvedTaskId"
                    type="button"
                    class="bt bt-o bt-s"
                    @click="openThinkingLogs"
                  >
                    🧠 查看思考日志
                  </button>
                </div>
              </div>
              <div v-if="stepDecisionView.targetsText" class="ev__dec-row">
                <span class="ev__dec-k">流向目标：</span>
                <b>{{ stepDecisionView.targetsText }}</b>
              </div>
              <div v-if="stepDecisionView.reason" class="ev__dec-row">
                <span class="ev__dec-k">决策理由：</span>
                <span>{{ stepDecisionView.reason }}</span>
              </div>
              <div v-if="stepDecisionView.candidates.length" class="ev__dec-row">
                <span class="ev__dec-k">候选分支：</span>
                <span class="ev__upctx-chips" style="display: inline-flex">
                  <span
                    v-for="c in stepDecisionView.candidates"
                    :key="c.id"
                    class="ev__upctx-chip"
                    :class="{ 'is-hit': stepDecisionView.targetIds.includes(c.id) }"
                  >
                    {{ stepDecisionView.targetIds.includes(c.id) ? '✓ ' : '' }}{{ c.label || c.id }}
                  </span>
                </span>
              </div>
            </div>
            <div class="ev__resultcard">
              <div class="ev__rc-hdr">
                <div class="ev__rc-title">
                  <span>📋 {{ agentName }} · 运行结果</span>
                  <span class="ev__ac-status" :class="'is-' + currentStatusKey">
                    {{ currentStatusLabel }}
                  </span>
                  <span v-if="data.duration" class="ts t3">{{ data.duration }}s</span>
                </div>
                <div class="ev__rc-actions">
                  <button
                    type="button"
                    class="bt bt-o bt-s"
                    title="复制完整排障诊断包（含状态、失败原因、修改文件与最近日志）"
                    @click="copyDiagnosticsBundle"
                  >
                    🩺 复制诊断包
                  </button>
                  <button
                    type="button"
                    class="bt bt-o bt-s"
                    @click="switchTab('logs')"
                  >
                    📜 查看执行日志
                  </button>
                </div>
              </div>
              <!-- 快捷遥测条（一目了然定位引擎/退出码/排队耗时/TaskID/改文件数） -->
              <div class="ev__telem-strip">
                <span v-if="telemEngineSummary" class="ev__telem-chip" title="执行引擎与模型">
                  ⚙️ {{ telemEngineSummary }}
                </span>
                <span
                  v-if="resolvedExitCode !== null"
                  class="ev__telem-chip"
                  :class="resolvedExitCode === 0 ? 'is-ok' : 'is-err'"
                  title="进程退出码 (Exit Code)"
                >
                  Exit {{ resolvedExitCode }}
                </span>
                <span v-if="queueWaitSec !== null" class="ev__telem-chip" title="任务创建到开始执行的排队耗时">
                  ⏱ 排队 {{ fmtSec(queueWaitSec) }}
                </span>
                <span v-if="data.duration" class="ev__telem-chip" title="实际执行耗时">
                  ⚡ 执行 {{ fmtSec(data.duration) }}
                </span>
                <button
                  v-if="resolvedTaskId"
                  type="button"
                  class="ev__telem-chip ev__telem-btn"
                  :title="'点击复制完整 Task ID: ' + resolvedTaskId"
                  @click="copyText(resolvedTaskId, '已复制 Task ID')"
                >
                  🆔 {{ shortId(resolvedTaskId) }}
                </button>
                <span
                  v-if="taskWroteFiles.length"
                  class="ev__telem-chip is-info"
                  title="本次任务修改的文件数量"
                >
                  📝 修改 {{ taskWroteFiles.length }} 文件
                </span>
                <span
                  v-if="data.status_conflict"
                  class="ev__telem-chip is-warn"
                  title="事件状态与底层任务状态存在不一致"
                >
                  ⚠ 状态不一致
                </span>
              </div>
              <!-- 自循环拦截警告 -->
              <div v-if="data.self_loop_blocked" class="ev__diag-banner is-warn">
                <b>🛑 自循环保护已拦截自动派发</b>
                <span v-if="data.self_loop_reason">：{{ data.self_loop_reason }}</span>
                <div class="ev__diag-sub">系统检测到同一 Issue/事件类型可能陷入循环触发；如需强制继续，可点击顶部「清除自循环标记并重派」。</div>
              </div>
              <!-- 状态冲突提示 -->
              <div v-if="data.status_conflict" class="ev__diag-banner is-warn">
                <b>⚠️ 事件状态与任务状态不一致</b>：Event 状态为 <code>{{ data.status || '—' }}</code>，底层 Task 状态为 <code>{{ (data.task && data.task.task_status) || data.task_status || '—' }}</code>
                <span v-if="data.status_source">（权威来源：{{ data.status_source }}）</span>
              </div>
              <!-- 非失败的异常/等待状态说明（中止/取消/排队中） -->
              <div
                v-if="data.status === 'stopped' || data.status === 'cancelled'"
                class="ev__diag-banner is-warn"
              >
                <b>{{ data.status === 'stopped' ? '⏹ 任务已中止' : '⊘ 任务已取消' }}</b>
                <span v-if="data.completion_reason"> · 原因：{{ data.completion_reason }}</span>
                <div v-if="taskErrorsList.length" class="ev__diag-sub">{{ taskErrorsList.join('；') }}</div>
              </div>
              <div v-else-if="data.status === 'pending'" class="ev__diag-banner is-info">
                <b>⏳ 任务排队等待调度中</b>
                <span v-if="resolvedTaskId"> · Task <code>{{ shortId(resolvedTaskId) }}</code></span>
                <span v-else> · 尚未创建底层执行任务</span>
                <span v-if="data.created_at"> · 创建于 {{ fmtLocalTime(data.created_at) }}</span>
              </div>
              <div v-if="flowRouteDecision" class="ev__rc-route">
                <span class="ev__flowpill is-decide">路由决策：{{ flowRouteDecision.summary }}</span>
                <span v-if="flowRouteDecision.reason" class="ts t3">{{ flowRouteDecision.reason }}</span>
              </div>
              <div v-if="(data.status === 'failed' || hasDiagnosticFailure) && failReasonText" v-html="sanitizeHtml(failReasonText)" @click="onInfoClick($event)"></div>
              <div id="evProcessingBody" class="ev__processing" v-html="sanitizeHtml(processingText)"></div>
              <!-- 修改文件清单（来自 /task-logs/{task_id}/info） -->
              <details v-if="taskWroteFiles.length" class="ev__wrotefiles">
                <summary class="ev__wrotefiles-sum">
                  <span>📝 本次任务修改的文件（{{ taskWroteFiles.length }}）</span>
                </summary>
                <div class="ev__wrotefiles-list">
                  <div v-for="(wf, idx) in taskWroteFiles" :key="idx" class="ev__wf-row">
                    <code class="ev__wf-path">{{ wf.path }}</code>
                    <span v-if="wf.tool" class="ev__wf-tag">{{ wf.tool }}</span>
                    <span v-if="wf.bytes != null" class="ev__wf-meta">{{ fmtBytes(wf.bytes) }}</span>
                    <span v-if="wf.first_seen_at" class="ev__wf-meta">{{ fmtLocalTime(wf.first_seen_at).slice(11, 19) }}</span>
                  </div>
                </div>
              </details>
            </div>

            <!-- 对话产出 -->
            <div v-if="outcomeVisible" id="convOutcome" class="cd mt12 ev__outcome">
              <h3 class="ev__outcometitle">{{ t('outcome_title') }}</h3>
              <div v-if="knowledgeCards.length" class="ev__outcomeblock">
                <b>{{ t('outcome_knowledge') }}</b>
                <div class="ev__kcards">
                  <div
                    v-for="scope in knowledgeCards"
                    :key="scope"
                    class="k-card"
                    @click="showKnowledgeDetail(scope)"
                  >
                    <span class="k-card-label">{{ scopeIcons[scope] }} {{ scopeLabels[scope] }}</span>
                    <span class="k-card-summary">{{ knowledgeSummary(scope) }}</span>
                    <button class="k-card-x" @click.stop="quickDeleteKnowledge(scope)">&times;</button>
                  </div>
                </div>
              </div>
              <div v-if="flowRows.length" class="ev__outcomeblock">
                <b>{{ t('outcome_flow') }}</b>
                <div v-for="(r, i) in flowRows" :key="i" class="ev__flowrow">{{ r }}</div>
              </div>
            </div>
          </div>

          <!-- Tab 2：单一执行日志组件（支持全屏样式切换与思考/工具/输出过滤） -->
          <div v-show="activeTab === 'logs'" class="ev__tabpanel ev__tabpanel--logs">
            <TaskLogViewer
              :task-log="taskLog"
              :stats="taskLogStats"
              :rendered-html="renderedTaskLogHtml"
              :has-grouped-steps="hasGroupedSteps"
              :kill-btn-visible="killBtnVisible"
              :fallback-title="agentName + ' · #' + (data.seq || '')"
              :title-realtime="t('log_title_realtime')"
              :title-inline="t('log_title_inline')"
              :count-suffix="t('log_count_suffix')"
              @copy="copyTaskLog"
              @export="exportTaskLog"
              @copy-diagnostics="copyDiagnosticsBundle"
              @terminate="terminateCurrentTask"
              @retry-stream="retryTaskLogStream"
              @click-all="onClickAllLogs"
              @update:level="taskLog.level = $event"
              @update:search="taskLog.search = $event"
            />
          </div>

          <!-- Tab 3：上下文（极简 2 段式：上游输入 → 本步输出 + 完整 Prompt） -->
          <div v-show="activeTab === 'context'" class="ev__tabpanel ev__ctx-clean">
            <!-- 1. 核心：节点输入 / 输出流转（单一事实源 flow_run_context） -->
            <div class="ev__io-card">
              <div class="ev__io-col">
                <div class="ev__io-hdr">
                  <span class="ev__io-title">📥 输入 ← 上游</span>
                  <span v-if="hasUpstreamContextData" class="ev__io-meta">
                    <template v-if="inputContextDirectUpstreams.length">{{ inputContextDirectUpstreams.length }} 上游</template>
                    <template v-if="inputContextDirectUpstreams.length && inputContextArtifactsCount"> · </template>
                    <template v-if="inputContextArtifactsCount">{{ inputContextArtifactsCount }} 交付物</template>
                  </span>
                </div>
                <div v-if="!currentStepInputContext || !hasUpstreamContextData" class="ev__io-empty">
                  首步触发节点，无上游步骤输入
                </div>
                <template v-else>
                  <div v-if="inputContextArtifactsCount" class="ev__io-group">
                    <div class="ev__io-sub">上游交付物</div>
                    <div class="ev__upctx-chips">
                      <span
                        v-for="(val, key) in currentStepInputContext.merged_artifacts"
                        :key="key"
                        class="ev__upctx-chip"
                      >
                        <b>{{ key }}:</b> {{ typeof val === 'object' ? JSON.stringify(val) : val }}
                      </span>
                    </div>
                  </div>
                  <div v-if="inputContextDirectUpstreams.length" class="ev__io-group">
                    <div class="ev__io-sub">上游结论</div>
                    <div
                      v-for="(u, ui) in inputContextDirectUpstreams"
                      :key="u.step_id || ui"
                      class="ev__upctx-card"
                    >
                      <div class="ev__upctx-card-hdr">
                        <b>{{ u.label || u.step_id || '上游' }}</b>
                        <span v-if="u.event_seq" class="ev__upctx-meta">#{{ u.event_seq }}</span>
                      </div>
                      <div v-if="u.conclusion || u.summary" class="ev__upctx-card-txt">{{ u.conclusion || u.summary }}</div>
                    </div>
                  </div>
                </template>
              </div>

              <div class="ev__io-col ev__io-col--out">
                <div class="ev__io-hdr">
                  <span class="ev__io-title">📤 输出 → 下游</span>
                  <span v-if="currentStepOutputArtifactsCount" class="ev__io-meta">
                    {{ currentStepOutputArtifactsCount }} 交付物
                  </span>
                </div>
                <div v-if="!currentStepOutputArtifactsCount && !currentStepOutputSummary" class="ev__io-empty">
                  本步暂无上下文产出
                </div>
                <template v-else>
                  <div v-if="currentStepOutputArtifactsCount" class="ev__io-group">
                    <div class="ev__io-sub">本步交付物</div>
                    <div class="ev__upctx-chips">
                      <span
                        v-for="(val, key) in currentStepOutputArtifacts"
                        :key="key"
                        class="ev__upctx-chip"
                      >
                        <b>{{ key }}:</b> {{ typeof val === 'object' ? JSON.stringify(val) : val }}
                      </span>
                    </div>
                  </div>
                  <div v-if="currentStepOutputSummary" class="ev__io-group">
                    <div class="ev__io-sub">传给下游的结论</div>
                    <div class="ev__upctx-card">
                      <div class="ev__upctx-card-txt ev__io-out-txt">{{ currentStepOutputSummary }}</div>
                    </div>
                  </div>
                </template>
              </div>
            </div>

            <!-- 2. 完整 Prompt（单一真源 agent_tasks.prompt，默认折叠，按需展开/全屏） -->
            <div class="ev-section ev__section ev__collapse-card" :class="{ 'is-open': promptExpanded }">
              <div
                class="ev__collapse-hdr"
                role="button"
                tabindex="0"
                :aria-expanded="promptExpanded"
                @click="promptExpanded = !promptExpanded"
                @keydown.enter.prevent="promptExpanded = !promptExpanded"
                @keydown.space.prevent="promptExpanded = !promptExpanded"
              >
                <span class="ev__collapse-chev" :class="{ 'is-open': promptExpanded }" aria-hidden="true">
                  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
                    <polyline points="9 18 15 12 9 6" />
                  </svg>
                </span>
                <span class="ev__collapse-title">📝 发送给 Agent 的完整 Prompt</span>
                <span v-if="promptMeta" id="promptMeta" class="ev__collapse-meta">{{ promptMeta }}</span>
                <div class="ev__collapse-actions">
                  <span class="ev__collapse-pill">
                    {{ promptExpanded ? '收起' : '展开查看' }}
                  </span>
                  <button
                    type="button"
                    class="ev__fsbtn"
                    :title="t('fullscreen_title')"
                    @click.stop="togglePromptFullscreen"
                  >
                    {{ t('fullscreen_btn') }}
                  </button>
                </div>
              </div>
              <div v-show="promptExpanded" class="ev__promptbody ev__promptbody--full ev__collapse-body">
                <div class="ev__promptcontent">{{ promptContent || '暂无 Prompt 内容' }}</div>
              </div>
            </div>

            <!-- 排障用原始数据（默认折叠收起） -->
            <details v-if="rawFailureInfoJson || rawPayloadJson" class="ev__io-anc" style="margin-top: 8px">
              <summary>调试信息（Event #{{ data.seq || '—' }} · {{ resolvedTaskId ? shortId(resolvedTaskId) : data.event_type || '—' }}）</summary>
              <div v-if="rawFailureInfoJson" class="ev__rawjson-block" style="margin-top: 8px">
                <div class="ev__upctx-lbl">failure_info</div>
                <pre class="ev__rawjson-pre">{{ rawFailureInfoJson }}</pre>
              </div>
              <div v-if="rawPayloadJson" class="ev__rawjson-block" style="margin-top: 8px">
                <div class="ev__upctx-lbl">event.payload</div>
                <pre class="ev__rawjson-pre">{{ rawPayloadJson }}</pre>
              </div>
            </details>
          </div>
        </div>
      </div>

      <!-- 右栏：对话面板 -->
      <div
        v-show="convPanelVisible && convDrawerOpen"
        id="convPanel"
        class="cd ev__convpanel"
        :class="{ 'ev__convpanel--fs': convFs }"
      >
        <div class="ev__convhdr">
          <h3 class="ev__convtitle">{{ t('section_conversation', { name: agentName }) }}</h3>
          <div class="ev__convbtns">
            <button
              class="ev__clearbtn"
              :title="t('clear_conv_title')"
              @click="askClearConv($event)"
            >
              {{ t('clear_conv_btn') }}
            </button>
            <button
              class="ev__fsbtn"
              :title="convFs ? t('exit_fullscreen_title') : t('fullscreen_title')"
              @click="toggleConvFullscreen"
            >
              {{ convFs ? t('fullscreen_restore_btn') : t('fullscreen_btn') }}
            </button>
          </div>
        </div>
        <div id="convMessages" class="ev__convmsgs">
          <div
            v-for="(m, i) in convMessages"
            :key="i"
            :class="['ev__bubblerow', m.role === 'user' ? 'ev__bubblerow--mine' : '']"
          >
            <div v-if="m.role === 'system'" class="ev__sysbubble">{{ m.content }}</div>
            <!-- eslint-disable-next-line vue/no-v-html — renderMarkdown 产出 -->
            <div
              v-else
              :class="['ev__bubble', m.role === 'user' ? 'ev__bubble--mine' : '']"
              v-html="sanitizeHtml(renderBubble(m))"
            ></div>
          </div>
          <div v-if="convStreaming" class="ev__bubblerow">
            <div class="ev__bubble ev__bubble--progress">
              <span v-if="convQueuePos" class="ev__progress-text">{{
                t('conv_queued', { pos: convQueuePos })
              }}</span>
              <span v-else class="ev__progress-text">{{
                t('conv_processing', { sec: convElapsed })
              }}</span>
              <span class="chat-dots"><span></span><span></span><span></span></span>
            </div>
          </div>
          <div v-if="!convMessages.length" class="ev__convhint">
            {{ t('conv_start_hint', { name: agentType }) }}
          </div>
        </div>
        <div v-if="gateOpen" id="convInputRow" class="ev__convinput">
          <textarea
            id="convInput"
            v-model="convDraft"
            rows="1"
            :placeholder="t('conv_input_placeholder')"
            @input="autoResize($event)"
            @keydown.enter.exact.prevent="sendConversation"
          ></textarea>
          <button class="bt bt-p bt-s" @click="sendConversation">{{ t('btn_send') }}</button>
        </div>
      </div>
    </div>

    <!-- ═══ 重新派发确认 ═══ -->
    <Teleport to="body">
      <div v-if="redispatch.open" class="ev__glass-mask" @click.self="redispatch.open = false">
        <div class="ev__glass">
          <div class="ev__glass-ic ev__glass-ic--orange">🔄</div>
          <div>
            <div class="ev__glass-title">{{ t('redispatch_title') }}</div>
            <div class="ev__glass-sub">Seq #{{ redispatch.seq }}</div>
          </div>
          <div class="ev__glass-desc">{{ t('redispatch_desc') }}</div>
          <div class="ev__glass-btns">
            <button class="bt bt-o bt-s" @click="redispatch.open = false">
              {{ t('redispatch_cancel') }}
            </button>
            <button class="bt bt-p bt-s" @click="doRedispatch">
              {{ t('redispatch_confirm') }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- ═══ 清除自循环标记并重派（Issue #4965，owner/维护者） ═══ -->
    <Teleport to="body">
      <div v-if="clearSelfLoop.open" class="ev__glass-mask" @click.self="clearSelfLoop.open = false">
        <div class="ev__glass">
          <div class="ev__glass-ic ev__glass-ic--orange">🧹</div>
          <div>
            <div class="ev__glass-title">{{ t('clear_self_loop_title') }}</div>
            <div class="ev__glass-sub">Seq #{{ clearSelfLoop.seq }}</div>
          </div>
          <div class="ev__glass-desc">{{ t('clear_self_loop_desc', { reason: clearSelfLoop.reasonCode || 'unknown' }) }}</div>
          <div class="ev__glass-label">{{ t('clear_self_loop_reason_label') }}</div>
          <textarea
            v-model="clearSelfLoop.reason"
            class="ev__glass-input"
            rows="3"
            :placeholder="t('clear_self_loop_reason_placeholder')"
          ></textarea>
          <div class="ev__glass-btns">
            <button class="bt bt-o bt-s" @click="clearSelfLoop.open = false">
              {{ t('clear_self_loop_cancel') }}
            </button>
            <button class="bt bt-p bt-s" :disabled="clearSelfLoop.submitting" @click="doClearSelfLoop">
              {{ t('clear_self_loop_confirm') }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- ═══ A2A 补发选择 ═══ -->
    <Teleport to="body">
      <div v-if="a2aRedo.open" class="ev__glass-mask" @click.self="a2aRedo.open = false">
        <div class="ev__glass">
          <div class="ev__glass-ic ev__glass-ic--blue">🤝</div>
          <div>
            <div class="ev__glass-title">A2A 重新派发</div>
            <div class="ev__glass-sub">Seq #{{ a2aRedo.seq }}</div>
          </div>
          <div class="ev__glass-desc">
            选择当前 Flow 画布中的目标节点进行派发（不影响原任务结果）：
          </div>
          <div v-if="a2aRedo.flowSteps.length" class="ev__a2a-list">
            <div
              v-for="st in a2aRedo.flowSteps"
              :key="st.id"
              :class="[
                'ev__a2a-item',
                {
                  'ev__a2a-item--sel': a2aRedo.sel === st.id,
                },
              ]"
              @click="pickA2aRedo(st.id)"
            >
              <span class="ev__a2a-ic">🤖</span>
              <span class="ev__a2a-name">{{ st.label }}</span>
              <span v-if="st.done" class="ev__a2a-warn">⚠ 已执行过，派发将重跑</span>
              <span v-else-if="a2aRedo.sel === st.id" class="ev__a2a-cur">已选</span>
            </div>
          </div>
          <div v-else class="ev__a2a-list">
            <div class="ev__a2a-hint">当前场景暂无可派发的 Flow 步骤</div>
          </div>
          <div class="ev__glass-btns">
            <button class="bt bt-o bt-s" @click="a2aRedo.open = false">取消</button>
            <button
              class="bt bt-p bt-s"
              :style="{ opacity: a2aRedo.sel ? 1 : 0.5 }"
              @click="doA2aRedo"
            >
              补发
            </button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- ═══ 本机重试确认 ═══ -->
    <Teleport to="body">
      <div v-if="localRetry.open" class="ev__glass-mask" @click.self="localRetry.open = false">
        <div class="ev__glass">
          <div class="ev__glass-ic ev__glass-ic--green">🖥</div>
          <div>
            <div class="ev__glass-title">{{ t('local_retry_title') }}</div>
            <div class="ev__glass-sub">Seq #{{ localRetry.seq }}</div>
          </div>
          <div class="ev__glass-desc">{{ t('local_retry_desc') }}</div>
          <div class="ev__glass-btns">
            <button class="bt bt-o bt-s" @click="localRetry.open = false">
              {{ t('local_retry_cancel') }}
            </button>
            <button class="bt bt-g bt-s" @click="doLocalRetry">
              {{ t('local_retry_confirm') }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- ═══ 知识详情弹窗 ═══ -->
    <Teleport to="body">
      <div
        v-if="knowledgeModal.open"
        class="km-overlay show"
        @click.self="knowledgeModal.open = false"
      >
        <div class="km-modal">
          <div class="km-hdr">
            {{ scopeLabels[knowledgeModal.scope] }}{{ t('outcome_knowledge') }}
          </div>
          <!-- eslint-disable-next-line vue/no-v-html — renderMarkdown 产出 -->
          <div class="km-body" v-html="sanitizeHtml(knowledgeModalHtml)"></div>
          <div class="km-footer">
            <button class="km-close" @click="knowledgeModal.open = false">
              {{ t('knowledge_modal_close') }}
            </button>
            <button class="km-del" @click="deleteKnowledge(knowledgeModal.scope)">
              {{ t('delete_knowledge_btn') }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- ═══ 清空对话气泡确认 ═══ -->
    <Teleport to="body">
      <div v-if="clearConv.open" class="chat-del-overlay" @click.self="clearConv.open = false">
        <div class="chat-del-pop" :style="clearConv.pos">
          <div class="chat-del-title">{{ t('clear_conv_confirm') }}</div>
          <div class="chat-del-btns">
            <button class="chat-del-cancel" @click="clearConv.open = false">
              {{ tc('cancel') }}
            </button>
            <button class="chat-del-ok" @click="doClearConv">{{ tc('confirm') }}</button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- ═══ project 级知识删除二次确认 ═══ -->
    <Teleport to="body">
      <div v-if="projectDel.open" class="chat-del-overlay" @click.self="projectDel.open = false">
        <div class="chat-del-pop ev__centerpop">
          <div class="chat-del-title" style="color: var(--r)">
            {{ t('knowledge_delete_confirm_project') }}
          </div>
          <div class="chat-del-btns">
            <button class="chat-del-cancel" @click="projectDel.open = false">
              {{ tc('cancel') }}
            </button>
            <button class="chat-del-ok" @click="confirmProjectDelete">{{ tc('confirm') }}</button>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted, onBeforeUnmount, nextTick, watch } from 'vue'
import TaskLogViewer from '../components/TaskLogViewer.vue'
import { sanitizeHtml } from '../lib/sanitizeHtml.js'
// Issue #3812：会话感知轮询器（401 停机 / 连续失败降频 / 会话事件订阅）
import { createSessionPoller } from '../lib/pollGuard.js'
// Issue #5415：repo_key 前缀剥离统一走前端唯一入口（与 Pipeline 同口径）
import { stripRepoPrefix } from '../lib/repo-key.js'
// Issue #6693：事件所属需求号解析（PR 订阅伪 id / #0 不当作 Issue）
import { eventIssueNumber, parseIssueNumber } from '../lib/event-issue-nav.js'
// Issue #5415：阶段顺序/配色/节点状态与流水线页共用同一常量，避免双维护
import {
  normalizeStage,
  nodeTag,
  stageColor,
  stageLabel,
  stageIndexOf,
} from '../lib/stage-meta.js'

const G = globalThis

// ── I18N（events.*）──
function t(key, params) {
  const full = 'events.' + key
  const v = G.I18N.t(full, params)
  return v && v !== full ? v : DEFAULTS[key] || key
}
function tc(key) {
  const full = 'common.' + key
  const v = G.I18N.t(full)
  return v && v !== full
    ? v
    : key === 'back'
      ? '返回'
      : key === 'cancel'
        ? '取消'
        : key === 'confirm'
          ? '确认'
          : key
}
// Issue #3812：会话失效横幅文案复用看板已有词条（tasks.board.*，zh/en 双包齐备），
// 不新增语言包键、也不在视图里硬编码中文字面量（中文棘轮只减不增）。
function tb(key, params) {
  const full = 'tasks.board.' + key
  const v = G.I18N.t(full, params)
  return v && v !== full ? v : key
}
const DEFAULTS = {
  // 系统留痕事件（重派/停滞/阻塞）没有独立引擎：正常会被重定向到原事件，
  // 只有 payload 缺原事件号（老数据）才会真的看到这一行。
  trace_no_engine: '无独立引擎（系统留痕）',
  back_to_requirement: '返回需求详情',
  section_context_info: '事件上下文与信息',
  section_context: '上下文',
  section_info: '信息',
  section_prompt: '接收上下文（Prompt）',
  section_processing: 'Agent 处理记录与答复结论',
  section_conversation: '{name} 对话',
  outcome_title: '对话产出',
  outcome_knowledge: '知识沉淀',
  outcome_flow: '流程操作',
  prev_event_title: '上一个事件（{name}）',
  next_event_title: '下一个事件（{name}）',
  nav_same_issue: '同需求 {id} 内',
  pipeline_entry: '→ 流水线',
  non_pipeline_event: '非流水线事件',
  stage_progress_title: '阶段进度',
  btn_feedback: '反馈',
  btn_feedback_title: '针对该失败事件提交问题反馈（自动携带仓库/任务/引擎上下文）',
  btn_redispatch: '重新派发',
  btn_local_retry: '本机重试',
  btn_a2a_redo: 'A2A 补发',
  btn_terminate: '终止',
  terminate_title: '终止当前任务',
  redispatch_title: '重新派发确认',
  redispatch_desc: '将此事件重新派发给可用引擎执行，原任务上下文保留。',
  redispatch_cancel: '取消',
  redispatch_confirm: '确认派发',
  btn_clear_self_loop: '清除自循环标记并重派',
  clear_self_loop_title: '清除自循环标记并重派',
  clear_self_loop_desc:
    '该事件曾被自循环检测拦截（{reason}）。清除标记后将立即重派，可能再次触发循环；影响范围为当前仓库该 issue 该事件类型的自循环留痕。请填写清除原因，操作将写入审计。',
  clear_self_loop_reason_label: '清除原因（必填）',
  clear_self_loop_reason_placeholder: '请说明清除原因，将写入审计…',
  clear_self_loop_cancel: '取消',
  clear_self_loop_confirm: '确认清除并重派',
  clear_self_loop_reason_required: '请填写清除原因',
  clear_self_loop_toast_success: '已清除自循环标记并重派',
  clear_self_loop_toast_not_cleared: '重派已完成，但标记清除未确认，请稍后重试',
  clear_self_loop_toast_failed: '清除并重派失败：{msg}',
  local_retry_title: '本机重试',
  local_retry_desc: '在本机直接重跑该任务（不经引擎调度）。',
  local_retry_cancel: '取消',
  local_retry_confirm: '本机重试',
  clear_conv_btn: '清空对话',
  clear_conv_title: '清空该事件的对话记录',
  clear_conv_confirm: '清空该事件的所有对话？',
  clear_conv_done: '已清空',
  knowledge_modal_close: '关闭',
  delete_knowledge_btn: '删除知识',
  knowledge_delete_confirm_project: '确认删除项目级知识？该仓库下所有需求共享，删除影响全局。',
  knowledge_deleted: '已删除',
  conv_start_hint: '向 {name} 发起对话…',
  conv_processing: '处理中 · 已 {sec} 秒',
  conv_queued: '排队中 · 第 {pos} 位（上一条仍在处理）',
  conv_input_placeholder: '输入消息，Enter 发送',
  btn_send: '发送',
  no_reply: '（无回复）',
  error_reply: '回复出错',
  send_failed_paren: '（发送失败）',
  fullscreen_btn: '全屏',
  fullscreen_title: '全屏查看',
  fullscreen_restore_btn: '还原',
  exit_fullscreen_title: '退出全屏',
  view_realtime_log: '查看实时日志',
  view_log: '查看日志',
  log_title_realtime: '实时运行日志',
  log_title_inline: '事件日志',
  log_count_suffix: ' 条',
  seq_copy_title: '复制事件序号',
  seq_copied: '已复制事件序号 #{seq}',
  seq_copy_failed: '复制失败',
  fail_phase: '失败阶段',
  fail_type: '异常类型',
  fail_engine: '执行引擎',
  fail_legacy_hint: '该事件为历史事件，未记录结构化失败原因；可查看下方处理记录与日志排查。',
  fail_actions: '建议操作',
  fail_retryable_hint: '该失败为上游瞬时抖动（可重试），建议重新派发后再次执行，无需修改代码或凭据。',
  fail_manual_hint: '该失败需人工介入（通常为代码、凭据或模型配置问题），自动重试无效。',
  btn_fail_retry: '重试',
  btn_contact_human: '联系人工',
  log_copy: '复制',
  log_copy_title: '复制日志',
  log_copied: '已复制',
  log_copy_failed: '复制失败',
  log_kill: '终止',
  log_kill_title: '终止任务',
  log_close: '关闭',
  status_connecting: '连接中…',
  status_connected: '已连接',
  status_disconnected: '连接断开，重连中…',
  status_stream_end: '已结束',
  status_engine_waiting: '引擎执行中，等待输出…',
  status_terminating: '终止指令已发送…',
  task_terminated_sent: '终止指令已发送',
  terminate_failed: '终止失败：{msg}',
  a2a_redo_confirm: '该 Agent 此前已执行过，补发将重跑。确认继续？',
  a2a_redo_success: '已补发（事件 #{seq}）',
  a2a_redo_failed: '补发失败：{msg}',
  a2a_redo_skipped: '已跳过：{reason}',
  a2a_redo_unknown: '未知返回',
  redispatch_toast_success: '已重新派发',
  redispatch_toast_failed: '派发失败：{msg}',
  redispatch_token_stale: '重派已发出，但任务凭据未能刷新：重跑时无法调用 grape CLI（git-repo / issues / a2a 等接口），请重建任务后再试',
  local_retry_toast_success: '已开始本机重试',
  local_retry_toast_failed: '本机重试失败：{msg}',
  prompt_expand_hint: '展开查看接收上下文',
  loading_prompt: '加载中…',
  no_task: '无关联任务',
  prompt_empty: '（空）',
  prompt_truncated: '\n\n（已截断，共 {len} 字符）',
  char_count: '{len} 字符',
  no_conclusion: '（暂无结论）',
  no_inline_log: '暂无日志',
  load_log_failed: '日志加载失败：{msg}',
  gate_open: '对话已开放',
  gate_closed: '对话未开放',
}
const scopeLabels = computed(() => ({
  project: t('scope_project'),
  issue: t('scope_issue'),
  issue_agent: t('scope_agent_solo'),
}))
const scopeIcons = { project: '📦', issue: '📋', issue_agent: '🤖' }

// ── helpers ──
function fmtLocalTime(utcStr) {
  return G.window.fmtLocalTime ? G.window.fmtLocalTime(utcStr) : String(utcStr || '')
}
function vcsUrl(repoKey, path) {
  return G.window._vcsUrl ? G.window._vcsUrl(repoKey, path) : ''
}
function renderMarkdown(text) {
  return G.window.renderMarkdown ? G.window.renderMarkdown(text) : String(text || '')
}
function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
}

// ── props & 数据 ──
const props = defineProps({
  initialData: { type: Object, default: null },
  embedded: { type: Boolean, default: false },
  stepContext: { type: Object, default: null },
  initialTab: { type: String, default: '' },
  initialTabTick: { type: Number, default: 0 },
})
const emit = defineEmits(['select-seq'])
const data = ref(props.initialData || {})
watch(
  () => props.initialData,
  (next) => {
    if (!next || typeof next !== 'object') return
    if (next.seq && data.value && data.value.seq && Number(next.seq) === Number(data.value.seq)) {
      data.value = next
    } else if (!data.value || !data.value.seq) {
      data.value = next
    }
  }
)
const FLOW_CAP_LABELS = {
  workspace: '📂 代码仓库',
  fetch_comments: '📥 读评论',
  fetch_attachments: '📎 读附件',
  create_branch: '🌿 建分支',
  create_pr: '🔀 提 PR',
  register_deploy_url: '🌐 登记部署',
  manual_approval: '✋ 手动批准',
}
function flowCapLabel(id) {
  return FLOW_CAP_LABELS[id] || id
}
const flowEventMeta = computed(() => {
  const d = data.value || {}
  let p = d.payload
  if (typeof p === 'string') {
    try {
      p = JSON.parse(p)
    } catch (_) {
      p = {}
    }
  }
  p = p && typeof p === 'object' ? p : {}
  const stepId = p.flow_step_id || d.flow_step_id || ''
  const stepLabel = p.flow_step_label || ''
  if (!stepId && !stepLabel && d.source !== 'flow') return null
  return {
    stepId,
    stepLabel: stepLabel || stepId || '项目主 Agent',
    sceneId: p.scene_id || '',
    capabilities: Array.isArray(p.flow_capabilities) ? p.flow_capabilities : [],
    routingMode: p.flow_routing_mode === 'agent_decide' ? 'agent_decide' : 'auto',
  }
})
const flowRun = computed(() => (data.value && data.value.flow_run) || null)
const flowStepLabelMap = computed(() => {
  const map = {}
  const fr = flowRun.value
  if (!fr) return map
  const nodes = (fr.flow_graph && Array.isArray(fr.flow_graph.nodes) && fr.flow_graph.nodes) || []
  nodes.forEach((n) => {
    if (n && n.id) map[String(n.id)] = String(n.label || n.id)
  })
  const states = fr.step_states || {}
  Object.keys(states).forEach((k) => {
    const s = states[k]
    if (s && s.label && !map[k]) map[k] = String(s.label)
  })
  return map
})
function resolveNodeLabel(id) {
  const k = String(id || '').trim()
  return (k && flowStepLabelMap.value[k]) || k
}
function stripCodeBlocksForSummary(raw) {
  let s = String(raw || '').trim()
  if (!s) return ''
  // 去掉尾部/内嵌的 flow_route / flow_result / flow_artifacts 与结构化 json 代码块，只保留人类可读的自然语言结论
  s = s.replace(/```(?:flow_route|flow_result|flow_artifacts|json)\s*\{[\s\S]*?\}\s*```/gi, '').trim()
  return s
}
function extractEmbeddedStructured(raw) {
  const direct = tryStructuredResult(raw)
  if (direct) return direct
  const s = String(raw || '')
  const matches = [...s.matchAll(/```(?:flow_result|json)\s*(\{[\s\S]*?\})\s*```/gi)]
  for (let i = matches.length - 1; i >= 0; i--) {
    try {
      const o = JSON.parse(matches[i][1])
      if (o && (o.conclusion || o.actions || o.artifacts || o.issue_summary || o.next_step)) {
        return o
      }
    } catch (_) {}
  }
  return null
}
function parseFlowRouteFromText(raw) {
  const txt = String(raw || '')
  if (!txt) return null
  const matches = [...txt.matchAll(/```(?:flow_route|flow_result|json)?\s*(\{[\s\S]*?\})\s*```/gi)]
  for (let i = matches.length - 1; i >= 0; i--) {
    try {
      const obj = JSON.parse(matches[i][1])
      const r =
        obj && typeof obj.route === 'object' && obj.route
          ? obj.route
          : obj && typeof obj.flow_route === 'object' && obj.flow_route
          ? obj.flow_route
          : obj
      if (!r || (!r.action && !Array.isArray(r.targets))) continue
      const act = String(r.action || '').toLowerCase()
      const tgts = (Array.isArray(r.targets) ? r.targets : []).map((id) => resolveNodeLabel(id))
      const summary =
        act === 'stop'
          ? '终止流程'
          : act === 'all'
          ? '全部触发'
          : tgts.length > 1
          ? `并行 → ${tgts.join('、')}`
          : tgts.length === 1
          ? `进入 → ${tgts[0]}`
          : act
      return { summary, reason: String(r.reason || '') }
    } catch (_) {}
  }
  return null
}
function extractStepConclusion(st) {
  if (!st) return { text: '等待执行', hasConclusion: false }
  const code = Number(st.status || 0)
  if (code === 0) return { text: '等待上游流转触发', hasConclusion: false }
  const so = st.structured_output && typeof st.structured_output === 'object' ? st.structured_output : extractEmbeddedStructured(st.result)
  if (so && (so.conclusion || so.issue_summary)) {
    return { text: String(so.conclusion || so.issue_summary).trim(), hasConclusion: true }
  }
  const cleanResult = stripCodeBlocksForSummary(st.result || '')
  if (cleanResult) {
    return {
      text: cleanResult.length > 220 ? cleanResult.slice(0, 220) + '…' : cleanResult,
      hasConclusion: true,
    }
  }
  const sum = String(st.summary || '').trim()
  if (sum && sum !== '等待执行') {
    return { text: sum.length > 220 ? sum.slice(0, 220) + '…' : sum, hasConclusion: true }
  }
  if (code === 1) return { text: 'Agent 正在执行中，点击「查看日志」可实时跟踪进度…', hasConclusion: false }
  if (code === 3) return { text: '执行失败（点击查看错误详情）', hasConclusion: false }
  return { text: '已完成（无摘要输出）', hasConclusion: false }
}
const flowAgentSteps = computed(() => {
  const fr = flowRun.value
  if (!fr) return []
  const nodes = (fr.flow_graph && Array.isArray(fr.flow_graph.nodes) && fr.flow_graph.nodes) || []
  const states = fr.step_states || {}
  const curSeq = Number((data.value && data.value.seq) || 0)
  const list = []
  let idx = 0
  const agentNodes = nodes.filter((n) => n && n.kind === 'agent_step' && n.enabled !== false)
  agentNodes.forEach((n) => {
    idx += 1
    const st = states[n.id] || {}
    const code = Number(st.status || 0)
    const statusKey = code === 2 ? 'done' : code === 1 ? 'run' : code === 3 ? 'fail' : 'pending'
    const statusLabel =
      code === 2 ? '✅ 已完成' : code === 1 ? '🔵 运行中' : code === 3 ? '❌ 失败' : '⏳ 待执行'
    const conc = extractStepConclusion(st)
    const routeObj = parseFlowRouteFromText(st.result || '')
    list.push({
      id: n.id,
      index: idx,
      label: String(st.label || n.label || n.id),
      status: code,
      statusKey,
      statusLabel,
      seq: Number(st.seq || 0),
      taskId: String(st.task_id || ''),
      duration: st.duration != null ? st.duration : null,
      isCurrent: Boolean(curSeq && Number(st.seq || 0) === curSeq),
      conclusionPreview: conc.text,
      hasConclusion: conc.hasConclusion,
      routeSummary: routeObj ? routeObj.summary : '',
    })
  })
  return list
})
const flowOverallStatusLabel = computed(() => {
  const st = String((flowRun.value && flowRun.value.status) || '')
  if (st === 'awaiting_approval') return '✋ 待批准'
  if (st === 'completed') return '已完成'
  if (st === 'stopped') return '已中止'
  if (st === 'running') return '运行中'
  if (st === 'failed') return '执行失败'
  return '待执行'
})
function flowStatusColor(st) {
  if (st === 'completed') return 'var(--g, #2ecc71)'
  if (st === 'stopped') return 'var(--or, #f59e0b)'
  if (st === 'failed') return 'var(--r, #e74c3c)'
  if (st === 'running') return 'var(--a, #0071e3)'
  return 'var(--t3, #86868b)'
}
const currentStatusKey = computed(() => {
  const st = String((data.value && data.value.status) || '')
  if (st === 'completed') return 'done'
  if (st === 'failed') return 'fail'
  if (st === 'running') return 'run'
  return 'pending'
})
const currentStatusLabel = computed(() => {
  const st = String((data.value && data.value.status) || '')
  if (st === 'completed') return '✅ 已完成'
  if (st === 'failed') return '❌ 失败'
  if (st === 'running') return '🔵 运行中'
  if (st === 'stopped') return '⏹ 已中止'
  if (st === 'cancelled') return '⊘ 已取消'
  return '⏳ 排队中'
})

// ── 诊断遥测与排障元数据 ──
const taskMeta = ref(null)
let taskMetaLoadedId = ''
const resolvedTaskId = computed(() => {
  const d = data.value || {}
  return String((d.task && d.task.task_id) || d.task_id || '')
})
const resolvedTaskStatus = computed(() => {
  const d = data.value || {}
  return String((d.task && d.task.task_status) || d.task_status || '')
})
const resolvedExitCode = computed(() => {
  const d = data.value || {}
  const fi = parseFailureInfo(d.failure_info)
  if (fi && fi.exit_code !== null && fi.exit_code !== undefined) return Number(fi.exit_code)
  if (d.exit_code !== null && d.exit_code !== undefined) return Number(d.exit_code)
  return null
})
const resolvedStartedAt = computed(() => {
  const d = data.value || {}
  return d.started_at || (d.task && d.task.task_started_at) || (taskMeta.value && taskMeta.value.started_at) || ''
})
const resolvedCompletedAt = computed(() => {
  const d = data.value || {}
  return d.completed_at || (d.task && d.task.task_completed_at) || (taskMeta.value && taskMeta.value.completed_at) || ''
})
function parseIsoMs(ts) {
  if (!ts) return NaN
  const s = String(ts).trim()
  if (!s) return NaN
  const tms = Date.parse(s.includes('T') || s.endsWith('Z') ? s : s.replace(' ', 'T') + 'Z')
  return Number.isFinite(tms) ? tms : Date.parse(s)
}
const queueWaitSec = computed(() => {
  const d = data.value || {}
  const cMs = parseIsoMs(d.created_at || (d.task && d.task.task_created_at))
  const sMs = parseIsoMs(resolvedStartedAt.value)
  if (!Number.isFinite(cMs) || !Number.isFinite(sMs) || sMs < cMs) return null
  return Math.round((sMs - cMs) / 1000)
})
const telemEngineSummary = computed(() => {
  const d = data.value || {}
  const eng = d.engine_instance || d.runtime || (taskMeta.value && taskMeta.value.agent_name) || ''
  const mdl = d.engine_model || (taskMeta.value && taskMeta.value.model) || ''
  if (eng && mdl) return `${eng} · ${mdl}`
  return eng || mdl || ''
})
const taskErrorsList = computed(() => {
  const d = data.value || {}
  return ((d.task && d.task.task_errors) || [])
    .map((e) => String(e || '').trim())
    .filter(Boolean)
})
const hasDiagnosticFailure = computed(() => {
  const d = data.value || {}
  return Boolean(parseFailureInfo(d.failure_info) || taskErrorsList.value.length)
})
const taskWroteFiles = computed(() => {
  const tm = taskMeta.value
  return tm && Array.isArray(tm.wrote_files) ? tm.wrote_files : []
})
const currentFlowStepState = computed(() => {
  if (props.stepContext && typeof props.stepContext === 'object') {
    return props.stepContext
  }
  const fr = flowRun.value
  if (fr && fr.step_states) {
    const states = fr.step_states
    const stepId = flowEventMeta.value && flowEventMeta.value.stepId
    if (stepId && states[stepId]) return states[stepId]
    const curSeq = Number((data.value && data.value.seq) || 0)
    if (curSeq) {
      for (const st of Object.values(states)) {
        if (st && Number(st.seq) === curSeq) return st
      }
    }
  }
  return null
})
const currentStepInputContext = computed(() => {
  if (props.stepContext && props.stepContext.input_context) {
    return props.stepContext.input_context
  }
  const fr = flowRun.value
  if (fr && fr.step_states) {
    const states = fr.step_states
    const stepId = flowEventMeta.value && flowEventMeta.value.stepId
    if (stepId && states[stepId] && states[stepId].input_context) {
      return states[stepId].input_context
    }
    const curSeq = Number((data.value && data.value.seq) || 0)
    if (curSeq) {
      for (const st of Object.values(states)) {
        if (st && Number(st.seq) === curSeq && st.input_context) return st.input_context
      }
    }
  }
  return null
})
const currentStepOutputArtifacts = computed(() => {
  const st = currentFlowStepState.value
  const oc = st && st.output_context
  if (oc && oc.artifacts && typeof oc.artifacts === 'object' && Object.keys(oc.artifacts).length) {
    return oc.artifacts
  }
  return st && st.artifacts && typeof st.artifacts === 'object' ? st.artifacts : {}
})
const currentStepOutputArtifactsCount = computed(() => Object.keys(currentStepOutputArtifacts.value).length)
const currentStepOutputSummary = computed(() => {
  const st = currentFlowStepState.value
  // 1) 优先展示 flow_run_context 中实际落库并传给下游的浓缩结论
  const ocSum = st && st.output_context && st.output_context.summary ? String(st.output_context.summary).trim() : ''
  if (ocSum) return ocSum
  // 2) 回退到本步 Agent 实际输出结论（剔除 flow_route/flow_result 控制块），绝不把 "Flow: node -> title" 派发标题当结论
  const rawRes = String((data.value && (data.value.result || data.value.result_text)) || (st && st.result) || '').trim()
  if (rawRes) {
    const cleaned = rawRes.replace(/```(?:flow_route|flow_result|flow_artifacts|json)?[\s\S]*?```/gi, '').trim()
    if (cleaned) return cleaned
  }
  const so = data.value && data.value.archive && data.value.archive.output
  if (so && typeof so === 'object' && (so.conclusion || so.issue_summary)) {
    return String(so.conclusion || so.issue_summary).trim()
  }
  return ''
})
const stepContextBadgeCount = computed(() => {
  let cnt = 0
  if (currentStepInputContext.value) {
    cnt += (currentStepInputContext.value.direct_upstreams || []).length
    cnt += Object.keys(currentStepInputContext.value.merged_artifacts || {}).length
  }
  cnt += currentStepOutputArtifactsCount.value
  return cnt
})
const showDecisionTab = computed(() => {
  const st = currentFlowStepState.value
  if (st && st.kind === 'agent_step') return true
  if (st && (st.route_decision || st.routing_mode === 'agent_decide')) return true
  if (flowRouteDecision.value) return true
  return false
})
const stepDecisionView = computed(() => {
  const st = currentFlowStepState.value || {}
  const rd = st.route_decision || {}
  const targetIds = Array.isArray(rd.targets) ? rd.targets : []
  const targetLabels =
    Array.isArray(rd.target_labels) && rd.target_labels.length ? rd.target_labels : targetIds
  const routingMode = st.routing_mode || (flowEventMeta.value && flowEventMeta.value.routingMode) || 'auto'
  const stCode = typeof st.status === 'number' ? st.status : -1
  const evSt = String((data.value && data.value.status) || '')
  let verdictKind = 'wait'
  let verdictText = '⏳ 等待执行或判定中'
  if (stCode === 3 || evSt === 'failed') {
    verdictKind = 'fail'
    verdictText = '❌ 执行失败（未通过）'
  } else if (stCode === 4 || evSt === 'stopped' || evSt === 'cancelled') {
    verdictKind = 'fail'
    verdictText = '⏹ 已中止（未继续流转）'
  } else if (rd.passed === true) {
    verdictKind = 'pass'
    verdictText = '✅ 决策通过 · 继续流转'
  } else if (rd.passed === false) {
    verdictKind = 'fail'
    verdictText =
      rd.action === 'stop'
        ? '🛑 决策未通过 · 主动终止流程'
        : '⚠️ 决策未通过 · 路由已阻断'
  } else if (flowRouteDecision.value) {
    if (flowRouteDecision.value.summary === '终止流程') {
      verdictKind = 'fail'
      verdictText = '🛑 决策未通过 · 主动终止流程'
    } else {
      verdictKind = 'pass'
      verdictText = '✅ 决策通过 · ' + flowRouteDecision.value.summary
    }
  } else if (stCode === 2 || evSt === 'completed') {
    verdictKind = 'pass'
    verdictText = '✅ 执行通过'
  }
  let targetsText = ''
  if (rd.action === 'stop') targetsText = '终止流程（无下游流转）'
  else if (rd.action === 'all') targetsText = '全部下游分支'
  else if (targetLabels.length) targetsText = targetLabels.join('、')
  else if (flowRouteDecision.value && flowRouteDecision.value.summary) targetsText = flowRouteDecision.value.summary
  const rawResult = String((data.value && (data.value.result || data.value.result_text)) || st.result || '').trim()
  const analysisText = rawResult
    .replace(/```(?:flow_route|flow_result|flow_artifacts|json)?[\s\S]*?```/gi, '')
    .trim()
  const rawParts = []
  if (Object.keys(rd).length) rawParts.push('route_decision:\n' + JSON.stringify(rd, null, 2))
  if (rawResult) rawParts.push('raw_result:\n' + rawResult)
  return {
    verdictKind,
    verdictText,
    routingMode,
    targetsText,
    targetIds,
    reason: String(rd.reason || (flowRouteDecision.value && flowRouteDecision.value.reason) || '').trim(),
    candidates: Array.isArray(st.candidates) ? st.candidates : [],
    analysisText: analysisText || String(st.summary || '').trim(),
    rawText: rawParts.join('\n\n'),
  }
})
const inputContextArtifactsCount = computed(() => {
  const ma = currentStepInputContext.value && currentStepInputContext.value.merged_artifacts
  return ma && typeof ma === 'object' ? Object.keys(ma).length : 0
})
const inputContextDirectUpstreams = computed(() => {
  const du = currentStepInputContext.value && currentStepInputContext.value.direct_upstreams
  return Array.isArray(du) ? du : []
})
const hasUpstreamContextData = computed(() => {
  return Boolean(
    inputContextArtifactsCount.value ||
      inputContextDirectUpstreams.value.length
  )
})
const rawFailureInfoJson = computed(() => {
  const fi = parseFailureInfo(data.value && data.value.failure_info)
  if (!fi) return ''
  try {
    return JSON.stringify(fi, null, 2)
  } catch (_) {
    return ''
  }
})
const rawPayloadJson = computed(() => {
  const p = data.value && data.value.payload
  if (!p) return ''
  try {
    const obj = typeof p === 'string' ? JSON.parse(p) : p
    return JSON.stringify(obj, null, 2)
  } catch (_) {
    return String(p)
  }
})
function shortId(id) {
  const s = String(id || '')
  return s.length > 12 ? s.slice(0, 8) + '…' : s
}
function fmtSec(sec) {
  const n = Number(sec)
  if (!Number.isFinite(n)) return '—'
  if (n < 60) return n + 's'
  const m = Math.floor(n / 60)
  const r = Math.round(n % 60)
  return m + 'm' + (r ? ' ' + r + 's' : '')
}
function fmtBytes(b) {
  const n = Number(b)
  if (!Number.isFinite(n) || n < 0) return ''
  if (n < 1024) return n + ' B'
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB'
  return (n / (1024 * 1024)).toFixed(2) + ' MB'
}
function copyText(text, toastMsg) {
  const val = String(text || '')
  if (!val) return
  const ok = () => G.app && G.app.showToast && G.app.showToast(toastMsg || '已复制')
  const fail = () => G.app && G.app.showToast && G.app.showToast('复制失败')
  if (G.window.navigator.clipboard && G.window.navigator.clipboard.writeText) {
    G.window.navigator.clipboard.writeText(val).then(ok, fail)
  } else {
    const ta = document.createElement('textarea')
    ta.value = val
    document.body.appendChild(ta)
    ta.select()
    try {
      document.execCommand('copy')
      ok()
    } catch (_) {
      fail()
    }
    ta.remove()
  }
}
function buildTaskInfoHtml(info) {
  if (!info) return ''
  const bits = []
  if (resolvedTaskId.value) bits.push('🆔 ' + esc(shortId(resolvedTaskId.value)))
  if (info.agent_name)
    bits.push(
      '🤖 ' +
        esc(info.agent_name) +
        (info.agent_version ? ' <span style="color:var(--t3)">v' + esc(info.agent_version) + '</span>' : '')
    )
  if (info.sandbox_provider)
    bits.push(
      '🖥 ' +
        esc(info.sandbox_provider) +
        (info.credential_uid8
          ? ' <span style="color:var(--t3)" title="Credential (systemctl: sandbox-worker-' +
            esc(info.credential_uid8) +
            ')">#' +
            esc(info.credential_uid8) +
            '</span>'
          : '')
    )
  if (info.sandbox_id) bits.push('🌐 ' + esc(info.sandbox_id))
  if (info.device_name) bits.push('🖥 ' + esc(info.device_name))
  if (info.last_ip) bits.push('🌐 ' + esc(info.last_ip))
  if (info.owner_name) bits.push('👤 ' + esc(info.owner_name))
  if (info.spec) bits.push('⚙️ ' + esc(info.spec))
  bits.push(logModelSegment(info))
  if (info.cpu_percent && !info.sandbox_provider)
    bits.push('📊 CPU ' + Number(info.cpu_percent).toFixed(1) + '%')
  if (info.memory_percent && !info.sandbox_provider)
    bits.push('💾 MEM ' + Number(info.memory_percent).toFixed(1) + '%')
  if (info.disk_percent && !info.sandbox_provider)
    bits.push('💿 DISK ' + Number(info.disk_percent).toFixed(1) + '%')
  if (info.load_avg && !info.sandbox_provider)
    bits.push('📈 Load ' + esc(info.load_avg))
  if (Array.isArray(info.wrote_files) && info.wrote_files.length)
    bits.push('📝 改文件 ' + info.wrote_files.length)
  return bits
    .map(function (b) {
      return '<span>' + b + '</span>'
    })
    .join('')
}
function loadTaskMeta(forceTaskId) {
  const tid = String(forceTaskId || resolvedTaskId.value || '')
  if (!tid) {
    taskMeta.value = null
    taskMetaLoadedId = ''
    return
  }
  if (taskMetaLoadedId === tid && taskMeta.value) {
    if (taskLog.taskId === tid && !taskLog.infoHtml) {
      taskLog.infoHtml = buildTaskInfoHtml(taskMeta.value)
    }
    return
  }
  taskMetaLoadedId = tid
  G.API.get('/task-logs/' + encodeURIComponent(tid) + '/info')
    .then(function (info) {
      if (!info || taskMetaLoadedId !== tid) return
      taskMeta.value = info
      if (taskLog.taskId === tid) {
        taskLog.infoHtml = buildTaskInfoHtml(info)
      }
    })
    .catch(function () {
      /* 静默降级 */
    })
}
function copyDiagnosticsBundle() {
  const d = data.value || {}
  const fi = parseFailureInfo(d.failure_info)
  const lines = [
    '# Grape 运行诊断包',
    `- Event Seq: #${d.seq || '—'}`,
    `- Repo / Issue: ${d.repo_key || '—'} / ${d.issue_id || '—'}`,
    `- Agent / Skill: ${agentName.value} (${d.agent_type || '—'}) / ${d.skill || '—'}`,
    `- Status: event=${d.status || '—'}, task=${resolvedTaskStatus.value || '—'}${d.status_conflict ? ' [CONFLICT]' : ''}`,
    `- Exit Code: ${resolvedExitCode.value !== null ? resolvedExitCode.value : '—'}`,
    `- Completion Reason: ${d.completion_reason || (fi && fi.completion_reason) || '—'}`,
    `- Task ID: ${resolvedTaskId.value || '—'}`,
    `- Flow Run ID: ${(flowRun.value && flowRun.value.run_id) || '—'}`,
    `- Engine / Model: ${telemEngineSummary.value || '—'} (device=${d.engine_device || '—'}, ip=${d.engine_ip || '—'})`,
    `- Timeline: created=${d.created_at || '—'} | started=${resolvedStartedAt.value || '—'} | completed=${resolvedCompletedAt.value || '—'} | queue=${queueWaitSec.value !== null ? queueWaitSec.value + 's' : '—'} | duration=${d.duration != null ? d.duration + 's' : '—'}`,
  ]
  if (d.self_loop_blocked) {
    lines.push(`- Self-Loop Blocked: true (${d.self_loop_reason || 'unknown'})`)
  }
  if (fi) {
    lines.push('', '## Failure Info', '```json', JSON.stringify(fi, null, 2), '```')
  }
  if (taskErrorsList.value.length) {
    lines.push('', '## Task Errors')
    taskErrorsList.value.forEach((e) => lines.push('- ' + e))
  }
  if (taskWroteFiles.value.length) {
    lines.push('', `## Wrote Files (${taskWroteFiles.value.length})`)
    taskWroteFiles.value.forEach((wf) =>
      lines.push(`- ${wf.path} (${wf.tool || 'write'}, ${fmtBytes(wf.bytes)})`)
    )
  }
  const logTail = taskLog.items.length
    ? taskLog.items.slice(-40).map((it) => `[${it.time || '--:--:--'}] [${it.type}${it.isError ? ':ERR' : ''}] ${it.tool ? it.tool + ' ' : ''}${it.content || (it.input ? JSON.stringify(it.input) : '')}`)
    : (Array.isArray(d.agent_logs) ? d.agent_logs.slice(-30).map((l) => JSON.stringify(l)) : [])
  if (logTail.length) {
    lines.push('', `## Recent Logs (last ${logTail.length})`, '```log', ...logTail, '```')
  }
  copyText(lines.join('\n'), '已复制完整诊断包（可直接粘贴排障）')
}
function exportTaskLog() {
  const d = data.value || {}
  const lines = taskLog.items.map((it) => {
    const ts = it.time || '--:--:--'
    const tag = it.type + (it.isError ? ':ERROR' : '')
    const body =
      it.type === 'tool_use'
        ? `${it.tool} ${it.input ? JSON.stringify(it.input) : ''}`
        : it.type === 'tool_result'
          ? `${it.tool ? it.tool + ': ' : ''}${it.content || ''}`
          : it.content || ''
    return `[${ts}] [${tag}] ${body}`
  })
  const text = lines.length ? lines.join('\n') : (d.result || '（无日志内容）')
  const blob = new Blob([text], { type: 'text/plain;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = `grape-event-${d.seq || 'log'}${resolvedTaskId.value ? '-' + resolvedTaskId.value.slice(0, 8) : ''}.log`
  document.body.appendChild(a)
  a.click()
  a.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}
const activeTab = ref(
  props.initialTab && ['result', 'logs', 'context', 'decision'].includes(props.initialTab)
    ? props.initialTab
    : props.initialData && (props.initialData.status === 'running' || props.initialData.status === 'pending')
      ? 'logs'
      : 'result'
)
watch(
  () => [props.initialTab, props.initialTabTick],
  ([tab]) => {
    if (!tab) return
    const norm = tab === 'decision' ? 'result' : tab
    if (['result', 'logs', 'context'].includes(norm)) {
      switchTab(norm)
    }
  }
)
const convDrawerOpen = ref(false)
function switchTab(tab) {
  const norm = tab === 'decision' ? 'result' : tab
  activeTab.value = norm
  if (norm === 'logs') {
    openCurrentLog(false)
  } else if (norm === 'context') {
    loadEventPrompt()
  }
}
function openThinkingLogs() {
  taskLog.level = 'reasoning'
  switchTab('logs')
}
function openCurrentLog() {
  const d = data.value || {}
  activeTab.value = 'logs'
  const targetTaskId = resolvedTaskId.value || (props.stepContext && props.stepContext.task_id) || ''
  if (!targetTaskId) return
  if (taskLog.open && taskLog.taskId === targetTaskId) return
  openTaskLog(targetTaskId, agentName.value + ' · #' + d.seq)
}
const flowRouteDecision = computed(() => {
  const txt = String((data.value && (data.value.result || data.value.result_text || data.value.summary)) || '')
  return parseFlowRouteFromText(txt)
})
const agentType = computed(() => data.value.agent_type || 'vod')
const agentName = computed(() => {
  if (flowEventMeta.value && flowEventMeta.value.stepLabel) {
    return flowEventMeta.value.stepLabel
  }
  const at = data.value.agent_type
  return (
    (G.window._AGENT_TYPES &&
      at &&
      G.window._AGENT_TYPES[at] &&
      G.window._AGENT_TYPES[at].display_name) ||
    at ||
    'vod'
  )
})
const backToTask = computed(() => G.window._eventFromTask && G.window._eventFromTask.taskId)
// 「返回需求详情」打开事件所属 Issue 的具体详情，而不是回落需求列表。
// PR 等非 Issue 事件解析为空号，保留原返回任务详情行为。
const eventIssueNum = computed(() => eventIssueNumber(data.value))
function goBackToTask() {
  const taskId = G.window._eventFromTask && G.window._eventFromTask.taskId
  const issueNum = eventIssueNum.value
  if (issueNum && G.window._backToTaskDetail) {
    G.window._backToTaskDetail(taskId, issueNum, String(data.value.repo_key || ''))
    return
  }
  if (taskId && G.window._backToTaskDetail) G.window._backToTaskDetail(taskId)
}

// Issue/PR 链接
const isPR = computed(() => String(data.value.issue_id || '').startsWith('#pr_'))
// 系统留痕事件（重派/停滞/阻塞时间线）：本身没有引擎、没有任务、没有执行日志，
// 真正的执行挂在 payload.event_seq 指向的原事件上。详情页必须点明这一点，
// 否则用户会以为「派了一个没人接的任务」，还会在这一行上点重派/重做。
// 口径单一来源：后端 attach_trace_origins 在事件上写 `is_trace` / `trace_kind`，
// 前端只消费，不再各自维护事件类型表（QA #5402 第二轮 CS1-11）。
function isTraceRow(d) {
  return !!(d && d.is_trace === true)
}
const isTraceEvent = computed(() => isTraceRow(data.value))
// 留痕行对应的原事件：后端已解析好 origin_event_seq（event_seq 或 task_id 反查）。
function traceOriginSeq(d) {
  if (!isTraceRow(d)) return 0
  return Number(d.origin_event_seq) || 0
}
// 留痕行不该单独成页：直接换成原事件（replaceState，历史里不留这张空页）。
// 取不到原事件号时不跳，按普通事件页展示（引擎行会注明这是系统留痕）。
function redirectIfTrace(d) {
  const origin = traceOriginSeq(d)
  if (!origin || String(origin) === String((d && d.seq) || '')) return false
  navEvent(origin)
  return true
}
const issueLabel = computed(() => {
  const raw = String(data.value.issue_id || '')
  const num = isPR.value ? raw.replace(/^#pr_/, '').split('_')[0] : raw.replace(/^#/, '')
  return isPR.value ? 'PR #' + num : raw ? 'Issue ' + raw : 'Issue —'
})
const issueUrl = computed(() => {
  const raw = String(data.value.issue_id || '')
  const num = isPR.value ? raw.replace(/^#pr_/, '').split('_')[0] : raw.replace(/^#/, '')
  if (!num || !data.value.repo_key) return ''
  return vcsUrl(data.value.repo_key, isPR.value ? '/pull/' + num : '/issues/' + num)
})

// ── Issue #5415：阶段徽标 / 迷你进度条 / 流水线入口 ──
const pipelineStage = computed(() => normalizeStage(data.value.agent_type))
const pipelineIssueNum = computed(() => parseIssueNumber(data.value.issue_id))
const isPipelineEvent = computed(() => !!pipelineStage.value && !!pipelineIssueNum.value)
const stageBadgeColor = computed(() => stageColor(pipelineStage.value))
const stageBadgeLabel = computed(
  () => stageLabel(pipelineStage.value, (k) => G.I18N.t(k)) || data.value.agent_type || ''
)
const stageSkillName = computed(() => data.value.skill_display_name || data.value.skill || '')
const stageHoverTitle = computed(() => {
  const name = stageBadgeLabel.value
  return stageSkillName.value ? name + ' · ' + stageSkillName.value : name
})

// Scene node list: reuse the page's existing scene/pipeline payload when available
// (so custom scenes without sre render only their real nodes); degrade to the
// standard five stages when it cannot be resolved. No backend interface change.
const sceneNodesByScene = ref({})
let sceneLoadRepo = ''
let sceneLoadPromise = null
function loadSceneNodes() {
  if (isPR.value) {
    sceneNodesByScene.value = {}
    return
  }
  const repo = String(data.value.repo_key || '')
  const bare = stripRepoPrefix(repo)
  if (!bare) return
  if (sceneLoadRepo === bare && sceneLoadPromise) return
  sceneLoadRepo = bare
  sceneLoadPromise = G.API.get('/scenes/with-pipeline?repo=' + encodeURIComponent(bare))
    .then(function (res) {
      // 慢响应可能在本事件已切到别的仓库/PR 后返回：仅在仓库与 PR 态仍一致时回填，
      // 否则丢弃，避免用旧仓场景节点覆盖当前进度。
      const nowBare = stripRepoPrefix(String(data.value.repo_key || ''))
      if (isPR.value || nowBare !== bare) return
      const map = {}
      const scenes = (res && res.scenes) || []
      scenes.forEach(function (s) {
        const fgNodes = (s && s.pipeline && s.pipeline.flow_graph && Array.isArray(s.pipeline.flow_graph.nodes))
          ? s.pipeline.flow_graph.nodes
              .filter((n) => n && n.kind === 'agent_step' && n.enabled !== false)
              .map((n) => ({ id: n.id, tag: n.id, label: n.label || n.name || n.id, skill: '' }))
          : []
        if (s && s.id && fgNodes.length) map[s.id] = fgNodes
      })
      sceneNodesByScene.value = map
    })
    .catch(function () {
      /* 场景节点不可得时退化为标准五阶段，不阻断事件页 */
    })
    .then(function () {
      sceneLoadPromise = null
    })
}
const stageNodes = computed(() => {
  const fr = flowRun.value
  const frFgNodes =
    fr && fr.flow_graph && Array.isArray(fr.flow_graph.nodes)
      ? fr.flow_graph.nodes
          .filter((n) => n && n.kind === 'agent_step' && n.enabled !== false)
          .map((n) => ({
            id: n.id,
            tag: n.id,
            label: n.label || n.name || n.id,
            skill: n.skill || (n.config && n.config.skill) || '',
          }))
      : []
  if (frFgNodes.length) return frFgNodes
  const sceneId = String(data.value.scene_id || '')
  const found = sceneId ? sceneNodesByScene.value[sceneId] : null
  if (found && found.length) return found
  return []
})
const stageCurrentIndex = computed(() => stageIndexOf(stageNodes.value, pipelineStage.value))
function miniKind(node, i) {
  const cur = stageCurrentIndex.value
  if (cur < 0) return 'dim'
  if (i === cur) {
    if (data.value.status === 'completed') return 'done'
    if (data.value.status === 'failed') return 'failed'
    return 'run'
  }
  return i < cur ? 'done' : 'dim'
}
function miniColor(node, i) {
  if (miniKind(node, i) === 'dim') return 'var(--c-text-3)'
  const tag = nodeTag(node)
  return stageColor(tag) || 'var(--a)'
}
function miniTitle(node) {
  const tag = nodeTag(node)
  const name = (node && node.label) || stageLabel(tag, (k) => G.I18N.t(k)) || tag
  const skill = node.skill_display_name || node.skill || ''
  return skill ? name + ' · ' + skill : name
}
function goPipeline() {
  if (!isPipelineEvent.value) return
  const nav = G.app && G.app.nav
  if (!nav) return
  nav('pipe', pipelineIssueNum.value, {
    repoKey: data.value.repo_key || '',
    stage: pipelineStage.value,
  })
}

// ── 动态片段（Issue #342 等价：全量渲染与轮询更新共用）──
const engineText = computed(() => {
  const d = data.value
  let inner
  if (isTraceEvent.value)
    // 留痕行没有引擎：之前显示「未派发引擎」会被读成「任务没人领」
    inner = '<span class="ts t3">' + esc(t('trace_no_engine')) + '</span>'
  else if (!d.engine_instance)
    inner = '<span class="ts t3">' + esc(t('engine_undispatched')) + '</span>'
  else {
    const h = d.engine_health
    let health = ''
    if (h && h.score !== null && h.score !== undefined) {
      const sc = h.score === 0 ? 'var(--r)' : h.score < 50 ? 'var(--y)' : 'var(--g)'
      const hb = h.heartbeat_alive === false ? ' · 失联' : ''
      health =
        ' · <span style="color:' +
        sc +
        ';font-weight:600">健康分 ' +
        h.score +
        '</span>' +
        (h.consecutive_failures > 0
          ? ' <span class="ts t3" style="font-size:10px">连续失败 ' +
            h.consecutive_failures +
            '</span>'
          : '') +
        hb
    }
    inner =
      '<b>' +
      esc(d.runtime || d.backend || 'OpenCode') +
      '</b>' +
      (d.engine_device ? '<span class="ts t3"> · ' + esc(d.engine_device) + '</span>' : '') +
      (d.engine_ip ? '<span class="ts t3"> · ' + esc(d.engine_ip) + '</span>' : '') +
      health
    // Issue #1255：引擎行补模型段（用量优先；已派发但无模型 → 「模型未知」；未派发不展示）
    inner += modelSegment(d)
  }
  return '<span style="color:var(--t3)">Engine:</span> ' + inner
})
// Issue #1255 / #6456：引擎模型段——用量聚合优先；缺失时按后端 engine_model_state
// 区分「还没采集」与「真的没有」，不再一律「模型未知」。
function modelSegment(d) {
  if (!d || !d.engine_instance) return ''
  if (d.engine_model)
    return (
      ' · <span style="color:var(--t3)">' +
      esc(t('model') || '模型') +
      '</span> <b>' +
      esc(d.engine_model) +
      '</b>'
    )
  const st = d.engine_model_state || ''
  const label = ' <span style="color:var(--t3)">' + esc(modelText('model', '模型')) + '</span> '
  const kv = MODEL_STATE_KEYS[st] || MODEL_STATE_KEYS.unknown
  // unknown 词条本身已含「模型」语义（模型未知/Model unknown），再拼前缀会渲染成「模型 模型未知」。
  // 空串同样走拼接分支会得到同一结果：滚动升级窗口里后端尚未附 engine_model_state。
  if (!st || st === 'unknown')
    return ' ·<span class="ts t3">' + esc(modelText(kv[0], kv[1])) + '</span>'
  return ' ·' + label + '<span class="ts t3">' + esc(modelText(kv[0], kv[1])) + '</span>'
}
// 模型段状态 -> (i18n key, 中文兜底) 的单源映射（与后端 model_state.py 的状态集对齐）
const MODEL_STATE_KEYS = {
  pending: ['model_pending', '待采集（任务结束后）'],
  unsupported: ['model_unsupported', '不采集（该引擎无用量）'],
  interrupted: ['model_interrupted', '未采集（任务未正常结束）'],
  missing: ['model_missing', '未采集（用量缺失）'],
  no_model: ['model_no_model', '已采集（缺模型名）'],
  unknown: ['model_unknown', '未知']
}

// t() 缺键时回显键名（truthy），`t(k) || 中文` 兜不住——这里把回显当缺失
function modelText(key, fallback) {
  const v = t(key)
  return v && v !== key ? v : fallback
}
const durationText = computed(() => {
  const d = data.value
  return '<span style="color:var(--t3)">Duration:</span> ' + (d.duration ? d.duration + 's' : '—')
})
function redispatchVisible(d) {
  // 系统留痕行不是执行载体：在它上面点「重新派发」会建出一条挂错 event_seq 的任务
  if (isTraceEvent.value) return false
  const _ts = d.started_at ? new Date(d.started_at).getTime() : 0
  const _created = d.created_at ? new Date(d.created_at).getTime() : 0
  return (
    d.status === 'failed' ||
    // Issue #566：cancelled 与 failed 同样可重新派发
    d.status === 'cancelled' ||
    ((d.status === 'running' || d.status === 'pending') &&
      ((_ts && Date.now() - _ts > 10 * 60 * 1000) ||
        (!_ts && _created && Date.now() - _created > 10 * 60 * 1000))) ||
    (d.task && d.task.task_status === 'dispatched')
  )
}
const statusText = computed(() => {
  const d = data.value
  const rv = redispatchVisible(d)
  // 留痕行不提供 A2A 重做入口：它没有任务可重做，点下去只会再建一条挂错 seq 的任务
  const a2a =
    !isTraceEvent.value &&
    d.status === 'completed' &&
    d.issue_id &&
    !String(d.issue_id).startsWith('#pr_')
  const label =
    d.status === 'completed'
      ? t('status_success')
      : d.status === 'failed'
        ? t('status_failed')
        : d.status === 'cancelled'
          ? // Issue #566：cancelled 独立标签（此前被拼成「⏳ cancelled」）
            t('status_cancelled') || '⊘ 已取消'
          : d.status === 'pending'
            ? t('status_pending') || '排队中'
            : t('status_running_prefix') + d.status
  let html =
    '<span class="' +
    (d.status === 'completed'
      ? 'tgx'
      : d.status === 'failed'
        ? 'tr'
        : d.status === 'cancelled'
          ? 't3'
          : d.status === 'pending'
            ? ''
            : 'ty') +
    '">' +
    esc(label) +
    '</span>'
  if (rv)
    html +=
      ' <button class="bt bt-o bt-s" style="margin-left:8px" data-ev-act="redispatch">' +
      esc(t('btn_redispatch')) +
      '</button> <button class="bt bt-o bt-s" style="margin-left:4px" data-ev-act="localretry">' +
      esc(t('btn_local_retry')) +
      '</button>'
  // Issue #4965：自循环拦截事件的 owner/维护者自助清除入口（后端仍做权限强校验）
  const ss = d.self_service || {}
  if (ss.blocked && ss.allowed)
    html +=
      ' <button class="bt bt-o bt-s" style="margin-left:8px" data-ev-act="clearselfloop">' +
      esc(t('btn_clear_self_loop')) +
      '</button>'
  if (a2a)
    html +=
      ' <button class="bt bt-o bt-s" style="margin-left:8px" data-ev-act="a2aredo">' +
      esc(t('btn_a2a_redo')) +
      '</button>'
  if (d.status === 'running' || d.status === 'pending')
    html +=
      ' <button class="bt bt-r bt-s" style="margin-left:8px" data-ev-act="terminate" title="' +
      esc(t('terminate_title')) +
      '">' +
      esc(t('btn_terminate')) +
      '</button>'
  return html
})
const failExpanded = ref(false)
function parseFailureInfo(raw) {
  if (!raw) return null
  if (typeof raw === 'string') {
    try {
      const parsed = JSON.parse(raw)
      return parsed && typeof parsed === 'object' ? parsed : null
    } catch (e) {
      return null
    }
  }
  return typeof raw === 'object' ? raw : null
}
const failReasonText = computed(() => {
  const d = data.value
  const fi = parseFailureInfo(d.failure_info)
  const errs = ((d.task && d.task.task_errors) || [])
    .map((e) => String(e || '').trim())
    .filter(Boolean)
  if (d.status !== 'failed' && !fi && !errs.length) return ''
  // Issue #494：result 为空/不足时补 task.errors 归因（超时等失败此前零归因）
  const txt = (d.result || '').toString().trim()
  const parts = []
  if (txt) parts.push(txt)
  if (errs.length && errs.join('\n') !== txt) parts.push(errs.join('\n'))
  const full = parts.join('\n')
  const message = (fi && fi.message) || full
  // Issue #3433：结构化原因优先；历史事件缺字段降级提示，不报错
  const boxStyle =
    'margin-top:6px;background:color-mix(in srgb, var(--r) 8%, transparent);border:1px solid color-mix(in srgb, var(--r) 18%, transparent);border-radius:10px;padding:10px 12px;font-size:12px;color:var(--r);line-height:1.6'
  const row = (label, value) =>
    '<div><b>' + esc(label) + '：</b><span style="white-space:pre-wrap;word-break:break-word">' + esc(value) + '</span></div>'
  let html = '<div class="ev-fail-box" style="' + boxStyle + '">'
  const LIMIT = 600
  if (message) {
    const expandable = message.length > LIMIT
    const shown = expandable && failExpanded.value ? message : message.slice(0, LIMIT) + (expandable ? '…' : '')
    html += row(t('fail_reason'), shown)
    if (expandable) {
      html +=
        ' <a href="javascript:void(0)" data-ev-act="failtoggle" style="color:var(--a);white-space:nowrap">' +
        esc(t(failExpanded.value ? 'fail_collapse' : 'fail_expand')) +
        '</a>'
    }
  }
  if (fi) {
    const phase = fi.phase_label || fi.phase
    if (phase) html += row(t('fail_phase'), phase)
    const errKind = [fi.error_type, fi.error_class, fi.error_source].filter(Boolean).join(' · ')
    if (errKind) html += row(t('fail_type'), errKind)
    const exitC = fi.exit_code !== null && fi.exit_code !== undefined ? fi.exit_code : d.exit_code
    if (exitC !== null && exitC !== undefined) html += row('退出码 (Exit Code)', String(exitC))
    if (fi.root_cause && fi.root_cause !== message) html += row('根因归类', fi.root_cause)
    const compReason = fi.completion_reason || d.completion_reason
    if (compReason) html += row('终止/完成原因', compReason)
    const engine = [fi.runtime, fi.agent].filter(Boolean).join(' / ')
    if (engine) html += row(t('fail_engine'), engine)
    const loc = [
      fi.module ? 'module=' + fi.module : '',
      fi.port ? 'port=' + fi.port : '',
      fi.first_frame ? 'frame=' + fi.first_frame : '',
    ]
      .filter(Boolean)
      .join(' · ')
    if (loc) html += row('定位线索', loc)
    if (fi.request_id) html += row('Request ID', fi.request_id)
    if (fi.progress) {
      const pStr = typeof fi.progress === 'object' ? JSON.stringify(fi.progress) : String(fi.progress)
      if (pStr && pStr !== '{}') html += row('失败前进度', pStr)
    }
    if (fi.suggested_action || fi.action_label) {
      html += row('系统建议', [fi.action_label, fi.suggested_action].filter(Boolean).join(' — '))
    }
    if (Array.isArray(fi.engines) && fi.engines.length) {
      const engSummary = fi.engines
        .map((eg) => {
          if (typeof eg === 'string') return eg
          return [eg.name || eg.runtime || eg.id, eg.reason || eg.error || eg.status].filter(Boolean).join(': ')
        })
        .filter(Boolean)
        .join('；')
      if (engSummary) html += row('候选引擎诊断', engSummary)
    }
    if (fi.retryable === true) {
      html += '<div style="margin-top:4px">' + esc(t('fail_retryable_hint')) + '</div>'
    } else if (fi.retryable === false) {
      html += '<div style="margin-top:4px">' + esc(t('fail_manual_hint')) + '</div>'
    }
  } else if (d.status === 'failed') {
    if (d.exit_code !== null && d.exit_code !== undefined) html += row('退出码 (Exit Code)', String(d.exit_code))
    if (d.completion_reason) html += row('终止原因', d.completion_reason)
    html +=
      '<div style="margin-top:4px;color:var(--t3,#86868b);font-size:11px">' +
      esc(t('fail_legacy_hint')) +
      '</div>'
  }
  // 始终补充展示底层 task_errors（即使已有 failure_info，也避免丢失调度器/引擎原始异常堆栈）
  const extraErrs = errs.filter((e) => !message || !message.includes(e))
  if (extraErrs.length) {
    html +=
      '<div style="margin-top:6px;padding-top:6px;border-top:1px dashed color-mix(in srgb, var(--r) 25%, transparent)"><b>底层任务异常 (task_errors)：</b><pre style="margin:4px 0 0;white-space:pre-wrap;word-break:break-word;font-size:11px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace">' +
      esc(extraErrs.join('\n')) +
      '</pre></div>'
  }
  const retryLabel =
    fi && fi.retryable === true ? t('btn_redispatch') : t('btn_fail_retry')
  html +=
    '<div style="margin-top:8px"><b>' +
    esc(t('fail_actions')) +
    '：</b> <button class="bt bt-o bt-s" data-ev-act="failretry">' +
    esc(retryLabel) +
    '</button> <button class="bt bt-o bt-s" style="margin-left:4px" data-ev-act="failfeedback">' +
    esc(t('btn_contact_human')) +
    '</button></div>'
  html += '</div>'
  return html
})
// 换事件时收起失败原因并同步加载任务元信息（含修改文件清单）
watch(
  () => [data.value && data.value.seq, resolvedTaskId.value],
  () => {
    failExpanded.value = false
    loadTaskMeta()
  }
)
// Issue #5415: repo or PR/Issue mode changed → reload that repo's scene nodes for the mini progress.
// (PR→non-PR in the same repo must also reload, so track isPR as well.)
watch(
  () => [data.value && data.value.repo_key, isPR.value],
  () => {
    sceneLoadRepo = ''
    sceneLoadPromise = null
    loadSceneNodes()
  }
)
const logRowText = computed(() => {
  const d = data.value
  if (d.task && d.task.task_id)
    return (
      '<div style="margin-top:4px"><a href="javascript:void(0)" data-ev-act="tasklog" style="color:var(--a);text-decoration:underline">' +
      esc(t('view_realtime_log')) +
      '</a></div>'
    )
  return (
    '<div style="margin-top:4px"><a href="javascript:void(0)" data-ev-act="inlinelog" style="color:var(--a);text-decoration:underline">' +
    esc(t('view_log')) +
    '</a></div>'
  )
})
function buildStructuredHtml(o) {
  if (!o) return ''
  const actions = Array.isArray(o.actions)
    ? o.actions
        .map(function (a) {
          return '<div>• ' + esc(a) + '</div>'
        })
        .join('')
    : ''
  const arts = Array.isArray(o.artifacts)
    ? o.artifacts
        .map(function (a) {
          return '<span class="tgx" style="margin-right:6px">' + esc(a) + '</span>'
        })
        .join('')
    : ''
  let html = ''
  if (o.conclusion)
    html +=
      '<div style="font-size:12px;margin-bottom:3px"><b>' +
      esc(t('label_conclusion')) +
      '</b> ' +
      esc(o.conclusion) +
      '</div>'
  if (actions)
    html +=
      '<div style="font-size:12px;margin-bottom:3px"><b>' +
      esc(t('label_actions')) +
      '</b> ' +
      actions +
      '</div>'
  if (arts)
    html +=
      '<div style="font-size:12px;margin-bottom:3px"><b>' +
      esc(t('label_artifacts')) +
      '</b> ' +
      arts +
      '</div>'
  if (o.next_step)
    html +=
      '<div style="font-size:12px;margin-bottom:3px"><b>' +
      esc(t('label_next_step')) +
      '</b> ' +
      esc(o.next_step) +
      '</div>'
  if (o.issue_summary)
    html +=
      '<div style="font-size:12px;color:var(--a)"><b>' +
      esc(t('label_issue_summary')) +
      '</b> ' +
      esc(o.issue_summary) +
      '</div>'
  return html
}
function tryStructuredResult(r) {
  if (!r) return null
  const s = String(r).trim()
  if (!(s.startsWith('{') && s.endsWith('}'))) return null
  try {
    const o = JSON.parse(s)
    return o && (o.conclusion || o.actions || o.artifacts || o.issue_summary) ? o : null
  } catch (e) {
    return null
  }
}
const processingText = computed(() => {
  const d = data.value
  const result = d.result || d.summary || ''
  const arch = d.archive || null
  const structuredObj = (arch && arch.output) || extractEmbeddedStructured(result)
  const structuredHtml = buildStructuredHtml(structuredObj)
  const narrative = stripCodeBlocksForSummary(result)
  const parts = []
  if (structuredHtml) {
    parts.push(
      '<div style="margin-bottom:10px;padding:10px 12px;background:var(--bg);border-radius:8px;border-left:3px solid var(--a)">' +
        structuredHtml +
        '</div>'
    )
  }
  if (narrative && narrative !== result.trim() && structuredHtml) {
    parts.push('<div class="ev__narrative">' + renderMarkdown(narrative) + '</div>')
  } else if (!structuredHtml && narrative) {
    parts.push('<div class="ev__narrative">' + renderMarkdown(narrative) + '</div>')
  }
  if (parts.length) return parts.join('')
  if (d.status === 'running' || d.status === 'pending') {
    return '<div style="color:var(--t3)">Agent 正在执行中，点击右上角「查看执行日志」可实时跟踪进度…</div>'
  }
  return '<div style="color:var(--t3)">' + esc(t('no_conclusion')) + '</div>'
})

// statusText/logRowText 里动态按钮用事件委托（@click 绑在容器 div 上，v-html 渲染前后都有效）
function onInfoClick(ev) {
  const a = ev.target.closest('[data-ev-act]')
  if (!a) return
  const act = a.dataset.evAct
  if (act === 'redispatch') ((redispatch.open = true), (redispatch.seq = data.value.seq))
  else if (act === 'clearselfloop') openClearSelfLoop(data.value.seq, data.value.self_loop_reason)
  else if (act === 'localretry') ((localRetry.open = true), (localRetry.seq = data.value.seq))
  else if (act === 'a2aredo') openA2aRedo(data.value.seq)
  else if (act === 'terminate') doTerminateEvent(data.value.seq)
  else if (act === 'tasklog' || act === 'inlinelog') switchTab('logs')
  else if (act === 'failtoggle') failExpanded.value = !failExpanded.value // Issue #494：失败原因展开/收起
  else if (act === 'failretry') ((redispatch.open = true), (redispatch.seq = data.value.seq))
  else if (act === 'failfeedback') openFeedback()
}

// ── prompt 加载 ──
const promptMeta = ref('')
const promptContent = ref('')
let promptLoadedSeq = 0
function loadEventPrompt() {
  const taskId = data.value.task && data.value.task.task_id
  const seq = data.value.seq
  if (!taskId) {
    promptContent.value = t('no_task')
    promptMeta.value = ''
    return
  }
  if (promptLoadedSeq === seq) return
  promptLoadedSeq = seq
  promptContent.value = t('loading_prompt')
  G.API.get('/task-logs/' + encodeURIComponent(taskId) + '/info')
    .then(function (info) {
      if (!info) {
        promptContent.value = t('load_failed')
        return
      }
      const prompt = info.prompt || ''
      const fullLen = info.prompt_full_length || 0
      promptMeta.value = fullLen > 0 ? t('char_count', { len: fullLen }) : ''
      if (!prompt) promptContent.value = t('prompt_empty')
      else {
        const truncated =
          fullLen > prompt.length ? '\n\n' + t('prompt_truncated', { len: fullLen }) : ''
        promptContent.value = prompt + truncated
      }
    })
    .catch(function (e) {
      if (e && e.name === 'AbortError' && e.silent) return
      promptContent.value = t('load_failed')
    })
}
// prompt 卡片折叠 & 全屏
const promptExpanded = ref(false)
let promptFs = false
let promptOrigParent = null
function togglePromptFullscreen() {
  if (!promptFs) {
    promptExpanded.value = true
  }
  const body = document.querySelector('.ev__promptbody')
  if (!body) return
  if (!promptFs) {
    body.style.display = ''
    promptOrigParent = body.parentElement
    const fs = document.createElement('div')
    fs.id = 'promptFullscreen'
    fs.style.cssText =
      'position:fixed;inset:0;z-index:1001;background:#000;display:flex;flex-direction:column;box-sizing:border-box'
    const bar = document.createElement('div')
    bar.style.cssText =
      'display:flex;align-items:center;gap:8px;padding:10px 14px;border-bottom:1px solid #2a3140;flex-shrink:0'
    const title = document.createElement('span')
    title.style.cssText = 'font-size:13px;font-weight:600;color: var(--on-accent);margin-right:auto'
    title.textContent = t('section_prompt')
    const btn = document.createElement('button')
    btn.textContent = t('fullscreen_restore_btn')
    btn.style.cssText =
      'border:1px solid #3a4150;background:transparent;color:#c8d0e0;border-radius:6px;padding:3px 10px;font-size:12px;cursor:pointer'
    btn.onclick = togglePromptFullscreen
    bar.appendChild(title)
    bar.appendChild(btn)
    fs.appendChild(bar)
    body.style.maxHeight = 'none'
    body.style.flex = '1'
    body.style.borderRadius = '0'
    fs.appendChild(body)
    document.body.appendChild(fs)
    promptFs = true
  } else {
    const fs = document.getElementById('promptFullscreen')
    if (!fs) return
    body.style.maxHeight = ''
    body.style.flex = ''
    body.style.borderRadius = ''
    if (promptOrigParent) promptOrigParent.appendChild(body)
    promptOrigParent = null
    fs.remove()
    promptFs = false
  }
}

// ── 对话面板（Issue #35 条件渲染）──
const gateOpen = ref(false)
const gateLoaded = ref(false)
const gateText = computed(() =>
  gateOpen.value
    ? '<span class="tgx">' + esc(t('gate_open')) + '</span>'
    : '<span class="tr">' + esc(t('gate_closed')) + '</span>'
)
const convPanelVisible = ref(false)
const convMessages = ref([])
const convDraft = ref('')
const convStreaming = ref(false)
// Issue #5429：处理中计时 + 排队位次；断线重连与 /status 兜底轮询
const convElapsed = ref(0)
const convQueuePos = ref(0)
let convStartedAt = 0
let convElapsedTimer = null
let convPollTaskId = ''
let convPollSeq = 0
let convPrevTaskIds = []
const knowledge = ref({})
const knowledgeCards = computed(() =>
  Object.keys(knowledge.value || {}).filter(function (s) {
    return knowledge.value[s]
  })
)
const flowRows = computed(() =>
  (Array.isArray(convMessages.value) ? convMessages.value : [])
    .filter(function (m) {
      return m.role === 'system' && (m.content || '').indexOf('🔄') === 0
    })
    .map(function (m) {
      return m.content
    })
)
const outcomeVisible = computed(() => knowledgeCards.value.length > 0 || flowRows.value.length > 0)
function knowledgeSummary(scope) {
  const content = knowledge.value[scope] || ''
  return (
    content
      .substring(0, 30)
      .replace(/\n/g, ' ')
      .replace(/- \[seq[^\]]*\] /g, '') +
    '… (' +
    content.length +
    '字)'
  )
}
function renderBubble(m) {
  return renderMarkdown(m.content || '')
}
function loadConversation() {
  const seq = data.value.seq
  if (!seq) return Promise.resolve()
  return G.API.get('/events/' + seq + '/thread')
    .then(function (d) {
      const gate = d.gate || {}
      const msgs = Array.isArray(d.messages) ? d.messages : []
      const hasMsgs = msgs.length > 0
      gateOpen.value = !!gate.open
      gateLoaded.value = true
      convPanelVisible.value = hasMsgs || !!gate.open
      if (hasMsgs) convDrawerOpen.value = true
      convMessages.value = msgs
      knowledge.value = d.knowledge || {}
      nextTick(function () {
        const el = document.getElementById('convMessages')
        if (el) el.scrollTop = el.scrollHeight
      })
    })
    .catch(function () {
      /* ignore：与老代码同款静默降级 */
    })
}
function autoResize(ev) {
  const el = ev && ev.target
  if (!el) return
  el.style.height = 'auto'
  el.style.height = Math.min(el.scrollHeight, 120) + 'px'
}

// 对话发送（v31 submit/stream）
let convStreamAbort = null
function setConvTask(seq, task) {
  try {
    G.window.sessionStorage.setItem('conv_task_' + seq, JSON.stringify(task))
  } catch (e) {
    /* ignore */
  }
}
function getConvTask(seq) {
  try {
    const s = G.window.sessionStorage.getItem('conv_task_' + seq)
    return s ? JSON.parse(s) : null
  } catch (e) {
    return null
  }
}
function clearConvTask(seq) {
  try {
    G.window.sessionStorage.removeItem('conv_task_' + seq)
  } catch (e) {
    /* ignore */
  }
}
// Issue #5429：处理中计时（1s 刷新，显示「已 N 秒」）
function stopConvProgress() {
  if (convElapsedTimer) {
    clearTimeout(convElapsedTimer)
    convElapsedTimer = null
  }
  convElapsed.value = 0
  convQueuePos.value = 0
}
function tickConvElapsed() {
  convElapsed.value = Math.floor((Date.now() - convStartedAt) / 1000)
  convElapsedTimer = setTimeout(tickConvElapsed, 1000)
}
function startConvProgress(status, position) {
  stopConvProgress()
  convStartedAt = Date.now()
  convElapsed.value = 0
  convQueuePos.value = status === 'queued' ? position || 1 : 0
  convElapsedTimer = setTimeout(tickConvElapsed, 1000)
}
function stopConvPoll() {
  convStatusPoller.stop()
  convPollTaskId = ''
  convPollSeq = 0
  convPrevTaskIds = []
}
function startConvPoll(taskId, seq) {
  // 串行队列里前一条被新流 abort 后仍要轮询其终态，保证上一条回复也能及时补拉
  if (convPollTaskId && convPollTaskId !== taskId) convPrevTaskIds.push(convPollTaskId)
  convPollTaskId = taskId
  convPollSeq = seq
  convStatusPoller.start()
}
function pollPrevTasks() {
  if (!convPrevTaskIds.length) return
  convPrevTaskIds.slice().forEach(function (pid) {
    G.API.get('/events/chat/task/' + pid + '/status')
      .then(function (st) {
        if (st && (st.status === 'done' || st.status === 'error' || st.status === 'not_found')) {
          convPrevTaskIds = convPrevTaskIds.filter(function (x) {
            return x !== pid
          })
          loadConversation()
        }
      })
      .catch(function () {
        /* 上一轮兜底查询失败不阻断当前任务 */
      })
  })
}
function showConvFailure(reason) {
  convMessages.value = convMessages.value.filter(function (m) {
    return !m._streaming
  })
  convMessages.value.push({ role: 'agent', content: '⚠️ ' + (reason || t('error_reply')), _failed: true })
  nextTick(scrollConv)
}
function finishConvDone(seq) {
  convStreaming.value = false
  stopConvPoll()
  stopConvProgress()
  clearConvTask(seq)
  loadConversation()
}
function finishConvFailure(seq, reason) {
  convStreaming.value = false
  stopConvPoll()
  stopConvProgress()
  clearConvTask(seq)
  // 先补拉已落库内容，线程里没有终态气泡时再补一条可读失败原因
  Promise.resolve(loadConversation()).then(function () {
    const msgs = convMessages.value || []
    const last = msgs[msgs.length - 1]
    if (!last || last.role !== 'agent') showConvFailure(reason)
  })
}
// /status 兜底轮询：2s 一次，done/error 后立即补拉 /thread
const convStatusPoller = createSessionPoller({
  intervalMs: 2000,
  degradeIntervalMs: 10000,
  tick: function () {
    pollPrevTasks()
    const tid = convPollTaskId
    const sq = convPollSeq
    if (!tid) {
      convStatusPoller.stop()
      return
    }
    G.API.get('/events/chat/task/' + tid + '/status')
      .then(function (st) {
        convStatusPoller.noteSuccess()
        if (!st || !st.status) return
        if (st.status === 'queued') {
          convQueuePos.value = st.queue_position || 1
          convStreaming.value = true
          return
        }
        if (st.status === 'running') {
          convQueuePos.value = 0
          convStreaming.value = true
          return
        }
        if (st.status === 'done') finishConvDone(sq)
        else if (st.status === 'error')
          finishConvFailure(sq, st.reason || st.error || st.result || '')
        else if (st.status === 'not_found') finishConvFailure(sq, t('error_reply'))
      })
      .catch(function (e) {
        convStatusPoller.noteError(e)
      })
  },
  onSessionExpired: markSessionExpired,
})
function sendConversation() {
  const seq = data.value.seq
  const msg = (convDraft.value || '').trim()
  if (!msg || !seq) return
  convDraft.value = ''
  convMessages.value.push({ role: 'user', content: msg })
  convStreaming.value = true
  startConvProgress('running')
  nextTick(scrollConv)
  G.API.post('/events/' + seq + '/chat/submit', { message: msg })
    .then(function (r) {
      if (r.status === 'error' || !r.task_id) {
        convStreaming.value = false
        stopConvProgress()
        convMessages.value.push({ role: 'agent', content: r.error || t('send_failed_paren') })
        return
      }
      const status = r.status === 'queued' ? 'queued' : 'running'
      setConvTask(seq, { task_id: r.task_id, status: status })
      startConvProgress(status, r.queue_position)
      startConvPoll(r.task_id, seq)
      streamConvTask(r.task_id, seq)
    })
    .catch(function () {
      convStreaming.value = false
      stopConvProgress()
      convMessages.value.push({ role: 'agent', content: t('send_failed_paren') })
    })
}
function upsertConvBubble(html) {
  // 单气泡 upsert（批6同款）
  let idx = -1
  for (let i = convMessages.value.length - 1; i >= 0; i--) {
    if (convMessages.value[i]._streaming) {
      idx = i
      break
    }
  }
  if (idx < 0) {
    convMessages.value.push({ role: 'agent', content: '', _streaming: true })
    idx = convMessages.value.length - 1
  }
  convMessages.value[idx]._html = html
  nextTick(scrollConv)
}
function reconnectConvTask(taskId, seq) {
  // Issue #5429：断线按 task_id 重连；等兜底轮询判定终态后不再重连
  if (!getConvTask(seq) || convPollTaskId !== taskId) return
  setTimeout(function () {
    if (getConvTask(seq) && convPollTaskId === taskId) streamConvTask(taskId, seq)
  }, 1500)
}
async function streamConvTask(taskId, seq) {
  if (convStreamAbort) {
    convStreamAbort.abort()
    convStreamAbort = null
  }
  const ac = new AbortController()
  convStreamAbort = ac
  let finalText = ''
  let terminal = false
  try {
    const token = (await G.API.ensureTokenValid()) || ''
    const resp = await fetch('/api/events/chat/task/' + taskId + '/stream', {
      headers: { Authorization: 'Bearer ' + token },
      signal: ac.signal,
    })
    if (resp.status === 401) {
      markSessionExpired()
      return
    }
    if (!resp.ok || !resp.body) {
      reconnectConvTask(taskId, seq)
      return
    }
    const reader = resp.body.getReader()
    const dec = new TextDecoder()
    let buf = ''
    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      buf += dec.decode(value, { stream: true })
      const lines = buf.split('\n')
      buf = lines.pop() || ''
      lines.forEach(function (line) {
        if (!line.startsWith('data: ')) return
        try {
          const d = JSON.parse(line.substring(6))
          if (d.type === 'done') {
            terminal = true
            finalText = d.text || finalText
            finishConvDone(seq)
          } else if (d.type === 'error') {
            terminal = true
            finishConvFailure(seq, d.text || t('error_reply'))
          } else if (d.type === 'text' && d.text) {
            finalText += d.text
            upsertConvBubble(renderMarkdown(finalText))
          } else if (d.type === 'thinking') {
            convStreaming.value = true
          }
        } catch (e) {
          /* ignore */
        }
      })
      nextTick(scrollConv)
    }
    if (!terminal) reconnectConvTask(taskId, seq)
  } catch (e) {
    if (e && e.name === 'AbortError') return
    reconnectConvTask(taskId, seq)
  }
}
function scrollConv() {
  const el = document.getElementById('convMessages')
  if (el) el.scrollTop = el.scrollHeight
}
// resume（app.js 切回 event 页时调）
G.window.resumeConvTask = function () {
  const seq = data.value.seq
  if (!seq) return
  const task = getConvTask(seq)
  if (task && task.task_id) {
    G.API.get('/events/chat/task/' + task.task_id + '/status')
      .then(function (st) {
        if (st.status === 'running' || st.status === 'queued') {
          convStreaming.value = true
          startConvProgress(st.status, st.queue_position)
          startConvPoll(task.task_id, seq)
          streamConvTask(task.task_id, seq)
        } else if (st.status === 'error') {
          finishConvFailure(seq, st.reason || st.error || st.result || '')
        } else if (st.status === 'not_found') {
          stopConvPoll()
          clearConvTask(seq)
          loadConversation()
        } else {
          finishConvDone(seq)
        }
      })
      .catch(function () {
        /* ignore：与老代码同款静默降级 */
      })
  } else {
    G.API.get('/events/' + seq + '/thread')
      .then(function (d) {
        const msgs = d.messages || []
        const lastMsg = msgs[msgs.length - 1]
        if (lastMsg && lastMsg.role === 'user' && lastMsg.task_id) {
          setConvTask(seq, { task_id: lastMsg.task_id, status: 'running' })
          G.window.resumeConvTask()
        }
      })
      .catch(function () {
        /* ignore：与老代码同款静默降级 */
      })
  }
}
// 对话全屏（CSS 类切换，DOM 不搬运）
const convFs = ref(false)
function toggleConvFullscreen() {
  convFs.value = !convFs.value
}

// 清空对话
const clearConv = reactive({ open: false, pos: {} })
function askClearConv(ev) {
  clearConv.pos = {
    left: Math.min(ev.clientX, G.window.innerWidth - 240) + 'px',
    top: Math.min(ev.clientY + 10, G.window.innerHeight - 140) + 'px',
  }
  clearConv.open = true
}
function doClearConv() {
  clearConv.open = false
  const seq = data.value.seq
  G.API.del('/events/' + seq + '/chat')
    .then(function (d) {
      if (d.ok) {
        G.app.showToast(t('clear_conv_done'))
        loadConversation()
      } else G.app.showToast((d.detail && d.detail.message) || '清空失败')
    })
    .catch(function (e) {
      G.app.showToast(e.message || '清空失败')
    })
}

// ── 知识弹窗/删除 ──
const knowledgeModal = reactive({ open: false, scope: '' })
const knowledgeModalHtml = computed(function () {
  return renderMarkdown((knowledge.value || {})[knowledgeModal.scope] || '')
})
function showKnowledgeDetail(scope) {
  knowledgeModal.scope = scope
  knowledgeModal.open = true
}
const projectDel = reactive({ open: false, scope: '' })
function quickDeleteKnowledge(scope) {
  if (scope === 'project') projectDel.open = true
  else deleteKnowledge(scope)
}
function confirmProjectDelete() {
  projectDel.open = false
  deleteKnowledge(projectDel.scope)
}
function deleteKnowledge(scope) {
  knowledgeModal.open = false
  G.API.del('/events/' + data.value.seq + '/knowledge/' + scope)
    .then(function (d) {
      if (d.ok) {
        G.app.showToast(t('knowledge_deleted'))
        loadConversation()
      } else G.app.showToast((d.detail && d.detail.message) || '删除失败')
    })
    .catch(function (e) {
      G.app.showToast(e.message || '删除失败')
    })
}

// ── 轮询（Issue #342：非终态 5s 局部更新，指纹防抖；
//    Issue #3812：会话失效即停机，杜绝登录页已切换但后台仍每 5s 打 401）──
const EVENT_POLL_INTERVAL_MS = 5000
const EVENT_POLL_DEGRADE_MS = 15000
let pollSeq = 0
let pollBusy = false
let lastFp = ''
function isFlowRunActive(d) {
  const frSt = String((d && d.flow_run && d.flow_run.status) || '')
  return frSt === 'running' || frSt === 'pending' || frSt === 'awaiting_approval'
}
function fingerprint(d) {
  const fr = d && d.flow_run
  const stepFp =
    fr && fr.step_states
      ? Object.keys(fr.step_states)
          .sort()
          .map(function (k) {
            const s = fr.step_states[k] || {}
            return k + ':' + s.status + ':' + (s.seq || 0) + ':' + (s.awaiting_approval ? 1 : 0) + ':' + (s.duration || '')
          })
          .join('|')
      : ''
  return JSON.stringify([
    d.status,
    d.duration,
    d.result,
    d.summary,
    d.engine_instance,
    d.runtime,
    d.backend,
    d.engine_device,
    d.engine_ip,
    (d.engine_health && d.engine_health.score) || null,
    d.archive && d.archive.output ? JSON.stringify(d.archive.output) : null,
    (d.task && d.task.task_status) || '',
    (d.task && d.task.task_id) || '',
    (d.agent_logs || []).length,
    fr ? fr.status : '',
    fr ? fr.steps_completed : 0,
    fr ? fr.steps_failed : 0,
    fr ? fr.current_step_id : '',
    stepFp,
  ])
}
// Issue #3812：会话失效态（横幅 + 重新登录入口），与 IssuesView #3734 同构
const sessionExpired = ref(false)
// Issue #3812：停机收口——所有常驻定时器 + 在途流一并收敛（幂等）
function markSessionExpired() {
  stopPoll()
  tlStatusPoller.stop()
  if (tlAborter) {
    tlAborter.abort()
    tlAborter = null
  }
  sessionExpired.value = true
}
// Issue #3812：登录恢复后仅回启「仍在看着的」详情/日志（隐藏视图不复活，避免后台打点）
function resumeAfterSessionRestored() {
  if (!sessionExpired.value) return
  sessionExpired.value = false
  if (G.window._currentView === 'event' && data.value && data.value.seq) startPoll(data.value)
  if (taskLog.open && !taskLog.inline && taskLog.taskId) {
    tlStatusPoller.start()
    if (!tlAborter) taskLogStream()
  }
}
function relogin() {
  if (G.app && G.app.showLogin) G.app.showLogin()
}
function pollTick() {
  if (!pollSeq || pollBusy) return
  const viewOk = G.window._currentView === 'event' || (props.embedded && G.window._currentView === 'pipe')
  if (!viewOk) {
    stopPoll()
    return
  }
  pollBusy = true
  G.API.get('/events/detail/' + pollSeq)
    .then(function (d2) {
      pollBusy = false
      detailPoller.noteSuccess()
      const stillOk = G.window._currentView === 'event' || (props.embedded && G.window._currentView === 'pipe')
      if (!stillOk || pollSeq !== d2.seq) return
      const evTerminal =
        d2.status === 'completed' ||
        d2.status === 'failed' ||
        d2.status === 'cancelled' ||
        d2.status === 'stopped'
      if (evTerminal && !isFlowRunActive(d2)) {
        stopPoll()
        data.value = d2
        return
      }
      const fp = fingerprint(d2)
      if (fp === lastFp) return
      lastFp = fp
      data.value = d2
    })
    .catch(function (e) {
      pollBusy = false
      // Issue #3812：旧实现此处静默吞错（401 也继续 5s 打点）；现在 401 立即停机并
      // 亮横幅，非 401 连续 3 次降频 15s，任一次成功即复位常规节奏。
      detailPoller.noteError(e)
    })
}
const detailPoller = createSessionPoller({
  intervalMs: EVENT_POLL_INTERVAL_MS,
  degradeIntervalMs: EVENT_POLL_DEGRADE_MS,
  tick: pollTick,
  onSessionExpired: markSessionExpired,
  onSessionRestored: resumeAfterSessionRestored,
})
function startPoll(d) {
  const st = (d && d.status) || ''
  const evTerminal = st === 'completed' || st === 'failed' || st === 'cancelled' || st === 'stopped'
  if (evTerminal && !isFlowRunActive(d)) {
    stopPoll()
    return
  }
  const seq = d && d.seq
  if (!seq) {
    stopPoll()
    return
  }
  if (sessionExpired.value) {
    stopPoll()
    return
  }
  if (detailPoller.isRunning() && pollSeq === seq) return
  stopPoll()
  pollSeq = seq
  detailPoller.start()
}
function stopPoll() {
  detailPoller.stop()
  pollSeq = 0
}
G.window._stopEventPoll = stopPoll

// ── 导航 ──
function navEvent(seq) {
  if (!seq || seq < 1) return
  if (props.embedded) {
    emit('select-seq', Number(seq))
    return
  }
  G.API.get('/events/detail/' + seq)
    .then(function (d) {
      // 留痕行不是执行载体：跳到（或被人手动翻到）它时直接换成原事件页
      if (redirectIfTrace(d)) return
      const titleEl = document.getElementById('pageTitle')
      if (titleEl) titleEl.textContent = G.I18N.t('events.page_title_prefix', { seq: seq })
      data.value = d
      lastFp = fingerprint(d)
      promptLoadedSeq = 0
      loadConversation()
      startPoll(d)
      try {
        G.window.history.replaceState(null, '', '#event/' + seq)
      } catch (e) {
        /* ignore */
      }
    })
    .catch(function (e) {
      const status = (e && e.status) || 0
      if (status === 403) {
        G.app.showToast(t('nav_forbidden', { seq: seq }))
        return
      }
      const detail = (e && e.detail) || {}
      const maxSeq = detail.max_seq
      if (maxSeq && maxSeq > 0 && maxSeq !== seq) navEvent(maxSeq)
    })
}
// 契约由入口 entries/event-view.js 持有（fresh mount + initialData 注入）。
// 组件内只暴露「就地更新」内部钩子，不占用 window.renderEventDetail —— 否则
// nav('event', seq) 第二次进来会命中本函数：它只改 data/轮询，不重建 DOM，
// 而 nav 已把主区写成 loading 占位，页面就永久停在「加载中...」（刷新才恢复）。
G.window.__eventViewApply = function (d) {
  // 留痕行（重派/停滞/阻塞）直接重定向到原事件，不渲染空事件页
  if (redirectIfTrace(d)) return
  data.value = d
  lastFp = fingerprint(d)
  loadConversation()
  startPoll(d)
}

// ── 反馈 ──
function openFeedback() {
  if (G.window.openFeedbackDialog) G.window.openFeedbackDialog({ event_seq: data.value.seq })
}

// ── 重派发/本机重试/A2A ──
const redispatch = reactive({ open: false, seq: 0 })
// Issue #4965：owner/维护者受控清除自循环标记并重派
const clearSelfLoop = reactive({ open: false, seq: 0, reason: '', reasonCode: '', submitting: false })
function openClearSelfLoop(seq, reasonCode) {
  clearSelfLoop.seq = seq
  clearSelfLoop.reason = ''
  clearSelfLoop.reasonCode = reasonCode || ''
  clearSelfLoop.submitting = false
  clearSelfLoop.open = true
}
function doClearSelfLoop() {
  const reason = (clearSelfLoop.reason || '').trim()
  if (!reason) {
    G.app.showToast(t('clear_self_loop_reason_required'))
    return
  }
  clearSelfLoop.submitting = true
  G.API.post('/events/' + clearSelfLoop.seq + '/redispatch', {
    clear_self_loop: true,
    reason: reason,
  })
    .then(function (d) {
      clearSelfLoop.open = false
      clearSelfLoop.submitting = false
      const cleared = d && d.self_loop_cleared
      const clearedAny = cleared && (cleared.cleared_skipped || cleared.cleared_ledger)
      G.app.showToast(t(clearedAny
        ? 'clear_self_loop_toast_success'
        : 'clear_self_loop_toast_not_cleared'))
      G.app.nav('event', d && d.event_seq ? d.event_seq : clearSelfLoop.seq)
    })
    .catch(function (e) {
      clearSelfLoop.submitting = false
      G.app.showToast(
        t('clear_self_loop_toast_failed', {
          msg: (e.detail && e.detail.message) || e.message || e
        })
      )
    })
}
function doRedispatch() {
  redispatch.open = false
  G.API.post('/events/' + redispatch.seq + '/redispatch')
    .then(function (d) {
      // Issue #2508: token_reissued=false means the task credential was not
      // refreshed, so the rerun cannot call the grape CLI at all.
      if (d && d.token_reissued === false) {
        G.app.showToast(t('redispatch_token_stale'))
      } else {
        G.app.showToast(t('redispatch_toast_success'))
      }
      G.app.nav('event', (d && d.event_seq) ? d.event_seq : redispatch.seq)
    })
    .catch(function (e) {
      const ss = e.detail && e.detail.self_service
      if (ss && ss.blocked && ss.allowed) {
        // Issue #4965：失败响应携带自助入口标识——有权限的 owner 直接进入清除确认
        openClearSelfLoop(ss.event_seq || redispatch.seq, ss.reason_code)
      }
      G.app.showToast(
        t('redispatch_toast_failed', { msg: (e.detail && e.detail.message) || e.message || e })
      )
    })
}
const localRetry = reactive({ open: false, seq: 0 })
function doLocalRetry() {
  localRetry.open = false
  G.API.post('/events/' + localRetry.seq + '/redispatch?local_only=true')
    .then(function () {
      G.app.showToast(t('local_retry_toast_success'))
      G.app.nav('event', localRetry.seq)
    })
    .catch(function (e) {
      G.app.showToast(
        t('local_retry_toast_failed', { msg: (e.detail && e.detail.message) || e.message || e })
      )
    })
}
const a2aRedo = reactive({
  open: false,
  seq: 0,
  sel: '',
  next: '',
  flowSteps: [],
  flowRunId: '',
})
function openA2aRedo(seq) {
  const fr = flowRun.value
  const fg = fr && fr.flow_graph
  const nodes = (fg && Array.isArray(fg.nodes) ? fg.nodes : []).filter(
    (n) =>
      n &&
      n.enabled !== false &&
      (n.kind === 'agent_step' || n.type === 'agent_step' || (!n.kind && !n.type && n.id && n.id !== 'trigger'))
  )
  if (nodes.length > 0) {
    const states = (fr && fr.step_states) || {}
    const steps = nodes.map((n) => {
      const st = states[n.id] || {}
      return {
        id: n.id,
        label: n.label || n.name || n.id,
        done: st.status === 'completed' || st.status === 'done',
      }
    })
    const d = data.value || {}
    const curStepId = (d.payload && d.payload.flow_step_id) || d.flow_step_id || ''
    let nextStepId = ''
    if (curStepId && Array.isArray(fg.edges)) {
      const edge = fg.edges.find(
        (e) =>
          e &&
          (e.from || e.source) === curStepId &&
          steps.some((s) => s.id === (e.to || e.target))
      )
      if (edge) nextStepId = edge.to || edge.target
    }
    if (!nextStepId) {
      const pending = steps.find((s) => !s.done && s.id !== curStepId)
      if (pending) nextStepId = pending.id
    }
    a2aRedo.seq = seq
    a2aRedo.flowSteps = steps
    a2aRedo.flowRunId = (fr && fr.run_id) || ''
    a2aRedo.next = nextStepId
    a2aRedo.sel = nextStepId
    a2aRedo.open = true
    return
  }
  G.API.get('/events/' + seq + '/a2a-redo/scene')
    .then(function (s) {
      showA2aRedo(seq, s || {})
    })
    .catch(function () {
      showA2aRedo(seq, {})
    })
}
function showA2aRedo(seq, sceneInfo) {
  a2aRedo.seq = seq
  const flowSteps = Array.isArray(sceneInfo.flow_steps) ? sceneInfo.flow_steps : []
  a2aRedo.flowSteps = flowSteps
  a2aRedo.flowRunId = ''
  a2aRedo.next = sceneInfo.next_agent || ''
  a2aRedo.sel =
    a2aRedo.next && flowSteps.some((st) => st.id === a2aRedo.next)
      ? a2aRedo.next
      : (flowSteps[0] && flowSteps[0].id) || ''
  a2aRedo.open = true
}
function pickA2aRedo(a) {
  a2aRedo.sel = a
}
function doA2aRedo() {
  const target = a2aRedo.sel
  const seq = a2aRedo.seq
  if (!target) return
  const payload = { step_id: target, flow_run_id: a2aRedo.flowRunId }
  const fire = function () {
    a2aRedo.open = false
    G.API.post('/events/' + seq + '/a2a-redo', payload)
      .then(function (d) {
        if (d && d.skipped) G.app.showToast(t('a2a_redo_skipped', { reason: d.skipped }))
        else if (d && d.seq) {
          G.app.showToast(t('a2a_redo_success', { seq: d.seq }))
          G.app.nav('event', d.seq)
        } else if (d && d.ok) {
          G.app.showToast(t('a2a_redo_success', { seq: d.seq || seq }))
        } else
          G.app.showToast(
            t('a2a_redo_failed', { msg: (d && (d.error || d.message)) || t('a2a_redo_unknown') })
          )
      })
      .catch(function (e) {
        G.app.showToast(
          t('a2a_redo_failed', { msg: (e.detail && e.detail.message) || e.message || e })
        )
      })
  }
  const isDone = a2aRedo.flowSteps.some((s) => s.id === target && s.done)
  if (isDone) {
    G.app.showConfirm(t('a2a_redo_confirm'), fire, { danger: true })
    return
  }
  fire()
}

// ── 终止 ──
function doTerminateEvent(seq) {
  G.API.post('/events/' + seq + '/terminate')
    .then(function () {
      G.app.showToast(t('task_terminated_sent'))
      G.API.get('/events/detail/' + seq).then(function (d) {
        data.value = d
      })
    })
    .catch(function (e) {
      G.app.showToast(t('terminate_failed', { msg: e.message || e }))
    })
}

// ── 任务日志模态（SSE 实时 + 内联，支持 按步骤查看 / 原始日志）──
const taskLog = reactive({
  open: false,
  modal: false,
  inline: false,
  title: '',
  taskId: '',
  seq: 0,
  following: false,
  statusHtml: '',
  infoHtml: '',
  items: [],
  expandAll: true,
  level: 'all',
  search: '',
  inlineCount: 0,
  hasMsg: false,
  streamError: '',
  streamPermanentError: false,
})
const killBtnVisible = ref(false)
let tlAborter = null
// Issue #3812：任务日志弹窗状态轮询（5s）——401 即停机，非 401 连续 3 次降频 15s
const TL_POLL_INTERVAL_MS = 5000
const TL_POLL_DEGRADE_MS = 15000
function tlStatus(text, color) {
  taskLog.statusHtml = '<span style="color:' + (color || 'var(--t3)') + '">' + esc(text) + '</span>'
}
function normalizeLogItem(payload, isInline) {
  if (!payload) return null
  const type = payload.type || 'log'
  const rawTime = isInline ? (payload.time || payload.ts) : (payload.created_at || payload.ts)
  const time = rawTime ? String(fmtLocalTime(rawTime) || rawTime).substring(11, 19) : ''
  const parseMaybeJson = (val) => {
    if (typeof val !== 'string') return val
    const trimmed = val.trim()
    if (!trimmed || (trimmed[0] !== '{' && trimmed[0] !== '[')) return val
    try {
      return JSON.parse(trimmed)
    } catch (_) {
      return val
    }
  }
  if (type === 'tool_use') {
    let tool = payload.tool || ''
    let input = payload.input !== undefined ? payload.input : null
    const rawData = isInline ? (payload.msg !== undefined ? payload.msg : payload.data) : payload.data
    if (rawData !== undefined && rawData !== null) {
      const parsed = parseMaybeJson(rawData)
      if (parsed && typeof parsed === 'object') {
        if (!tool && parsed.tool) tool = parsed.tool
        if ((input === null || input === undefined) && parsed.input !== undefined) input = parsed.input
      } else if (!tool && typeof parsed === 'string' && parsed.trim()) {
        tool = parsed.trim()
      }
    }
    if (typeof input === 'string') {
      const parsedInp = parseMaybeJson(input)
      if (parsedInp && typeof parsedInp === 'object') input = parsedInp
    }
    return { type: 'tool_use', time, tool: String(tool || 'tool'), input, content: '' }
  }
  if (type === 'tool_result') {
    let rawRes = isInline
      ? (payload.output !== undefined && payload.output !== ''
          ? payload.output
          : payload.msg !== undefined
            ? payload.msg
            : payload.data !== undefined
              ? payload.data
              : payload.content)
      : (payload.output !== undefined && payload.output !== ''
          ? payload.output
          : payload.content !== undefined && payload.content !== ''
            ? payload.content
            : payload.data)
    const metaInp = payload.input && typeof payload.input === 'object' ? payload.input : null
    let isErr = Boolean(
      payload.is_error ||
      payload.isError ||
      (metaInp && (metaInp.is_error || metaInp.isError || (metaInp.exit_code != null && Number(metaInp.exit_code) !== 0)))
    )
    let toolName = payload.tool || ''
    const parsed = parseMaybeJson(rawRes)
    if (parsed && typeof parsed === 'object') {
      if (parsed.is_error || parsed.isError || (parsed.exit_code != null && Number(parsed.exit_code) !== 0)) {
        isErr = true
      }
      if (!toolName && parsed.tool) toolName = parsed.tool
      rawRes =
        typeof parsed.text === 'string'
          ? parsed.text
          : typeof parsed.content === 'string'
            ? parsed.content
            : typeof parsed.output === 'string'
              ? parsed.output
              : JSON.stringify(parsed, null, 2)
    }
    const content = String(rawRes || '')
    if (!isErr && /^(Error:|Traceback \(most recent call last\)|Exception:|FATAL|Command failed|exit status [1-9])/i.test(content.trim())) {
      isErr = true
    }
    return { type: 'tool_result', time, tool: String(toolName || ''), input: null, content, isError: isErr }
  }
  let rawContent = isInline
    ? (payload.msg !== undefined ? payload.msg : payload.data !== undefined ? payload.data : payload.content)
    : (payload.content !== undefined ? payload.content : payload.data)
  if (rawContent && typeof rawContent === 'object') {
    if (type === 'repo_base') {
      const phase = rawContent.phase || ''
      const elapsed = rawContent.elapsed_sec != null ? ` (${rawContent.elapsed_sec}s)` : ''
      rawContent = `[repo_base] ${phase}${elapsed} ${rawContent.repo_key || ''}`.trim()
    } else if (typeof rawContent.text === 'string' || typeof rawContent.content === 'string') {
      rawContent = rawContent.text || rawContent.content
    } else {
      try {
        rawContent = JSON.stringify(rawContent)
      } catch (_) {
        rawContent = String(rawContent)
      }
    }
  }
  const content = String(rawContent || '')
  const isError = type === 'error' || type === 'stderr'
  return { type, time, tool: '', input: null, content, isError }
}
function summarizeToolInput(tool, input) {
  if (!input || typeof input !== 'object') return ''
  const cand =
    input.command ||
    input.filePath ||
    input.path ||
    input.pattern ||
    input.query ||
    input.url ||
    ''
  if (cand) {
    const s = String(cand).replace(/\s+/g, ' ').trim()
    return s.length > 90 ? s.slice(0, 90) + '…' : s
  }
  try {
    const s = JSON.stringify(input)
    return s.length > 80 ? s.slice(0, 80) + '…' : s
  } catch (_) {
    return ''
  }
}
function renderCompactToolHtml(it) {
  const preview = summarizeToolInput(it.tool, it.input)
  let detailJson = ''
  try {
    detailJson = it.input ? JSON.stringify(it.input, null, 2) : ''
  } catch (_) {}
  const timeHtml = it.time ? '<span class="ev__tl-time">' + esc(it.time) + '</span>' : ''
  if (!detailJson || detailJson === '{}') {
    return (
      '<div class="ev__tl-row ev__tl-tool">' +
      timeHtml +
      '🔧 <span class="ev__tl-toolname">' +
      esc(it.tool) +
      '</span></div>'
    )
  }
  return (
    '<details class="ev__tl-tooldet"><summary>' +
    timeHtml +
    '🔧 <span class="ev__tl-toolname">' +
    esc(it.tool) +
    '</span>' +
    (preview ? ' <span class="ev__tl-toolpre">' + esc(preview) + '</span>' : '') +
    '</summary><pre class="ev__tl-toolpre-body">' +
    esc(detailJson) +
    '</pre></details>'
  )
}
function tlLine(it) {
  const type = it.type || 'log'
  const timeHtml = it.time ? '<span class="ev__tl-time">' + esc(it.time) + '</span>' : ''
  if (type === 'tool_use') return renderCompactToolHtml(it)
  if (type === 'tool_result') {
    const content = String(it.content || '')
    const preview = content.replace(/\s+/g, ' ').trim()
    const head = (it.isError ? '❌ 工具报错' : '📤 工具返回') + (it.tool ? ' (' + it.tool + ')' : '')
    const cls = it.isError ? 'ev__tl-tooldet is-err' : 'ev__tl-tooldet is-res'
    if (content.length <= 160 && !content.includes('\n')) {
      return (
        '<div class="ev__tl-row ' +
        (it.isError ? 'ev__tl-errrow' : 'ev__tl-resrow') +
        '">' +
        timeHtml +
        '<span class="ev__tl-toolname">' +
        esc(head) +
        '</span> <span style="white-space:pre-wrap;word-break:break-word">' +
        esc(content) +
        '</span></div>'
      )
    }
    return (
      '<details class="' +
      cls +
      '"' +
      (it.isError ? ' open' : '') +
      '><summary>' +
      timeHtml +
      '<span class="ev__tl-toolname">' +
      esc(head) +
      '</span> <span class="ev__tl-toolpre">' +
      esc(preview.slice(0, 100) + (preview.length > 100 ? '…' : '')) +
      '</span></summary><pre class="ev__tl-toolpre-body">' +
      esc(content) +
      '</pre></details>'
    )
  }
  const icon =
    type === 'error'
      ? '❌'
      : type === 'stderr'
        ? '🔴'
        : type === 'warning' || type === 'warn'
          ? '⚠️'
          : type === 'task:retry'
            ? '↻'
            : type === 'reasoning'
              ? '🤔'
              : type === 'step_start'
                ? '▶'
                : type === 'step_finish'
                  ? '✅'
                  : type === 'repo_base'
                    ? '📦'
                    : type === 'system' || type === 'status'
                      ? 'ℹ️'
                      : type === 'text'
                        ? '💬'
                        : '·'
  const color =
    type === 'error' || type === 'stderr'
      ? '#ff6b6b'
      : type === 'task:retry' || type === 'warning' || type === 'warn'
        ? '#f5b041'
        : type === 'reasoning'
          ? '#a0aac0'
          : type === 'repo_base' || type === 'system' || type === 'status'
            ? '#8fa3bf'
            : type === 'step_start' || type === 'step_finish'
              ? '#7a85a0'
              : '#e0e6f0'
  return (
    '<div class="ev__tl-row">' +
    timeHtml +
    icon +
    ' <span style="color:' +
    color +
    ';white-space:pre-wrap;word-break:break-word">' +
    esc(it.content || '') +
    '</span></div>'
  )
}
function groupLogsBySteps(items) {
  const steps = []
  let cur = null
  const ensureCur = (title, time, isRealStep = false) => {
    if (!cur) {
      cur = { title: title || '执行过程', time: time || '', tokens: '', items: [], tools: {}, hasText: false, hasError: false, isRealStep }
      steps.push(cur)
    }
    return cur
  }
  items.forEach((it) => {
    if (!it) return
    if (it.type === 'step_start') {
      const m = String(it.content || '').match(/Step\s+\d+/i)
      cur = {
        title: m ? m[0] : 'Step ' + (steps.length + 1),
        time: it.time || '',
        tokens: '',
        items: [],
        tools: {},
        hasText: false,
        hasError: false,
        isRealStep: true,
      }
      steps.push(cur)
      return
    }
    if (it.type === 'step_finish') {
      const target = ensureCur('Step ' + (steps.length + 1), it.time, true)
      const tm = String(it.content || '').match(/tokens\s*=\s*(\d+)/i)
      if (tm) target.tokens = fmtTok(Number(tm[1])) + ' tokens'
      return
    }
    const target = ensureCur('执行日志', it.time, false)
    target.items.push(it)
    if (it.type === 'tool_use') {
      const tn = it.tool || 'tool'
      target.tools[tn] = (target.tools[tn] || 0) + 1
    } else if (it.type === 'text') {
      target.hasText = true
    } else if (it.type === 'error' || it.type === 'stderr' || it.isError) {
      target.hasError = true
    }
  })
  return steps
}
function isLogErrorItem(it) {
  return Boolean(it && (it.type === 'error' || it.type === 'stderr' || it.isError))
}
function isLogWarningItem(it) {
  return Boolean(it && (it.type === 'warning' || it.type === 'warn' || it.type === 'task:retry'))
}
const taskLogStats = computed(() => {
  let errors = 0
  let warnings = 0
  let tools = 0
  let texts = 0
  let reasoning = 0
  for (const it of taskLog.items) {
    if (!it) continue
    if (isLogErrorItem(it)) errors++
    else if (isLogWarningItem(it)) warnings++
    if (it.type === 'tool_use' || it.type === 'tool_result') tools++
    if (it.type === 'text') texts++
    if (it.type === 'reasoning') reasoning++
  }
  return { errors, warnings, tools, texts, reasoning }
})
const taskLogStepsAll = computed(() => groupLogsBySteps(taskLog.items))
const taskLogStepCount = computed(() => taskLogStepsAll.value.length)
const hasGroupedSteps = computed(() => {
  const st = taskLogStepsAll.value
  return st.length > 1 || (st.length === 1 && Boolean(st[0].isRealStep))
})
function onClickAllLogs() {
  if (taskLog.level !== 'all') {
    taskLog.level = 'all'
    return
  }
  if (hasGroupedSteps.value) {
    taskLog.expandAll = !taskLog.expandAll
  }
}
const renderedTaskLogHtml = computed(() => {
  const kw = String(taskLog.search || '').trim().toLowerCase()
  const lvl = taskLog.level || 'all'
  const matchItem = (it) => {
    if (lvl === 'error' && !isLogErrorItem(it) && !isLogWarningItem(it)) return false
    if (lvl === 'reasoning' && it.type !== 'reasoning' && it.type !== 'thinking') return false
    if (lvl === 'tool' && it.type !== 'tool_use' && it.type !== 'tool_result') return false
    if (lvl === 'text' && it.type !== 'text') return false
    if (!kw) return true
    const hay = [it.type, it.tool, it.content, it.input ? JSON.stringify(it.input) : '']
      .join(' ')
      .toLowerCase()
    return hay.includes(kw)
  }
  const all = taskLog.items.filter(matchItem)
  if (!all.length) {
    const emptyMsg = kw
      ? '未匹配到包含该关键词的日志'
      : lvl !== 'all'
        ? '当前筛选分类下暂无日志记录（点击「全部」可查看完整日志）'
        : taskLog.streamError
          ? '日志流连接失败：' + taskLog.streamError
          : '暂无日志记录'
    return '<div style="color:#7a85a0;padding:12px 4px">' + esc(emptyMsg) + '</div>'
  }
  // 统一时间线视图：存在步骤分段时自动按步骤分组（默认全部展开展示完整原始日志）；无步骤分段时直接平铺原始日志
  const steps = groupLogsBySteps(all)
  const useStepGroups = steps.length > 1 || (steps.length === 1 && Boolean(steps[0].isRealStep))
  if (!useStepGroups) {
    return all.map((it) => tlLine(it)).join('')
  }
  return steps
    .map((st) => {
      const toolSummary = Object.keys(st.tools)
        .map((k) => k + (st.tools[k] > 1 ? ' ×' + st.tools[k] : ''))
        .join(', ')
      const openAttr = taskLog.expandAll || st.hasError || kw ? ' open' : ''
      const badges =
        (st.hasText ? '<span class="ev__tl-badge is-text">💬 含回复</span>' : '') +
        (st.hasError ? '<span class="ev__tl-badge is-err">❌ 含错误</span>' : '') +
        (st.tokens ? '<span class="ev__tl-badge">' + esc(st.tokens) + '</span>' : '')
      const body = st.items.length
        ? st.items.map((it) => tlLine(it)).join('')
        : '<div class="ev__tl-row" style="color:#7a85a0">（无工具调用或输出）</div>'
      return (
        '<details class="ev__tl-step"' +
        openAttr +
        '><summary class="ev__tl-stephdr">' +
        '<span class="ev__tl-stepname">' +
        esc(st.title) +
        '</span>' +
        (st.time ? '<span class="ev__tl-time">' + esc(st.time) + '</span>' : '') +
        (toolSummary ? '<span class="ev__tl-steptools">🔧 ' + esc(toolSummary) + '</span>' : '') +
        badges +
        '</summary><div class="ev__tl-stepbody">' +
        body +
        '</div></details>'
      )
    })
    .join('')
})
function fmtTok(v) {
  v = Number(v) || 0
  return v >= 1e6 ? (v / 1e6).toFixed(1) + 'M' : v >= 1000 ? (v / 1000).toFixed(1) + 'K' : String(v)
}
// Issue #1255：执行模型 + 该任务真实 token 明细（主模型内联 ↑in ↓out，其余模型收成 +N 悬浮）。
// 与老页 events.js 的 _tlLoadInfo 同口径；Vue 移植时整段丢失，实时日志只剩 CPU/MEM。
function logModelSegment(info) {
  if (!info.model) {
    // Issue #6456：与事件详情同一状态机——running 是「待采集」，不是「未知」
    const st = info.model_state || ''
    const kv = MODEL_STATE_KEYS[st] || MODEL_STATE_KEYS.unknown
    // unknown 词条本身已含「模型」语义，再拼前缀会渲染成「模型 模型未知」；
    // 空串（后端未附 model_state）同属缺省，不得拼接。
    if (!st || st === 'unknown')
      return (
        '🧠 <span class="ts t3">' + esc(modelText(kv[0], kv[1])) + '</span>'
      )
    return (
      '🧠 <span style="color:var(--t3)">' +
      esc(modelText('model', '模型')) +
      ' ' +
      esc(modelText(kv[0], kv[1])) +
      '</span>'
    )
  }
  const ms = Array.isArray(info.models) ? info.models : []
  const top = ms.find(function (m) {
    return m && m.model === info.model
  }) || ms[0] || null
  let out = '🧠 ' + esc(info.model)
  if (top && (top.input || top.output))
    out +=
      ' <span style="color:var(--t3)">· ↑' +
      fmtTok(top.input) +
      ' ↓' +
      fmtTok(top.output) +
      '</span>'
  const others = ms.filter(function (m) {
    return m && m.model !== info.model
  })
  const tip = others
    .map(function (m) {
      return m.model + ' (↑' + fmtTok(m.input) + ' ↓' + fmtTok(m.output) + ')'
    })
    .join('、')
  if (tip) out += ' <span class="t3" title="' + esc(tip) + '">+' + others.length + '</span>'
  return out
}
function hydrateFallbackLogDiagnostics(d) {
  const items = []
  const logs = (d && d.agent_logs) || []
  if (logs.length) {
    logs.forEach(function (l) {
      const norm = normalizeLogItem(l, true)
      if (norm) items.push(norm)
    })
  }
  const fi = parseFailureInfo(d && d.failure_info)
  const errs = ((d && d.task && d.task.task_errors) || [])
    .map((e) => String(e || '').trim())
    .filter(Boolean)
  if (!items.length) {
    if (fi && fi.message) {
      items.push({
        type: 'error',
        time: '',
        tool: '',
        input: null,
        content: `[failure_info · ${fi.phase_label || fi.phase || fi.error_type || 'error'}] ${fi.message}`,
        isError: true,
      })
    }
    errs.forEach((e) => {
      items.push({ type: 'error', time: '', tool: '', input: null, content: `[task_error] ${e}`, isError: true })
    })
    if (!items.length && d && d.result) {
      items.push({
        type: d.status === 'failed' ? 'error' : 'text',
        time: '',
        tool: '',
        input: null,
        content: String(d.result),
        isError: d.status === 'failed',
      })
    }
  }
  return items
}
function isTerminalTaskStatus(st) {
  const s = String(st || '').toLowerCase()
  return s === 'completed' || s === 'failed' || s === 'cancelled' || s === 'stopped'
}
function loadTaskMessagesSnapshot(taskId, sinceSeq) {
  const tid = String(taskId || '').trim()
  if (!tid) return Promise.resolve(0)
  return G.API.get('/task-logs/' + encodeURIComponent(tid) + '/messages?since=' + (Number(sinceSeq) || 0))
    .then(function (rows) {
      if (taskLog.taskId !== tid) return 0
      const list = Array.isArray(rows) ? rows : []
      let added = 0
      for (const evt of list) {
        if (!evt || typeof evt !== 'object') continue
        if (typeof evt.seq === 'number' && evt.seq <= taskLog.seq) continue
        if (typeof evt.seq === 'number' && evt.seq > taskLog.seq) taskLog.seq = evt.seq
        const norm = normalizeLogItem(evt, false)
        if (norm) {
          taskLog.items.push(norm)
          added++
        }
      }
      if (added > 0) taskLog.hasMsg = true
      return added
    })
}
function openTaskLog(taskId, title) {
  closeTaskLog()
  taskLog.open = true
  taskLog.inline = false
  taskLog.taskId = taskId
  taskLog.title = title || taskId
  taskLog.seq = 0
  // 仅在运行中/排队中自动滚到底部，已结束的历史任务从头开始展示步骤日志
  const curSt = String(resolvedTaskStatus.value || (data.value && data.value.status) || '')
  const terminal = isTerminalTaskStatus(curSt)
  taskLog.following = !terminal && (curSt === 'running' || curSt === 'pending' || curSt === 'dispatched' || curSt === 'queued')
  taskLog.items = []
  taskLog.expandAll = true
  taskLog.level = 'all'
  taskLog.search = ''
  taskLog.hasMsg = false
  taskLog.streamError = ''
  taskLog.streamPermanentError = false
  loadTaskMeta(taskId)
  if (terminal) {
    // 终态任务直接走一次性 JSON 拉取，不占 SSE 并发连接槽位，也不会因流关闭清空日志
    tlStatus('加载历史日志…', 'var(--t3)')
    loadTaskMessagesSnapshot(taskId, 0)
      .then(function () {
        if (taskLog.taskId !== taskId) return
        if (!taskLog.items.length && data.value) {
          const fb = hydrateFallbackLogDiagnostics(data.value)
          if (fb.length) taskLog.items.push(...fb)
        }
        tlStatus(t('status_stream_end'), 'var(--t3)')
        killBtnVisible.value = false
      })
      .catch(function (err) {
        if (taskLog.taskId !== taskId) return
        taskLog.streamError = (err && err.message) || '加载历史日志失败'
        tlStatus('加载失败', 'var(--r, #e74c3c)')
        if (!taskLog.items.length && data.value) {
          const fb = hydrateFallbackLogDiagnostics(data.value)
          if (fb.length) taskLog.items.push(...fb)
        }
      })
    return
  }
  tlStatus(t('status_connecting'))
  taskLogStream()
  tlCheckTaskStatus()
  tlStatusPoller.start()
}
function retryTaskLogStream() {
  if (!taskLog.taskId || taskLog.inline) return
  if (tlAborter) {
    tlAborter.abort()
    tlAborter = null
  }
  taskLog.streamError = ''
  taskLog.streamPermanentError = false
  tlStatus(t('status_connecting'))
  taskLogStream()
}
async function taskLogStream() {
  const token = (await G.API.ensureTokenValid()) || ''
  const ac = new AbortController()
  tlAborter = ac
  fetch('/api/task-logs/' + encodeURIComponent(taskLog.taskId) + '/stream?since=' + taskLog.seq, {
    headers: { Authorization: 'Bearer ' + token },
    signal: ac.signal,
  })
    .then(async function (resp) {
      if (!resp.ok) {
        let detail = ''
        try {
          const raw = await resp.text()
          if (raw) {
            try {
              const j = JSON.parse(raw)
              detail = j.detail || j.error || j.message || raw.slice(0, 180)
            } catch (_) {
              detail = raw.slice(0, 180)
            }
          }
        } catch (_) {}
        const httpErr = new Error('HTTP ' + resp.status + (detail ? ': ' + detail : ''))
        httpErr.status = resp.status
        httpErr.detail = detail
        throw httpErr
      }
      taskLog.streamError = ''
      taskLog.streamPermanentError = false
      tlStatus(t('status_connected'), 'var(--g, #2ecc71)')
      taskLog.hasMsg = false
      const reader = resp.body.getReader()
      const dec = new TextDecoder()
      let buf = ''
      function read() {
        return reader.read().then(function (_a2) {
          const done = _a2.done,
            value = _a2.value
          if (done) {
            tlStatus(t('status_stream_end'), 'var(--t3)')
            killBtnVisible.value = false
            // 流正常结束时按 since 增量补齐尾部消息（绝不清空已收到的日志），再兜底事件级诊断
            const finishTaskId = taskLog.taskId
            loadTaskMessagesSnapshot(finishTaskId, taskLog.seq)
              .catch(function () {})
              .finally(function () {
                if (taskLog.taskId !== finishTaskId) return
                if (!taskLog.items.length && data.value) {
                  const fb = hydrateFallbackLogDiagnostics(data.value)
                  if (fb.length) taskLog.items.push(...fb)
                }
              })
            return
          }
          buf += dec.decode(value, { stream: true })
          const parts = buf.split('\n\n')
          buf = parts.pop()
          for (const part of parts) {
            if (!part.startsWith('data: ')) continue
            let evt
            try {
              evt = JSON.parse(part.slice(6))
            } catch (e) {
              continue
            }
            if (typeof evt.seq === 'number' && evt.seq <= taskLog.seq) continue
            taskLog.seq =
              typeof evt.seq === 'number' && evt.seq > taskLog.seq ? evt.seq : taskLog.seq
            if (!taskLog.hasMsg) {
              taskLog.hasMsg = true
              tlStatus(t('status_connected'), 'var(--g, #2ecc71)')
            }
            const norm = normalizeLogItem(evt, false)
            if (norm) taskLog.items.push(norm)
            if (taskLog.following)
              nextTick(function () {
                const el = document.querySelector('.ev__tl-body')
                if (el) el.scrollTop = el.scrollHeight
              })
          }
          return read()
        })
      }
      return read()
    })
    .catch(function (err) {
      if (err && err.name === 'AbortError') return
      const status = err && Number(err.status)
      const errMsg = (err && err.message) || '网络连接异常'
      taskLog.streamError = errMsg
      if (status === 401) {
        taskLog.streamPermanentError = true
        tlStatus('登录已失效 (401)', 'var(--r, #e74c3c)')
        markSessionExpired()
        return
      }
      if (status === 403 || status === 404) {
        taskLog.streamPermanentError = true
        tlStatus(status === 403 ? '无权查看日志 (403)' : '日志任务不存在 (404)', 'var(--r, #e74c3c)')
        if (!taskLog.items.length && data.value) {
          const fb = hydrateFallbackLogDiagnostics(data.value)
          if (fb.length) taskLog.items.push(...fb)
        }
        return
      }
      tlStatus(t('status_disconnected') + ' (' + errMsg + ')', 'var(--r, #e74c3c)')
      if (sessionExpired.value) return
      setTimeout(function () {
        if (taskLog.open && !taskLog.inline && !taskLog.streamPermanentError) taskLogStream()
      }, 2500)
    })
}
function tlCheckTaskStatus() {
  if (!taskLog.taskId || taskLog.inline) return
  G.API.get('/runtime/tasks/' + encodeURIComponent(taskLog.taskId) + '/status')
    .then(function (d) {
      tlStatusPoller.noteSuccess()
      if (!d || !d.status) return
      killBtnVisible.value = d.status === 'running' || d.status === 'dispatched'
    })
    .catch(function (e) {
      // Issue #3812：旧实现同款静默降级，但 401 现在会停机（不再每 5s 白打点）
      tlStatusPoller.noteError(e)
    })
}
const tlStatusPoller = createSessionPoller({
  intervalMs: TL_POLL_INTERVAL_MS,
  degradeIntervalMs: TL_POLL_DEGRADE_MS,
  tick: tlCheckTaskStatus,
  onSessionExpired: markSessionExpired,
  onSessionRestored: resumeAfterSessionRestored,
})
function terminateCurrentTask() {
  if (!taskLog.taskId) return
  G.API.post('/runtime/tasks/' + encodeURIComponent(taskLog.taskId) + '/cancel')
    .then(function () {
      tlStatus(t('status_terminating'), 'var(--r, #e74c3c)')
      killBtnVisible.value = false
    })
    .catch(function (e) {
      G.app.showToast(t('terminate_failed', { msg: e.message || e }))
    })
}
function copySeq() {
  const seq = data.value && data.value.seq
  if (!seq) return
  const text = '#' + seq
  const ok = function () {
    G.app.showToast(t('seq_copied', { seq: seq }))
  }
  const fail = function () {
    G.app.showToast(t('seq_copy_failed'))
  }
  if (G.window.navigator.clipboard && G.window.navigator.clipboard.writeText) {
    G.window.navigator.clipboard.writeText(text).then(ok, fail)
  } else {
    const ta = document.createElement('textarea')
    ta.value = text
    document.body.appendChild(ta)
    ta.select()
    try {
      document.execCommand('copy')
      ok()
    } catch (e) {
      fail()
    }
    ta.remove()
  }
}
function copyTaskLog() {
  const el = document.querySelector('.ev__tl-body')
  if (!el) return
  const txt = el.innerText
  if (G.window.navigator.clipboard && G.window.navigator.clipboard.writeText) {
    G.window.navigator.clipboard.writeText(txt).then(
      function () {
        G.app.showToast(t('log_copied'))
      },
      function () {
        G.app.showToast(t('log_copy_failed'))
      }
    )
  } else {
    const ta = document.createElement('textarea')
    ta.value = txt
    document.body.appendChild(ta)
    ta.select()
    try {
      document.execCommand('copy')
      G.app.showToast(t('log_copied'))
    } catch (e) {
      G.app.showToast(t('log_copy_failed'))
    }
    ta.remove()
  }
}
function closeTaskLog() {
  taskLog.open = false
  if (tlAborter) {
    tlAborter.abort()
    tlAborter = null
  }
  tlStatusPoller.stop()
  killBtnVisible.value = false
}
G.window.openTaskLog = openTaskLog
G.window.closeTaskLog = closeTaskLog

// Esc 退出对话全屏
function onFsKeydown(e) {
  if (e.key !== 'Escape') return
  if (convFs.value) convFs.value = false
}

onBeforeUnmount(function () {
  stopPoll()
  closeTaskLog()
  detailPoller.dispose()
  tlStatusPoller.dispose()
  G.window.removeEventListener('grape:session-expired', markSessionExpired)
  G.window.removeEventListener('grape:session-restored', resumeAfterSessionRestored)
  document.removeEventListener('keydown', onFsKeydown)
  if (convStreamAbort) convStreamAbort.abort()
  stopConvPoll()
  stopConvProgress()
})

onMounted(function () {
  document.addEventListener('keydown', onFsKeydown)
  loadSceneNodes()
  // Issue #3812：api.js 401 清 token 后广播；本页收到即停机 + 亮横幅（幂等），
  // 重新登录（失效→恢复跳变）后仅回启仍处于打开态的详情/日志。
  G.window.addEventListener('grape:session-expired', markSessionExpired)
  G.window.addEventListener('grape:session-restored', resumeAfterSessionRestored)
  if (redirectIfTrace(data.value)) return
  if (data.value.seq) {
    lastFp = fingerprint(data.value)
    loadTaskMeta()
    loadConversation()
    startPoll(data.value)
    if (activeTab.value === 'logs') {
      openCurrentLog(false)
    } else if (activeTab.value === 'decision') {
      loadStepThoughts()
    } else if (activeTab.value === 'context') {
      loadEventPrompt()
    }
  }
})
</script>

<style scoped>
.ev {
  min-height: 100%;
  max-width: 100%;
  box-sizing: border-box;
}
/* Issue #3812：会话失效横幅（与看板 #3734 的 isk-session-banner 同款视觉，文档流内，
   不遮挡详情内容；按钮复用存量 bt bt-p bt-s） */
.ev-session-banner {
  position: relative;
  z-index: 6;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 10px;
  margin-bottom: 10px;
  padding: 6px 12px;
  background: color-mix(in srgb, var(--c-issue) 14%, transparent);
  color: var(--c-issue);
  font-size: 12px;
}
.ev__back {
  margin-bottom: 12px;
}
.ev--embedded .ev__grid {
  height: 580px;
  min-height: 480px;
}
.ev--embedded .ev__main {
  border-radius: 12px;
}
.ev__grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 14px;
  height: calc(100vh - 160px);
  min-height: 480px;
  max-width: 100%;
  overflow: hidden;
}
.ev__grid--with-conv {
  grid-template-columns: minmax(0, 1fr) 300px;
}
.ev__main {
  padding: 14px 18px;
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  max-width: 100%;
  box-sizing: border-box;
  overflow: hidden;
}
.ev__stepper {
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px 12px;
  margin-bottom: 10px;
  border-radius: 10px;
  border: 1px solid var(--b, rgba(0, 0, 0, 0.08));
  background: color-mix(in srgb, var(--bg, #f5f5f7) 70%, transparent);
  min-width: 0;
}
.ev__stepper-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  font-size: 12px;
}
.ev__stepper-scene {
  font-weight: 700;
  color: var(--t, #1d1d1f);
}
.ev__stepper-track {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
.ev__stepper-arrow {
  color: var(--t3, #86868b);
  font-size: 12px;
  user-select: none;
}
.ev__steppill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border-radius: 999px;
  border: 1px solid var(--b, rgba(0, 0, 0, 0.1));
  background: var(--c, #fff);
  color: var(--t, #1d1d1f);
  font-size: 12px;
  line-height: 1.3;
  cursor: default;
  transition: border-color 0.15s, background 0.15s, box-shadow 0.15s;
}
.ev__steppill.is-clickable:not(:disabled) {
  cursor: pointer;
}
.ev__steppill.is-clickable:not(:disabled):hover {
  border-color: var(--a, #0071e3);
  background: color-mix(in srgb, var(--a, #0071e3) 6%, var(--c, #fff));
}
.ev__steppill.is-current {
  border-color: var(--a, #0071e3);
  background: color-mix(in srgb, var(--a, #0071e3) 10%, var(--c, #fff));
  font-weight: 600;
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--a, #0071e3) 16%, transparent);
}
.ev__steppill.is-pending {
  opacity: 0.6;
}
.ev__steppill-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #94a3b8;
  flex-shrink: 0;
}
.ev__steppill.is-done .ev__steppill-dot {
  background: #22c55e;
}
.ev__steppill.is-run .ev__steppill-dot {
  background: #3b82f6;
  animation: evStagePulse 1.2s ease-in-out infinite;
}
.ev__steppill.is-fail .ev__steppill-dot {
  background: #ef4444;
}
.ev__steppill-idx {
  font-size: 10px;
  font-weight: 700;
  color: var(--t3, #86868b);
}
.ev__steppill-name {
  max-width: 180px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ev__steppill-dur {
  font-size: 10px;
  color: var(--t3, #86868b);
}
.ev__tabs {
  flex-shrink: 0;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  padding-bottom: 10px;
  margin-bottom: 10px;
  border-bottom: 1px solid var(--b, rgba(0, 0, 0, 0.08));
}
.ev__tab {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 6px 12px;
  border-radius: 8px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--t2, #6e6e73);
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  transition: background 0.15s, color 0.15s, border-color 0.15s;
}
.ev__tab:hover {
  background: color-mix(in srgb, var(--a, #0071e3) 7%, transparent);
  color: var(--t, #1d1d1f);
}
.ev__tab.is-active {
  background: color-mix(in srgb, var(--a, #0071e3) 12%, transparent);
  border-color: color-mix(in srgb, var(--a, #0071e3) 30%, transparent);
  color: var(--a, #0071e3);
  font-weight: 600;
}
.ev__tab-pill {
  font-size: 10px;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(107, 114, 128, 0.12);
  color: var(--t2, #6e6e73);
}
.ev__tab-pill.is-done {
  background: rgba(34, 197, 94, 0.14);
  color: #15803d;
}
.ev__tab-pill.is-run {
  background: rgba(59, 130, 246, 0.14);
  color: #1d4ed8;
}
.ev__tab-pill.is-fail {
  background: rgba(239, 68, 68, 0.14);
  color: #b91c1c;
}
.ev__tab-live {
  font-size: 10px;
  font-weight: 700;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(59, 130, 246, 0.16);
  color: #1d4ed8;
  animation: evStagePulse 1.4s ease-in-out infinite;
}
.ev__tab-cnt {
  font-size: 10px;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--chip-bg, rgba(120, 120, 128, 0.14));
  color: var(--t2, #6e6e73);
}
.ev__tab-convbtn {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 5px 11px;
  border-radius: 8px;
  border: 1px solid var(--b, rgba(0, 0, 0, 0.12));
  background: var(--c, #fff);
  color: var(--t2, #6e6e73);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  transition: all 0.15s;
}
.ev__tab-convbtn.is-active,
.ev__tab-convbtn:hover {
  border-color: var(--a, #0071e3);
  color: var(--a, #0071e3);
  background: color-mix(in srgb, var(--a, #0071e3) 8%, var(--c, #fff));
}
.ev__tabbody {
  flex: 1;
  min-height: 0;
  min-width: 0;
  overflow-y: auto;
  overflow-x: hidden;
  padding-right: 10px;
}
.ev__tabpanel {
  min-width: 0;
  max-width: 100%;
}
.ev__tabpanel--logs {
  height: 100%;
  display: flex;
  flex-direction: column;
}
.ev__promptbody--full {
  max-height: none;
}
.ev__collapse-card {
  border: 1px solid var(--b, rgba(0, 0, 0, 0.08));
  border-radius: 12px;
  background: var(--c, rgba(255, 255, 255, 0.72));
  margin-top: 12px;
  overflow: hidden;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}
.ev__collapse-card:hover {
  border-color: rgba(0, 113, 227, 0.28);
}
.ev__collapse-hdr {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 12px 16px;
  cursor: pointer;
  user-select: none;
  transition: background 0.15s ease;
}
.ev__collapse-hdr:hover {
  background: var(--hover-accent, rgba(0, 113, 227, 0.05));
}
.ev__collapse-hdr--static {
  cursor: default;
}
.ev__collapse-hdr--static:hover {
  background: transparent;
}
.ev__collapse-chev {
  width: 24px;
  height: 24px;
  border-radius: 7px;
  background: var(--bg2, rgba(120, 120, 128, 0.1));
  color: var(--t2, #4b5563);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  transition: transform 0.18s ease, background 0.15s ease, color 0.15s ease;
}
.ev__collapse-hdr:hover .ev__collapse-chev {
  background: rgba(0, 113, 227, 0.12);
  color: var(--a, #0071e3);
}
.ev__collapse-chev.is-open {
  transform: rotate(90deg);
  background: rgba(0, 113, 227, 0.12);
  color: var(--a, #0071e3);
}
.ev__collapse-title {
  font-size: 14px;
  font-weight: 600;
  color: var(--t1, #1d1d1f);
  line-height: 1.4;
}
.ev__collapse-meta {
  font-size: 12px;
  color: var(--t3, #6e6e73);
  background: var(--bg2, rgba(120, 120, 128, 0.08));
  padding: 2px 8px;
  border-radius: 999px;
  white-space: nowrap;
}
.ev__collapse-actions {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}
.ev__collapse-pill {
  display: inline-flex;
  align-items: center;
  padding: 4px 12px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 500;
  color: var(--a, #0071e3);
  background: rgba(0, 113, 227, 0.09);
  transition: background 0.15s ease;
}
.ev__collapse-hdr:hover .ev__collapse-pill {
  background: rgba(0, 113, 227, 0.16);
}
.ev__collapse-body {
  padding: 0 16px 14px 16px;
  border-top: 1px solid var(--b, rgba(0, 0, 0, 0.06));
}
.ev__collapse-body.ev__upctx {
  margin-top: 0;
  padding-top: 12px;
}
.ev__collapse-body.ev__promptbody {
  margin-top: 0;
  padding-top: 12px;
}
.ev__subtoggle-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 6px 12px;
  border-radius: 8px;
  border: 1px solid rgba(0, 113, 227, 0.28);
  background: rgba(0, 113, 227, 0.06);
  color: var(--a, #0071e3);
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  transition: background 0.15s ease, border-color 0.15s ease;
}
.ev__subtoggle-btn:hover {
  background: rgba(0, 113, 227, 0.13);
  border-color: var(--a, #0071e3);
}
.ev__subtoggle-ico {
  transition: transform 0.18s ease;
  flex-shrink: 0;
}
.ev__subtoggle-ico.is-open {
  transform: rotate(90deg);
}
.ev__navbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  flex-shrink: 0;
  min-width: 0;
  margin-bottom: 10px;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--b);
}
.ev__seq {
  font-size: 12px;
  font-weight: 600;
}
.ev__seqcopy {
  margin-left: 4px;
  padding: 0 4px;
  font-size: 11px;
  color: var(--a);
  background: transparent;
  border: 1px solid var(--b);
  border-radius: 4px;
  cursor: pointer;
}
/* Issue #5415：阶段徽标 + 迷你进度条 + 流水线入口 */
.ev__navactions {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.ev__stagebadge {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 9px;
  border: 1px solid;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  white-space: nowrap;
  background: color-mix(in srgb, currentColor 12%, transparent);
}
.ev__stagedot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex-shrink: 0;
}
.ev__ministage {
  display: inline-flex;
  align-items: center;
  gap: 3px;
}
.ev__minidot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex-shrink: 0;
  transition: transform 0.15s;
}
.ev__minidot--run {
  animation: evStagePulse 1.2s ease-in-out infinite;
}
.ev__minidot--failed {
  box-shadow: 0 0 0 2px rgba(220, 40, 40, 0.35);
}
@keyframes evStagePulse {
  0%,
  100% {
    transform: scale(1);
    opacity: 1;
  }
  50% {
    transform: scale(1.35);
    opacity: 0.65;
  }
}
.ev__nonpipeline {
  font-size: 11px;
  color: var(--t3);
  padding: 1px 8px;
  border-radius: 999px;
  background: var(--chip-bg, rgba(120, 120, 128, 0.12));
  white-space: nowrap;
}
.ev__section {
  flex-shrink: 0;
  min-width: 0;
  max-width: 100%;
  box-sizing: border-box;
  margin-bottom: 8px;
}
.ev__secheader {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  min-width: 0;
  gap: 6px;
  cursor: pointer;
  padding: 6px 0;
  user-select: none;
}
/* 箭头导航的作用域提示：说明左右箭头只在「同需求」内跳（2026-11-20） */
.ev__navscope {
  font-size: 11px;
  color: var(--t3);
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--chip-bg, rgba(120, 120, 128, 0.12));
  white-space: nowrap;
}
.ev__sectitle {
  font-size: 12px;
  font-weight: 600;
}
.ev__secmeta {
  font-size: 11px;
  margin-left: auto;
}
/* 次要按钮（全屏/日志工具）：透明底 + 淡蓝描边 + 蓝字，hover 实心蓝 */
.ev__fsbtn {
  border: 1px solid color-mix(in srgb, var(--a) 42%, transparent);
  background: transparent;
  color: var(--a);
  border-radius: 999px;
  padding: 3px 12px;
  font-size: 12px;
  cursor: pointer;
  transition:
    background 0.18s,
    color 0.18s,
    border-color 0.18s;
}
.ev__fsbtn:hover {
  background: var(--a);
  border-color: var(--a);
  color: var(--on-accent);
}
.ev__ctxgrid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--b);
}
.ev__ctxgrid > div {
  min-width: 0;
}
.ev__h3 {
  font-size: 12px;
  font-weight: 600;
  margin-bottom: 6px;
}
.ev__ctxlines {
  line-height: 1.6;
  overflow-wrap: anywhere;
  word-break: break-word;
}
.ev__infolines {
  font-size: 11px;
  color: var(--t2);
  line-height: 1.8;
  overflow-wrap: anywhere;
  word-break: break-word;
}
/* 门禁徽标：老页在信息区恒隐藏（模板 display:none 且无人打开），状态由右侧对话面板表达 */
.ev__infolines #convGate {
  display: none;
}
.ev__lbl {
  color: var(--t3);
}
.ev__link {
  color: var(--a);
  text-decoration: underline;
}
.ev__promptbody {
  max-height: 400px;
  overflow-y: auto;
  background: #000;
  color: var(--on-accent);
  border-radius: 8px;
  padding: 14px 18px 28px;
  font-size: 14px;
  font-family: 'JetBrains Mono', 'Fira Code', 'Cascadia Code', Consolas, Menlo, monospace;
  line-height: 1.75;
  letter-spacing: 0.2px;
  white-space: pre-wrap;
  word-break: break-all;
}
.ev__promptcontent {
  color: #e0e6f0;
}
.ev__processing {
  min-width: 0;
  max-width: 100%;
  box-sizing: border-box;
  overflow-x: auto;
  background: var(--bg);
  color: var(--t);
  border-radius: 8px;
  padding: 14px;
  font-size: 13px;
  line-height: 1.65;
  overflow-wrap: anywhere;
  word-break: break-word;
}
.ev__processing :deep(pre),
.ev__bubble :deep(pre) {
  max-width: 100%;
  overflow-x: auto;
  box-sizing: border-box;
}
.ev__processing :deep(code),
.ev__bubble :deep(code) {
  overflow-wrap: anywhere;
  word-break: break-word;
}
.ev__processing :deep(pre code),
.ev__bubble :deep(pre code) {
  word-break: normal;
  overflow-wrap: normal;
}
.ev__processing :deep(table),
.ev__bubble :deep(table) {
  display: block;
  max-width: 100%;
  overflow-x: auto;
  border-collapse: collapse;
}
.ev__processing :deep(img),
.ev__bubble :deep(img) {
  max-width: 100%;
  height: auto;
}
.ev__processing :deep(a),
.ev__bubble :deep(a) {
  overflow-wrap: anywhere;
  word-break: break-all;
}
.ev__outcome {
  padding: 10px;
  font-size: 11px;
  flex-shrink: 0;
}
.ev__outcometitle {
  font-size: 11px;
  font-weight: 600;
  margin-bottom: 4px;
  color: var(--a);
}
.ev__outcomeblock {
  margin-top: 2px;
}
.ev__kcards {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 4px;
}
.ev__flowrow {
  padding: 3px 0;
  border-bottom: 1px dashed var(--b);
}
/* 对话面板 */
.ev__convpanel {
  padding: 14px;
  display: flex;
  flex-direction: column;
  gap: 8px;
  height: 100%;
  min-width: 0;
  max-width: 100%;
  box-sizing: border-box;
  overflow: hidden;
}
/* 对话全屏：CSS 类切换（DOM 不搬运），沿用事件页 v1 的 fixed 铺满语义 */
.ev__convpanel--fs {
  position: fixed;
  inset: 0;
  z-index: 1001;
  height: auto;
  border-radius: 0;
  border: none;
  padding: 18px;
  box-sizing: border-box;
  background: var(--bg, #11151c);
}
.ev__convhdr {
  flex-shrink: 0;
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
}
.ev__convtitle {
  font-size: 12px;
  font-weight: 600;
  margin: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  flex: 1;
}
.ev__convbtns {
  display: flex;
  gap: 6px;
  align-items: center;
  flex-shrink: 0;
}
/* 删除/危险（清空对话）：透明底 + 红描边 + 红字，hover 实心红 */
.ev__clearbtn {
  border: 1px solid color-mix(in srgb, var(--r) 55%, transparent);
  background: transparent;
  color: var(--r);
  border-radius: 999px;
  padding: 3px 12px;
  font-size: 12px;
  cursor: pointer;
  white-space: nowrap;
  transition:
    background 0.18s,
    color 0.18s,
    border-color 0.18s;
}
.ev__clearbtn:hover {
  background: var(--r);
  border-color: var(--r);
  color: var(--on-accent);
}
.ev__convmsgs {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 8px;
  font-size: 12px;
}
.ev__bubblerow {
  display: flex;
  justify-content: flex-start;
}
.ev__bubblerow--mine {
  justify-content: flex-end;
}
.ev__sysbubble {
  max-width: 92%;
  min-width: 0;
  padding: 5px 10px;
  border-radius: 8px;
  font-size: 11px;
  color: var(--t2);
  background: var(--chip-bg);
  text-align: center;
  line-height: 1.4;
  overflow-wrap: anywhere;
  word-break: break-word;
}
.ev__bubble {
  max-width: 85%;
  min-width: 0;
  padding: 8px 10px;
  border-radius: 8px;
  font-size: 12px;
  line-height: 1.5;
  background: var(--bg);
  color: var(--t);
  border: 1px solid var(--b);
  overflow-wrap: anywhere;
  word-break: break-word;
}
.ev__bubble--mine {
  background: var(--a);
  color: var(--on-accent);
  border: none;
}
.ev__bubble--progress {
  display: flex;
  align-items: center;
  gap: 8px;
  color: var(--t2);
}
.ev__progress-text {
  font-size: 12px;
}
.ev__convhint {
  color: var(--t3);
  font-size: 11px;
}
.ev__convinput {
  display: flex;
  gap: 6px;
  flex-shrink: 0;
}
.ev__convinput textarea {
  flex: 1;
  padding: 6px 10px;
  border: 1px solid var(--b);
  border-radius: 6px;
  font-size: 12px;
  background: var(--bg);
  resize: vertical;
  max-height: 120px;
  overflow-y: auto;
}
/* 玻璃弹窗（重派发/A2A/本机重试） */
.ev__glass-mask {
  position: fixed;
  inset: 0;
  z-index: 1001;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(0, 0, 0, 0.45);
  backdrop-filter: blur(6px);
}
.ev__glass {
  width: min(340px, calc(100vw - 32px));
  box-sizing: border-box;
  background: var(--glass-strong);
  backdrop-filter: blur(28px);
  border-radius: 18px;
  border: 1px solid var(--hairline);
  box-shadow:
    0 24px 64px rgba(0, 0, 0, 0.5),
    0 2px 8px rgba(0, 0, 0, 0.24);
  overflow: hidden;
  padding: 18px 20px 14px;
}
.ev__glass-ic {
  width: 34px;
  height: 34px;
  border-radius: 10px;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 17px;
  flex-shrink: 0;
  margin-bottom: 10px;
}
.ev__glass-ic--orange {
  background: var(--y);
  box-shadow: 0 4px 12px color-mix(in srgb, var(--y) 30%, transparent);
}
.ev__glass-ic--blue {
  background: var(--a);
  box-shadow: 0 4px 12px color-mix(in srgb, var(--a) 30%, transparent);
}
.ev__glass-ic--green {
  background: var(--g-fill);
  box-shadow: 0 4px 12px color-mix(in srgb, var(--g) 30%, transparent);
}
.ev__glass-title {
  font-size: 14px;
  font-weight: 700;
  color: var(--t, #1d1d1f);
  letter-spacing: -0.2px;
}
.ev__glass-sub {
  font-size: 11px;
  color: var(--t3, #86868b);
}
.ev__glass-desc {
  font-size: 12px;
  color: var(--t2, #6e6e73);
  line-height: 1.6;
  margin-bottom: 14px;
}
.ev__glass-btns {
  display: flex;
  gap: 8px;
  justify-content: flex-end;
}
.ev__glass-label {
  font-size: 11px;
  font-weight: 600;
  color: var(--t2, #6e6e73);
  margin-bottom: 6px;
}
.ev__glass-input {
  width: 100%;
  box-sizing: border-box;
  resize: vertical;
  min-height: 64px;
  margin-bottom: 14px;
  padding: 8px 10px;
  border-radius: 10px;
  border: 1px solid var(--hairline);
  background: var(--bg);
  color: var(--t, #1d1d1f);
  font-size: 12px;
  line-height: 1.5;
  font-family: inherit;
}
.ev__a2a-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-bottom: 14px;
}
.ev__a2a-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 10px;
  border-radius: 12px;
  cursor: pointer;
  border: 1px solid var(--b);
  background: color-mix(in srgb, var(--c) 60%, transparent);
  transition: all 0.15s;
}
.ev__a2a-item--sel {
  border-color: color-mix(in srgb, var(--a) 45%, transparent);
  background: color-mix(in srgb, var(--a) 8%, transparent);
}
.ev__a2a-item--off {
  opacity: 0.4;
  cursor: not-allowed;
  background: var(--chip-bg);
}
.ev__a2a-ic {
  font-size: 15px;
}
.ev__a2a-name {
  font-size: 12px;
  font-weight: 600;
  color: var(--t, #1d1d1f);
}
.ev__a2a-hint {
  font-size: 10px;
  color: var(--t3, #86868b);
  margin-left: auto;
}
.ev__a2a-warn {
  font-size: 10px;
  color: var(--y);
  margin-left: auto;
}
.ev__a2a-cur {
  font-size: 11px;
  color: var(--a, #0071e3);
  margin-left: auto;
}
.ev__centerpop {
  left: 50% !important;
  top: 50% !important;
  transform: translate(-50%, -50%);
}
.ev__flowmeta,
.ev__flowcaps,
.ev__flowroute {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
.ev__flowpill {
  font-size: 11px;
  padding: 1px 7px;
  border-radius: 999px;
  background: rgba(59, 130, 246, 0.12);
  color: #2563eb;
  font-weight: 600;
}
.ev__flowpill.is-decide {
  background: rgba(124, 58, 237, 0.12);
  color: #6d28d9;
}
.ev__flowcap {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 6px;
  border: 1px solid var(--bd, rgba(0, 0, 0, 0.12));
  background: var(--bg2, #f8fafc);
}
.ev__stagebadge--flow {
  color: var(--a, #0071e3);
  border-color: color-mix(in srgb, var(--a, #0071e3) 35%, transparent);
  background: color-mix(in srgb, var(--a, #0071e3) 8%, transparent);
}
.ev__flowprogress {
  font-size: 11px;
  color: var(--t2, #6e6e73);
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--bg2, rgba(0, 0, 0, 0.04));
}
.ev__fp-badge {
  font-size: 11px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(107, 114, 128, 0.12);
  color: var(--t2, #6e6e73);
}
.ev__fp-badge.is-completed {
  background: rgba(34, 197, 94, 0.14);
  color: #15803d;
}
.ev__fp-badge.is-stopped {
  background: rgba(245, 158, 11, 0.14);
  color: #b45309;
}
.ev__fp-badge.is-running {
  background: rgba(59, 130, 246, 0.14);
  color: #1d4ed8;
}
.ev__fp-badge.is-failed {
  background: rgba(239, 68, 68, 0.14);
  color: #b91c1c;
}
.ev__ac-status {
  margin-left: auto;
  font-size: 11px;
  font-weight: 600;
  padding: 1px 7px;
  border-radius: 999px;
  background: rgba(107, 114, 128, 0.12);
  color: var(--t2, #6e6e73);
}
.ev__ac-status.is-done {
  background: rgba(34, 197, 94, 0.14);
  color: #15803d;
}
.ev__ac-status.is-run {
  background: rgba(59, 130, 246, 0.14);
  color: #1d4ed8;
}
.ev__ac-status.is-fail {
  background: rgba(239, 68, 68, 0.14);
  color: #b91c1c;
}
.ev__resultcard {
  margin: 12px 0;
  padding: 14px 16px;
  border-radius: 12px;
  border: 1px solid color-mix(in srgb, var(--a, #0071e3) 22%, var(--b, rgba(0, 0, 0, 0.08)));
  background: var(--c, #ffffff);
  flex-shrink: 0;
  min-width: 0;
  max-width: 100%;
  box-sizing: border-box;
}
.ev__rc-hdr {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 10px;
  flex-wrap: wrap;
}
.ev__rc-title {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  min-width: 0;
  gap: 8px;
  font-size: 14px;
  font-weight: 700;
  color: var(--t, #1d1d1f);
}
.ev__rc-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
.ev__rc-route {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 10px;
  padding: 6px 10px;
  border-radius: 8px;
  background: rgba(124, 58, 237, 0.06);
}
@media (max-width: 1080px) {
  .ev__grid,
  .ev__grid--with-conv {
    grid-template-columns: minmax(0, 1fr);
    height: auto;
    overflow: visible;
  }
  .ev__main {
    overflow: visible;
  }
  .ev__convpanel {
    height: 520px;
  }
}
@media (max-width: 720px) {
  .ev__main {
    padding: 12px 14px;
  }
  .ev__ctxgrid {
    grid-template-columns: minmax(0, 1fr);
  }
}

/* ── 诊断遥测条、告警横幅、修改文件、原始 JSON 与日志分级过滤 ── */
.ev__telem-strip {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  margin-top: 8px;
}
.ev__telem-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 500;
  background: var(--bg2, rgba(120, 120, 128, 0.1));
  color: var(--t2, #6e6e73);
  border: 1px solid var(--bd, rgba(120, 120, 128, 0.16));
}
.ev__telem-chip.is-ok {
  background: rgba(16, 185, 129, 0.12);
  color: #059669;
  border-color: rgba(16, 185, 129, 0.28);
}
.ev__telem-chip.is-err {
  background: rgba(239, 68, 68, 0.12);
  color: #dc2626;
  border-color: rgba(239, 68, 68, 0.28);
}
.ev__telem-chip.is-warn {
  background: rgba(245, 158, 11, 0.14);
  color: #b45309;
  border-color: rgba(245, 158, 11, 0.3);
}
.ev__telem-chip.is-info {
  background: rgba(59, 130, 246, 0.12);
  color: #1d4ed8;
  border-color: rgba(59, 130, 246, 0.26);
}
.ev__telem-btn {
  cursor: pointer;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
}
.ev__telem-btn:hover {
  border-color: var(--a, #0071e3);
  color: var(--a, #0071e3);
}
.ev__diag-banner {
  margin-top: 8px;
  padding: 8px 12px;
  border-radius: 10px;
  font-size: 12px;
  line-height: 1.55;
}
.ev__diag-banner.is-warn {
  background: rgba(245, 158, 11, 0.1);
  border: 1px solid rgba(245, 158, 11, 0.28);
  color: #b45309;
}
.ev__diag-banner.is-info {
  background: rgba(59, 130, 246, 0.08);
  border: 1px solid rgba(59, 130, 246, 0.24);
  color: #1d4ed8;
}
.ev__diag-sub {
  margin-top: 3px;
  font-size: 11px;
  opacity: 0.9;
}
.ev__wrotefiles {
  margin-top: 12px;
  border: 1px solid var(--bd, rgba(120, 120, 128, 0.18));
  border-radius: 10px;
  padding: 8px 12px;
  background: var(--bg2, rgba(120, 120, 128, 0.05));
}
.ev__wrotefiles-sum {
  cursor: pointer;
  font-size: 12px;
  font-weight: 600;
  color: var(--t1, #1d1d1f);
}
.ev__wrotefiles-list {
  margin-top: 8px;
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.ev__wf-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  font-size: 12px;
}
.ev__wf-path {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
  word-break: break-all;
}
.ev__wf-tag {
  padding: 1px 6px;
  border-radius: 4px;
  font-size: 10px;
  background: rgba(59, 130, 246, 0.12);
  color: #1d4ed8;
}
.ev__wf-meta {
  font-size: 11px;
  color: var(--t3, #86868b);
}
.ev__codecopy {
  cursor: pointer;
  padding: 1px 5px;
  border-radius: 4px;
  background: rgba(120, 120, 128, 0.12);
  font-size: 11px;
}
.ev__codecopy:hover {
  color: var(--a, #0071e3);
}
.ev__upctx {
  display: flex;
  flex-direction: column;
  gap: 10px;
  margin-top: 8px;
}
.ev__upctx-lbl {
  font-size: 11px;
  font-weight: 600;
  color: var(--t3, #86868b);
  margin-bottom: 4px;
}
.ev__upctx-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.ev__upctx-chip {
  padding: 3px 8px;
  border-radius: 6px;
  font-size: 11px;
  background: var(--bg2, rgba(120, 120, 128, 0.08));
  word-break: break-all;
}
.ev__upctx-item {
  font-size: 12px;
  line-height: 1.5;
  padding: 4px 0;
}
.ev__upctx-empty {
  font-size: 12px;
  line-height: 1.5;
  color: var(--t3, #86868b);
  padding: 8px 10px;
  border-radius: 8px;
  background: var(--bg2, rgba(120, 120, 128, 0.06));
}
.ev__upctx-card {
  padding: 8px 10px;
  border-radius: 8px;
  background: var(--bg2, rgba(120, 120, 128, 0.06));
  border: 1px solid var(--bd, rgba(120, 120, 128, 0.14));
  margin-top: 6px;
}
.ev__upctx-card-hdr {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-size: 12px;
  margin-bottom: 4px;
}
.ev__upctx-meta {
  font-size: 11px;
  color: var(--t3, #86868b);
  background: var(--bg3, rgba(120, 120, 128, 0.1));
  padding: 1px 6px;
  border-radius: 4px;
}
.ev__upctx-card-txt {
  font-size: 12px;
  line-height: 1.55;
  color: var(--t2, #4b5563);
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 240px;
  overflow: auto;
}
.ev__upctx-preview {
  margin-top: 2px;
}
.ev__upctx-preview-sum {
  cursor: pointer;
  font-size: 12px;
  font-weight: 600;
  color: var(--a, #0071e3);
  margin-bottom: 6px;
}
.ev__rawjson-sum {
  display: flex;
  align-items: center;
  justify-content: space-between;
  cursor: pointer;
  font-size: 13px;
  font-weight: 600;
}
.ev__rawjson-block {
  margin-top: 10px;
}
.ev__rawjson-pre {
  margin: 0;
  padding: 10px 12px;
  border-radius: 8px;
  background: #0f172a;
  color: #e2e8f0;
  font-size: 11px;
  line-height: 1.5;
  max-height: 320px;
  overflow: auto;
  white-space: pre-wrap;
  word-break: break-word;
}
.ev__dec-banner {
  border-radius: 10px;
  padding: 12px 14px;
  border: 1px solid var(--b);
  background: var(--s2);
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.ev__dec-banner.is-pass {
  border-color: rgba(34, 197, 94, 0.35);
  background: rgba(34, 197, 94, 0.06);
}
.ev__dec-banner.is-fail {
  border-color: rgba(239, 68, 68, 0.35);
  background: rgba(239, 68, 68, 0.06);
}
.ev__dec-banner.is-wait {
  border-color: rgba(245, 158, 11, 0.35);
  background: rgba(245, 158, 11, 0.06);
}
.ev__dec-banner-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.ev__dec-verdict {
  font-size: 13px;
  font-weight: 700;
  color: var(--t1);
}
.ev__dec-mode {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(139, 92, 246, 0.12);
  color: #7c3aed;
  font-weight: 600;
}
.ev__dec-row {
  font-size: 12px;
  color: var(--t2);
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 6px;
}
.ev__dec-k {
  color: var(--t3);
  font-weight: 600;
}
.ev__upctx-chip.is-hit {
  background: rgba(34, 197, 94, 0.14);
  border-color: rgba(34, 197, 94, 0.45);
  color: #15803d;
  font-weight: 600;
}
.ev__ctx-clean {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.ev__io-card {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}
@media (max-width: 820px) {
  .ev__io-card {
    grid-template-columns: 1fr;
  }
}
.ev__io-col {
  border: 1px solid var(--b);
  border-radius: 10px;
  background: var(--s2);
  padding: 12px 14px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.ev__io-col--out {
  border-color: rgba(34, 197, 94, 0.28);
}
.ev__io-hdr {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.ev__io-title {
  font-size: 12px;
  font-weight: 700;
  color: var(--t1);
}
.ev__io-meta {
  font-size: 11px;
  color: var(--t3);
}
.ev__io-empty {
  font-size: 12px;
  color: var(--t3);
  padding: 8px 0;
}
.ev__io-group {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.ev__io-sub {
  font-size: 11px;
  font-weight: 600;
  color: var(--t3);
}
.ev__io-out-txt {
  white-space: pre-wrap;
  max-height: 280px;
  overflow-y: auto;
}
.ev__io-anc {
  font-size: 12px;
  color: var(--t2);
}
.ev__io-anc > summary {
  cursor: pointer;
  color: var(--t3);
  font-size: 11px;
  user-select: none;
}
</style>
