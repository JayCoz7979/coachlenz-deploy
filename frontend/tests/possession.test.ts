// Possession state machine tests. Run: `npm test` (Node >= 22.18 strips types natively).
// Covers every flip rule in the Phase 1 spec.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  initialState, applyEvent, allowedKinds, other, newTimeline, step, undo, current,
  type PossessionState, type LoggerEvent, type GameFormat,
} from '../components/live/possession.ts'

const run = (s: PossessionState, ...events: LoggerEvent[]) => events.reduce(applyEvent, s)

test('opening tip sets possession and points the arrow at the other team', () => {
  const s = applyEvent(initialState(), { kind: 'opening_tip', possession: 'them' })
  assert.equal(s.possession, 'them')
  assert.equal(s.arrow, 'us')
})

test('made field goal flips possession', () => {
  const s = run(initialState({ possession: 'us' }), { kind: 'made_fg' })
  assert.equal(s.possession, 'them')
})

test('turnover flips possession (type is carried on the play, not the reducer)', () => {
  assert.equal(run(initialState({ possession: 'us' }), { kind: 'turnover' }).possession, 'them')
  assert.equal(run(initialState({ possession: 'them' }), { kind: 'turnover' }).possession, 'us')
})

test('missed shot opens a rebound pending tagged with the shooter and blocks everything else', () => {
  const s = run(initialState({ possession: 'us' }), { kind: 'missed_shot' })
  assert.deepEqual(s.reboundPending, { shooter: 'us' })
  assert.deepEqual(allowedKinds(s), ['rebound', 'foul'])
  // Any non-rebound, non-foul event is a no-op while pending.
  assert.equal(applyEvent(s, { kind: 'made_fg' }), s)
  assert.equal(applyEvent(s, { kind: 'turnover' }), s)
  assert.equal(applyEvent(s, { kind: 'held_ball' }), s)
})

test('defensive rebound flips, offensive rebound stays (normal miss)', () => {
  const miss = run(initialState({ possession: 'us' }), { kind: 'missed_shot' })
  assert.equal(applyEvent(miss, { kind: 'rebound', rebound: 'defensive' }).possession, 'them')
  assert.equal(applyEvent(miss, { kind: 'rebound', rebound: 'offensive' }).possession, 'us')
  // rebound clears the pending state
  assert.equal(applyEvent(miss, { kind: 'rebound', rebound: 'offensive' }).reboundPending, null)
})

test('a foul logged during rebound-pending records the foul but does NOT clear the pending state', () => {
  const miss = run(initialState({ possession: 'us' }), { kind: 'missed_shot' })
  const after = applyEvent(miss, { kind: 'foul', foulType: 'common', on: 'them', player: '23' })
  assert.deepEqual(after.reboundPending, { shooter: 'us' }) // still pending
  assert.equal(after.teamFouls.them, 1)                     // foul still counted
  assert.equal(after.playerFouls['them#23'], 1)
})

test('free throws: possession flips only on the FINAL made free throw of a two-shot trip', () => {
  // shooting foul on the shooter (us), missed shot -> 2 shots
  const trip = run(initialState({ possession: 'us' }),
    { kind: 'foul', foulType: 'shooting', on: 'them', shotValue: 2 })
  assert.equal(trip.ftTrip?.attempts, 2)
  const after1 = applyEvent(trip, { kind: 'free_throw', made: true })
  assert.equal(after1.possession, 'us')     // first make does NOT flip
  assert.equal(after1.ftTrip?.taken, 1)
  const after2 = applyEvent(after1, { kind: 'free_throw', made: true })
  assert.equal(after2.possession, 'them')   // final make sends the ball to the other team
  assert.equal(after2.ftTrip, null)
})

test('a missed FINAL free throw opens a rebound tagged with the shooter', () => {
  const trip = run(initialState({ possession: 'us' }),
    { kind: 'foul', foulType: 'shooting', on: 'them', shotValue: 2 },
    { kind: 'free_throw', made: true })
  const miss2 = applyEvent(trip, { kind: 'free_throw', made: false })
  assert.deepEqual(miss2.reboundPending, { shooter: 'us' })
  assert.equal(miss2.ftTrip, null)
})

test('and-1: made basket flips; the bonus make changes nothing; a bonus MISS rebound returns to the SCORING team', () => {
  // us scores and is fouled: made_fg flips to them, then the and-1 FT trip (shooter = us)
  const base = run(initialState({ possession: 'us' }),
    { kind: 'made_fg' },                                        // flips to them
    { kind: 'foul', foulType: 'shooting', on: 'them', madeBasket: true })
  assert.equal(base.possession, 'them')
  assert.equal(base.ftTrip?.andOne, true)
  assert.equal(base.ftTrip?.attempts, 1)
  // Made and-1: nothing changes (already flipped).
  assert.equal(applyEvent(base, { kind: 'free_throw', made: true }).possession, 'them')
  // Missed and-1 -> rebound pending tagged with the scoring team (us).
  const miss = applyEvent(base, { kind: 'free_throw', made: false })
  assert.deepEqual(miss.reboundPending, { shooter: 'us' })
  // Offensive rebound returns the ball to the scoring team, NOT the defenders.
  assert.equal(applyEvent(miss, { kind: 'rebound', rebound: 'offensive' }).possession, 'us')
  assert.equal(applyEvent(miss, { kind: 'rebound', rebound: 'defensive' }).possession, 'them')
})

