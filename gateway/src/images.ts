// Image generation on the shared ChatGPT sign-in: the relay's
// /codex/v1/images/generations.
//
// The ChatGPT backend has no Images API, but its Responses API runs the
// built-in `image_generation` tool, which is how Codex itself draws on a
// subscription. So an Images-style request (OpenAI's shape, so any client can
// send it) becomes a Responses request that makes a cheap Codex model call
// that tool once, and the image the stream carries comes back as `b64_json`.

import { CodexError } from './codex.ts'

/** Tool options passed through as given: the backend says which values it takes. */
const STRING_OPTIONS = ['size', 'quality', 'background', 'output_format', 'moderation', 'input_fidelity'] as const
/** Reference images an edit may start from (a mu-dsh extension of the request). */
const MAX_IMAGES = 16

const INSTRUCTIONS =
  'You make images. Call the image_generation tool exactly once to make the image the user describes, ' +
  'starting from the images they attach, if any. Do not ask questions.'

/** The Responses request that has `model` call the image tool for an Images-style `body`. */
export function imageRequest(model: string, body: Record<string, unknown>): Record<string, unknown> {
  const { prompt, n, response_format: format, images } = body
  if (typeof prompt !== 'string' || !prompt.trim()) throw new CodexError(400, '"prompt" must be a non-empty string')
  if (n !== undefined && n !== 1) throw new CodexError(400, 'only "n": 1 is supported')
  if (format !== undefined && format !== 'b64_json') throw new CodexError(400, 'only "response_format": "b64_json" is supported')
  const tool: Record<string, unknown> = { type: 'image_generation' }
  for (const name of STRING_OPTIONS) {
    const value = body[name]
    if (value === undefined) continue
    if (typeof value !== 'string') throw new CodexError(400, `"${name}" must be a string`)
    tool[name] = value
  }
  if (body.output_compression !== undefined) {
    if (!Number.isInteger(body.output_compression)) throw new CodexError(400, '"output_compression" must be an integer')
    tool.output_compression = body.output_compression
  }
  const content: Record<string, unknown>[] = [{ type: 'input_text', text: prompt }]
  if (images !== undefined) {
    if (!Array.isArray(images) || images.length > MAX_IMAGES) {
      throw new CodexError(400, `"images" must be a list of at most ${MAX_IMAGES} data: URLs`)
    }
    for (const image of images) {
      if (typeof image !== 'string' || !/^data:image\/[a-z0-9.+-]+;base64,/i.test(image)) {
        throw new CodexError(400, '"images" must hold data:image/...;base64, URLs')
      }
      content.push({ type: 'input_image', image_url: image })
    }
  }
  return {
    model,
    instructions: INSTRUCTIONS,
    input: [{ role: 'user', content }],
    tools: [tool],
    tool_choice: { type: 'image_generation' },
    parallel_tool_calls: false,
    stream: true,
  }
}

interface ImageCall {
  result?: unknown
  revised_prompt?: unknown
  size?: unknown
  quality?: unknown
  background?: unknown
  output_format?: unknown
}

/** The Images API answer to the backend's event stream, or the error it ended with. */
export function imageResponse(stream: string, now = Date.now()): Record<string, unknown> {
  const calls: ImageCall[] = []
  let text = ''
  let usage: unknown
  for (const block of stream.replace(/\r\n/g, '\n').split('\n\n')) {
    const data = block
      .split('\n')
      .filter((line) => line.startsWith('data:'))
      .map((line) => line.slice(line.startsWith('data: ') ? 6 : 5))
      .join('\n')
    if (!data || data === '[DONE]') continue
    let event: { type?: unknown; item?: { type?: unknown } & ImageCall; text?: unknown; response?: Record<string, unknown> }
    try {
      event = JSON.parse(data) as typeof event
    } catch {
      continue
    }
    if (event.type === 'response.output_item.done' && event.item?.type === 'image_generation_call') calls.push(event.item)
    else if (event.type === 'response.output_text.done' && typeof event.text === 'string') text += event.text
    else if (event.type === 'response.failed' || event.type === 'error') throw failure(event.response?.error ?? event)
    else if (event.type === 'response.completed' || event.type === 'response.done') {
      usage = (event.response?.tool_usage as Record<string, unknown> | undefined)?.image_gen
    }
  }
  const images = calls.filter((call) => typeof call.result === 'string' && call.result)
  if (images.length === 0) {
    const said = text.trim() ? `: ${text.trim().slice(0, 500)}` : ''
    throw new CodexError(502, `the Codex backend answered without an image${said}`)
  }
  const first = images[0]
  return {
    created: Math.floor(now / 1000),
    data: images.map((call) => ({ b64_json: call.result, revised_prompt: call.revised_prompt })),
    size: first.size,
    quality: first.quality,
    background: first.background,
    output_format: first.output_format,
    ...(usage === undefined ? {} : { usage }),
  }
}

function failure(error: unknown): CodexError {
  const { message, code } = (typeof error === 'object' && error !== null ? error : {}) as { message?: unknown; code?: unknown }
  const text = typeof message === 'string' && message ? message : JSON.stringify(error).slice(0, 500)
  // A refused prompt is the caller's to change; anything else is the backend's.
  const refused = typeof code === 'string' && /moderation|content_policy|safety/i.test(code)
  return new CodexError(refused ? 400 : 502, `image generation failed: ${text}`)
}
