// Guard llms.txt: the Live Tracker is $7 one-time, not free.
// Only the printable Halftime Sheet PDF (stat kit) is free.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import path from 'node:path'

const llms = readFileSync(
  path.join(path.dirname(fileURLToPath(import.meta.url)), '..', '..', 'llms.txt'),
  'utf8',
)

test('llms.txt does not call the Live Tracker or live charting free', () => {
  assert.doesNotMatch(llms, /chart a game live for free/i)
  assert.match(llms, /\$7 one-time/)
  const about = /\b(live\s*game\s*logger|live\s*tracker|chart(?:s|ing)?\s+(?:a\s+|the\s+)?(?:game\s+)?live)\b/i
  for (const sentence of llms.split(/(?<=[.!?])\s+|\n+/)) {
    if (!about.test(sentence)) continue
    if (/\b(pdf|halftime sheet|stat kit)\b/i.test(sentence)) continue
    assert.doesNotMatch(sentence, /\bfor free\b|\bno cost\b|\$0(?![\d.])/i, sentence.trim())
  }
})
