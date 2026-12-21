'use client'
/**
 * Phase 2 — Voice capture for the basketball possession screen.
 *
 * One big mic button under the tap buttons. A spoken play is:
 *   1. transcribed ON-DEVICE with the Web Speech API where the browser has it (zero cost,
 *      zero network); otherwise the clip is recorded and QUEUED (and tap logging is never
 *      blocked — the possession buttons above always work).
 *   2. parsed locally by the constrained grammar (voiceGrammar.parseVoice), which also
 *      reads the coach's OFFENSIVE / DEFENSIVE SET calls. If the play is below the
 *      auto-confirm bar AND we're online, ONE metered LLM parse (Tier 3) at
 *      POST /live/session/{id}/voice-parse fills the long tail; its cost rides back.
 *   3. shown on a confirmation chip with the roster number LARGE and correctable. A
 *      confident parse auto-confirms after 2.5s (a ring counts it down); anything below
 *      the bar waits for a tap. A SET-ONLY utterance ("ran Horns", "they're in a 2-3")
 *      logs no play — it tags the current possession (onSetTag) and is sticky thereafter.
 *
 * Designed for an earbud mic: short push-to-talk utterances, the chip as the safety net.
 * A confirmed play is logged through the EXACT same logEvent path a tap uses — voice never
 * gets its own possession state, so an UNDO of a voice play is the same reload-proof undo.
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import { Mic, Square, Check, X, Pencil, Plus, Headphones, HelpCircle } from 'lucide-react'
import api from '@/lib/api'
import { parseVoice, CONFIDENT, type VoiceExtra } from './voiceGrammar'
import {
  startSession, onResult, requestStop, shouldResumeOnEnd, fullTranscript, captureSeconds,
  type VoiceSession,
} from './voiceSession'
import ShotSpotCourt from './ShotSpotCourt'
import { actionLabel, type Action } from './possessionRows'
import VoiceHowTo from './VoiceHowTo'
import type { Team } from './possession'

export type VoiceLog = {
  extra: VoiceExtra
  transcript: string
  stt_seconds?: number
  parse_usd?: number
  parse_tokens?: number
}

type Pending = {
  action: Action | null        // null => a set-only tag (no play logged on confirm)
  extra: VoiceExtra
  transcript: string
  confidence: number
  note?: string
  stt_seconds: number
  parse_usd: number
  parse_tokens: number
}

const AUTO_CONFIRM_MS = 2500
const TIP_KEY = 'coachlenz_voice_earbud_tip'

function jerseyOf(a: Action, e: VoiceExtra): string {
  if (a.kind === 'foul') return a.player || e.jersey || ''
  return e.jersey || ''
}
function withJersey(a: Action, e: VoiceExtra, val: string): { action: Action; extra: VoiceExtra } {
  const j = val.replace(/\D/g, '').slice(0, 2)
  if (a.kind === 'foul') return { action: { ...a, player: j || undefined }, extra: e }
  return { action: a, extra: { ...e, jersey: j || undefined } }
}

// Human summary of the modifiers + set calls that will ride on the play, so the coach sees
// exactly what logs (brief: "confirmation chip showing exactly what logs").
function modifierText(a: Action | null, e: VoiceExtra): string {
  const bits: string[] = []
  if (a && a.kind === 'foul' && (a as any).foulType && (a as any).foulType !== 'common') bits.push(String((a as any).foulType).replace('_', ' '))
  if (a && a.kind === 'foul' && (a as any).madeBasket) bits.push('and-1')
  if (e.shot_contested) bits.push(e.shot_contested.replace('_', ' '))
  if (e.spot) bits.push(e.spot.replace(/_/g, ' '))
  if (e.fast_break) bits.push('fast break')
  if (e.inbound_side) bits.push(`${e.inbound_side} inbound`)
  if (e.turnover_type && e.turnover_type !== 'other') bits.push(e.turnover_type.replace(/_/g, ' '))
  if (e.assist_jersey) bits.push(`assist #${e.assist_jersey}`)
  if (e.steal_jersey) bits.push(`steal #${e.steal_jersey}`)
  if (e.block_jersey) bits.push(`block #${e.block_jersey}`)
  if (e.off_set) bits.push(`set ${e.off_set}`)
  if (e.def_set) bits.push(`def ${e.def_set}`)
  return bits.join(' · ')
}

const chip: React.CSSProperties = { minHeight: 48, borderRadius: 10, border: '1px solid var(--border2)', background: 'var(--bg3)', color: 'var(--text2)', fontWeight: 700, fontSize: 14, cursor: 'pointer' }

export default function VoiceCapture({
  possession, roster, sessionId, online, disabled, offSets, curOffSet, curDefSet,
  onConfirm, onSetTag, onAddSet,
}: {
  possession: Team
  roster: string[]
  sessionId: string
  online: boolean
  disabled?: boolean
  offSets: string[]
  curOffSet: string
  curDefSet: string
  onConfirm: (action: Action, voice: VoiceLog) => void
  onSetTag: (offSet?: string, defSet?: string) => void
  onAddSet: (name: string) => void
}) {
  const [listening, setListening] = useState(false)
  const [interim, setInterim] = useState('')   // live words while listening (Item 1)
  const [busy, setBusy] = useState(false)
  const [pending, setPending] = useState<Pending | null>(null)
  const [note, setNote] = useState('')
  const [editing, setEditing] = useState(false)
  const [queued, setQueued] = useState(0)
  const [cap, setCap] = useState<'speech' | 'record' | 'none'>('none')
  const [showTip, setShowTip] = useState(false)
  const [showHowTo, setShowHowTo] = useState(false)   // "How to call plays" panel (Item 3)
  const [addingSet, setAddingSet] = useState(false)

  const recognitionRef = useRef<any>(null)
  const recorderRef = useRef<MediaRecorder | null>(null)
  const chunksRef = useRef<Blob[]>([])
  const clipsRef = useRef<Blob[]>([])
  const sessionRef = useRef<VoiceSession | null>(null)   // tap-to-stop capture state (Item 1)
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null)

  useEffect(() => {
    const SR = typeof window !== 'undefined' && ((window as any).SpeechRecognition || (window as any).webkitSpeechRecognition)
    if (SR) setCap('speech')
    else if (typeof window !== 'undefined' && typeof (window as any).MediaRecorder !== 'undefined' && typeof navigator?.mediaDevices?.getUserMedia === 'function') setCap('record')
    else setCap('none')
    // One-time gym-audio tip the first time voice is available to this coach.
    try { if (!localStorage.getItem(TIP_KEY)) setShowTip(true) } catch { /* ignore */ }
  }, [])

  const dismissTip = () => { setShowTip(false); try { localStorage.setItem(TIP_KEY, '1') } catch { /* ignore */ } }

  const clearTimer = () => { if (timerRef.current) { clearTimeout(timerRef.current); timerRef.current = null } }
  useEffect(() => () => clearTimer(), [])

  const confirm = useCallback((p: Pending) => {
    clearTimer()
    setPending(null); setEditing(false); setNote('')
    if (p.action) {
      onConfirm(p.action, {
        extra: p.extra, transcript: p.transcript,
        stt_seconds: p.stt_seconds || undefined,
        parse_usd: p.parse_usd || undefined,
        parse_tokens: p.parse_tokens || undefined,
      })
    } else {
      onSetTag(p.extra.off_set, p.extra.def_set)  // set-only: no play logged
    }
  }, [onConfirm, onSetTag])

  const present = useCallback((p: Pending) => {
    setPending(p); setEditing(false)
    clearTimer()
    // A confident play OR a clean set-only tag auto-confirms; a low-confidence play waits.
    if (p.confidence >= CONFIDENT || (!p.action && (p.extra.off_set || p.extra.def_set))) {
      timerRef.current = setTimeout(() => confirm(p), AUTO_CONFIRM_MS)
    }
  }, [confirm])

  const handleTranscript = useCallback(async (transcript: string, sttSeconds: number) => {
    const local = parseVoice(transcript, { offSets })
    const localIsSet = !local.action && !!(local.extra?.off_set || local.extra?.def_set)
    if ((local.action && local.confidence >= CONFIDENT) || localIsSet) {
      present({ action: local.action, extra: local.extra || {}, transcript, confidence: local.confidence, note: local.note, stt_seconds: sttSeconds, parse_usd: 0, parse_tokens: 0 })
      return
    }
    if (online) {
      setBusy(true)
      try {
        const r = await api.post(`/live/session/${sessionId}/voice-parse`, { transcript, roster, off_sets: offSets, stt_seconds: sttSeconds })
        const d = r.data || {}
        const dIsSet = !d.action && !!(d.extra && (d.extra.off_set || d.extra.def_set))
        if (d.action || dIsSet) {
          present({
            action: d.action || null, extra: d.extra || {}, transcript, confidence: d.confidence || (dIsSet ? 0.85 : 0.5), note: d.note,
            stt_seconds: sttSeconds,
            parse_usd: Number(d.cost?.this_parse_usd) || 0,
            parse_tokens: Number(d.cost?.parse_tokens) || 0,
          })
          setBusy(false)
          return
        }
      } catch { /* fall through */ }
      setBusy(false)
    }
    if (local.action || localIsSet) {
      present({ action: local.action, extra: local.extra || {}, transcript, confidence: local.confidence, note: local.note, stt_seconds: sttSeconds, parse_usd: 0, parse_tokens: 0 })
    } else {
      setNote(local.note || 'Didn’t catch that — say it again or tap the play.')
    }
  }, [online, roster, sessionId, offSets, present])

  // Finalize a tap-to-stop capture: assemble the complete transcript and hand it to the parser
  // (Item 2). Called only when the tracker has tapped stop (or permission was denied).
  const finalizeSpeech = useCallback(() => {
    const s = sessionRef.current
    sessionRef.current = null
    setListening(false); setInterim('')
    if (s) {
      const full = fullTranscript(s)
      if (full.trim()) handleTranscript(full, captureSeconds(s, Date.now()))
    }
  }, [handleTranscript])

  // Tap to stop: the next recognizer 'end' finalizes instead of resuming.
  const stopSpeech = useCallback(() => {
    if (sessionRef.current) sessionRef.current = requestStop(sessionRef.current)
    try { recognitionRef.current?.stop() } catch { /* noop */ }
  }, [])

  // Tap to start: one continuous listen until the tracker taps stop. No 2s cutoff, no silence
  // timeout, no session limit — if the speech service ends the session on its own, we resume
  // invisibly (Item 1). Interim words show live; finals accumulate in the pure session state.
  const startSpeech = useCallback(() => {
    const SR = (window as any).SpeechRecognition || (window as any).webkitSpeechRecognition
    sessionRef.current = startSession(Date.now())
    setNote(''); setPending(null); setInterim(''); setListening(true)
    const begin = () => {
      const rec = new SR()
      rec.lang = 'en-US'; rec.interimResults = true; rec.maxAlternatives = 1; rec.continuous = true
      recognitionRef.current = rec
      rec.onresult = (ev: any) => {
        let fin = '', intr = ''
        for (let i = ev.resultIndex ?? 0; i < ev.results.length; i++) {
          const seg = ev.results[i]?.[0]?.transcript || ''
          if (ev.results[i]?.isFinal) fin += (fin ? ' ' : '') + seg
          else intr += (intr ? ' ' : '') + seg
        }
        if (sessionRef.current) {
          sessionRef.current = onResult(sessionRef.current, fin, intr)
          setInterim(fullTranscript(sessionRef.current))
        }
      }
      rec.onerror = (ev: any) => {
        if (ev?.error === 'not-allowed') {
          if (sessionRef.current) sessionRef.current = requestStop(sessionRef.current)
          setNote('Microphone blocked — allow it in your browser, or tap the play.')
        }
        // Other errors (no-speech, network, aborted) fall through to onend, which resumes
        // unless the tracker has tapped stop — so a brief glitch never ends the capture.
      }
      rec.onend = () => {
        const s = sessionRef.current
        if (s && shouldResumeOnEnd(s)) { try { begin() } catch { finalizeSpeech() } return }
        finalizeSpeech()
      }
      try { rec.start() } catch { finalizeSpeech() }
    }
    begin()
  }, [handleTranscript, finalizeSpeech])

  const startRecord = useCallback(async () => {
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true })
      const mr = new MediaRecorder(stream)
      recorderRef.current = mr; chunksRef.current = []
      mr.ondataavailable = (e) => { if (e.data.size) chunksRef.current.push(e.data) }
      mr.onstop = () => {
        clipsRef.current.push(new Blob(chunksRef.current, { type: mr.mimeType || 'audio/webm' }))
        setQueued(clipsRef.current.length)
        stream.getTracks().forEach(t => t.stop())
      }
      mr.start(); setListening(true); setNote('')
    } catch { setNote('Microphone unavailable — tap the play.') }
  }, [])
  const stopRecord = useCallback(() => { try { recorderRef.current?.stop() } catch { /* noop */ }; setListening(false) }, [])

  const toggle = () => {
    if (disabled) return
    if (listening) { cap === 'speech' ? stopSpeech() : stopRecord(); return }
    cap === 'speech' ? startSpeech() : cap === 'record' ? startRecord() : setNote('This browser has no on-device voice — tap the play.')
  }

  const jersey = pending && pending.action ? jerseyOf(pending.action, pending.extra) : ''
  const confident = !!pending && (pending.confidence >= CONFIDENT || (!pending.action))
  const setOnly = !!pending && !pending.action

  return (
    <div style={{ marginTop: 12 }}>
      {/* One-time gym-audio recommendation (first time voice is available). */}
      {showTip && cap !== 'none' && !pending && (
        <div style={{ display: 'flex', gap: 10, alignItems: 'flex-start', background: 'var(--bg2)', border: '1px solid var(--border2)', borderRadius: 10, padding: '10px 12px', marginBottom: 10, fontSize: 12, color: 'var(--text2)' }}>
          <Headphones size={16} style={{ color: 'var(--gold)', flexShrink: 0, marginTop: 1 }} />
          <div style={{ flex: 1 }}>Gyms are loud. For voice tracking, wear <b>earbuds or a noise-canceling headset</b> with a mic and speak in short bursts — the confirmation chip is your safety net. Taps always work too.</div>
          <button onClick={dismissTip} aria-label="Dismiss" style={{ background: 'none', border: 'none', color: 'var(--text3)', cursor: 'pointer', padding: 2 }}><X size={15} /></button>
        </div>
      )}

      {/* Current set tags + add-a-set (coach-editable). */}
      {cap !== 'none' && !pending && (
        <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap', marginBottom: 8, fontSize: 12 }}>
          <span style={{ color: 'var(--text3)', fontWeight: 700 }}>Sets:</span>
          <span style={{ color: curOffSet ? 'var(--gold)' : 'var(--text3)' }}>OFF {curOffSet || '—'}</span>
          <span style={{ color: curDefSet ? 'var(--gold)' : 'var(--text3)' }}>DEF {curDefSet || '—'}</span>
          {addingSet ? (
            <input
              autoFocus aria-label="Add an offensive set name" placeholder="e.g. Chin"
              onKeyDown={(e) => { if (e.key === 'Enter') { onAddSet((e.target as HTMLInputElement).value); setAddingSet(false) } if (e.key === 'Escape') setAddingSet(false) }}
              onBlur={(e) => { onAddSet(e.target.value); setAddingSet(false) }}
              style={{ width: 120, background: 'var(--bg3)', border: '1px solid var(--gold)', borderRadius: 8, color: 'var(--text)', padding: '4px 8px', fontSize: 13 }}
            />
          ) : (
            <button onClick={() => setAddingSet(true)} style={{ display: 'inline-flex', alignItems: 'center', gap: 3, background: 'none', border: 'none', color: 'var(--text3)', cursor: 'pointer', fontSize: 12 }}>
              <Plus size={13} /> set
            </button>
          )}
        </div>
      )}

      {/* mic button */}
      {!pending && cap !== 'none' && (
        <button onClick={toggle} disabled={disabled} aria-label={listening ? 'Stop listening' : 'Log a play by voice'}
          style={{
            width: '100%', minHeight: 56, borderRadius: 12, cursor: disabled ? 'not-allowed' : 'pointer',
            border: '1px solid ' + (listening ? 'var(--red)' : 'var(--border2)'),
            background: listening ? 'rgba(220,70,70,0.14)' : 'var(--bg3)',
            color: listening ? 'var(--red)' : 'var(--text2)', fontWeight: 800, fontSize: 15,
            display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 10, opacity: disabled ? 0.5 : 1,
          }}>
          {listening ? <Square size={18} /> : <Mic size={18} />}
          {busy ? 'Parsing…' : listening ? (cap === 'record' ? 'Recording — tap to save' : 'Listening — tap to stop') : 'Say the play'}
          {listening && <span className="animate-pulse" style={{ width: 8, height: 8, borderRadius: '50%', background: 'currentColor' }} />}
        </button>
      )}

      {/* Live words while listening, so the tracker sees the app following the whole play (Item 1). */}
      {listening && cap === 'speech' && !pending && (
        <div data-testid="voice-interim" aria-live="polite" style={{
          marginTop: 8, fontSize: 13, color: interim ? 'var(--text)' : 'var(--text3)', textAlign: 'center',
          fontStyle: interim ? 'normal' : 'italic', minHeight: 20, lineHeight: 1.4,
        }}>{interim || 'Listening… say the whole play, then tap to stop.'}</div>
      )}

      {note && !pending && <div style={{ marginTop: 8, fontSize: 12, color: 'var(--text3)', textAlign: 'center' }}>{note}</div>}

      {/* "How to call plays" — one-tap, dismissible, does not leave or pause the game (Item 3). */}
      {!pending && cap !== 'none' && (
        <div style={{ marginTop: 8, textAlign: 'center' }}>
          <button onClick={() => setShowHowTo(v => !v)} data-testid="voice-howto-toggle" aria-expanded={showHowTo}
            style={{ display: 'inline-flex', alignItems: 'center', gap: 5, background: 'none', border: 'none', color: 'var(--text3)', cursor: 'pointer', fontSize: 12, fontWeight: 700, minHeight: 32 }}>
            <HelpCircle size={13} /> How to call plays
          </button>
        </div>
      )}
      {showHowTo && !pending && (
        <div data-testid="voice-howto-panel" style={{ position: 'relative', marginTop: 8, background: 'var(--bg2)', border: '1px solid var(--border2)', borderRadius: 10, padding: 14 }}>
          <button onClick={() => setShowHowTo(false)} aria-label="Close how to call plays"
            style={{ position: 'absolute', top: 8, right: 8, background: 'none', border: 'none', color: 'var(--text3)', cursor: 'pointer', padding: 4 }}><X size={15} /></button>
          <VoiceHowTo />
        </div>
      )}
      {cap === 'record' && queued > 0 && !pending && (
        <div style={{ marginTop: 8, fontSize: 12, color: 'var(--gold)', textAlign: 'center' }}>
          🎙 {queued} clip{queued > 1 ? 's' : ''} queued — this browser has no on-device transcription; tap to log in the meantime.
        </div>
      )}

      {/* confirmation chip */}
      {pending && (
        <div data-testid="voice-chip" style={{
          border: '1px solid ' + (confident ? 'var(--gold)' : 'var(--border2)'),
          background: 'var(--bg2)', borderRadius: 12, padding: 14, display: 'flex', flexDirection: 'column', gap: 10,
        }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
            {!setOnly && (jersey || editing) && (
              editing ? (
                <input autoFocus inputMode="numeric" aria-label="Correct the roster number" defaultValue={jersey}
                  onChange={(e) => { clearTimer(); setPending(p => (p && p.action) ? { ...p, ...withJersey(p.action, p.extra, e.target.value) } : p) }}
                  style={{ width: 84, fontSize: 34, fontWeight: 900, textAlign: 'center', borderRadius: 10, padding: 4, background: 'var(--bg3)', border: '1px solid var(--gold)', color: 'var(--text)' }}
                />
              ) : (
                <button onClick={() => { clearTimer(); setEditing(true) }} aria-label="Edit the roster number"
                  style={{ minWidth: 72, fontSize: 40, fontWeight: 900, lineHeight: 1, color: 'var(--gold)', background: 'none', border: 'none', cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 4 }}>
                  #{jersey}<Pencil size={14} style={{ color: 'var(--text3)' }} />
                </button>
              )
            )}
            <div style={{ flex: 1, minWidth: 0 }}>
              <div style={{ fontSize: 17, fontWeight: 800 }}>{setOnly ? 'Set call' : actionLabel(pending.action as Action, possession)}</div>
              {modifierText(pending.action, pending.extra) && (
                <div style={{ fontSize: 12, color: 'var(--text3)', marginTop: 2 }}>{modifierText(pending.action, pending.extra)}</div>
              )}
              <div style={{ fontSize: 11, color: 'var(--text3)', marginTop: 4, fontStyle: 'italic', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>“{pending.transcript}”</div>
            </div>
          </div>

          {/* Display-only: light up the spoken spot on the court so the manager connects the
              term to the place. Never changes parse, grammar, confirmation timing or auto-confirm. */}
          {pending.extra.spot && (
            <div data-testid="voice-spot-court" style={{ maxWidth: 300, margin: '0 auto' }}>
              <ShotSpotCourt mode="display" value={pending.extra.spot} />
            </div>
          )}

          {!confident && <div style={{ fontSize: 12, color: 'var(--text3)' }}>{pending.note || 'Check this, then log it.'}</div>}

          <div style={{ display: 'flex', gap: 8 }}>
            <button onClick={() => confirm(pending)} data-testid="voice-confirm"
              style={{ ...chip, flex: 2, border: '1px solid var(--gold)', background: 'rgba(201,168,76,0.18)', color: 'var(--gold)', fontWeight: 800, fontSize: 15, display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 6 }}>
              <Check size={18} />{setOnly ? 'Tag the set' : confident ? 'Logging… tap to confirm now' : 'Log it'}
            </button>
            {!setOnly && !editing && (
              <button onClick={() => { clearTimer(); setEditing(true) }} style={{ ...chip, flex: 1 }}>Edit #</button>
            )}
            <button onClick={() => { clearTimer(); setPending(null); setEditing(false) }} aria-label="Discard"
              style={{ ...chip, padding: '0 14px', display: 'flex', alignItems: 'center' }}><X size={18} /></button>
          </div>
          {confident && <div style={{ fontSize: 11, color: 'var(--text3)', textAlign: 'center' }}>Auto-confirms in 2.5s — tap Edit, Log, or ✕ to take over.</div>}
        </div>
      )}
    </div>
  )
}
