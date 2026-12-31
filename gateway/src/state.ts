// The control plane's view of users and processes, read from
// /run/mu-dsh/gateway.json (see control/state.py for the format). The file is
// replaced atomically, so a poll on its stat picks up every new version.

import { readFileSync, unwatchFile, watchFile } from 'node:fs'
import { consoleLogger, type Logger } from './log.ts'

export interface UserState {
  port: number
  llm_key: string
  enabled: boolean
  up: boolean
  token: string | null
  error: string | null
  mode: 'normal' | 'recovery'
}

export interface GatewayState {
  version: 1
  /** The configured Node.js; a change restarts the gateway on it. */
  node: string
  gateway: {
    listen_host: string
    listen_port: number
    /** The main public URL, which dsh advertises; "" when none is set. */
    public_url: string
    /** Every public URL, the main one first: which hosts browsers reach over HTTPS. */
    public_urls?: string[]
    /** public_url's path ("/dsh"), or "" at the root: everything is served under it. */
    base_path: string
    /** Addresses and networks ("10.0.0.0/8") whose X-Forwarded-For is believed. */
    trusted_proxies: string[]
    session_max_age_days: number
  }
  session_secret: string
  /** The control plane's socket (see control/controlserver.py). */
  control_socket: string
  relay: {
    listen_host: string
    listen_port: number
    /** The [llm] service; null when only [codex] is configured. */
    upstream: string | null
    api_key: string
    /** DeepSeek's Search and Fetch APIs and the site's key, when [deepseek] is configured. */
    deepseek?: { upstream: string; api_key: string } | null
    /**
     * The shared ChatGPT sign-in (see codex.ts): `responses` when [codex] offers its
     * models to users' dsh, `image_model` the Codex model that draws images (images.ts).
     */
    codex?: { upstream: string; credentials: string; responses?: boolean; image_model?: string | null } | null
  }
  users: Record<string, UserState>
}

/** What the gateway and relay need from the state, however it is stored. */
export interface StateSource {
  readonly current: GatewayState
  /** The enabled user owning a relay key, if any. */
  userForKey(key: string): string | undefined
  /** Pick up a change the control plane just made, without waiting for the next poll. */
  refresh(): void
}

export function parseState(text: string): GatewayState {
  const state = JSON.parse(text) as GatewayState
  if (state.version !== 1) throw new Error(`unsupported gateway state version ${String(state.version)}`)
  if (!state.session_secret) throw new Error('gateway state has no session_secret')
  if (typeof state.users !== 'object' || state.users === null) throw new Error('gateway state has no users')
  return state
}

/** A StateSource held in memory; also the base of the file-backed store. */
export class MemoryState implements StateSource {
  #state: GatewayState | undefined
  #byKey = new Map<string, string>()

  constructor(state?: GatewayState) {
    if (state !== undefined) this.set(state)
  }

  get current(): GatewayState {
    if (this.#state === undefined) throw new Error('gateway state not loaded')
    return this.#state
  }

  get loaded(): boolean {
    return this.#state !== undefined
  }

  set(state: GatewayState): void {
    this.#state = state
    this.#byKey = new Map(Object.entries(state.users).map(([name, user]) => [user.llm_key, name]))
  }

  userForKey(key: string): string | undefined {
    const name = this.#byKey.get(key)
    return name !== undefined && this.#state?.users[name]?.enabled ? name : undefined
  }

  refresh(): void {}
}

/** gateway.json on disk, re-read whenever the control plane replaces it. */
export class StateFile extends MemoryState {
  readonly path: string
  readonly log: Logger

  constructor(path: string, log: Logger = consoleLogger) {
    super()
    this.path = path
    this.log = log
  }

  /** Re-read the file. Returns false and keeps the old state on a bad file. */
  reload(): boolean {
    let next: GatewayState
    try {
      next = parseState(readFileSync(this.path, 'utf8'))
    } catch (error) {
      if (this.loaded) this.log.error(`gateway: ignoring unreadable ${this.path}: ${String(error)}`)
      return false
    }
    this.set(next)
    return true
  }

  override refresh(): void {
    this.reload()
  }

  watch(onChange: (state: GatewayState) => void, intervalMs = 500): () => void {
    const listener = () => {
      if (this.reload()) onChange(this.current)
    }
    watchFile(this.path, { interval: intervalMs }, listener)
    return () => unwatchFile(this.path, listener)
  }

  async waitUntilLoaded(intervalMs = 500): Promise<void> {
    let warned = false
    while (!this.reload()) {
      if (!warned) {
        this.log.error(`gateway: waiting for ${this.path}`)
        warned = true
      }
      await new Promise((resolve) => setTimeout(resolve, intervalMs))
    }
  }
}
