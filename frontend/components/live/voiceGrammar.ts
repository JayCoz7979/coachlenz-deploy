// Phase 2 — Voice capture: the local, constrained-grammar parser.
//
// Pure and React-free (unit-tested with `node --test`, which strips the TS types).
// It maps a spoken transcript to a Phase 1 `Action` (the SAME union the tap screen
// produces, from possessionRows.ts) plus a confidence score, so voice feeds the exact
// same plan() -> applyEvent() -> POST /live/plays flow — one source of truth for
// possession and points. No network: this is Tier 2 of the three-tier spec. The optional
// LLM parse (Tier 3) is only reached when this returns low confidence.
//
// It never calls the reducer or looks at game state; it only interprets words. The
// caller (VoiceCapture) decides, from `confidence`, whether to auto-confirm (~2.5s) or
// require a tap, and whether to escalate to the LLM.

import type { Action } from './possessionRows'
import type { Team, FoulType } from './possession'

// Row metadata captured by voice that is additive to the Action (closes the sheet's
// data gaps from docs/halftime_loop_blockers.md). These ride on the logged play row,
// not the possession Action, so they never change possession or points.
export type VoiceExtra = {
  shot_contested?: 'open' | 'contested' | 'heavily_contested'
}

export type VoiceParse = {
  action: Action | null
  // 0..1. >= CONFIDENT auto-confirms; 0 < c < CONFIDENT shows the chip but requires a
  // tap (and may offer the LLM); 0 means "no grammar match" (action is null).
  confidence: number
  transcript: string
  extra?: VoiceExtra
  note?: string
}

// A parse at or above this auto-confirms on the 2.5s chip timeout; below it needs a tap.
export const CONFIDENT = 0.8

function norm(raw: string): string {
  return ` ${raw.toLowerCase().replace(/[^a-z0-9 ]+/g, ' ').replace(/\s+/g, ' ').trim()} `
}

const WORD_NUM: Record<string, number> = {
  one: 1, two: 2, three: 3, '1': 1, '2': 2, '3': 3,
}

// Pull a jersey number out of "foul on 23" / "on number twenty three" / "on twenty three".
const TEENS: Record<string, number> = {
  ten: 10, eleven: 11, twelve: 12, thirteen: 13, fourteen: 14, fifteen: 15,
  sixteen: 16, seventeen: 17, eighteen: 18, nineteen: 19,
}
const TENS: Record<string, number> = {
  twenty: 20, thirty: 30, forty: 40, fifty: 50, sixty: 60, seventy: 70, eighty: 80, ninety: 90,
}
const ONES: Record<string, number> = {
  zero: 0, one: 1, two: 2, three: 3, four: 4, five: 5, six: 6, seven: 7, eight: 8, nine: 9,
}

function jerseyFrom(t: string): string | undefined {
  // Digits first ("on 23", "number 00").
  const digits = t.match(/\b(?:on|number|player|guard)\s+(\d{1,2})\b/)
  if (digits) return String(Number(digits[1]))
  // Spelled numbers after on/number ("on twenty three", "on seven", "number fifteen").
  const m = t.match(/\b(?:on|number|player|guard)\s+([a-z]+(?:\s+[a-z]+)?)/)
  if (!m) return undefined
  const words = m[1].split(' ')
  if (words.length === 1) {
    const w = words[0]
    if (w in TEENS) return String(TEENS[w])
    if (w in TENS) return String(TENS[w])
    if (w in ONES) return String(ONES[w])
  } else {
    const [a, b] = words
    if (a in TENS && b in ONES) return String(TENS[a] + ONES[b])
  }
  return undefined
}

function foulTeam(t: string): Team | undefined {
  if (/\b(on us|we fouled|our foul|on our)\b/.test(t)) return 'us'
  if (/\b(on them|they fouled|their foul|on their|on the|defensive foul on)\b/.test(t)) return 'them'
  return undefined
}

function openness(t: string): VoiceExtra['shot_contested'] | undefined {
  if (/\b(heavily contested|heavy contest|well contested|heavily guarded)\b/.test(t)) return 'heavily_contested'
  if (/\b(contested|covered|guarded|hand in his face|tight)\b/.test(t)) return 'contested'
  if (/\b(wide open|open)\b/.test(t)) return 'open'
  return undefined
}

/**
 * Parse one spoken utterance into an Action + confidence. Returns action:null,
 * confidence:0 when nothing matches (the caller keeps the mic open / shows nothing).
 * Rules are ordered most-specific first so "shooting foul" beats "foul" and
 * "made three" beats a bare "three".
 */
