// LLM relay: an OpenAI-compatible endpoint on loopback that every user's dsh
// talks to. It authenticates the caller by their per-user relay key, swaps in
// the real upstream key, and streams the upstream response back.
//
// /v1/* goes to the [llm] service, when configured. /codex/v1/responses, when [codex] is
// configured, goes to the Codex backend as the shared ChatGPT sign-in (codex.ts), and so
// does /codex/v1/images/generations, whenever there is a sign-in (images.ts).
// /deepseek/v1/tools/{search,fetch}, when [deepseek] is configured, go to DeepSeek's
// Search and Fetch APIs with the site's key; nothing else of DeepSeek's API is reachable.

import { request as httpRequest, type IncomingMessage, type OutgoingHttpHeaders, type ServerResponse } from 'node:http'
import { request as httpsRequest } from 'node:https'
import { adaptRequest, CodexError, CodexEvents, codexHeaders, type CodexAuth, type CodexCredential } from './codex.ts'
import { imageRequest, imageResponse } from './images.ts'
import type { Logger } from './log.ts'
import { forwardHeaders } from './proxy.ts'
import type { StateSource } from './state.ts'

/** Map `/v1/<rest>` onto the upstream base URL (which itself usually ends in /v1). */
export function upstreamUrl(base: string, incomingPath: string): URL | undefined {
  if (incomingPath !== '/v1' && !incomingPath.startsWith('/v1/') && !incomingPath.startsWith('/v1?')) return undefined
  const upstream = new URL(base)
  const rest = incomingPath.slice(3)
  const queryAt = rest.indexOf('?')
  const restPath = queryAt === -1 ? rest : rest.slice(0, queryAt)
  upstream.pathname = upstream.pathname.replace(/\/+$/, '') + restPath
  upstream.search = queryAt === -1 ? '' : rest.slice(queryAt)
  return upstream
}

function callerKey(req: IncomingMessage): string | undefined {
  const auth = req.headers.authorization
  if (auth !== undefined) {
    const m = /^Bearer\s+(.+)$/i.exec(auth)
    if (m) return m[1].trim()
  }
  const apiKey = req.headers['x-api-key']
  return typeof apiKey === 'string' ? apiKey.trim() : undefined
}

function jsonError(res: ServerResponse, status: number, message: string, type: string): void {
  const body = JSON.stringify({ error: { message, type } })
  res.writeHead(status, { 'content-type': 'application/json', 'content-length': Buffer.byteLength(body) })
  res.end(body)
}

const CODEX_PREFIX = '/codex'
/** What the Codex route serves: dsh's Responses requests, and images (images.ts). */
const CODEX_ROUTES: Record<string, 'responses' | 'images'> = {
  [`${CODEX_PREFIX}/v1/responses`]: 'responses',
  [`${CODEX_PREFIX}/v1/images/generations`]: 'images',
}
const DEEPSEEK_TOOLS = new Set(['/deepseek/v1/tools/search', '/deepseek/v1/tools/fetch'])
/** The largest request body the Codex route buffers (to rewrite it): images make them big. */
const MAX_CODEX_BODY = 64 * 1024 * 1024

function readBody(req: IncomingMessage, limit: number): Promise<Buffer | undefined> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = []
    let size = 0
    req.on('data', (chunk: Buffer) => {
      size += chunk.length
      if (size <= limit) chunks.push(chunk)
    })
    req.on('end', () => resolve(size <= limit ? Buffer.concat(chunks) : undefined))
    req.on('error', reject)
  })
}

/** The message in a backend's JSON error body, or the start of the body. */
function backendMessage(text: string): string {
  try {
    const parsed = JSON.parse(text) as { error?: { message?: unknown }; detail?: unknown }
    const message = parsed.error?.message ?? parsed.detail
    if (typeof message === 'string' && message) return message
  } catch {
    // not JSON
  }
  return text.slice(0, 500)
}

function send(url: URL, method: string, headers: OutgoingHttpHeaders, body: Buffer): Promise<IncomingMessage> {
  return new Promise((resolve, reject) => {
    const upstreamReq = (url.protocol === 'https:' ? httpsRequest : httpRequest)(url, { method, headers }, resolve)
    upstreamReq.on('error', reject)
    upstreamReq.end(body)
  })
}

export class Relay {
  readonly state: StateSource
  readonly codex: CodexAuth
  readonly log: Logger

  constructor(state: StateSource, codex: CodexAuth, log: Logger) {
    this.state = state
    this.codex = codex
    this.log = log
  }

