#!/usr/bin/env node
// Make an image with the site's shared ChatGPT sign-in, through mu-dsh's relay
// (POST <relay>/codex/v1/images/generations, the OpenAI Images API's shape).
// The relay key and address come from the environment, or from the mu-dsh
// block of ~/.dsh/.env, where mu-dsh puts them for every user.

import { existsSync, readFileSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { extname, join, resolve } from 'node:path'
import { parseArgs } from 'node:util'

const USAGE = `usage: generate-image.mjs PROMPT [-o FILE] [--size WxH|auto] [--quality low|medium|high|auto]
                         [--transparent] [--format png|jpeg|webp] [--image FILE]...

  -o, --output FILE   where to write the image (default: ./generated-image-<time>.<format>)
  --size              1024x1024, 1536x1024 (landscape), 1024x1536 (portrait), or auto (default)
  --quality           low, medium, high, or auto (default)
  --transparent       a transparent background (png or webp)
  --format            png (default), jpeg, or webp
  --image FILE        a picture to start from or match; repeat for several`

const MIME = { '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp', '.gif': 'image/gif' }

function fail(message) {
  process.stderr.write(`generate-image: ${message}\n`)
  process.exit(1)
}

/** The variables of a dotenv file; later lines win, as they do for dsh. */
function readEnvFile(path) {
  const vars = {}
  let text
  try {
    text = readFileSync(path, 'utf8')
  } catch {
    return vars
  }
  for (const line of text.split('\n')) {
    const m = /^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$/.exec(line)
    if (!m) continue
    let value = m[2]
    if (/^(['"]).*\1$/.test(value)) value = value.slice(1, -1)
    vars[m[1]] = value
  }
  return vars
}

const { values: opts, positionals } = parseArgs({
  allowPositionals: true,
  options: {
    output: { type: 'string', short: 'o' },
    size: { type: 'string' },
    quality: { type: 'string' },
    transparent: { type: 'boolean' },
    format: { type: 'string' },
    image: { type: 'string', multiple: true },
    help: { type: 'boolean', short: 'h' },
  },
})
if (opts.help) {
  process.stdout.write(USAGE + '\n')
  process.exit(0)
}
const prompt = positionals.join(' ').trim()
if (!prompt) fail(`a prompt is required\n${USAGE}`)

const format = opts.format ?? 'png'
if (!['png', 'jpeg', 'webp'].includes(format)) fail('--format must be png, jpeg, or webp')
if (opts.transparent && format === 'jpeg') fail('--transparent needs png or webp')

const file = readEnvFile(join(process.env.DSH_HOME || join(homedir(), '.dsh'), '.env'))
const key = process.env.MUDSH_LLM_KEY || file.MUDSH_LLM_KEY
const relay = (process.env.MUDSH_RELAY_URL || file.MUDSH_RELAY_URL || 'http://127.0.0.1:8401').replace(/\/+$/, '')
if (!key) fail('no MUDSH_LLM_KEY in the environment or ~/.dsh/.env; is this a mu-dsh account?')

const body = { prompt, output_format: format }
if (opts.size) body.size = opts.size
if (opts.quality) body.quality = opts.quality
if (opts.transparent) body.background = 'transparent'
if (opts.image?.length) {
  body.images = opts.image.map((path) => {
    const type = MIME[extname(path).toLowerCase()]
    if (!type) fail(`${path}: --image takes PNG, JPEG, WebP, or GIF files`)
    let bytes
    try {
      bytes = readFileSync(path)
    } catch (error) {
      fail(`cannot read ${path}: ${error.message}`)
    }
    return `data:${type};base64,${bytes.toString('base64')}`
  })
}

let output = opts.output
if (!output) {
  const stamp = new Date().toISOString().replace(/[-:]/g, '').replace(/\..*/, '').replace('T', '-')
  output = `generated-image-${stamp}.${format === 'jpeg' ? 'jpg' : format}`
  for (let n = 2; existsSync(output); n++) output = output.replace(/(-\d+)?(\.\w+)$/, `-${n}$2`)
}
output = resolve(output)

let response
try {
  response = await fetch(`${relay}/codex/v1/images/generations`, {
    method: 'POST',
    headers: { authorization: `Bearer ${key}`, 'content-type': 'application/json' },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(10 * 60_000),
  })
} catch (error) {
  fail(`cannot reach the mu-dsh relay at ${relay}: ${error.cause?.message ?? error.message}`)
}
const text = await response.text()
let answer
try {
  answer = JSON.parse(text)
} catch {
  fail(`the relay answered ${response.status}: ${text.slice(0, 500)}`)
}
if (!response.ok) fail(answer.error?.message ?? `the relay answered ${response.status}`)
const image = answer.data?.[0]
if (!image?.b64_json) fail('the relay answered without an image')
writeFileSync(output, Buffer.from(image.b64_json, 'base64'))
process.stdout.write(`${output}\n`)
if (image.revised_prompt) process.stdout.write(`revised prompt: ${image.revised_prompt}\n`)
