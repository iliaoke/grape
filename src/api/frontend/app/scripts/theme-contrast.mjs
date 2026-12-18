#!/usr/bin/env node
/** Check shared theme token contrast. */
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
const TOKENS = path.resolve(here, '../src/styles/global/tokens.css')

/** 从一段 CSS 文本里抽出 --name: value; 对 */
function parseVars(block) {
  const out = {}
  const re = /(--[a-z0-9-]+)\s*:\s*([^;}]+)/gi
  let m
  while ((m = re.exec(block))) out[m[1]] = m[2].trim()
  return out
}
/** 取某个选择器块的 var 集合（先把注释剥掉，否则注释里的同名选择器会误导 indexOf） */
function blockOf(css, selector) {
  const clean = css.replace(/\/\*[\s\S]*?\*\//g, '')
  const sel = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
  const m = new RegExp(sel + '\\s*\\{').exec(clean)
  if (!m) return {}
  const start = clean.indexOf('{', m.index)
  let depth = 0
  let end = start
  for (; end < clean.length; end++) {
    if (clean[end] === '{') depth++
    else if (clean[end] === '}') {
      depth--
      if (depth === 0) break
    }
  }
  return parseVars(clean.slice(start, end))
}

const tokensCss = fs.readFileSync(TOKENS, 'utf8')
const LIGHT = blockOf(tokensCss, ':root')
const DARK_FORCED = blockOf(tokensCss, ':root[data-theme="dark"]')
const DARK_AUTO = blockOf(tokensCss, ':root[data-theme-mode="auto"]')

/** 解析 #rgb/#rrggbb/rgba()/颜色名（只支持本仓用到的写法） */
function parseColor(v) {
  if (!v) return null
  v = v.trim().toLowerCase()
  let m = /^#([0-9a-f]{3})$/.exec(v)
  if (m) return [...m[1]].map((c) => parseInt(c + c, 16)).concat(1)
  m = /^#([0-9a-f]{6})$/.exec(v)
  if (m) return [0, 2, 4].map((i) => parseInt(m[1].slice(i, i + 2), 16)).concat(1)
  m = /^rgba?\(\s*([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)(?:[,\s/]+([\d.]+))?\s*\)$/.exec(v)
  if (m) return [+m[1], +m[2], +m[3], m[4] === undefined ? 1 : +m[4]]
  return null
}
function lum([r, g, b]) {
  const f = (c) => {
    c /= 255
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4
  }
  return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)
}
/** alpha 合成：fg over bg */
function over(fg, bg) {
  const a = fg[3]
  return [0, 1, 2].map((i) => Math.round(fg[i] * a + bg[i] * (1 - a))).concat(1)
}
function ratio(fg, bg) {
  const a = lum(fg),
    b = lum(bg)
  return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05)
}

function resolve(env, name, depth = 0) {
  let raw = env[name]
  if (!raw || depth > 6) return null
  raw = raw.trim()
  const varMatch = /^var\((--[a-z0-9-]+)/i.exec(raw)
  if (varMatch) return resolve(env, varMatch[1], depth + 1)
  if (/^color-mix\(/i.test(raw)) return null // 计算不了，跳过
  if (/^transparent$/i.test(raw)) return [0, 0, 0, 0]
  return parseColor(raw)
}

const PAIRS = [
  ['Text / page', '--t', '--bg', 4.5],
  ['Text / surface', '--t', '--c', 4.5],
  ['Secondary / surface', '--t2', '--c', 4.5],
  ['Muted / surface', '--t3', '--c', 4.5],
  ['Muted / page', '--t3', '--bg', 4.5],
  ['Accent / surface', '--a', '--c', 4.5],
  ['Primary action', '--on-accent', '--action-bg', 4.5],
  ['Danger / surface', '--r', '--c', 4.5],
  ['Success / surface', '--g', '--c', 4.5],
  ['Warning / surface', '--y', '--c', 4.5],
]


console.log('\n== 明暗 token 对比度核算（WCAG 2.1）==\n')
let fail = 0
for (const [theme, env] of [
  ['light', LIGHT],
  ['dark', { ...LIGHT, ...DARK_FORCED }],
  ['auto dark', { ...LIGHT, ...DARK_AUTO }],
]) {
  console.log(`— ${theme} —`)
  for (const [label, fgK, bgK, min] of PAIRS) {
    let fg = resolve(env, fgK)
    let bg = resolve(env, bgK)
    if (!fg || !bg) {
      fail++
      console.log(`  ${label}: unresolved color`)
      continue
    }
    if (fg[3] < 1) fg = over(fg, bg)
    const r = ratio(fg, bg)
    const ok = r >= min
    if (!ok) fail++
    console.log(`  ${label.padEnd(30)} ${r.toFixed(2)}:1  ${ok ? '✅' : '❌ <' + min}`)
  }
  console.log('')
}
console.log(fail === 0 ? '全部达标 ✅' : `有 ${fail} 项不达标 ❌`)
process.exit(fail === 0 ? 0 : 1)