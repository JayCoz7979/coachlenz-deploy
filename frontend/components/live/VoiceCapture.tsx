'use client'
/**
 * Phase 2 — Voice capture for the basketball possession screen.
 *
 * One big mic button under the tap buttons. A spoken play is:
 *   1. transcribed ON-DEVICE with the Web Speech API where the browser has it (zero cost,
 *      zero network); otherwise the clip is recorded and QUEUED (and tap logging is never
 *      blocked — the possession buttons above always work).
 *   2. parsed locally by the constrained grammar (voiceGrammar.parseVoice). If that is
 *      below the auto-confirm bar AND we're online, ONE metered LLM parse (Tier 3) at
 *      POST /live/session/{id}/voice-parse fills the long tail; its cost rides back onto
 *      the play so per-game voice spend can be metered.
 *   3. shown on a confirmation chip with the roster number LARGE and correctable. A
 *      confident parse auto-confirms after 2.5s (a ring counts it down); anything below
 *      the bar waits for a tap. The coach can edit the number or cancel before it logs.
 *
 * A confirmed play is handed up via onConfirm(action, voiceLog) and logged through the
 * EXACT same logEvent path a tap uses — voice never gets its own possession state, so an
 * UNDO of a voice play is the same reload-proof undo as a tap (Phase 1).
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import { Mic, Square, Check, X, Pencil } from 'lucide-react'
import api from '@/lib/api'
import { parseVoice, CONFIDENT, type VoiceExtra } from './voiceGrammar'
import { actionLabel, type Action } from './possessionRows'
import type { Team } from './possession'

export type VoiceLog = {
  extra: VoiceExtra
  transcript: string
  stt_seconds?: number
  parse_usd?: number
  parse_tokens?: number
}

type Pending = {
  action: Action
  extra: VoiceExtra
  transcript: string
  confidence: number
  note?: string
  stt_seconds: number
  parse_usd: number
  parse_tokens: number
}

const AUTO_CONFIRM_MS = 2500

// The large, correctable roster number: a foul shows the committing player, every shot /
// play shows the spoken shooter/handler number.
function jerseyOf(a: Action, e: VoiceExtra): string {
  if (a.kind === 'foul') return a.player || e.jersey || ''
  return e.jersey || ''
}
function withJersey(a: Action, e: VoiceExtra, val: string): { action: Action; extra: VoiceExtra } {
  const j = val.replace(/\D/g, '').slice(0, 2)
  if (a.kind === 'foul') return { action: { ...a, player: j || undefined }, extra: e }
  return { action: a, extra: { ...e, jersey: j || undefined } }
}

// Small human summary of the modifiers that will ride on the play, so the coach sees
// exactly what logs (brief: "confirmation chip showing exactly what logs").
function modifierText(a: Action, e: VoiceExtra, poss: Team): string {
  const bits: string[] = []
  if (a.kind === 'foul' && (a as any).foulType && (a as any).foulType !== 'common') bits.push(String((a as any).foulType).replace('_', ' '))
  if (a.kind === 'foul' && (a as any).madeBasket) bits.push('and-1')
  if (e.shot_contested) bits.push(e.shot_contested.replace('_', ' '))
  if (e.spot) bits.push(e.spot.replace(/_/g, ' '))
  if (e.fast_break) bits.push('fast break')
  if (e.inbound_side) bits.push(`${e.inbound_side} inbound`)
  if (e.turnover_type && e.turnover_type !== 'other') bits.push(e.turnover_type.replace(/_/g, ' '))
  if (e.assist_jersey) bits.push(`assist #${e.assist_jersey}`)
  if (e.steal_jersey) bits.push(`steal #${e.steal_jersey}`)
  if (e.block_jersey) bits.push(`block #${e.block_jersey}`)
  return bits.join(' · ')
}

export default function VoiceCapture({
  possession, roster, sessionId, online, disabled, onConfirm,
}: {
  possession: Team
  roster: string[]
  sessionId: string
  online: boolean
  disabled?: boolean
  onConfirm: (action: Action, voice: VoiceLog) => void
}) {
  const [listening, setListening] = useState(false)
  const [busy, setBusy] = useState(false)          // Tier-3 parse in flight
  const [pending, setPending] = useState<Pending | null>(null)
  const [note, setNote] = useState('')
  const [editing, setEditing] = useState(false)
  const [queued, setQueued] = useState(0)          // recorded clips when no on-device STT
  const [mode, setMode] = useState<'speech' | 'record' | 'none'>('none')

  const recognitionRef = useRef<any>(null)
  const recorderRef = useRef<MediaRecorder | null>(null)
  const chunksRef = useRef<Blob[]>([])
  const clipsRef = useRef<Blob[]>([])             // queued clips, held in memory this session
  const startedAt = useRef<number>(0)
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null)

  // Capability probe (client only).
  useEffect(() => {
    const SR = typeof window !== 'undefined' && ((window as any).SpeechRecognition || (window as any).webkitSpeechRecognition)
    if (SR) setMode('speech')
    else if (typeof window !== 'undefined' && typeof (window as any).MediaRecorder !== 'undefined' && typeof navigator?.mediaDevices?.getUserMedia === 'function') setMode('record')
    else setMode('none')
  }, [])

  const clearTimer = () => { if (timerRef.current) { clearTimeout(timerRef.current); timerRef.current = null } }
  useEffect(() => () => clearTimer(), [])

  const confirm = useCallback((p: Pending) => {
    clearTimer()
    setPending(null); setEditing(false); setNote('')
    onConfirm(p.action, {
      extra: p.extra, transcript: p.transcript,
      stt_seconds: p.stt_seconds || undefined,
      parse_usd: p.parse_usd || undefined,
      parse_tokens: p.parse_tokens || undefined,
    })
  }, [onConfirm])

  // Arm the 2.5s auto-confirm ONLY for a confident parse; a low-confidence one waits for a tap.
  const present = useCallback((p: Pending) => {
    setPending(p); setEditing(false)
    clearTimer()
    if (p.confidence >= CONFIDENT) {
      timerRef.current = setTimeout(() => confirm(p), AUTO_CONFIRM_MS)
    }
  }, [confirm])

  // Grammar first (Tier 2), then the metered LLM (Tier 3) only if below the bar AND online.
  const handleTranscript = useCallback(async (transcript: string, sttSeconds: number) => {
    const local = parseVoice(transcript)
    if (local.action && local.confidence >= CONFIDENT) {
      present({ action: local.action, extra: local.extra || {}, transcript, confidence: local.confidence, note: local.note, stt_seconds: sttSeconds, parse_usd: 0, parse_tokens: 0 })
      return
    }
    if (online) {
      setBusy(true)
      try {
        const r = await api.post(`/live/session/${sessionId}/voice-parse`, { transcript, roster, stt_seconds: sttSeconds })
        const d = r.data || {}
        if (d.action) {
          present({
            action: d.action, extra: d.extra || {}, transcript, confidence: d.confidence || 0.5, note: d.note,
            stt_seconds: sttSeconds,
            parse_usd: Number(d.cost?.this_parse_usd) || 0,
            parse_tokens: Number(d.cost?.parse_tokens) || 0,
          })
          setBusy(false)
          return
        }
      } catch { /* fall through to the local result / manual tap */ }
      setBusy(false)
    }
    if (local.action) {
      present({ action: local.action, extra: local.extra || {}, transcript, confidence: local.confidence, note: local.note, stt_seconds: sttSeconds, parse_usd: 0, parse_tokens: 0 })
    } else {
      setNote(local.note || 'Didn’t catch that — say it again or tap the play.')
    }
  }, [online, roster, sessionId, present])

  const stopSpeech = useCallback(() => {
    try { recognitionRef.current?.stop() } catch { /* noop */ }
    setListening(false)
  }, [])

  const startSpeech = useCallback(() => {
    const SR = (window as any).SpeechRecognition || (window as any).webkitSpeechRecognition
    const rec = new SR()
    rec.lang = 'en-US'; rec.interimResults = false; rec.maxAlternatives = 1; rec.continuous = false
    recognitionRef.current = rec
    startedAt.current = Date.now()
    setNote(''); setPending(null)
    rec.onresult = (ev: any) => {
      const t = ev?.results?.[0]?.[0]?.transcript || ''
      const secs = (Date.now() - startedAt.current) / 1000
      if (t.trim()) handleTranscript(t, Math.round(secs * 10) / 10)
    }
    rec.onerror = (ev: any) => { setListening(false); if (ev?.error === 'not-allowed') setNote('Microphone blocked — allow it in your browser, or tap the play.') }
    rec.onend = () => setListening(false)
    try { rec.start(); setListening(true) } catch { setListening(false) }
  }, [handleTranscript])

  // Fallback path: record a clip and queue it. Logging is NEVER blocked — the coach taps
  // the possession buttons above; the clip is held so nothing said is lost.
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
    if (listening) { mode === 'speech' ? stopSpeech() : stopRecord(); return }
    mode === 'speech' ? startSpeech() : mode === 'record' ? startRecord() : setNote('This browser has no on-device voice — tap the play.')
  }

  if (mode === 'none' && !pending) {
    return null  // nothing to offer on this device; the tap screen above is the logger
  }

  const jersey = pending ? jerseyOf(pending.action, pending.extra) : ''
  const confident = !!pending && pending.confidence >= CONFIDENT

  return (
    <div style={{ marginTop: 12 }}>
      {/* mic button */}
      {!pending && (
        <button
          onClick={toggle}
          disabled={disabled}
          aria-label={listening ? 'Stop listening' : 'Log a play by voice'}
          style={{
            width: '100%', minHeight: 56, borderRadius: 12, cursor: disabled ? 'not-allowed' : 'pointer',
            border: '1px solid ' + (listening ? 'var(--red)' : 'var(--border2)'),
            background: listening ? 'rgba(220,70,70,0.14)' : 'var(--bg3)',
            color: listening ? 'var(--red)' : 'var(--text2)', fontWeight: 800, fontSize: 15,
            display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 10,
            opacity: disabled ? 0.5 : 1,
          }}
        >
          {listening ? <Square size={18} /> : <Mic size={18} />}
          {busy ? 'Parsing…' : listening ? (mode === 'record' ? 'Recording — tap to save' : 'Listening — tap to stop') : 'Say the play'}
          {listening && <span className="animate-pulse" style={{ width: 8, height: 8, borderRadius: '50%', background: 'currentColor' }} />}
        </button>
      )}

      {note && !pending && <div style={{ marginTop: 8, fontSize: 12, color: 'var(--text3)', textAlign: 'center' }}>{note}</div>}
      {mode === 'record' && queued > 0 && !pending && (
        <div style={{ marginTop: 8, fontSize: 12, color: 'var(--gold)', textAlign: 'center' }}>
          🎙 {queued} clip{queued > 1 ? 's' : ''} queued — this browser has no on-device transcription; tap to log in the meantime.
        </div>
      )}

      {/* confirmation chip */}
      {pending && (
        <div data-testid="voice-chip" style={{
          border: '1px solid ' + (confident ? 'var(--gold)' : 'var(--border2)'),
          background: 'var(--bg2)', borderRadius: 12, padding: 14,
          display: 'flex', flexDirection: 'column', gap: 10,
        }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
            {/* LARGE roster number — visible and correctable before it auto-confirms */}
            {(jersey || editing) && (
              editing ? (
                <input
                  autoFocus inputMode="numeric" aria-label="Correct the roster number"
                  defaultValue={jersey}
                  onChange={(e) => {
                    clearTimer()
                    setPending(p => p ? { ...p, ...withJersey(p.action, p.extra, e.target.value) } : p)
                  }}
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
              <div style={{ fontSize: 17, fontWeight: 800 }}>{actionLabel(pending.action, possession)}</div>
              {modifierText(pending.action, pending.extra, possession) && (
                <div style={{ fontSize: 12, color: 'var(--text3)', marginTop: 2 }}>{modifierText(pending.action, pending.extra, possession)}</div>
              )}
              <div style={{ fontSize: 11, color: 'var(--text3)', marginTop: 4, fontStyle: 'italic', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>“{pending.transcript}”</div>
            </div>
          </div>

          {!confident && <div style={{ fontSize: 12, color: 'var(--text3)' }}>{pending.note || 'Check this, then log it.'}</div>}

          <div style={{ display: 'flex', gap: 8 }}>
            <button onClick={() => confirm(pending)} data-testid="voice-confirm"
              style={{ flex: 2, minHeight: 48, borderRadius: 10, border: '1px solid var(--gold)', background: 'rgba(201,168,76,0.18)', color: 'var(--gold)', fontWeight: 800, fontSize: 15, cursor: 'pointer', display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 6 }}>
              <Check size={18} />{confident ? 'Logging… tap to confirm now' : 'Log it'}
            </button>
            {!editing && (
              <button onClick={() => { clearTimer(); setEditing(true) }}
                style={{ flex: 1, minHeight: 48, borderRadius: 10, border: '1px solid var(--border2)', background: 'var(--bg3)', color: 'var(--text2)', fontWeight: 700, fontSize: 14, cursor: 'pointer' }}>
                Edit #
              </button>
            )}
            <button onClick={() => { clearTimer(); setPending(null); setEditing(false) }} aria-label="Discard"
              style={{ minHeight: 48, borderRadius: 10, border: '1px solid var(--border2)', background: 'var(--bg3)', color: 'var(--text2)', fontWeight: 700, fontSize: 14, cursor: 'pointer', padding: '0 14px', display: 'flex', alignItems: 'center' }}>
              <X size={18} />
            </button>
          </div>
          {confident && <div style={{ fontSize: 11, color: 'var(--text3)', textAlign: 'center' }}>Auto-confirms in 2.5s — tap Edit, Log, or ✕ to take over.</div>}
        </div>
      )}
    </div>
  )
}