test('technical foul: shots are dead-ball — no flip on a make, no rebound on a miss, ball to the offended team', () => {
  const s = run(initialState({ possession: 'us' }),
    { kind: 'foul', foulType: 'technical', on: 'them', player: '5' })
  assert.equal(s.ftTrip?.deadBall, true)
  assert.equal(s.ftTrip?.attempts, 2)
  assert.equal(s.teamFouls.them, 1)
  // miss then make: no rebound ever opens, and the ball goes to the shooting (offended) team.
  const t1 = applyEvent(s, { kind: 'free_throw', made: false })
  assert.equal(t1.reboundPending, null)
  const t2 = applyEvent(t1, { kind: 'free_throw', made: true })
  assert.equal(t2.reboundPending, null)
  assert.equal(t2.possession, 'us')   // offended team (other than the fouling team)
  assert.equal(t2.ftTrip, null)
  // and a missed FINAL technical still awards the ball, never a rebound.
  const bothMiss = run(s, { kind: 'free_throw', made: false }, { kind: 'free_throw', made: false })
  assert.equal(bothMiss.reboundPending, null)
  assert.equal(bothMiss.possession, 'us')
})

test('intentional/flagrant: shots then possession to the offended team, no rebound on a miss', () => {
  const s = run(initialState({ possession: 'us' }),
    { kind: 'foul', foulType: 'intentional', on: 'us' })   // us fouls; them shoots + gets ball
  assert.equal(s.ftTrip?.shooter, 'them')
  const done = run(s, { kind: 'free_throw', made: false }, { kind: 'free_throw', made: false })
  assert.equal(done.reboundPending, null)
  assert.equal(done.possession, 'them')
})

test('player-control foul (Night Rider ruling): counts toward the team total, shoots nothing even in the bonus, flips', () => {
  // A player-control foul is a personal foul: it increments the fouling team's team-foul
  // total (that total drives the bonus for LATER fouls), but it never awards free throws
  // itself and the ball turns over.
  const s = run(initialState({ possession: 'us' }),
    { kind: 'foul', foulType: 'player_control', on: 'us', player: '12' })
  assert.equal(s.ftTrip, null)             // no free throws
  assert.equal(s.possession, 'them')       // turnover: possession flips
  assert.equal(s.teamFouls.us, 1)          // DOES count toward the team total
  assert.equal(s.playerFouls['us#12'], 1)  // charged to the player

  // Even when the team is already in bonus territory, a player-control foul shoots nothing
  // and still increments the count.
  const inBonus = initialState({ format: 'quarters_4', possession: 'us' })
  inBonus.teamFouls.us = 5
  const s2 = applyEvent(inBonus, { kind: 'foul', foulType: 'player_control', on: 'us' })
  assert.equal(s2.ftTrip, null)            // no bonus shots for a player-control foul
  assert.equal(s2.teamFouls.us, 6)         // still counts
  assert.equal(s2.possession, 'them')      // still a turnover
})

test('player-control fouls accrue to the team total and push a later common foul into the bonus', () => {
  // Four player-control fouls by "them" (on defenseless offense won't happen, but the count
  // is per-team) bring them to 4; a 5th common foul by them then triggers the NFHS bonus.
  let s = initialState({ format: 'quarters_4', possession: 'us' })
  for (let i = 0; i < 4; i++) {
    // alternate: them commits a player-control foul while they have the ball
    s = applyEvent({ ...s, possession: 'them' }, { kind: 'foul', foulType: 'player_control', on: 'them' })
  }
  assert.equal(s.teamFouls.them, 4)
  // now with us on offense, a common foul by them is the 5th -> two-shot bonus
  s = applyEvent({ ...s, possession: 'us' }, { kind: 'foul', foulType: 'common', on: 'them' })
  assert.equal(s.teamFouls.them, 5)
  assert.equal(s.ftTrip?.attempts, 2)
})

test('NFHS quarters_4: no bonus through 4 team fouls, two shots on the 5th, no 1-and-1, reset each quarter', () => {
  let s = initialState({ format: 'quarters_4', possession: 'us' })
  for (let i = 0; i < 4; i++) s = applyEvent(s, { kind: 'foul', foulType: 'common', on: 'them' })
  assert.equal(s.ftTrip, null)             // fouls 1-4: no free throws
  assert.equal(s.possession, 'us')         // possession unchanged on a non-bonus common foul
  s = applyEvent(s, { kind: 'foul', foulType: 'common', on: 'them' }) // 5th
  assert.equal(s.ftTrip?.attempts, 2)
  assert.equal(s.ftTrip?.oneAndOne, false) // NFHS has no 1-and-1
  // finish the trip, then a new quarter resets team fouls
  s = run(s, { kind: 'free_throw', made: true }, { kind: 'free_throw', made: true }, { kind: 'end_period' })
  assert.equal(s.teamFouls.them, 0)
  assert.equal(s.period, 2)
  s = applyEvent(s, { kind: 'foul', foulType: 'common', on: 'them' }) // 1st of the new quarter
  assert.equal(s.ftTrip, null)             // back out of the bonus
})

