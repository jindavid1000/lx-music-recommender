#!/usr/bin/env node
/**
 * lxrec 无头音源解析主机（不依赖洛雪 Electron 桌面进程）。
 *
 * 加载洛雪桌面版同款「自定义音源脚本」（默认读取 LX 的 LxDatas/user_api.json 中第一个脚本，
 * 自动解压 gz_ 压缩格式），在 Node 中提供 globalThis.lx shim（request/on/send/utils），
 * 暴露内部 HTTP 接口：
 *   GET /health
 *   GET /search?source=kw&keyword=晴天&limit=20
 *   GET /resolve?source=kw&name=晴天&singer=周杰伦&quality=320k   （source 可省略，自动跨源）
 * 仅监听 127.0.0.1（内部服务），音频 URL 由 lxrec 后端代理转发给浏览器。
 */
import http from 'node:http'
import https from 'node:https'
import fs from 'node:fs'
import path from 'node:path'
import zlib from 'node:zlib'
import crypto from 'node:crypto'
import vm from 'node:vm'

function arg(name, def) {
  const i = process.argv.indexOf('--' + name)
  if (i >= 0 && i + 1 < process.argv.length) return process.argv[i + 1]
  return def
}
const HOST = arg('host', process.env.LXREC_SOURCE_HOST || '127.0.0.1')
const PORT = parseInt(arg('port', process.env.LXREC_SOURCE_PORT || '23350'), 10)
const SCRIPT_JSON = arg('script-json', process.env.LXREC_SOURCE_SCRIPT_JSON || '')
const SCRIPT_FILE = arg('script', process.env.LXREC_SOURCE_SCRIPT || '')
const API_ID = arg('api-id', process.env.LXREC_SOURCE_API_ID || '')

function defaultScriptJson() {
  const home = process.env.HOME || ''
  return path.join(home, 'Library', 'Application Support', 'lx-music-desktop', 'LxDatas', 'user_api.json')
}

function loadScriptInfo() {
  if (SCRIPT_FILE) {
    return { name: path.basename(SCRIPT_FILE), version: 'file', script: fs.readFileSync(SCRIPT_FILE, 'utf8') }
  }
  const jf = SCRIPT_JSON || defaultScriptJson()
  if (!fs.existsSync(jf)) throw new Error(`找不到自定义音源脚本配置：${jf}`)
  const data = JSON.parse(fs.readFileSync(jf, 'utf8'))
  const list = Array.isArray(data.userApis) ? data.userApis : []
  const chosen = API_ID ? list.find(x => x.id === API_ID) : list[0]
  if (!chosen) throw new Error(API_ID ? `user_api.json 中找不到脚本 ${API_ID}` : 'user_api.json 中没有自定义音源脚本')
  let script = String(chosen.script || '')
  if (script.startsWith('gz_')) script = zlib.inflateSync(Buffer.from(script.slice(3), 'base64')).toString('utf8')
  return { name: chosen.name || 'custom', version: chosen.version || '', author: chosen.author || '',
           description: chosen.description || '', id: chosen.id || '', script }
}

// ---- globalThis.lx shim（对齐洛雪 renderer preload.js 的外部行为）----
const EVENT_NAMES = { request: 'request', inited: 'inited', updateAlert: 'updateAlert' }
const lens = { request: null, inited: null }
const hostState = { sources: {}, inited: false, name: '', version: '', scriptInfo: null }

