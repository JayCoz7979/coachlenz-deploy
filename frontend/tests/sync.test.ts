// Phase 3 — offline sync/queue tests. Run: `npm test` (Node >= 22.18 strips types natively).
// Covers acceptance 7a (flush in order, no duplicates, mid-flush interrupted + retried),
// the server-wins reconcile (merge + change detection), and 7c (reload/restart restores the
// queue and the derived local state).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  pendingToFlush, applyFlushResult, mergeServerPlays, playsChanged, type SyncPlay,
} from '../components/live/sync.ts'
import { stateFromPlays } from '../components/live/possession.ts'

// A minimal localStorage shim so offline.ts (which guards on `typeof window`) round-trips
// under node --test, exercising the real persistence path used on reload/restart.
const store = new Map<string, string>()
;(globalThis as any).window = {
  localStorage: {
    getItem: (k: string) => (store.has(k) ? store.get(k)! : null),
    setItem: (k: string, v: string) => { store.set(k, v) },
    removeItem: (k: string) => { store.delete(k) },
  },
}

const uid = (i: number) => `uid-${i}`
const madePlay = (i: number): SyncPlay => ({
  client_uid: uid(i), synced: false, score_us: i, score_them: 0,
  possession: 'us', shot_result: 'Made', possession_result: '2 pts',
  poss_event: { kind: 'made_fg' }, half: 1,
})

// ── 7a: flush selection is in log order and excludes already-synced / no-uid rows ──
test('pendingToFlush returns unsynced plays with a uid, in log order', () => {
  const plays: SyncPlay[] = [
    { client_uid: uid(0), synced: true },        // already on server
    { client_uid: uid(1), synced: false },
    { synced: false },                            // legacy/online row, no uid
    { client_uid: uid(2), synced: false },
  ]
  const pend = pendingToFlush(plays)
  assert.deepEqual(pend.map(p => p.client_uid), [uid(1), uid(2)])
})

// ── 7a: a flush interrupted mid-way, then retried, syncs every play exactly once ──
test('mid-flush interruption + retry: every play synced once, order preserved, no dup', () => {
  // Three queued plays; the first flush only gets an ack for the first two (connection
  // dropped before the third's response). The server wrote two rows.
  let plays: SyncPlay[] = [madePlay(0), madePlay(1), madePlay(2)]
  const flush1 = pendingToFlush(plays)
  assert.deepEqual(flush1.map(p => p.client_uid), [uid(0), uid(1), uid(2)])
  // Server confirmed only the first two before the drop.
  plays = applyFlushResult(plays, [uid(0), uid(1)], { [uid(0)]: 'ev0', [uid(1)]: 'ev1' })
  assert.deepEqual(plays.map(p => !!p.synced), [true, true, false])

  // Retry: only the still-unsynced third play is re-sent (never the first two again).
  const flush2 = pendingToFlush(plays)
  assert.deepEqual(flush2.map(p => p.client_uid), [uid(2)])
  plays = applyFlushResult(plays, [uid(2)], { [uid(2)]: 'ev2' })

  // Every play synced, order unchanged, each uid present exactly once with its event id.
  assert.deepEqual(plays.map(p => p.client_uid), [uid(0), uid(1), uid(2)])
  assert.deepEqual(plays.map(p => p.synced), [true, true, true])
  assert.deepEqual(plays.map(p => p.event_id), ['ev0', 'ev1', 'ev2'])
  assert.equal(new Set(plays.map(p => p.client_uid)).size, 3)
})

// ── 7a: re-acking an already-synced uid (a server that re-reports a present row) is a no-op ──
test('applyFlushResult re-acking an already-synced play does not duplicate or unset it', () => {
  let plays: SyncPlay[] = [madePlay(0)]
  plays = applyFlushResult(plays, [uid(0)], { [uid(0)]: 'ev0' })
  const again = applyFlushResult(plays, [uid(0)], { [uid(0)]: 'ev0' })
  assert.equal(again.length, 1)
  assert.equal(again[0].synced, true)
  assert.equal(again[0].event_id, 'ev0')
})

// ── server-wins reconcile: merge keeps server order, preserves local unsynced, no dup ──
test('mergeServerPlays puts server first, appends only local plays not on the server', () => {
  const server: SyncPlay[] = [
    { client_uid: uid(0), synced: true, event_id: 'ev0' },
    { client_uid: uid(1), synced: true, event_id: 'ev1' },
  ]
  const local: SyncPlay[] = [
    { client_uid: uid(0), synced: true },   // already on server -> not re-appended
    { client_uid: uid(1), synced: false },  // actually on server (uid match) -> dropped
    { client_uid: uid(2), synced: false },  // genuinely local-only -> kept
  ]
  const merged = mergeServerPlays(server, local)
  assert.deepEqual(merged.map(p => p.client_uid), [uid(0), uid(1), uid(2)])
  assert.equal(merged[2].synced, false)
})

test('playsChanged: false when the server agrees, true on a real difference', () => {
  const a: SyncPlay[] = [madePlay(0), madePlay(1)]
  const b: SyncPlay[] = [madePlay(0), madePlay(1)]
  assert.equal(playsChanged(a, b), false)
  // A score correction from the server is a visible change.
  assert.equal(playsChanged(a, [madePlay(0), { ...madePlay(1), score_us: 99 }]), true)
  // A two-person confirm flag is a visible change.
  assert.equal(playsChanged(a, [madePlay(0), { ...madePlay(1), confirm_status: 'flagged' }]), true)
  // Membership / length change.
  assert.equal(playsChanged(a, [madePlay(0)]), true)
  // Reorder.
  assert.equal(playsChanged(a, [madePlay(1), madePlay(0)]), true)
  // The queued -> saved flip (synced flag) is a (legitimate) visible change.
  assert.equal(playsChanged([madePlay(0)], applyFlushResult([madePlay(0)], [uid(0)])), true)
})

// ── 7c: reload / browser restart restores the queue AND the derived local state ──
test('reload restores the queued log from storage and the derived state matches', async () => {
  const { savePlays, loadPlays } = await import('../components/live/offline.ts')
  const sid = 'sess-1'
  // A short offline run: tip, our made 2, then a live-ball turnover (all queued, unsynced).
  const queued: SyncPlay[] = [
    { client_uid: uid(10), synced: false, possession: 'us', poss_event: { kind: 'opening_tip', possession: 'us' } },
    { client_uid: uid(11), synced: false, possession: 'us', poss_event: { kind: 'made_fg' }, score_us: 2 },
    { client_uid: uid(12), synced: false, possession: 'them', poss_event: { kind: 'turnover' } },
  ]
  savePlays(sid, queued)

  // "Reload": a fresh read from storage returns the same queue, unsynced intact.
  const reloaded = loadPlays(sid) as SyncPlay[]
  assert.deepEqual(reloaded.map(p => p.client_uid), [uid(10), uid(11), uid(12)])
  assert.deepEqual(reloaded.map(p => p.synced), [false, false, false])
  assert.deepEqual(pendingToFlush(reloaded).map(p => p.client_uid), [uid(10), uid(11), uid(12)])

  // The derived possession state after reload equals the state derived from the live log
  // (reload-proof): same module, same events.
  const live = stateFromPlays(queued as any, 'quarters_4')
  const afterReload = stateFromPlays(reloaded as any, 'quarters_4')
  assert.deepEqual(afterReload, live)

  // Offline reload (server unreachable -> empty server merge) keeps every local play.
  const merged = mergeServerPlays([], reloaded)
  assert.deepEqual(merged.map(p => p.client_uid), [uid(10), uid(11), uid(12)])
})
