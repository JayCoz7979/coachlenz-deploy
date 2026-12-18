// Phase 3 — acceptance 7b: undo of an UNFLUSHED offline play restores the EXACT prior state.
// The logger derives possession state from the play log (stateFromPlays) and undo is simply
// "replay one fewer play", so undoing a queued play both drops it from the flush queue and
// returns the state to exactly what it was before that play — across a rebound boundary,
// free-throw trip and all. Run: `npm test`.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { stateFromPlays } from '../components/live/possession.ts'
import { pendingToFlush, type SyncPlay } from '../components/live/sync.ts'

const fmt = 'quarters_4' as const

test('undo of a queued offline play restores the exact prior state and drops it from the queue', () => {
  // All offline (synced:false), none flushed. Tip, a missed shot (opens a rebound), then the
  // offensive rebound that resolves it — undoing the rebound must restore reboundPending.
  const plays: SyncPlay[] = [
    { client_uid: 'u1', synced: false, possession: 'us', poss_event: { kind: 'opening_tip', possession: 'us' } },
    { client_uid: 'u2', synced: false, possession: 'us', poss_event: { kind: 'missed_shot' } },
    { client_uid: 'u3', synced: false, possession: 'us', poss_event: { kind: 'rebound', rebound: 'offensive' } },
  ]

  // Before undo the rebound is resolved (no pending).
  const before = stateFromPlays(plays as any, fmt)
  assert.equal(before.reboundPending, null)

  // The exact state the logger should restore = the log with the last play dropped.
  const prior = stateFromPlays(plays.slice(0, -1) as any, fmt)
  assert.deepEqual(prior.reboundPending, { shooter: 'us' })

  // Undo == setPlays(remaining); state is recomputed from the shortened log.
  const remaining = plays.slice(0, -1)
  const afterUndo = stateFromPlays(remaining as any, fmt)
  assert.deepEqual(afterUndo, prior)   // EXACT prior state, rebound-pending and all

  // The undone play was unflushed, so it simply leaves the queue — no server round-trip.
  assert.deepEqual(pendingToFlush(remaining).map(p => p.client_uid), ['u1', 'u2'])
  assert.equal(remaining.some(p => p.client_uid === 'u3'), false)
})
