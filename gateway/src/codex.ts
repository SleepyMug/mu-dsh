// The shared ChatGPT sign-in behind the relay's /codex/v1 route.
//
// Every user's dsh sends ordinary OpenAI Responses requests there (mu-dsh
// declares the Codex models as an `openai-responses` route, with the thinking
// levels of dsh's own Codex catalog). The relay sends them on to the Codex
// backend as one ChatGPT account, the way pi-ai's openai-codex route does:
// the account's access token and id, Codex's beta header and originator,
// unstored responses with encrypted reasoning, and Codex's stream events
// made ones a Responses client understands.
//
// The credential file belongs to the gateway's user: `mu-dsh codex login`
// runs codexcli.ts as that user to write it, and from then on only the relay
// refreshes it. OpenAI rotates the refresh token on every refresh, so one
// refresh runs at a time and its result is written back before anyone uses it.

import { readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs'
import { Transform, type TransformCallback } from 'node:stream'
import { StringDecoder } from 'node:string_decoder'
import type { Logger } from './log.ts'
import type { StateSource } from './state.ts'

export const CLIENT_ID = 'app_EMoamEEZ73f0CkXaXp7hrann'
export const AUTH_BASE_URL = 'https://auth.openai.com'
const JWT_AUTH_CLAIM = 'https://api.openai.com/auth'
const JWT_PROFILE_CLAIM = 'https://api.openai.com/profile'
/** Refresh this long before the access token expires. */
const REFRESH_MARGIN_MS = 5 * 60_000

/** pi-ai's credential record, as `dsh pi-signin` stores it too. */
export interface CodexCredential {
  type: 'oauth'
  access: string
  refresh: string
  /** Epoch milliseconds. */
  expires: number
  accountId: string
}

/** A failure the caller of the relay should see, with the HTTP status to report it as. */
export class CodexError extends Error {
  readonly status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

function jwtPayload(token: string): Record<string, unknown> | undefined {
  const part = token.split('.')[1]
  if (part === undefined) return undefined
  try {
    return JSON.parse(Buffer.from(part, 'base64url').toString('utf8')) as Record<string, unknown>
  } catch {
    return undefined
  }
}

/** The ChatGPT account an access token belongs to, with its email and plan when the token carries them. */
export function tokenAccount(access: string): { accountId?: string; email?: string; plan?: string } {
  const payload = jwtPayload(access)
  const auth = payload?.[JWT_AUTH_CLAIM] as { chatgpt_account_id?: unknown; chatgpt_plan_type?: unknown } | undefined
  const profile = payload?.[JWT_PROFILE_CLAIM] as { email?: unknown } | undefined
  return {
    accountId: typeof auth?.chatgpt_account_id === 'string' && auth.chatgpt_account_id ? auth.chatgpt_account_id : undefined,
    email: typeof profile?.email === 'string' ? profile.email : undefined,
    plan: typeof auth?.chatgpt_plan_type === 'string' ? auth.chatgpt_plan_type : undefined,
  }
}

/** The credential in an OAuth token endpoint's answer. */
export function credentialFromTokens(json: unknown, now = Date.now()): CodexCredential {
  const tokens = json as { access_token?: unknown; refresh_token?: unknown; expires_in?: unknown } | null
  const access = tokens?.access_token
  const refresh = tokens?.refresh_token
  const expiresIn = tokens?.expires_in
  if (typeof access !== 'string' || typeof refresh !== 'string' || typeof expiresIn !== 'number') {
    throw new Error('the token response lacks access_token, refresh_token or expires_in')
  }
  const { accountId } = tokenAccount(access)
  if (accountId === undefined) throw new Error('the access token names no ChatGPT account')
  return { type: 'oauth', access, refresh, expires: now + expiresIn * 1000, accountId }
}

export function parseCredential(text: string): CodexCredential {
  const c = JSON.parse(text) as Partial<CodexCredential> | null
  if (
    c?.type !== 'oauth' ||
    typeof c.access !== 'string' ||
    typeof c.refresh !== 'string' ||
    typeof c.expires !== 'number' ||
    typeof c.accountId !== 'string'
  ) {
    throw new Error('not a ChatGPT sign-in (type oauth with access, refresh, expires and accountId)')
  }
  return c as CodexCredential
}

/** Replace the credential file: written whole to a new file (mode 0600), then renamed over it. */
export function saveCredential(path: string, credential: CodexCredential): void {
  const tmp = `${path}.tmp`
  rmSync(tmp, { force: true })
  writeFileSync(tmp, JSON.stringify(credential, null, 2) + '\n', { mode: 0o600, flag: 'wx' })
  renameSync(tmp, path)
}

export interface CodexAuthOptions {
  authBaseUrl?: string
  fetch?: typeof fetch
  now?: () => number
}

/** The credential file named in the gateway state, kept fresh. */
export class CodexAuth {
  readonly state: StateSource
  readonly log: Logger
  readonly authBaseUrl: string
  readonly fetch: typeof fetch
  readonly now: () => number
  #refreshing: Promise<CodexCredential> | undefined
  /** The last refresh, for when it could not be saved: the file then still holds the spent token. */
  #refreshed: { spent: string; credential: CodexCredential } | undefined

  constructor(state: StateSource, log: Logger, options: CodexAuthOptions = {}) {
    this.state = state
    this.log = log
    this.authBaseUrl = options.authBaseUrl ?? AUTH_BASE_URL
    this.fetch = options.fetch ?? globalThis.fetch
    this.now = options.now ?? Date.now
  }

  /** A credential whose access token is good for a while yet. */
  async credential(): Promise<CodexCredential> {
    const current = this.#read()
    if (current.expires - this.now() > REFRESH_MARGIN_MS) return current
    return this.#refresh(current)
  }

  /** A new credential after the backend refused `used`, unless another request already replaced it. */
  async renew(used: CodexCredential): Promise<CodexCredential> {
    const current = this.#read()
    if (current.access !== used.access) return current
    return this.#refresh(current)
  }

  #path(): string {
    const codex = this.state.current.relay.codex
    if (!codex) throw new CodexError(404, 'this mu-dsh shares no ChatGPT sign-in')
    return codex.credentials
  }

  /** The file's credential, read for every request: `mu-dsh codex login` may have replaced it. */
  #read(): CodexCredential {
    const path = this.#path()
    let text: string
    try {
      text = readFileSync(path, 'utf8')
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === 'ENOENT') {
        throw new CodexError(503, 'mu-dsh is not signed in to ChatGPT; an administrator runs `sudo mu-dsh codex login`')
      }
      throw new CodexError(503, `cannot read mu-dsh's ChatGPT sign-in (${path}): ${String(error)}`)
    }
    let credential: CodexCredential
    try {
      credential = parseCredential(text)
    } catch (error) {
      throw new CodexError(503, `mu-dsh's ChatGPT sign-in (${path}) is unreadable: ${String(error)}`)
    }
    return credential.refresh === this.#refreshed?.spent ? this.#refreshed.credential : credential
  }

  #refresh(current: CodexCredential): Promise<CodexCredential> {
    this.#refreshing ??= this.#exchange(current).finally(() => {
      this.#refreshing = undefined
    })
    return this.#refreshing
  }

  async #exchange(current: CodexCredential): Promise<CodexCredential> {
    let response: Response
    try {
      response = await this.fetch(`${this.authBaseUrl}/oauth/token`, {
        method: 'POST',
        headers: { 'content-type': 'application/x-www-form-urlencoded' },
        body: new URLSearchParams({ grant_type: 'refresh_token', refresh_token: current.refresh, client_id: CLIENT_ID }),
        signal: AbortSignal.timeout(30_000),
      })
    } catch (error) {
      throw new CodexError(502, `cannot reach ${this.authBaseUrl} to refresh the ChatGPT sign-in: ${String(error)}`)
    }
    const text = await response.text()
    if (!response.ok) {
      this.log.error(`relay: ChatGPT sign-in refresh failed: ${response.status} ${text.slice(0, 500)}`)
      // 400/401 mean the refresh token is spent or revoked: only a new sign-in helps.
      throw response.status === 400 || response.status === 401
        ? new CodexError(503, 'mu-dsh\'s ChatGPT sign-in has expired or was revoked; an administrator runs `sudo mu-dsh codex login`')
        : new CodexError(502, `refreshing the ChatGPT sign-in failed with status ${response.status}`)
    }
    let next: CodexCredential
    try {
      next = credentialFromTokens(JSON.parse(text), this.now())
    } catch (error) {
      throw new CodexError(502, `refreshing the ChatGPT sign-in failed: ${String(error)}`)
    }
    this.#refreshed = { spent: current.refresh, credential: next }
    try {
      saveCredential(this.#path(), next)
    } catch (error) {
      // The old refresh token is spent, so the next refresh will fail without this one.
      this.log.error(
        `relay: cannot save the refreshed ChatGPT sign-in (${String(error)}); ` +
          'fix /var/opt/mu-dsh/gateway, then run `sudo mu-dsh codex login` before this token expires',
      )
    }
    this.log.info(`relay: refreshed the ChatGPT sign-in; good until ${new Date(next.expires).toISOString()}`)
    return next
  }
}