  handle(req: IncomingMessage, res: ServerResponse): void {
    const started = Date.now()
    const { relay } = this.state.current
    const key = callerKey(req)
    const user = key === undefined ? undefined : this.state.userForKey(key)
    if (user === undefined) {
      req.resume()
      return jsonError(res, 401, 'invalid or missing mu-dsh relay key', 'invalid_request_error')
    }
    const path = req.url ?? '/'
    if (path === CODEX_PREFIX || path.startsWith(`${CODEX_PREFIX}/`) || path.startsWith(`${CODEX_PREFIX}?`)) {
      this.#codex(req, res, user, started).catch((error: unknown) => {
        this.log.error(`relay: user=${user} ${req.method} ${req.url} -> ${String(error)}`)
        if (res.headersSent) res.destroy()
        else jsonError(res, 502, `relay error: ${String(error)}`, 'upstream_error')
      })
      return
    }
    if (path === '/deepseek' || path.startsWith('/deepseek/') || path.startsWith('/deepseek?')) {
      const tool = path.split('?')[0]
      if (!relay.deepseek || !DEEPSEEK_TOOLS.has(tool) || req.method !== 'POST') {
        req.resume()
        const message = relay.deepseek
          ? 'the DeepSeek route serves only POST /deepseek/v1/tools/search and /deepseek/v1/tools/fetch'
          : 'this mu-dsh has no [deepseek] web search'
        return jsonError(res, 404, message, 'invalid_request_error')
      }
      const target = new URL(`${relay.deepseek.upstream.replace(/\/+$/, '')}/${tool.slice(tool.lastIndexOf('/') + 1)}`)
      return this.#pass(req, res, user, started, target, relay.deepseek.api_key)
    }
    if (relay.upstream === null) {
      req.resume()
      return jsonError(res, 404, 'this mu-dsh has no [llm] inference service; use the ChatGPT (Codex) models', 'invalid_request_error')
    }
    const target = upstreamUrl(relay.upstream, path)
    if (target === undefined) {
      req.resume()
      return jsonError(res, 404, 'the relay only serves /v1/*', 'invalid_request_error')
    }
    this.#pass(req, res, user, started, target, relay.api_key)
  }

  /** Stream the request to `target` with the site's key in place of the caller's, and the answer back. */
  #pass(req: IncomingMessage, res: ServerResponse, user: string, started: number, target: URL, apiKey: string): void {
    const headers = forwardHeaders(req.headers)
    delete headers.authorization
    delete headers['x-api-key']
    delete headers.host
    if (apiKey) headers.authorization = `Bearer ${apiKey}`

    const send = target.protocol === 'https:' ? httpsRequest : httpRequest
    const upstreamReq = send(target, { method: req.method, headers }, (upstream) => {
      res.writeHead(upstream.statusCode ?? 502, upstream.statusMessage, forwardHeaders(upstream.headers))
      upstream.pipe(res)
      upstream.on('error', () => res.destroy())
      res.on('finish', () => {
        this.log.info(`relay: user=${user} ${req.method} ${req.url} -> ${upstream.statusCode} ${Date.now() - started}ms`)
      })
    })
    upstreamReq.on('error', (error) => {
      this.log.error(`relay: user=${user} ${req.method} ${req.url} -> upstream error: ${error.message}`)
      if (res.headersSent) res.destroy()
      else jsonError(res, 502, `upstream unreachable: ${error.message}`, 'upstream_error')
    })
    res.on('close', () => {
      if (!res.writableFinished) upstreamReq.destroy()
    })
    req.pipe(upstreamReq)
  }

  async #codex(req: IncomingMessage, res: ServerResponse, user: string, started: number): Promise<void> {
    const codex = this.state.current.relay.codex
    const path = (req.url ?? '/').split('?')[0]
    const route = req.method === 'POST' ? CODEX_ROUTES[path] : undefined
    if (!codex || route === undefined) {
      req.resume()
      const message = codex ? `the Codex route serves only POST ${Object.keys(CODEX_ROUTES).join(' and ')}` : 'this mu-dsh shares no ChatGPT sign-in'
      return jsonError(res, 404, message, 'invalid_request_error')
    }
    const model = codex.image_model
    if (route === 'responses' ? codex.responses === false : !model) {
      req.resume()
      const message = route === 'responses' ? 'this mu-dsh offers no Codex models ([codex] is not configured)' : 'this mu-dsh cannot generate images'
      return jsonError(res, 404, message, 'invalid_request_error')
    }
    const encoding = req.headers['content-encoding']
    if (encoding !== undefined && encoding !== 'identity') {
      req.resume()
      return jsonError(res, 415, `the Codex route takes uncompressed bodies, not ${encoding}`, 'invalid_request_error')
    }
    const raw = await readBody(req, MAX_CODEX_BODY)
    if (raw === undefined) return jsonError(res, 413, 'request body too large', 'invalid_request_error')
    let body: Buffer
    try {
      const parsed = JSON.parse(raw.toString('utf8')) as unknown
      if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) throw new Error('not a JSON object')
      const request = route === 'images' ? imageRequest(model as string, parsed as Record<string, unknown>) : (parsed as Record<string, unknown>)
      adaptRequest(request)
      body = Buffer.from(JSON.stringify(request))
    } catch (error) {
      const status = error instanceof CodexError ? error.status : 400
      return jsonError(res, status, error instanceof CodexError ? error.message : `invalid JSON body: ${String(error)}`, 'invalid_request_error')
    }

    const upstream = await this.#toCodex(codex.upstream, req, res, user, body)
    if (upstream === undefined) return
    const status = upstream.statusCode ?? 502
    // The backend may send its event stream with no content type at all.
    const type = upstream.headers['content-type']
    const streaming = status < 300 && (type === undefined || type.startsWith('text/event-stream'))
    const logged = (shown: number) => () => {
      this.log.info(`relay: user=${user} ${req.method} ${req.url} -> codex ${shown} ${Date.now() - started}ms`)
    }
    if (route === 'images') return this.#image(upstream, streaming, res, logged)
    const headers = forwardHeaders(upstream.headers)
    if (streaming) delete headers['content-length']
    res.writeHead(status, upstream.statusMessage, headers)
    const out = streaming ? upstream.pipe(new CodexEvents()) : upstream
    out.pipe(res)
    upstream.on('error', () => res.destroy())
    res.on('finish', logged(status))
  }

  /**
   * Send `body` to the Codex backend as the shared sign-in, renewing it once if
   * refused. Undefined when the caller has gone or already has its error.
   */
  async #toCodex(base: string, req: IncomingMessage, res: ServerResponse, user: string, body: Buffer): Promise<IncomingMessage | undefined> {
    const target = new URL(`${base.replace(/\/+$/, '')}/codex/responses`)
    const passed = forwardHeaders(req.headers)
    for (const name of ['authorization', 'x-api-key', 'host', 'content-length', 'content-encoding', 'accept-encoding']) delete passed[name]
    let upstream: IncomingMessage | undefined
    let gone = false
    // A caller gone before the answer must not leave a generation running upstream.
    res.on('close', () => {
      if (res.writableFinished) return
      gone = true
      upstream?.destroy()
    })
    const attempt = async (credential: CodexCredential) => {
      upstream = await send(target, 'POST', { ...passed, ...codexHeaders(credential, body.length) }, body)
      if (gone) upstream.destroy()
      return upstream
    }
    try {
      const credential = await this.codex.credential()
      upstream = await attempt(credential)
      if (upstream.statusCode === 401) {
        // Revoked early, or refreshed elsewhere: renew once and try again.
        upstream.resume()
        upstream = await attempt(await this.codex.renew(credential))
      }
    } catch (error) {
      if (!(error instanceof CodexError)) throw error
      this.log.error(`relay: user=${user} codex -> ${error.message}`)
      jsonError(res, error.status, error.message, 'upstream_error')
      return undefined
    }
    return gone ? undefined : upstream
  }

  /** Collect the backend's answer to an image request and reply in the Images API's shape. */
  async #image(upstream: IncomingMessage, streaming: boolean, res: ServerResponse, logged: (status: number) => () => void): Promise<void> {
    const chunks: Buffer[] = []
    for await (const chunk of upstream) chunks.push(chunk as Buffer)
    const text = Buffer.concat(chunks).toString('utf8')
    let status = 200
    let answer: Record<string, unknown>
    try {
      if (!streaming) {
        const code = upstream.statusCode ?? 502
        throw new CodexError(code >= 300 ? code : 502, `the Codex backend refused: ${backendMessage(text)}`)
      }
      answer = imageResponse(text)
    } catch (error) {
      if (!(error instanceof CodexError)) throw error
      status = error.status
      answer = { error: { message: error.message, type: status < 500 ? 'invalid_request_error' : 'upstream_error' } }
    }
    const out = JSON.stringify(answer)
    res.on('finish', logged(status))
    res.writeHead(status, { 'content-type': 'application/json', 'content-length': Buffer.byteLength(out) })
    res.end(out)
  }
}
