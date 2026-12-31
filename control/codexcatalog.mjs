// Print the Codex chat models of an installed dsh as JSON, for codexcatalog.py.
//
//   node codexcatalog.mjs <dsh install>/lib/node_modules/@deepseek-ai/dsh/package.json
//
// The catalog is pi-ai's, as dsh's own llm-pi-ai route resolves it: pi-ai is
// found from dsh-llm-pi-ai, which is found from dsh-base, which is found from
// dsh. The models come through pi-ai's public `./providers/*` export.

import { readFileSync } from 'node:fs'
import { findPackageJSON } from 'node:module'
import { pathToFileURL } from 'node:url'

let manifest = process.argv[2]
for (const name of ['@deepseek-ai/dsh-base', '@deepseek-ai/dsh-llm-pi-ai', '@earendil-works/pi-ai']) {
  const found = findPackageJSON(name, pathToFileURL(manifest))
  if (found === undefined) throw new Error(`${name} is not installed next to ${manifest}`)
  manifest = found
}
const pkg = JSON.parse(readFileSync(manifest, 'utf8'))
const target = pkg.exports?.['./providers/*']?.import
if (typeof target !== 'string') throw new Error(`${pkg.name} ${pkg.version} does not export ./providers/*`)
const { OPENAI_CODEX_MODELS } = await import(new URL(target.replace('*', 'openai-codex.models'), pathToFileURL(manifest)).href)
const models = Object.values(OPENAI_CODEX_MODELS ?? {}).map((m) => ({
  id: m.id,
  name: m.name,
  reasoning: m.reasoning,
  thinkingLevelMap: m.thinkingLevelMap ?? {},
  contextWindow: m.contextWindow,
  maxTokens: m.maxTokens,
  input: m.input,
  cost: m.cost?.input ?? null,
}))
process.stdout.write(JSON.stringify({ piAi: pkg.version, models }) + '\n')
