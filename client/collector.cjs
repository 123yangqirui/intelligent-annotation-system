const {parse} = require('parse5')
const excluded = new Set(['script', 'style', 'noscript', 'nav', 'footer', 'template'])

function bodyText(html) {
  const root = parse(html).childNodes.find(node => node.tagName === 'html')
  const body = root?.childNodes.find(node => node.tagName === 'body')
  const stack = body ? [body] : []
  const parts = []
  while (stack.length) {
    const node = stack.pop()
    if (excluded.has(node.tagName)) continue
    if (node.nodeName === '#text') parts.push(node.value)
    const children = node.childNodes || []
    for (let i = children.length - 1; i >= 0; i--) stack.push(children[i])
  }
  return parts.join('').replace(/\s+/g, ' ').trim()
}
function httpUrl(value) {
  const url = new URL(value)
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) throw new Error('仅支持不含凭证的 HTTP/HTTPS 地址')
  return url.toString().replace(/\/$/, '')
}
function payload(binary, kind, source) {
  if (kind === 'image') return {data: binary, name: 'collected.png'}
  if (kind !== 'text') throw new Error('未知采集类型')
  const text = bodyText(binary.toString('utf8'))
  if (!text) throw new Error('没有提取到文本，请选择可直接访问的静态页面')
  return {data: Buffer.from(JSON.stringify({text, source_url: source}) + '\n'), name: 'collected.jsonl'}
}
async function collect(value, kind, fetchSource = fetch) {
  const source = httpUrl(value)
  const response = await fetchSource(source, {redirect: 'error', signal: AbortSignal.timeout(30000)})
  if (!response.ok) throw new Error('来源请求失败：' + response.status)
  const chunks = []; let size = 0
  for await (const chunk of response.body) {
    size += chunk.byteLength
    if (size > 20 * 1024 * 1024) throw new Error('资料超过 20 MB')
    chunks.push(chunk)
  }
  return {...payload(Buffer.concat(chunks), kind, source), source}
}
module.exports = {httpUrl, payload, collect}
