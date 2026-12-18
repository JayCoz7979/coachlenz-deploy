// Phase 3, item 5 — the DETERMINISTIC on-device halftime card, shown only when the full
// server Halftime Loop can't be reached (offline). It is computed purely from the local
// play log — NOTHING here calls the report endpoint, the breakdown pipeline, or the LLM
// phrasing, and it never reproduces the voice-cost readout or the $2 tripwire (those stay
// online-only and unchanged). When the connection returns, the real server sheet replaces
// this card through the normal path.
//
// Pure, React-free, import-free so it unit-tests with `node --test`
// (frontend/tests/offlineHalftime.test.ts). Every field is a plain count off the log, so a
// queued (unsynced) play is included exactly like a synced one — the card is built from the
// whole on-device log.

type Row = { [k: string]: any }

export type OfflineHalftimeCard = {
  plays: number
  unsynced: number
  score: { us: number; them: number }
  possessions: { ours: number; theirs: number }
  turnovers: { live: number; dead: number; total: number }
  // Our shot looks by on-device contest tag (not makes) — the only shot-quality signal the
  // log carries without the breakdown pipeline. Tapped shots with no contest tag are neutral.
  shotQuality: { good: number; neutral: number; forced: number }
}

const n = (v: any): number => (Number.isFinite(Number(v)) ? Number(v) : 0)
const kindOf = (p: Row): string => (p && p.poss_event && typeof p.poss_event === 'object' ? String(p.poss_event.kind || '') : '')
const isTip = (p: Row): boolean => kindOf(p) === 'opening_tip' || p.ball_entry === 'Opening Tip' || p.result === 'Opening Tip'

/** Score after the last scored play (the running board), from the log. */
function scoreFromLog(plays: ReadonlyArray<Row>): { us: number; them: number } {
  for (let i = plays.length - 1; i >= 0; i--) {
    const p = plays[i]
    if (p && (p.score_us !== undefined || p.score_them !== undefined)) return { us: n(p.score_us), them: n(p.score_them) }
  }
  return { us: 0, them: 0 }
}

/** Possessions each team had = maximal runs of consecutive plays with the same `possession`,
 *  ignoring the opening/OT tip (which only sets the ball, it is not itself a possession). A
 *  team that keeps the ball across a miss + offensive rebound is still one possession; the
 *  ball turning over (turnover, made basket, defensive rebound) ends the run. */
function countPossessions(plays: ReadonlyArray<Row>): { ours: number; theirs: number } {
  let ours = 0, theirs = 0, last: string | null = null
  for (const p of plays) {
    if (!p || isTip(p)) continue
    const poss = p.possession === 'us' || p.possession === 'them' ? p.possession : null
    if (!poss) continue
    if (poss !== last) { if (poss === 'us') ours++; else theirs++; last = poss }
  }
  return { ours, theirs }
}

/** Turnovers split live / dead-ball, from the reducer event on each play. A live-ball
 *  turnover is a `turnover` event; a player-control (offensive) foul is a dead-ball
 *  turnover. Both teams' turnovers are counted (the game total, like the server's pace line). */
function countTurnovers(plays: ReadonlyArray<Row>): { live: number; dead: number; total: number } {
  let live = 0, dead = 0
  for (const p of plays) {
    const k = kindOf(p)
    if (k === 'turnover') live++
    else if (k === 'foul' && p.poss_event && p.poss_event.foulType === 'player_control') dead++
  }
  return { live, dead, total: live + dead }
}

/** Our shot looks tiered by the on-device contest tag only (open/good -> good, contested/
 *  forced -> forced, untagged -> neutral). Field goals only; free throws are excluded. */
function shotQuality(plays: ReadonlyArray<Row>): { good: number; neutral: number; forced: number } {
  let good = 0, neutral = 0, forced = 0
  for (const p of plays) {
    if (!p || p.possession !== 'us') continue
    const sr = String(p.shot_result || '')
    if (sr !== 'Made' && sr !== 'Missed') continue
    if (String(p.shot_zone || '') === 'ft') continue
    const c = String(p.shot_contested || '').toLowerCase()
    if (c === 'open' || c === 'good') good++
    else if (c === 'contested' || c === 'forced') forced++
    else neutral++
  }
  return { good, neutral, forced }
}

/** Build the on-device halftime card from the local play log (synced + queued alike). */
export function offlineHalftimeCard(plays: ReadonlyArray<Row>): OfflineHalftimeCard {
  const list = Array.isArray(plays) ? plays : []
  return {
    plays: list.length,
    unsynced: list.filter(p => p && p.synced === false).length,
    score: scoreFromLog(list),
    possessions: countPossessions(list),
    turnovers: countTurnovers(list),
    shotQuality: shotQuality(list),
  }
}
