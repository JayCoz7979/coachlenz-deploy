'use client'
import { type CSSProperties } from 'react'

// Basketball shot heat map + key players, rendered from the report's already-computed
// tendency summary (shot_zone_map / shooting_overview / player_tendencies). No backend
// call — the data is already on the report. Single-camera film is honest: zones and
// players with no readable data simply don't appear.

const GOLD = '#C9A84C'

function _mix(a: string, b: string, t: number) {
  const pa = [parseInt(a.slice(1, 3), 16), parseInt(a.slice(3, 5), 16), parseInt(a.slice(5, 7), 16)]
  const pb = [parseInt(b.slice(1, 3), 16), parseInt(b.slice(3, 5), 16), parseInt(b.slice(5, 7), 16)]
  const c = pa.map((x, i) => Math.round(x + (pb[i] - x) * Math.max(0, Math.min(1, t))))
  return `rgb(${c[0]}, ${c[1]}, ${c[2]})`
}
// bad -> good ramp (red -> gold -> green) for FG%.
function _quality(t: number) {
  const c = Math.max(0, Math.min(1, t))
  return c < 0.5 ? _mix('#b45c5c', GOLD, c * 2) : _mix(GOLD, '#2d8c40', (c - 0.5) * 2)
}

function roleLabel(p: any): string {
  const t = p.shot_tendency
  if (t === 'perimeter') return 'perimeter shooter'
  if (t === 'paint_attacker') return 'paint attacker'
  if (t === 'mid_range') return 'mid-range'
  if (p.possession_role === 'initiator') return 'primary initiator'
  return 'role player'
}