/**
 * Make a Responses request body one the Codex backend takes, in place.
 * Codex keeps nothing (`store: false`) and only streams; with nothing stored,
 * a later turn can replay its reasoning only from the encrypted content.
 * pi-ai's Codex route sends neither prompt-cache retention field.
 */
export function adaptRequest(body: Record<string, unknown>): void {
  if (body.stream !== true) throw new CodexError(400, 'the Codex route only streams; send "stream": true')
  body.store = false
  const include = Array.isArray(body.include) ? body.include.filter((v) => typeof v === 'string') : []
  if (!include.includes('reasoning.encrypted_content')) include.push('reasoning.encrypted_content')
  body.include = include
  delete body.prompt_cache_retention
  delete body.prompt_cache_options
}

/** Headers for the Codex backend, after the caller's own (minus their credentials). */
export function codexHeaders(credential: CodexCredential, length: number): Record<string, string> {
  return {
    authorization: `Bearer ${credential.access}`,
    'chatgpt-account-id': credential.accountId,
    'openai-beta': 'responses=experimental',
    // The backend expects an originator; this is pi-ai's, whose requests these are.
    originator: 'pi',
    accept: 'text/event-stream',
    // The stream is rewritten on its way through, so it must arrive uncompressed.
    'accept-encoding': 'identity',
    'content-type': 'application/json',
    'content-length': String(length),
  }
}

