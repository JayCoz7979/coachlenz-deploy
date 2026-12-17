'use client'
/**
 * Basketball possession screen (Live Tracker Phase 1).
 *
 * One screen per possession: a banner for whose ball, only that side's buttons, and one tap
 * logs a play AND advances possession (the parent owns the play queue + the possession
 * timeline, so this component is purely presentational and never desyncs the log). A missed
 * shot blocks everything but a rebound; a foul opens a picker; free throws are taken one at a
 * time. A big UNDO reverses the last tap. Mobile-first: everything needed to log the next
 * play fits on one screen with no horizontal scroll.
 */
import { useState } from 'react'
import { Undo2 } from 'lucide-react'
import { type PossessionState, type GameFormat } from './possession'
import { type Action, buttonsFor, actionLabel } from './possessionRows'

const TAP = 44
const periodLabel = (format: GameFormat, period: number): string => {
  if (format === 'halves_2') return period >= 3 ? `OT${period - 2}` : `H${period}`
  return period >= 5 ? `OT${period - 4}` : `Q${period}`
}
// Team fouls that put the opponent in the bonus this period (for the coach's awareness).
const bonusAt = (format: GameFormat) => (format === 'halves_2' ? 7 : 5)

const bigBtn = (bg: string, fg: string): React.CSSProperties => ({
  minHeight: 72, borderRadius: 12, border: 'none', cursor: 'pointer',
  background: bg, color: fg, fontSize: 19, fontWeight: 800, width: '100%',
})
const smallBtn = (active = false): React.CSSProperties => ({
  minHeight: TAP, borderRadius: 8, cursor: 'pointer', fontSize: 13, fontWeight: 700,
  border: '1px solid ' + (active ? 'var(--gold)' : 'var(--border2)'),
  background: active ? 'rgba(201,168,76,0.16)' : 'var(--bg3)',
  color: active ? 'var(--gold)' : 'var(--text2)', padding: '0 12px',
})

