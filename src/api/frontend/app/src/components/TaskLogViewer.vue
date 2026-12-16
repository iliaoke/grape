<template>
  <div class="ev__inlinelog tlv" :class="{ 'tlv--fs': fullscreen }">
    <div class="ev__tl-hdr ev__inlinelog-hdr">
      <span class="ev__tl-title">
        {{ taskLog.inline ? titleInline : titleRealtime }}
        <span class="ev__tl-sub">· {{ displayTitle }}</span>
      </span>
      <span v-if="!taskLog.inline" class="ev__tl-status" v-html="taskLog.statusHtml"></span>
      <span v-else class="ev__tl-count">{{ taskLog.inlineCount }}{{ countSuffix }}</span>
      <button type="button" class="ev__tl-btn" title="复制日志" @click="$emit('copy')">
        复制
      </button>
      <button type="button" class="ev__tl-btn" title="下载原始日志 (.log)" @click="$emit('export')">
        ⬇ 导出
      </button>
      <button type="button" class="ev__tl-btn" title="复制完整诊断包" @click="$emit('copy-diagnostics')">
        🩺 诊断包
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
        :title="fullscreen ? '退出全屏' : '全屏查看日志'"
        @click="fullscreen = !fullscreen"
      >
        {{ fullscreen ? '✕ 退出全屏' : '⛶ 全屏' }}
      </button>
    </div>

    <div v-if="!taskLog.inline && taskLog.infoHtml" class="ev__tl-info" v-html="taskLog.infoHtml"></div>

    <div v-if="taskLog.streamError" class="ev__tl-diagbar is-err">
      <span>❌ 日志流异常：{{ taskLog.streamError }}</span>
      <button
        v-if="!taskLog.streamPermanentError"
        type="button"
        class="ev__tl-diagbtn"
        @click="$emit('retry-stream')"
      >
        🔄 重试连接
      </button>
    </div>
    <div
      v-else-if="stats.errors > 0 || stats.warnings > 0"
      class="ev__tl-diagbar"
      :class="stats.errors > 0 ? 'is-err' : 'is-warn'"
    >
      <span>
        <template v-if="stats.errors > 0">❌ 检测到 {{ stats.errors }} 条错误</template>
        <template v-if="stats.warnings > 0">{{ stats.errors > 0 ? ' · ' : '' }}⚠️ {{ stats.warnings }} 条警告/重试</template>
      </span>
      <button
        type="button"
        class="ev__tl-diagbtn"
        @click="$emit('update:level', taskLog.level === 'error' ? 'all' : 'error')"
      >
        {{ taskLog.level === 'error' ? '显示全部日志' : '🎯 只看错误/警告' }}
      </button>
    </div>

    <div class="ev__tl-toolbar">
      <div class="ev__tl-filters">
        <button
          type="button"
          class="ev__tl-fchip"
          :class="{ 'is-active': taskLog.level === 'all' }"
          :title="hasGroupedSteps ? (taskLog.level === 'all' ? (taskLog.expandAll ? '点击折叠所有步骤' : '点击展开所有步骤') : '显示全部日志') : '显示全部日志'"
          @click="$emit('click-all')"
        >
          <template v-if="hasGroupedSteps">{{ taskLog.expandAll ? '▾ ' : '▸ ' }}</template>全部 ({{ taskLog.items.length }})
        </button>
        <button
          v-if="stats.reasoning > 0 || taskLog.level === 'reasoning'"
          type="button"
          class="ev__tl-fchip"
          :class="{ 'is-active': taskLog.level === 'reasoning' }"
          @click="$emit('update:level', 'reasoning')"
        >
          🧠 思考 ({{ stats.reasoning }})
        </button>
        <button
          type="button"
          class="ev__tl-fchip"
          :class="{ 'is-active': taskLog.level === 'tool' }"
          @click="$emit('update:level', 'tool')"
        >
          🔧 工具 ({{ stats.tools }})
        </button>
        <button
          type="button"
          class="ev__tl-fchip"
          :class="{ 'is-active': taskLog.level === 'text' }"
          @click="$emit('update:level', 'text')"
        >
          💬 输出 ({{ stats.texts }})
        </button>
        <button
          v-if="stats.errors + stats.warnings > 0 || taskLog.level === 'error'"
          type="button"
          class="ev__tl-fchip is-err"
          :class="{ 'is-active': taskLog.level === 'error' }"
          @click="$emit('update:level', 'error')"
        >
          ❌ 错误/警告 ({{ stats.errors + stats.warnings }})
        </button>
      </div>
      <input
        :value="taskLog.search"
        type="text"
        class="ev__tl-search"
        placeholder="过滤关键词（如 error / 命令 / 文件名）..."
        @input="$emit('update:search', $event.target.value.trim())"
      />
    </div>

    <div ref="bodyEl" class="ev__tl-body ev__inlinelog-body">
      <div v-html="renderedHtml"></div>
    </div>
  </div>
