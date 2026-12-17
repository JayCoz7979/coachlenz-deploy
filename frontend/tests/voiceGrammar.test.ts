// Phase 2 — Voice grammar tests. Run: `npm test` (Node >= 22.18 strips types natively).
// Covers every grammar rule in phase2_voice_capture_spec §3, the three confidence tiers
// (auto-confirm / needs-tap / no-match), jersey extraction, and the openness metadata.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { parseVoice, CONFIDENT } from '../components/live/voiceGrammar.ts'

// Every high-confidence utterance maps to the right Action AND clears the auto-confirm bar.
const CASES: Array<[string, any]> = [
  ['made two', { kind: 'made', pts: 2 }],
  ['bucket', { kind: 'made', pts: 2 }],
  ['layup', { kind: 'made', pts: 2 }],
  ['made three', { kind: 'made', pts: 3 }],
  ['knocked it down from three', { kind: 'made', pts: 3 }],
  ['miss', { kind: 'missed' }],
  ['airball', { kind: 'missed' }],
  ['turnover', { kind: 'turnover' }],
  ['travel', { kind: 'turnover' }],
  ['bad pass', { kind: 'turnover' }],
  ['offensive rebound', { kind: 'reb', off: true }],
  ['defensive rebound', { kind: 'reb', off: false }],
  ['free throw good', { kind: 'ft', made: true }],
  ['free throw missed', { kind: 'ft', made: false }],
  ['jump ball', { kind: 'held' }],
  ['we won the tip', { kind: 'tip', possession: 'us' }],
  ['they won the tip', { kind: 'tip', possession: 'them' }],
  ['end quarter', { kind: 'endPeriod' }],
  ['end of the half', { kind: 'endPeriod' }],
]

for (const [say, expected] of CASES) {
  test(`"${say}" -> ${JSON.stringify(expected)} and auto-confirms`, () => {
    const r = parseVoice(say)
    assert.deepEqual(r.action, expected)
    assert.ok(r.confidence >= CONFIDENT, `confidence ${r.confidence} should be >= ${CONFIDENT}`)
  })
}

test('three said alone is a made 3', () => {
  assert.deepEqual(parseVoice('three').action, { kind: 'made', pts: 3 })
})

test('a bare number ("two") is a made shot but below auto-confirm (needs a tap)', () => {
  const r = parseVoice('two')
  assert.deepEqual(r.action, { kind: 'made', pts: 2 })
  assert.ok(r.confidence > 0 && r.confidence < CONFIDENT)
})

test('shooting foul is foulType shooting', () => {
  const r = parseVoice('shooting foul')
  assert.equal(r.action?.kind, 'foul')
  assert.equal((r.action as any).foulType, 'shooting')
})

test('"and one" is a shooting foul with madeBasket', () => {
  const r = parseVoice('and one')
  assert.equal((r.action as any).foulType, 'shooting')
  assert.equal((r.action as any).madeBasket, true)
  assert.equal((r.action as any).shotValue, 2)
})

test('technical / intentional / offensive fouls map to their type', () => {
  assert.equal((parseVoice('technical foul').action as any).foulType, 'technical')
  assert.equal((parseVoice('intentional foul').action as any).foulType, 'intentional')
  assert.equal((parseVoice('offensive foul').action as any).foulType, 'player_control')
})

test('"foul on 23" extracts the jersey as a string and reads confidently', () => {
  const r = parseVoice('foul on 23')
  assert.equal(r.action?.kind, 'foul')
  assert.equal((r.action as any).player, '23')
  assert.ok(r.confidence >= CONFIDENT)
})

test('spelled jerseys: "on twenty three" -> 23, "on seven" -> 7, "number fifteen" -> 15', () => {
  assert.equal((parseVoice('foul on twenty three').action as any).player, '23')
  assert.equal((parseVoice('foul on seven').action as any).player, '7')
  assert.equal((parseVoice('foul number fifteen').action as any).player, '15')
})

test('foul team: "on them" / "on us"', () => {
  assert.equal((parseVoice('foul on them number 12').action as any).on, 'them')
  assert.equal((parseVoice('we fouled').action as any).on, 'us')
})

test('a bare "foul" parses but below auto-confirm (who? what kind?)', () => {
  const r = parseVoice('foul')
  assert.equal(r.action?.kind, 'foul')
  assert.equal((r.action as any).foulType, 'common')
  assert.ok(r.confidence > 0 && r.confidence < CONFIDENT)
})

test('a bare "rebound" is a defensive rebound but needs a tap (off/def ambiguous)', () => {
  const r = parseVoice('rebound')
  assert.deepEqual(r.action, { kind: 'reb', off: false })
  assert.ok(r.confidence > 0 && r.confidence < CONFIDENT)
  assert.ok(r.note)
})

test('a free throw with no good/miss asks for confirmation', () => {
  const r = parseVoice('free throw')
  assert.deepEqual(r.action, { kind: 'ft', made: true })
  assert.ok(r.confidence < CONFIDENT)
})

test('shot openness rides along as row metadata, not in the Action', () => {
  assert.equal(parseVoice('made an open three').extra?.shot_contested, 'open')
  assert.equal(parseVoice('missed a contested two').extra?.shot_contested, 'contested')
  assert.equal(parseVoice('made it heavily contested').extra?.shot_contested, 'heavily_contested')
  // openness never leaks into the Action union
  assert.equal((parseVoice('made an open three').action as any).shot_contested, undefined)
})

test('gibberish returns no action, zero confidence, and a note', () => {
  const r = parseVoice('the quick brown fox')
  assert.equal(r.action, null)
  assert.equal(r.confidence, 0)
  assert.ok(r.note)
})

test('empty / whitespace returns a clean no-match', () => {
  assert.equal(parseVoice('   ').action, null)
  assert.equal(parseVoice('').confidence, 0)
})

test('casing and punctuation are ignored', () => {
  assert.deepEqual(parseVoice('  MADE, three!! ').action, { kind: 'made', pts: 3 })
})

test('the transcript is echoed back trimmed', () => {
  assert.equal(parseVoice('  turnover  ').transcript, 'turnover')
})
