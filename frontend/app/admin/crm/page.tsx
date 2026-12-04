'use client'
import { useEffect, useState } from 'react'
import Sidebar from '@/components/layout/Sidebar'
import { useAuth } from '@/lib/auth'
import api from '@/lib/api'
import { useRouter } from 'next/navigation'
import { Contact } from 'lucide-react'

// Read-only CoachLenz CRM for the platform admin. Same gate as the rest of /admin:
// the page redirects non-admins, and the API (/admin/crm) is the real lock.

type CrmContact = {
  name: string; email: string; role: string | null; sports: string[]; tags: string[]
  joined_date: string | null; source_lead_magnets: string[]; first_source: string | null
  status: string | null; welcome_status: 'sent' | 'failed' | 'not_sent'
  last_email_error: string | null; is_buyer: boolean
}
type CrmView = {
  configured: boolean; unavailable?: boolean; reason?: string
  counts?: {
    contacts_total: number; subscribed_total: number; buyers: number; referrers: number; influencers: number
    by_tag: Record<string, number>; by_lead_magnet: Record<string, number>
    by_welcome_status: { sent: number; failed: number; not_sent: number }
  }
  contacts?: CrmContact[]; contacts_shown?: number
  buyers?: Record<string, any>[]; referrals?: Record<string, any>[]; influencers?: Record<string, any>[]
}
type Tab = 'contacts' | 'buyers' | 'referrals' | 'influencers'

const WELCOME_LABEL = { sent: 'Sent', failed: 'Failed', not_sent: 'Not sent yet' } as const
const WELCOME_STYLE = { sent: 'text-brand-400', failed: 'text-red-400', not_sent: 'text-gray-400' } as const
const UNAVAILABLE_TEXT: Record<string, string> = {
  not_configured: 'The CRM feed is not connected to this app yet.',
  rejected_or_not_deployed: 'The CRM site did not accept the feed request (the feed is not live there yet, or the key does not match).',
  unreachable: 'Could not reach the CRM site.',
  upstream_error: 'The CRM site returned an error.',
  bad_response: 'The CRM site sent a response this page could not read.',
}

function cell(v: unknown): string {
  if (v === null || v === undefined) return ''
  if (Array.isArray(v)) return v.join(', ')
  if (typeof v === 'boolean') return v ? 'yes' : 'no'
  return String(v)
}

function Empty({ cols, text }: { cols: number; text: string }) {
  return <tr><td colSpan={cols} className="py-6 text-center text-gray-500">{text}</td></tr>
}

function GenericTable({ rows, cols, empty }: { rows: Record<string, any>[]; cols: string[]; empty: string }) {
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm">
        <thead><tr className="text-gray-400 border-b border-gray-800">{cols.map(c => <th key={c} className="text-left pb-3 pr-4 whitespace-nowrap">{c.replace(/_/g, ' ')}</th>)}</tr></thead>
        <tbody className="divide-y divide-gray-800">
          {rows.length === 0 && <Empty cols={cols.length} text={empty} />}
          {rows.map((r, i) => <tr key={i}>{cols.map(c => <td key={c} className="py-3 pr-4 align-top break-words max-w-xs">{cell(r[c])}</td>)}</tr>)}
        </tbody>
      </table>
    </div>
  )
}

