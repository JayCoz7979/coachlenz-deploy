'use client'
/**
 * Live Game Play Logger, the sideline logger (Features 2-8).
 * Mobile-first, one-handed, high-contrast. Auto-saves every play immediately.
 * Consumes only existing CoachLenz CSS tokens; no global styles are modified.
 */
import { useEffect, useState, useCallback, useMemo, useRef, type CSSProperties } from 'react'
import { useRouter, useParams } from 'next/navigation'
import Link from 'next/link'
import { useAuth } from '@/lib/auth'
import api from '@/lib/api'
import { reportFailureMessage } from '@/lib/reportError'
import { newUid, loadPlays, savePlays, loadCfg, saveCfg } from '@/components/live/offline'
import { pendingToFlush, applyFlushResult, mergeServerPlays, playsChanged } from '@/components/live/sync'
import { SPORT_META } from '@/lib/sports'
import {
  FB_FORMATIONS, FB_PLAY_TYPES, FB_RUN_CATEGORIES, FLAG_RUSH_TYPES, FB_PASS_RESULTS, FB_OUTCOMES,
  DEF_FRONTS, DEF_COVERAGES, OPP_FORMATIONS, OPP_PLAY_TYPES, DEF_RESULTS, DEF_OUTCOMES,
  ST_UNITS, ST_RESULTS,
  parseTermSystems, type TermSystem,
} from '@/components/live/fields'
import { TapGroup, GapSelector, RushLaneSelector, RouteTree, TargetAreaGrid } from '@/components/live/Selectors'
import LiveTrackerPaywall from '@/components/live/Paywall'
import {
  TAP_MIN, resetEntry, stripForeign, switchPlayType, scoreDelta, applyScore, playSummary,
  restoreFromPlays, paywallFromError, type LoggerMode,
} from '@/components/live/logic'
import {
  type PossessionState, type GameFormat, type LoggerEvent,
  applyEvent, stateFromPlays, playsHaveEvents,
} from '@/components/live/possession'
import { plan, type Action, type Plan } from '@/components/live/possessionRows'
import PossessionScreen from '@/components/live/PossessionScreen'
import VoiceCapture, { type VoiceLog } from '@/components/live/VoiceCapture'
import type { VoiceExtra, ShotSpot } from '@/components/live/voiceGrammar'
import ShotSpotCourt from '@/components/live/ShotSpotCourt'
import { labelFor, withSpotLabel } from '@/components/live/shotSpotCourt'
import { buildJoinUrl } from '@/components/live/joinLink'
import { QRCodeSVG } from 'qrcode.react'
import { Zap, Loader2, Undo2, FileBarChart, ClipboardList, Flag, Trash2, X, ChevronDown, Users, Check } from 'lucide-react'

type Cur = Record<string, any>
type Play = { event_id?: string; client_uid?: string; synced?: boolean; _pending?: boolean; poss_event?: LoggerEvent | null; [k: string]: any }
type Config = {
  sport: string; team_name?: string; terminology_system?: string; custom_routes?: string[]
  league_format?: string; our_roster?: { jersey: string; name?: string }[]
  opponent_roster?: { jersey: string; name?: string }[]
  join_code?: string
}

// A voice play reuses the SAME logEvent path as a tap. This maps its additive metadata
// (openness, spot, inbound side, fast break, assist/steal/block credits, cost telemetry)
// onto the play row, and the spoken roster number onto whichever shooter/foul field the
// report + halftime sheet already read — so voice data is never silently dropped.
function voiceRowFor(action: Action, p: Plan, state: PossessionState, voice: VoiceLog): Record<string, any> {
  const e: VoiceExtra = voice.extra || {}
  const row: Record<string, any> = {
    voice_logged: true,
    voice_transcript: voice.transcript || undefined,
    voice_stt_seconds: voice.stt_seconds || undefined,
    voice_parse_usd: voice.parse_usd || undefined,
    voice_parse_tokens: voice.parse_tokens || undefined,
  }
  if (e.spot) row.shot_spot = e.spot
  if (e.shot_contested) row.shot_contested = e.shot_contested
  if (e.inbound_side) row.inbound_side = e.inbound_side
  if (e.fast_break) row.fast_break = true
  if (e.assist_jersey) row.assist_jersey = e.assist_jersey
  if (e.steal_jersey) row.steal_jersey = e.steal_jersey
  if (e.block_jersey) row.block_jersey = e.block_jersey
  if (e.turnover_type) row.turnover_type = e.turnover_type
  // The spoken shooter number -> the existing shooter field for whichever team shot.
  if (e.jersey && (action.kind === 'made' || action.kind === 'missed' || action.kind === 'ft')) {
    row[state.possession === 'them' ? 'opp_shooter' : 'shooter_jersey'] = e.jersey
  }
  // Our-player foul attribution (foul-trouble counts on the halftime sheet): the
  // committing player on a foul charged to US.
  if (action.kind === 'foul') {
    const on = (p.event as any).on
    const committing = action.player || e.jersey
    if (on === 'us' && committing) row.fouled_by_jersey = committing
  }
  return row
}

const lbl: CSSProperties = { fontSize: 11, color: 'var(--text3)', fontWeight: 700, letterSpacing: '0.05em', marginBottom: 6, display: 'block', textTransform: 'uppercase' }
const input: CSSProperties = { width: '100%', background: 'var(--bg3)', border: '1px solid var(--border2)', borderRadius: 8, color: 'var(--text)', padding: '10px 12px', fontSize: 15, minHeight: 44 }
const card: CSSProperties = { background: 'var(--bg2)', border: '1px solid var(--border)', borderRadius: 12, padding: 14, marginBottom: 12 }

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return <div style={{ marginBottom: 12 }}><span style={lbl}>{label}</span>{children}</div>
}
function Jersey({ label, value, onChange }: { label: string; value?: string; onChange: (v: string) => void }) {
  return (
    <label style={{ display: 'inline-flex', flexDirection: 'column', gap: 4 }}>
      <span style={lbl}>{label}</span>
      <input style={{ ...input, width: 84, textAlign: 'center', fontSize: 18, fontWeight: 700 }}
        inputMode="numeric" value={value || ''} onChange={e => onChange(e.target.value)} placeholder="#" />
    </label>
  )
}

// field position helpers (football), mirrors the existing scout logger
const toAbs = (spot: string): number | null => {
  const m = (spot || '').trim().toUpperCase().match(/^(OWN|OPP)?\s*(\d{1,2})$/)
  if (!m) return null
  const yl = Number(m[2])
  if (m[1] === 'OPP') return 100 - yl
  return yl
}
const toSpot = (abs: number): string => {
  const a = Math.max(1, Math.min(99, abs))
  return a === 50 ? '50' : a < 50 ? `OWN ${a}` : `OPP ${100 - a}`
}
const mmssToSec = (s?: string): number | null => {
  const m = (s || '').match(/^(\d{1,2}):(\d{2})$/)
  return m ? Number(m[1]) * 60 + Number(m[2]) : null
}
// Let the coach just type digits mid-game: "1042" -> "10:42", "942" -> "9:42".
// Strip non-digits, keep up to 4 (MMSS), auto-insert the colon before the last two,
// and clamp an impossible seconds value to 59 ("1099" -> "10:59").
const formatClockInput = (raw?: string): string => {
  const d = (raw || '').replace(/\D/g, '').slice(0, 4)
  if (d.length <= 2) return d
  const ss = Number(d.slice(-2)) > 59 ? '59' : d.slice(-2)
  return `${d.slice(0, d.length - 2)}:${ss}`
}
// Default is the 4-quarter format; the 2-half format is the only other structure with its
// own bonus rules today. A full in-app format selector lands in Phase 4. (The legacy
// 'college_men' league_format value still maps to halves_2 for games created before the
// structure-based values existed.)
const pickBbFormat = (cfg?: { league_format?: string } | null): GameFormat =>
  (cfg?.league_format === 'halves_2' || cfg?.league_format === 'college_men') ? 'halves_2' : 'quarters_4'

// The live possession state is DERIVED from the play log (stateFromPlays), not an in-memory
// timeline, so a reload or a load-effect re-seed can never lose undo history. On load we only
// need the game FORMAT (quarters_4 / halves_2); a stored snapshot's format wins over the
// setup default so a resumed game keeps the format it was created with.
function readFormat(cfg: { league_format?: string } | null, snapshot: { format?: string } | null | undefined): GameFormat {
  if (snapshot?.format === 'halves_2' || snapshot?.format === 'quarters_4') return snapshot.format
  return pickBbFormat(cfg)
}