</template>

<script setup>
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
  flex: 1;
  min-height: 360px;
  display: flex;
  flex-direction: column;
  border-radius: 10px;
  border: 1px solid var(--b, rgba(0, 0, 0, 0.12));
  overflow: hidden;
  background: #0d1117;
}
.ev__inlinelog-hdr {
  background: #161b26;
  color: #e2e8f0;
  border-bottom-color: rgba(255, 255, 255, 0.08);
}
.ev__inlinelog-body {
  flex: 1;
  min-height: 280px;
}
.ev__tl-hdr {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 10px 14px;
  border-bottom: 1px solid rgba(255, 255, 255, 0.08);
  flex-shrink: 0;
}
.ev__tl-title {
  font-size: 13px;
  font-weight: 600;
  color: #e2e8f0;
  min-width: 0;
  overflow-wrap: anywhere;
}
.ev__tl-sub {
  color: #94a3b8;
  font-weight: 400;
}
.ev__tl-status {
  font-size: 11px;
  margin-left: auto;
  color: #cbd5e1;
}
.ev__tl-count {
  font-size: 11px;
  margin-left: auto;
  color: #94a3b8;
}
.ev__tl-btn {
  border: 1px solid color-mix(in srgb, var(--a, #3b82f6) 42%, transparent);
  background: transparent;
  color: var(--a, #60a5fa);
  border-radius: 999px;
  padding: 3px 12px;
  font-size: 12px;
  cursor: pointer;
  transition:
    background 0.18s,
    color 0.18s,
    border-color 0.18s;
}
.ev__tl-btn:hover {
  background: var(--a, #3b82f6);
  border-color: var(--a, #3b82f6);
  color: var(--on-accent, #fff);
}
.ev__tl-kill {
  border-color: color-mix(in srgb, var(--r, #ef4444) 55%, transparent);
  color: var(--r, #f87171);
}
.ev__tl-kill:hover {
  background: var(--r, #ef4444);
  border-color: var(--r, #ef4444);
  color: var(--on-accent, #fff);
}
.ev__tl-info {
  display: flex;
  align-items: center;
  gap: 14px;
  flex-wrap: wrap;
  padding: 7px 14px;
  background: #111621;
  border-bottom: 1px solid rgba(255, 255, 255, 0.08);
  flex-shrink: 0;
  font-size: 11px;
  color: #94a3b8;
}
.ev__tl-diagbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  padding: 6px 12px;
  font-size: 12px;
  font-weight: 500;
}
.ev__tl-diagbar.is-err {
  background: rgba(239, 68, 68, 0.16);
  color: #fca5a5;
  border-bottom: 1px solid rgba(239, 68, 68, 0.3);
}
.ev__tl-diagbar.is-warn {
  background: rgba(245, 158, 11, 0.16);
  color: #fcd34d;
  border-bottom: 1px solid rgba(245, 158, 11, 0.3);
}
.ev__tl-diagbtn {
  padding: 2px 8px;
  border-radius: 6px;
  border: 1px solid rgba(255, 255, 255, 0.25);
  background: rgba(255, 255, 255, 0.08);
  color: inherit;
  font-size: 11px;
  cursor: pointer;
}
.ev__tl-diagbtn:hover {
  background: rgba(255, 255, 255, 0.18);
}
.ev__tl-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 8px 14px;
  background: #161b26;
  border-bottom: 1px solid rgba(255, 255, 255, 0.08);
  flex-wrap: wrap;
}
.ev__tl-filters {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
}
.ev__tl-fchip {
  padding: 3px 8px;
  border-radius: 999px;
  border: 1px solid rgba(148, 163, 184, 0.25);
  background: transparent;
  color: #94a3b8;
  font-size: 11px;
  cursor: pointer;
  transition: all 0.15s;
}
.ev__tl-fchip:hover {
  color: #f1f5f9;
  border-color: rgba(148, 163, 184, 0.5);
}
.ev__tl-fchip.is-active {
  background: rgba(59, 130, 246, 0.24);
  border-color: rgba(59, 130, 246, 0.55);
  color: #e0f2fe;
}
.ev__tl-fchip.is-err.is-active {
  background: rgba(239, 68, 68, 0.26);
  border-color: rgba(239, 68, 68, 0.6);
  color: #fee2e2;
}
.ev__tl-search {
  min-width: 220px;
  max-width: 320px;
  flex: 1;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid rgba(255, 255, 255, 0.14);
  border-radius: 7px;
  padding: 4px 10px;
  color: #e0e6f0;
  font-size: 12px;
  outline: none;
}
.ev__tl-search:focus {
  border-color: #5b9eff;
}
.ev__tl-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  background: #000;
  color: var(--on-accent, #f1f5f9);
  padding: 14px 18px;
  font-size: 15px;
  font-family:
    'JetBrains Mono', 'Fira Code', 'Cascadia Code', 'Source Code Pro', 'SF Mono', Consolas,
    'Liberation Mono', Menlo, monospace;
  line-height: 1.75;
  letter-spacing: 0.2px;
}
:deep(.ev__tl-time) {
  color: #7a85a0;
  margin-right: 6px;
  font-size: 12px;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
}
:deep(.ev__tl-row) {
  margin-bottom: 6px;
  line-height: 1.55;
}
:deep(.ev__tl-toolname) {
  color: #5b9eff;
  font-weight: 600;
}
:deep(.ev__tl-toolpre) {
  color: #9aa7bf;
  font-size: 12px;
  margin-left: 6px;
}
:deep(.ev__tl-tooldet) {
  margin-bottom: 6px;
  border-radius: 6px;
  background: rgba(255, 255, 255, 0.03);
  padding: 4px 8px;
}
:deep(.ev__tl-tooldet > summary) {
  cursor: pointer;
  list-style: none;
  font-size: 13px;
}
:deep(.ev__tl-tooldet.is-err) {
  border-left: 3px solid #ef4444;
  background: rgba(239, 68, 68, 0.08);
}
:deep(.ev__tl-tooldet.is-res) {
  border-left: 3px solid #38bdf8;
}
:deep(.ev__tl-errrow) {
  color: #fca5a5;
}
:deep(.ev__tl-resrow) {
  color: #bae6fd;
}
:deep(.ev__tl-toolpre-body) {
  margin: 6px 0 2px 20px;
  padding: 8px;
  border-radius: 6px;
  background: rgba(0, 0, 0, 0.3);
  color: #b8c2d6;
  font-size: 12px;
  white-space: pre-wrap;
  word-break: break-all;
  max-height: 260px;
  overflow: auto;
}
:deep(.ev__tl-step) {
  margin-bottom: 8px;
  border: 1px solid rgba(255, 255, 255, 0.09);
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.025);
  overflow: hidden;
}
:deep(.ev__tl-stephdr) {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  padding: 8px 12px;
  cursor: pointer;
  background: rgba(255, 255, 255, 0.03);
  font-size: 13px;
}
:deep(.ev__tl-stepname) {
  font-weight: 700;
  color: #e2e8f0;
}
:deep(.ev__tl-steptools) {
  color: #7dd3fc;
  font-size: 12px;
}
:deep(.ev__tl-badge) {
  font-size: 11px;
  padding: 1px 7px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.08);
  color: #cbd5e1;
}
:deep(.ev__tl-badge.is-text) {
  background: rgba(34, 197, 94, 0.18);
  color: #86efac;
}
:deep(.ev__tl-badge.is-err) {
  background: rgba(239, 68, 68, 0.22);
  color: #fca5a5;
}
:deep(.ev__tl-stepbody) {
  padding: 8px 12px;
  border-top: 1px solid rgba(255, 255, 255, 0.06);
}
:deep(.ev__tl-foldgroup) {
  margin: 8px 0;
  border: 1px dashed rgba(255, 255, 255, 0.16);
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.02);
}
:deep(.ev__tl-foldgroup > summary) {
  padding: 7px 12px;
  cursor: pointer;
  font-size: 12px;
  color: #94a3b8;
}
:deep(.ev__tl-msg) {
  margin: 10px 0;
  border-radius: 10px;
  border: 1px solid rgba(255, 255, 255, 0.12);
  background: rgba(30, 41, 59, 0.65);
  overflow: hidden;
}
:deep(.ev__tl-msg.is-text) {
  border-color: rgba(59, 130, 246, 0.35);
}
:deep(.ev__tl-msg.is-err) {
  border-color: rgba(239, 68, 68, 0.45);
  background: rgba(127, 29, 29, 0.28);
}
:deep(.ev__tl-msg.is-warn) {
  border-color: rgba(245, 158, 11, 0.4);
}
:deep(.ev__tl-msghdr) {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 6px 12px;
  font-size: 12px;
  font-weight: 600;
  color: #cbd5e1;
  background: rgba(255, 255, 255, 0.04);
}
:deep(.ev__tl-msgbody) {
  padding: 10px 12px;
  color: #f1f5f9;
  font-size: 13px;
  line-height: 1.65;
  white-space: pre-wrap;
  word-break: break-word;
}
.tlv--fs {
  position: fixed;
  inset: 16px;
  z-index: 1200;
  background: var(--bg, #0f172a);
  border-radius: 12px;
  box-shadow: 0 24px 64px rgba(0, 0, 0, 0.45);
  display: flex;
  flex-direction: column;
  height: calc(100vh - 32px) !important;
  max-height: none !important;
}
.tlv--fs .ev__inlinelog-body {
  flex: 1 1 auto;
  max-height: none !important;
}
@media (max-width: 720px) {
  .ev__tl-search {
    min-width: 0;
    width: 100%;
    max-width: none;
  }
}
</style>