export default function AdminCrmPage() {
  const { user, isLoading, fetchMe } = useAuth()
  const router = useRouter()
  const [view, setView] = useState<CrmView | null>(null)
  const [menus, setMenus] = useState<{ tags: string[]; magnets: string[] }>({ tags: [], magnets: [] })
  const [tab, setTab] = useState<Tab>('contacts')
  const [tag, setTag] = useState('')
  const [magnet, setMagnet] = useState('')
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)

  useEffect(() => { fetchMe() }, [])
  useEffect(() => {
    if (!isLoading && !user) { router.push('/login'); return }
    if (!isLoading && user && !user.organization.admin_level) router.push('/dashboard')
  }, [isLoading, user])

  function load() {
    setBusy(true); setErr('')
    api.get('/admin/crm', { params: { tag: tag || undefined, lead_magnet: magnet || undefined } })
      .then(r => {
        setView(r.data)
        if (!tag && !magnet && r.data.counts) {
          setMenus({ tags: Object.keys(r.data.counts.by_tag), magnets: Object.keys(r.data.counts.by_lead_magnet) })
        }
      })
      .catch(() => setErr('Could not load the CRM.'))
      .finally(() => setBusy(false))
  }
  useEffect(() => { if (user?.organization.admin_level) load() }, [user, tag, magnet])

  const c = view?.counts
  const contacts = view?.contacts || []
  const TABS: [Tab, string][] = [['contacts', 'Contacts'], ['buyers', 'Purchases and buyers'], ['referrals', 'Referrals'], ['influencers', 'Influencers']]

  return (
    <div className="flex h-screen overflow-hidden">
      <Sidebar />
      <main className="flex-1 overflow-y-auto p-8">
        <div className="max-w-6xl mx-auto">
          <h2 className="text-2xl font-bold mb-1 flex items-center gap-3"><Contact className="text-brand-400" /> CoachLenz CRM</h2>
          <p className="text-sm text-gray-400 mb-6">Read only. Admin only. Nothing here edits a contact or sends an email.</p>
          {err && <div className="mb-4 text-sm text-red-400 bg-red-500/10 border border-red-500/30 rounded-lg px-4 py-2">{err}</div>}
          {view && (!view.configured || view.unavailable) && (
            <div className="card text-sm text-gray-300">{UNAVAILABLE_TEXT[view.reason || ''] || 'The CRM is not available right now.'}</div>
          )}
          {view && view.configured && !view.unavailable && c && (
            <>
              <div className="grid grid-cols-2 md:grid-cols-5 gap-4 mb-6">
                <div className="card text-center"><div className="text-2xl font-bold">{c.contacts_total}</div><div className="text-sm text-gray-400">Contacts</div></div>
                <div className="card text-center"><div className="text-2xl font-bold">{c.subscribed_total}</div><div className="text-sm text-gray-400">Subscribed</div></div>
                <div className="card text-center"><div className="text-2xl font-bold">{c.buyers}</div><div className="text-sm text-gray-400">Buyers</div></div>
                <div className="card text-center"><div className="text-2xl font-bold">{c.referrers}</div><div className="text-sm text-gray-400">Referrers</div></div>
                <div className="card text-center"><div className="text-2xl font-bold">{c.influencers}</div><div className="text-sm text-gray-400">Influencers</div></div>
              </div>
              <div className="flex flex-wrap gap-x-6 gap-y-1 text-sm text-gray-400 mb-6">
                <span>Welcome email: {c.by_welcome_status.sent} sent, {c.by_welcome_status.failed} failed, {c.by_welcome_status.not_sent} not sent yet</span>
                {Object.entries(c.by_lead_magnet).map(([k, n]) => <span key={k}>{k.replace(/_/g, ' ')}: {n}</span>)}
              </div>
              <div className="flex flex-wrap gap-2 mb-6">
                {TABS.map(([k, label]) => (
                  <button key={k} onClick={() => setTab(k)} className={`px-4 py-2 rounded-lg text-sm font-medium transition-colors ${tab === k ? 'bg-brand-500 text-white' : 'bg-gray-800 text-gray-400 hover:text-gray-100'}`}>{label}</button>
                ))}
              </div>
              {tab === 'contacts' && (
                <>
                  <div className="flex flex-wrap items-center gap-3 mb-4 text-sm">
                    <label className="text-gray-400">Lead magnet
                      <select value={magnet} onChange={e => setMagnet(e.target.value)} className="ml-2 bg-gray-800 rounded-lg px-3 py-2">
                        <option value="">All</option>
                        {menus.magnets.map(m => <option key={m} value={m}>{m.replace(/_/g, ' ')}</option>)}
                      </select>
                    </label>
                    <label className="text-gray-400">Tag
                      <select value={tag} onChange={e => setTag(e.target.value)} className="ml-2 bg-gray-800 rounded-lg px-3 py-2">
                        <option value="">All</option>
                        {menus.tags.map(t => <option key={t} value={t}>{t}</option>)}
                      </select>
                    </label>
                    <span className="text-gray-500">{view.contacts_shown ?? contacts.length} shown{busy ? ' (loading)' : ''}</span>
                  </div>
                  <div className="overflow-x-auto">
                    <table className="w-full text-sm">
                      <thead><tr className="text-gray-400 border-b border-gray-800">
                        {['Name', 'Email', 'Role', 'Sports', 'Tags', 'Joined', 'Lead magnet', 'Welcome email', 'Last email error'].map(h => <th key={h} className="text-left pb-3 pr-4 whitespace-nowrap">{h}</th>)}
                      </tr></thead>
                      <tbody className="divide-y divide-gray-800">
                        {contacts.length === 0 && <Empty cols={9} text="No contacts match yet." />}
                        {contacts.map(r => (
                          <tr key={r.email}>
                            <td className="py-3 pr-4 align-top">{r.name}</td>
                            <td className="py-3 pr-4 align-top break-all">{r.email}</td>
                            <td className="py-3 pr-4 align-top">{(r.role || '').replace(/_/g, ' ')}</td>
                            <td className="py-3 pr-4 align-top">{r.sports.join(', ').replace(/_/g, ' ')}</td>
                            <td className="py-3 pr-4 align-top break-words max-w-xs">{r.tags.join(', ')}</td>
                            <td className="py-3 pr-4 align-top whitespace-nowrap">{r.joined_date}</td>
                            <td className="py-3 pr-4 align-top">{(r.source_lead_magnets.length ? r.source_lead_magnets : [r.first_source || '']).join(', ').replace(/_/g, ' ')}</td>
                            <td className={`py-3 pr-4 align-top ${WELCOME_STYLE[r.welcome_status]}`}>{WELCOME_LABEL[r.welcome_status]}</td>
                            <td className="py-3 pr-4 align-top break-words max-w-xs text-red-400">{r.last_email_error || ''}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </>
              )}
              {tab === 'buyers' && <GenericTable rows={view.buyers || []} cols={['email', 'first_name', 'purchases', 'total_cents', 'products', 'first_purchase_at', 'attributed_code']} empty="No purchases yet." />}
              {tab === 'referrals' && <GenericTable rows={view.referrals || []} cols={['email', 'first_name', 'code', 'referrals', 'qualified_referrals', 'points']} empty="No referrals yet." />}
              {tab === 'influencers' && <GenericTable rows={view.influencers || []} cols={['display_name', 'email', 'primary_platform', 'channel_url', 'audience_size', 'status', 'signups', 'buyers']} empty="No influencers yet." />}
            </>
          )}
        </div>
      </main>
    </div>
  )
}
