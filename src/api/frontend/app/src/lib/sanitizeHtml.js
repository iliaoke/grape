const FORBIDDEN_TAGS = new Set([
  'script',
  'style',
  'iframe',
  'object',
  'embed',
  'applet',
  'form',
  'input',
  'textarea',
  'select',
  'meta',
  'link',
  'base',
  'svg',
  'math',
])

const URL_ATTRS = new Set(['href', 'src', 'xlink:href', 'action', 'formaction'])

function isUnsafeUrl(raw) {
  const val = String(raw || '')
    // eslint-disable-next-line no-control-regex -- URL 检查前统一去除控制字符。
    .replace(/[\u0000-\u001f\u007f\s]+/g, '')
    .toLowerCase()
  return (
    val.startsWith('javascript:') ||
    val.startsWith('vbscript:') ||
    val.startsWith('data:text/html') ||
    val.startsWith('data:image/svg+xml')
  )
}

/**
 * 白名单式 HTML 消毒：移除可执行标签、内联事件处理器及危险协议链接，
 * 供 v-html 渲染点统一调用以阻断 XSS。
 */
export function sanitizeHtml(html) {
  const raw = String(html || '')
  if (!raw) return ''
  if (typeof DOMParser === 'undefined') {
    return raw.replace(/<script[\s\S]*?<\/script>/gi, '')
  }
  const doc = new DOMParser().parseFromString(raw, 'text/html')
  const walk = (root) => {
    const children = Array.from(root.childNodes || [])
    for (const node of children) {
      if (node.nodeType === 1) {
        const tag = String(node.tagName || '').toLowerCase()
        if (FORBIDDEN_TAGS.has(tag)) {
          node.remove()
          continue
        }
        for (const attr of Array.from(node.attributes || [])) {
          const name = String(attr.name || '').toLowerCase()
          if (name.startsWith('on') || (URL_ATTRS.has(name) && isUnsafeUrl(attr.value))) {
            node.removeAttribute(attr.name)
          }
        }
        walk(node)
      }
    }
  }
  walk(doc.body)
  return doc.body.innerHTML
}
