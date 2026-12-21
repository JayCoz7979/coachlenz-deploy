'use client'
/**
 * "How to call plays" (Item 3) — a short teaching panel shown in the voice setup flow and,
 * via a one-tap dismissible entry point, on the live game screen near the voice control.
 * Pure presentation of the verified examples in voiceExamples.ts; no parsing, no game state.
 */
import { HOWTO_TITLE, HOWTO_INTRO, CALL_EXAMPLES } from './voiceExamples'

export default function VoiceHowTo() {
  return (
    <div data-testid="voice-howto">
      <div style={{ fontSize: 13, fontWeight: 800, color: 'var(--text)', marginBottom: 6 }}>{HOWTO_TITLE}</div>
      {HOWTO_INTRO.map((line, i) => (
        <p key={i} style={{ fontSize: 12, color: 'var(--text3)', margin: '0 0 6px', lineHeight: 1.5 }}>{line}</p>
      ))}
      <div style={{ display: 'flex', flexDirection: 'column', gap: 8, marginTop: 8 }}>
        {CALL_EXAMPLES.map((ex) => (
          <div key={ex.type} style={{ background: 'var(--bg3)', border: '1px solid var(--border2)', borderRadius: 8, padding: '8px 10px' }}>
            <div style={{ fontSize: 11, fontWeight: 700, color: 'var(--text3)', textTransform: 'uppercase', letterSpacing: '0.04em' }}>{ex.type}</div>
            <div style={{ fontSize: 14, fontWeight: 700, color: 'var(--gold)', margin: '2px 0' }}>&ldquo;{ex.say}&rdquo;</div>
            <div style={{ fontSize: 12, color: 'var(--text3)' }}>{ex.teaches}</div>
          </div>
        ))}
      </div>
    </div>
  )
}