export default function BasketballShotChart({ summary }: { summary: any }) {
  const szm = summary?.shot_zone_map || {}
  const zones: Record<string, any> = szm.zones || {}
  const so = summary?.shooting_overview || {}
  const pt = summary?.player_tendencies || {}

  const zoneRows = Object.entries(zones).sort((a: any, b: any) => (b[1].attempts || 0) - (a[1].attempts || 0))
  const maxAtt = Math.max(1, ...zoneRows.map(([, z]: any) => z.attempts || 0))
  const hasZones = zoneRows.length > 0
  // eFG is only present on reports generated after the eFG engine shipped. On older
  // reports we fall back to raw FG% — and must LABEL it FG%, not eFG (a made three's
  // eFG is 150%, so calling FG% "eFG" is wrong).
  const usesEfg = zoneRows.some(([, z]: any) => z.efg_pct != null)
  const pctLabel = usesEfg ? 'eFG' : 'FG'

  // Top offense players by usage (by_player is already ranked; keep the offense side).
  const players: [string, any][] = Object.entries(pt.by_player || {})
    .filter(([k, v]: any) => (v.team || (k.split('#')[0])) === 'offense')
    .slice(0, 5)

  const card: CSSProperties = { background: 'var(--bg2)', borderRadius: 6, padding: '20px 24px', border: '1px solid var(--border)' }

  return (
    <div style={card}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 4 }}>
        <h3 style={{ fontSize: 14, fontWeight: 700, color: 'var(--text)', letterSpacing: '0.04em' }}>Shot Chart</h3>
        <span style={{ fontSize: 11, color: 'var(--text3)' }}>where they score, and how well</span>
      </div>

      {hasZones ? (
        <>
          {/* Dual-encoded legend: bar length = volume, bar color = FG% (both shown at once). */}
          <div style={{ display: 'flex', alignItems: 'center', gap: 14, flexWrap: 'wrap', margin: '12px 0 6px', fontSize: 10, color: 'var(--text3)' }}>
            <span><b style={{ color: 'var(--text2)' }}>Bar length</b> = shot volume</span>
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
              <b style={{ color: 'var(--text2)' }}>Color</b> = {usesEfg ? 'eFG% (shot quality)' : 'FG%'}
              <span style={{ display: 'inline-block', width: 60, height: 8, borderRadius: 2, background: 'linear-gradient(90deg,#b45c5c,#C9A84C,#2d8c40)' }} />
              <span>cold → hot</span>
            </span>
          </div>
          <div style={{ fontSize: 10, color: 'var(--text3)', marginBottom: 14 }}>Empty zones had no readable shots on this film.</div>

          {/* Zone bars — length is volume, fill color is FG% */}
          <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
            {zoneRows.map(([zone, z]: any) => {
              const w = (z.attempts || 0) / maxAtt
              // eFG band color from the backend (single source w/ print); old reports
              // without a band fall back to the FG% ramp.
              const shotPct = z.efg_pct ?? z.fg_pct
              const color = z.band_color || _quality((shotPct || 0) / 100)
              const priority = !!z.priority_takeaway
              return (
                <div key={zone} style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                  <div style={{ width: 140, flexShrink: 0, fontSize: 11, color: priority ? '#f0c0b0' : 'var(--text2)', textAlign: 'right', fontWeight: priority ? 700 : 400 }}>
                    {priority ? '🚨 ' : ''}{zone}
                  </div>
                  <div style={{ flex: 1, height: 20, background: 'var(--bg3)', borderRadius: 3, position: 'relative', overflow: 'hidden' }}>
                    <div style={{ height: '100%', width: `${Math.max(6, w * 100)}%`, background: color, borderRadius: 3 }} />
                  </div>
                  {/* Numbers outside the bar so they read over any fill: volume
                      (made/attempts + share) and eFG% (the banded metric). */}
                  <div style={{ width: 132, flexShrink: 0, display: 'flex', justifyContent: 'flex-end', gap: 8, fontSize: 11 }}>
                    <span style={{ color: 'var(--text2)' }}>{z.made}/{z.attempts}</span>
                    <span style={{ color: 'var(--text3)' }}>{z.pct_of_all_shots}%</span>
                    <span style={{ width: 46, textAlign: 'right', fontWeight: 700, color }} title={usesEfg ? 'effective FG%' : 'field goal %'}>{shotPct}% {pctLabel}</span>
                  </div>
                </div>
              )
            })}
          </div>

          {/* Priority take-aways: hot AND high-volume zones — where to load the defense. */}
          {Array.isArray(szm.priority_takeaways) && szm.priority_takeaways.length > 0 && (
            <div style={{ marginTop: 14, fontSize: 12, color: '#f0c0b0', background: 'rgba(192,57,43,0.12)', border: '1px solid rgba(192,57,43,0.35)', borderRadius: 6, padding: '8px 12px' }}>
              🚨 <b>Take these away:</b> {szm.priority_takeaways.join(', ')} — they shoot here often and well.
            </div>
          )}

          {/* Callouts */}
          <div style={{ display: 'flex', gap: 20, flexWrap: 'wrap', marginTop: 14, fontSize: 11, color: 'var(--text2)' }}>
            {szm.hottest_zone && <span>🔥 Hottest: <b style={{ color: '#2d8c40' }}>{szm.hottest_zone}</b></span>}
            {szm.most_frequent_zone && <span>📍 Most shots: <b style={{ color: GOLD }}>{szm.most_frequent_zone}</b></span>}
            {typeof szm.left_side_pct === 'number' && <span>Left {szm.left_side_pct}% · Right {szm.right_side_pct}%</span>}
            {typeof szm.corner_three_pct === 'number' && szm.corner_three_pct > 0 && <span>Corner 3s {szm.corner_three_pct}%</span>}
            {so.three_point && <span>3PT {so.three_point.made}/{so.three_point.attempts} ({so.three_point.fg_pct}%)</span>}
          </div>
        </>
      ) : (
        <div style={{ fontSize: 12, color: '#7ea88a', background: '#123a1e', border: '1px solid rgba(45,140,64,0.25)', borderRadius: 6, padding: 16, lineHeight: 1.6, marginTop: 12 }}>
          No shot-zone detail was readable on this film yet — usually a thin or low-confidence breakdown. Run a full or DEEP breakdown of the whole game and the shot chart fills in with real zones.
        </div>
      )}

      {/* Key players */}
      {players.length > 0 && (
        <div style={{ marginTop: 20, paddingTop: 16, borderTop: '1px solid var(--border)' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 10 }}>
            <h4 style={{ fontSize: 13, fontWeight: 700, color: 'var(--text)', letterSpacing: '0.04em' }}>Key Players — Who to Stop</h4>
            {typeof pt?.coverage?.pct === 'number' && <span style={{ fontSize: 10, color: 'var(--text3)' }}>{pt.coverage.pct}% of possessions had a readable jersey</span>}
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            {players.map(([key, p], i) => (
              <div key={key} style={{ display: 'flex', alignItems: 'center', gap: 12, background: 'var(--bg3)', borderRadius: 6, padding: '8px 12px' }}>
                <div style={{ width: 34, height: 34, flexShrink: 0, borderRadius: '50%', background: i === 0 ? GOLD : 'var(--bg2)', color: i === 0 ? '#1c1c1c' : 'var(--text2)', display: 'flex', alignItems: 'center', justifyContent: 'center', fontWeight: 700, fontSize: 13 }}>
                  #{p.jersey}
                </div>
                <div style={{ flex: 1, minWidth: 0 }}>
                  <div style={{ fontSize: 12, color: 'var(--text)', fontWeight: 600 }}>
                    #{p.jersey} <span style={{ color: 'var(--text3)', fontWeight: 400 }}>· {roleLabel(p)}</span>
                    {p.perimeter_dependency_flag && <span style={{ marginLeft: 8, fontSize: 10, color: '#e0a050' }}>chase off the 3</span>}
                  </div>
                  <div style={{ fontSize: 11, color: 'var(--text3)' }}>
                    {p.shot_attempts > 0 ? `${p.shot_attempts} shots · ${p.fg_pct}% FG` : 'creator'}
                    {p.three_attempts > 0 ? ` · ${p.three_attempts} 3PA (${p.three_pct}%)` : ''}
                    {p.turnovers > 0 ? ` · ${p.turnovers} TO` : ''}
                  </div>
                </div>
              </div>
            ))}
          </div>
          <div style={{ fontSize: 10, color: 'var(--text3)', marginTop: 8 }}>Single-camera, jersey-based — only players with a legible number are tracked.</div>
        </div>
      )}
    </div>
  )
}
