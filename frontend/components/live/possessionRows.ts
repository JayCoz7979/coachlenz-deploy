// Maps one possession-screen BUTTON TAP to (a) a reducer event that advances possession
// and (b) a single events-row payload in the EXISTING basketball field vocabulary, so the
// row SHAPE the report/summary pipeline reads is unchanged — there are simply more, finer
// rows than the old one-row-per-possession logger. Points are computed HERE (not via
// logic.ts scoreDelta) so the possession screen has a single source of truth for the board.
//
// Pure, React-free, import-light so it unit-tests with `node --test`
// (frontend/tests/possessionRows.test.ts).

// Types only: a type-only import is erased at runtime, so `node --test` never resolves it and
// tsc/next build accept the extensionless path. The tiny `other` helper is re-declared here to
// keep this module's one runtime import off `./possession`.
import type { PossessionState, LoggerEvent, FoulType, Team } from './possession'

const other = (t: Team): Team => (t === 'us' ? 'them' : 'us')

// A button the coach can tap on the possession screen.
export type Action =
  | { kind: 'tip'; possession: Team }                 // opening / OT tip winner
  | { kind: 'held' }                                  // jump / held ball -> alternate arrow
  | { kind: 'made'; pts: 2 | 3 }                      // made field goal by the team in possession
  | { kind: 'missed' }                                // missed shot -> rebound pending
  | { kind: 'turnover' }                              // live-ball turnover
  | { kind: 'reb'; off: boolean }                     // resolve a pending rebound
  | { kind: 'foul'; foulType: FoulType; on?: Team; shotValue?: 2 | 3; madeBasket?: boolean; player?: string }
  | { kind: 'ft'; made: boolean }                     // one free-throw attempt
  | { kind: 'endPeriod' }

export type Plan = {
  event: LoggerEvent
  row: Record<string, any>            // BB-vocabulary fields merged into the logged play
  points: { us: number; them: number }
}

const zero = { us: 0, them: 0 }
const toTeam = (t: Team, pts: number) => (t === 'us' ? { us: pts, them: 0 } : { us: 0, them: pts })

// Readable, report-safe result strings per side, reusing the existing vocab where one fits
// (BB_POSS_RESULT for our ball, BB_DEF_RESULT for their ball).
function madeRow(poss: Team, pts: 2 | 3): Record<string, any> {
  if (poss === 'us') return { possession: 'us', shot_result: 'Made', possession_result: `${pts} pts`, shot_zone: pts === 3 ? 'wing3_left' : 'paint' }
  return { possession: 'them', result: pts === 3 ? 'Gave Up 3' : 'Gave Up 2' }
}

/** Translate a tapped Action into the event + logged row + board points, for the CURRENT
 *  possession state. Rebound resolution and free-throw points read `state`. */
