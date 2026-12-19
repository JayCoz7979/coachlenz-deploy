// Labeled court for shot spots — Item 8 tests. Run: `npm test`.
// (a) tapping each zone records the EXACT stored shot_spot value from the Item 1 map;
// (b) "No spot / skip" logs the play with no spot and no other change;
// (c) the labels toggle defaults ON and persists across reload;
// (d) a voice play with a spot highlights the matching zone WITHOUT changing parse results.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  COURT_ZONES, applySpotToRow, labelFor, isShotSpot,
  loadCourtLabels, saveCourtLabels, COURT_LABELS_DEFAULT,
} from '../components/live/shotSpotCourt.ts'
import { parseVoice } from '../components/live/voiceGrammar.ts'
import { savePlays, loadPlays, newUid } from '../components/live/offline.ts'
import { pendingToFlush, applyFlushResult } from '../components/live/sync.ts'

// localStorage shim (per-device persistence), same pattern as sync.test.ts. Survives across
// loadCourtLabels() calls, so a second read models a page reload.
const store = new Map<string, string>()
;(globalThis as any).window = {
  localStorage: {
    getItem: (k: string) => (store.has(k) ? store.get(k)! : null),
    setItem: (k: string, v: string) => { store.set(k, v) },
    removeItem: (k: string) => { store.delete(k) },
  },
}

// The authoritative 12 ShotSpot values (voiceGrammar.ts ShotSpot union / Item 1 audit map).
const SHOT_SPOTS = [
  'left_wing', 'right_wing', 'top', 'left_corner', 'right_corner',
  'left_elbow', 'right_elbow', 'nail', 'paint', 'free_throw_line',
  'left_block', 'right_block',
].sort()

// ── 8(a): the court is a 1:1 cover of the stored vocabulary; a tap records that exact value ──
test('8a: zones map 1:1 onto the 12 stored ShotSpot values, no extras/dupes', () => {
  const vals = COURT_ZONES.map(z => z.value)
  assert.equal(new Set(vals).size, vals.length, 'no duplicate zone values')
  assert.deepEqual([...vals].sort(), SHOT_SPOTS, 'zones cover exactly the ShotSpot union')
})

test('8a: tapping a zone records exactly that stored shot_spot value', () => {
  for (const z of COURT_ZONES) {
    const row = applySpotToRow({ shot_result: 'Made', possession: 'us' }, z.value)
    assert.equal(row.shot_spot, z.value, `zone ${z.value} records its own value`)
    assert.ok(labelFor(z.value).length > 0, `zone ${z.value} has a plain label`)
    assert.ok(isShotSpot(z.value))
  }
})

// ── 8(b): "No spot / skip" logs the play with no spot and nothing else changed ──
test('8b: skip (no spot) leaves the play row byte-for-byte unchanged, no shot_spot', () => {
  const row = { shot_result: 'Made', possession: 'us', score_us: 2, score_them: 0, poss_event: { kind: 'made_fg' } }
  const skipped = applySpotToRow(row, undefined)
  assert.deepEqual(skipped, row, 'row is unchanged on skip')
  assert.ok(!('shot_spot' in skipped), 'no shot_spot added on skip')
  assert.deepEqual(applySpotToRow(row, null), row, 'null spot is also a clean skip')
})

// ── 8(c): labels toggle defaults ON and persists across reload ──
test('8c: labels default ON, and the per-device choice persists across reload', () => {
  store.clear()
  assert.equal(COURT_LABELS_DEFAULT, true)
  assert.equal(loadCourtLabels(), true, 'fresh device defaults to labels ON')
  saveCourtLabels(false)
  assert.equal(loadCourtLabels(), false, 'OFF persists (reload #1)')
  assert.equal(loadCourtLabels(), false, 'OFF still persists (reload #2)')
  saveCourtLabels(true)
  assert.equal(loadCourtLabels(), true, 'back ON persists')
})

// ── 8(d): a voice spot highlights the matching zone; parse is identical with or without it ──
const VOICE_SPOT_CASES: Array<[string, string]> = [
  ['made three left wing', 'left_wing'],
  ['made two right corner', 'right_corner'],
  ['made two left elbow', 'left_elbow'],
  ['made two in the paint', 'paint'],
  ['made two left block', 'left_block'],
]
test('8d: the parsed spot highlights its zone, and reading the highlight does not change parse', () => {
  for (const [say, spot] of VOICE_SPOT_CASES) {
    const before = parseVoice(say)
    assert.equal(before.extra?.spot, spot, `"${say}" parses spot ${spot}`)
    // The display court is driven PURELY by the already-parsed spot.
    const highlight = before.extra?.spot
    assert.ok(highlight && COURT_ZONES.some(z => z.value === highlight), 'highlight targets a real zone')
    assert.ok(labelFor(highlight!).length > 0, 'the highlighted zone shows its label')
    // Parsing again yields an identical result — the court is display-only, never a parse input.
    const after = parseVoice(say)
    assert.deepEqual(after, before, 'parse result unchanged by the highlight path')
  }
})

test('8d: a voice play with no spot highlights nothing (and still parses)', () => {
  const r = parseVoice('made two')
  assert.equal(r.extra?.spot, undefined, 'no spoken spot => no spot')
  assert.equal(labelFor(r.extra?.spot ?? null), '', 'nothing to highlight')
})

// ── Item 6 non-regression: a tapped spot rides the Phase 3 offline queue + flush unchanged ──
test('6a: a spotted play persists offline and flushes exactly like any play, keeping shot_spot', () => {
  store.clear()
  const sid = 'game-xyz'
  const uid = newUid()
  const play = applySpotToRow(
    { client_uid: uid, synced: false, shot_result: 'Made', possession: 'us', score_us: 2, poss_event: { kind: 'made_fg' } },
    'left_elbow',
  )
  savePlays(sid, [play])
  const reloaded = loadPlays(sid)                 // survives reload/restart (Phase 3 path)
  assert.equal(reloaded.length, 1)
  assert.equal(reloaded[0].shot_spot, 'left_elbow', 'shot_spot persisted offline')

  const toFlush = pendingToFlush(reloaded as any)  // queued like any unsynced play
  assert.equal(toFlush.length, 1)
  assert.equal((toFlush[0] as any).shot_spot, 'left_elbow', 'spot is sent to the server with the play')

  const flushed = applyFlushResult(reloaded as any, [uid], { [uid]: 'evt-1' })
  assert.equal(flushed[0].synced, true, 'marked synced on ack')
  assert.equal((flushed[0] as any).shot_spot, 'left_elbow', 'spot survives the flush ack')
})
