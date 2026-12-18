'use client'
/**
 * Halftime Loop — the plan-vs-first-half comparison sheet, phone-glanceable for the
 * bench at the break. Reads GET /live/{id}/halftime-loop (see
 * backend/routers/halftime_loop.py). Consumes only existing CoachLenz CSS tokens.
 *
 * States:
 *  - 403 live_tracker_payment_required  -> the $7 paywall card.
 *  - sheet.gated (no paid breakdown)     -> live blocks render, buckets show the upsell.
 *  - otherwise                            -> full comparison buckets + live blocks.
 *
 * The buckets show the LLM-phrased coach voice (sheet.phrasing) with the computed
 * sample counts; everything else is the deterministic numbers from the sheet.
 */
import { useEffect, useState, type CSSProperties } from 'react'
import { useParams } from 'next/navigation'
import Link from 'next/link'
import api from '@/lib/api'
import LiveTrackerPaywall from '@/components/live/Paywall'
import { paywallFromError } from '@/components/live/logic'
import { loadPlays, loadCfg } from '@/components/live/offline'
import { offlineHalftimeCard, type OfflineHalftimeCard } from '@/components/live/offlineHalftime'
import { Loader2, ArrowLeft, RefreshCw, TrendingUp, ShieldAlert, Target, Info, Mic, WifiOff } from 'lucide-react'

const card: CSSProperties = { background: 'var(--bg2)', border: '1px solid var(--border)', borderRadius: 12, padding: 14, marginBottom: 12 }
const lbl: CSSProperties = { fontSize: 11, color: 'var(--text3)', fontWeight: 700, letterSpacing: '0.05em', marginBottom: 8, display: 'block', textTransform: 'uppercase' }
const tileNum: CSSProperties = { fontSize: 24, fontWeight: 800, color: 'var(--text)', lineHeight: 1.1 }
const tileLbl: CSSProperties = { fontSize: 10.5, color: 'var(--text3)', fontWeight: 700, textTransform: 'uppercase', letterSpacing: '0.04em', marginTop: 2 }

type Sheet = any

function num(v: any): string { return v === null || v === undefined ? '—' : String(v) }
// Plain USD, always 2 decimals so a $0.00 game reads cleanly next to the $2.00 budget.
function usd(v: any): string { return '$' + (Number(v) || 0).toFixed(2) }

function Tile({ value, label }: { value: any; label: string }) {
  return (
    <div style={{ flex: 1, minWidth: 92, background: 'var(--bg3)', borderRadius: 10, padding: '10px 12px' }}>
      <div style={tileNum}>{num(value)}</div>
      <div style={tileLbl}>{label}</div>
    </div>
  )
}

function Bucket({ title, color, icon, lines, items, emptyNote }: {
  title: string; color: string; icon: React.ReactNode
  lines?: string[]; items?: any[]; emptyNote?: string
}) {
  const phrased = (lines && lines.length) ? lines : null
  const has = phrased ? phrased.length > 0 : (items && items.length > 0)
  return (
    <div style={card}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, fontWeight: 800, color, marginBottom: 10 }}>
        {icon} {title}
      </div>
      {has ? (
        <ul style={{ margin: 0, paddingLeft: 18, display: 'flex', flexDirection: 'column', gap: 8 }}>
          {(phrased || (items || []).map((i) => `${i.text}${i.sample ? ` (${i.sample} poss.)` : ''}${i.results_based ? ' [results-based]' : ''}`))
            .map((t: string, i: number) => (
              <li key={i} style={{ fontSize: 14, color: 'var(--text)', lineHeight: 1.45 }}>{t}</li>
            ))}
        </ul>
      ) : (
        <p style={{ fontSize: 13, color: 'var(--text3)', margin: 0 }}>{emptyNote || 'Nothing here yet.'}</p>
      )}
    </div>
  )
}

