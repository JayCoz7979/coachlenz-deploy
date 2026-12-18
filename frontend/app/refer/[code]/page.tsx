import Link from 'next/link'

export default function ReferPage({ params }: { params: { code: string } }) {
  return (
    <div className="min-h-screen flex items-center justify-center" style={{ background: 'var(--bg)' }}>
      <div className="text-center max-w-md">
        <h1 className="text-3xl font-bold text-brand-400 mb-4">You're Invited to CoachLenz</h1>
        <p className="mb-8" style={{ color: 'var(--text2)' }}>AI-powered sports tendency intelligence for coaches. Start your 14-day free trial.</p>
        <Link href={`/onboarding?ref=${params.code}`} className="btn-primary text-lg px-8 py-3 inline-block">Start Free Trial</Link>
        <p className="text-sm mt-4" style={{ color: 'var(--text3)' }}>Already have an account? <Link href="/login" className="text-brand-400 hover:underline">Sign in</Link></p>
        <p className="text-xs mt-8" style={{ color: 'var(--text3)' }}>Powered by <a href="https://cosbyaisolutions.com" className="text-brand-500 hover:underline">Cosby AI Solutions</a></p>
      </div>
    </div>
  )
}
