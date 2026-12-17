// Phase 2 — Voice capture: the local, constrained-grammar parser.
//
// Pure and React-free (unit-tested with `node --test`, which strips the TS types).
// It maps a spoken transcript to a Phase 1 `Action` (the SAME union the tap screen
// produces, from possessionRows.ts) plus optional row metadata and a confidence score,
// so voice feeds the exact same plan() -> applyEvent() -> POST /live/plays flow — one
// source of truth for possession and points. No network: this is Tier 2 of the spec.
// The optional LLM parse (Tier 3) is only reached when this returns low confidence AND
// the device is online; the caller owns that escalation.
//
// Coach talk, not form talk: "13, open look, left wing, missed." "Foul on 4, his third."
// "Turnover, bad pass." "23 three made, assisted by 5, fast break."
//
// It never calls the reducer or looks at game state; it only interprets words. Team
// attribution for a jersey (shooter = possessing team, foul-on = the committing team)
// is resolved at log time from possession, not here.

import type { Action } from './possessionRows'
import type { Team, FoulType } from './possession'

export type ShotSpot =
  | 'left_wing' | 'right_wing' | 'top' | 'left_corner' | 'right_corner'
  | 'left_elbow' | 'right_elbow' | 'nail' | 'paint' | 'free_throw_line'
  | 'left_block' | 'right_block'

export type TurnoverType =
  | 'bad_pass' | 'travel' | 'double_dribble' | 'out_of_bounds'
  | 'shot_clock' | 'five_second' | 'three_seconds' | 'offensive_foul' | 'lost_ball' | 'steal' | 'other'

// Additive metadata captured by voice that rides on the logged play row — it never
// changes possession or points (that is the Action's job). Closes the sheet data gaps
// in docs/halftime_loop_blockers.md: shot openness, inbound side, plus richer credits.
export type VoiceExtra = {
  shot_contested?: 'open' | 'contested' | 'heavily_contested'   // gap #3 openness
  inbound_side?: 'left' | 'right' | 'baseline'                  // gap #4 BLOB/SLOB side
  spot?: ShotSpot
  fast_break?: boolean
  jersey?: string            // primary roster number spoken (the shooter / ball handler)
  assist_jersey?: string     // "assisted by 5" on a made shot
  steal_jersey?: string      // defender who stole (credit on a forced turnover)
  block_jersey?: string      // defender who blocked (credit on a blocked miss)
  turnover_type?: TurnoverType
  // Set tagging (the core of Phase 2's coaching layer). off_set is the coach's offensive
  // set call (from the team's editable set list), def_set is the opponent's defensive set
  // the coach reads out. Both attach to the current possession; neither changes possession
  // or points. def_set lands in the existing defensive_set field the halftime loop reads.
  off_set?: string
  def_set?: string
}

// Options the caller passes so the local grammar knows the team's own offensive set names
// (the coach-editable list), which join the seed vocabulary below.
export type ParseOpts = { offSets?: string[] }

