// Basketball possession state machine for the Live Tracker (Phase 1).
//
// Pure, React-free, and import-free so it unit-tests with `node --test`
// (frontend/tests/possession.test.ts). The logger drives this instead of asking the
// coach to pick possession for every play: one tap logs a play AND advances possession.
//
// Design notes:
//  - Possession is anchored to TEAMS ("us" | "them"), never to the offense/defense label,
//    so an and-1 rebound (where the made basket already flipped the ball) resolves to the
//    right team. A rebound-pending is tagged with the team that SHOT the miss; an
//    offensive rebound returns the ball to the shooter, a defensive rebound to the other
//    team. For a normal miss the shooter already has the ball (off = stay, def = flip);
//    for an and-1 miss the shooter is the scoring team, so off correctly returns it.
//  - Bonus / free-throw-trip rules are STRUCTURE-AWARE, keyed off game format (never a level):
//      quarters_4 (default): team fouls reset each quarter; the bonus is TWO shots on the
//        5th team foul of the quarter; there is NO 1-and-1, ever.
//      halves_2: team fouls reset each half; 1-and-1 on the 7th team foul, double bonus
//        (two shots) on the 10th.
//  - Free throws are logged ONE AT A TIME. Possession flips only on the FINAL made free
//    throw of a trip; a missed final attempt (including a missed 1-and-1 front end) opens a
//    rebound. Technical free throws are dead-ball: no rebound on a miss, no flip on a make,
//    and the ball goes to the team that shot them afterward.
//  - This module is basketball-specific; football keeps its down-based model elsewhere, so
//    nothing here blocks adding a football possession module later.

export type Team = 'us' | 'them'
export type GameFormat = 'quarters_4' | 'halves_2'

// Foul taxonomy the reducer understands. `player_control` covers player-control and
// team-control (offensive) fouls — no shots, ball turns over, not a bonus-counting foul.
export type FoulType =
  | 'common'            // non-shooting personal foul; shots only if the fouling team is in the bonus
  | 'shooting'          // foul on a shooter; 2 or 3 shots, or a 1-shot and-1 after a made basket
  | 'intentional'       // intentional / flagrant: shots, then the ball to the offended team
  | 'player_control'    // offensive / player-control / team-control: no shots, possession flips
  | 'technical'         // dead-ball: shots with no rebound/no flip, then ball to the offended team

export type ReboundPending = { shooter: Team }

export type FreeThrowTrip = {
  shooter: Team             // the team shooting the free throws
  attempts: number          // total attempts in the trip (1, 2, or 3)
  taken: number             // attempts logged so far
  oneAndOne: boolean        // bonus 1-and-1: a missed front end ends the trip (live ball)
  andOne: boolean           // the single bonus FT after a made basket (possession already flipped)
  deadBall: boolean         // technical: no rebound on a miss, no flip on a make
  possessionAfter: Team | null  // intentional/technical award the ball to this team after the trip
}

export type PossessionState = {
  format: GameFormat
  period: number                           // quarter (1-4, OT 5+) or half (1-2, OT 3+)
  possession: Team                         // whose ball right now
  arrow: Team                              // alternate-possession arrow: next held ball goes here
  teamFouls: { us: number; them: number }  // team fouls in the CURRENT period (bonus driver)
  playerFouls: Record<string, number>      // "us#23" -> running personal-foul count
  reboundPending: ReboundPending | null    // set by a missed shot; blocks all but a rebound/foul
  ftTrip: FreeThrowTrip | null             // a free-throw trip in progress
}

// ── events the reducer consumes ──────────────────────────────────────────────
export type LoggerEvent =
  | { kind: 'opening_tip'; possession: Team }            // opening / OT tip: sets ball, arrow to other
  | { kind: 'held_ball' }                                // jump/held ball: ball to arrow, arrow toggles
  | { kind: 'made_fg' }                                  // made field goal by the team in possession
  | { kind: 'missed_shot' }                              // missed shot by the team in possession
  | { kind: 'rebound'; rebound: 'offensive' | 'defensive' }
  | { kind: 'turnover' }                                 // any turnover type
  | {
      kind: 'foul'
      foulType: FoulType
      on: Team                                           // the team that COMMITTED the foul
      player?: string                                    // jersey the foul is charged to (on `on`)
      madeBasket?: boolean                               // shooting foul on a made basket -> and-1
      shotValue?: 2 | 3                                  // shots for a shooting foul on a miss/no-make
    }
  | { kind: 'free_throw'; made: boolean }
  | { kind: 'end_period' }                               // advance period; reset team fouls

export const other = (t: Team): Team => (t === 'us' ? 'them' : 'us')
const foulKey = (t: Team, player?: string) => (player ? `${t}#${player}` : '')

export function initialState(opts?: Partial<Pick<PossessionState, 'format' | 'period' | 'possession' | 'arrow'>>): PossessionState {
  const possession = opts?.possession ?? 'us'
  return {
    format: opts?.format ?? 'quarters_4',
    period: opts?.period ?? 1,
    possession,
    arrow: opts?.arrow ?? other(possession),
    teamFouls: { us: 0, them: 0 },
    playerFouls: {},
    reboundPending: null,
    ftTrip: null,
  }
}

