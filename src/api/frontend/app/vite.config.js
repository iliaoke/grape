import { defineConfig } from 'vite'
import { createHash } from 'node:crypto'
import vue from '@vitejs/plugin-vue'
import { fileURLToPath, URL } from 'node:url'
import { readFileSync } from 'node:fs'

// Issue #4338：浏览器基线单一来源（browser-baseline.json）。package.json 的
// browserslist 与 scripts/check_frontend_syntax_target.py 的断言都对齐这里，
// 三处不一致即被门禁判 FAIL。
const BROWSER_BASELINE = JSON.parse(
  readFileSync(new URL('./browser-baseline.json', import.meta.url), 'utf8')
)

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
        const workspaceCss = [
          fs.readFileSync(path.join(dstGlobal, 'app.css'), 'utf8'),
          fs.readFileSync(path.join(assetsDir, 'bridge.css'), 'utf8'),
          agCss,
          ...sharedBundleParts,
          ...entryBundleParts,
        ].join('\n')
        fs.writeFileSync(path.join(dstGlobal, 'workspace.css'), workspaceCss)
        const styles = {}
        for (const dir of ['css', 'viewcss']) {
          const folder = path.join(assetsDir, dir)
          for (const file of fs.readdirSync(folder).filter((name) => name.endsWith('.css'))) {
            const content = fs.readFileSync(path.join(folder, file))
            const hash = createHash('sha256').update(content).digest('hex').slice(0, 16)
            const versioned = file.slice(0, -4) + '.' + hash + '.css'
            fs.writeFileSync(path.join(folder, versioned), content)
            styles[dir + '/' + file] = dir + '/' + versioned
          }
        }
        const entries = {}
        const viewDir = path.join(assetsDir, '..', 'viewjs')
        for (const chunk of Object.values(bundle)) {
          if (chunk.type !== 'chunk' || !chunk.fileName.startsWith('viewjs/')) continue
          const name = path.basename(chunk.fileName)
          if (chunk.name === 'workspace') {
            entries['workspace.js'] = name
            fs.writeFileSync(path.join(viewDir, 'workspace.js'), `import './${name}'\n`)
            continue
          }
          const content = fs.readFileSync(path.join(viewDir, name))
          const hash = createHash('sha256').update(content).digest('hex').slice(0, 16)
          entries[name] = name.slice(0, -3) + '.' + hash + '.js'
          fs.writeFileSync(path.join(viewDir, entries[name]), content)
        }
        fs.writeFileSync(path.join(viewDir, 'scripts.json'), JSON.stringify(entries))
        const manifest = path.join(assetsDir, 'styles.json')
        fs.writeFileSync(manifest + '.tmp', JSON.stringify(styles))
        fs.renameSync(manifest + '.tmp', manifest)
        console.log(
          `wrote view css bundle -> ${path.join(dstGlobal, 'workspace.css')} (${bundleSharedNames.size} shared + ${bundleEntryNames.size} views)`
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
        workspace: fileURLToPath(new URL('./src/workspace-entry.ts', import.meta.url)),
        'register-view': fileURLToPath(new URL('./src/views/entries/register-view.js', import.meta.url)),
        'forgot-view': fileURLToPath(new URL('./src/views/entries/forgot-view.js', import.meta.url)),
        'admin-view': fileURLToPath(new URL('./src/views/entries/admin-view.js', import.meta.url)),
      },
      output: {
        hashCharacters: 'hex',
        entryFileNames: (chunkInfo) =>
          chunkInfo.name === 'workspace' ? 'viewjs/workspace.[hash:16].js' :
          chunkInfo.name === 'index' ? 'assets/index-[hash].js' : 'viewjs/[name].js',
      },
    },
  },
})
