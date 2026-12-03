// The shared ChatGPT sign-in's admin commands, which `mu-dsh codex …` runs as
// the gateway's user, so that only that user ever touches the credential file
// (see codex.ts) and nothing runs as root that talks to OpenAI.
//
//   node codexcli.ts login|status|logout <credential file> [auth base URL]
//
// login signs in with a device code, the same flow as pi-ai's openai-codex
// device login, which suits a server without a browser: what to do goes to
// stderr, and the result to stdout. status exits 1 when not signed in.

import { readFileSync, rmSync } from 'node:fs'
import { AUTH_BASE_URL, CLIENT_ID, credentialFromTokens, parseCredential, saveCredential, tokenAccount, type CodexCredential } from './codex.ts'

const TIMEOUT_MS = 15 * 60_000

async function post(url: string, body: Record<string, string>, form = false): Promise<Response> {
  return fetch(url, {
    method: 'POST',
    headers: { 'content-type': form ? 'application/x-www-form-urlencoded' : 'application/json' },
    body: form ? new URLSearchParams(body) : JSON.stringify(body),
    signal: AbortSignal.timeout(30_000),
  })
}

async function failure(response: Response, what: string): Promise<Error> {
  const text = await response.text().catch(() => '')
  return new Error(`${what} failed with status ${response.status}${text ? `: ${text.slice(0, 500)}` : ''}`)
}

function describe(credential: CodexCredential): string {
  const { email, plan } = tokenAccount(credential.access)
  const who = [email, plan && `(${plan})`].filter(Boolean).join(' ') || 'unknown'
  return (
    `  account:  ${who}, id ${credential.accountId}\n` +
    `  token:    good until ${new Date(credential.expires).toLocaleString()}; the relay refreshes it before then\n`
  )
}

/** Wait for the code to be entered; returns what the token endpoint exchanges. */
async function deviceCode(base: string): Promise<{ authorization_code: string; code_verifier: string }> {
  const start = await post(`${base}/api/accounts/deviceauth/usercode`, { client_id: CLIENT_ID })
  if (!start.ok) throw await failure(start, 'asking for a device code')
  const device = (await start.json()) as { device_auth_id?: string; user_code?: string; interval?: number | string }
  const interval = Number(device.interval ?? 5)
  if (!device.device_auth_id || !device.user_code || !Number.isFinite(interval)) {
    throw new Error(`unexpected device code answer: ${JSON.stringify(device)}`)
  }
  process.stderr.write(
    `To sign mu-dsh in to ChatGPT, open ${base}/codex/device in a browser,\n` +
      `sign in to the account every user's Codex models will use, and enter the code\n\n` +
      `    ${device.user_code}\n\nWaiting (up to 15 minutes; Ctrl-C cancels)...\n`,
  )
  let waitMs = Math.max(1, interval) * 1000
  const deadline = Date.now() + TIMEOUT_MS
  for (;;) {
    if (Date.now() > deadline) throw new Error('the device code expired before it was entered')
    await new Promise((resolve) => setTimeout(resolve, waitMs))
    const poll = await post(`${base}/api/accounts/deviceauth/token`, { device_auth_id: device.device_auth_id, user_code: device.user_code })
    const text = await poll.text()
    if (poll.ok) {
      const code = JSON.parse(text) as { authorization_code?: string; code_verifier?: string }
      if (!code.authorization_code || !code.code_verifier) throw new Error(`unexpected device sign-in answer: ${text.slice(0, 500)}`)
      return { authorization_code: code.authorization_code, code_verifier: code.code_verifier }
    }
    if (poll.status === 403 || poll.status === 404) continue // not entered yet
    let error: string | undefined
    try {
      const e = (JSON.parse(text) as { error?: { code?: string } | string }).error
      error = typeof e === 'object' ? e?.code : e
    } catch {}
    if (error === 'deviceauth_authorization_pending') continue
    if (error !== 'slow_down') throw new Error(`waiting for the device code failed with status ${poll.status}: ${text.slice(0, 500)}`)
    waitMs += 5000
  }
}

async function login(path: string, base: string): Promise<number> {
  const code = await deviceCode(base)
  const tokens = await post(
    `${base}/oauth/token`,
    {
      grant_type: 'authorization_code',
      client_id: CLIENT_ID,
      code: code.authorization_code,
      code_verifier: code.code_verifier,
      redirect_uri: `${base}/deviceauth/callback`,
    },
    true,
  )
  if (!tokens.ok) throw await failure(tokens, 'exchanging the sign-in code')
  const credential = credentialFromTokens(await tokens.json())
  saveCredential(path, credential)
  process.stdout.write(`saved the ChatGPT sign-in to ${path}; the relay uses it from the next request\n${describe(credential)}`)
  return 0
}

function status(path: string): number {
  let text: string
  try {
    text = readFileSync(path, 'utf8')
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error
    process.stdout.write('not signed in to ChatGPT: run `mu-dsh codex login`\n')
    return 1
  }
  process.stdout.write(`signed in to ChatGPT (${path}):\n${describe(parseCredential(text))}`)
  return 0
}

function logout(path: string): number {
  let signedIn = true
  try {
    readFileSync(path)
  } catch {
    signedIn = false
  }
  rmSync(path, { force: true })
  process.stdout.write(
    signedIn ? 'removed the ChatGPT sign-in; Codex requests fail until the next `mu-dsh codex login`\n' : 'mu-dsh was not signed in to ChatGPT\n',
  )
  return 0
}

async function main(): Promise<number> {
  const [command, path, base = AUTH_BASE_URL] = process.argv.slice(2)
  if (path === undefined) throw new Error('usage: codexcli.ts login|status|logout <credential file> [auth base URL]')
  if (command === 'login') return login(path, base)
  if (command === 'status') return status(path)
  if (command === 'logout') return logout(path)
  throw new Error(`unknown command ${command}`)
}

main().then(
  (code) => process.exit(code),
  (error: unknown) => {
    process.stderr.write(`mu-dsh codex: ${error instanceof Error ? error.message : String(error)}\n`)
    process.exit(2)
  },
)
