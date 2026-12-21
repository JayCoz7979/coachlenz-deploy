'use client'
/**
 * Live Game Play Logger, Game Setup (Feature 1) + resume list.
 * A mobile-first, full-screen sideline tool. Consumes the existing CoachLenz CSS
 * design tokens only; it does not modify any global styles or existing pages.
 */
import { useEffect, useState, type CSSProperties } from 'react'
import { useRouter } from 'next/navigation'
import Link from 'next/link'
import { useAuth } from '@/lib/auth'
import api from '@/lib/api'
import { SPORT_META } from '@/lib/sports'
import {
  TERM_SYSTEMS, GAME_TYPES, WEATHER, SURFACES, LEAGUE_FORMATS, type Sport, type TermSystem,
} from '@/components/live/fields'
import LiveTrackerPaywall from '@/components/live/Paywall'
import VoiceHowTo from '@/components/live/VoiceHowTo'
import { paywallFromError } from '@/components/live/logic'
import { Zap, Loader2, ChevronRight, Headphones } from 'lucide-react'

const LIVE_SPORTS: Sport[] = ['football', 'flag_football', 'basketball']

const wrap: CSSProperties = { maxWidth: 640, margin: '0 auto', padding: '20px 16px 60px' }
const lbl: CSSProperties = { fontSize: 11, color: 'var(--text3)', fontWeight: 700, letterSpacing: '0.06em', marginBottom: 6, display: 'block', textTransform: 'uppercase' }
const input: CSSProperties = { width: '100%', background: 'var(--bg3)', border: '1px solid var(--border2)', borderRadius: 8, color: 'var(--text)', padding: '11px 12px', fontSize: 15, minHeight: 44 }
const card: CSSProperties = { background: 'var(--bg2)', border: '1px solid var(--border)', borderRadius: 12, padding: 16, marginBottom: 14 }
const section: CSSProperties = { fontSize: 12, fontWeight: 800, color: 'var(--text2)', textTransform: 'uppercase', letterSpacing: '0.05em', marginBottom: 12 }

function Chips({ options, value, onChange }: { options: { value: string; label: string }[]; value: string; onChange: (v: string) => void }) {
  return (
    <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
      {options.map(o => (
        <button key={o.value} type="button" onClick={() => onChange(o.value)} style={{
          minHeight: 44, padding: '9px 14px', borderRadius: 8, fontSize: 14, fontWeight: 700, cursor: 'pointer',
          border: '1px solid ' + (value === o.value ? 'var(--gold)' : 'var(--border2)'),
          background: value === o.value ? 'rgba(201,168,76,0.18)' : 'var(--bg3)',
          color: value === o.value ? 'var(--gold)' : 'var(--text2)',
        }}>{o.label}</button>
      ))}
    </div>
  )
}

// Multi-select variant of Chips: tap to toggle each option on or off. Used where more
// than one value can apply at once (weather, run-gap terminology).
function MultiChips({ options, values, onToggle }: { options: { value: string; label: string }[]; values: string[]; onToggle: (v: string) => void }) {
  return (
    <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
      {options.map(o => {
        const on = values.includes(o.value)
        return (
          <button key={o.value} type="button" onClick={() => onToggle(o.value)} style={{
            minHeight: 44, padding: '9px 14px', borderRadius: 8, fontSize: 14, fontWeight: 700, cursor: 'pointer',
            border: '1px solid ' + (on ? 'var(--gold)' : 'var(--border2)'),
            background: on ? 'rgba(201,168,76,0.18)' : 'var(--bg3)',
            color: on ? 'var(--gold)' : 'var(--text2)',
          }}>{o.label}</button>
        )
      })}
    </div>
  )
}

// Toggle a value's membership in a list (add if absent, remove if present).
function toggleIn<T>(arr: T[], v: T): T[] {
  return arr.includes(v) ? arr.filter(x => x !== v) : [...arr, v]
}

// Parse pasted roster lines: "12 Smith" / "12, Smith" / "12" per line.
function parseRoster(text: string): { jersey: string; name?: string }[] {
  return text.split('\n').map(l => l.trim()).filter(Boolean).map(l => {
    const m = l.match(/^(\d{1,3})[\s,.-]*(.*)$/)
    if (!m) return null
    return { jersey: m[1], name: (m[2] || '').trim() || undefined }
  }).filter(Boolean) as { jersey: string; name?: string }[]
}

