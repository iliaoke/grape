#!/usr/bin/env node
/**
 * Issue #4338：legacy shell JS 构建期转译。
 *
 * 背景：`src/api/frontend/shell/js/**` 由 StaticFiles 原样下发（src/api/spa.py），
 * 不在任何构建链路里——源码中的 `?.` / `??` / 逻辑赋值在 Chrome<80 上一解析就
 * 整页 SyntaxError（生产 Faro：单会话 24 条，22 个资源）。
 *
 * 做法：以 browser-baseline.json 的 syntaxTarget（es2019）为语法下限，把
 * `shell/js/**` 逐个转译到构建产物目录 `shell-dist/js/`；`src/api/frontend_assets.py`
 * 在产物哨兵文件（`shell-dist/js/api.js`）存在时把 `/static/js` 优先挂到它上面，
 * 未构建环境回退源码目录（页面仍可用，只是没有兼容转译）。
 *
 * 约定：
 * - `shell/js/vendor/**` 与源码 JS 一样参与转译：vendor 是线上实际下发资源，
 *   `marked.min.js` 等压缩包本身含 `?.` / `??`，跳过转译等于把 SyntaxError 留给
 *   Safari 13 等只支持 ES2019 的引擎。转译后同样接受产物门禁扫描（`vendor/` 不再豁免）。
 * - 运行期 API（如 `Array.prototype.at`）转译不会降级，由入口 `browser-check.js` 补齐。
 * - 输出文件名与源码一一对应。
 * - 每次构建先清空输出目录，避免源文件删除后残留旧产物继续被下发。
 */
import { createHash } from 'node:crypto'
import { copyFileSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { dirname, join, relative, resolve, sep } from 'node:path'
import { fileURLToPath } from 'node:url'
import { transformSync } from 'esbuild'

const HERE = dirname(fileURLToPath(import.meta.url))
const FRONTEND_DIR = resolve(HERE, '..', '..') // src/api/frontend
const SRC_DIR = join(FRONTEND_DIR, 'shell', 'js')
const OUT_DIR = join(FRONTEND_DIR, 'shell-dist', 'js')

const baseline = JSON.parse(readFileSync(join(HERE, '..', 'browser-baseline.json'), 'utf8'))
const TARGET = baseline.syntaxTarget

function walk(dir) {
  const files = []
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name)
    if (entry.isDirectory()) files.push(...walk(full))
    else files.push(full)
  }
  return files
}

function rel(p) {
  return relative(SRC_DIR, p).split(sep).join('/')
}

if (!readdirSync(SRC_DIR, { withFileTypes: true }).length) {
  console.error(`[build-shell-legacy] FATAL: 源目录为空或不存在: ${SRC_DIR}`)
  process.exit(1)
}

rmSync(OUT_DIR, { recursive: true, force: true })
mkdirSync(OUT_DIR, { recursive: true })

function writeVersioned(name, content) {
  const hash = createHash('sha256').update(content).digest('hex').slice(0, 16)
  const result = name.replace(/\.(js|json)$/, '.' + hash + '.$1')
  writeFileSync(join(OUT_DIR, result), content)
  return result
}

const scripts = {}
const locales = {}
for (const lang of ['zh', 'en']) {
  const folder = join(FRONTEND_DIR, 'shell', 'locales', lang)
  const packs = {}
  for (const file of readdirSync(folder).filter((f) => f.endsWith('.json')).sort()) {
    packs[file.slice(0, -5)] = JSON.parse(readFileSync(join(folder, file), 'utf8'))
  }
  locales[lang] = '/static/js/' + writeVersioned(lang + '.json', JSON.stringify(packs))
}

let translated = 0
let copied = 0
for (const file of walk(SRC_DIR)) {
  const relPath = rel(file)
  const dst = join(OUT_DIR, relPath)
  mkdirSync(dirname(dst), { recursive: true })

  if (!relPath.endsWith('.js')) {
    copyFileSync(file, dst)
    copied += 1
    continue
  }

  const code = readFileSync(file, 'utf8')
  // 不设 format：shell js 是 classic script（依赖全局 var/function 契约），
  // 包成 iife/esm 会切断 window.API / window.app 等跨文件全局。
  const define = relPath === 'i18n.js' ? { __GRAPE_LOCALES__: JSON.stringify(locales) } : {}
  const out = transformSync(code, { define, loader: 'js', target: TARGET, sourcefile: relPath })
  writeFileSync(dst, out.code)
  scripts[relPath] = writeVersioned(relPath, out.code)
  translated += 1
}

writeFileSync(join(OUT_DIR, 'scripts.json'), JSON.stringify(scripts))

console.log(
  `[build-shell-legacy] target=${TARGET} 转译 ${translated} 个文件，原样复制 ${copied} 个（vendor/非 js）-> ${OUT_DIR}`
)