export default function LoggerPage() {
  const { user, isLoading, fetchMe } = useAuth()
  const router = useRouter()
  const params = useParams()
  const sessionId = String(params.id)

  const [config, setConfig] = useState<Config | null>(null)
  const [opponent, setOpponent] = useState('')
  const [plays, setPlays] = useState<Play[]>([])
  const [mode, setModeRaw] = useState<LoggerMode>('us')
  const [period, setPeriod] = useState('1')          // quarter or half
  const [scoreUs, setScoreUs] = useState('0')
  const [scoreThem, setScoreThem] = useState('0')
  const [clock, setClock] = useState('')
  const [cur, setCur] = useState<Cur>({ down: '1', distance: '10', field_position: '' })
  const [quick, setQuick] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [ok, setOk] = useState('')
  const [filterSide, setFilterSide] = useState('all')
  const [editing, setEditing] = useState<string | null>(null)
  const [reportScope, setReportScope] = useState('full')
  const [online, setOnline] = useState(true)
  // $7 Live Tracker gate. The server refuses every write for an unpaid org; when it
  // does, the entry panel is replaced by the paywall (the log stays readable).
  const [locked, setLocked] = useState<string | null>(null)
  // Basketball possession (Phase 1). The live state is DERIVED from `plays` (each basketball
  // play carries its reducer event), so a tap and its possession advance can never desync and
  // UNDO is just "replay one fewer play" — exact and reload-proof. We keep only the game format
  // and the last server snapshot (a fallback for legacy games whose plays predate the reducer).
  const [fmt, setFmt] = useState<GameFormat>('quarters_4')
  const [snapshotState, setSnapshotState] = useState<PossessionState | null>(null)
  // Phase 2 set tagging: the current offensive + defensive set, sticky across possessions
  // until the coach calls a new one. Every basketball play (tap or voice) carries them, so
  // defensive reads stop falling into results-based labeling once a set has been called.
  const [curOffSet, setCurOffSet] = useState('')
  const [curDefSet, setCurDefSet] = useState('')
  // Labeled court: a tapped field goal (made/missed) with no spot yet pauses on the court so the
  // manager can tap the spot. Holds the action awaiting a zone tap or "No spot / skip".
  const [pendingShot, setPendingShot] = useState<Action | null>(null)
  // The team's own offensive set names, added by the coach; they join the voice grammar.
  const [customOffSets, setCustomOffSets] = useState<string[]>([])
  // Two-person confirmation mode (Phase 2, PR B). `role` comes from ?role= on the joiner's
  // URL (read from window, so no Suspense boundary is required); the primary turns the mode on
  // by tapping "Invite second device", which mints the join code. `twoPerson` gates ALL new
  // behavior (server polling + split/confirm UI) — with no role and no code this stays inert,
  // so the verified single-device logger is byte-for-byte unchanged.
  const [role, setRole] = useState<string | null>(null)
  const [joinCode, setJoinCode] = useState<string | null>(null)

  const playsRef = useRef<Play[]>([])
  const syncing = useRef(false)
  // Refs so the stable `sync` callback can trigger the solo post-flush reconcile without
  // re-creating on every two-person toggle (item 3). twoPersonRef gates it off in two-person
  // mode, which already reconciles via its ~2.5s poll.
  const twoPersonRef = useRef(false)
  const reconcileRef = useRef<null | (() => void)>(null)
  useEffect(() => { playsRef.current = plays }, [plays])
  // Persist every play the instant it changes, so a crash / reload / dead zone
  // never loses the log (survives with the session config cache below).
  useEffect(() => { if (config) savePlays(sessionId, plays) }, [plays, sessionId, config])

  // Flush unsynced plays to the server. Idempotent: the server dedupes on client_uid,
  // so re-sending queued plays after a reconnect never duplicates. Stable (reads a ref).
  const sync = useCallback(async () => {
    if (syncing.current) return
    const pending = pendingToFlush(playsRef.current)
    if (!pending.length) return
    syncing.current = true
    try {
      const payloads = pending.map(({ synced, event_id, _pending, _failed, ...rest }) => rest)
      const r = await api.post('/live/plays', { session_id: sessionId, plays: payloads })
      const syncedUids: string[] = r.data?.synced_uids || []
      const uidToEvent: Record<string, string> = {}
      ;(r.data?.written || []).forEach((w: any) => { if (w.client_uid) uidToEvent[w.client_uid] = w.event_id })
      setPlays(ps => applyFlushResult(ps, syncedUids, uidToEvent))
      setOnline(true)
      // Item 3: after a successful flush, reconcile against the server's authoritative log so
      // the SERVER wins. Solo only (two-person already reconciles via its poll). Deferred so
      // playsRef reflects the just-synced flags before the reconcile compares logs.
      setTimeout(() => { if (!twoPersonRef.current) reconcileRef.current?.() }, 0)
    } catch (e) {
      const pw = paywallFromError(e)
      if (pw) { setLocked(pw.message); return }   // not offline: the account is locked
      setOnline(false)   // stays queued + persisted; retried on reconnect / interval
    } finally { syncing.current = false }
  }, [sessionId])

  // Two-person: the joiner arrives with ?role=. Read it once from the URL (window, not
  // useSearchParams, so the build needs no Suspense boundary). An unknown value is ignored.
  useEffect(() => {
    try {
      const r = new URLSearchParams(window.location.search).get('role')
      if (r === 'confirm' || r === 'split_offense' || r === 'split_defense') setRole(r)
    } catch { /* ignore */ }
  }, [])

  // Primary device: mint (or re-read) the short join code and turn two-person mode on.
  const startTwoPerson = useCallback(async () => {
    try {
      const r = await api.post(`/live/${sessionId}/join-code`)
      setJoinCode(r.data.join_code)
    } catch (e) {
      const pw = paywallFromError(e)
      if (pw) setLocked(pw.message)
    }
  }, [sessionId])

  // Two-person pull: merge the server's authoritative play log (the other device's plays +
  // any confirm/flag annotations) with this device's own unsynced plays, exactly like the load
  // effect. The merged log is server-ordered, so SPLIT plays interleave in timestamp order and
  // possession (derived from the log) stays identical to a single device. Local unsynced plays
  // are preserved so a device that is briefly offline never loses what it logged.
  const refreshFromServer = useCallback(async () => {
    try {
      const r = await api.get(`/live/session/${sessionId}`)
      const server: Play[] = (r.data.plays || []).map((p: any) => ({ ...p, synced: true, client_uid: p.client_uid || p.event_id }))
      const serverUids = new Set(server.map(s => s.client_uid))
      const unsynced = playsRef.current.filter(p => !p.synced && p.client_uid && !serverUids.has(p.client_uid))
      const all = [...server, ...unsynced]
      setPlays(all)
      // Basketball is fully log-authoritative in two-person mode: follow the merged log's score
      // + period so every device shows the same board. (Left to the manual selectors otherwise.)
      if (r.data.config?.sport === 'basketball') {
        const restored = restoreFromPlays(all, true)
        setScoreUs(restored.scoreUs); setScoreThem(restored.scoreThem)
        const snap = r.data.possession_state?.state
        setSnapshotState(snap && typeof snap === 'object' && Object.keys(snap).length ? (snap as PossessionState) : null)
      }
      setOnline(true)
    } catch { setOnline(false) }
  }, [sessionId])

  // Item 3 (solo): after a successful flush, pull the server's authoritative log and let the
  // SERVER win. The screen is touched ONLY when a play actually changed (playsChanged guard),
  // so a server that already agrees causes no re-render, no reordering. Any still-unsynced
  // local play is preserved by mergeServerPlays. Two-person mode uses refreshFromServer.
  const reconcileSolo = useCallback(async () => {
    try {
      const r = await api.get(`/live/session/${sessionId}`)
      const server: Play[] = (r.data.plays || []).map((p: any) => ({ ...p, synced: true, client_uid: p.client_uid || p.event_id }))
      const merged = mergeServerPlays(server, playsRef.current) as Play[]
      if (!playsChanged(merged, playsRef.current)) { setOnline(true); return }
      setPlays(merged)
      const isBBnow = r.data.config?.sport === 'basketball'
      const restored = restoreFromPlays(merged, isBBnow)
      setScoreUs(restored.scoreUs); setScoreThem(restored.scoreThem)
      if (restored.period) setPeriod(restored.period)
      if (restored.mode) setModeRaw(restored.mode)
      if (isBBnow) {
        const snap = r.data.possession_state?.state
        setSnapshotState(snap && typeof snap === 'object' && Object.keys(snap).length ? (snap as PossessionState) : null)
      }
      setOnline(true)
    } catch { setOnline(false) }
  }, [sessionId])

  useEffect(() => { fetchMe() }, [])
  useEffect(() => { if (!isLoading && !user) router.push('/login') }, [isLoading, user])

  // Load: recover from local cache instantly, then reconcile with the server. If the
  // server is unreachable, keep the cached config + queued plays so logging continues.
  useEffect(() => {
    if (!user) return
    const localPlays = loadPlays(sessionId)
    const localCfg = loadCfg(sessionId)
    if (localCfg) setConfig(localCfg)
    if (localPlays.length) setPlays(localPlays)
    // Primary-side two-person durability (Fix 2): the joiner's role lives in the URL and
    // survives a reload / mobile tab-discard, but the primary turned two-person on by tapping
    // "Invite second device" into in-memory state — a reload silently dropped it and stopped
    // the primary's poll while the joiner kept polling, so the head coach's phone lagged the
    // joiner's newest play until a manual reload. The join code lives on the session, so we
    // restore it here — instantly from cache, then authoritatively from the server below — and
    // both sides poll on the same durable trigger and cadence.
    if (localCfg?.join_code) setJoinCode(localCfg.join_code)
    // Set the format from the cached config in the same synchronous batch as setConfig,
    // so a reload's first paint reads the real period label (H1 for halves) instead of
    // flashing the quarters_4 default (Q1) until the server response arrives. (#16 polish)
    if (localCfg && localCfg.sport === 'basketball') setFmt(readFormat(localCfg, null))
    api.get(`/live/session/${sessionId}`).then(r => {
      setConfig(r.data.config); saveCfg(sessionId, r.data.config)
      if (r.data.config?.join_code) setJoinCode(r.data.config.join_code)   // resume two-person on the primary after a reload
      setOpponent(r.data.opponent || 'Opponent')
      const server: Play[] = (r.data.plays || []).map((p: any) => ({ ...p, synced: true, client_uid: p.client_uid || p.event_id }))
      const serverUids = new Set(server.map(s => s.client_uid))
      const unsynced = (localPlays.length ? localPlays : []).filter(p => !p.synced && p.client_uid && !serverUids.has(p.client_uid))
      const all = [...server, ...unsynced]
      setPlays(all)
      // A hard reload restores the score, period and possession of the last play, so
      // the next play (and the report's Score & Momentum) doesn't restart at 0-0 Q1.
      const restored = restoreFromPlays(all, r.data.config?.sport === 'basketball')
      setScoreUs(restored.scoreUs); setScoreThem(restored.scoreThem)
      if (restored.period) setPeriod(restored.period)
      if (restored.mode) setModeRaw(restored.mode)
      // Seed the possession timeline: prefer the server's authoritative snapshot, else
      // rebuild an opening state from the restored period/possession of the last play.
      if (r.data.config?.sport === 'basketball') {
        setFmt(readFormat(r.data.config, r.data.possession_state))
        const snap = r.data.possession_state?.state
        setSnapshotState(snap && typeof snap === 'object' && Object.keys(snap).length ? (snap as PossessionState) : null)
      }
      setOnline(true)
      setTimeout(() => sync(), 0)
    }).catch(e => {
      if (localCfg && localPlays.length) {
        const restored = restoreFromPlays(localPlays, localCfg.sport === 'basketball')
        setScoreUs(restored.scoreUs); setScoreThem(restored.scoreThem)
        if (restored.period) setPeriod(restored.period)
        if (restored.mode) setModeRaw(restored.mode)
        if (localCfg.sport === 'basketball') setFmt(readFormat(localCfg, null))
      }
      // Offline / server error: only hard-fail if we have nothing cached to work from.
      if (localCfg) { setOnline(false) }
      else { setError(e?.response?.data?.detail || 'Could not load this game session.') }
    })
    // Read-only check so an unpaid coach sees the paywall before tapping anything.
    api.get('/live/access').then(r => { if (r.data && r.data.has_access === false) setLocked('') }).catch(() => {})
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [user, sessionId])

  // Reconnect + periodic retry so a queued log flushes the moment the network returns.
  useEffect(() => {
    const goOnline = () => { setOnline(true); sync() }
    const goOffline = () => setOnline(false)
    if (typeof navigator !== 'undefined') setOnline(navigator.onLine)
    window.addEventListener('online', goOnline)
    window.addEventListener('offline', goOffline)
    const id = setInterval(() => { if (typeof navigator === 'undefined' || navigator.onLine) sync() }, 12000)
    return () => { window.removeEventListener('online', goOnline); window.removeEventListener('offline', goOffline); clearInterval(id) }
  }, [sync])

  // Two-person mode is on once this device has a role (joiner) or a join code (primary).
  const twoPerson = !!role || !!joinCode
  // Keep the refs the stable `sync` callback reads current (item 3 post-flush reconcile).
  useEffect(() => { twoPersonRef.current = twoPerson }, [twoPerson])
  useEffect(() => { reconcileRef.current = reconcileSolo }, [reconcileSolo])

  // Two-person poll: pull the merged log every ~2.5s so each device sees the other's plays
  // (and the confirmer's flags) within a couple of seconds. Inert for a single device.
  useEffect(() => {
    if (!twoPerson || !config) return
    refreshFromServer()
    const id = setInterval(() => { if (typeof navigator === 'undefined' || navigator.onLine) refreshFromServer() }, 2500)
    return () => clearInterval(id)
  }, [twoPerson, config, refreshFromServer])

  const unsynced = plays.filter(p => !p.synced).length

  const sport = config?.sport || 'football'
  const isFB = sport === 'football' || sport === 'flag_football'
  const isFlag = sport === 'flag_football'
  const isBB = sport === 'basketball'
  const systems: TermSystem[] = parseTermSystems(config?.terminology_system)
  const lateGame = isBB && (() => { const s = mmssToSec(clock); return s !== null && s < 120 })()

  // The live possession state, derived from the play log. A possession-screen game replays its
  // events (exact + reload-proof); a legacy game with no events falls back to the last stored
  // snapshot. This is what the screen renders and what UNDO rewinds.
  const computeState = useCallback(
    (ps: Play[]): PossessionState =>
      (!playsHaveEvents(ps) && ps.length > 0 && snapshotState) ? snapshotState : stateFromPlays(ps, fmt),
    [fmt, snapshotState],
  )
  const possState = useMemo(() => computeState(plays), [computeState, plays])

  // Numeric current period for logging + report scope. Basketball reads it from the derived
  // possession state (the state machine owns the period); football/manual uses the selector.
  const periodNum = isBB ? possState.period : (period === 'OT' ? 5 : (Number(period) || 1))

  // Two-person SPLIT gating + CONFIRM read-only (basketball). The split side owns live
  // possessions; the opening tip, a pending rebound and a free-throw trip are SHARED — either
  // device resolves them, exactly as on one phone (brief item 3). CONFIRM is always read-only:
  // the first phone logs, this phone confirms/flags. screenLock, when set, makes the possession
  // screen read-only. For a single device (no role) both are null and the screen is unchanged.
  const splitSide = role === 'split_offense' ? 'us' : role === 'split_defense' ? 'them' : null
  const confirmMode = role === 'confirm'
  const splitShared = isBB && (possState.reboundPending || !!possState.ftTrip || possState.possession == null)
  const splitLock = (isBB && splitSide && !splitShared && possState.possession && possState.possession !== splitSide)
    ? `${possState.possession === 'us' ? 'Our' : 'Their'} ball — the other phone is logging this possession`
    : null
  const screenLock = confirmMode ? "You're confirming — the first phone logs the plays" : splitLock

  // Switching play type clears the other type's detail (no run gap on a pass, etc.).
  const set = (k: string, v: any) => setCur(c => (
    (k === 'play_type' || k === 'opp_play_type') ? switchPlayType(c, k, v) : { ...c, [k]: v }))
  // Switching Our Ball / Their Ball / Special Teams starts a clean entry (keeps only
  // down, distance and ball spot), so a Special Teams play can never inherit the
  // previous play's opp_formation / opp_play_type.
  const setMode = (m: LoggerMode) => {
    if (m === mode) return
    setModeRaw(m)
    setCur(c => resetEntry(c))
  }
  const toggleQuick = () => { setQuick(q => !q); setCur(c => resetEntry(c)) }
  const roster = (opp: boolean) => (opp ? config?.opponent_roster : config?.our_roster) || []

  const buildPlay = (nextUs: string, nextThem: string): Play => {
    const possession = mode === 'them' ? 'them' : 'us'
    const p: Play = {
      possession,
      side: mode === 'st' ? 'special_teams' : undefined,
      play_number: plays.length + 1,
      time_clock: clock || undefined,
      time_seconds: mmssToSec(clock) ?? undefined,
      // The score AFTER this play (a scoring tap is already applied).
      score_us: Number(nextUs) || 0,
      score_them: Number(nextThem) || 0,
      is_quick_log: quick || undefined,
      // Only this unit's fields are logged; nothing leaks from another mode.
      ...stripForeign(mode, cur, quick),
    }
    if (isBB) { p.half = periodNum; if (lateGame) p.late_game = true }
    else { p.quarter = periodNum }
    // Derive the primary player (-> Event.player, which the tendency engine reads
    // for player-level tendencies) from whichever jersey fits this play.
    if (!p.primary_player_jersey) {
      p.primary_player_jersey = isBB
        ? (mode === 'them' ? p.opp_shooter : (p.shooter_jersey || p.ball_handler_jersey))
        : mode === 'st' ? (p.returner_jersey || p.kicker_jersey)
          : mode === 'them' ? (p.stop_maker_jersey || p.opp_ball_carrier || p.opp_target)
            : (p.ball_carrier_jersey || p.target_jersey)
    }
    // numeric coercions for the columns the engine reads
    if (p.down) p.down = Number(p.down)
    if (p.distance) p.distance = Number(p.distance)
    if (p.yards_gained !== undefined && p.yards_gained !== '') p.yards_gained = Number(p.yards_gained)
    return p
  }

  const advance = () => {
    // Every logged play starts the next one from a clean entry (no carried-over
    // formation / play type / result). Football offense also auto-advances below.
    if (!isFB || mode !== 'us' || quick) { setCur(c => resetEntry(c)); return }
    const gained = Number(cur.yards_gained) || 0
    const dist = Number(cur.distance) || 10
    const dn = Number(cur.down) || 1
    const changePoss = /turnover|interception|touchdown|downs|punt|safety|fumble/i.test(String(cur.result || '') + String(cur.pass_result || ''))
    const converted = gained >= dist
    let nDown = dn + 1, nDist = Math.max(dist - gained, 1)
    if (changePoss || converted || dn >= 4) { nDown = 1; nDist = 10 }
    let nSpot = cur.field_position
    const abs = toAbs(cur.field_position || '')
    if (abs != null && !changePoss) nSpot = toSpot(abs + gained)
    if (changePoss) nSpot = ''
    setCur({ down: String(nDown), distance: String(nDist), field_position: nSpot })
  }

  const log = useCallback(() => {
    if (!config) return
    if (locked !== null) return
    // A scoring result (Touchdown, Made FG, 2 pts, Gave Up 3, ...) moves the score
    // boxes, and the play stores the score after it, which the report reads.
    const delta = scoreDelta(sport, mode, cur, quick)
    const [nextUs, nextThem] = applyScore(scoreUs, scoreThem, delta)
    if (delta.us || delta.them) { setScoreUs(nextUs); setScoreThem(nextThem) }
    const play = buildPlay(nextUs, nextThem)
    setError(''); setOk('')
    // Add to the local queue immediately (persisted by the effect above); the play is
    // safe even with no connection. Then attempt a flush — offline, it just stays queued.
    setPlays(ps => [...ps, { ...play, client_uid: newUid(), synced: false }])
    advance()
    setOk(delta.us || delta.them ? `logged · score ${nextUs}-${nextThem}` : 'logged'); setTimeout(() => setOk(''), 1400)
    setTimeout(() => sync(), 0)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [config, cur, mode, period, clock, scoreUs, scoreThem, quick, sync, plays.length, locked, sport])

  const undo = async () => {
    const last = plays[plays.length - 1]
    if (!last) return
    setPlays(ps => ps.slice(0, -1))
    // Roll the score back to before the undone play, but only if the coach hasn't
    // hand-edited the boxes since (a manual correction always wins).
    if (String(last.score_us ?? '') === String(Number(scoreUs) || 0) && String(last.score_them ?? '') === String(Number(scoreThem) || 0)) {
      const prev = plays[plays.length - 2]
      setScoreUs(String(prev ? Number(prev.score_us) || 0 : 0))
      setScoreThem(String(prev ? Number(prev.score_them) || 0 : 0))
    }
    if (last.event_id) { try { await api.delete(`/live/play/${last.event_id}`) } catch {} }
  }

  // ── basketball possession path (Phase 1) ────────────────────────────────────
  // The server-authoritative snapshot. Fire-and-forget: the play queue is the durable log, so
  // a failed/offline snapshot never blocks logging; it is a reload/second-device convenience.
  const putSnapshot = useCallback((st: PossessionState) => {
    api.put(`/live/session/${sessionId}/state`, {
      format: st.format, period: st.period, possession: st.possession, arrow: st.arrow, state: st,
    }).catch(() => {})
  }, [sessionId])

  // One tap (or one voice play): plan the event, put any points on the board, log ONE play
  // in the existing BB vocabulary, advance the possession timeline, persist the snapshot.
  // A voice play takes the SAME path (one source of truth for possession + points); it just
  // merges its additive metadata (openness, spot, inbound side, credits) + cost telemetry
  // onto the play row and maps the spoken jersey onto the right shooter/foul field.
  const logEvent = useCallback((action: Action, voice?: VoiceLog, spot?: ShotSpot) => {
    if (!config || locked !== null) return
    const state = possState
    const p = plan(state, action)
    const next = applyEvent(state, p.event)
    if (next === state) return            // not allowed right now: log nothing (never desyncs)
    const [nextUs, nextThem] = applyScore(scoreUs, scoreThem, p.points)
    if (p.points.us || p.points.them) { setScoreUs(nextUs); setScoreThem(nextThem) }
    // Sets: a spoken set on this utterance wins and becomes sticky; otherwise the sticky
    // set carries. set_play_name = our offensive set, defensive_set = the called defense
    // (what the halftime loop reads to leave results-based labeling behind).
    const spokenOff = voice?.extra?.off_set
    const spokenDef = voice?.extra?.def_set
    if (spokenOff && spokenOff !== curOffSet) setCurOffSet(spokenOff)
    if (spokenDef && spokenDef !== curDefSet) setCurDefSet(spokenDef)
    const offS = spokenOff || curOffSet
    const defS = spokenDef || curDefSet
    const play: Play = {
      ...p.row,
      ...(voice ? voiceRowFor(action, p, state, voice) : {}),
      ...(spot ? { shot_spot: spot } : {}),   // tapped labeled-court spot (same field/vocab as voice)
      ...(offS ? { set_play_name: offS } : {}),
      ...(defS ? { defensive_set: defS } : {}),
      play_number: plays.length + 1,
      time_clock: clock || undefined,
      time_seconds: mmssToSec(clock) ?? undefined,
      score_us: Number(nextUs) || 0,
      score_them: Number(nextThem) || 0,
      half: state.period,                 // tag the play with the period it happened in
      poss_event: p.event,                // reducer event -> rebuilds the exact state on reload
      client_uid: newUid(),
      synced: false,
    }
    setPlays(ps => [...ps, play])
    putSnapshot(next)
    setError(''); setOk(p.points.us || p.points.them ? `logged · ${nextUs}-${nextThem}` : 'logged')
    setTimeout(() => setOk(''), 1200)
    setTimeout(() => sync(), 0)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [config, locked, possState, scoreUs, scoreThem, clock, plays.length, sync, putSnapshot, curOffSet, curDefSet])

  // Tap entry point for the possession pad. A field-goal attempt (made/missed) with no spot yet
  // pauses on the labeled court; every other action (tips, rebounds, turnovers, fouls, free
  // throws, end period) logs exactly as before. Logging a shot never REQUIRES a spot — the court
  // offers "No spot / skip", and the next play is never blocked.
  const onCourtAwareAction = useCallback((action: Action) => {
    if (action.kind === 'made' || action.kind === 'missed') { setPendingShot(action); return }
    logEvent(action)
  }, [logEvent])

  // A set-only voice utterance ("ran Horns", "they're in a 2-3") logs no play; it just
  // updates the sticky set that every following play carries. Never blocks entry.
  const applySetTag = useCallback((off?: string, def?: string) => {
    if (off) setCurOffSet(off)
    if (def) setCurDefSet(def)
    const parts = [off ? `set ${off}` : '', def ? `def ${def}` : ''].filter(Boolean)
    setOk(parts.length ? `tagged · ${parts.join(' · ')}` : 'set tagged')
    setTimeout(() => setOk(''), 1600)
  }, [])

  // The team's offensive set names persist per session so the voice grammar keeps knowing
  // them across reloads. Seeds (motion/Horns/flex/...) live in the grammar; this is extras.
  const setsKey = `coachlenz_off_sets_${sessionId}`
  useEffect(() => {
    try { const raw = localStorage.getItem(setsKey); if (raw) setCustomOffSets(JSON.parse(raw)) } catch { /* ignore */ }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId])
  const addCustomSet = useCallback((name: string) => {
    const n = name.trim().slice(0, 24)
    if (!n) return
    setCustomOffSets(prev => {
      if (prev.some(x => x.toLowerCase() === n.toLowerCase())) return prev
      const next = [...prev, n]
      try { localStorage.setItem(setsKey, JSON.stringify(next)) } catch { /* ignore */ }
      return next
    })
    setCurOffSet(n)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [setsKey])

  // Undo reverses the last tap: pop the play (rolling the score back unless hand-edited),
  // step the timeline back to the EXACT prior state, and persist it.
  const undoEvent = useCallback(async () => {
    const last = plays[plays.length - 1]
    if (!last) return
    const remaining = plays.slice(0, -1)
    setPlays(remaining)
    if (String(last.score_us ?? '') === String(Number(scoreUs) || 0) && String(last.score_them ?? '') === String(Number(scoreThem) || 0)) {
      const prev = remaining[remaining.length - 1]
      setScoreUs(String(prev ? Number(prev.score_us) || 0 : 0))
      setScoreThem(String(prev ? Number(prev.score_them) || 0 : 0))
    }
    // The prior state is the play log with the last play dropped, replayed from the opening
    // state — exact across period / free-throw / possession boundaries, and identical to what
    // a reload would show because it is the same derivation (stateFromPlays).
    putSnapshot(computeState(remaining))
    if (last.event_id) { try { await api.delete(`/live/play/${last.event_id}`) } catch {} }
  }, [plays, scoreUs, scoreThem, computeState, putSnapshot])

  // Edits are keyed by client_uid (stable offline). A synced play also hits the server;
  // an unsynced (queued) play just updates locally and carries the change when it syncs.
  async function flagPlay(p: Play) {
    const next = !p.is_coaching_point
    setPlays(ps => ps.map(x => (x.client_uid === p.client_uid ? { ...x, is_coaching_point: next } : x)))
    if (p.event_id) { try { await api.post(`/live/play/${p.event_id}/flag`, { is_coaching_point: next }) } catch {} }
  }
  async function deletePlay(p: Play) {
    setPlays(ps => ps.filter(x => x.client_uid !== p.client_uid))
    setEditing(null)
    if (p.event_id) { try { await api.delete(`/live/play/${p.event_id}`) } catch {} }
  }
  // Two-person confirm/flag. Confirmation only annotates the play (never points/possession),
  // so it never desyncs the log. Optimistic locally, then to the server; the next poll on the
  // primary's phone surfaces the flag. 'unconfirmed' clears it.
  async function confirmPlay(p: Play, status: 'confirmed' | 'flagged' | 'unconfirmed', note?: string) {
    setPlays(ps => ps.map(x => (x.client_uid === p.client_uid ? {
      ...x,
      confirm_status: status === 'unconfirmed' ? undefined : status,
      confirm_note: status === 'flagged' ? (note ?? x.confirm_note) : undefined,
    } : x)))
    if (p.event_id) { try { await api.post(`/live/play/${p.event_id}/confirm`, { status, note }) } catch {} }
  }
  async function saveEdit(p: Play, patch: any) {
    setPlays(ps => ps.map(x => (x.client_uid === p.client_uid ? { ...x, ...patch } : x)))
    if (p.event_id) { try { await api.patch(`/live/play/${p.event_id}`, patch) } catch {} }
    setEditing(null)
  }

  // In-flight guard: a double tap (or Halftime + Generate together) sends one request.
  const reporting = useRef(false)
  async function report(scope: string) {
    if (reporting.current) return
    reporting.current = true
    setBusy(true); setError('')
    try {
      // Flush any queued plays first so the report includes the latest log.
      await sync()
      const r = await api.post('/live/report', { session_id: sessionId, scope, period: periodNum })
      router.push(`/reports/${r.data.report_id}`)
    } catch (e: any) {
      const pw = paywallFromError(e)
      if (pw) setLocked(pw.message)
      else setError(reportFailureMessage(e))
      setBusy(false)
      reporting.current = false
    }
  }

  const filtered = useMemo(() => {
    let list = [...plays].reverse()
    if (filterSide !== 'all') list = list.filter(p => (p.side || (p.possession === 'them' ? 'defense' : 'offense')) === filterSide)
    return list
  }, [plays, filterSide])

  if (isLoading || !user || !config) {
    return <div style={{ minHeight: '100vh', background: 'var(--bg)', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
      {error ? <div style={{ color: 'var(--red)' }}>{error}</div> : <Loader2 className="animate-spin" style={{ color: 'var(--gold)' }} />}
    </div>
  }

  const periods = isBB ? ['1', '2', 'OT'] : ['1', '2', '3', '4', 'OT']
  const modeBtn = (m: LoggerMode, label: string) => (
    <button onClick={() => setMode(m)} style={{
      flex: 1, minHeight: 46, borderRadius: 8, fontSize: 14, fontWeight: 800, cursor: 'pointer',
      border: '1px solid ' + (mode === m ? 'var(--gold)' : 'var(--border2)'),
      background: mode === m ? 'rgba(201,168,76,0.18)' : 'var(--bg3)',
      color: mode === m ? 'var(--gold)' : 'var(--text2)',
    }}>{label}</button>
  )

  return (
    <div style={{ minHeight: '100vh', background: 'var(--bg)', color: 'var(--text)' }}>
      {/* sticky header */}
      <div style={{ position: 'sticky', top: 0, zIndex: 5, background: 'var(--bg)', borderBottom: '1px solid var(--border2)', padding: '10px 14px' }}>
        <div style={{ maxWidth: 720, margin: '0 auto', display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
          <Zap size={18} style={{ color: 'var(--gold)' }} />
          <b style={{ fontSize: 15 }}>{config.team_name || 'Us'} vs {opponent}</b>
          <div style={{ display: 'inline-flex', alignItems: 'center', gap: 6, marginLeft: 'auto' }}>
            <input aria-label="Our score" data-testid="score-us" style={{ ...input, width: 56, minHeight: TAP_MIN, textAlign: 'center', padding: 6, fontSize: 18, fontWeight: 800 }} inputMode="numeric" value={scoreUs} onChange={e => setScoreUs(e.target.value.replace(/\D/g, '').slice(0, 3))} />
            <span style={{ color: 'var(--text3)' }}>–</span>
            <input aria-label="Their score" data-testid="score-them" style={{ ...input, width: 56, minHeight: TAP_MIN, textAlign: 'center', padding: 6, fontSize: 18, fontWeight: 800 }} inputMode="numeric" value={scoreThem} onChange={e => setScoreThem(e.target.value.replace(/\D/g, '').slice(0, 3))} />
          </div>
        </div>
        <div style={{ maxWidth: 720, margin: '6px auto 0', display: 'flex', gap: 8, alignItems: 'center', fontSize: 12, color: 'var(--text3)' }}>
          <span>{plays.length} plays</span>
          {ok && <span style={{ color: 'var(--green3)' }}>✓ {ok}</span>}
          {/* Offline / sync status: green = all saved, gold = queued locally, red = offline */}
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 5, fontWeight: 700,
            color: !online ? 'var(--red)' : unsynced ? 'var(--gold)' : 'var(--green3)' }}>
            <span style={{ width: 7, height: 7, borderRadius: '50%', background: 'currentColor' }} />
            {!online ? `Offline · ${unsynced} queued` : unsynced ? `Saving ${unsynced}…` : 'All saved'}
          </span>
          <span style={{ marginLeft: 'auto', display: 'inline-flex', gap: 6 }}>
            <input aria-label="Game clock" style={{ ...input, width: 84, minHeight: TAP_MIN, textAlign: 'center', padding: 5 }} placeholder="MM:SS" inputMode="numeric" value={clock} onChange={e => setClock(formatClockInput(e.target.value))} title="Just type the digits — 1042 becomes 10:42" />
          </span>
        </div>
      </div>

      <div style={{ maxWidth: 720, margin: '0 auto', padding: '12px 14px 40px' }}>
        {error && <div style={{ background: 'var(--redl)', color: 'var(--red)', borderRadius: 8, padding: '10px 14px', marginBottom: 12, fontSize: 13 }}>{error}</div>}

        {/* ── two-person mode bar: joiner badge / primary join code / invite button ── */}
        {role ? (
          <div style={{ ...card, display: 'flex', alignItems: 'center', gap: 10 }} data-testid="two-person-badge">
            <Users size={16} style={{ color: 'var(--gold)' }} />
            <b style={{ fontSize: 13 }}>Two-person · {role === 'confirm' ? 'Confirming' : role === 'split_offense' ? 'Split — our offense' : 'Split — our defense'}</b>
            <span style={{ marginLeft: 'auto', fontSize: 12, fontWeight: 700, color: online ? 'var(--green3)' : 'var(--red)' }}>{online ? 'live' : 'offline'}</span>
          </div>
        ) : joinCode ? (
          <div style={{ ...card, textAlign: 'center' }} data-testid="join-code-display">
            <span style={lbl}>Second device — join code</span>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 16, flexWrap: 'wrap' }}>
              <div style={{ fontSize: 34, fontWeight: 900, letterSpacing: '0.22em', color: 'var(--gold)' }}>{joinCode}</div>
              {typeof window !== 'undefined' && (
                <span data-testid="join-qr" aria-label="Scan to join this game" style={{ background: '#fff', padding: 8, borderRadius: 10, lineHeight: 0, display: 'inline-block' }}>
                  <QRCodeSVG value={buildJoinUrl(window.location.origin, joinCode)} size={140} level="M" />
                </span>
              )}
            </div>
            <p style={{ fontSize: 12, color: 'var(--text3)', margin: '8px 0 0' }}>
              On the other phone, open <b>{(typeof window !== 'undefined' ? window.location.host : 'coachlenz.com')}/live/join</b> and enter this code.
            </p>
          </div>
        ) : (
          <button onClick={startTwoPerson} data-testid="invite-second-device" style={{
            width: '100%', minHeight: 48, borderRadius: 10, marginBottom: 12, cursor: 'pointer', fontWeight: 700, fontSize: 13,
            border: '1px solid var(--border2)', background: 'var(--bg2)', color: 'var(--text2)',
            display: 'inline-flex', alignItems: 'center', justifyContent: 'center', gap: 8,
          }}><Users size={15} /> Invite second device</button>
        )}

        {/* period + possession — football keeps the manual quarter/unit selectors; basketball
            drives possession automatically from the state machine (its banner shows period). */}
        {!isBB && (
          <div style={card}>
            <Field label="Quarter">
              <TapGroup options={periods} value={period} onChange={setPeriod} cols={periods.length} />
            </Field>
            <div style={{ display: 'flex', gap: 8 }}>
              {modeBtn('us', '🏈 Our Ball'.replace('🏈', SPORT_META[sport]?.emoji || '🏈'))}
              {modeBtn('them', 'Their Ball')}
              {modeBtn('st', 'Special Teams')}
            </div>
          </div>
        )}

        {locked !== null && <LiveTrackerPaywall message={locked || undefined} />}

        {locked === null && (<>
        {isBB ? (
          <>
            {lateGame && <div style={{ margin: '0 0 12px', fontSize: 12, color: 'var(--gold)', fontWeight: 700, textAlign: 'center' }}>⏱ Late game (&lt;2:00), flagged automatically</div>}
            <PossessionScreen
              state={possState}
              hasPlays={plays.length > 0}
              last3={plays.slice(-3).reverse().map(p => withSpotLabel(playSummary(p, true), p.shot_spot))}
              onAction={onCourtAwareAction}
              onUndo={undoEvent}
              canUndo={plays.length > 0}
              lockReason={screenLock}
            />
            {/* Labeled court: appears at the shot, never a permanent fixture; one zone tap records
                the spot and dismisses, "No spot / skip" logs exactly as today. */}
            {pendingShot && (
              <div role="dialog" aria-modal="true" aria-label="Where did the shot come from?"
                onClick={() => { const a = pendingShot; setPendingShot(null); logEvent(a) }}
                style={{ position: 'fixed', inset: 0, zIndex: 50, background: 'rgba(0,0,0,0.6)', display: 'flex', alignItems: 'center', justifyContent: 'center', padding: 16 }}>
                <div onClick={e => e.stopPropagation()}
                  style={{ width: '100%', maxWidth: 420, background: 'var(--bg2)', border: '1px solid var(--border2)', borderRadius: 14, padding: 14 }}>
                  <ShotSpotCourt mode="pick"
                    onPick={(spot) => { const a = pendingShot; setPendingShot(null); logEvent(a, undefined, spot) }}
                    onSkip={() => { const a = pendingShot; setPendingShot(null); logEvent(a) }}
                  />
                </div>
              </div>
            )}
            {/* Voice capture rides alongside the taps: a voice play goes through the SAME
                logEvent path, so possession, points and reload-proof undo are identical. Only
                the primary logs by voice; a two-person voice play reaches the confirmer like any
                tapped play (same POST /plays + poll), so no separate voice path is built here. */}
            {!role && (
              <VoiceCapture
                possession={possState.possession ?? 'us'}
                roster={(config.our_roster || []).map(r => r.jersey)}
                sessionId={sessionId}
                online={online}
                disabled={locked !== null}
                offSets={customOffSets}
                curOffSet={curOffSet}
                curDefSet={curDefSet}
                onConfirm={(action, voice) => logEvent(action, voice)}
                onSetTag={applySetTag}
                onAddSet={addCustomSet}
              />
            )}
          </>
        ) : confirmMode ? (
          <div style={{ ...card, textAlign: 'center', color: 'var(--text3)', fontSize: 13 }} data-testid="confirm-note">
            You're confirming the first phone's plays. Each play appears in the log below — tap Confirm or Flag.
          </div>
        ) : (<>
        {/* quick log toggle (football/flag) */}
        <button onClick={toggleQuick} style={{
          width: '100%', minHeight: 48, borderRadius: 8, marginBottom: 12, cursor: 'pointer', fontWeight: 700, fontSize: 13,
          border: '1px solid ' + (quick ? 'var(--gold)' : 'var(--border2)'),
          background: quick ? 'rgba(201,168,76,0.14)' : 'var(--bg2)', color: quick ? 'var(--gold)' : 'var(--text2)',
          display: 'inline-flex', alignItems: 'center', justifyContent: 'center', gap: 8,
        }}><ClipboardList size={15} /> {quick ? 'Quick Log ON, minimal taps' : 'Switch to Quick Log'}</button>

        {/* ENTRY PANEL */}
        <div style={card}>
          {quick ? (
            <QuickPanel isBB={false} cur={cur} set={set} />
          ) : (
            <FootballPanel mode={mode} sport={sport} isFlag={isFlag} systems={systems} customRoutes={config.custom_routes} cur={cur} set={set} roster={roster} />
          )}

          <div style={{ display: 'flex', gap: 10, marginTop: 8 }}>
            <button onClick={log} style={{
              flex: 1, minHeight: 52, borderRadius: 10, border: 'none', cursor: 'pointer',
              background: 'var(--gold)', color: '#1c1c1c', fontSize: 16, fontWeight: 800,
            }}>Log Play</button>
            <button onClick={undo} disabled={!plays.length} style={{
              minHeight: 52, padding: '0 18px', borderRadius: 10, cursor: 'pointer', fontSize: 14, fontWeight: 700,
              background: 'transparent', border: '1px solid var(--border2)', color: 'var(--text3)',
              display: 'inline-flex', alignItems: 'center', gap: 6, opacity: plays.length ? 1 : 0.5,
            }}><Undo2 size={16} /> Undo</button>
          </div>
        </div>
        </>)}

        {/* REPORTS: the Halftime Sheet is the first-class action; other scopes below. */}
        <div style={{ ...card, marginBottom: 16 }}>
          <button data-testid="halftime-sheet" onClick={() => report('halftime')} disabled={busy || !plays.length} style={{
            width: '100%', minHeight: 56, borderRadius: 10, border: 'none', cursor: 'pointer',
            background: 'var(--gold)', color: '#1c1c1c', fontSize: 16, fontWeight: 800,
            display: 'inline-flex', alignItems: 'center', justifyContent: 'center', gap: 8,
            opacity: (busy || !plays.length) ? 0.5 : 1,
          }}>
            {busy ? <Loader2 size={18} className="animate-spin" /> : <FileBarChart size={18} />} Halftime Sheet
          </button>
          <p style={{ fontSize: 11.5, color: 'var(--text3)', margin: '8px 0 14px', textAlign: 'center' }}>
            {isBB ? 'First half only.' : 'First half only (Q1 and Q2).'} Tap it at the break.
          </p>
          {isBB && (
            <Link href={`/live/${sessionId}/halftime`} data-testid="halftime-loop-link" style={{
              width: '100%', minHeight: 50, borderRadius: 10, marginBottom: 14, cursor: 'pointer',
              border: '1px solid var(--gold)', background: 'transparent', color: 'var(--gold)',
              fontSize: 15, fontWeight: 800, textDecoration: 'none',
              display: 'inline-flex', alignItems: 'center', justifyContent: 'center', gap: 8,
            }}>
              <ClipboardList size={17} /> Halftime Loop (plan vs first half)
            </Link>
          )}
          <div style={{ display: 'flex', alignItems: 'baseline', gap: 8, marginBottom: 10 }}>
            <span style={lbl}>Other report</span>
            <span style={{ fontSize: 11, color: 'var(--text3)' }}>as of {isBB ? (possState.period >= 3 ? 'OT' : `Half ${possState.period}`) : (period === 'OT' ? 'OT' : `Q${period}`)}</span>
          </div>
          <div style={{ marginBottom: 12 }}>
            <TapGroup
              options={isBB
                ? [{ value: 'full', label: 'Whole game' }, { value: 'this_half', label: 'This half' }]
                : [{ value: 'full', label: 'Whole game' }, { value: 'this_half', label: 'This half' }, { value: 'this_quarter', label: 'This quarter' }]}
              value={reportScope}
              onChange={setReportScope}
              cols={isBB ? 2 : 3}
            />
          </div>
          <button onClick={() => report(reportScope)} disabled={busy || !plays.length} style={{
            width: '100%', minHeight: 50, borderRadius: 10, border: 'none', cursor: 'pointer',
            background: 'var(--green3)', color: '#fff', fontSize: 15, fontWeight: 800,
            display: 'inline-flex', alignItems: 'center', justifyContent: 'center', gap: 8,
            opacity: (busy || !plays.length) ? 0.5 : 1,
          }}>
            {busy ? <Loader2 size={16} className="animate-spin" /> : <FileBarChart size={16} />} Generate Report
          </button>
          <p style={{ fontSize: 11.5, color: 'var(--text3)', margin: '10px 0 0', textAlign: 'center' }}>
            {reportScope === 'this_quarter' ? 'Isolates what is happening now: the adjustment view.'
              : reportScope === 'this_half' ? 'This half only.'
              : 'Everything logged so far.'}
          </p>
        </div>
        </>)}

        {/* REVIEW */}
        {plays.length > 0 && (
          <div style={card}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 10 }}>
              <b style={{ fontSize: 14 }}>Play Log</b>
              <select aria-label="Filter plays" style={{ ...input, width: 'auto', minHeight: TAP_MIN, padding: '4px 8px', marginLeft: 'auto', fontSize: 13 }} value={filterSide} onChange={e => setFilterSide(e.target.value)}>
                <option value="all">All</option>
                <option value="offense">Our Offense</option>
                <option value="defense">Our Defense</option>
                {!isBB && <option value="special_teams">Special Teams</option>}
              </select>
            </div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
              {filtered.map((p, i) => {
                const rowColor = /touchdown|score|made|2 pts|3 pts/i.test(String(p.result || p.shot_result || p.possession_result || ''))
                  ? 'var(--greenl)'
                  : /turnover|interception|fumble|steal|blocked/i.test(String(p.result || p.pass_result || p.shot_result || ''))
                    ? 'var(--redl)'
                    : /penalty/i.test(String(p.result || '')) ? 'rgba(201,168,76,0.12)' : 'transparent'
                const num = plays.length - i
                const side = p.side || (p.possession === 'them' ? 'defense' : 'offense')
                const rowKey = p.client_uid || p.event_id || `t${num}`
                return (
                  <div key={rowKey}>
                    <div onClick={() => setEditing(editing === rowKey ? null : rowKey)}
                      style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '8px 10px', minHeight: TAP_MIN, borderRadius: 8, cursor: 'pointer', background: rowColor, border: '1px solid var(--border2)' }}>
                      <span style={{ color: 'var(--text3)', fontSize: 12, width: 22 }}>{num}</span>
                      <span style={{ fontSize: 12, fontWeight: 700, color: 'var(--text3)', width: 30 }}>{side === 'special_teams' ? 'ST' : side === 'defense' ? 'DEF' : 'OFF'}</span>
                      <span style={{ fontSize: 13, flex: 1, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{playSummary(p, isBB)}</span>
                      {/* shot-spot label on the play, like any other detail — shows for the confirmer too */}
                      {p.shot_spot && labelFor(p.shot_spot) && (
                        <span data-testid="play-spot" style={{ fontSize: 11, fontWeight: 700, color: 'var(--gold)', background: 'rgba(201,168,76,0.12)', borderRadius: 6, padding: '1px 6px', whiteSpace: 'nowrap' }}>{labelFor(p.shot_spot)}</span>
                      )}
                      {/* two-person confirm status (distinct from the gold coaching-point flag) */}
                      {p.confirm_status === 'confirmed' && <Check size={13} style={{ color: 'var(--green3)' }} aria-label="confirmed" />}
                      {p.confirm_status === 'flagged' && <Flag size={13} style={{ color: 'var(--red)' }} aria-label="flagged by confirmer" />}
                      {p.is_coaching_point && <Flag size={13} style={{ color: 'var(--gold)' }} />}
                      {/* sync dot: gold = queued (not yet on server), else saved */}
                      {p.synced === false && <span title="queued" style={{ fontSize: 13, color: 'var(--gold)' }}>•</span>}
                      <ChevronDown size={14} style={{ color: 'var(--text3)' }} />
                    </div>
                    {/* the confirmer's flag reason, visible to both devices */}
                    {twoPerson && p.confirm_status === 'flagged' && p.confirm_note && (
                      <div style={{ fontSize: 12, color: 'var(--red)', padding: '4px 10px 0' }}>⚑ {p.confirm_note}</div>
                    )}
                    {/* confirmer's per-play actions */}
                    {confirmMode && (
                      <div style={{ display: 'flex', gap: 8, padding: '6px 2px 2px' }}>
                        <button data-testid="confirm-yes" onClick={() => confirmPlay(p, p.confirm_status === 'confirmed' ? 'unconfirmed' : 'confirmed')} style={{
                          flex: 1, minHeight: 44, borderRadius: 8, cursor: 'pointer', fontWeight: 700, fontSize: 13,
                          border: '1px solid ' + (p.confirm_status === 'confirmed' ? 'var(--green3)' : 'var(--border2)'),
                          background: p.confirm_status === 'confirmed' ? 'var(--greenl)' : 'var(--bg3)',
                          color: p.confirm_status === 'confirmed' ? 'var(--green3)' : 'var(--text2)',
                          display: 'inline-flex', alignItems: 'center', justifyContent: 'center', gap: 6,
                        }}><Check size={14} /> {p.confirm_status === 'confirmed' ? 'Confirmed' : 'Confirm'}</button>
                        <button data-testid="confirm-flag" onClick={() => confirmPlay(p, p.confirm_status === 'flagged' ? 'unconfirmed' : 'flagged')} style={{
                          flex: 1, minHeight: 44, borderRadius: 8, cursor: 'pointer', fontWeight: 700, fontSize: 13,
                          border: '1px solid ' + (p.confirm_status === 'flagged' ? 'var(--red)' : 'var(--border2)'),
                          background: p.confirm_status === 'flagged' ? 'var(--redl)' : 'var(--bg3)',
                          color: p.confirm_status === 'flagged' ? 'var(--red)' : 'var(--text2)',
                          display: 'inline-flex', alignItems: 'center', justifyContent: 'center', gap: 6,
                        }}><Flag size={14} /> {p.confirm_status === 'flagged' ? 'Flagged' : 'Flag'}</button>
                      </div>
                    )}
                    {editing === rowKey && (
                      <EditRow p={p} isBB={isBB} onFlag={() => flagPlay(p)} onDelete={() => deletePlay(p)} onSave={(patch: any) => saveEdit(p, patch)} onClose={() => setEditing(null)} />
                    )}
                  </div>
                )
              })}
            </div>
          </div>
        )}

        <div style={{ textAlign: 'center', marginTop: 10 }}>
          <Link href="/live" style={{ fontSize: 13, color: 'var(--text3)', display: 'inline-flex', alignItems: 'center', minHeight: TAP_MIN, padding: '0 12px' }}>← games</Link>
        </div>
      </div>
    </div>
  )
}

// ── situational row (down/distance/field position) ───────────────────────────
function Situational({ cur, set }: { cur: Cur; set: (k: string, v: any) => void }) {
  return (
    // Down gets its own full-width row so each of 1-4 is a real thumb target at 390px.
    <div style={{ marginBottom: 12 }}>
      <Field label="Down"><TapGroup options={['1', '2', '3', '4']} value={String(cur.down || '')} onChange={v => set('down', v)} cols={4} /></Field>
      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 10 }}>
        <Field label="Distance"><input style={input} inputMode="numeric" value={cur.distance || ''} onChange={e => set('distance', e.target.value)} /></Field>
        <Field label="Ball On"><input style={input} value={cur.field_position || ''} onChange={e => set('field_position', e.target.value)} placeholder="OWN 35" /></Field>
      </div>
    </div>
  )
}

