// Voice capture — tap to start, tap to stop (Items 1, 2, 3). Run: `npm test`. Fictional data only.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  startSession, onResult, requestStop, shouldResumeOnEnd, fullTranscript, captureSeconds, endSession,
} from '../components/live/voiceSession.ts'
import { parseVoice } from '../components/live/voiceGrammar.ts'
import { CALL_EXAMPLES } from '../components/live/voiceExamples.ts'

// ── Item 1: capture persists across a long play, resumes through a service-imposed end, and
//    ends ONLY on the stop tap, handing the complete transcript to the parser. ──
test('(1) listening persists ≥15s incl. pauses + a service end, ends only on stop, full transcript handed off', () => {
  let s = startSession(0)
  s = onResult(s, 'defense forces the turnover', '')     // ~t=2s, first final
  assert.equal(shouldResumeOnEnd(s), true)               // no stop tap → any end resumes
  // ~t=6s: the speech service ends the session itself (its own boundary). No stop tap yet:
  assert.equal(shouldResumeOnEnd(s), true)               // → invisible resume, capture continues
  s = onResult(s, '', 'bad')                             // ~t=9s: interim-only during the call
  assert.equal(shouldResumeOnEnd(s), true)
  s = onResult(s, 'bad pass going the other way', '')    // ~t=13s: second final after the pause
  assert.equal(shouldResumeOnEnd(s), true)               // still listening at 15s; nothing ended it
  assert.ok(captureSeconds(s, 15000) >= 15)              // the single listen spans ≥15s
  // the tracker taps stop → the next end finalizes, never resumes:
  s = requestStop(s)
  assert.equal(shouldResumeOnEnd(s), false)
  assert.equal(fullTranscript(s), 'defense forces the turnover bad pass going the other way')
  s = endSession(s)
  assert.equal(s.listening, false)
})

test('(1b) an interim word on screen at stop is included in the handed-off transcript', () => {
  let s = startSession(0)
  s = onResult(s, 'number 23 made a three', 'from the')  // interim trailing when stop is tapped
  s = requestStop(s)
  assert.equal(fullTranscript(s), 'number 23 made a three from the')
})

// ── Item 2: the FULL multi-fact transcript parses into ONE play, identical to the equivalent
//    short-form call, element for element — on the existing FROZEN grammar. ──
const P = (t: string) => parseVoice(t, { offSets: ['Horns'] })
test('(2) multi-fact transcript == short-form call, element for element (frozen grammar)', () => {
  const pairs: [string, string][] = [
    ['defense forces the turnover, bad pass', 'turnover bad pass'],                         // forced turnover w/ type
    ['number 10 made a three from the right wing out of Horns', '10 three made right wing Horns'], // made w/ spot + set
    ['shooting foul on number 12', 'shooting foul on 12'],                                   // foul w/ player
  ]
  for (const [long, short] of pairs) {
    const a = P(long), b = P(short)
    assert.deepEqual(a.action, b.action, `action mismatch: "${long}"`)
    assert.deepEqual(a.extra || {}, b.extra || {}, `extra mismatch: "${long}"`)
  }
})

// ── Item 3: EVERY "How to call plays" example parses to its intended play (frozen grammar). ──
test('(3) every How-to example phrase parses to its intended structured play', () => {
  assert.ok(CALL_EXAMPLES.length >= 6, 'one example per main play type')
  for (const ex of CALL_EXAMPLES) {
    const p = parseVoice(ex.say, { offSets: ex.offSets || [] })
    if (ex.want.action === null) {
      assert.equal(p.action, null, `${ex.type}: expected a set-only tag (no play)`)
    } else {
      assert.ok(p.action, `${ex.type}: expected an action for "${ex.say}"`)
      for (const k of Object.keys(ex.want.action)) {
        assert.equal((p.action as any)[k], (ex.want.action as any)[k], `${ex.type}: action.${k}`)
      }
    }
    const wx = ex.want.extra || {}, px: any = p.extra || {}
    for (const k of Object.keys(wx)) assert.equal(px[k], (wx as any)[k], `${ex.type}: extra.${k}`)
  }
})
