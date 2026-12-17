// Phase 2 — Voice grammar tests. Run: `npm test` (Node >= 22.18 strips types natively).
// Covers every grammar rule in the Phase 2 voice-capture brief §BUILD (constrained local
// grammar), the three confidence tiers (auto-confirm / needs-tap / no-match), roster-number
// (jersey) extraction, shot spots, openness, inbound side, fast break, assist/steal/block
// credits, turnover-by-type, and the acceptance-item-1 twenty-play batch (>= 19 correct).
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

// ── Bare points / numbers ──────────────────────────────────────────────────
test('a bare points word ("three") is a made 3 but needs a tap (confirm the points)', () => {
  const r = parseVoice('three')
  assert.deepEqual(r.action, { kind: 'made', pts: 3 })
  assert.ok(r.confidence > 0 && r.confidence < CONFIDENT)
})

test('a bare points word ("two") is a made shot but below auto-confirm (needs a tap)', () => {
  const r = parseVoice('two')
  assert.deepEqual(r.action, { kind: 'made', pts: 2 })
  assert.ok(r.confidence > 0 && r.confidence < CONFIDENT)
})

test('a bare roster number alone is ambiguous: no action, but a helpful note', () => {
  const r = parseVoice('thirteen')
  assert.equal(r.action, null)
  assert.equal(r.confidence, 0)
  assert.ok(r.note)
})

// ── Fouls ──────────────────────────────────────────────────────────────────
test('shooting foul is foulType shooting', () => {
  const r = parseVoice('shooting foul')
  assert.equal(r.action?.kind, 'foul')
  assert.equal((r.action as any).foulType, 'shooting')
})

test('"and one" is a shooting foul with madeBasket and a 2pt basket', () => {
  const r = parseVoice('and one')
  assert.equal((r.action as any).foulType, 'shooting')
  assert.equal((r.action as any).madeBasket, true)
  assert.equal((r.action as any).shotValue, 2)
})

test('"and one from three" is a shooting foul on a 3pt basket', () => {
  const r = parseVoice('and one from three')
  assert.equal((r.action as any).foulType, 'shooting')
  assert.equal((r.action as any).shotValue, 3)
  assert.equal((r.action as any).madeBasket, true)
})

test('technical / intentional / offensive fouls map to their type', () => {
  assert.equal((parseVoice('technical foul').action as any).foulType, 'technical')
  assert.equal((parseVoice('intentional foul').action as any).foulType, 'intentional')
  assert.equal((parseVoice('flagrant foul').action as any).foulType, 'intentional')
  assert.equal((parseVoice('offensive foul').action as any).foulType, 'player_control')
  assert.equal((parseVoice('charge').action as any).foulType, 'player_control')
})

