// Labeled court for shot spots — PURE, React-free core (node --test friendly).
//
// One vocabulary, two ways in (Jason's Dec-18 ruling, Option A): a tapped zone records the
// EXACT same `shot_spot` value the voice grammar's ShotSpot would record — no tap-only values,
// no new stored value, no data-model change. The 12 zones below are a 1:1 cover of the
// ShotSpot union in ./voiceGrammar (the audit map). "baseline" is intentionally ABSENT: it is an
// inbound term (inbound_side), not a shot spot, in every vocabulary — flagged, never added.
//
// Left/right are defined ONCE, from the shooter's view facing the basket he is attacking: the
// court is drawn with the basket at the BOTTOM, so screen-left == the shooter's left.
//
// This module imports nothing at runtime (the ShotSpot import is type-only, erased by the TS
// stripper), so `node --test` can exercise the map + persistence without a DOM.
import type { ShotSpot } from './voiceGrammar'

export type CourtZone = {
  value: ShotSpot
  label: string            // plain words a first-time manager understands
  x: number; y: number; w: number; h: number   // tap-rect in the 500x424 court viewBox
}

// viewBox 0 0 500 424, basket at bottom-center (rim ~ y 367). Zones are non-overlapping,
// thumb-sized tap rects laid out like a real half-court.
export const COURT_VIEWBOX = { w: 500, h: 424 }

export const COURT_ZONES: ReadonlyArray<CourtZone> = [
  { value: 'top',             label: 'Top of the key', x: 185, y: 120, w: 130, h: 92 },
  { value: 'left_wing',       label: 'Left wing',      x: 30,  y: 150, w: 150, h: 60 },
  { value: 'right_wing',      label: 'Right wing',     x: 320, y: 150, w: 150, h: 60 },
  { value: 'nail',            label: 'Nail',           x: 210, y: 214, w: 80,  h: 30 },
  { value: 'left_elbow',      label: 'Left elbow',     x: 120, y: 248, w: 80,  h: 52 },
  { value: 'free_throw_line', label: 'Foul line',      x: 206, y: 250, w: 88,  h: 48 },
  { value: 'right_elbow',     label: 'Right elbow',    x: 300, y: 248, w: 80,  h: 52 },
  { value: 'left_corner',     label: 'Left corner',    x: 8,   y: 306, w: 94,  h: 112 },
  { value: 'left_block',      label: 'Left block',     x: 150, y: 308, w: 40,  h: 94 },
  { value: 'paint',           label: 'Paint',          x: 190, y: 304, w: 120, h: 98 },
  { value: 'right_block',     label: 'Right block',    x: 310, y: 308, w: 40,  h: 94 },
  { value: 'right_corner',    label: 'Right corner',   x: 398, y: 306, w: 94,  h: 112 },
]

const _VALUES: ReadonlyArray<ShotSpot> = COURT_ZONES.map(z => z.value)

export function isShotSpot(v: unknown): v is ShotSpot {
  return typeof v === 'string' && (_VALUES as readonly string[]).includes(v)
}

export function labelFor(value: ShotSpot | null | undefined): string {
  const z = COURT_ZONES.find(z => z.value === value)
  return z ? z.label : ''
}

// Attach a tapped spot to a play row WITHOUT disturbing anything when no spot is chosen (the
// "No spot / skip" path logs exactly as before). This is the tap-side mirror of the voice path's
// `row.shot_spot = e.spot` — same field, same vocabulary.
export function applySpotToRow<T extends Record<string, any>>(row: T, spot?: ShotSpot | null): T {
  return (spot ? { ...row, shot_spot: spot } : row) as T
}

// Append a play's spot label to its one-line LAST PLAYS strip summary, using the SAME label
// text and source (labelFor) the full Play Log uses for that play. A play with no spot — or an
// unknown value — returns the line byte-identical to today's, so an unspotted strip line is
// unchanged. The separator " · " matches playSummary's own join, so the line reads naturally.
export function withSpotLabel(line: string, spot?: ShotSpot | null): string {
  const label = labelFor(spot)
  return label ? `${line} · ${label}` : line
}

// ── labels on/off, remembered per device (Item 4). Default ON (novice is the target user). ──
export const COURT_LABELS_DEFAULT = true
export const COURT_LABELS_KEY = 'clz_court_labels'

export function loadCourtLabels(): boolean {
  if (typeof window === 'undefined') return COURT_LABELS_DEFAULT
  try {
    const raw = window.localStorage.getItem(COURT_LABELS_KEY)
    if (raw === null) return COURT_LABELS_DEFAULT
    return raw !== '0'            // '0' => off; anything else (incl. legacy '1') => on
  } catch { return COURT_LABELS_DEFAULT }
}

export function saveCourtLabels(on: boolean): void {
  if (typeof window === 'undefined') return
  try { window.localStorage.setItem(COURT_LABELS_KEY, on ? '1' : '0') } catch { /* ignore */ }
}