/** Which event kinds may be logged right now. While a rebound is pending, only a rebound
 *  resolves it; a foul may be recorded but does not clear it; nothing else is allowed. */
export function allowedKinds(state: PossessionState): LoggerEvent['kind'][] {
  if (state.reboundPending) return ['rebound', 'foul']
  if (state.ftTrip) return ['free_throw', 'foul']
  return ['opening_tip', 'held_ball', 'made_fg', 'missed_shot', 'turnover', 'foul', 'end_period']
}

export function canApply(state: PossessionState, event: LoggerEvent): boolean {
  return allowedKinds(state).includes(event.kind)
}

// Every foul in this model — common, shooting, intentional, technical, AND player-control
// — is a personal/technical foul that counts toward the fouling team's team-foul total for
// the period. That running total is what drives the bonus for LATER fouls; a foul's own free
// throws (or lack of them) are decided separately below. A player-control foul therefore
// counts toward the total but still shoots nothing and turns the ball over.
const bumpTeamFoul = (state: PossessionState, on: Team) =>
  ({ ...state.teamFouls, [on]: state.teamFouls[on] + 1 })

/** Bonus trip for a COMMON foul given the fouling team's team-foul count this period, or
 *  null when the team is not yet in the bonus. */
function bonusTrip(format: GameFormat, teamFoulsAfter: number, shooter: Team): FreeThrowTrip | null {
  if (format === 'quarters_4') {
    // NFHS: two shots from the 5th team foul of the quarter. No 1-and-1.
    if (teamFoulsAfter >= 5) return { shooter, attempts: 2, taken: 0, oneAndOne: false, andOne: false, deadBall: false, possessionAfter: null }
    return null
  }
  // halves_2: 1-and-1 on the 7th-9th team foul, double bonus (two shots) on the 10th.
  if (teamFoulsAfter >= 10) return { shooter, attempts: 2, taken: 0, oneAndOne: false, andOne: false, deadBall: false, possessionAfter: null }
  if (teamFoulsAfter >= 7) return { shooter, attempts: 2, taken: 0, oneAndOne: true, andOne: false, deadBall: false, possessionAfter: null }
  return null
}

function applyFoul(state: PossessionState, e: Extract<LoggerEvent, { kind: 'foul' }>): PossessionState {
  const playerFouls = { ...state.playerFouls }
  if (e.player) { const k = foulKey(e.on, e.player); playerFouls[k] = (playerFouls[k] || 0) + 1 }

  // A foul logged while a rebound is pending records the foul (and its team-foul count) but
  // does NOT clear the pending state and does not start a trip (the rebound must still resolve).
  if (state.reboundPending) {
    return { ...state, playerFouls, teamFouls: bumpTeamFoul(state, e.on) }
  }

  const teamFouls = bumpTeamFoul(state, e.on)
  const shooter = other(e.on)  // the non-fouling (offended) team shoots any resulting free throws

  if (e.foulType === 'player_control') {
    // Offensive / player-control / team-control foul: counts toward the team total (above),
    // awards NO free throws even in the bonus, and the ball turns over.
    return { ...state, playerFouls, teamFouls, possession: other(state.possession) }
  }

  if (e.foulType === 'technical') {
    const trip: FreeThrowTrip = { shooter, attempts: 2, taken: 0, oneAndOne: false, andOne: false, deadBall: true, possessionAfter: shooter }
    return { ...state, playerFouls, teamFouls, ftTrip: trip }
  }

  if (e.foulType === 'intentional') {
    const trip: FreeThrowTrip = { shooter, attempts: 2, taken: 0, oneAndOne: false, andOne: false, deadBall: false, possessionAfter: shooter }
    return { ...state, playerFouls, teamFouls, ftTrip: trip }
  }

  if (e.foulType === 'shooting') {
    if (e.madeBasket) {
      // And-1: the made basket already flipped possession (logged as its own made_fg).
      const trip: FreeThrowTrip = { shooter, attempts: 1, taken: 0, oneAndOne: false, andOne: true, deadBall: false, possessionAfter: null }
      return { ...state, playerFouls, teamFouls, ftTrip: trip }
    }
    const attempts = e.shotValue === 3 ? 3 : 2
    const trip: FreeThrowTrip = { shooter, attempts, taken: 0, oneAndOne: false, andOne: false, deadBall: false, possessionAfter: null }
    return { ...state, playerFouls, teamFouls, ftTrip: trip }
  }

  // common foul: shots only if the fouling team is now in the bonus.
  const trip = bonusTrip(state.format, teamFouls[e.on], shooter)
  if (trip) return { ...state, playerFouls, teamFouls, ftTrip: trip }
  // Not in the bonus: dead-ball throw-in, possession unchanged.
  return { ...state, playerFouls, teamFouls }
}

