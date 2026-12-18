// Phase 3 — acceptance 7d: the on-device halftime card is computed from the LOCAL log and
// COUNTS QUEUED (unsynced) plays exactly like synced ones. Run: `npm test`.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { offlineHalftimeCard } from '../components/live/offlineHalftime.ts'

// A short first half. Last play (the 3) is still QUEUED (synced:false) — the card must
// include it in the score, possession count and shot looks.
const log: any[] = [
  { synced: true, possession: 'us', ball_entry: 'Opening Tip', result: 'Opening Tip', poss_event: { kind: 'opening_tip', possession: 'us' } },
  { synced: true, possession: 'us', shot_result: 'Made', shot_zone: 'paint', shot_contested: 'open', possession_result: '2 pts', score_us: 2, score_them: 0, poss_event: { kind: 'made_fg' } },
  { synced: true, possession: 'us', possession_result: 'Turnover', score_us: 2, score_them: 0, poss_event: { kind: 'turnover' } },
  { synced: true, possession: 'them', result: 'Gave Up 2', score_us: 2, score_them: 2, poss_event: { kind: 'made_fg' } },
  { synced: true, possession: 'us', possession_result: 'Foul Drawn', result: 'Player-Control Foul', score_us: 2, score_them: 2, poss_event: { kind: 'foul', foulType: 'player_control', on: 'them' } },
  { synced: false, possession: 'us', shot_result: 'Made', shot_zone: 'wing3_left', shot_contested: 'contested', possession_result: '3 pts', score_us: 5, score_them: 2, poss_event: { kind: 'made_fg' } },
]

test('offlineHalftimeCard counts queued plays in score, possessions, turnovers and shot looks', () => {
  const card = offlineHalftimeCard(log)

  assert.equal(card.plays, 6)
  assert.equal(card.unsynced, 1)                       // only the queued 3-pointer

  // Score reads the running board off the LAST play — the queued one.
  assert.deepEqual(card.score, { us: 5, them: 2 })

  // Possessions = runs of consecutive possession, ignoring the tip: us(made,TO) / them(made) /
  // us(foul-drawn, queued 3). The queued play keeps the final run on "us".
  assert.deepEqual(card.possessions, { ours: 2, theirs: 1 })

  // Turnovers: one live-ball (turnover event) + one dead-ball (player-control foul).
  assert.deepEqual(card.turnovers, { live: 1, dead: 1, total: 2 })

  // Our shot looks by contest tag: the open make is a good look, the queued contested 3 is
  // forced — proving the unsynced play is included.
  assert.deepEqual(card.shotQuality, { good: 1, neutral: 0, forced: 1 })
})

test('offlineHalftimeCard on an empty log is all zeros', () => {
  assert.deepEqual(offlineHalftimeCard([]), {
    plays: 0, unsynced: 0, score: { us: 0, them: 0 },
    possessions: { ours: 0, theirs: 0 }, turnovers: { live: 0, dead: 0, total: 0 },
    shotQuality: { good: 0, neutral: 0, forced: 0 },
  })
})
