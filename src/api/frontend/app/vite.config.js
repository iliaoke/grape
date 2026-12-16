import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { fileURLToPath, URL } from 'node:url'
import { readFileSync } from 'node:fs'

// Issue #4338：浏览器基线单一来源（browser-baseline.json）。package.json 的
// browserslist 与 scripts/check_frontend_syntax_target.py 的断言都对齐这里，
// 三处不一致即被门禁判 FAIL。
const BROWSER_BASELINE = JSON.parse(
  readFileSync(new URL('./browser-baseline.json', import.meta.url), 'utf8')
)

// Vue refactor (phase 2): two output kinds
// 1. SPA at frontend/static-dist (base /static-vue/) — standalone migrated pages
// 2. view entry chunks copied to frontend/shell/js/vue/ — Vue views mounted INSIDE
//    the legacy shell (index.html + app.js), replacing js/pages/*.js modules batch by
//    batch. These chunks keep the legacy global contract (renderMyFeedback etc.) and
//    reuse legacy I18N/API/app globals, so behavior stays identical.
//    (Chunks are built into static-dist/viewjs/ then copied by a post-build step,
//    because rollup forbids ../ relative output patterns.)
export default defineConfig({
  plugins: [
    vue(),
    {
      name: 'copy-view-chunks',
      writeBundle(_options, bundle) {
        const fs = require('node:fs')
        const path = require('node:path')
        const assetsDir = path.resolve(__dirname, '../static-dist/assets')
        const viewCssDir = path.join(assetsDir, 'viewcss')

        // 仅保留架构级隔离策略，零组件名/视图名白名单
        const ISOLATED_ENTRIES = new Set(['index', 'admin-view'])
        const SKIP_VIEWCSS_ENTRIES = new Set(['index'])
        const AG_CSS_RE = /^AG[A-Z][A-Za-z0-9]*\.css$/
        const toKebab = (file) =>
          path
            .basename(file, '.css')
            .replace(/([a-z0-9])([A-Z])/g, '$1-$2')
            .replace(/[_\s]+/g, '-')
            .toLowerCase()

        // 清空历史 viewcss，杜绝已删/改名产物残留
        fs.rmSync(viewCssDir, { recursive: true, force: true })
        fs.mkdirSync(viewCssDir, { recursive: true })

        // BFS 构建 cssFile -> Set<entryName> 归属图（覆盖同步与动态共享 chunk）
        const cssOwners = new Map()
        for (const chunk of Object.values(bundle)) {
          if (chunk.type !== 'chunk' || !chunk.isEntry) continue
          const entryName = chunk.name
          const visited = new Set()
          const queue = [chunk.fileName]
          while (queue.length) {
            const curName = queue.shift()
            if (visited.has(curName)) continue
            visited.add(curName)
            const cur = bundle[curName]
            if (!cur || cur.type !== 'chunk') continue
            for (const cssFile of cur.viteMetadata?.importedCss || []) {
              if (!cssOwners.has(cssFile)) cssOwners.set(cssFile, new Set())
              cssOwners.get(cssFile).add(entryName)
            }
            for (const dep of [...(cur.imports || []), ...(cur.dynamicImports || [])]) {
              if (!visited.has(dep)) queue.push(dep)
            }
          }
        }

        const readBundleCss = (fileName) => {
          const item = bundle[fileName]
          if (item && item.type === 'asset' && typeof item.source === 'string') return item.source
          return fs.readFileSync(path.resolve(__dirname, '../static-dist', fileName), 'utf8')
        }

        const agChunks = []
        const sharedByName = new Map()
        const entryByName = new Map()
        const bundleSharedNames = new Set()
        const bundleEntryNames = new Set()

        for (const [fileName, item] of Object.entries(bundle)) {
          if (item.type !== 'asset' || !fileName.endsWith('.css')) continue
          const origName = path.basename((item.names && item.names[0]) || item.name || fileName)
          const cssText = readBundleCss(fileName)
          if (AG_CSS_RE.test(origName)) {
            agChunks.push([origName, cssText])
            continue
          }
          const owners = cssOwners.get(fileName) || new Set()
          if (owners.size === 1) {
            const [entryName] = owners
            if (SKIP_VIEWCSS_ENTRIES.has(entryName)) continue
            if (!entryByName.has(entryName)) entryByName.set(entryName, [])
            entryByName.get(entryName).push(cssText)
            if (!ISOLATED_ENTRIES.has(entryName)) bundleEntryNames.add(entryName)
          } else {
            const stableName = toKebab(origName)
            if (!sharedByName.has(stableName)) sharedByName.set(stableName, [])
            sharedByName.get(stableName).push(cssText)
            const allIsolated =
              owners.size > 0
                ? [...owners].every((e) => ISOLATED_ENTRIES.has(e))
                : ISOLATED_ENTRIES.has(stableName)
            if (!allIsolated) bundleSharedNames.add(stableName)
          }
        }

        for (const [name, parts] of sharedByName.entries()) {
          fs.writeFileSync(path.join(viewCssDir, name + '.css'), parts.join('\n'))
        }
        for (const [name, parts] of entryByName.entries()) {
          fs.writeFileSync(path.join(viewCssDir, name + '.css'), parts.join('\n'))
        }

        const agCss = agChunks
          .sort((a, b) => a[0].localeCompare(b[0]))
          .map((x) => x[1])
          .join('\n')
        fs.writeFileSync(path.join(assetsDir, 'ag-ui.css'), agCss)

        fs.copyFileSync(
          path.resolve(__dirname, './src/styles/bridge.css'),
          path.join(assetsDir, 'bridge.css')
        )

        // 全站基础样式动态扫描 src/styles/global/*.css
        const globalCss = path.resolve(__dirname, './src/styles/global')
        const dstGlobal = path.join(assetsDir, 'css')
        fs.rmSync(dstGlobal, { recursive: true, force: true })
        fs.mkdirSync(dstGlobal, { recursive: true })
        for (const f of fs
          .readdirSync(globalCss)
          .filter((n) => n.endsWith('.css'))
          .sort()) {
          fs.copyFileSync(path.join(globalCss, f), path.join(dstGlobal, f))
        }

        // 确定性层叠顺序：bridge → ag-ui → 共享组件层 → 非隔离视图独占层
        const sharedBundleParts = [...bundleSharedNames]
          .sort()
          .map((n) => fs.readFileSync(path.join(viewCssDir, n + '.css'), 'utf8'))
        const entryBundleParts = [...bundleEntryNames]
          .sort()
          .map((n) => fs.readFileSync(path.join(viewCssDir, n + '.css'), 'utf8'))
        const allViewsCss = [
          fs.readFileSync(path.join(assetsDir, 'bridge.css'), 'utf8'),
          agCss,
          ...sharedBundleParts,
          ...entryBundleParts,
        ].join('\n')
        fs.writeFileSync(path.join(viewCssDir, 'all-views.css'), allViewsCss)
        console.log(
          `wrote view css bundle -> ${path.join(viewCssDir, 'all-views.css')} (${bundleSharedNames.size} shared + ${bundleEntryNames.size} views)`
        )
        console.log('wrote global css -> ' + dstGlobal)
        console.log(`wrote stable view css/assets -> ${assetsDir}`)
      },
    },
  ],
  base: '/static-vue/',
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  build: {
    outDir: '../static-dist',
    emptyOutDir: true,
    // Issue #4338：语法下限 = browser-baseline.json 的 syntaxTarget（es2019，比
    // browserslist 基线更严）：?. / ?? / ??= / ||= / &&= 一律下转，产物门禁
    // scripts/check_frontend_syntax_target.py 对这些算符命中 0 才算通过。
    target: BROWSER_BASELINE.syntaxTarget,
    rollupOptions: {
      input: {
        index: fileURLToPath(new URL('./index.html', import.meta.url)),
        'login-view': fileURLToPath(new URL('./src/views/entries/login-view.js', import.meta.url)),
        'register-view': fileURLToPath(new URL('./src/views/entries/register-view.js', import.meta.url)),
        'forgot-view': fileURLToPath(new URL('./src/views/entries/forgot-view.js', import.meta.url)),
        'my-feedback': fileURLToPath(new URL('./src/views/entries/my-feedback.js', import.meta.url)),
        'my-feedback-detail': fileURLToPath(
          new URL('./src/views/entries/my-feedback-detail.js', import.meta.url)
        ),
        'im-channel': fileURLToPath(new URL('./src/views/entries/im-channel.js', import.meta.url)),
        organizations: fileURLToPath(new URL('./src/views/entries/organizations.js', import.meta.url)),
        pipeline: fileURLToPath(new URL('./src/views/entries/pipeline.js', import.meta.url)),
        'agent-view': fileURLToPath(new URL('./src/views/entries/agent-view.js', import.meta.url)),
        'scene-market': fileURLToPath(new URL('./src/views/entries/scene-market.js', import.meta.url)),
        'skills-view': fileURLToPath(new URL('./src/views/entries/skills-view.js', import.meta.url)),
        'chat-view': fileURLToPath(new URL('./src/views/entries/chat-view.js', import.meta.url)),
        'account-view': fileURLToPath(new URL('./src/views/entries/account-view.js', import.meta.url)),
        'onboarding-view': fileURLToPath(new URL('./src/views/entries/onboarding-view.js', import.meta.url)),
        'event-view': fileURLToPath(new URL('./src/views/entries/event-view.js', import.meta.url)),
        'issues-view': fileURLToPath(new URL('./src/views/entries/issues-view.js', import.meta.url)),
        'autopilot-view': fileURLToPath(new URL('./src/views/entries/autopilot-view.js', import.meta.url)),
        'runtimes-view': fileURLToPath(new URL('./src/views/entries/runtimes-view.js', import.meta.url)),
        'dashboard-view': fileURLToPath(new URL('./src/views/entries/dashboard-view.js', import.meta.url)),
        'observability-view': fileURLToPath(new URL('./src/views/entries/observability-view.js', import.meta.url)),
        'repos-view': fileURLToPath(new URL('./src/views/entries/repos-view.js', import.meta.url)),
        'knowledge-view': fileURLToPath(new URL('./src/views/entries/knowledge-view.js', import.meta.url)),
        'feedback-dialog': fileURLToPath(new URL('./src/views/entries/feedback-dialog.js', import.meta.url)),
        'admin-view': fileURLToPath(new URL('./src/views/entries/admin-view.js', import.meta.url)),
        'sandbox-view': fileURLToPath(new URL('./src/views/entries/sandbox-view.js', import.meta.url)),
      },
      output: {
        entryFileNames: (chunkInfo) =>
          chunkInfo.name === 'index' ? 'assets/index-[hash].js' : 'viewjs/[name].js',
      },
    },
  },
})
