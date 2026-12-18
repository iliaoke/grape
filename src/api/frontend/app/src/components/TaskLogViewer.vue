<template>
  <div class="ev__inlinelog tlv" :class="{ 'tlv--fs': fullscreen }">
    <div class="ev__tl-hdr ev__inlinelog-hdr">
      <div class="ev__tl-heading">
        <span class="ev__tl-title">
          <AGIcon name="file" />
          {{ taskLog.inline ? titleInline : titleRealtime }}
          <span class="ev__tl-sub">· {{ displayTitle }}</span>
      </span>
      <span v-if="!taskLog.inline && taskLog.statusText" class="ev__tl-status" :style="{ color: taskLog.statusColor }"><AGIcon name="dot" /> {{ taskLog.statusText }}</span>
      <span v-else-if="taskLog.inline" class="ev__tl-count">{{ taskLog.inlineCount }}{{ countSuffix }}</span>
      </div>
      <div class="ev__tl-actions">
        <button type="button" class="ev__tl-btn" title="复制日志" @click="$emit('copy')">
          <AGIcon name="clipboard" /> 复制
        </button>
        <button type="button" class="ev__tl-btn" title="下载原始日志 (.log)" @click="$emit('export')">
          <AGIcon name="download" /> 导出
        </button>
        <button type="button" class="ev__tl-btn" title="复制完整诊断包" @click="$emit('copy-diagnostics')">
          <AGIcon name="shield" /> 诊断包
        </button>
        <button
          v-if="!taskLog.inline && killBtnVisible"
          type="button"
          class="ev__tl-btn ev__tl-kill"
          title="终止当前任务"
          @click="$emit('terminate')"
        >
          终止
        </button>
        <button
          type="button"
          class="ev__tl-btn"
          :aria-pressed="fullscreen"
          :title="fullscreen ? '退出全屏' : '全屏查看日志'"
          @click="fullscreen = !fullscreen"
        >
          <AGIcon :name="fullscreen ? 'minimize' : 'maximize'" /> {{ fullscreen ? '退出全屏' : '全屏' }}
        </button>
      </div>
    </div>

    <div v-if="!taskLog.inline && taskLog.infoHtml" class="ev__tl-info" v-html="taskLog.infoHtml"></div>

    <div v-if="taskLog.streamError" class="ev__tl-diagbar is-err">
      <span><AGIcon name="x" /> 日志流异常：{{ taskLog.streamError }}</span>
      <button
        v-if="!taskLog.streamPermanentError"
        type="button"
        class="ev__tl-diagbtn"
        @click="$emit('retry-stream')"
      >
        <AGIcon name="refresh" /> 重试连接
      </button>
    </div>
    <div
      v-else-if="stats.errors > 0 || stats.warnings > 0"
      class="ev__tl-diagbar"
      :class="stats.errors > 0 ? 'is-err' : 'is-warn'"
    >
      <span>
        <template v-if="stats.errors > 0"><AGIcon name="x" /> 检测到 {{ stats.errors }} 条错误</template>
        <template v-if="stats.warnings > 0">{{ stats.errors > 0 ? ' · ' : '' }}<AGIcon name="warning" /> {{ stats.warnings }} 条警告/重试</template>
      </span>
      <button
        type="button"
        class="ev__tl-diagbtn"
        @click="$emit('update:level', taskLog.level === 'error' ? 'all' : 'error')"
      >
        {{ taskLog.level === 'error' ? '显示全部日志' : ' 只看错误/警告' }}
      </button>
    </div>

    <div class="ev__tl-toolbar">
      <div class="ev__tl-filters">
        <button
          type="button"
          class="ev__tl-fchip"
          :class="{ 'is-active': taskLog.level === 'all' }"
          :aria-pressed="taskLog.level === 'all'"
          :title="hasGroupedSteps ? (taskLog.level === 'all' ? (taskLog.expandAll ? '点击折叠所有步骤' : '点击展开所有步骤') : '显示全部日志') : '显示全部日志'"
          @click="$emit('click-all')"
        >
          <AGIcon v-if="hasGroupedSteps" :name="taskLog.expandAll ? 'chevron-down' : 'chevron'" />全部 ({{ taskLog.items.length }})
        </button>
        <button
          v-if="stats.reasoning > 0 || taskLog.level === 'reasoning'"
          type="button"
          class="ev__tl-fchip"
          :class="{ 'is-active': taskLog.level === 'reasoning' }"
          :aria-pressed="taskLog.level === 'reasoning'"
          @click="$emit('update:level', 'reasoning')"
        >
          <AGIcon name="chip" /> 思考 ({{ stats.reasoning }})
        </button>
        <button
          type="button"
          class="ev__tl-fchip"
          :class="{ 'is-active': taskLog.level === 'tool' }"
          :aria-pressed="taskLog.level === 'tool'"
          @click="$emit('update:level', 'tool')"
        >
          <AGIcon name="tool" /> 工具 ({{ stats.tools }})
        </button>
        <button
          type="button"
          class="ev__tl-fchip"
          :class="{ 'is-active': taskLog.level === 'text' }"
          :aria-pressed="taskLog.level === 'text'"
          @click="$emit('update:level', 'text')"
        >
          <AGIcon name="message" /> 输出 ({{ stats.texts }})
        </button>
        <button
          v-if="stats.errors + stats.warnings > 0 || taskLog.level === 'error'"
          type="button"
          class="ev__tl-fchip is-err"
          :class="{ 'is-active': taskLog.level === 'error' }"
          :aria-pressed="taskLog.level === 'error'"
          @click="$emit('update:level', 'error')"
        >
          <AGIcon name="x" /> 错误/警告 ({{ stats.errors + stats.warnings }})
        </button>
      </div>
      <label class="ev__tl-search-wrap"><AGIcon name="search" />
      <input
        :value="taskLog.search"
        type="search"
        class="ev__tl-search"
        aria-label="过滤日志"
        placeholder="过滤关键词（如 error / 命令 / 文件名）..."
        @input="$emit('update:search', $event.target.value.trim())"
      />
      </label>
    </div>

    <div ref="bodyEl" class="ev__tl-body ev__inlinelog-body">
      <div v-html="renderedHtml"></div>
    </div>
  </div>
