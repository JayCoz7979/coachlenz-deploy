// Offline-first sync helpers for the Live Tracker (Phase 3), factored out of the logger
// component so the queue + reconcile rules are PURE and unit-tested with `node --test`
// (frontend/tests/sync.test.ts). React-free and import-free (a type-only import is erased
// at runtime, so `node --test` never has to resolve it).
//
// The contract these enforce:
//  - the on-device queue flushes in LOG ORDER, exactly once each (the server dedupes on
//    client_uid, so a retried flush after a mid-flush drop creates no duplicates);
//  - after a flush, local state RECONCILES against the server's authoritative log, the
//    SERVER wins, and the screen is only touched when a play actually changed.

import type { StoredPlay } from './offline'

export type SyncPlay = StoredPlay

/** The plays to send on a flush: every unsynced play that carries a client_uid, IN LOG
 *  ORDER. A play with no client_uid is a legacy/online row the server always rewrites, so
 *  it is not part of the idempotent queue. Order is preserved so the server writes the log
 *  in the sequence the coach logged it. */
export function pendingToFlush(plays: ReadonlyArray<SyncPlay>): SyncPlay[] {
  return plays.filter(p => !p.synced && p.client_uid)
}

/** Mark the plays the server confirmed (freshly written + already present) as synced, and
 *  attach the server event_id. Idempotent: a uid in `syncedUids` that a retry re-sent is
 *  simply marked synced again — never duplicated. Order and identity are untouched. */
export function applyFlushResult(
  plays: ReadonlyArray<SyncPlay>,
  syncedUids: ReadonlyArray<string>,
  uidToEvent: Readonly<Record<string, string>> = {},
): SyncPlay[] {
  const done = new Set(syncedUids)
  return plays.map(p =>
    (p.client_uid && done.has(p.client_uid))
      ? { ...p, synced: true, _failed: false, event_id: p.event_id || uidToEvent[p.client_uid] }
      : p)
}

/** Merge the server's authoritative log with this device's still-unsynced plays. The server
 *  log wins and comes first (its order is canonical); any local play that is not yet on the
 *  server (no matching client_uid) is appended so a brief offline window never loses it.
 *  This is the single merge used by both the two-person poll and the solo post-flush
 *  reconcile. */
export function mergeServerPlays(
  server: ReadonlyArray<SyncPlay>,
  local: ReadonlyArray<SyncPlay>,
): SyncPlay[] {
  const serverUids = new Set(server.map(s => s.client_uid).filter(Boolean) as string[])
  const unsynced = local.filter(p => !p.synced && p.client_uid && !serverUids.has(p.client_uid))
  return [...server, ...unsynced]
}

// Fields whose change is a MATERIAL change to what the coach sees in the play log. Score,
// the reducer event (possession/period), the two-person confirm annotations, the coaching
// flag, and the result labels. Sync bookkeeping (synced/event_id) is included so a queued
// play flipping to "saved" counts as a (tiny, legitimate) visible change, but nothing else
// about a row is invented.
function sig(p: SyncPlay): string {
  return [
    p.client_uid || p.event_id || '',
    p.synced ? 1 : 0,
    p.score_us, p.score_them,
    p.result, p.shot_result, p.possession_result,
    p.confirm_status || '', p.confirm_note || '',
    p.is_coaching_point ? 1 : 0,
    p.poss_event ? JSON.stringify(p.poss_event) : '',
  ].join('~')
}

/** True when two play logs differ in anything the coach would see — order, membership, or a
 *  material field. Used to gate the server-wins reconcile so the screen is corrected ONLY
 *  when a play actually changed (no silent re-renders, no reordering churn when the server
 *  already agrees). */
export function playsChanged(a: ReadonlyArray<SyncPlay>, b: ReadonlyArray<SyncPlay>): boolean {
  if (a.length !== b.length) return true
  for (let i = 0; i < a.length; i++) if (sig(a[i]) !== sig(b[i])) return true
  return false
}