type Session = { session_id: string; sport: string; team_name?: string; opponent: string; play_count: number; game_date?: string; game_type?: string }

export default function LiveSetupPage() {
  const { user, isLoading, fetchMe } = useAuth()
  const router = useRouter()

  const [sport, setSport] = useState<Sport>('football')
  // The logger is restricted to the sport the account chose at sign-up.
  const [lockedSports, setLockedSports] = useState<string[]>([])
  const [teamName, setTeamName] = useState('')
  const [opponent, setOpponent] = useState('')
  const [gameDate, setGameDate] = useState('')
  const [location, setLocation] = useState('')
  const [homeAway, setHomeAway] = useState('home')
  const [gameType, setGameType] = useState('regular_season')
  const [weather, setWeather] = useState<string[]>([])
  const [surface, setSurface] = useState('')
  const [termSystems, setTermSystems] = useState<TermSystem[]>(['gap_letters'])
  const [customRoutes, setCustomRoutes] = useState('')
  const [leagueFormat, setLeagueFormat] = useState('7-on-7')
  // Basketball game format drives the possession reducer's bonus/period rules by structure:
  // quarters_4 = four quarters (two shots on the 5th team foul, reset each quarter; no 1-and-1),
  // halves_2   = two halves (1-and-1 on the 7th team foul, two shots on the 10th, reset each half).
  const [bbFormat, setBbFormat] = useState('quarters_4')
  const [ourRoster, setOurRoster] = useState('')
  const [oppRoster, setOppRoster] = useState('')

  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [sessions, setSessions] = useState<Session[]>([])
  // Set when the backend requires the one-time student-data (COPPA/FERPA)
  // attestation before a session can be created. `retry` re-runs start().
  const [consent, setConsent] = useState<{ attestation: string } | null>(null)
  // $7 Live Tracker access. null = still checking. The server enforces the gate on
  // every /live write route; this only decides whether to show the setup form or the
  // paywall. Past games stay listed (and viewable) either way.
  const [access, setAccess] = useState<boolean | null>(null)
  const [paywallMsg, setPaywallMsg] = useState('')
  // Abandon a stuck/mistaken game: two-tap confirm, then POST abandon (flips it off the
  // live list without deleting plays, film or reports, and without touching billing).
  const [confirmAbandon, setConfirmAbandon] = useState<string | null>(null)
  const [abandonBusy, setAbandonBusy] = useState(false)

  useEffect(() => { fetchMe() }, [])
  useEffect(() => {
    if (isLoading) return
    if (!user) { router.push('/login'); return }
    // The Live Game Logger (a $7 one-time unlock) requires a CONFIRMED email: that verified address is
    // the lead we capture. An unverified coach is sent back to finish onboarding
    // (which starts on the email-verify step). Only redirect on an explicit false, so a
    // cached /me response that predates the field never locks anyone out.
    if (user.email_verified === false) { router.push('/onboarding') }
  }, [isLoading, user, router])
  useEffect(() => {
    if (!user) return
    api.get('/live/sessions').then(r => setSessions(r.data.sessions || [])).catch(() => {})
    api.get('/live/access').then(r => setAccess(!!r.data?.has_access)).catch(() => setAccess(true))
    // Restrict the logger to the sport the account chose at sign-up: default the
    // picker to it and limit the chips to it.
    api.get('/onboarding/status').then(r => {
      const chosen: string[] = r.data?.chosen_sports || []
      if (chosen.length) { setLockedSports(chosen); setSport(chosen[0] as Sport) }
    }).catch(() => {})
  }, [user])

  async function abandonSession(id: string) {
    setAbandonBusy(true)
    try {
      await api.post(`/live/sessions/${id}/abandon`)
      setSessions(prev => prev.filter(s => s.session_id !== id))
    } catch (e: any) {
      setError(e?.response?.data?.detail || 'Could not remove that game. Try again.')
    } finally {
      setAbandonBusy(false)
      setConfirmAbandon(null)
    }
  }

  const isFootball = sport === 'football' || sport === 'flag_football'

  async function start() {
    if (!teamName.trim()) { setError('Enter your team name.'); return }
    if (!opponent.trim()) { setError('Enter the opponent name.'); return }
    setBusy(true); setError('')
    try {
      const r = await api.post('/live/session', {
        sport, team_name: teamName.trim(), opponent: opponent.trim(),
        game_date: gameDate || null, location: location || null,
        is_home: homeAway === 'home', game_type: gameType,
        weather: isFootball && weather.length ? weather.join(', ') : null,
        field_surface: isFootball ? (surface || null) : null,
        terminology_system: isFootball ? (termSystems.length ? termSystems.join(',') : 'gap_letters') : null,
        custom_routes: isFootball ? customRoutes.split(',').map(s => s.trim()).filter(Boolean) : [],
        league_format: sport === 'basketball' ? bbFormat
          : sport === 'flag_football' ? leagueFormat : null,
        our_roster: parseRoster(ourRoster),
        opponent_roster: parseRoster(oppRoster),
      })
      router.push(`/live/${r.data.session_id}`)
    } catch (e: any) {
      const d = e?.response?.data?.detail
      const pw = paywallFromError(e)
      if (pw) { setAccess(false); setPaywallMsg(pw.message); setBusy(false); return }
      // A student-consent 403 opens the one-time attestation panel (not a dead end).
      if (e?.response?.status === 403 && d && typeof d === 'object' && d.code === 'student_consent_required') {
        setConsent({ attestation: d.attestation })
      } else {
        setError(typeof d === 'string' ? d : (d?.message || 'Could not start the game session.'))
      }
      setBusy(false)
    }
  }

  // Record the one-time COPPA/FERPA attestation, then continue starting the game.
  async function attestConsent() {
    setError('')
    try {
      await api.post('/legal/student-consent')
      setConsent(null)
      await start()
    } catch (e: any) {
      setError(e?.response?.data?.detail || 'Could not record your confirmation.')
    }
  }

  if (isLoading || !user) return null

  return (
    <div style={{ minHeight: '100vh', background: 'var(--bg)', color: 'var(--text)' }}>
      <div style={wrap}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 4 }}>
          <Zap size={22} style={{ color: 'var(--gold)' }} />
          <h1 style={{ margin: 0, fontSize: 22, fontWeight: 800 }}>Live Tracker</h1>
        </div>
        <p style={{ color: 'var(--text3)', fontSize: 13, marginBottom: 18 }}>
          Chart every play from the sideline. Generate a halftime breakdown in one tap.
        </p>

        {error && <div style={{ background: 'var(--redl)', color: 'var(--red)', borderRadius: 8, padding: '10px 14px', marginBottom: 14, fontSize: 13 }}>{error}</div>}

        {consent && (
          <div style={{ ...card, border: '1px solid var(--gold)' }}>
            <div style={{ fontWeight: 800, marginBottom: 8, color: 'var(--gold)' }}>Confirm student-data consent</div>
            <p style={{ fontSize: 13, color: 'var(--text2)', lineHeight: 1.5, marginBottom: 14 }}>{consent.attestation}</p>
            <div style={{ display: 'flex', gap: 10 }}>
              <button onClick={attestConsent} disabled={busy} style={{
                flex: 1, minHeight: 46, borderRadius: 8, border: 'none', cursor: 'pointer',
                background: 'var(--gold)', color: '#1c1c1c', fontWeight: 800, fontSize: 14,
              }}>I confirm &amp; continue</button>
              <button onClick={() => setConsent(null)} style={{
                minHeight: 46, padding: '0 18px', borderRadius: 8, cursor: 'pointer', fontWeight: 700, fontSize: 14,
                background: 'transparent', border: '1px solid var(--border2)', color: 'var(--text3)',
              }}>Cancel</button>
            </div>
          </div>
        )}

        {access === false && <LiveTrackerPaywall message={paywallMsg} />}

        {sessions.length > 0 && (
          <div style={card}>
            <div style={section}>{access === false ? 'Your past games' : 'Resume a game'}</div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              {sessions.map(s => (
                <div key={s.session_id} style={{ display: 'flex', alignItems: 'stretch', gap: 8 }}>
                  <Link href={`/live/${s.session_id}`} style={{
                    flex: 1, minWidth: 0, display: 'flex', alignItems: 'center', justifyContent: 'space-between', textDecoration: 'none', minHeight: 48,
                    background: 'var(--bg3)', border: '1px solid var(--border2)', borderRadius: 8, padding: '12px 14px', color: 'var(--text)',
                  }}>
                    <span style={{ minWidth: 0 }}>
                      <span style={{ fontSize: 15 }}>{SPORT_META[s.sport]?.emoji} {s.team_name || 'Us'} vs {s.opponent}</span>
                      <span style={{ display: 'block', fontSize: 12, color: 'var(--text3)' }}>{s.play_count} plays logged</span>
                    </span>
                    <ChevronRight size={18} style={{ color: 'var(--text3)' }} />
                  </Link>
                  {confirmAbandon === s.session_id ? (
                    <div style={{ display: 'flex', gap: 6 }}>
                      <button type="button" disabled={abandonBusy} onClick={() => abandonSession(s.session_id)} aria-label="Confirm remove this game" style={{
                        minHeight: 48, padding: '0 14px', borderRadius: 8, border: '1px solid #c0392b', cursor: 'pointer',
                        background: '#c0392b', color: '#fff', fontSize: 13, fontWeight: 600, whiteSpace: 'nowrap',
                      }}>{abandonBusy ? '…' : 'Remove'}</button>
                      <button type="button" disabled={abandonBusy} onClick={() => setConfirmAbandon(null)} aria-label="Keep this game" style={{
                        minHeight: 48, padding: '0 12px', borderRadius: 8, border: '1px solid var(--border2)', cursor: 'pointer',
                        background: 'var(--bg3)', color: 'var(--text)', fontSize: 13,
                      }}>Keep</button>
                    </div>
                  ) : (
                    <button type="button" onClick={() => setConfirmAbandon(s.session_id)} title="Abandon this game" aria-label={`Abandon game: ${s.team_name || 'Us'} vs ${s.opponent}`} style={{
                      width: 48, flexShrink: 0, display: 'flex', alignItems: 'center', justifyContent: 'center', minHeight: 48,
                      borderRadius: 8, border: '1px solid var(--border2)', background: 'var(--bg3)', color: 'var(--text3)', cursor: 'pointer', fontSize: 18, lineHeight: 1,
                    }}>✕</button>
                  )}
                </div>
              ))}
            </div>
          </div>
        )}

        {access !== false && (<>
        <div style={card}>
          <div style={section}>Sport</div>
          <Chips options={(lockedSports.length ? LIVE_SPORTS.filter(s => lockedSports.includes(s)) : LIVE_SPORTS).map(s => ({ value: s, label: `${SPORT_META[s].emoji} ${SPORT_META[s].label}` }))} value={sport} onChange={v => setSport(v as Sport)} />
        </div>

        <div style={card}>
          <div style={section}>Matchup</div>
          <div style={{ display: 'grid', gap: 12 }}>
            <div><span style={lbl}>Your team</span><input style={input} value={teamName} onChange={e => setTeamName(e.target.value)} placeholder="e.g. Tanner Rattlers" /></div>
            <div><span style={lbl}>Opponent</span><input style={input} value={opponent} onChange={e => setOpponent(e.target.value)} placeholder="e.g. Athens Golden Eagles" /></div>
            <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 12 }}>
              <div><span style={lbl}>Date</span><input type="date" style={input} value={gameDate} onChange={e => setGameDate(e.target.value)} /></div>
              <div><span style={lbl}>Location</span><input style={input} value={location} onChange={e => setLocation(e.target.value)} placeholder="Stadium / city" /></div>
            </div>
            <div><span style={lbl}>Home / Away</span><Chips options={[{ value: 'home', label: 'Home' }, { value: 'away', label: 'Away' }]} value={homeAway} onChange={setHomeAway} /></div>
            <div><span style={lbl}>Game type</span><Chips options={GAME_TYPES} value={gameType} onChange={setGameType} /></div>
          </div>
        </div>

        {isFootball && (
          <div style={card}>
            <div style={section}>Field & Terminology</div>
            <div style={{ display: 'grid', gap: 12 }}>
              <div><span style={lbl}>Weather (select all that apply)</span><MultiChips options={WEATHER.map(w => ({ value: w, label: w }))} values={weather} onToggle={v => setWeather(w => toggleIn(w, v))} /></div>
              <div><span style={lbl}>Field surface</span><Chips options={SURFACES.map(s => ({ value: s, label: s }))} value={surface} onChange={setSurface} /></div>
              <div><span style={lbl}>Run gap / hole terminology (select all that apply)</span>
                <MultiChips options={TERM_SYSTEMS.map(t => ({ value: t.value, label: t.label }))} values={termSystems} onToggle={v => setTermSystems(s => toggleIn(s, v as TermSystem))} />
              </div>
              <div><span style={lbl}>Custom routes (comma separated)</span><input style={input} value={customRoutes} onChange={e => setCustomRoutes(e.target.value)} placeholder="Sluggo, Smash, Dagger" /></div>
              {sport === 'flag_football' && (
                <div><span style={lbl}>League format</span><Chips options={LEAGUE_FORMATS.map(f => ({ value: f, label: f }))} value={leagueFormat} onChange={setLeagueFormat} /></div>
              )}
            </div>
          </div>
        )}

        {sport === 'basketball' && (
          <div style={card}>
            <div style={section}>Game format</div>
            <div><span style={lbl}>Format</span>
              <Chips
                options={[
                  { value: 'quarters_4', label: '4 quarters — two shots on the 5th team foul, resets each quarter' },
                  { value: 'halves_2', label: '2 halves — 1-and-1 on the 7th team foul, two shots on the 10th, resets each half' },
                ]}
                value={bbFormat}
                onChange={setBbFormat}
              />
            </div>
            <p style={{ color: 'var(--text3)', fontSize: 12, margin: '10px 0 0' }}>
              Sets the bonus and period rules by game structure. Four quarters: two free throws on
              the opponent&apos;s 5th team foul, reset every quarter (no 1-and-1). Two halves: a
              1-and-1 on the 7th team foul and two shots on the 10th, reset each half.
            </p>
            <div style={{ display: 'flex', gap: 10, alignItems: 'flex-start', background: 'var(--bg3)', border: '1px solid var(--border2)', borderRadius: 10, padding: '10px 12px', marginTop: 14 }}>
              <Headphones size={16} style={{ color: 'var(--gold)', flexShrink: 0, marginTop: 1 }} />
              <p style={{ color: 'var(--text2)', fontSize: 12, margin: 0, lineHeight: 1.5 }}>
                <b>Tracking by voice?</b> Gyms are loud — wear <b>earbuds or a noise-canceling headset</b> with
                a mic so the tracker hears you over the crowd. Tap the mic, say the whole play, then tap
                again to stop; the confirmation chip shows the full read before it logs. Voice is optional — tapping always works.
              </p>
            </div>
            <div style={{ background: 'var(--bg3)', border: '1px solid var(--border2)', borderRadius: 10, padding: '12px 14px', marginTop: 10 }}>
              <VoiceHowTo />
            </div>
          </div>
        )}

        <div style={card}>
          <div style={section}>Rosters (optional)</div>
          <p style={{ color: 'var(--text3)', fontSize: 12, marginTop: -4, marginBottom: 12 }}>
            One player per line, <code>jersey name</code> (e.g. <code>12 Smith</code>). New jerseys you tap during the game are saved automatically.
          </p>
          <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 12 }}>
            <div><span style={lbl}>Our roster</span><textarea style={{ ...input, minHeight: 100, resize: 'vertical', fontFamily: 'monospace' }} value={ourRoster} onChange={e => setOurRoster(e.target.value)} placeholder={'7 Johnson\n12 Smith'} /></div>
            <div><span style={lbl}>Opponent roster</span><textarea style={{ ...input, minHeight: 100, resize: 'vertical', fontFamily: 'monospace' }} value={oppRoster} onChange={e => setOppRoster(e.target.value)} placeholder={'32 Davis\n11 Lee'} /></div>
          </div>
        </div>

        <button onClick={start} disabled={busy} style={{
          width: '100%', minHeight: 52, borderRadius: 10, border: 'none', cursor: 'pointer',
          background: 'var(--gold)', color: '#1c1c1c', fontSize: 16, fontWeight: 800,
          display: 'inline-flex', alignItems: 'center', justifyContent: 'center', gap: 8,
        }}>
          {busy ? <Loader2 size={18} className="animate-spin" /> : <Zap size={18} />} Start Logging
        </button>
        </>)}

        <div style={{ marginTop: 18, textAlign: 'center' }}>
          <Link href="/dashboard" style={{ fontSize: 13, color: 'var(--text3)', display: 'inline-flex', alignItems: 'center', minHeight: 44, padding: '0 12px' }}>← back to dashboard</Link>
        </div>
      </div>
    </div>
  )
}
