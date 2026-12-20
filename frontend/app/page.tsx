'use client'
import { useEffect, useState } from 'react'
import Link from 'next/link'
import IntroOverlay from '@/components/IntroOverlay'
import { track } from '@/lib/funnel'
import api from '@/lib/api'
import logo from '../public/coachlenz-logo.png'

const OBJECTIONS: { q: string; a: string }[] = [
  {
    q: "How much does it cost to try?",
    a: "Nothing to start. Your first 14 days are free and no credit card is required to begin.",
  },
  {
    q: "Will it work on the film I already have?",
    a: "Yes. Upload the game film you already record. CoachLenz breaks it down, you do not change how you film.",
  },
  {
    q: "Is my team's data safe?",
    a: "Your film and roster stay yours. CoachLenz is built to COPPA and FERPA standards for student-athlete data, and you can cancel any time.",
  },
  {
    q: "How long until I see something useful?",
    a: "Your first breakdown comes back in minutes, not the hours it takes by hand.",
  },
]

export default function Home() {
  const [email, setEmail] = useState('')
  const [leadSent, setLeadSent] = useState(false)

  useEffect(() => { track('landing_view') }, [])

  async function submitLead(e: React.FormEvent) {
    e.preventDefault()
    if (!email.trim()) return
    setLeadSent(true) // optimistic; capture is best-effort
    try { await api.post('/leads', { email: email.trim(), source: 'landing' }) } catch { /* noop */ }
  }

  return (
    <div className="min-h-screen flex flex-col" style={{ background: 'var(--bg)' }}>
      <IntroOverlay />
      <header className="border-b px-6 sm:px-8 py-4 flex items-center justify-between" style={{ borderColor: 'var(--border)' }}>
        <img src={logo.src} alt="CoachLenz" style={{ height: 30, width: 'auto' }} />
        <nav className="flex items-center gap-5">
          {/* Secondary link only. The primary action stays the "Start your free trial" CTA below. */}
          <Link href="/book" className="text-sm hover:underline" style={{ color: 'var(--text2)' }}>Book a Free Strategy Call</Link>
          <Link href="/login" className="text-sm hover:underline" style={{ color: 'var(--text2)' }}>Sign in</Link>
        </nav>
      </header>

      <main className="flex-1">
        {/* Hero: lead with the pain, one primary action. */}
        <section className="flex flex-col items-center justify-center text-center px-6 sm:px-8 pt-20 pb-16">
          <div className="max-w-3xl">
            <h1 className="text-4xl sm:text-5xl font-bold mb-6 bg-gradient-to-r from-brand-400 to-purple-400 bg-clip-text text-transparent">
              You lose hours breaking down film and still miss what matters
            </h1>
            <p className="text-lg sm:text-xl mb-10" style={{ color: 'var(--text2)' }}>
              CoachLenz watches your game film for you and finds the tendencies, so you
              walk into every game plan with the reads instead of the busywork.
            </p>
            <Link
              href="/onboarding"
              onClick={() => track('cta_click', { cta: 'hero' })}
              className="btn-primary text-lg px-8 py-3 inline-block"
            >
              Start your free trial
            </Link>
            <p className="text-sm mt-4" style={{ color: 'var(--text3)' }}>
              14 days free. No credit card to start. Cancel any time.
            </p>
          </div>
        </section>

        {/* Value against the real cost: your evenings. */}
        <section className="px-6 sm:px-8 pb-16">
          <div className="max-w-3xl mx-auto card text-center">
            <p className="text-lg" style={{ color: 'var(--text2)' }}>
              Breaking down one game by hand costs you a full evening. CoachLenz does it
              while you sleep, so the hours go back to coaching your team.
            </p>
          </div>
        </section>

        {/* Honest objection handling. No invented proof. */}
        <section className="px-6 sm:px-8 pb-16">
          <div className="max-w-4xl mx-auto">
            <h2 className="text-2xl font-bold text-center mb-8">Straight answers before you start</h2>
            <div className="grid gap-4 sm:grid-cols-2">
              {OBJECTIONS.map((o) => (
                <div key={o.q} className="card">
                  <div className="font-medium mb-1" style={{ color: 'var(--text)' }}>{o.q}</div>
                  <div className="text-sm" style={{ color: 'var(--text2)' }}>{o.a}</div>
                </div>
              ))}
            </div>
          </div>
        </section>

        {/* One more shot at the primary action. */}
        <section className="px-6 sm:px-8 pb-16 text-center">
          <Link
            href="/onboarding"
            onClick={() => track('cta_click', { cta: 'footer' })}
            className="btn-primary text-lg px-8 py-3 inline-block"
          >
            Start your free trial
          </Link>
        </section>

        {/* Lead capture for visitors who are not ready to sign up yet. */}
        <section className="px-6 sm:px-8 pb-20">
          <div className="max-w-xl mx-auto card text-center">
            {leadSent ? (
              <p style={{ color: 'var(--text2)' }}>Thanks. We will keep you posted.</p>
            ) : (
              <>
                <div className="font-medium mb-1" style={{ color: 'var(--text)' }}>Not ready to start?</div>
                <p className="text-sm mb-4" style={{ color: 'var(--text2)' }}>
                  Leave your email and we will send you updates as CoachLenz grows.
                </p>
                <form onSubmit={submitLead} className="flex flex-col sm:flex-row gap-3 justify-center">
                  <input
                    type="email"
                    required
                    value={email}
                    onChange={(e) => setEmail(e.target.value)}
                    placeholder="you@yourschool.org"
                    className="input flex-1"
                  />
                  <button type="submit" className="btn-secondary">Keep me posted</button>
                </form>
              </>
            )}
          </div>
        </section>
      </main>

      <footer className="border-t px-8 py-4 text-center text-sm" style={{ borderColor: 'var(--border)', color: 'var(--text3)' }}>
        Powered by <a href="https://cosbyaisolutions.com" className="text-brand-400 hover:underline" target="_blank" rel="noopener noreferrer">Cosby AI Solutions</a>
      </footer>
    </div>
  )
}
