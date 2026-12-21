// Second-device join link — the primary screen's QR encodes this URL, and the join page reads
// the code back out of it. Kept free of React and imports so it can be unit tested with
// `node --test`. The QR and the join page's manual input share ONE query param and ONE
// sanitize rule, so a scanned code and a typed code are identical.

export const JOIN_CODE_PARAM = 'code'

// Sanitize a code the SAME way the join page's manual input does on keypress
// (upper-case, A–Z/0–9 only, max 8). Shared so a scanned code can never differ from a typed one.
export function sanitizeJoinCode(raw: string | null | undefined): string {
  return (raw || '').toUpperCase().replace(/[^A-Z0-9]/g, '').slice(0, 8)
}

// The join URL for THIS game's code: the existing /live/join page with the code in the query,
// so a device scanning the QR lands in the join flow with the code already filled. With no code
// it is just the bare join page (the QR is only rendered when a code exists, so this is a guard).
export function buildJoinUrl(origin: string, code: string): string {
  const base = `${(origin || '').replace(/\/+$/, '')}/live/join`
  const c = (code || '').trim()
  return c ? `${base}?${JOIN_CODE_PARAM}=${encodeURIComponent(c)}` : base
}

// Read the join code out of a URL query string (the QR's URL, or the address bar), sanitized
// exactly like the manual input. Returns '' when there is no code — so opening /live/join with
// no code leaves the manual flow untouched.
export function codeFromQuery(search: string): string {
  let raw: string | null = null
  try { raw = new URLSearchParams(search || '').get(JOIN_CODE_PARAM) } catch { raw = null }
  return sanitizeJoinCode(raw)
}