function applyFreeThrow(state: PossessionState, made: boolean): PossessionState {
  const trip = state.ftTrip
  if (!trip) return state
  const taken = trip.taken + 1

  // 1-and-1 front end: a miss ends the trip immediately with a live ball.
  if (trip.oneAndOne && taken === 1 && !made) {
    return { ...state, ftTrip: null, reboundPending: { shooter: trip.shooter } }
  }
  // 1-and-1 made front end: the bonus (2nd) shot remains.
  if (trip.oneAndOne && taken === 1 && made) {
    return { ...state, ftTrip: { ...trip, taken } }
  }

  const isFinal = taken >= trip.attempts
  if (!isFinal) {
    // A missed non-final free throw stays dead; the ball is not live until the final shot.
    return { ...state, ftTrip: { ...trip, taken } }
  }

  // Final attempt of the trip.
  const cleared = { ...state, ftTrip: null }
  if (trip.deadBall) {
    // Technical: no rebound on a miss, no flip on a make; ball to the offended team.
    return { ...cleared, possession: trip.possessionAfter ?? state.possession }
  }
  if (trip.possessionAfter) {
    // Intentional/flagrant: ball awarded regardless of make/miss, no rebound.
    return { ...cleared, possession: trip.possessionAfter }
  }
  if (!made) {
    // Missed final free throw: live ball, rebound tagged with the shooter.
    return { ...cleared, reboundPending: { shooter: trip.shooter } }
  }
  // Made final free throw.
  if (trip.andOne) {
    // And-1 bonus make: the basket already flipped possession, so nothing changes.
    return cleared
  }
  // Normal shooting/bonus trip: a made final FT sends the ball to the non-shooting team.
  return { ...cleared, possession: other(trip.shooter) }
}

/** The one reducer. Pure: returns a new state and never mutates `state`. An event that is
 *  not allowed right now (see allowedKinds) is a no-op and returns the same state. */
export function applyEvent(state: PossessionState, event: LoggerEvent): PossessionState {
  if (!canApply(state, event)) return state
  switch (event.kind) {
    case 'opening_tip':
      return { ...state, possession: event.possession, arrow: other(event.possession) }
    case 'held_ball':
      return { ...state, possession: state.arrow, arrow: other(state.arrow) }
    case 'made_fg':
      return { ...state, possession: other(state.possession) }
    case 'missed_shot':
      return { ...state, reboundPending: { shooter: state.possession } }
    case 'rebound': {
      const pending = state.reboundPending
      if (!pending) return state
      const possession = event.rebound === 'offensive' ? pending.shooter : other(pending.shooter)
      return { ...state, reboundPending: null, possession }
    }
    case 'turnover':
      return { ...state, possession: other(state.possession) }
    case 'foul':
      return applyFoul(state, event)
    case 'free_throw':
      return applyFreeThrow(state, event.made)
    case 'end_period':
      return { ...state, period: state.period + 1, teamFouls: { us: 0, them: 0 } }
    default:
      return state
  }
}

// ── timeline: an append-only history of states so UNDO restores the EXACT prior state ──
// states[0] is the initial state; each logged event pushes applyEvent(last, event).
export type Timeline = { states: PossessionState[] }

export function newTimeline(init?: PossessionState): Timeline {
  return { states: [init ?? initialState()] }
}

export function current(tl: Timeline): PossessionState {
  return tl.states[tl.states.length - 1]
}

/** Apply an event, pushing the new state. A no-op event (not currently allowed) is not
 *  pushed, so UNDO never has to step over a play that did nothing. */
export function step(tl: Timeline, event: LoggerEvent): Timeline {
  const prev = current(tl)
  const next = applyEvent(prev, event)
  if (next === prev) return tl
  return { states: [...tl.states, next] }
}

/** Reverse the last logged play, restoring the exact prior state (rebound-pending and all).
 *  The initial state is never popped. */
export function undo(tl: Timeline): Timeline {
  if (tl.states.length <= 1) return tl
  return { states: tl.states.slice(0, -1) }
}

// ── server-authoritative state: rebuild from the persisted play log ──────────────
// The durable record of a game is its play log (persisted + synced + offline-cached),
// not an in-memory timeline. Each basketball play carries the reducer event that produced
// it (`poss_event`), so replaying those events from the opening state reconstructs the
// EXACT current possession state after a reload or on a second device. Undo is then simply
// "replay one fewer play": there is no separate history to lose when the page reloads or a
// load effect re-seeds. This is the fix for Phase 1 FAIL #16 (undo not restoring period /
// free-throw / possession across boundaries once the in-memory timeline was rebuilt as a
// single snapshot).
export function stateFromPlays(
  plays: ReadonlyArray<{ poss_event?: LoggerEvent | null }>,
  fmt: GameFormat,
): PossessionState {
  let s = initialState({ format: fmt })
  for (const p of plays) {
    if (p && p.poss_event) s = applyEvent(s, p.poss_event)
  }
  return s
}

/** True when the play log carries reducer events (a game logged by the possession screen),
 *  so `stateFromPlays` can rebuild it. A legacy/pre-Phase-1 game has plays without events
 *  and must fall back to the stored snapshot for its current state. */
export function playsHaveEvents(plays: ReadonlyArray<{ poss_event?: LoggerEvent | null }>): boolean {
  return plays.some(p => p && p.poss_event != null)
}