</template>

<script setup>
import AGIcon from './ui/AGIcon.vue'
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'

const props = defineProps({
  taskLog: { type: Object, required: true },
  stats: { type: Object, required: true },
  renderedHtml: { type: String, default: '' },
  hasGroupedSteps: { type: Boolean, default: false },
  killBtnVisible: { type: Boolean, default: false },
  fallbackTitle: { type: String, default: '' },
  titleRealtime: { type: String, default: '执行日志' },
  titleInline: { type: String, default: '历史日志' },
  countSuffix: { type: String, default: ' 条' },
})

defineEmits([
  'copy',
  'export',
  'copy-diagnostics',
  'terminate',
  'retry-stream',
  'click-all',
  'update:level',
  'update:search',
])

const fullscreen = ref(false)
const bodyEl = ref(null)

const displayTitle = computed(() => props.taskLog.title || props.fallbackTitle)

function onKeyDown(e) {
  if (e.key === 'Escape' && fullscreen.value) {
    fullscreen.value = false
  }
}

onMounted(() => window.addEventListener('keydown', onKeyDown))
onBeforeUnmount(() => window.removeEventListener('keydown', onKeyDown))

defineExpose({ bodyEl, fullscreen })
</script>

<style scoped>
.ev__inlinelog {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-width: 0;
  min-height: 360px;
  border: 1px solid var(--c-border);
  border-radius: var(--r-card);
  background: var(--c-bg-elevated);
  color: var(--c-text);
  overflow: hidden;
}
.ev__tl-hdr {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  flex-shrink: 0;
  gap: 8px 16px;
  padding: 12px 14px;
  border-bottom: 1px solid var(--c-border);
}
.ev__tl-heading, .ev__tl-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  min-width: 0;
}
.ev__tl-heading { flex: 1 1 300px; }
.ev__tl-title {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
  font-size: 14px;
  font-weight: 650;
  min-width: 0;
  overflow-wrap: anywhere;
}
.ev__tl-sub { color: var(--c-text-2); font-size: 12px; font-weight: 400; min-width:0; }
.ev__tl-status, .ev__tl-count {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  color: var(--c-text-3);
  font-size: 12px;
}
.ev__tl-status .ui-icon { width: 8px; height: 8px; }
.ev__tl-btn, .ev__tl-diagbtn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  min-height: 30px;
  padding: 4px 9px;
  border: 1px solid var(--c-border);
  border-radius: var(--r-control);
  background: var(--c-bg-elevated);
  color: var(--c-text-2);
  font-size: 12px;
  cursor: pointer;
  white-space: nowrap;
}
.ev__tl-btn:hover, .ev__tl-diagbtn:hover { border-color:var(--c-accent); color:var(--c-accent); background:var(--hover-row); }
.ev__tl-kill { color: var(--c-danger); }
.ev__tl-kill:hover { color: var(--c-danger); border-color: var(--c-danger); background: var(--c-danger-soft); }
.ev__tl-info {
  display:flex;
  align-items:center;
  flex-wrap:wrap;
  flex-shrink:0;
  gap: 6px 16px;
  padding:8px 14px;
  border-bottom:1px solid var(--c-border);
  color:var(--c-text-2);
  font-size:12px;
  overflow-wrap:anywhere;
}
:deep(.ev__tl-info > span) { display:inline-flex; align-items:center; flex-wrap:wrap; gap:4px; min-width:0; }
.ev__tl-diagbar { display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px; padding:8px 14px; font-size:12px; border-bottom:1px solid var(--c-border); }
.ev__tl-diagbar.is-err { background:var(--c-danger-soft); color:var(--c-danger); }
.ev__tl-diagbar.is-warn { background:var(--c-warning-soft); color:var(--c-warning); }
.ev__tl-toolbar {
  display:flex;
  align-items:center;
  justify-content:space-between;
  flex-wrap:wrap;
  flex-shrink:0;
  gap:8px 12px;
  padding:8px 14px;
  border-bottom:1px solid var(--c-border);
}
.ev__tl-filters { display:flex; align-items:center; flex-wrap:wrap; gap:4px; }
.ev__tl-fchip {
  display:inline-flex;
  align-items:center;
  gap:5px;
  min-height:28px;
  padding:4px 8px;
  border:1px solid transparent;
  background:transparent;
  border-radius:var(--r-control);
  color:var(--c-text-2);
  font-size:12px;
  cursor:pointer;
}
.ev__tl-fchip:hover { background:var(--hover-row); color:var(--c-text); }
.ev__tl-fchip.is-active { background:var(--c-accent-soft); color:var(--c-accent); border-color:var(--c-accent); font-weight:600; }
.ev__tl-fchip.is-err.is-active { color:var(--c-danger); border-color:var(--c-danger); background:var(--c-danger-soft); }
.ev__tl-search-wrap { display:flex; align-items:center; gap:7px; flex:0 1 320px; min-width:0; min-height:30px; padding:0 8px; border:1px solid var(--c-border); border-radius:var(--r-control); color:var(--c-text-3); background:var(--c-bg-elevated); }
.ev__tl-search-wrap:focus-within { border-color:var(--c-accent); }
.ev__tl-search { width:100%; min-width:0; background:transparent; border:0; outline:0; padding:5px 0; color:var(--c-text); font-size:12px; }
.ev__tl-search::placeholder { color:var(--c-text-3); }
.ev__tl-btn:focus-visible, .ev__tl-fchip:focus-visible, .ev__tl-diagbtn:focus-visible { outline:2px solid var(--c-accent); outline-offset:2px; }
.ev__tl-body {
  flex:1;
  min-height:0;
  min-width:0;
  overflow:auto;
  padding:10px 12px;
  background:var(--c-bg);
  color:var(--c-text);
  font-size:13px;
  font-family:ui-monospace,'Cascadia Code',Consolas,Menlo,monospace;
  line-height:1.65;
  scrollbar-color:var(--b-strong) var(--c-bg);
}
:deep(.ev__tl-empty) { color:var(--c-text-3); padding:12px 8px; }
:deep(.ev__tl-time) { font-size:11px; color:var(--c-text-3); font-variant-numeric:tabular-nums; white-space:nowrap; }
:deep(.ev__tl-row), :deep(.ev__tl-tooldet > summary) {
  display:grid;
  grid-template-columns:68px 16px minmax(0,1fr);
  gap:6px;
  align-items:baseline;
  padding:5px 8px;
  line-height:1.6;
  min-width:0;
}
:deep(.ev__tl-row > .ui-icon), :deep(.ev__tl-tooldet > summary > .ui-icon) { align-self:start; margin-top:4px; color:var(--c-text-3); }
:deep(.ev__tl-content) { min-width:0; white-space:pre-wrap; overflow-wrap:anywhere; }
:deep(.ev__tl-row.is-error), :deep(.ev__tl-errrow) { color:var(--c-danger); }
:deep(.ev__tl-row.is-warning) { color:var(--c-warning); }
:deep(.ev__tl-row.is-success > .ui-icon) { color:var(--c-success); }
:deep(.ev__tl-row.is-error > .ui-icon) { color:var(--c-danger); }
:deep(.ev__tl-row.is-warning > .ui-icon) { color:var(--c-warning); }
:deep(.ev__tl-row.is-muted) { color:var(--c-text-2); }
:deep(.ev__tl-toolname) { color:var(--c-accent); font-weight:600; }
:deep(.ev__tl-errrow .ev__tl-toolname), :deep(.ev__tl-tooldet.is-err .ev__tl-toolname) { color:var(--c-danger); }
:deep(.ev__tl-toolpre) { color:var(--c-text-2); overflow-wrap:anywhere; }
:deep(.ev__tl-tooldet) { border-top:1px solid var(--c-border); min-width:0; }
:deep(.ev__tl-tooldet > summary) { cursor:pointer; list-style:none; }
:deep(.ev__tl-tooldet > summary:hover) { background:var(--hover-row); }
:deep(.ev__tl-tooldet > summary::-webkit-details-marker), :deep(.ev__tl-stephdr::-webkit-details-marker) { display:none; }
:deep(.ev__tl-tooldet[open] > summary > .ui-icon), :deep(.ev__tl-step[open] > summary > .ui-icon) { transform:rotate(90deg); }
:deep(.ev__tl-toolpre-body) { margin:0 8px 8px 98px; padding:8px 10px; border:1px solid var(--c-border); border-radius:var(--r-control); background:var(--c-bg); color:var(--c-text); font-size:12px; white-space:pre-wrap; overflow-wrap:anywhere; max-height:260px; overflow:auto; }
:deep(.ev__tl-step) { margin-bottom:8px; border:1px solid var(--c-border); border-radius:var(--r-card); background:var(--c-bg-elevated); overflow:hidden; }
:deep(.ev__tl-stephdr) { display:flex; align-items:center; flex-wrap:wrap; gap:8px; padding:8px 10px; cursor:pointer; background:var(--c-bg-elevated); font-size:12px; list-style:none; }
:deep(.ev__tl-stephdr:hover) { background:var(--hover-row); }
:deep(.ev__tl-stephdr > .ui-icon) { color:var(--c-text-3); }
:deep(.ev__tl-stepname) { font-weight:650; color:var(--c-text); }
:deep(.ev__tl-steptools) { color:var(--c-accent); overflow-wrap:anywhere; }
:deep(.ev__tl-badge) { display:inline-flex; align-items:center; gap:4px; padding:1px 6px; border-radius:var(--r-control); background:var(--chip-bg); color:var(--c-text-2); font-size:11px; }
:deep(.ev__tl-badge.is-text) { background:var(--c-success-soft); color:var(--c-success); }
:deep(.ev__tl-badge.is-err) { background:var(--c-danger-soft); color:var(--c-danger); }
:deep(.ev__tl-stepbody) { border-top:1px solid var(--c-border); padding:4px 2px; }
.tlv--fs {
  position:fixed;
  inset:16px;
  z-index:1200;
  border-radius:var(--r-card);
  box-shadow:var(--shadow-2);
  height:calc(100vh - 32px) !important;
  max-height:none !important;
}
.tlv--fs .ev__inlinelog-body { flex:1 1 auto; max-height:none !important; }
@media (max-width:720px) {
  .ev__tl-search-wrap { flex:1 1 100%; }
  .ev__tl-body { padding:8px; }
  :deep(.ev__tl-row), :deep(.ev__tl-tooldet > summary) { grid-template-columns:56px 12px minmax(0,1fr); gap:4px; padding-inline:5px; }
  :deep(.ev__tl-toolpre-body) { margin-left:77px; }
}
</style>