// Phase 3 item 5 — the deterministic on-device halftime card. Built only from the local
// play log (offlineHalftimeCard); no report endpoint, no breakdown pipeline, no LLM phrasing,
// and no voice-cost / tripwire line (those stay online-only and unchanged). The banner states
// it is the on-device view and the count of unsynced plays it includes.
function OfflineHalftime({ data, onRetry, refreshing }: { data: OfflineHalftimeCard; onRetry: () => void; refreshing: boolean }) {
  const plays = (n: number) => `${n} unsynced ${n === 1 ? 'play' : 'plays'}`
  return (
    <div>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 6 }}>
        <h1 style={{ fontSize: 22, fontWeight: 800, color: 'var(--text)', margin: 0 }}>Halftime — on-device</h1>
        <button onClick={onRetry} disabled={refreshing} aria-label="Refresh"
          style={{ display: 'inline-flex', alignItems: 'center', gap: 6, minHeight: 40, padding: '0 12px', borderRadius: 10, border: '1px solid var(--border2)', background: 'var(--bg3)', color: 'var(--text2)', fontWeight: 700, fontSize: 13, cursor: 'pointer', opacity: refreshing ? 0.6 : 1 }}>
          {refreshing ? <Loader2 size={14} className="animate-spin" /> : <RefreshCw size={14} />} Refresh
        </button>
      </div>

      <div data-testid="offline-halftime-banner" style={{ ...card, border: '1px solid var(--gold)', display: 'flex', alignItems: 'flex-start', gap: 10 }}>
        <WifiOff size={16} style={{ color: 'var(--gold)', flexShrink: 0, marginTop: 2 }} />
        <div style={{ fontSize: 13, color: 'var(--text2)', lineHeight: 1.5 }}>
          <b style={{ color: 'var(--text)' }}>Offline — on-device view; includes {plays(data.unsynced)}.</b>
          <div style={{ marginTop: 2 }}>The full plan comparison and phrasing sync when you reconnect.</div>
        </div>
      </div>

      <div style={card}>
        <span style={lbl}>Score</span>
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
          <Tile value={data.score.us} label="Us" />
          <Tile value={data.score.them} label="Them" />
          <Tile value={data.plays} label="Plays logged" />
        </div>
      </div>

      <div style={card}>
        <span style={lbl}>Possessions (first half)</span>
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
          <Tile value={data.possessions.ours} label="Ours" />
          <Tile value={data.possessions.theirs} label="Theirs" />
        </div>
      </div>

      <div style={card}>
        <span style={lbl}>Turnovers</span>
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
          <Tile value={data.turnovers.total} label="Total" />
          <Tile value={data.turnovers.live} label="Live-ball" />
          <Tile value={data.turnovers.dead} label="Dead-ball" />
        </div>
      </div>

      <div style={card}>
        <span style={lbl}>Our shot looks (by contest tag, not makes)</span>
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
          <Tile value={data.shotQuality.good} label="Good looks" />
          <Tile value={data.shotQuality.neutral} label="Neutral" />
          <Tile value={data.shotQuality.forced} label="Forced" />
        </div>
      </div>
    </div>
  )
}