export type VoiceParse = {
  action: Action | null
  // 0..1. >= CONFIDENT auto-confirms on the chip; 0 < c < CONFIDENT shows the chip but
  // requires a tap (and may offer the LLM when online); 0 means "no grammar match".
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

// Spelled 0-99 -> number, else null. Handles "twenty three", "fifteen", "seven".
function spelledNumber(words: string[]): number | null {
  if (words.length === 1) {
    const w = words[0]
    if (w in TEENS) return TEENS[w]
    if (w in TENS) return TENS[w]
    if (w in ONES) return ONES[w]
    return null
  }
  if (words.length === 2) {
    const [a, b] = words
    if (a in TENS && b in ONES) return TENS[a] + ONES[b]
  }
  return null
}

// Pull a jersey tied to a cue word ("foul on 23", "assisted by 5", "number 4", "steal by seven").
function jerseyAfter(t: string, cues: string): string | undefined {
  const digits = new RegExp(`\\b(?:${cues})\\s+(\\d{1,2})\\b`).exec(t)
  if (digits) return String(Number(digits[1]))
  const spelled = new RegExp(`\\b(?:${cues})\\s+([a-z]+(?:\\s+[a-z]+)?)`).exec(t)
  if (spelled) {
    const n = spelledNumber(spelled[1].split(' '))
    if (n !== null) return String(n)
  }
  return undefined
}

// Credit / target cues that OWN the number right after them ("assisted by 5", "steal by 7",
// "foul on 12") — those belong to assist_jersey / steal_jersey / player, not the shooter.
const CREDIT_CUE = new Set([
  'on', 'by', 'assisted', 'assist', 'steal', 'stole', 'stolen',
  'block', 'blocked', 'rejected', 'dime', 'feed', 'from',
])

// The primary jersey (shooter / ball handler / rebounder): a leading number ("13 made
// three"), one after a subject cue ("number 15"), or a trailing number that isn't owned
// by a credit cue ("offensive rebound 23"). Points words (two/three) are NOT jerseys, so
// a bare "made three" yields no jersey.
function primaryJersey(t: string): string | undefined {
  const lead = /^\s+(\d{1,2})\b/.exec(t)
  if (lead) return String(Number(lead[1]))
  const leadSpelled = /^\s+([a-z]+(?:\s+[a-z]+)?)/.exec(t)
  if (leadSpelled) {
    const first = leadSpelled[1].split(' ')
    // Only treat a leading spelled number as a jersey when it's 10+ or a clear 2-word
    // number (coaches say "thirteen", "twenty three"); a lone "two"/"three" is points.
    const n = spelledNumber(first.length >= 2 ? first.slice(0, 2) : first.slice(0, 1))
    if (n !== null && (n >= 10 || first.length === 2)) return String(n)
  }
  const cued = jerseyAfter(t, 'number|player|guard')
  if (cued) return cued
  // Trailing fallback: the first standalone number whose preceding word isn't a credit cue.
  const toks = t.trim().split(' ')
  for (let i = 0; i < toks.length; i++) {
    if (/^\d{1,2}$/.test(toks[i]) && !(i > 0 && CREDIT_CUE.has(toks[i - 1]))) {
      return String(Number(toks[i]))
    }
  }
  return undefined
}

function foulTeam(t: string): Team | undefined {
  if (/\b(on us|we fouled|our foul|on our)\b/.test(t)) return 'us'
  if (/\b(on them|they fouled|their foul|on their|defensive foul on)\b/.test(t)) return 'them'
  return undefined
}

function openness(t: string): VoiceExtra['shot_contested'] | undefined {
  if (/\b(heavily contested|heavy contest|well contested|heavily guarded|hand in his face)\b/.test(t)) return 'heavily_contested'
  if (/\b(contested|covered|guarded|tight|challenged)\b/.test(t)) return 'contested'
  if (/\b(wide open|open look|open)\b/.test(t)) return 'open'
  return undefined
}

const SPOTS: Array<[RegExp, ShotSpot]> = [
  [/\b(left wing)\b/, 'left_wing'],
  [/\b(right wing)\b/, 'right_wing'],
  [/\b(left corner)\b/, 'left_corner'],
  [/\b(right corner)\b/, 'right_corner'],
  [/\b(left elbow)\b/, 'left_elbow'],
  [/\b(right elbow)\b/, 'right_elbow'],
  [/\b(left block)\b/, 'left_block'],
  [/\b(right block)\b/, 'right_block'],
  [/\b(top of the key|top key|top)\b/, 'top'],
  [/\b(nail)\b/, 'nail'],
  [/\b(free throw line|foul line|elbow)\b/, 'free_throw_line'],
  [/\b(paint|lane|post)\b/, 'paint'],
]
function spot(t: string): ShotSpot | undefined {
  for (const [re, s] of SPOTS) if (re.test(t)) return s
  return undefined
}

function inboundSide(t: string): VoiceExtra['inbound_side'] | undefined {
  if (!/\b(inbound|blob|slob|baseline out|sideline out|out of bounds)\b/.test(t) && !/\binbound(ing)?\b/.test(t)) {
    // Only read a bare left/right as a side when an inbound context is present.
    if (!/\b(inbound|blob|slob)\b/.test(t)) return undefined
  }
  if (/\b(baseline|under the basket|blob)\b/.test(t)) return 'baseline'
  if (/\bleft\b/.test(t)) return 'left'
  if (/\bright\b/.test(t)) return 'right'
  return undefined
}

function turnoverType(t: string): TurnoverType {
  if (/\bbad pass|threw it away|errant pass\b/.test(t)) return 'bad_pass'
  if (/\btravel|traveling|walked\b/.test(t)) return 'travel'
  if (/\bdouble dribble\b/.test(t)) return 'double_dribble'
  if (/\bout of bounds|stepped out|off the leg|off his foot\b/.test(t)) return 'out_of_bounds'
  if (/\bshot clock\b/.test(t)) return 'shot_clock'
  // 5-second (inbound / closely guarded) is its own violation, distinct from 3-in-the-key.
  if (/\b(five second|5 second|five seconds|5 seconds)\b/.test(t)) return 'five_second'
  if (/\b(three seconds|3 seconds|backcourt|ten seconds|10 seconds)\b/.test(t)) return 'three_seconds'
  if (/\b(offensive foul|charge|charging|player control|team control|push off)\b/.test(t)) return 'offensive_foul'
  if (/\b(lost ball|lost it|fumbled|dribbled off)\b/.test(t)) return 'lost_ball'
  if (/\b(steal|stolen|stole it|picked off|took it)\b/.test(t)) return 'steal'
  return 'other'
}

// ── set tagging ────────────────────────────────────────────────────────────────
// Defensive set the coach reads out -> the existing defensive_set field (so the halftime
// loop stops forcing results-based labeling). norm() has already turned "2-3" into "2 3".
const DEF_SETS: Array<[RegExp, string]> = [
  [/\b(man to man|man d|m2m|playing man|in man|went man)\b/, 'Man'],
  [/\b(2 3|two three)( zone)?\b/, '2-3 Zone'],
  [/\b(3 2|three two)( zone)?\b/, '3-2 Zone'],
  [/\b(1 3 1|one three one)\b/, '1-3-1'],
  [/\b(2 1 2|two one two)\b/, '2-1-2'],
  [/\b(1 2 2|one two two)\b/, '1-2-2'],
  [/\b(box and one|box and 1|box one)\b/, 'Box-and-One'],
  [/\b(triangle and two|triangle and 2|tri two)\b/, 'Triangle-and-Two'],
  [/\b(full court press|full court|diamond press|1 2 1 1 press|run and jump)\b/, 'Full-Court Press'],
  [/\b(half court press|half court trap|2 2 1 press)\b/, 'Half-Court Press'],
  [/\b(press)\b/, 'Full-Court Press'],
  [/\b(zone)\b/, 'Zone'],
]
function defSet(t: string): string | undefined {
  for (const [re, label] of DEF_SETS) if (re.test(t)) return label
  return undefined
}

// Offensive set the coach calls. Seed list + the team's own added names (ParseOpts.offSets)
// join the grammar. Returns the matched set's display label (the coach's spelling for a
// custom name, Title Case for a seed).
const SEED_OFF_SETS: Array<{ re: RegExp; label: string }> = [
  { re: /\b(motion)\b/, label: 'Motion' },
  { re: /\b(horns)\b/, label: 'Horns' },
  { re: /\b(flex)\b/, label: 'Flex' },
  { re: /\b(shuffle)\b/, label: 'Shuffle' },
  { re: /\b(4 out|four out|4 out 1 in|four out one in)\b/, label: '4-Out' },
  { re: /\b(5 out|five out)\b/, label: '5-Out' },
]
function offSet(t: string, custom?: string[]): string | undefined {
  // Custom team names win (longer, more specific), matched as whole words on normed text.
  for (const name of custom || []) {
    const n = ` ${name.toLowerCase().replace(/[^a-z0-9 ]+/g, ' ').replace(/\s+/g, ' ').trim()} `
    if (n.trim() && t.includes(n)) return name
  }
  for (const s of SEED_OFF_SETS) if (s.re.test(t)) return s.label
  return undefined
}

/**
 * Parse one spoken utterance into an Action + optional row metadata + confidence.
 * Returns action:null, confidence:0 when nothing matches. Rules are ordered most-
 * specific first so "shooting foul" beats "foul" and "made three" beats a bare "three".
 */
export function parseVoice(transcript: string, opts?: ParseOpts): VoiceParse {
  const t = norm(transcript)
  if (!t.trim()) return ({ action: null, confidence: 0, transcript: transcript.trim() })

  // Collect modifiers that can ride along with whatever the main action turns out to be.
  const contested = openness(t)
  const spotVal = spot(t)
  const inbound = inboundSide(t)
  const fast = /\b(fast break|in transition|transition|run out|point the break)\b/.test(t) || undefined
  const jersey = primaryJersey(t)
  const assist = jerseyAfter(t, 'assist|assisted by|dime from|feed from') || (/\bassist|assisted|dime\b/.test(t) ? '' : undefined)
  const steal = jerseyAfter(t, 'steal by|stolen by|stole by|steal')
  const block = jerseyAfter(t, 'block by|blocked by|block')
  // Set calls ride on the possession regardless of what (if any) play is in the utterance.
  const offSetVal = offSet(t, opts?.offSets)
  const defSetVal = defSet(t)

  const baseExtra: VoiceExtra = {}
  if (contested) baseExtra.shot_contested = contested
  if (spotVal) baseExtra.spot = spotVal
  if (inbound) baseExtra.inbound_side = inbound
  if (fast) baseExtra.fast_break = true
  if (offSetVal) baseExtra.off_set = offSetVal
  if (defSetVal) baseExtra.def_set = defSetVal

  const out = (action: Action | null, confidence: number, extra: VoiceExtra = {}, note?: string): VoiceParse => {
    const merged: VoiceExtra = { ...baseExtra, ...extra }
    return {
      action,
      confidence,
      transcript: transcript.trim(),
      ...(Object.keys(merged).length ? { extra: merged } : {}),
      ...(note ? { note } : {}),
    }
  }

  // End of period.
  if (/\b(end (quarter|period|half)|end of (the )?(quarter|period|half)|period over|quarter over|that is the half)\b/.test(t)) {
    return out({ kind: 'endPeriod' }, 0.95)
  }

  // Opening / OT tip and held balls (them first so "they won the tip" isn't read as us).
  if (/\b(they won the tip|their tip|they got the tip|they tipped|them to start)\b/.test(t)) return out({ kind: 'tip', possession: 'them' }, 0.9)
  if (/\b(we won the tip|our tip|we got the tip|we tipped|our ball to start)\b/.test(t)) return out({ kind: 'tip', possession: 'us' }, 0.9)
  if (/\b(jump ball|held ball|tie up|tied up|tie ball|jump)\b/.test(t)) return out({ kind: 'held' }, 0.88)

  // Free throws (before generic made/miss so "free throw good" isn't a field goal).
  if (/\b(free throw|foul shot|ft|from the line|at the line|charity stripe)\b/.test(t)) {
    if (/\b(good|made|make|makes|in|cash|bucket|yes|knocked it down)\b/.test(t)) return out({ kind: 'ft', made: true }, 0.9, jersey ? { jersey } : {})
    if (/\b(miss|missed|no good|short|off|rim out|front rim|no|bricked)\b/.test(t)) return out({ kind: 'ft', made: false }, 0.9, jersey ? { jersey } : {})
    return out({ kind: 'ft', made: true }, 0.55, jersey ? { jersey } : {}, 'Free throw: made or missed?')
  }

  // Fouls (before turnover so "offensive foul" and "charge" read as a player-control foul).
  if (/\b(foul|fouled|fouls|and one|and 1)\b/.test(t) || (/\bcharge|charging\b/.test(t) && !/\bturnover\b/.test(t))) {
    let foulType: FoulType = 'common'
    let madeBasket = false
    let shotValue: 2 | 3 | undefined
    if (/\b(and one|and 1)\b/.test(t)) { foulType = 'shooting'; madeBasket = true; shotValue = /\b(three|from three|3)\b/.test(t) ? 3 : 2 }
    else if (/\bshooting foul|foul on the shot|foul on the shooter|shot and the foul\b/.test(t)) { foulType = 'shooting'; shotValue = /\b(three|from three|3 point|3pt)\b/.test(t) ? 3 : 2 }
    else if (/\b(technical|tech foul|t foul)\b/.test(t)) foulType = 'technical'
    else if (/\b(intentional|flagrant)\b/.test(t)) foulType = 'intentional'
    else if (/\b(offensive foul|charge|charging|player control|team control|push off)\b/.test(t)) foulType = 'player_control'
    const player = jerseyAfter(t, 'on|number|player|guard') || (foulType === 'player_control' ? jersey : undefined)
    const on = foulTeam(t)
    let conf = 0.68
    if (player) conf += 0.12
    if (on) conf += 0.08
    if (foulType !== 'common') conf += 0.05
    const action: Action = { kind: 'foul', foulType, ...(on ? { on } : {}), ...(shotValue ? { shotValue } : {}), ...(madeBasket ? { madeBasket } : {}), ...(player ? { player } : {}) }
    // The leading jersey on a shooting/and-1 call is the shooter who was fouled; keep it
    // as row metadata (distinct from `player`, the committing player on "foul on 23").
    return out(action, Math.min(conf, 0.92), jersey && jersey !== player ? { jersey } : {})
  }

  // Block -> the shot was blocked: a missed FG by the offense (rebound pending follows).
  if (/\b(block|blocked|rejected|swatted|got all ball)\b/.test(t) && !/\b(out of bounds)\b/.test(t)) {
    return out({ kind: 'missed' }, 0.82, { ...(block ? { block_jersey: block } : {}), ...(jersey ? { jersey } : {}) })
  }

  // Steal -> a forced turnover by the team in possession; credit the defender.
  if (/\b(steal|stolen|stole it|picked off|took it away)\b/.test(t)) {
    return out({ kind: 'turnover' }, 0.82, { turnover_type: 'steal', ...(steal ? { steal_jersey: steal } : {}) })
  }

  // Rebounds.
  if (/\b(offensive rebound|off rebound|o board|o rebound|crashed the glass|put back|second chance)\b/.test(t)) return out({ kind: 'reb', off: true }, 0.86, jersey ? { jersey } : {})
  if (/\b(defensive rebound|def rebound|d board|d rebound|boarded|cleared the glass)\b/.test(t)) return out({ kind: 'reb', off: false }, 0.85, jersey ? { jersey } : {})
  if (/\brebound\b/.test(t)) return out({ kind: 'reb', off: false }, 0.6, jersey ? { jersey } : {}, 'Rebound: offensive or defensive?')

  // Turnovers (by type).
  if (/\b(turnover|turn over|travel|traveling|bad pass|double dribble|lost ball|lost it|out of bounds|five second|5 second|three seconds|shot clock|offensive foul|threw it away|backcourt)\b/.test(t)) {
    return out({ kind: 'turnover' }, 0.8, { turnover_type: turnoverType(t), ...(jersey ? { jersey } : {}) })
  }

  // Made / missed field goals. Openness + spot + fast-break ride along via baseExtra.
  const isThree = /\b(three|triple|from three|for three|3 point|3pt|trey|downtown|from deep)\b/.test(t)
  const shotExtra: VoiceExtra = {
    ...(jersey ? { jersey } : {}),
    ...(assist !== undefined && assist !== '' ? { assist_jersey: assist } : {}),
  }
  if (/\b(miss|missed|no good|brick|air ball|airball|off the rim|short|rimmed out|in and out|front rim|off the back)\b/.test(t)) {
    return out({ kind: 'missed' }, 0.85, shotExtra)
  }
  if (/\b(made|make|makes|bucket|basket|score|scored|layup|lay up|dunk|jam|cash|knocked it down|splash|good|and one made|finger roll|floater|put it in|buried it)\b/.test(t)) {
    const pts: 2 | 3 = isThree ? 3 : 2
    return out({ kind: 'made', pts }, 0.85, shotExtra)
  }

  // Bare points word ("two", "three") — most likely a made shot, but confirm the points.
  const bare = t.trim()
  if (bare === 'two' || bare === '2' || bare === 'three' || bare === '3') {
    const pts: 2 | 3 = (bare === 'three' || bare === '3') ? 3 : 2
    return out({ kind: 'made', pts }, 0.7, {}, 'Made shot — confirm the points')
  }
  // A bare roster number alone ("thirteen", "23") — we don't know the play yet.
  if (/^\d{1,2}$/.test(bare) || spelledNumber(bare.split(' ')) !== null) {
    return out(null, 0, {}, 'Heard a number only — say the play (e.g. "13 made two")')
  }

  // Set-only call ("ran Horns", "they're in a 2-3", "man to man"): no play to log, but the
  // set tag attaches to the current possession. action stays null; the caller recognizes a
  // set-only parse by action === null with off_set/def_set in extra and tags the possession.
  if (offSetVal || defSetVal) {
    return out(null, 0.85, {}, 'Set tagged — attached to this possession')
  }

  return out(null, 0, {}, 'Not understood — tap the play or try again')
}
