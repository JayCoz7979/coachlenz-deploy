'use client'
// Labeled half-court for shot spots. Two modes, ONE zone map (shotSpotCourt.ts):
//   mode="pick"    — tappable zones + a "No spot / skip" choice. One tap records the spot and
//                    the parent dismisses the court. Logging a shot never REQUIRES a spot.
//   mode="display" — read-only; highlights the zone for an already-parsed voice spot and always
//                    shows its label, so the manager connects the spoken term to the place.
// Left/right are from the shooter's view facing the basket he attacks; the basket is drawn at the
// bottom, so screen-left == the shooter's left. Styling uses existing CoachLenz CSS tokens only.
import { useEffect, useState } from 'react'
import type { ShotSpot } from './voiceGrammar'
import {
  COURT_ZONES, COURT_VIEWBOX, labelFor, loadCourtLabels, saveCourtLabels,
} from './shotSpotCourt'

const GOLD = 'var(--gold)'
const FAINT = 'rgba(201,168,76,0.30)'

function CourtBackdrop() {
  // Decorative half-court (HS proportions, matches the report shot chart). Non-interactive.
  return (
    <g pointerEvents="none">
      <rect x={3} y={3} width={494} height={418} rx={6} fill="var(--bg3)" stroke={FAINT} />
      <rect x={190} y={230} width={120} height={190} fill="rgba(201,168,76,0.05)" stroke={FAINT} />
      <circle cx={250} cy={230} r={60} fill="none" stroke={FAINT} />
      <line x1={220} y1={380} x2={280} y2={380} stroke={GOLD} strokeWidth={2.5} />
      <circle cx={250} cy={367.5} r={7.5} fill="none" stroke="var(--gold-light)" strokeWidth={2.5} />
      <path d="M59.6 420 A197.5 197.5 0 0 1 250 170 A197.5 197.5 0 0 1 440.4 420" fill="none" stroke={GOLD} strokeWidth={2} />
    </g>
  )
}

export function ShotSpotCourt({ mode, value, onPick, onSkip }: {
  mode: 'pick' | 'display'
  value?: ShotSpot | null
  onPick?: (spot: ShotSpot) => void
  onSkip?: () => void
}) {
  const isPick = mode === 'pick'
  const [labelsOn, setLabelsOn] = useState(true)
  // Per-device toggle, read on mount (default ON). Display mode always shows the one label.
  useEffect(() => { setLabelsOn(loadCourtLabels()) }, [])
  const toggleLabels = () => setLabelsOn(v => { const n = !v; saveCourtLabels(n); return n })
  const { w, h } = COURT_VIEWBOX

  return (
    <div data-testid={isPick ? 'shot-spot-court' : 'shot-spot-court-display'}>
      {isPick && (
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 8 }}>
          <span style={{ fontSize: 14, fontWeight: 800, color: 'var(--text)' }}>Where did the shot come from?</span>
          <button onClick={toggleLabels} aria-pressed={labelsOn} data-testid="court-labels-toggle"
            style={{ fontSize: 12, fontWeight: 700, color: labelsOn ? GOLD : 'var(--text3)', background: 'var(--bg3)', border: '1px solid var(--border2)', borderRadius: 999, padding: '4px 10px', cursor: 'pointer' }}>
            Labels: {labelsOn ? 'On' : 'Off'}
          </button>
        </div>
      )}

      <svg viewBox={`0 0 ${w} ${h}`} role="group"
        aria-label={isPick ? 'Tap the spot the shot came from' : `Shot spot: ${labelFor(value)}`}
        style={{ width: '100%', maxWidth: 380, height: 'auto', display: 'block', margin: '0 auto', touchAction: 'manipulation' }}>
        <CourtBackdrop />
        {COURT_ZONES.map(z => {
          const on = mode === 'display' && value === z.value
          const cx = z.x + z.w / 2, cy = z.y + z.h / 2
          const showLabel = on || (isPick && labelsOn)
          return (
            <g key={z.value}
              role={isPick ? 'button' : undefined}
              tabIndex={isPick ? 0 : undefined}
              aria-label={z.label}
              onClick={isPick ? () => onPick?.(z.value) : undefined}
              onKeyDown={isPick ? (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onPick?.(z.value) } } : undefined}
              style={{ cursor: isPick ? 'pointer' : 'default' }}>
              <rect x={z.x} y={z.y} width={z.w} height={z.h} rx={8}
                fill={on ? 'rgba(201,168,76,0.30)' : (isPick ? 'rgba(201,168,76,0.06)' : 'transparent')}
                stroke={on ? GOLD : (isPick ? FAINT : 'transparent')} strokeWidth={on ? 2.5 : 1.5} />
              {showLabel && (
                <text x={cx} y={cy} textAnchor="middle" dominantBaseline="middle"
                  style={{ fontSize: 13, fontWeight: 700, fill: on ? GOLD : 'var(--text2)', pointerEvents: 'none' }}>
                  {z.label}
                </text>
              )}
            </g>
          )
        })}
      </svg>

      {isPick && (
        <button onClick={() => onSkip?.()} data-testid="court-skip"
          style={{ width: '100%', minHeight: 44, marginTop: 10, borderRadius: 10, border: '1px solid var(--border2)', background: 'var(--bg3)', color: 'var(--text2)', fontWeight: 700, fontSize: 14, cursor: 'pointer' }}>
          No spot / skip
        </button>
      )}
    </div>
  )
}

export default ShotSpotCourt