function lxRequest(url, opts = {}, callback) {
  let u
  try { u = new URL(url) } catch (e) { callback(e, null, null); return () => {} }
  const lib = u.protocol === 'https:' ? https : http
  const method = String(opts.method || 'GET').toUpperCase()
  const headers = { ...(opts.headers || {}) }
  let body = null
  if (opts.form) {
    body = new URLSearchParams(opts.form).toString()
    headers['Content-Type'] = headers['Content-Type'] || 'application/x-www-form-urlencoded'
  } else if (opts.body !== undefined && opts.body !== null && opts.body !== '') {
    if (typeof opts.body === 'string' || Buffer.isBuffer(opts.body)) body = opts.body
    else { body = JSON.stringify(opts.body); headers['Content-Type'] = headers['Content-Type'] || 'application/json' }
  }
  if (!headers['User-Agent']) headers['User-Agent'] = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36'
  const timeout = typeof opts.timeout === 'number' && opts.timeout > 0 ? Math.min(opts.timeout, 60000) : 60000
  const req = lib.request(u, { method, headers, timeout }, res => {
    const chunks = []
    res.on('data', c => chunks.push(c))
    res.on('end', () => {
      const raw = Buffer.concat(chunks)
      const text = raw.toString('utf8')
      let parsed = text
      try { parsed = JSON.parse(text) } catch {}
      const resp = { statusCode: res.statusCode, statusMessage: res.statusMessage, headers: res.headers,
                     bytes: raw.length, raw, body: parsed }
      try { callback.call(null, null, resp, parsed) } catch (e) { console.error('[source-host] callback error:', e && e.message) }
    })
  })
  req.on('timeout', () => req.destroy(new Error('request timeout')))
  req.on('error', err => { try { callback(err, null, null) } catch {} })
  if (body !== null) req.write(body)
  req.end()
  return () => { try { req.destroy() } catch {} }
}

const lx = {
  EVENT_NAMES,
  request: lxRequest,
  send(eventName, data) {
    return new Promise((resolve, reject) => {
      if (eventName === EVENT_NAMES.inited) {
        hostState.inited = true
        hostState.sources = (data && data.sources) || {}
        resolve()
      } else if (eventName === EVENT_NAMES.updateAlert) {
        resolve()
      } else reject(new Error('The event is not supported: ' + eventName))
    })
  },
  on(eventName, handler) {
    if (eventName === EVENT_NAMES.request) { lens.request = handler; return Promise.resolve() }
    return Promise.reject(new Error('The event is not supported: ' + eventName))
  },
  utils: {
    crypto: {
      aesEncrypt(buffer, mode, key, iv) {
        const cipher = crypto.createCipheriv(mode, key, iv)
        return Buffer.concat([cipher.update(buffer), cipher.final()])
      },
      rsaEncrypt(buffer, key) {
        buffer = Buffer.concat([Buffer.alloc(128 - buffer.length), buffer])
        return crypto.publicEncrypt({ key, padding: crypto.constants.RSA_NO_PADDING }, buffer)
      },
      randomBytes(size) { return crypto.randomBytes(size) },
      md5(str) { return crypto.createHash('md5').update(str).digest('hex') },
    },
    buffer: {
      from(...args) { return Buffer.from(...args) },
      bufToString(buf, format) { return Buffer.from(buf, 'binary').toString(format) },
    },
    zlib: {
      inflate(buf) { return new Promise((res, rej) => zlib.inflate(buf, (e, d) => e ? rej(new Error(e.message)) : res(d))) },
      deflate(data) { return new Promise((res, rej) => zlib.deflate(data, (e, d) => e ? rej(new Error(e.message)) : res(d))) },
    },
  },
  currentScriptInfo: {},
  version: '2.0.0',
  env: 'desktop',
}

function loadSource() {
  const info = loadScriptInfo()
  hostState.name = info.name
  hostState.version = info.version
  hostState.scriptInfo = info
  lx.currentScriptInfo = { name: info.name, description: info.description || '', version: info.version,
                           author: info.author || '', homepage: '', rawScript: info.script }
  globalThis.lx = lx
  // 脚本是浏览器渲染进程代码，没有 import/export；用 vm 在当前上下文执行以便 const/function 正常声明
  const context = vm.createContext({ ...globalThis, lx, console, setTimeout, clearTimeout, Buffer, URL, URLSearchParams,
                                     process, global: globalThis })
  // 让脚本里的 globalThis 指向本 context
  context.globalThis = context
  context.lx = lx
  vm.runInContext(info.script, context, { filename: `lx-user-api:${info.name}.js`, timeout: 10000 })
  if (!hostState.inited || !lens.request) throw new Error('自定义音源脚本未完成初始化（缺少 inited / request 事件）')
  return info
}