export function plan(state: PossessionState, action: Action): Plan {
  const poss = state.possession
  switch (action.kind) {
    case 'tip':
      return { event: { kind: 'opening_tip', possession: action.possession }, points: zero,
        row: { possession: action.possession, ball_entry: 'Opening Tip', result: 'Opening Tip' } }

    case 'held':
      // The ball goes to whoever the arrow favors; log it against that team.
      return { event: { kind: 'held_ball' }, points: zero,
        row: { possession: state.arrow, ball_entry: 'Jump Ball', result: 'Held Ball (arrow)' } }

    case 'made':
      return { event: { kind: 'made_fg' }, points: toTeam(poss, action.pts), row: madeRow(poss, action.pts) }

    case 'missed':
      return { event: { kind: 'missed_shot' }, points: zero,
        row: poss === 'us'
          ? { possession: 'us', shot_result: 'Missed', possession_result: 'Missed' }
          : { possession: 'them', result: 'Stop - Missed' } }

    case 'turnover':
      return { event: { kind: 'turnover' }, points: zero,
        row: poss === 'us'
          ? { possession: 'us', shot_result: 'Turnover Before Shot', possession_result: 'Turnover' }
          : { possession: 'them', result: 'Stop - Turnover' } }

    case 'reb': {
      // The rebounding team = shooter (offensive) or the other team (defensive).
      const pending = state.reboundPending
      const shooter = pending ? pending.shooter : poss
      const rebounder = action.off ? shooter : other(shooter)
      return { event: { kind: 'rebound', rebound: action.off ? 'offensive' : 'defensive' }, points: zero,
        row: rebounder === 'us'
          ? { possession: 'us', offensive_rebound: action.off || undefined, result: action.off ? 'Offensive Rebound' : 'Defensive Rebound' }
          : { possession: 'them', defensive_rebound: !action.off || undefined, result: action.off ? 'Offensive Rebound' : 'Defensive Rebound' } }
    }

    case 'foul': {
      // Which team committed the foul. Defaults: a player-control (offensive) foul is on the
      // team IN possession; an and-1 shooting foul is charged to the current possessor because
      // the made basket already flipped the ball to them; every other live foul is on the
      // defense (the team not in possession). Technical/intentional fouls can be on either
      // team, so the caller may name it explicitly.
      const on: Team = action.on
        ?? (action.foulType === 'player_control' || (action.foulType === 'shooting' && action.madeBasket)
          ? state.possession
          : other(state.possession))
      const ev: Extract<LoggerEvent, { kind: 'foul' }> = {
        kind: 'foul', foulType: action.foulType, on,
        player: action.player, madeBasket: action.madeBasket, shotValue: action.shotValue,
      }
      const label = action.foulType === 'technical' ? 'Technical Foul'
        : action.foulType === 'intentional' ? 'Intentional Foul'
        : action.foulType === 'player_control' ? 'Player-Control Foul'
        : action.foulType === 'shooting' ? (action.madeBasket ? 'Shooting Foul (and-1)' : 'Shooting Foul')
        : 'Common Foul'
      return { event: ev, points: zero,
        row: on === 'us'
          ? { possession: 'them', result: `${label} on us` }
          : { possession: 'us', possession_result: 'Foul Drawn', result: label } }
    }

    case 'ft': {
      const trip = state.ftTrip
      const shooter = trip ? trip.shooter : state.possession
      const pts = action.made ? toTeam(shooter, 1) : zero
      return { event: { kind: 'free_throw', made: action.made }, points: pts,
        row: shooter === 'us'
          ? { possession: 'us', shot_zone: 'ft', shot_result: action.made ? 'Made' : 'Missed', possession_result: action.made ? '1 pt FT' : 'Missed' }
          : { possession: 'them', result: action.made ? 'Fouled - FT Allowed' : 'Stop - Missed' } }
    }

    case 'endPeriod':
      return { event: { kind: 'end_period' }, points: zero, row: { possession: state.possession, result: 'End of Period' } }
  }
}

/** The buttons to show right now, derived from the reducer's allowed kinds + context.
 *  Returned as flat Action lists the screen renders as big tap targets. */
export function buttonsFor(state: PossessionState, hasPlays: boolean): {
  group: 'tip' | 'rebound' | 'freethrow' | 'live'
  primary: Action[]
} {
  if (!hasPlays && state.reboundPending === null && state.ftTrip === null) {
    // Opening tip comes first; once a tip is logged, hasPlays is true and we fall through.
    return { group: 'tip', primary: [{ kind: 'tip', possession: 'us' }, { kind: 'tip', possession: 'them' }] }
  }
  if (state.reboundPending) {
    return { group: 'rebound', primary: [{ kind: 'reb', off: true }, { kind: 'reb', off: false }] }
  }
  if (state.ftTrip) {
    return { group: 'freethrow', primary: [{ kind: 'ft', made: true }, { kind: 'ft', made: false }] }
  }
  return {
    group: 'live',
    primary: [
      { kind: 'made', pts: 2 }, { kind: 'made', pts: 3 },
      { kind: 'missed' }, { kind: 'turnover' },
    ],
  }
}

/** Human label for a button (used by the screen and by tests to assert wiring). */
export function actionLabel(a: Action, poss: Team): string {
  switch (a.kind) {
    case 'tip': return a.possession === 'us' ? 'We won the tip' : 'They won the tip'
    case 'held': return 'Jump ball (arrow)'
    case 'made': return `Made ${a.pts}`
    case 'missed': return 'Missed'
    case 'turnover': return 'Turnover'
    case 'reb': return a.off ? 'Offensive rebound' : 'Defensive rebound'
    case 'ft': return a.made ? 'FT made' : 'FT missed'
    case 'endPeriod': return 'End period'
    case 'foul': return 'Foul'
  }
}