export function parseVoice(transcript: string): VoiceParse {
  const t = norm(transcript)
  const out = (action: Action | null, confidence: number, extra?: VoiceExtra, note?: string): VoiceParse =>
    ({ action, confidence, transcript: transcript.trim(), ...(extra ? { extra } : {}), ...(note ? { note } : {}) })

  if (!t.trim()) return out(null, 0)

  // End of period.
  if (/\b(end (quarter|period|half)|end of (the )?(quarter|period|half)|period over|quarter over)\b/.test(t)) {
    return out({ kind: 'endPeriod' }, 0.95)
  }

  // Opening / OT tip and held balls.
  if (/\b(they won the tip|their tip|they got the tip|they tipped|them to start)\b/.test(t)) return out({ kind: 'tip', possession: 'them' }, 0.9)
  if (/\b(we won the tip|our tip|we got the tip|we tipped|our ball to start)\b/.test(t)) return out({ kind: 'tip', possession: 'us' }, 0.9)
  if (/\b(jump ball|held ball|tie up|tied up|tie ball|jump)\b/.test(t)) return out({ kind: 'held' }, 0.88)

  // Free throws (check before generic "made"/"miss" so "free throw good" isn't a field goal).
  if (/\b(free throw|foul shot|ft|from the line|at the line|charity stripe)\b/.test(t)) {
    if (/\b(good|made|make|makes|in|cash|bucket|yes)\b/.test(t)) return out({ kind: 'ft', made: true }, 0.9)
    if (/\b(miss|missed|no good|short|off|rim out|front rim|no)\b/.test(t)) return out({ kind: 'ft', made: false }, 0.9)
    return out({ kind: 'ft', made: true }, 0.55, undefined, 'Free throw: made or missed?')
  }

  // Fouls (before "turnover" so "offensive foul" is a foul, not a generic turnover).
  if (/\b(foul|fouled|fouls|charge|charging|and one|and 1)\b/.test(t)) {
    let foulType: FoulType = 'common'
    let madeBasket = false
    let shotValue: 2 | 3 | undefined
    if (/\b(and one|and 1)\b/.test(t)) { foulType = 'shooting'; madeBasket = true; shotValue = /\bthree|from three|3\b/.test(t) ? 3 : 2 }
    else if (/\bshooting foul|foul on the shot|foul on the shooter\b/.test(t)) { foulType = 'shooting'; shotValue = /\bthree|from three|3 point|3pt\b/.test(t) ? 3 : 2 }
    else if (/\btechnical|tech foul|t foul\b/.test(t)) foulType = 'technical'
    else if (/\b(intentional|flagrant)\b/.test(t)) foulType = 'intentional'
    else if (/\b(offensive foul|charge|charging|player control|team control|push off)\b/.test(t)) foulType = 'player_control'
    const player = jerseyFrom(t)
    const on = foulTeam(t)
    // A foul with a jersey or an explicit team reads cleanly; a bare "foul" is ambiguous
    // (who, what kind) so it drops below the auto-confirm line and asks for a tap.
    let conf = 0.68
    if (player) conf += 0.12
    if (on) conf += 0.08
    if (foulType !== 'common') conf += 0.05
    const action: Action = { kind: 'foul', foulType, ...(on ? { on } : {}), ...(shotValue ? { shotValue } : {}), ...(madeBasket ? { madeBasket } : {}), ...(player ? { player } : {}) }
    return out(action, Math.min(conf, 0.92))
  }

  // Rebounds.
  if (/\b(offensive rebound|off rebound|o board|o rebound|crashed the glass|put back)\b/.test(t)) return out({ kind: 'reb', off: true }, 0.86)
  if (/\b(defensive rebound|def rebound|d board|d rebound|board|boarded)\b/.test(t)) return out({ kind: 'reb', off: false }, 0.84)
  if (/\brebound\b/.test(t)) return out({ kind: 'reb', off: false }, 0.6, undefined, 'Rebound: offensive or defensive?')

  // Turnovers.
  if (/\b(turnover|turn over|travel|traveling|bad pass|double dribble|lost ball|lost it|stolen|steal|out of bounds|three seconds|shot clock|offensive foul)\b/.test(t)) {
    return out({ kind: 'turnover' }, 0.8)
  }

  // Made / missed field goals (openness rides along as row metadata).
  const contested = openness(t)
  const extra = contested ? { shot_contested: contested } : undefined
  const isThree = /\b(three|triple|from three|for three|3 point|3pt|trey|downtown)\b/.test(t)
  if (/\b(miss|missed|no good|brick|air ball|airball|off the rim|short|rimmed out|in and out)\b/.test(t)) {
    return out({ kind: 'missed' }, 0.85, extra)
  }
  if (/\b(made|make|makes|bucket|basket|score|scored|and one made|layup|lay up|dunk|jam|cash|knocked it down|splash|good)\b/.test(t) || isThree) {
    const pts: 2 | 3 = isThree ? 3 : 2
    return out({ kind: 'made', pts }, 0.85, extra)
  }

  // A plain number with nothing else ("two", "three") most likely means a made shot.
  const bare = t.trim()
  if (bare in WORD_NUM && (WORD_NUM[bare] === 2 || WORD_NUM[bare] === 3)) {
    return out({ kind: 'made', pts: WORD_NUM[bare] as 2 | 3 }, 0.7, extra, 'Made shot — confirm the points')
  }

  return out(null, 0, undefined, 'Not understood — tap the play or try again')
}