const RESPONSE_STATUSES = new Set(['completed', 'incomplete', 'failed', 'cancelled', 'queued', 'in_progress'])

/** One server-sent event of the Codex stream, as a Responses client expects it. */
export function adaptEvent(block: string): string {
  const data = block
    .split('\n')
    .filter((line) => line.startsWith('data:'))
    .map((line) => line.slice(line.startsWith('data: ') ? 6 : 5))
    .join('\n')
  if (!data.includes('"response.done"') && !data.includes('"response.completed"') && !data.includes('"response.incomplete"')) {
    return block
  }
  let event: { type?: unknown; response?: { status?: unknown } }
  try {
    event = JSON.parse(data) as typeof event
  } catch {
    return block
  }
  if (event.type !== 'response.done' && event.type !== 'response.completed' && event.type !== 'response.incomplete') return block
  // Codex may end with response.done, which only pi-ai's Codex route knows, and may
  // report a status the Responses API does not have.
  if (event.type === 'response.done') event.type = 'response.completed'
  if (event.response && typeof event.response === 'object' && !RESPONSE_STATUSES.has(event.response.status as string)) {
    delete event.response.status
  }
  return `event: ${event.type as string}\ndata: ${JSON.stringify(event)}`
}

/** The Codex event stream, event by event through {@link adaptEvent}. */
export class CodexEvents extends Transform {
  #decoder = new StringDecoder('utf8')
  #buffer = ''

  override _transform(chunk: Buffer, _encoding: BufferEncoding, done: TransformCallback): void {
    this.#buffer += this.#decoder.write(chunk)
    this.#flushEvents()
    done()
  }

  override _flush(done: TransformCallback): void {
    this.#buffer += this.#decoder.end()
    this.#flushEvents()
    if (this.#buffer) this.push(this.#buffer)
    done()
  }

  #flushEvents(): void {
    const boundary = /\r?\n\r?\n/g
    let start = 0
    let out = ''
    for (let m = boundary.exec(this.#buffer); m !== null; m = boundary.exec(this.#buffer)) {
      out += adaptEvent(this.#buffer.slice(start, m.index).replace(/\r\n/g, '\n')) + '\n\n'
      start = m.index + m[0].length
    }
    this.#buffer = this.#buffer.slice(start)
    if (out) this.push(out)
  }
}
