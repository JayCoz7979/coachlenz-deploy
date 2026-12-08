'use client'
import { useEffect, useState, useRef } from 'react'
import Sidebar from '@/components/layout/Sidebar'
import { useAuth } from '@/lib/auth'
import api from '@/lib/api'
import { useRouter, useSearchParams } from 'next/navigation'
import { Suspense } from 'react'

import { SPORTS } from '@/lib/sports'

const SOURCE_LABELS: Record<string, string> = {
  youtube: 'YouTube',
  hudl: 'Hudl',
  nfhs: 'NFHS Network',
  vimeo: 'Vimeo',
  google_drive: 'Google Drive',
  dropbox: 'Dropbox',
  facebook: 'Facebook',
  generic: 'Video URL',
}

function detectSource(url: string): string {
  if (/youtube\.com|youtu\.be/i.test(url)) return 'youtube'
  if (/hudl\.com/i.test(url)) return 'hudl'
  if (/nfhsnetwork\.com/i.test(url)) return 'nfhs'
  if (/vimeo\.com/i.test(url)) return 'vimeo'
  if (/drive\.google\.com/i.test(url)) return 'google_drive'
  if (/dropbox\.com/i.test(url)) return 'dropbox'
  if (/facebook\.com|fb\.watch/i.test(url)) return 'facebook'
  return 'generic'
}

// Authoritative link classification comes from the server (POST /ingest/check-url)
// so the "no Hudl account needed" badge can never promise something the ingest
// worker won't actually do. detectSource above is only for the instant label.
type LinkCheck = {
  source_type: string
  label: string
  status: 'no_login' | 'public_ok' | 'invalid'
  hudl_direct: boolean
  message: string
}

type Tab = 'upload' | 'url'