test('"offensive foul on 5" attributes the player (player-control uses the number)', () => {
  const r = parseVoice('offensive foul on 5')
  assert.equal((r.action as any).foulType, 'player_control')
  assert.equal((r.action as any).player, '5')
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

test('the leading jersey on a shooting foul rides as row metadata (the fouled shooter)', () => {
  const r = parseVoice('13 shooting foul')
  assert.equal((r.action as any).foulType, 'shooting')
  assert.equal(r.extra?.jersey, '13')
})

test('a bare "foul" parses but below auto-confirm (who? what kind?)', () => {
  const r = parseVoice('foul')
  assert.equal(r.action?.kind, 'foul')
  assert.equal((r.action as any).foulType, 'common')
  assert.ok(r.confidence > 0 && r.confidence < CONFIDENT)
})

// ── Rebounds ─────────────────────────────────────────────────────────────────
test('a bare "rebound" is a defensive rebound but needs a tap (off/def ambiguous)', () => {
  const r = parseVoice('rebound')
  assert.deepEqual(r.action, { kind: 'reb', off: false })
  assert.ok(r.confidence > 0 && r.confidence < CONFIDENT)
  assert.ok(r.note)
})

test('an offensive rebound carries the rebounder jersey when spoken', () => {
  const r = parseVoice('offensive rebound 23')
  assert.deepEqual(r.action, { kind: 'reb', off: true })
  assert.equal(r.extra?.jersey, '23')
})

// ── Free throws ──────────────────────────────────────────────────────────────
test('a free throw with no good/miss asks for confirmation', () => {
  const r = parseVoice('free throw')
  assert.deepEqual(r.action, { kind: 'ft', made: true })
  assert.ok(r.confidence < CONFIDENT)
})

// ── Shot spots ───────────────────────────────────────────────────────────────
const SPOT_CASES: Array<[string, string]> = [
  ['made three left wing', 'left_wing'],
  ['made three right wing', 'right_wing'],
  ['made two left corner', 'left_corner'],
  ['made two right corner', 'right_corner'],
  ['made two left elbow', 'left_elbow'],
  ['made two right elbow', 'right_elbow'],
  ['made two left block', 'left_block'],
  ['made two right block', 'right_block'],
  ['made three top of the key', 'top'],
  ['made two from the nail', 'nail'],
  ['made two from the free throw line', 'free_throw_line'],
  ['made two in the paint', 'paint'],
]
for (const [say, spot] of SPOT_CASES) {
  test(`spot: "${say}" -> ${spot}`, () => {
    assert.equal(parseVoice(say).extra?.spot, spot)
  })
}

test('the word "block" as a verb is a blocked shot, not the paint spot', () => {
  const r = parseVoice('blocked by 6')
  assert.deepEqual(r.action, { kind: 'missed' })
  assert.equal(r.extra?.block_jersey, '6')
  assert.equal(r.extra?.spot, undefined)
})

// ── Openness (shot_contested) ────────────────────────────────────────────────
test('shot openness rides along as row metadata, not in the Action', () => {
  assert.equal(parseVoice('made an open three').extra?.shot_contested, 'open')
  assert.equal(parseVoice('missed a contested two').extra?.shot_contested, 'contested')
  assert.equal(parseVoice('made it heavily contested').extra?.shot_contested, 'heavily_contested')
  // openness never leaks into the Action union
  assert.equal((parseVoice('made an open three').action as any).shot_contested, undefined)
})

// ── Inbound side (BLOB/SLOB) — only in an inbound context ─────────────────────
test('inbound side is read only when an inbound context is present', () => {
  assert.equal(parseVoice('sideline out left').extra?.inbound_side, 'left')
  assert.equal(parseVoice('inbound from the right').extra?.inbound_side, 'right')
  assert.equal(parseVoice('blob from the baseline').extra?.inbound_side, 'baseline')
  // a bare direction with no inbound context is NOT a side
  assert.equal(parseVoice('made three from the left').extra?.inbound_side, undefined)
})

test('inbound side rides onto the scoring play it precedes', () => {
  const r = parseVoice('sideline out left 23 made three')
  assert.deepEqual(r.action, { kind: 'made', pts: 3 })
  assert.equal(r.extra?.inbound_side, 'left')
  assert.equal(r.extra?.jersey, '23')
})

// ── Fast break ───────────────────────────────────────────────────────────────
test('fast break is captured as row metadata', () => {
  assert.equal(parseVoice('made two fast break').extra?.fast_break, true)
  assert.equal(parseVoice('layup in transition').extra?.fast_break, true)
})

// ── Assist / steal / block credits ────────────────────────────────────────────
test('assist credit: "made three assisted by 5"', () => {
  const r = parseVoice('made three assisted by 5')
  assert.deepEqual(r.action, { kind: 'made', pts: 3 })
  assert.equal(r.extra?.assist_jersey, '5')
})

test('steal is a forced turnover that credits the defender', () => {
  const r = parseVoice('steal by seven')
  assert.deepEqual(r.action, { kind: 'turnover' })
  assert.equal(r.extra?.turnover_type, 'steal')
  assert.equal(r.extra?.steal_jersey, '7')
})

test('block is a missed FG that credits the defender', () => {
  const r = parseVoice('block by 6')
  assert.deepEqual(r.action, { kind: 'missed' })
  assert.equal(r.extra?.block_jersey, '6')
})

// ── Turnover by type ──────────────────────────────────────────────────────────
const TO_CASES: Array<[string, string]> = [
  ['turnover bad pass', 'bad_pass'],
  ['traveling', 'travel'],
  ['double dribble', 'double_dribble'],
  ['stepped out of bounds', 'out_of_bounds'],
  ['shot clock violation', 'shot_clock'],
  ['three seconds', 'three_seconds'],
  ['lost ball', 'lost_ball'],
]
for (const [say, type] of TO_CASES) {
  test(`turnover type: "${say}" -> ${type}`, () => {
    const r = parseVoice(say)
    assert.deepEqual(r.action, { kind: 'turnover' })
    assert.equal(r.extra?.turnover_type, type)
  })
}

// ── Jersey on a made/missed field goal ────────────────────────────────────────
test('leading roster number on a made shot is captured', () => {
  const r = parseVoice('13 made two')
  assert.deepEqual(r.action, { kind: 'made', pts: 2 })
  assert.equal(r.extra?.jersey, '13')
})

test('a lone leading "two"/"three" is points, not a jersey', () => {
  assert.equal(parseVoice('made two').extra?.jersey, undefined)
})

// ── Housekeeping ──────────────────────────────────────────────────────────────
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

// ── Acceptance item 1: 20 spoken plays, >= 19 parse to the correct structured play ──
// Every action and modifier from the brief, as a coach would actually say them.
test('acceptance #1: 20 plays, >= 19 parse correctly with no typing', () => {
  const PLAYS: Array<[string, any]> = [
    ['13 made two', { kind: 'made', pts: 2 }],
    ['23 made a three from the left wing', { kind: 'made', pts: 3 }],
    ['5 missed a layup', { kind: 'missed' }],
    ['open look missed from the right corner', { kind: 'missed' }],
    ['turnover bad pass', { kind: 'turnover' }],
    ['travel', { kind: 'turnover' }],
    ['steal by 7', { kind: 'turnover' }],
    ['offensive rebound 23', { kind: 'reb', off: true }],
    ['defensive rebound', { kind: 'reb', off: false }],
    ['shooting foul on 12', { kind: 'foul', foulType: 'shooting', shotValue: 2, player: '12' }],
    ['and one on 23', { kind: 'foul', foulType: 'shooting', shotValue: 2, madeBasket: true, player: '23' }],
    ['foul on them number 4', { kind: 'foul', foulType: 'common', on: 'them', player: '4' }],
    ['technical foul on 5', { kind: 'foul', foulType: 'technical', player: '5' }],
    ['block by 6', { kind: 'missed' }],
    ['free throw good', { kind: 'ft', made: true }],
    ['free throw missed', { kind: 'ft', made: false }],
    ['we won the tip', { kind: 'tip', possession: 'us' }],
    ['they won the tip', { kind: 'tip', possession: 'them' }],
    ['jump ball', { kind: 'held' }],
    ['end of the quarter', { kind: 'endPeriod' }],
  ]
  let correct = 0
  let autoConfirm = 0
  const wrong: string[] = []
  for (const [say, expected] of PLAYS) {
    const r = parseVoice(say)
    try {
      assert.deepEqual(r.action, expected)
      correct++
      if (r.confidence >= CONFIDENT) autoConfirm++
    } catch {
      wrong.push(`${say} -> ${JSON.stringify(r.action)} (wanted ${JSON.stringify(expected)})`)
    }
  }
  assert.ok(correct >= 19, `only ${correct}/20 parsed correctly; misses: ${wrong.join(' | ')}`)
  assert.ok(autoConfirm >= 19, `only ${autoConfirm}/20 reached auto-confirm confidence`)
})

// ── Phase 2 set tagging + 5-second turnover (the coaching layer) ─────────────────

test('5-second is its own turnover type, distinct from 3-in-the-key', () => {
  const r = parseVoice('turnover five second violation')
  assert.deepEqual(r.action, { kind: 'turnover' })
  assert.equal(r.extra?.turnover_type, 'five_second')
  const r2 = parseVoice('5 second call')
  assert.equal(r2.extra?.turnover_type, 'five_second')
  // three-seconds stays three_seconds (not swallowed by the 5-second branch)
  assert.equal(parseVoice('three seconds in the lane').extra?.turnover_type, 'three_seconds')
})

test('defensive sets the coach reads out map to the constrained labels', () => {
  const DEFS: Array<[string, string]> = [
    ['they are in a two three zone', '2-3 Zone'],
    ['they went three two', '3-2 Zone'],
    ['one three one trap', '1-3-1'],
    ['they are playing man to man', 'Man'],
    ['box and one on our shooter', 'Box-and-One'],
    ['triangle and two', 'Triangle-and-Two'],
    ['full court press', 'Full-Court Press'],
    ['half court trap', 'Half-Court Press'],
    ['two one two', '2-1-2'],
  ]
  for (const [say, label] of DEFS) {
    assert.equal(parseVoice(say).extra?.def_set, label, `"${say}" should tag def_set=${label}`)
  }
})

test('offensive sets: seeds resolve, and a team\'s own added name joins the grammar', () => {
  assert.equal(parseVoice('we ran horns').extra?.off_set, 'Horns')
  assert.equal(parseVoice('motion offense').extra?.off_set, 'Motion')
  assert.equal(parseVoice('four out one in').extra?.off_set, '4-Out')
  // a custom team set ("Chin") only resolves when passed in opts
  assert.equal(parseVoice('we ran chin').extra?.off_set, undefined)
  assert.equal(parseVoice('we ran chin', { offSets: ['Chin'] }).extra?.off_set, 'Chin')
})

test('a set-only utterance logs no play but tags the possession (action null + set in extra)', () => {
  const r = parseVoice('they are in a two three zone')
  assert.equal(r.action, null)         // no play to log — the caller tags the possession
  assert.equal(r.extra?.def_set, '2-3 Zone')
  // A clean set call carries real confidence; the chip auto-tags it (it logs no play, so
  // there is nothing to review) rather than forcing a tap.
  assert.ok(r.confidence >= 0.8, `set-only confidence ${r.confidence} should read confidently`)
})

test('a play AND a set in one breath: both the action and the set tag come through', () => {
  const r = parseVoice('man to man, we ran horns, 13 made two')
  assert.deepEqual(r.action, { kind: 'made', pts: 2 })
  assert.equal(r.extra?.def_set, 'Man')
  assert.equal(r.extra?.off_set, 'Horns')
  assert.equal(r.extra?.jersey, '13')
})

test('acceptance #5: sets named on 10 possessions -> def_set populated on >= 9', () => {
  // The 10 defensive calls a coach would speak across a half. The grammar must resolve
  // defensive_set on at least 9 so the halftime sheet is not forced into results-based
  // labeling (the <50% guard in halftime_loop). Sticky-carry in the logger only widens this.
  const POSSESSIONS = [
    'man to man', 'they switched to a two three', 'back in man',
    'they are pressing full court', 'one three one zone', 'box and one on 23',
    'three two zone', 'half court trap', 'man to man denial', 'triangle and two',
  ]
  const populated = POSSESSIONS.filter(s => !!parseVoice(s).extra?.def_set).length
  assert.ok(populated >= 9, `only ${populated}/10 possessions tagged a defensive_set`)
})