export default function PossessionScreen({
  state, hasPlays, last3, onAction, onUndo, canUndo, lockReason,
}: {
  state: PossessionState
  hasPlays: boolean
  last3: string[]
  onAction: (a: Action) => void
  onUndo: () => void
  canUndo: boolean
  // Two-person SPLIT mode (Phase 2): when set, this device does not own the current
  // possession, so taps are ignored and the buttons are dimmed with this note. Absent
  // (single-device, primary, or confirm) the screen behaves exactly as before.
  lockReason?: string | null
}) {
  const [foulOpen, setFoulOpen] = useState(false)
  const { group, primary } = buttonsFor(state, hasPlays)
  const poss = state.possession
  const ourBall = poss === 'us'
  const bonus = bonusAt(state.format)
  const locked = !!lockReason

  // Primary button color: scoring actions green-ish, negative red-ish, neutral gold.
  const colorFor = (a: Action): [string, string] => {
    if (a.kind === 'made') return ['var(--green3)', '#fff']
    if (a.kind === 'reb') return a.off ? ['var(--green3)', '#fff'] : ['var(--bg3)', 'var(--text)']
    if (a.kind === 'ft') return a.made ? ['var(--green3)', '#fff'] : ['var(--bg3)', 'var(--text)']
    if (a.kind === 'turnover' || a.kind === 'missed') return ['var(--bg3)', 'var(--text)']
    if (a.kind === 'tip') return ['var(--gold)', '#1c1c1c']
    return ['var(--gold)', '#1c1c1c']
  }

  const tap = (a: Action) => { if (locked) return; setFoulOpen(false); onAction(a) }

  return (
    <div style={{ background: 'var(--bg2)', border: '1px solid var(--border)', borderRadius: 12, padding: 14, marginBottom: 12 }}>
      {/* possession banner */}
      <div style={{
        borderRadius: 10, padding: '12px 14px', marginBottom: 12, textAlign: 'center',
        background: ourBall ? 'rgba(201,168,76,0.18)' : 'var(--bg3)',
        border: '1px solid ' + (ourBall ? 'var(--gold)' : 'var(--border2)'),
      }}>
        <div style={{ fontSize: 22, fontWeight: 900, letterSpacing: '0.04em', color: ourBall ? 'var(--gold)' : 'var(--text)' }}>
          {group === 'tip' ? 'OPENING TIP' : ourBall ? 'OUR BALL' : 'THEIR BALL'}
        </div>
        <div style={{ fontSize: 12, color: 'var(--text3)', marginTop: 4, display: 'flex', gap: 14, justifyContent: 'center', flexWrap: 'wrap' }}>
          <span>{periodLabel(state.format, state.period)}</span>
          <span>Arrow: {state.arrow === 'us' ? 'Us ▲' : 'Them ▲'}</span>
          <span style={{ color: state.teamFouls.them >= bonus ? 'var(--gold)' : 'var(--text3)' }}>Fouls — Us {state.teamFouls.us} · Them {state.teamFouls.them}</span>
        </div>
      </div>

      {/* SPLIT lock note: the other device owns this possession right now. */}
      {locked && (
        <div data-testid="poss-locked" style={{ textAlign: 'center', fontSize: 13, fontWeight: 700, color: 'var(--text3)', marginBottom: 10, padding: '8px 10px', background: 'var(--bg3)', borderRadius: 8, border: '1px dashed var(--border2)' }}>
          {lockReason}
        </div>
      )}

      {/* context line for the two blocking states */}
      {group === 'rebound' && (
        <div style={{ textAlign: 'center', fontSize: 13, fontWeight: 700, color: 'var(--gold)', marginBottom: 10 }}>
          Shot missed — who got the rebound?
        </div>
      )}
      {group === 'freethrow' && state.ftTrip && (
        <div style={{ textAlign: 'center', fontSize: 13, fontWeight: 700, color: 'var(--gold)', marginBottom: 10 }}>
          Free throw {state.ftTrip.taken + 1} of {state.ftTrip.attempts}
          {state.ftTrip.oneAndOne && state.ftTrip.taken === 0 ? ' (1-and-1)' : ''}
        </div>
      )}

      {/* primary action grid */}
      <div style={{ display: 'grid', gridTemplateColumns: primary.length <= 2 ? '1fr 1fr' : '1fr 1fr', gap: 10, marginBottom: 10, opacity: locked ? 0.45 : 1, pointerEvents: locked ? 'none' : undefined }}>
        {primary.map((a, i) => {
          const [bg, fg] = colorFor(a)
          return (
            <button key={i} data-testid={`poss-action-${a.kind}${a.kind === 'made' ? a.pts : a.kind === 'reb' ? (a.off ? '-off' : '-def') : a.kind === 'ft' ? (a.made ? '-made' : '-miss') : a.kind === 'tip' ? `-${a.possession}` : ''}`}
              onClick={() => tap(a)} style={bigBtn(bg, fg)}>
              {actionLabel(a, poss)}
            </button>
          )
        })}
      </div>

      {/* secondary row: foul is always available; jump ball + end period only in live play */}
      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginBottom: 10, opacity: locked ? 0.45 : 1, pointerEvents: locked ? 'none' : undefined }}>
        <button data-testid="poss-foul" onClick={() => { if (locked) return; setFoulOpen(o => !o) }} style={{ ...smallBtn(foulOpen), flex: 1 }}>Foul</button>
        {group === 'live' && <button data-testid="poss-held" onClick={() => tap({ kind: 'held' })} style={smallBtn()}>Jump ball</button>}
        {group === 'live' && <button data-testid="poss-endperiod" onClick={() => tap({ kind: 'endPeriod' })} style={smallBtn()}>End period</button>}
      </div>

      {/* foul picker */}
      {foulOpen && (
        <div style={{ background: 'var(--bg3)', border: '1px solid var(--border2)', borderRadius: 10, padding: 12, marginBottom: 10 }}>
          <div style={{ fontSize: 11, color: 'var(--text3)', fontWeight: 700, letterSpacing: '0.05em', textTransform: 'uppercase', marginBottom: 8 }}>
            Foul — tap the type
          </div>
          <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 8 }}>
            <button onClick={() => tap({ kind: 'foul', foulType: 'common' })} style={smallBtn()}>Common {state.teamFouls[poss === 'us' ? 'them' : 'us'] + 1 >= bonus ? '(bonus)' : ''}</button>
            <button onClick={() => tap({ kind: 'foul', foulType: 'shooting', shotValue: 2 })} style={smallBtn()}>Shooting (2)</button>
            <button onClick={() => tap({ kind: 'foul', foulType: 'shooting', shotValue: 3 })} style={smallBtn()}>Shooting (3)</button>
            <button onClick={() => tap({ kind: 'foul', foulType: 'shooting', madeBasket: true })} style={smallBtn()}>And-1</button>
            <button onClick={() => tap({ kind: 'foul', foulType: 'player_control' })} style={smallBtn()}>Player-control</button>
            <button onClick={() => tap({ kind: 'foul', foulType: 'intentional', on: poss === 'us' ? 'them' : 'us' })} style={smallBtn()}>Intentional</button>
            <button onClick={() => tap({ kind: 'foul', foulType: 'technical', on: 'us' })} style={smallBtn()}>Technical — us</button>
            <button onClick={() => tap({ kind: 'foul', foulType: 'technical', on: 'them' })} style={smallBtn()}>Technical — them</button>
          </div>
        </div>
      )}

      {/* last 3 plays */}
      {last3.length > 0 && (
        <div style={{ marginBottom: 10 }}>
          <div style={{ fontSize: 11, color: 'var(--text3)', fontWeight: 700, letterSpacing: '0.05em', textTransform: 'uppercase', marginBottom: 6 }}>Last plays</div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
            {last3.map((s, i) => (
              <div key={i} style={{ fontSize: 12.5, color: 'var(--text2)', padding: '5px 8px', background: 'var(--bg3)', borderRadius: 6, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{s}</div>
            ))}
          </div>
        </div>
      )}

      {/* big undo */}
      <button data-testid="poss-undo" onClick={onUndo} disabled={!canUndo || locked} style={{
        width: '100%', minHeight: 56, borderRadius: 10, cursor: 'pointer', fontSize: 16, fontWeight: 800,
        background: 'transparent', border: '1px solid var(--border2)', color: 'var(--text3)',
        display: 'inline-flex', alignItems: 'center', justifyContent: 'center', gap: 8, opacity: (canUndo && !locked) ? 1 : 0.5,
      }}><Undo2 size={18} /> Undo last play</button>
    </div>
  )
}