// ── FOOTBALL / FLAG panel ────────────────────────────────────────────────────
function FootballPanel({ mode, sport, isFlag, systems, customRoutes, cur, set, roster }: any) {
  if (mode === 'st') {
    return (
      <>
        <Field label="Unit"><TapGroup options={ST_UNITS} value={cur.st_unit} onChange={v => set('st_unit', v)} cols={2} /></Field>
        <div style={{ display: 'flex', gap: 14 }}>
          <Jersey label="Kicker/Punter #" value={cur.kicker_jersey} onChange={v => set('kicker_jersey', v)} />
          <Jersey label="Returner #" value={cur.returner_jersey} onChange={v => set('returner_jersey', v)} />
        </div>
        <Field label="Result"><TapGroup options={ST_RESULTS} value={cur.st_result} onChange={v => { set('st_result', v); set('result', v) }} cols={3} /></Field>
        <Field label="Yards"><input style={input} inputMode="numeric" value={cur.st_yards || ''} onChange={e => set('st_yards', e.target.value)} /></Field>
      </>
    )
  }
  const isDef = mode === 'them'
  const playType = isDef ? cur.opp_play_type : cur.play_type
  const isRun = /run|sneak|scramble/i.test(String(playType || ''))
  const isPass = /pass|rpo/i.test(String(playType || ''))
  return (
    <>
      <Situational cur={cur} set={set} />
      {!isDef ? (
        <>
          <Field label="Formation"><TapGroup options={FB_FORMATIONS} value={cur.formation} onChange={v => set('formation', v)} cols={3} /></Field>
          <Field label="Play type"><TapGroup options={FB_PLAY_TYPES} value={cur.play_type} onChange={v => set('play_type', v)} cols={3} /></Field>
          {isRun && (
            <>
              <Field label={isFlag ? 'Rush lane' : 'Gap / Hole'}>
                {isFlag
                  ? <RushLaneSelector value={cur.rush_lane} onChange={v => set('rush_lane', v)} />
                  : <GapSelector value={cur.run_gap} onChange={v => set('run_gap', v)} systems={systems} />}
              </Field>
              <div style={{ display: 'flex', gap: 14, marginBottom: 12 }}>
                <Jersey label="Ball carrier #" value={cur.ball_carrier_jersey} onChange={v => set('ball_carrier_jersey', v)} />
              </div>
              <Field label={isFlag ? 'Rush type' : 'Run category'}>
                <TapGroup options={isFlag ? FLAG_RUSH_TYPES : FB_RUN_CATEGORIES} value={cur.run_category} onChange={v => set('run_category', v)} cols={3} />
              </Field>
            </>
          )}
          {isPass && (
            <>
              <div style={{ display: 'flex', gap: 14, marginBottom: 12 }}>
                <Jersey label="Passer #" value={cur.passer_jersey} onChange={v => set('passer_jersey', v)} />
                <Jersey label="Target #" value={cur.target_jersey} onChange={v => set('target_jersey', v)} />
              </div>
              <Field label="Route"><RouteTree value={cur.route} onChange={v => set('route', v)} customRoutes={customRoutes} /></Field>
              <Field label="Target area (feeds the field heat map)"><TargetAreaGrid value={cur.target_area} onChange={v => set('target_area', v)} /></Field>
              <Field label="Pass result"><TapGroup options={FB_PASS_RESULTS} value={cur.pass_result} onChange={v => set('pass_result', v)} cols={3} /></Field>
            </>
          )}
          <Field label="Yards"><input style={{ ...input, maxWidth: 140 }} inputMode="numeric" value={cur.yards_gained ?? ''} onChange={e => set('yards_gained', e.target.value)} /></Field>
          <Field label="Outcome"><TapGroup options={FB_OUTCOMES} value={cur.result} onChange={v => set('result', v)} cols={3} /></Field>
        </>
      ) : (
        <>
          <Field label="Our front"><TapGroup options={DEF_FRONTS} value={cur.defensive_front} onChange={v => set('defensive_front', v)} cols={4} /></Field>
          <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 10 }}>
            <Field label={isFlag ? 'Pass rush' : 'Blitz'}><TapGroup options={['Yes', 'No']} value={cur.blitz} onChange={v => set('blitz', v)} cols={2} /></Field>
            <Field label="Coverage"><TapGroup options={DEF_COVERAGES} value={cur.coverage} onChange={v => set('coverage', v)} cols={2} /></Field>
          </div>
          <Field label="Opp formation"><TapGroup options={OPP_FORMATIONS} value={cur.opp_formation} onChange={v => set('opp_formation', v)} cols={3} /></Field>
          <Field label="Opp play type"><TapGroup options={OPP_PLAY_TYPES} value={cur.opp_play_type} onChange={v => set('opp_play_type', v)} cols={4} /></Field>
          {isRun && (
            <>
              <Field label={isFlag ? 'Opp rush lane' : 'Opp gap / hole'}>
                {isFlag ? <RushLaneSelector value={cur.opp_run_gap} onChange={v => set('opp_run_gap', v)} />
                  : <GapSelector value={cur.opp_run_gap} onChange={v => set('opp_run_gap', v)} systems={systems} />}
              </Field>
              <div style={{ marginTop: 12 }}>
                <Jersey label="Opp ball carrier #" value={cur.opp_ball_carrier} onChange={v => set('opp_ball_carrier', v)} />
              </div>
              <Field label={isFlag ? 'Opp rush type' : 'Opp run concept'}>
                <TapGroup options={isFlag ? FLAG_RUSH_TYPES : FB_RUN_CATEGORIES} value={cur.opp_run_concept} onChange={v => set('opp_run_concept', v)} cols={3} />
              </Field>
            </>
          )}
          {isPass && (
            <>
              <div style={{ display: 'flex', gap: 14, marginBottom: 12 }}>
                <Jersey label="Opp QB #" value={cur.opp_passer_jersey} onChange={v => set('opp_passer_jersey', v)} />
                <Jersey label="Opp target #" value={cur.opp_target} onChange={v => set('opp_target', v)} />
              </div>
              <Field label="Opp route"><RouteTree value={cur.opp_route} onChange={v => set('opp_route', v)} customRoutes={customRoutes} /></Field>
            </>
          )}
          <div style={{ display: 'flex', gap: 14, marginBottom: 12 }}>
            <Jersey label="Stop by #" value={cur.stop_maker_jersey} onChange={v => set('stop_maker_jersey', v)} />
          </div>
          <Field label="Result"><TapGroup options={DEF_RESULTS} value={cur.result} onChange={v => set('result', v)} cols={3} /></Field>
          <Field label="Yards allowed"><input style={{ ...input, maxWidth: 140 }} inputMode="numeric" value={cur.yards_gained ?? ''} onChange={e => set('yards_gained', e.target.value)} /></Field>
          <Field label="Outcome"><TapGroup options={DEF_OUTCOMES} value={cur.opp_outcome} onChange={v => set('opp_outcome', v)} cols={2} /></Field>
        </>
      )}
    </>
  )
}