function UploadPageInner() {
  const { user, isLoading, fetchMe } = useAuth()
  const router = useRouter()
  const searchParams = useSearchParams()
  const [tab, setTab] = useState<Tab>(searchParams.get('tab') === 'url' ? 'url' : 'upload')
  const [teams, setTeams] = useState<any[]>([])
  // The sport(s) this org locked at onboarding. Defaults the Sport field and limits
  // the options — otherwise the field defaults to football and a basketball/flag
  // coach's first import 403s on the sport-lock check.
  const [lockedSports, setLockedSports] = useState<string[]>([])
  const [form, setForm] = useState({ title: '', sport: 'football', team_id: '', opponent: '', game_date: '', is_home: '', scout_jersey: '', opponent_jersey: '' })
  const set = (k: string) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => setForm(f => ({ ...f, [k]: e.target.value }))

  const [file, setFile] = useState<File | null>(null)
  const [uploading, setUploading] = useState(false)
  const [progress, setProgress] = useState(0)

  const [videoUrl, setVideoUrl] = useState('')
  const [importing, setImporting] = useState(false)
  const [importJobId, setImportJobId] = useState<string | null>(null)
  const [importStatus, setImportStatus] = useState<string>('')
  const [linkCheck, setLinkCheck] = useState<LinkCheck | null>(null)
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null)
  // Stranded-spinner guard: if an import runs far past the usual 1-5 min, or the status
  // endpoint keeps failing, stop the spinner and reassure (the import may still finish
  // server-side) instead of spinning forever.
  const [importStalled, setImportStalled] = useState(false)
  const pollStartRef = useRef(0)
  const pollErrRef = useRef(0)

  const [error, setError] = useState('')
  // Set when the backend requires the one-time student-data (COPPA/FERPA) attestation
  // before minors' film can be imported/uploaded. `retry` re-runs the blocked action.
  const [consent, setConsent] = useState<{ attestation: string; retry: () => Promise<void> } | null>(null)

  // Route an action error: a student-consent 403 opens the attestation panel (with a
  // retry of the blocked upload/import); anything else shows the message.
  function onActionError(e: any, fallback: string, retry: () => Promise<void>) {
    const d = e?.response?.data?.detail
    if (e?.response?.status === 403 && d && typeof d === 'object' && d.code === 'student_consent_required') {
      setConsent({ attestation: d.attestation, retry })
      return
    }
    setError(typeof d === 'string' ? d : fallback)
  }

  async function attestConsent() {
    setError('')
    try {
      await api.post('/legal/student-consent')
      const retry = consent?.retry
      setConsent(null)
      if (retry) await retry()
    } catch (e: any) {
      const d = e?.response?.data?.detail
      setError(typeof d === 'string' ? d
        : 'Only a head coach or owner can confirm student-data consent. Ask them to confirm it, then try again.')
    }
  }

  useEffect(() => { fetchMe() }, [])
  useEffect(() => { if (!isLoading && !user) router.push('/login') }, [isLoading, user])
  useEffect(() => { if (user) api.get('/teams').then(r => setTeams(r.data)) }, [user])
  // Default + limit the Sport field to the org's locked sport(s).
  useEffect(() => {
    if (!user) return
    api.get('/onboarding/status').then(r => {
      const chosen: string[] = r.data?.chosen_sports || []
      if (chosen.length) { setLockedSports(chosen); setForm(f => ({ ...f, sport: chosen[0] })) }
    }).catch(() => {})
  }, [user])

  useEffect(() => {
    if (!importJobId) return
    pollStartRef.current = Date.now()
    pollErrRef.current = 0
    setImportStalled(false)
    const STALL_MS = 7 * 60 * 1000   // imports usually finish in 1-5 min
    const MAX_POLL_ERRORS = 6        // ~18s of consecutive status-check failures
    pollRef.current = setInterval(async () => {
      // Give up the SPINNER (not the import) if it has run far past normal, or the
      // status endpoint keeps erroring. The import may still finish server-side, so
      // we reassure and point to the library rather than claim failure.
      if (Date.now() - pollStartRef.current > STALL_MS || pollErrRef.current >= MAX_POLL_ERRORS) {
        clearInterval(pollRef.current!)
        setImporting(false)
        setImportStalled(true)
        return
      }
      try {
        const r = await api.get(`/ingest/job/${importJobId}`)
        pollErrRef.current = 0
        const s = r.data.status
        const statusMap: Record<string, string> = {
          queued: 'Queued — waiting for worker...',
          downloading: 'Downloading video...',
          processing: 'Processing & uploading...',
          done: 'Import complete!',
          error: `Failed: ${r.data.error_message || 'Unknown error'}`,
        }
        setImportStatus(statusMap[s] || s)
        if (s === 'done') {
          clearInterval(pollRef.current!)
          setImporting(false)
          setTimeout(() => router.push('/games'), 1500)
        } else if (s === 'error') {
          clearInterval(pollRef.current!)
          setImporting(false)
          setError(r.data.error_message || 'Import failed')
        }
      } catch { pollErrRef.current += 1 }
    }, 3000)
    return () => { if (pollRef.current) clearInterval(pollRef.current) }
  }, [importJobId])

  // Ask the server how this exact link will be treated (debounced). The badge is
  // driven ONLY by this authoritative answer, so it can't promise "no account
  // needed" on a link the worker would actually send down the login path.
  useEffect(() => {
    const u = videoUrl.trim()
    if (!u || !/^https?:\/\//i.test(u)) { setLinkCheck(null); return }
    let cancelled = false
    const t = setTimeout(async () => {
      try {
        const r = await api.post('/ingest/check-url', { url: u })
        if (!cancelled) setLinkCheck(r.data)
      } catch {
        if (!cancelled) setLinkCheck(null)
      }
    }, 400)
    return () => { cancelled = true; clearTimeout(t) }
  }, [videoUrl])

  // Read the video's duration client-side (hidden <video> + object URL) so the
  // backend has a reliable duration fallback for the detector even if the later
  // server-side ffprobe-over-R2 read fails (the #1 historical ingest fault).
  // Best-effort: resolves undefined on any error or after a short timeout so it
  // never blocks or fails the upload.
  function readVideoDuration(f: File): Promise<number | undefined> {
    return new Promise((resolve) => {
      try {
        const url = URL.createObjectURL(f)
        const v = document.createElement('video')
        let done = false
        const finish = (d?: number) => {
          if (done) return
          done = true
          try { URL.revokeObjectURL(url) } catch {}
          resolve(typeof d === 'number' && isFinite(d) && d > 0 ? d : undefined)
        }
        v.preload = 'metadata'
        v.onloadedmetadata = () => finish(v.duration)
        v.onerror = () => finish(undefined)
        setTimeout(() => finish(undefined), 8000)
        v.src = url
      } catch {
        resolve(undefined)
      }
    })
  }

  async function handleFileUpload(e?: React.FormEvent) {
    e?.preventDefault()
    if (!file) return
    setUploading(true)
    setError('')
    try {
      const duration_seconds = await readVideoDuration(file)
      const gameRes = await api.post('/games', {
        ...form,
        file_name: file.name,
        file_size_bytes: file.size,
        duration_seconds,
        team_id: form.team_id || undefined,
        is_home: form.is_home === '' ? undefined : form.is_home === 'true',
      })
      // Proxy upload through the backend (no browser->R2 PUT, so no R2 CORS needed).
      const fd = new FormData()
      fd.append('file', file)
      await api.post(`/upload/file?game_id=${gameRes.data.id}`, fd, {
        // Let axios set multipart/form-data WITH the boundary — do not set it manually.
        timeout: 0,
        maxContentLength: Infinity,
        maxBodyLength: Infinity,
        onUploadProgress: (ev) => setProgress(Math.round((ev.loaded / (ev.total || 1)) * 100)),
      })
      router.push('/games')
    } catch (err: any) {
      onActionError(err, 'Upload failed', () => handleFileUpload())
    } finally {
      setUploading(false)
    }
  }

  async function handleUrlImport(e?: React.FormEvent) {
    e?.preventDefault()
    if (!videoUrl.trim()) return
    setImporting(true)
    setError('')
    setImportStatus('Queuing import...')
    try {
      const res = await api.post('/ingest/url', {
        url: videoUrl.trim(),
        ...form,
        team_id: form.team_id || undefined,
        is_home: form.is_home === '' ? undefined : form.is_home === 'true',
      })
      setImportJobId(res.data.job_id)
      setImportStatus('Queued — waiting for worker...')
    } catch (err: any) {
      onActionError(err, 'Import failed to start', () => handleUrlImport())
      setImporting(false)
    }
  }

  const detectedSource = videoUrl ? detectSource(videoUrl) : null
  // hudlDirect is authoritative — it comes from the server classifier, not a guess.
  const hudlDirect = linkCheck?.hudl_direct ?? false

  return (
    <div className="flex h-screen overflow-hidden">
      <Sidebar />
      <main className="flex-1 overflow-y-auto p-8">
        <div className="max-w-2xl mx-auto">
          <div className="flex items-center gap-3 mb-6">
            <button onClick={() => router.back()} className="text-sm" style={{ color: 'var(--text2)' }}>← Back</button>
            <h2 className="text-2xl font-bold">Add Game Film</h2>
          </div>

          <div className="flex gap-1 mb-6 rounded-lg p-1" style={{ background: 'var(--bg3)' }}>
            <button
              onClick={() => { setTab('upload'); setError('') }}
              className={`flex-1 py-2 px-4 rounded-md text-sm font-medium transition-colors ${tab === 'upload' ? 'bg-brand-500 text-white' : ''}`}
              style={{ color: tab === 'upload' ? undefined : 'var(--text2)' }}
            >
              Upload File
            </button>
            <button
              onClick={() => { setTab('url'); setError('') }}
              className={`flex-1 py-2 px-4 rounded-md text-sm font-medium transition-colors ${tab === 'url' ? 'bg-brand-500 text-white' : ''}`}
              style={{ color: tab === 'url' ? undefined : 'var(--text2)' }}
            >
              Import from URL
            </button>
          </div>

          <div className="card space-y-4">
            {consent && (
              <div className="border border-brand-500/40 rounded-lg p-4 bg-brand-500/5 space-y-3">
                <h3 className="font-semibold text-sm text-brand-300">Confirm student-data consent</h3>
                <p className="text-xs" style={{ color: 'var(--text2)' }}>{consent.attestation}</p>
                <p className="text-xs" style={{ color: 'var(--text3)' }}>Game film contains minors' images and the AI reads jersey numbers, so we require this one-time confirmation before any film is imported or analyzed.</p>
                <div className="flex gap-2">
                  <button type="button" onClick={attestConsent} className="btn-primary" style={{ fontSize: 12, height: 34 }}>I confirm &amp; continue</button>
                  <button type="button" onClick={() => setConsent(null)} className="btn-secondary" style={{ fontSize: 12, height: 34 }}>Cancel</button>
                </div>
              </div>
            )}
            {error && tab === 'url' && hudlDirect && (
              <div className="text-sm bg-yellow-400/10 border border-yellow-400/30 rounded-lg p-3 space-y-1">
                <p className="text-yellow-300 font-medium">That Hudl download link didn't import.</p>
                <p style={{ color: 'var(--text2)' }}>Hudl download links expire quickly. Go back to the email or Hudl, generate a <span className="text-yellow-200">fresh download link</span>, and paste it again right away — no Hudl account needed.</p>
                <p style={{ color: 'var(--text2)' }}>Still stuck? Click the download in Hudl to save the video file, then use the <span style={{ color: 'var(--text)' }}>Upload File</span> tab.</p>
                <p className="text-xs mt-1" style={{ color: 'var(--text3)' }}>Details: {error}</p>
              </div>
            )}
            {error && tab === 'url' && !hudlDirect && /hudl|nfhs|capture/i.test(error + ' ' + videoUrl) && (
              <div className="text-sm bg-yellow-400/10 border border-yellow-400/30 rounded-lg p-3 space-y-1">
                <p className="text-yellow-300 font-medium">We couldn't pull that film automatically.</p>
                <p style={{ color: 'var(--text2)' }}>Public/shared links import directly, but this one looks like <span className="text-yellow-200">private or subscription film</span> that requires a login. Your login on your own device doesn't carry over to our server.</p>
                <p style={{ color: 'var(--text2)' }}>Fixes: connect your {/nfhsnetwork/i.test(videoUrl) ? 'NFHS Network' : 'Hudl'} login (contact your CoachLenz admin), or download the film from the source and use the <span style={{ color: 'var(--text)' }}>Upload File</span> tab — that always works.</p>
                <p className="text-xs mt-1" style={{ color: 'var(--text3)' }}>Details: {error}</p>
              </div>
            )}
            {error && tab === 'url' && !/hudl|nfhs|capture/i.test(error + ' ' + videoUrl) && (
              <div className="text-sm bg-yellow-400/10 border border-yellow-400/30 rounded-lg p-3 space-y-1">
                <p className="text-yellow-300 font-medium">We couldn't import from that link.</p>
                <p style={{ color: 'var(--text2)' }}>This is almost always the link itself — not CoachLenz. The most common cause is an <span className="text-yellow-200">expired or broken link</span>.</p>
                <p style={{ color: 'var(--text2)' }}>Please go back to the source (e.g. Hudl → Share), copy a <span style={{ color: 'var(--text)' }}>fresh link</span>, and paste it again.</p>
                <p className="text-xs mt-1" style={{ color: 'var(--text3)' }}>Details: {error}</p>
              </div>
            )}
            {error && tab !== 'url' && <div className="text-sm rounded p-3" style={{ color: 'var(--error)', background: 'var(--error-bg)' }}>{error}</div>}

            <div className="grid grid-cols-2 gap-4">
              <div className="col-span-2">
                <label className="label">Game Title</label>
                <input className="input" value={form.title} onChange={set('title')} required placeholder={form.sport === 'basketball' ? 'vs Lincoln — Jan 15' : 'vs Lincoln High — Week 5'} />
              </div>
              <div>
                <label className="label">Sport</label>
                <select className="input" value={form.sport} onChange={set('sport')}>
                  {(lockedSports.length ? lockedSports : SPORTS).map(s => <option key={s} value={s}>{s.replace(/_/g, ' ')}</option>)}
                </select>
              </div>
              <div>
                <label className="label">Team</label>
                <select className="input" value={form.team_id} onChange={set('team_id')}>
                  <option value="">Select team...</option>
                  {teams.map(t => <option key={t.id} value={t.id}>{t.name}</option>)}
                </select>
              </div>
              <div>
                <label className="label">Opponent</label>
                <input className="input" value={form.opponent} onChange={set('opponent')} placeholder="Lincoln High" />
              </div>
              <div>
                <label className="label">Game Date</label>
                <input type="date" className="input" value={form.game_date} onChange={set('game_date')} />
              </div>
              <div>
                <label className="label">Team you want the report on — their jersey</label>
                <input className="input" value={form.scout_jersey} onChange={set('scout_jersey')} placeholder="e.g. green jerseys" />
              </div>
              <div>
                <label className="label">The other team — their jersey</label>
                <input className="input" value={form.opponent_jersey} onChange={set('opponent_jersey')} placeholder="e.g. white jerseys" />
              </div>
            </div>
            <p className="text-xs" style={{ color: 'var(--text3)', marginTop: -4, marginBottom: 8 }}>
              Type each team's jersey color so the AI knows which team to break down. Ten seconds, and your report is about the right team. Strongly recommended.
            </p>

            {tab === 'upload' && (
              <form onSubmit={handleFileUpload} className="space-y-4">
                <div>
                  <label className="label">Game Film (Video File)</label>
                  <input type="file" accept="video/*" className="input" onChange={e => setFile(e.target.files?.[0] || null)} required />
                  <p className="text-xs mt-1" style={{ color: 'var(--text3)' }}>Max 20GB. MP4, MOV, AVI supported.</p>
                </div>
                {uploading && (
                  <div>
                    <div className="flex justify-between text-sm mb-1"><span>Uploading...</span><span>{progress}%</span></div>
                    <div className="w-full rounded-full h-2" style={{ background: 'var(--bg3)' }}>
                      <div className="bg-brand-500 h-2 rounded-full transition-all" style={{ width: `${progress}%` }} />
                    </div>
                  </div>
                )}
                <button type="submit" disabled={uploading || !file || !form.title} className="btn-primary w-full">
                  {uploading ? `Uploading ${progress}%...` : 'Upload Film'}
                </button>
              </form>
            )}

            {tab === 'url' && (
              <form onSubmit={handleUrlImport} className="space-y-4">
                <div>
                  <label className="label">Video URL</label>
                  <input
                    className="input"
                    type="url"
                    value={videoUrl}
                    onChange={e => setVideoUrl(e.target.value)}
                    placeholder="Paste YouTube, Hudl, Vimeo, Google Drive, or Dropbox link..."
                    required
                    disabled={importing}
                  />
                  {detectedSource && (
                    <p className="text-xs text-brand-400 mt-1">Detected: {linkCheck?.label || SOURCE_LABELS[detectedSource] || detectedSource}</p>
                  )}
                  {/* Authoritative, server-driven badge — matches exactly what the worker will do. */}
                  {linkCheck?.status === 'no_login' && (
                    <div className="mt-2 text-xs bg-green-500/10 border border-green-500/30 rounded-lg p-2.5" style={{ color: 'var(--text2)' }}>
                      <span className="text-green-400 font-medium">
                        {linkCheck.hudl_direct ? 'Hudl download link — no Hudl account needed.' : 'No account needed.'}
                      </span> {linkCheck.message}
                    </div>
                  )}
                  {linkCheck?.status === 'public_ok' && (
                    <div className="mt-2 text-xs bg-green-500/10 border border-green-500/30 rounded-lg p-2.5" style={{ color: 'var(--text2)' }}>
                      <span className="text-green-400 font-medium">{linkCheck.label} link detected.</span> {linkCheck.message}
                      {linkCheck.source_type === 'hudl' && (
                        <> <a href="/settings/connections" className="text-green-400 underline">Connect your Hudl account</a> to import private team film in one click.</>
                      )}
                    </div>
                  )}
                  {linkCheck?.status === 'invalid' && videoUrl.trim().length > 6 && (
                    <div className="mt-2 text-xs bg-yellow-400/10 border border-yellow-400/30 rounded-lg p-2.5 text-yellow-200">
                      {linkCheck.message}
                    </div>
                  )}
                  <div className="mt-2 flex flex-wrap gap-2">
                    {['YouTube', 'Hudl', 'Vimeo', 'Google Drive', 'Dropbox', 'Facebook'].map(s => (
                      <span key={s} className="text-xs px-2 py-0.5 rounded" style={{ background: 'var(--bg3)', color: 'var(--text2)' }}>{s}</span>
                    ))}
                  </div>

                  {/* Source guidance */}
                  <div className="mt-3 text-xs border rounded-lg p-3 space-y-1.5" style={{ color: 'var(--text2)', background: 'var(--bg3)', borderColor: 'var(--border)' }}>
                    <p><span className="font-medium" style={{ color: 'var(--text)' }}>Hudl:</span> Paste a Hudl share/watch link and we'll capture and import it automatically. Private team film: download from your Hudl coach account and use Upload File.</p>
                    <p><span className="font-medium" style={{ color: 'var(--text)' }}>Vimeo, Google Drive, Dropbox, direct video links:</span> paste the link and we'll import it.</p>
                    <p><span className="font-medium" style={{ color: 'var(--text)' }}>Tip:</span> Once imported, the film is copied into your CoachLenz library permanently — it stays yours even if the original link later changes.</p>
                  </div>

                  {/* No-account escape hatch — three ways in without your own Hudl login */}
                  <div className="mt-3 text-xs bg-brand-500/5 border border-brand-500/30 rounded-lg p-3 space-y-1.5">
                    <p className="text-brand-300 font-medium">No Hudl account? Three ways to get your film in:</p>
                    <p><span style={{ color: 'var(--text)' }}>1. Hudl "Download" link.</span> In Hudl, open the video → <span style={{ color: 'var(--text)' }}>Download</span>. Hudl emails you a download link — paste that here. It carries the file itself, so it imports with no login.</p>
                    <p><span style={{ color: 'var(--text)' }}>2. Upload the file.</span> Save the video to your phone or computer, then use the <span style={{ color: 'var(--text)' }}>Upload File</span> tab. Always works, any source.</p>
                    <p><span style={{ color: 'var(--text)' }}>3. Free hosts.</span> Put the film on Google Drive, Dropbox, YouTube (unlisted), or Vimeo, set sharing to "anyone with the link," and paste that link — no Hudl required.</p>
                  </div>
                </div>

                {importing && (
                  <div className="bg-brand-500/10 border border-brand-500/30 rounded-lg p-4">
                    <div className="flex items-center gap-3">
                      <div className="w-4 h-4 border-2 border-brand-400 border-t-transparent rounded-full animate-spin" />
                      <span className="text-sm text-brand-300">{importStatus}</span>
                    </div>
                    <p className="text-xs mt-2" style={{ color: 'var(--text3)' }}>You can leave this page — the import continues in the background.</p>
                  </div>
                )}

                {importStalled && (
                  <div className="bg-yellow-400/10 border border-yellow-400/30 rounded-lg p-4">
                    <p className="text-sm text-yellow-200 font-medium">This is taking longer than usual.</p>
                    <p className="text-xs mt-1" style={{ color: 'var(--text2)' }}>Your import is still running in the background. It will appear in your Film Library when it&apos;s ready — you don&apos;t need to wait on this page.</p>
                    <button type="button" onClick={() => router.push('/games')} className="btn-secondary mt-3" style={{ fontSize: 12 }}>
                      Go to Film Library
                    </button>
                  </div>
                )}

                {!importing && importStatus === 'Import complete!' && (
                  <div className="bg-green-500/10 border border-green-500/30 rounded-lg p-4 text-green-400 text-sm">
                    Import complete! Redirecting to your games...
                  </div>
                )}

                <button type="submit" disabled={importing || !videoUrl.trim() || !form.title} className="btn-primary w-full">
                  {importing ? 'Importing...' : 'Import Film'}
                </button>
              </form>
            )}
          </div>
        </div>
      </main>
    </div>
  )
}

export default function UploadPage() {
  return (
    <Suspense>
      <UploadPageInner />
    </Suspense>
  )
}