export default function HalftimeLoopPage() {
  const sessionId = String(useParams().id)
  const [sheet, setSheet] = useState<Sheet | null>(null)
  const [cost, setCost] = useState<any>(null)
  // This game's voice spend, from GET /live/{id}/voice-cost (server-authoritative, summed
  // from each voice-logged play's metered extra_data). Advisory/display only.
  const [voiceCost, setVoiceCost] = useState<any>(null)
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(false)
  const [paywall, setPaywall] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  // Phase 3 item 5: the deterministic on-device card, shown only when the server loop can't
  // be reached (offline). Cleared on any successful load so the real sheet always wins.
  const [offline, setOffline] = useState<OfflineHalftimeCard | null>(null)

  async function load(refresh = false) {
    refresh ? setRefreshing(true) : setLoading(true)
    setError(null)
    try {
      const r = await api.get(`/live/${sessionId}/halftime-loop`, { params: refresh ? { refresh: true } : {} })
      setSheet(r.data.sheet)
      setCost(r.data.cost)
      setOffline(null)
      // Voice cost is a separate advisory endpoint; a failure here must never break the
      // sheet, so it loads independently and is simply absent if it cannot be read.
      api.get(`/live/${sessionId}/voice-cost`)
        .then(vr => setVoiceCost(vr.data))
        .catch(() => setVoiceCost(null))
    } catch (e: any) {
      const pw = paywallFromError(e)
      if (pw) setPaywall(pw.message)
      else if (!e?.response) {
        // No HTTP response = the server is unreachable (offline). Render the deterministic
        // on-device card from the local play log instead of a dead-end error. Basketball only
        // (the loop is a basketball sheet); a game with no cached log keeps the plain notice.
        const cfg = loadCfg(sessionId)
        const localPlays = loadPlays(sessionId)
        if (cfg?.sport === 'basketball' && localPlays.length) { setOffline(offlineHalftimeCard(localPlays)); setError(null) }
        else setError('You appear to be offline. The Halftime Loop needs a connection.')
      } else {
        const d = e?.response?.data?.detail
        setError(typeof d === 'string' ? d : 'Could not load the Halftime Loop. Try again.')
      }
    } finally {
      setLoading(false); setRefreshing(false)
    }
  }
  useEffect(() => { load() }, [sessionId])  // eslint-disable-line react-hooks/exhaustive-deps

  const back = (
    <Link href={`/live/${sessionId}`} style={{ display: 'inline-flex', alignItems: 'center', gap: 6, color: 'var(--text3)', textDecoration: 'none', fontSize: 13, marginBottom: 12 }}>
      <ArrowLeft size={15} /> Back to logger
    </Link>
  )

  if (loading) return (
    <div style={{ maxWidth: 560, margin: '0 auto', padding: 16 }}>
      {back}
      <div style={{ ...card, display: 'flex', alignItems: 'center', gap: 10, color: 'var(--text3)' }}>
        <Loader2 size={18} className="animate-spin" /> Building the Halftime Loop…
      </div>
    </div>
  )

  if (paywall) return (
    <div style={{ maxWidth: 560, margin: '0 auto', padding: 16 }}>{back}<LiveTrackerPaywall message={paywall} /></div>
  )

  // Offline: the deterministic on-device card (item 5). Replaced by the real sheet the moment
  // a load succeeds, so there is never a second surface once back online.
  if (offline && !sheet) return (
    <div style={{ maxWidth: 560, margin: '0 auto', padding: 16 }}>
      {back}
      <OfflineHalftime data={offline} onRetry={() => load(true)} refreshing={refreshing} />
    </div>
  )

  if (error || !sheet) return (
    <div style={{ maxWidth: 560, margin: '0 auto', padding: 16 }}>
      {back}
      <div style={card}>
        <p style={{ fontSize: 14, color: 'var(--text)', margin: '0 0 12px' }}>{error || 'No data yet.'}</p>
        <button onClick={() => load(true)} style={{ minHeight: 44, padding: '0 16px', borderRadius: 10, border: '1px solid var(--border2)', background: 'var(--bg3)', color: 'var(--text)', fontWeight: 700, cursor: 'pointer' }}>Try again</button>
      </div>
    </div>
  )

  const ph = sheet.phrasing || {}
  const b = sheet.buckets || {}
  const pace = sheet.pace || {}
  const sq = (sheet.shot_quality || {}).ours || {}
  const ss = sheet.special_situations || {}
  const lg = sheet.late_game_file || {}
  const fouls = sheet.fouls || {}

  return (
    <div style={{ maxWidth: 560, margin: '0 auto', padding: 16 }}>
      {back}

      {/* Header */}
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 6 }}>
        <h1 style={{ fontSize: 22, fontWeight: 800, color: 'var(--text)', margin: 0 }}>Halftime Loop</h1>
        <button onClick={() => load(true)} disabled={refreshing} aria-label="Refresh"
          style={{ display: 'inline-flex', alignItems: 'center', gap: 6, minHeight: 40, padding: '0 12px', borderRadius: 10, border: '1px solid var(--border2)', background: 'var(--bg3)', color: 'var(--text2)', fontWeight: 700, fontSize: 13, cursor: 'pointer', opacity: refreshing ? 0.6 : 1 }}>
          {refreshing ? <Loader2 size={14} className="animate-spin" /> : <RefreshCw size={14} />} Refresh
        </button>
      </div>
      <p style={{ fontSize: 13, color: 'var(--text3)', margin: '0 0 14px' }}>
        vs {sheet.opponent} · first half · {num(sheet.possessions?.ours)} our poss. / {num(sheet.possessions?.theirs)} theirs
        {ph.summary ? <> · {ph.summary}</> : null}
      </p>

      {/* Per-game voice cost (advisory, display only). Always shown once loaded — a game
          with no voice plays reads $0.00, never hidden. Logging is never gated on cost. */}
      {voiceCost ? (
        <div data-testid="voice-cost-line" style={{ ...card, display: 'flex', alignItems: 'flex-start', gap: 10 }}>
          <Mic size={16} style={{ color: 'var(--gold)', flexShrink: 0, marginTop: 2 }} />
          <div style={{ fontSize: 13, color: 'var(--text2)', lineHeight: 1.5 }}>
            Voice this game: <b style={{ color: 'var(--text)' }}>{usd(voiceCost.parse_usd)}</b> of the {usd(voiceCost.halftime_tripwire_usd)} game budget
            {voiceCost.voice_plays
              ? ` · ${voiceCost.voice_plays} play${voiceCost.voice_plays === 1 ? '' : 's'} logged by voice`
              : ' · no voice plays yet'}.
            {voiceCost.flagged ? (
              <span style={{ display: 'block', color: 'var(--gold)', fontWeight: 700, marginTop: 4 }}>
                Over the {usd(voiceCost.flag_usd)} voice flag for this game — logging is never blocked by cost.
              </span>
            ) : null}
          </div>
        </div>
      ) : null}

      {/* Upsell when gated (no paid breakdown yet) */}
      {sheet.gated && (
        <div data-testid="halftime-loop-upsell" style={{ ...card, border: '1px solid var(--gold)' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, fontWeight: 800, color: 'var(--gold)', marginBottom: 8 }}>
            <Target size={16} /> Unlock the plan comparison
          </div>
          <p style={{ fontSize: 13, color: 'var(--text2)', lineHeight: 1.5, margin: 0 }}>{sheet.upsell}</p>
        </div>
      )}

      {/* Comparison buckets */}
      <Bucket title="Holding true" color="var(--green3)" icon={<TrendingUp size={16} />}
        lines={ph.holding_true} items={b.holding_true}
        emptyNote={sheet.gated ? 'Fills in once you break down this opponent.' : 'Nothing is clearly confirming yet.'} />
      <Bucket title="Changed" color="var(--gold)" icon={<ShieldAlert size={16} />}
        lines={ph.changed} items={b.changed}
        emptyNote={sheet.gated ? 'Fills in once you break down this opponent.' : 'No repeated shift from the plan yet.'} />
      <Bucket title="Open now / stop calling" color="var(--text)" icon={<Target size={16} />}
        lines={ph.open_now} items={b.open_now}
        emptyNote={sheet.gated ? 'Fills in once you break down this opponent.' : 'No clear opening or forced pattern yet.'} />

      {/* Watching (weak signals) */}
      {sheet.watching?.length ? (
        <div style={card}>
          <span style={lbl}>Watching (weak signal)</span>
          <ul style={{ margin: 0, paddingLeft: 18, display: 'flex', flexDirection: 'column', gap: 6 }}>
            {sheet.watching.map((w: any, i: number) => (
              <li key={i} style={{ fontSize: 13, color: 'var(--text2)' }}>{w.text}{w.sample ? ` (${w.sample} poss.)` : ''}</li>
            ))}
          </ul>
        </div>
      ) : null}

      {/* Pace */}
      <div style={card}>
        <span style={lbl}>Pace</span>
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginBottom: 8 }}>
          <Tile value={pace.ppp_ours} label="PPP ours" />
          <Tile value={pace.ppp_theirs_measurable ? pace.ppp_theirs : '—'} label="PPP theirs" />
          <Tile value={pace.turnovers?.total} label="Turnovers" />
        </div>
        <p style={{ fontSize: 12.5, color: 'var(--text3)', margin: 0 }}>
          Turnovers: <b style={{ color: 'var(--text2)' }}>{num(pace.turnovers?.live_ball)}</b> live-ball, <b style={{ color: 'var(--text2)' }}>{num(pace.turnovers?.dead_ball)}</b> dead-ball ·
          second chance: {num(pace.second_chance?.possessions)} poss.{pace.second_chance?.points_approx ? `, ~${pace.second_chance.points_approx} pts` : ''}
          {pace.ppp_theirs_measurable === false ? ' · opponent PPP not captured this half' : ''}
        </p>
      </div>

      {/* Shot quality (look, not makes) */}
      <div style={card}>
        <span style={lbl}>Shot quality — our looks (by zone + context, not makes)</span>
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
          <Tile value={sq.tiers?.good} label="Good looks" />
          <Tile value={sq.tiers?.neutral} label="Neutral" />
          <Tile value={sq.tiers?.forced} label="Forced" />
        </div>
      </div>

      {/* Special situations by area */}
      <div style={card}>
        <span style={lbl}>Special situations (by area)</span>
        <div style={{ display: 'flex', gap: 16, fontSize: 13, color: 'var(--text2)' }}>
          <div>
            <div style={tileLbl}>Our inbounds</div>
            <div>BLOB {num(ss.offense?.BLOB)} · SLOB {num(ss.offense?.SLOB)} · ATO {num(ss.offense?.ATO)}</div>
          </div>
          <div>
            <div style={tileLbl}>Theirs</div>
            <div>BLOB {num(ss.defense?.BLOB)} · SLOB {num(ss.defense?.SLOB)} · ATO {num(ss.defense?.ATO)}</div>
          </div>
        </div>
      </div>

      {/* Late game file */}
      <div style={card}>
        <span style={lbl}>Late game file</span>
        <ul style={{ margin: 0, paddingLeft: 18, display: 'flex', flexDirection: 'column', gap: 6 }}>
          {(ph.late_game_file && ph.late_game_file.length ? ph.late_game_file : [
            `Late possessions: ${num(lg.late_possessions)} (ours ${num(lg.ours)}, theirs ${num(lg.theirs)}).`,
            lg.press_signals ? `Press look late on ${lg.press_signals} possession(s).` : 'No press look logged late.',
            'Fouling math (who to foul, FT%) not captured by the logger.',
          ]).map((t: string, i: number) => (
            <li key={i} style={{ fontSize: 13, color: 'var(--text2)' }}>{t}</li>
          ))}
        </ul>
      </div>

      {/* Fouls (honest partial) */}
      <div style={card}>
        <span style={lbl}>Fouls</span>
        <p style={{ fontSize: 13, color: 'var(--text2)', margin: 0 }}>
          We have drawn <b>{num(fouls.opponent_fouls_drawn_on_us)}</b> shooting foul(s) — the opponent is building team fouls.
        </p>
        {fouls.our_player_fouls_captured ? (
          <p style={{ fontSize: 13, color: 'var(--text2)', margin: '6px 0 0' }}>
            Our player fouls: {(fouls.our_player_fouls || []).map((f: any) => `#${f.jersey} (${f.fouls})`).join(', ')}
          </p>
        ) : (
          <p style={{ fontSize: 12, color: 'var(--text3)', margin: '6px 0 0' }}>
            Per-player foul counts are not captured by the Live Tracker.
          </p>
        )}
      </div>

      {/* Data gaps */}
      {sheet.data_gaps?.length ? (
        <div style={{ ...card, background: 'var(--bg3)' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 11.5, color: 'var(--text3)', fontWeight: 700, textTransform: 'uppercase', letterSpacing: '0.04em', marginBottom: 8 }}>
            <Info size={13} /> What the logger does not capture
          </div>
          <ul style={{ margin: 0, paddingLeft: 18, display: 'flex', flexDirection: 'column', gap: 5 }}>
            {sheet.data_gaps.map((g: string, i: number) => (
              <li key={i} style={{ fontSize: 12, color: 'var(--text3)', lineHeight: 1.4 }}>{g}</li>
            ))}
          </ul>
        </div>
      ) : null}

      {cost?.tripwire_exceeded ? (
        <p style={{ fontSize: 11, color: 'var(--red)', textAlign: 'center', margin: '4px 0 0' }}>
          Avg plan+loop cost is ${num(cost.avg_per_game_usd)}/game, over the ${num(cost.tripwire_usd)} tripwire.
        </p>
      ) : null}
    </div>
  )
}
