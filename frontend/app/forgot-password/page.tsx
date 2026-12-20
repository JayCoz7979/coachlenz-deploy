'use client'
import { useState } from 'react'
import Link from 'next/link'
import api from '@/lib/api'

export default function ForgotPasswordPage() {
  const [email, setEmail] = useState('')
  const [sent, setSent] = useState(false)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault()
    setLoading(true)
    setError('')
    try {
      await api.post('/auth/forgot-password', { email })
      setSent(true)
    } catch (err: any) {
      setError(err.response?.data?.detail || 'Something went wrong. Try again.')
    } finally {
      setLoading(false)
    }
  }

  return (
    <div className="min-h-screen flex items-center justify-center" style={{ background: 'var(--bg)' }}>
      <div className="w-full max-w-md">
        <div className="text-center mb-8">
          <img src="/coachlenz-logo.png" alt="CoachLenz" className="mx-auto h-auto" style={{ maxWidth: 280 }} />
          <p className="mt-2" style={{ color: 'var(--text2)' }}>Reset your password</p>
        </div>
        {sent ? (
          <div className="card space-y-4 text-center">
            <div className="text-brand-400 text-lg font-semibold">Check your email</div>
            <p className="text-sm" style={{ color: 'var(--text2)' }}>
              If an account exists for <span style={{ color: 'var(--text)' }}>{email}</span>, we&apos;ve sent a
              reset link. It expires in 1 hour and can be used once.
            </p>
            <Link href="/login" className="btn-primary w-full inline-block">Back to Sign In</Link>
          </div>
        ) : (
          <form onSubmit={handleSubmit} className="card space-y-4">
            {error && <div className="text-sm rounded p-3" style={{ color: 'var(--error)', background: 'var(--error-bg)' }}>{error}</div>}
            <p className="text-sm" style={{ color: 'var(--text2)' }}>Enter your account email and we&apos;ll send you a reset link.</p>
            <div>
              <label className="label">Email</label>
              <input type="email" className="input" value={email} onChange={e => setEmail(e.target.value)} required />
            </div>
            <button type="submit" disabled={loading} className="btn-primary w-full">
              {loading ? 'Sending...' : 'Send Reset Link'}
            </button>
            <p className="text-center text-sm" style={{ color: 'var(--text2)' }}>
              Remembered it? <Link href="/login" className="text-brand-400 hover:underline">Back to Sign In</Link>
            </p>
          </form>
        )}
        <p className="text-center text-xs mt-6" style={{ color: 'var(--text3)' }}>
          Powered by <a href="https://cosbyaisolutions.com" className="text-brand-500 hover:underline" target="_blank" rel="noopener noreferrer">Cosby AI Solutions</a>
        </p>
      </div>
    </div>
  )
}