// ── QUICK LOG panel ──────────────────────────────────────────────────────────
function QuickPanel({ isBB, cur, set }: any) {
  return (
    <>
      <Field label="Play type"><TapGroup options={isBB ? ['Shot', 'Turnover', 'Foul'] : ['Run', 'Pass', 'Special Teams']} value={cur.play_type} onChange={v => set('play_type', v)} cols={3} /></Field>
      <Field label="Result"><TapGroup options={['Positive', 'Negative', 'Turnover', 'Score']} value={cur.result} onChange={v => set('result', v)} cols={4} /></Field>
      <Field label={isBB ? 'Points' : 'Yards'}><input style={input} inputMode="numeric" value={cur.yards_gained ?? ''} onChange={e => set('yards_gained', e.target.value)} /></Field>
      <div style={{ fontSize: 12, color: 'var(--text3)' }}>Quick entries are flagged incomplete, tap them in the Play Log to finish during dead-ball time.</div>
    </>
  )
}

// ── inline edit row ──────────────────────────────────────────────────────────
function EditRow({ p, isBB, onFlag, onDelete, onSave, onClose }: any) {
  const [yards, setYards] = useState(String(p.yards_gained ?? ''))
  const [result, setResult] = useState(String(p.result ?? ''))
  const [note, setNote] = useState(String(p.note ?? ''))
  const [player, setPlayer] = useState(String(p.player ?? ''))
  return (
    <div style={{ ...card, marginTop: 6, marginBottom: 6, background: 'var(--bg3)' }}>
      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 10 }}>
        <Field label={isBB ? 'Points' : 'Yards'}><input style={input} inputMode="numeric" value={yards} onChange={e => setYards(e.target.value)} /></Field>
        <Field label="Player #"><input style={input} inputMode="numeric" value={player} onChange={e => setPlayer(e.target.value)} /></Field>
      </div>
      <Field label="Result"><input style={input} value={result} onChange={e => setResult(e.target.value)} /></Field>
      <Field label="Note (coaching point)"><input style={input} maxLength={60} value={note} onChange={e => setNote(e.target.value)} placeholder="Max 60 chars" /></Field>
      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
        <button onClick={() => onSave({ yards_gained: yards === '' ? null : Number(yards), result, note, primary_player_jersey: player || null })}
          style={{ flex: 1, minHeight: 44, borderRadius: 8, border: 'none', background: 'var(--gold)', color: '#1c1c1c', fontWeight: 800, cursor: 'pointer' }}>Save</button>
        <button onClick={onFlag} style={{ minHeight: 44, padding: '0 14px', borderRadius: 8, cursor: 'pointer', fontWeight: 700, border: '1px solid var(--gold)', background: p.is_coaching_point ? 'rgba(201,168,76,0.2)' : 'transparent', color: 'var(--gold)', display: 'inline-flex', alignItems: 'center', gap: 6 }}><Flag size={14} /> {p.is_coaching_point ? 'Unflag' : 'Coaching Point'}</button>
        <button onClick={onDelete} style={{ minHeight: 44, padding: '0 14px', borderRadius: 8, cursor: 'pointer', fontWeight: 700, border: '1px solid var(--border2)', background: 'transparent', color: 'var(--red)', display: 'inline-flex', alignItems: 'center', gap: 6 }}><Trash2 size={14} /> Delete</button>
        <button onClick={onClose} style={{ minHeight: 44, width: 44, borderRadius: 8, cursor: 'pointer', border: '1px solid var(--border2)', background: 'transparent', color: 'var(--text3)' }}><X size={14} /></button>
      </div>
    </div>
  )
}