test('halves_2 (NCAA men): 1-and-1 on the 7th team foul, double bonus on the 10th', () => {
  let s = initialState({ format: 'halves_2', possession: 'us' })
  for (let i = 0; i < 6; i++) s = applyEvent(s, { kind: 'foul', foulType: 'common', on: 'them' })
  assert.equal(s.ftTrip, null)             // through 6: no bonus
  s = applyEvent(s, { kind: 'foul', foulType: 'common', on: 'them' }) // 7th
  assert.equal(s.ftTrip?.oneAndOne, true)
  assert.equal(s.ftTrip?.attempts, 2)
})

test('halves_2 1-and-1: a missed front end ends the trip with a live ball (rebound to the shooter side)', () => {
  let s = initialState({ format: 'halves_2', possession: 'us' })
  for (let i = 0; i < 7; i++) s = applyEvent(s, { kind: 'foul', foulType: 'common', on: 'them' })
  assert.equal(s.ftTrip?.oneAndOne, true)
  const missFront = applyEvent(s, { kind: 'free_throw', made: false })
  assert.equal(missFront.ftTrip, null)
  assert.deepEqual(missFront.reboundPending, { shooter: 'us' })  // shooter = other(them)
  // made front end keeps the bonus (2nd) shot alive
  const madeFront = applyEvent(s, { kind: 'free_throw', made: true })
  assert.equal(madeFront.ftTrip?.taken, 1)
  assert.equal(madeFront.reboundPending, null)
})

test('halves_2 double bonus on the 10th team foul (no 1-and-1)', () => {
  let s = initialState({ format: 'halves_2', possession: 'us' })
  for (let i = 0; i < 10; i++) s = applyEvent(s, { kind: 'foul', foulType: 'common', on: 'them' })
  assert.equal(s.ftTrip?.attempts, 2)
  assert.equal(s.ftTrip?.oneAndOne, false)
})

test('halves_2: team fouls reset at the half break', () => {
  let s = initialState({ format: 'halves_2', possession: 'us' })
  for (let i = 0; i < 7; i++) s = applyEvent(s, { kind: 'foul', foulType: 'common', on: 'them' })
  assert.equal(s.teamFouls.them, 7)
  assert.equal(s.ftTrip?.oneAndOne, true)          // the 7th opened a 1-and-1
  // The reducer refuses to end the half while a free-throw trip is live, so resolve it first.
  s = run(s, { kind: 'free_throw', made: true }, { kind: 'free_throw', made: true })
  assert.equal(s.ftTrip, null)
  s = applyEvent(s, { kind: 'end_period' })        // end of the first half
  assert.equal(s.period, 2)
  assert.deepEqual(s.teamFouls, { us: 0, them: 0 }) // reset for the second half
  // first common foul of the second half is back out of the bonus (no 1-and-1 yet)
  s = applyEvent(s, { kind: 'foul', foulType: 'common', on: 'them' })
  assert.equal(s.ftTrip, null)
})

test('held ball goes to the arrow team and toggles the arrow — at both levels', () => {
  for (const format of ['quarters_4', 'halves_2'] as GameFormat[]) {
    let s = initialState({ format, possession: 'us', arrow: 'us' })
    s = applyEvent(s, { kind: 'held_ball' })
    assert.equal(s.possession, 'us')
    assert.equal(s.arrow, 'them')
    s = applyEvent(s, { kind: 'held_ball' })
    assert.equal(s.possession, 'them')
    assert.equal(s.arrow, 'us')
  }
})

test('UNDO restores the exact prior state, including a rebound-pending', () => {
  const tl0 = newTimeline(initialState({ possession: 'us' }))
  const beforeMiss = current(tl0)
  const tl1 = step(tl0, { kind: 'missed_shot' })
  assert.deepEqual(current(tl1).reboundPending, { shooter: 'us' })
  // undo the miss -> exactly the pre-miss state
  assert.deepStrictEqual(current(undo(tl1)), beforeMiss)
  // resolve the rebound, then undo back to the pending state exactly
  const pending = current(tl1)
  const tl2 = step(tl1, { kind: 'rebound', rebound: 'defensive' })
  assert.equal(current(tl2).possession, 'them')
  assert.deepStrictEqual(current(undo(tl2)), pending)
})

test('UNDO never pops the initial state and a no-op event is never pushed', () => {
  const tl = newTimeline(initialState({ possession: 'us' }))
  assert.equal(undo(tl).states.length, 1)
  // a disallowed event while pending does not grow the timeline
  const miss = step(tl, { kind: 'missed_shot' })
  const same = step(miss, { kind: 'made_fg' })   // no-op while pending
  assert.equal(same.states.length, miss.states.length)
})

test('other() swaps teams', () => {
  assert.equal(other('us'), 'them')
  assert.equal(other('them'), 'us')
})
