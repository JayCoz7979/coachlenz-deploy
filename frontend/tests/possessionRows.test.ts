import { test } from 'node:test'
import assert from 'node:assert/strict'
import { initialState, applyEvent, type PossessionState } from '../components/live/possession.ts'
import { plan, buttonsFor, type Action } from '../components/live/possessionRows.ts'

// Drive a sequence of actions through plan()+applyEvent(), summing points, to mimic the screen.
function run(start: PossessionState, actions: Action[]) {
  let state = start
  let us = 0, them = 0
  const rows: Record<string, any>[] = []
  for (const a of actions) {
    const p = plan(state, a)
    us += p.points.us; them += p.points.them
    rows.push(p.row)
    state = applyEvent(state, p.event)
  }
  return { state, us, them, rows }
}

test('made 2 scores for the team in possession and flips the ball', () => {
  const r = run(initialState({ possession: 'us' }), [{ kind: 'made', pts: 2 }])
  assert.equal(r.us, 2); assert.equal(r.them, 0)
  assert.equal(r.state.possession, 'them')
  assert.equal(r.rows[0].possession_result, '2 pts')
})

test('their made 3 adds to their score as "Gave Up 3"', () => {
  const r = run(initialState({ possession: 'them' }), [{ kind: 'made', pts: 3 }])
  assert.equal(r.them, 3); assert.equal(r.us, 0)
  assert.equal(r.state.possession, 'us')
  assert.equal(r.rows[0].result, 'Gave Up 3')
})

test('missed shot then defensive rebound flips the ball, no points', () => {
  const r = run(initialState({ possession: 'us' }), [{ kind: 'missed' }, { kind: 'reb', off: false }])
  assert.equal(r.us, 0)
  assert.equal(r.state.possession, 'them')
  assert.equal(r.state.reboundPending, null)
  assert.equal(r.rows[1].result, 'Defensive Rebound')
})

test('missed shot then offensive rebound keeps the ball with the shooter', () => {
  const r = run(initialState({ possession: 'us' }), [{ kind: 'missed' }, { kind: 'reb', off: true }])
  assert.equal(r.state.possession, 'us')
  assert.equal(r.rows[1].offensive_rebound, true)
})

test('while a rebound is pending, only rebound buttons show', () => {
  let s = initialState({ possession: 'us' })
  s = applyEvent(s, { kind: 'missed_shot' })
  const b = buttonsFor(s, true)
  assert.equal(b.group, 'rebound')
  assert.equal(b.primary.length, 2)
})

test('turnover flips possession with no points', () => {
  const r = run(initialState({ possession: 'them' }), [{ kind: 'turnover' }])
  assert.equal(r.them, 0); assert.equal(r.us, 0)
  assert.equal(r.state.possession, 'us')
  assert.equal(r.rows[0].result, 'Stop - Turnover')
})

test('NFHS two-shot bonus: 5th common foul, both FTs made = 2 points, ball flips', () => {
  // Fouls are committed by the team NOT in possession. With us on offense, "them" fouls.
  let s = initialState({ format: 'quarters_4', possession: 'us' })
  // Rack up 4 prior team fouls on "them" so the 5th triggers the bonus.
  s = { ...s, teamFouls: { us: 0, them: 4 } }
  const foul: Action = { kind: 'foul', foulType: 'common' }
  const r = run(s, [foul, { kind: 'ft', made: true }, { kind: 'ft', made: true }])
  assert.equal(r.us, 2)
  assert.equal(r.state.teamFouls.them, 5)
  // final made FT sends the ball to the non-shooting team (them)
  assert.equal(r.state.possession, 'them')
})

test('NFHS has no 1-and-1: a single made common foul below the bonus shoots nothing', () => {
  let s = initialState({ format: 'quarters_4', possession: 'us' })
  const r = run(s, [{ kind: 'foul', foulType: 'common' }])
  assert.equal(r.state.ftTrip, null)          // not in the bonus, no trip
  assert.equal(r.state.possession, 'us')      // common foul does not flip by itself
})

test('shooting foul on a made basket (and-1): basket flips, bonus FT does not re-flip', () => {
  let s = initialState({ possession: 'us' })
  // the made basket is logged first (flips to them), then the and-1 shooting foul on us
  const r = run(s, [
    { kind: 'made', pts: 2 },
    { kind: 'foul', foulType: 'shooting', madeBasket: true },
    { kind: 'ft', made: true },
  ])
  assert.equal(r.us, 3)                         // 2 + the and-1 FT
  assert.equal(r.state.possession, 'them')      // stays flipped from the made basket
})

test('technical foul: two FTs, no flip, ball to the shooting team', () => {
  let s = initialState({ possession: 'them' })   // their ball; the technical is charged to them
  const r = run(s, [
    { kind: 'foul', foulType: 'technical', on: 'them' },
    { kind: 'ft', made: true },
    { kind: 'ft', made: false },
  ])
  // shooter is the offended team = other(possession) = us
  assert.equal(r.us, 1)
  assert.equal(r.state.ftTrip, null)
  assert.equal(r.state.possession, 'us')         // ball to the team that shot the technicals
})

test('item 9b (signature): Made 2 -> And-1 -> FT MISSED -> Offensive rebound returns the ball to the SCORING team', () => {
  // The exact tap sequence from the amended checklist. The made basket flips the ball to
  // the defense; the and-1 FT is tagged to the scoring team, so a missed and-1 that is
  // offensive-rebounded returns possession to the SCORERS, not the defenders.
  const r = run(initialState({ possession: 'us' }), [
    { kind: 'made', pts: 2 },                         // us scores, ball -> them
    { kind: 'foul', foulType: 'shooting', madeBasket: true },  // and-1 on us's shooter
    { kind: 'ft', made: false },                      // missed and-1 -> rebound pending (shooter us)
    { kind: 'reb', off: true },                       // offensive rebound
  ])
  assert.equal(r.us, 2)                               // only the field goal scored
  assert.equal(r.state.possession, 'us')              // ball back to the scoring team
  assert.equal(r.state.reboundPending, null)
})

test('item 9b mirror: a DEFENSIVE rebound off the missed and-1 gives the defenders the ball', () => {
  const r = run(initialState({ possession: 'us' }), [
    { kind: 'made', pts: 2 },
    { kind: 'foul', foulType: 'shooting', madeBasket: true },
    { kind: 'ft', made: false },
    { kind: 'reb', off: false },
  ])
  assert.equal(r.state.possession, 'them')
})

test('intentional foul: FTs then possession to the offended (shooting) team regardless of makes', () => {
  // us commits an intentional foul; them shoots and keeps the ball whether the FTs go in or not.
  const miss = run(initialState({ possession: 'us' }), [
    { kind: 'foul', foulType: 'intentional', on: 'us' },
    { kind: 'ft', made: false }, { kind: 'ft', made: false },
  ])
  assert.equal(miss.state.possession, 'them')
  const make = run(initialState({ possession: 'us' }), [
    { kind: 'foul', foulType: 'intentional', on: 'us' },
    { kind: 'ft', made: true }, { kind: 'ft', made: true },
  ])
  assert.equal(make.them, 2)
  assert.equal(make.state.possession, 'them')
})

test('opening tip sets possession and the arrow to the other team', () => {
  const r = run(initialState(), [{ kind: 'tip', possession: 'them' }])
  assert.equal(r.state.possession, 'them')
  assert.equal(r.state.arrow, 'us')
})

test('tip buttons show only before the first play', () => {
  assert.equal(buttonsFor(initialState(), false).group, 'tip')
  assert.equal(buttonsFor(initialState(), true).group, 'live')
})
