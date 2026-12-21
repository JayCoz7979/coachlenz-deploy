'use client'
/**
 * Two-person mode — join a live game from a second device (Phase 2, PR B).
 *
 * The primary device shows a short JOIN CODE. The assistant opens this screen, types the
 * code, picks a role (Confirm, or Split one side), and lands in the SAME live logger as the
 * primary with ?role= set. No new game, no new state machine — just a second seat at the
 * one server-authoritative play log. Mobile-first; CoachLenz tokens only.
 */
import { useEffect, useState, type CSSProperties } from 'react'
import { useRouter } from 'next/navigation'
import Link from 'next/link'
import { useAuth } from '@/lib/auth'
import api from '@/lib/api'
import { paywallFromError } from '@/components/live/logic'
import { codeFromQuery } from '@/components/live/joinLink'
import LiveTrackerPaywall from '@/components/live/Paywall'
import { Zap, Loader2, Users } from 'lucide-react'

const wrap: CSSProperties = { maxWidth: 520, margin: '0 auto', padding: '24px 16px 60px' }
const lbl: CSSProperties = { fontSize: 11, color: 'var(--text3)', fontWeight: 700, letterSpacing: '0.06em', marginBottom: 8, display: 'block', textTransform: 'uppercase' }
const card: CSSProperties = { background: 'var(--bg2)', border: '1px solid var(--border)', borderRadius: 12, padding: 18, marginBottom: 14 }

const ROLES: { value: string; label: string; help: string }[] = [
  { value: 'confirm', label: 'Confirm plays', help: 'You see each play the first phone logs and tap Confirm or Flag.' },
  { value: 'split_offense', label: 'Split — I log our offense', help: 'You log our offensive possessions; the first phone logs defense.' },
  { value: 'split_defense', label: 'Split — I log our defense', help: 'You log our defensive possessions; the first phone logs offense.' },
]

export default function JoinPage() {
  const { user, isLoading, fetchMe } = useAuth()
  const router = useRouter()
  const [code, setCode] = useState('')
  const [role, setRole] = useState('confirm')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [locked, setLocked] = useState<string | null>(null)

  useEffect(() => { fetchMe() }, [])
  useEffect(() => { if (!isLoading && !user) router.push('/login') }, [isLoading, user])
  // Prefill the code when the join page is opened from the primary screen's QR (?code=…),
  // sanitized exactly like manual typing. No code in the URL leaves the manual flow untouched;
  // the user still picks a role and taps Join, and a non-matching code hits today's wrong-code path.
  useEffect(() => {
    const c = codeFromQuery(typeof window !== 'undefined' ? window.location.search : '')
    if (c) setCode(c)
  }, [])

  const submit = async () => {
    const c = code.trim().toUpperCase()
    if (c.length < 4) { setError('Enter the join code shown on the first phone.'); return }
    setBusy(true); setError('')
    try {
      const r = await api.post('/live/join', { code: c, role })
      router.push(`/live/${r.data.session_id}?role=${encodeURIComponent(r.data.role)}`)
    } catch (e: any) {
      const pw = paywallFromError(e)
      if (pw) { setLocked(pw.message); setBusy(false); return }
      setError(e?.response?.data?.detail || 'That code did not match a live game.')
      setBusy(false)
    }
  }

  if (isLoading || !user) {
    return <div style={{ minHeight: '100vh', background: 'var(--bg)', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
      <Loader2 className="animate-spin" style={{ color: 'var(--gold)' }} />
    </div>
  }

  return (
    <div style={{ minHeight: '100vh', background: 'var(--bg)', color: 'var(--text)' }}>
      <div style={wrap}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 18 }}>
          <Zap size={20} style={{ color: 'var(--gold)' }} />
          <h1 style={{ fontSize: 20, fontWeight: 900, margin: 0 }}>Join a live game</h1>
        </div>

        {locked !== null ? (
          <LiveTrackerPaywall message={locked || undefined} />
        ) : (
          <>
            <div style={card}>
              <label>
                <span style={lbl}>Join code</span>
                <input
                  data-testid="join-code"
                  autoFocus
                  value={code}
                  onChange={e => setCode(e.target.value.toUpperCase().replace(/[^A-Z0-9]/g, '').slice(0, 8))}
                  placeholder="e.g. 7KQ3MP"
                  inputMode="text"
                  autoCapitalize="characters"
                  style={{
                    width: '100%', background: 'var(--bg3)', border: '1px solid var(--border2)', borderRadius: 10,
                    color: 'var(--text)', padding: '14px 12px', fontSize: 28, fontWeight: 800, letterSpacing: '0.18em',
                    textAlign: 'center', minHeight: 56,
                  }}
                />
              </label>
              <p style={{ fontSize: 12, color: 'var(--text3)', margin: '10px 2px 0' }}>
                Shown on the first phone under “Invite second device”.
              </p>
            </div>

            <div style={card}>
              <span style={lbl}>Your role</span>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                {ROLES.map(r => {
                  const on = role === r.value
                  return (
                    <button key={r.value} data-testid={`join-role-${r.value}`} type="button" onClick={() => setRole(r.value)} style={{
                      textAlign: 'left', padding: '12px 14px', borderRadius: 10, cursor: 'pointer',
                      border: '1px solid ' + (on ? 'var(--gold)' : 'var(--border2)'),
                      background: on ? 'rgba(201,168,76,0.16)' : 'var(--bg3)', color: on ? 'var(--gold)' : 'var(--text2)',
                      minHeight: 44,
                    }}>
                      <div style={{ fontSize: 15, fontWeight: 800 }}>{r.label}</div>
                      <div style={{ fontSize: 12, color: on ? 'var(--gold)' : 'var(--text3)', marginTop: 3 }}>{r.help}</div>
                    </button>
                  )
                })}
              </div>
            </div>

            {error && <div style={{ background: 'var(--redl)', color: 'var(--red)', borderRadius: 8, padding: '10px 14px', marginBottom: 12, fontSize: 13 }}>{error}</div>}

            <button data-testid="join-submit" onClick={submit} disabled={busy} style={{
              width: '100%', minHeight: 56, borderRadius: 12, border: 'none', cursor: 'pointer',
              background: 'var(--gold)', color: '#1c1c1c', fontSize: 17, fontWeight: 800,
              display: 'inline-flex', alignItems: 'center', justifyContent: 'center', gap: 8, opacity: busy ? 0.6 : 1,
            }}>
              {busy ? <Loader2 size={18} className="animate-spin" /> : <Users size={18} />} Join game
            </button>
          </>
        )}

        <div style={{ textAlign: 'center', marginTop: 14 }}>
          <Link href="/live" style={{ fontSize: 13, color: 'var(--text3)', display: 'inline-flex', alignItems: 'center', minHeight: 44, padding: '0 12px' }}>← games</Link>
        </div>
      </div>
    </div>
  )
}