function classifyError(err) {
  return String((err && err.message) || err || '未知错误')
}

const SOURCE_PRIORITY = ['kw', 'wy', 'mg', 'qs', 'tx', 'kg']

function hasAction(source, action) {
  const s = hostState.sources[source]
  return !!(s && Array.isArray(s.actions) && s.actions.includes(action))
}

function normalizeItem(it, source) {
  if (!it || typeof it !== 'object') return null
  const src = it.source || source
  const id = it.id !== undefined && it.id !== null ? String(it.id) : String(it.songmid || it.rid || '')
  return {
    name: String(it.name || ''),
    singer: String(it.singer || ''),
    albumName: String(it.albumName || it.album || ''),
    id,
    songmid: id,
    source: src,
    interval: it.interval || '',
    img: it.img || (it.meta && it.meta.picture) || '',
    meta: it.meta || {},
    raw: it,
  }
}

function normText(s) {
  return String(s || '').toLowerCase().replace(/[\s\(\)（）\[\]【】·,，.。!！?？:：;；/\\|\-'"“”‘’]/g, '')
}

function matchItem(items, name, singer) {
  const n = normText(name)
  const sg = normText(singer)
  for (const it of items) {
    const a = normText(it.name)
    if (!a || !n || (!a.includes(n) && !n.includes(a))) continue
    if (sg) {
      const b = normText(it.singer)
      if (b && !b.includes(sg) && !sg.includes(b)) continue
    }
    return it
  }
  return items[0] || null
}

async function callSearch(source, keyword, limit) {
  if (!hasAction(source, 'search')) throw new Error(`音源 ${source} 不支持搜索`)
  const res = await lens.request({ source, action: 'search', info: { keyword: String(keyword || ''), limit: Number(limit) || 20 } })
  const items = Array.isArray(res) ? res : []
  return items.map(it => normalizeItem(it, source)).filter(Boolean)
}

async function callMusicUrl(source, musicInfo, quality) {
  if (!hasAction(source, 'musicUrl')) throw new Error(`音源 ${source} 不支持解析 URL`)
  const res = await lens.request({ source, action: 'musicUrl', info: { type: quality || '320k', musicInfo } })
  const url = typeof res === 'string' ? res : (res && (res.url || res.data?.url))
  if (typeof url !== 'string' || !/^https?:\/\//.test(url)) throw new Error('解析返回的不是有效 http(s) URL')
  return url
}

async function resolveForSource(source, { name, singer, albumName, id, meta, quality, item }) {
  let mi = item ? { ...item.raw, ...item } : { name, singer, albumName, album: albumName, id, songmid: id, source, meta: meta || {} }
  if (!mi.meta || typeof mi.meta !== 'object') mi.meta = {}
  if (mi.id && !mi.songmid) mi.songmid = mi.id
  // 有 ID 直接解析；失败或没 ID 时用搜索兜底（自定义音源支持 search 时）
  if (mi.id || mi.meta) {
    try {
      const url = await callMusicUrl(source, mi, quality)
      return { url, item: item || normalizeItem(mi, source) }
    } catch (e) {
      if (!hasAction(source, 'search')) throw e
    }
  }
  if (hasAction(source, 'search')) {
    const keyword = [name, singer].filter(Boolean).join(' ')
    const items = await callSearch(source, keyword, 6)
    const matched = matchItem(items, name, singer)
    if (!matched) throw new Error(`搜索无结果：${keyword}`)
    const url = await callMusicUrl(source, { ...matched.raw, ...matched, source }, quality)
    return { url, item: matched }
  }
  throw new Error(`音源 ${source} 无法解析：缺少 ID 且不支持搜索`)
}

async function resolveAny(opts) {
  const sources = SOURCE_PRIORITY.filter(s => hasAction(s, 'musicUrl'))
  const errors = []
  for (const source of sources) {
    if (opts.preferred && opts.preferred !== source) continue
    if (!opts.preferred && !hasAction(source, 'search') && !opts.id && !opts.meta) continue
    try {
      if (!hasAction(source, 'search') && !(opts.preferred === source && (opts.id || opts.meta))) continue
      const r = await resolveForSource(source, { ...opts, item: opts.preferred === source ? opts.item : undefined })
      return { ...r, source }
    } catch (e) {
      errors.push(`${source}: ${classifyError(e)}`)
    }
  }
  throw new Error(errors.length ? errors.join('; ') : '没有可用音源')
}

function sendJson(res, code, obj) {
  const raw = Buffer.from(JSON.stringify(obj), 'utf8')
  res.writeHead(code, { 'Content-Type': 'application/json; charset=utf-8', 'Content-Length': raw.length })
  res.end(raw)
}

async function handle(req, res) {
  const url = new URL(req.url, `http://${req.headers.host || '127.0.0.1'}`)
  const q = Object.fromEntries(url.searchParams.entries())
  try {
    if (url.pathname === '/health') {
      return sendJson(res, 200, { ok: true, port: PORT, script: hostState.name, version: hostState.version,
                                  inited: hostState.inited, sources: hostState.sources })
    }
    if (url.pathname === '/search') {
      const keyword = String(q.q || q.keyword || '').trim()
      if (!keyword) return sendJson(res, 400, { ok: false, error: '缺少搜索关键词 q' })
      const limit = Math.max(1, Math.min(parseInt(q.limit || '20', 10) || 20, 30))
      if (q.source) {
        const items = await callSearch(q.source, keyword, limit)
        return sendJson(res, 200, { ok: true, source: q.source, items })
      }
      const errors = []
      for (const source of SOURCE_PRIORITY) {
        if (!hasAction(source, 'search')) continue
        try {
          const items = await callSearch(source, keyword, limit)
          if (items.length) return sendJson(res, 200, { ok: true, source, items, errors })
          errors.push(`${source}: 无结果`)
        } catch (e) { errors.push(`${source}: ${classifyError(e)}`) }
      }
      return sendJson(res, 404, { ok: false, error: '所有可搜索音源均无结果：' + errors.join('; '), errors })
    }
    if (url.pathname === '/resolve') {
      const name = String(q.name || '').trim()
      const singer = String(q.singer || '').trim()
      if (!name && !q.id) return sendJson(res, 400, { ok: false, error: '缺少歌名 name 或 ID' })
      let meta = {}
      if (q.meta) { try { meta = JSON.parse(q.meta) } catch {} }
      let item = null
      if (q.item) { try { item = JSON.parse(q.item) } catch {} }
      const opts = { name, singer, albumName: String(q.albumName || q.album || ''), id: q.id || (item && item.id) || '',
                     meta, quality: String(q.quality || '320k'), preferred: q.source || '', item }
      if (opts.preferred && !hasAction(opts.preferred, 'musicUrl')) {
        return sendJson(res, 400, { ok: false, error: `音源 ${opts.preferred} 不支持 musicUrl` })
      }
      const out = await resolveAny(opts)
      return sendJson(res, 200, { ok: true, url: out.url, source: out.source, item: out.item })
    }
    if (url.pathname === '/sources') {
      return sendJson(res, 200, { ok: true, sources: hostState.sources, priority: SOURCE_PRIORITY })
    }
    return sendJson(res, 404, { ok: false, error: 'not found' })
  } catch (e) {
    return sendJson(res, 500, { ok: false, error: classifyError(e) })
  }
}

try {
  const info = loadSource()
  const server = http.createServer((req, res) => { handle(req, res).catch(e => sendJson(res, 500, { ok: false, error: classifyError(e) })) })
  server.listen(PORT, HOST, () => {
    console.log(`[lx-source-host] 已加载音源脚本「${info.name}」 v${info.version}，监听 http://${HOST}:${PORT}，可用音源：${Object.keys(hostState.sources).join(',')}`)
  })
  server.on('error', e => { console.error('[lx-source-host] listen error:', e.message); process.exit(1) })
} catch (e) {
  console.error('[lx-source-host] 启动失败:', e && e.stack || e)
  process.exit(1)
}
