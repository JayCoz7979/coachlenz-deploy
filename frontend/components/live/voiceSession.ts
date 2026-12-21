// Tap-to-start / tap-to-stop capture session (Item 1). Pure: no React, no Web Speech API, so
// `node --test` can drive a full listen — start, interim words, a mid-listen service "end" that
// resumes invisibly, pauses, and a final stop — and assert the complete transcript is handed off.
//
// The React layer (VoiceCapture) owns the actual SpeechRecognition object; this module owns the
// STATE: what has been finalized, the live interim text, whether a recognizer 'end' should resume
// (the tracker has not tapped stop) or finalize (they tapped stop), and the assembled transcript.

export type VoiceSession = {
  listening: boolean
  stopRequested: boolean   // the tracker tapped stop; the next 'end' finalizes instead of resuming
  finals: string[]         // finalized result segments, in spoken order
  interim: string          // current interim text, for the live on-screen words
  startedAt: number        // ms epoch of the tap-to-start, for capture seconds
}

export function startSession(now: number): VoiceSession {
  return { listening: true, stopRequested: false, finals: [], interim: '', startedAt: now }
}

// A recognizer result: append any newly-finalized text, replace the interim (live) text.
export function onResult(s: VoiceSession, finalText: string, interimText = ''): VoiceSession {
  const f = (finalText || '').trim()
  return { ...s, finals: f ? [...s.finals, f] : s.finals, interim: (interimText || '').trim() }
}

// The tracker tapped stop. The next 'end' event finalizes rather than resuming.
export function requestStop(s: VoiceSession): VoiceSession {
  return { ...s, stopRequested: true }
}

// On a recognizer 'end' event: resume (keep listening) UNLESS the tracker tapped stop. This is
// the invisible resume that defeats the speech service's own session boundary — there is no
// silence timeout or session limit that ends the capture; only the stop tap does.
export function shouldResumeOnEnd(s: VoiceSession): boolean {
  return s.listening && !s.stopRequested
}

// The complete transcript handed to the parser on stop: every finalized segment plus whatever
// interim text was on screen when stop was tapped, normalized to single spaces.
export function fullTranscript(s: VoiceSession): string {
  return [...s.finals, s.interim].map(x => x.trim()).filter(Boolean).join(' ').replace(/\s+/g, ' ').trim()
}

// Capture seconds from start to the given moment (for the existing voice metering readout).
export function captureSeconds(s: VoiceSession, now: number): number {
  return Math.max(0, Math.round(((now - s.startedAt) / 1000) * 10) / 10)
}

// Mark the session finished (after the stop tap's final 'end').
export function endSession(s: VoiceSession): VoiceSession {
  return { ...s, listening: false }
}
