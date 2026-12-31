import assert from 'node:assert/strict'
import { execFile } from 'node:child_process'
import { chmodSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { createServer, request, type IncomingHttpHeaders, type Server } from 'node:http'
import type { AddressInfo } from 'node:net'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { Readable } from 'node:stream'
import { after, before, beforeEach, describe, it } from 'node:test'
import { createApp } from '../src/app.ts'
import { adaptEvent, adaptRequest, CodexEvents, credentialFromTokens, parseCredential, type CodexCredential } from '../src/codex.ts'
import type { Logger } from '../src/log.ts'
import { MemoryState, type GatewayState } from '../src/state.ts'

/** An unsigned JWT carrying the claims the Codex sign-in reads. */
function jwt(accountId: string, serial: number, email = 'team@example.com'): string {
  const part = (v: object) => Buffer.from(JSON.stringify(v)).toString('base64url')
  return `${part({ alg: 'none' })}.${part({
    'https://api.openai.com/auth': { chatgpt_account_id: accountId, chatgpt_plan_type: 'pro' },
    'https://api.openai.com/profile': { email },
    serial,
  })}.sig`
}

describe('codex request and stream', () => {
  it('makes a Responses body one Codex takes', () => {
    const body: Record<string, unknown> = {
      model: 'gpt-6.2-sol',
      stream: true,
      store: true,
      reasoning: { effort: 'xhigh', summary: 'auto' },
      prompt_cache_retention: '24h',
      prompt_cache_options: { ttl: '30m' },
      max_output_tokens: 128000,
    }
    adaptRequest(body)
    assert.deepEqual(body, {
      model: 'gpt-6.2-sol',
      stream: true,
      store: false,
      reasoning: { effort: 'xhigh', summary: 'auto' },
      include: ['reasoning.encrypted_content'],
      max_output_tokens: 128000,
    })
    const already = { stream: true, include: ['reasoning.encrypted_content', 'x'] }
    adaptRequest(already)
    assert.deepEqual(already.include, ['reasoning.encrypted_content', 'x'])
    assert.throws(() => adaptRequest({ stream: false }), /only streams/)
  })

  it('turns Codex terminal events into Responses ones and passes the rest', () => {
    const done = adaptEvent('event: response.done\ndata: {"type":"response.done","response":{"id":"r","status":"done-ish"}}')
    assert.equal(done, 'event: response.completed\ndata: {"type":"response.completed","response":{"id":"r"}}')
    const completed = 'event: response.completed\ndata: {"type":"response.completed","response":{"status":"completed"}}'
    assert.equal(adaptEvent(completed), completed)
    const delta = 'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"response.done"}'
    assert.equal(adaptEvent(delta), delta)
    assert.equal(adaptEvent(': keep-alive'), ': keep-alive')
  })

  it('rewrites events split anywhere across chunks', async () => {
    const stream =
      'event: response.output_text.delta\r\ndata: {"type":"response.output_text.delta","delta":"héllo"}\r\n\r\n' +
      'data: {"type":"response.done","response":{"status":"completed"}}\n\n'
    const bytes = Buffer.from(stream)
    for (let cut = 1; cut < bytes.length; cut += 7) {
      let out = ''
      for await (const chunk of Readable.from([bytes.subarray(0, cut), bytes.subarray(cut)], { objectMode: false }).pipe(new CodexEvents())) {
        out += String(chunk)
      }
      assert.equal(
        out,
        'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"héllo"}\n\n' +
          'event: response.completed\ndata: {"type":"response.completed","response":{"status":"completed"}}\n\n',
        `cut at ${cut}`,
      )
    }
  })

  it('reads token answers and credential files', () => {
    const credential = credentialFromTokens({ access_token: jwt('acct-1', 1), refresh_token: 'r1', expires_in: 60 }, 1000)
    assert.deepEqual(credential, { type: 'oauth', access: jwt('acct-1', 1), refresh: 'r1', expires: 61_000, accountId: 'acct-1' })
    assert.deepEqual(parseCredential(JSON.stringify(credential)), credential)
    assert.throws(() => credentialFromTokens({ access_token: 'x.e30.y', refresh_token: 'r', expires_in: 1 }), /no ChatGPT account/)
    assert.throws(() => parseCredential('{"type":"oauth"}'), /not a ChatGPT sign-in/)
  })
})

// --- the relay's /codex/v1 route against stand-ins for the Codex backend and OpenAI's token endpoint ---

interface Seen {
  path?: string
  headers: IncomingHttpHeaders
  body: Record<string, unknown>
}

function listen(server: Server): Promise<number> {
  return new Promise((resolve) => server.listen(0, '127.0.0.1', () => resolve((server.address() as AddressInfo).port)))
}

function call(port: number, path: string, body: unknown, key = 'key-alice', method = 'POST'): Promise<{ status: number; body: string }> {
  return new Promise((resolve, reject) => {
    const req = request({ host: '127.0.0.1', port, method, path, headers: { authorization: `Bearer ${key}`, 'content-type': 'application/json' } }, (res) => {
      let data = ''
      res.setEncoding('utf8')
      res.on('data', (c: string) => (data += c))
      res.on('end', () => resolve({ status: res.statusCode ?? 0, body: data }))
    })
    req.on('error', reject)
    req.end(body === undefined ? undefined : JSON.stringify(body))
  })
}

function readJson(req: import('node:http').IncomingMessage): Promise<string> {
  return new Promise((resolve) => {
    let data = ''
    req.setEncoding('utf8')
    req.on('data', (c: string) => (data += c))
    req.on('end', () => resolve(data))
  })
}

/** The backend's stream for an image request; the prompt picks the outcome. */
function drawImage(res: import('node:http').ServerResponse, prompt: string): void {
  const event = (data: unknown) => `event: ${(data as { type: string }).type}\ndata: ${JSON.stringify(data)}\n\n`
  if (prompt === 'reject') {
    res.writeHead(400, { 'content-type': 'application/json' })
    res.end('{"detail":"Unsupported parameter: size"}')
    return
  }
  res.writeHead(200) // like the real backend's stream: no content type at all
  res.write(event({ type: 'response.created', response: { id: 'r2' } }))
  if (prompt === 'refuse') {
    res.end(event({ type: 'response.failed', response: { id: 'r2', error: { code: 'moderation_blocked', message: 'blocked by policy' } } }))
    return
  }
  if (prompt !== 'chat') {
    const item = { type: 'image_generation_call', id: 'ig_1', status: 'completed', revised_prompt: `${prompt}, revised`, size: '1024x1024', quality: 'medium', background: 'opaque', output_format: 'png', result: Buffer.from('PNGDATA').toString('base64') }
    res.write(event({ type: 'response.output_item.done', output_index: 0, item }))
  }
  res.write(event({ type: 'response.output_text.done', text: 'Here is a thought instead.' }))
  res.end(event({ type: 'response.completed', response: { id: 'r2', status: 'completed', tool_usage: { image_gen: { total_tokens: 611 } } } }))
}

describe('codex relay', () => {
  const servers: Server[] = []
  const dir = mkdtempSync(join(tmpdir(), 'mu-dsh-codex-'))
  const credentials = join(dir, 'codex.json')
  const lines: string[] = []
  const log: Logger = { info: (m) => lines.push(m), error: (m) => lines.push(m) }
  const seen: Seen[] = []
  const refreshes: string[] = []
  /** Access tokens the fake backend refuses with 401. */
  const revoked = new Set<string>()
  let refreshStatus = 200
  let serial = 0
  let relayPort = 0
  let memory: MemoryState

  const request0 = { model: 'gpt-6.2-sol', stream: true, input: [], reasoning: { effort: 'xhigh', summary: 'auto' } }

  /** A new sign-in; like real ones, each has its own refresh token. */
  function signIn(expires: number, refresh?: string): CodexCredential {
    const n = serial++
    const credential: CodexCredential = { type: 'oauth', access: jwt('acct-1', n), refresh: refresh ?? `login-${n}`, expires, accountId: 'acct-1' }
    writeFileSync(credentials, JSON.stringify(credential))
    return credential
  }

  before(async () => {
    const backend = createServer((req, res) => {
      void readJson(req).then((text) => {
        seen.push({ path: req.url, headers: req.headers, body: JSON.parse(text) as Record<string, unknown> })
        const token = String(req.headers.authorization).replace(/^Bearer /, '')
        if (revoked.has(token)) {
          res.writeHead(401, { 'content-type': 'application/json' })
          res.end('{"error":{"message":"token revoked"}}')
          return
        }
        const body = JSON.parse(text) as { tools?: { type?: string }[]; input?: { content?: { text?: string }[] }[] }
        if (body.tools?.[0]?.type === 'image_generation') return drawImage(res, body.input?.[0]?.content?.[0]?.text ?? '')
        // The real backend may leave the content type out; a request for model "untyped" gets that.
        res.writeHead(200, (body as { model?: string }).model === 'untyped' ? {} : { 'content-type': 'text/event-stream' })
        res.write('event: response.created\ndata: {"type":"response.created","response":{"id":"r1"}}\n\n')
        res.end('event: response.done\ndata: {"type":"response.done","response":{"id":"r1","status":"completed"}}\n\n')
      })
    })
    const auth = createServer((req, res) => {
      void readJson(req).then(async (text) => {
        const form = new URLSearchParams(text)
        refreshes.push(`${req.url} ${form.get('grant_type')} ${form.get('refresh_token')} ${form.get('client_id')}`)
        await new Promise((resolve) => setTimeout(resolve, 20)) // let concurrent requests pile up
        if (refreshStatus !== 200) {
          res.writeHead(refreshStatus, { 'content-type': 'application/json' })
          res.end('{"error":"invalid_grant"}')
          return
        }
        res.writeHead(200, { 'content-type': 'application/json' })
        res.end(JSON.stringify({ access_token: jwt('acct-1', serial++), refresh_token: `r${serial}`, expires_in: 864000 }))
      })
    })
    servers.push(backend, auth)
    const backendPort = await listen(backend)
    const authPort = await listen(auth)
    const state = {
      version: 1,
      node: process.execPath,
      gateway: { listen_host: '127.0.0.1', listen_port: 0, public_url: '', base_path: '', trusted_proxies: [], session_max_age_days: 1 },
      session_secret: 's',
      control_socket: join(dir, 'none.sock'),
      relay: {
        listen_host: '127.0.0.1',
        listen_port: 0,
        upstream: 'http://127.0.0.1:1/v1',
        api_key: 'REAL',
        codex: { upstream: `http://127.0.0.1:${backendPort}/backend-api`, credentials, responses: true, image_model: 'gpt-6-luna' },
      },
      users: { alice: { port: 1, llm_key: 'key-alice', enabled: true, up: true, token: null, error: null, mode: 'normal' } },
    } satisfies GatewayState
    memory = new MemoryState(state)
    const app = createApp({ state: memory, log, codex: { authBaseUrl: `http://127.0.0.1:${authPort}` } })
    servers.push(app.gateway, app.relay)
    relayPort = await listen(app.relay)
  })

  beforeEach(() => {
    seen.length = 0
    refreshes.length = 0
    revoked.clear()
    refreshStatus = 200
    rmSync(credentials, { force: true })
  })

  after(() => {
    for (const s of servers) {
      s.closeAllConnections()
      s.close()
    }
    rmSync(dir, { recursive: true, force: true })
  })

  it('needs a sign-in, and serves only POST /codex/v1/responses', async () => {
    const none = await call(relayPort, '/codex/v1/responses', request0)
    assert.equal(none.status, 503)
    assert.match(none.body, /sudo mu-dsh codex login/)
    signIn(Date.now() + 3_600_000)
    assert.equal((await call(relayPort, '/codex/v1/responses', request0, 'nope')).status, 401)
    assert.equal((await call(relayPort, '/codex/v1/models', undefined, 'key-alice', 'GET')).status, 404)
    assert.equal((await call(relayPort, '/codex/v1/chat/completions', request0)).status, 404)
    assert.equal((await call(relayPort, '/codex/v1/responses', { ...request0, stream: false })).status, 400)
    assert.equal(seen.length, 0)
  })

  it('sends Responses requests on as the shared account, effort untouched', async () => {
    const credential = signIn(Date.now() + 3_600_000)
    const reply = await call(relayPort, '/codex/v1/responses', request0)
    assert.equal(reply.status, 200)
    assert.match(reply.body, /event: response.completed\ndata: \{"type":"response.completed","response":\{"id":"r1","status":"completed"\}\}/)
    assert.doesNotMatch(reply.body, /response\.done/)
    const untyped = await call(relayPort, '/codex/v1/responses', { ...request0, model: 'untyped' })
    assert.match(untyped.body, /event: response.completed\n/, 'an untyped stream is still a stream')
    const [sent] = seen
    assert.equal(sent.path, '/backend-api/codex/responses')
    assert.equal(sent.headers.authorization, `Bearer ${credential.access}`)
    assert.equal(sent.headers['chatgpt-account-id'], 'acct-1')
    assert.equal(sent.headers['openai-beta'], 'responses=experimental')
    assert.equal(sent.headers.originator, 'pi')
    assert.deepEqual(sent.body.reasoning, { effort: 'xhigh', summary: 'auto' })
    assert.equal(sent.body.store, false)
    assert.deepEqual(sent.body.include, ['reasoning.encrypted_content'])
    assert.deepEqual(refreshes, [])
    assert.match(lines.at(-1) ?? '', /^relay: user=alice POST \/codex\/v1\/responses -> codex 200/)
  })

  it('refreshes an expiring sign-in once for concurrent requests and keeps the new one', async () => {
    signIn(Date.now() + 60_000, 'r-old')
    const replies = await Promise.all([1, 2, 3].map(() => call(relayPort, '/codex/v1/responses', request0)))
    assert.deepEqual(replies.map((r) => r.status), [200, 200, 200])
    assert.deepEqual(refreshes, ['/oauth/token refresh_token r-old app_EMoamEEZ73f0CkXaXp7hrann'])
    const saved = parseCredential(readFileSync(credentials, 'utf8'))
    assert.notEqual(saved.refresh, 'r-old')
    assert.ok(saved.expires > Date.now() + 800_000_000)
    assert.equal(statSync(credentials).mode & 0o777, 0o600)
    assert.deepEqual(new Set(seen.map((s) => s.headers.authorization)), new Set([`Bearer ${saved.access}`]))
  })

  it('keeps using a refresh it could not save', { skip: process.getuid?.() === 0 && 'root writes anyway' }, async () => {
    signIn(Date.now() + 60_000, 'r-unsaved')
    chmodSync(dir, 0o500)
    try {
      assert.equal((await call(relayPort, '/codex/v1/responses', request0)).status, 200)
      assert.equal((await call(relayPort, '/codex/v1/responses', request0)).status, 200)
    } finally {
      chmodSync(dir, 0o700)
    }
    assert.equal(refreshes.length, 1)
    assert.match(lines.find((l) => l.includes('cannot save')) ?? '', /mu-dsh codex login/)
    assert.equal(parseCredential(readFileSync(credentials, 'utf8')).refresh, 'r-unsaved')
    assert.equal(new Set(seen.map((s) => s.headers.authorization)).size, 1)
  })

  it('renews once when the backend refuses the token', async () => {
    const credential = signIn(Date.now() + 3_600_000)
    revoked.add(credential.access)
    const reply = await call(relayPort, '/codex/v1/responses', request0)
    assert.equal(reply.status, 200)
    assert.equal(refreshes.length, 1)
    assert.equal(seen.length, 2)
  })

  it('asks for a new sign-in when the refresh token is spent', async () => {
    signIn(Date.now() - 1000)
    refreshStatus = 400
    const reply = await call(relayPort, '/codex/v1/responses', request0)
    assert.equal(reply.status, 503)
    assert.match(reply.body, /expired or was revoked/)
    assert.equal(seen.length, 0)
  })

  it('picks up a new sign-in written while running', async () => {
    signIn(Date.now() + 3_600_000)
    await call(relayPort, '/codex/v1/responses', request0)
    const next = signIn(Date.now() + 3_600_000)
    await call(relayPort, '/codex/v1/responses', request0)
    assert.equal(seen.at(-1)?.headers.authorization, `Bearer ${next.access}`)
  })

  it('serves Codex alone when there is no [llm] service', async () => {
    const upstream = memory.current.relay.upstream
    memory.current.relay.upstream = null
    try {
      signIn(Date.now() + 3_600_000)
      const plain = await call(relayPort, '/v1/chat/completions', {})
      assert.equal(plain.status, 404)
      assert.match(plain.body, /no \[llm\] inference service/)
      assert.equal((await call(relayPort, '/codex/v1/responses', request0)).status, 200)
    } finally {
      memory.current.relay.upstream = upstream
    }
  })

  it('relays DeepSeek Search and Fetch with the site key, and nothing else of DeepSeek', async () => {
    const seenDs: { path?: string; auth?: string; body: string }[] = []
    const ds = createServer((req, res) => {
      void readJson(req).then((body) => {
        seenDs.push({ path: req.url, auth: req.headers.authorization, body })
        res.writeHead(200, { 'content-type': 'application/json' })
        res.end('{"results":[]}')
      })
    })
    const port = await listen(ds)
    memory.current.relay.deepseek = { upstream: `http://127.0.0.1:${port}/v1/tools/`, api_key: 'sk-site' }
    try {
      const search = await call(relayPort, '/deepseek/v1/tools/search', { query: 'q', count: 3 })
      assert.equal(search.body, '{"results":[]}')
      assert.equal((await call(relayPort, '/deepseek/v1/tools/fetch', { url: 'https://x.test/' })).status, 200)
      assert.deepEqual(seenDs.map((s) => [s.path, s.auth]), [['/v1/tools/search', 'Bearer sk-site'], ['/v1/tools/fetch', 'Bearer sk-site']])
      assert.deepEqual(JSON.parse(seenDs[0].body), { query: 'q', count: 3 })
      for (const [path, method] of [['/deepseek/v1/chat/completions', 'POST'], ['/deepseek/anthropic/v1/messages', 'POST'], ['/deepseek/v1/tools/search', 'GET']]) {
        assert.equal((await call(relayPort, path, method === 'GET' ? undefined : {}, 'key-alice', method)).status, 404, path)
      }
      assert.equal((await call(relayPort, '/deepseek/v1/tools/search', {}, 'nope')).status, 401)
      assert.equal(seenDs.length, 2)
      assert.match(lines.at(-1) ?? '', /relay: user=alice POST \/deepseek\/v1\/tools\/fetch -> 200/)
    } finally {
      memory.current.relay.deepseek = null
      ds.closeAllConnections()
      ds.close()
    }
    const off = await call(relayPort, '/deepseek/v1/tools/search', {})
    assert.equal(off.status, 404)
    assert.match(off.body, /no \[deepseek\] web search/)
  })

  it('draws an image as the Images API would, with the image model', async () => {
    signIn(Date.now() + 3600_000)
    const reply = await call(relayPort, '/codex/v1/images/generations', {
      model: 'gpt-image-2', prompt: 'a fox', size: '1536x1024', background: 'transparent', response_format: 'b64_json',
      images: ['data:image/png;base64,AAAA'],
    })
    assert.equal(reply.status, 200, reply.body)
    const answer = JSON.parse(reply.body) as Record<string, unknown> & { data: { b64_json: string; revised_prompt: string }[] }
    assert.equal(Buffer.from(answer.data[0].b64_json, 'base64').toString(), 'PNGDATA')
    assert.equal(answer.data[0].revised_prompt, 'a fox, revised')
    assert.equal(answer.output_format, 'png')
    assert.deepEqual(answer.usage, { total_tokens: 611 })
    const sent = seen[0]
    assert.equal(sent.path, '/backend-api/codex/responses')
    assert.equal(sent.body.model, 'gpt-6-luna') // the request's own model names the image model, which the backend picks
    assert.deepEqual(sent.body.tools, [{ type: 'image_generation', size: '1536x1024', background: 'transparent' }])
    assert.deepEqual(sent.body.tool_choice, { type: 'image_generation' })
    assert.equal(sent.body.stream, true)
    assert.equal(sent.body.store, false)
    assert.deepEqual(sent.body.input, [{ role: 'user', content: [
      { type: 'input_text', text: 'a fox' },
      { type: 'input_image', image_url: 'data:image/png;base64,AAAA' },
    ] }])
    assert.match(lines.at(-1) ?? '', /^relay: user=alice POST \/codex\/v1\/images\/generations -> codex 200/)
  })

  it('refuses image requests it cannot serve, and says why one failed', async () => {
    assert.equal((await call(relayPort, '/codex/v1/images/generations', { prompt: 'a fox' })).status, 503) // no sign-in
    signIn(Date.now() + 3600_000)
    for (const bad of [{}, { prompt: ' ' }, { prompt: 'a fox', n: 2 }, { prompt: 'a fox', response_format: 'url' },
      { prompt: 'a fox', size: 1024 }, { prompt: 'a fox', images: ['https://example.com/a.png'] }]) {
      assert.equal((await call(relayPort, '/codex/v1/images/generations', bad)).status, 400, JSON.stringify(bad))
    }
    assert.equal(seen.length, 0)
    const refused = await call(relayPort, '/codex/v1/images/generations', { prompt: 'refuse' })
    assert.equal(refused.status, 400)
    assert.match(refused.body, /blocked by policy/)
    const rejected = await call(relayPort, '/codex/v1/images/generations', { prompt: 'reject' })
    assert.equal(rejected.status, 400)
    assert.match(rejected.body, /refused: Unsupported parameter: size/)
    const chat = await call(relayPort, '/codex/v1/images/generations', { prompt: 'chat' })
    assert.equal(chat.status, 502)
    assert.match(chat.body, /without an image: Here is a thought instead/)
    revoked.add(jwt('acct-1', serial - 1))
    refreshStatus = 400
    const expired = await call(relayPort, '/codex/v1/images/generations', { prompt: 'a fox' })
    assert.equal(expired.status, 503)
    assert.match(expired.body, /sudo mu-dsh codex login/)
  })

  it('draws images without [codex], and nothing without an image model', async () => {
    const codex = memory.current.relay.codex!
    signIn(Date.now() + 3600_000)
    try {
      memory.current.relay.codex = { ...codex, responses: false }
      const responses = await call(relayPort, '/codex/v1/responses', request0)
      assert.equal(responses.status, 404)
      assert.match(responses.body, /offers no Codex models/)
      assert.equal((await call(relayPort, '/codex/v1/images/generations', { prompt: 'a fox' })).status, 200)
      memory.current.relay.codex = { ...codex, image_model: null }
      const images = await call(relayPort, '/codex/v1/images/generations', { prompt: 'a fox' })
      assert.equal(images.status, 404)
      assert.match(images.body, /cannot generate images/)
      assert.equal((await call(relayPort, '/codex/v1/responses', request0)).status, 200)
    } finally {
      memory.current.relay.codex = codex
    }
  })

  it('has no Codex route unless configured', async () => {
    const codex = memory.current.relay.codex
    memory.current.relay.codex = null
    try {
      const reply = await call(relayPort, '/codex/v1/responses', request0)
      assert.equal(reply.status, 404)
      assert.match(reply.body, /shares no ChatGPT sign-in/)
    } finally {
      memory.current.relay.codex = codex
    }
  })
})

// --- codexcli.ts, which `mu-dsh codex …` runs as the gateway's user ---

function cli(...args: string[]): Promise<{ code: number; stdout: string; stderr: string }> {
  return new Promise((resolve) => {
    execFile(process.execPath, [join(import.meta.dirname, '../src/codexcli.ts'), ...args], (error, stdout, stderr) => {
      resolve({ code: error ? Number(error.code ?? 1) : 0, stdout, stderr })
    })
  })
}

describe('codexcli', () => {
  const dir = mkdtempSync(join(tmpdir(), 'mu-dsh-codexcli-'))
  const credentials = join(dir, 'codex.json')
  const calls: string[] = []
  let auth: Server
  let base = ''

  before(async () => {
    let polls = 0
    auth = createServer((req, res) => {
      void readJson(req).then((text) => {
        calls.push(`${req.url} ${text}`)
        const reply = (status: number, body: object) => {
          res.writeHead(status, { 'content-type': 'application/json' })
          res.end(JSON.stringify(body))
        }
        if (req.url === '/api/accounts/deviceauth/usercode') return reply(200, { device_auth_id: 'dev-1', user_code: 'ABCD-1234', interval: '1' })
        if (req.url === '/api/accounts/deviceauth/token') {
          return ++polls < 2 ? reply(403, { error: { code: 'deviceauth_authorization_pending' } }) : reply(200, { authorization_code: 'ac-1', code_verifier: 'cv-1' })
        }
        if (req.url === '/oauth/token') {
          return reply(200, { access_token: jwt('acct-cli', 1, 'admin@example.com'), refresh_token: 'rt-cli', expires_in: 864000 })
        }
        reply(404, {})
      })
    })
    base = `http://127.0.0.1:${await listen(auth)}`
  })

  after(() => {
    auth.closeAllConnections()
    auth.close()
    rmSync(dir, { recursive: true, force: true })
  })

  it('signs in with a device code and saves the credential for the relay alone', async () => {
    writeFileSync(`${credentials}.tmp`, 'left over', { mode: 0o644 })
    const result = await cli('login', credentials, base)
    assert.equal(result.code, 0, result.stderr)
    assert.match(result.stderr, new RegExp(`open ${base}/codex/device[\\s\\S]*ABCD-1234`))
    assert.match(result.stdout, /saved the ChatGPT sign-in[\s\S]*admin@example\.com \(pro\), id acct-cli/)
    const saved = parseCredential(readFileSync(credentials, 'utf8'))
    assert.deepEqual([saved.refresh, saved.accountId], ['rt-cli', 'acct-cli'])
    assert.equal(statSync(credentials).mode & 0o777, 0o600)
    const exchange = new URLSearchParams(calls.at(-1)?.split(' ')[1])
    assert.deepEqual(
      [exchange.get('grant_type'), exchange.get('code'), exchange.get('code_verifier'), exchange.get('redirect_uri')],
      ['authorization_code', 'ac-1', 'cv-1', `${base}/deviceauth/callback`],
    )
  })

  it('reports status and logs out', async () => {
    assert.match((await cli('status', credentials)).stdout, /signed in to ChatGPT[\s\S]*admin@example\.com/)
    assert.equal((await cli('logout', credentials)).code, 0)
    const after = await cli('status', credentials)
    assert.equal(after.code, 1)
    assert.match(after.stdout, /not signed in/)
    assert.equal((await cli('frobnicate', credentials)).code, 2)
  })
})
