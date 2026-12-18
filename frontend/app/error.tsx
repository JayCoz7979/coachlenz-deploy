'use client'
export default function Error({ error, reset }: { error: Error; reset: () => void }) {
  return (
    <div className="min-h-screen flex items-center justify-center" style={{ background: 'var(--bg)' }}>
      <div className="text-center">
        <h2 className="text-2xl font-bold mb-4">Something went wrong</h2>
        <p className="mb-8" style={{ color: 'var(--text2)' }}>{error.message}</p>
        <button onClick={reset} className="btn-primary">Try again</button>
      </div>
      <footer className="fixed bottom-4 w-full text-center text-sm" style={{ color: 'var(--text3)' }}>
        Powered by <a href="https://cosbyaisolutions.com" className="text-brand-400 hover:underline" target="_blank" rel="noopener noreferrer">Cosby AI Solutions</a>
      </footer>
    </div>
  )
}
