// LAST PLAYS strip spot labels — Item 2 tests. Run: `npm test`.
// (a) a play WITH a spot shows its label in the LAST PLAYS strip line;
// (b) a play WITHOUT a spot renders in the strip exactly as before (byte-identical);
// (c) the full Play Log rendering is unchanged (playSummary ignores shot_spot; the strip uses
//     the SAME label source, labelFor, the Play Log chip uses).
// Fictional data only. Node strips the TS types of these modules natively; no extra dependency.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { playSummary } from '../components/live/logic.ts'
import { withSpotLabel, labelFor } from '../components/live/shotSpotCourt.ts'

// A basketball possession play, shaped like the ones the strip renders (playSummary(p, true)).
// Mirrors Knight Rider's live example: a possession line that in the Play Log also carries a
// spot label, but in the strip did not.
const spottedPlay = {
  ball_entry: 'OFF poss', shot_zone: 'paint', possession_result: '2 pts',
  shooter_jersey: '5', shot_spot: 'left_elbow',
}
const unspottedPlay = {
  ball_entry: 'OFF poss', shot_zone: 'paint', possession_result: '2 pts', shooter_jersey: '5',
}

// The strip builds each line exactly as page.tsx does:
//   last3 = plays.slice(-3).reverse().map(p => withSpotLabel(playSummary(p, true), p.shot_spot))
const stripLine = (p: Record<string, any>) => withSpotLabel(playSummary(p, true), p.shot_spot)

test('(a) a spotted play shows its spot label in the LAST PLAYS strip line', () => {
  const base = playSummary(spottedPlay, true)
  const line = stripLine(spottedPlay)
  const label = labelFor('left_elbow')

  assert.equal(label, 'Left elbow')                 // same human label the Play Log uses
  assert.ok(line.includes(label), `strip line "${line}" should contain the spot label`)
  assert.equal(line, `${base} · ${label}`)          // appended with the strip's own " · " join
  assert.ok(line.length > base.length)              // the label actually added something
})

test('(b) an unspotted play renders in the strip exactly as before (byte-identical)', () => {
  const base = playSummary(unspottedPlay, true)

  // The real call path: p.shot_spot is undefined for an unspotted play.
  assert.equal(stripLine(unspottedPlay), base)
  // And every empty-ish spot value leaves the line untouched, never a dangling " · ".
  for (const empty of [undefined, null, '', 'not_a_real_zone']) {
    assert.equal(withSpotLabel(base, empty as any), base)
    assert.ok(!withSpotLabel(base, empty as any).endsWith(' · '))
  }
})

test('(c) the full Play Log rendering is unchanged by this task', () => {
  // The Play Log line text comes from playSummary; this task did not touch it, and playSummary
  // does not read shot_spot — so adding a spot to a play does not change its Play Log text.
  const withSpot = playSummary(spottedPlay, true)
  const withoutSpot = playSummary(unspottedPlay, true)
  assert.equal(withSpot, withoutSpot)

  // The Play Log chip and the strip draw the label from the SAME source (labelFor of the stored
  // ShotSpot), so the two surfaces always agree on the text.
  assert.equal(labelFor(spottedPlay.shot_spot as any), 'Left elbow')
  assert.equal(stripLine(spottedPlay).endsWith(labelFor(spottedPlay.shot_spot as any)), true)
})
