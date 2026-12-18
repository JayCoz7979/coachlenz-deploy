import { test, expect, Page, BrowserContext } from '@playwright/test'
import fs from 'fs'
import path from 'path'

/*
 * Live Tracker — brand-new-user purchase + use smoke.
 *
 * Proves a NEW user can buy the $7 one-time CoachLenz Live Tracker and use it.
 * The Live Tracker is $7 USD, one time — never "free".
 *
 * SAFETY / CI
 * -----------
 * Everything here CREATES a real account and (on staging) starts a real Stripe
 * TEST-mode checkout, so it is inert unless SMOKE_NEW_USER=1 is set. CI never sets
 * it, so CI never signs up or checks out.
 *
 * Two suites, selectable by Playwright tag:
 *   @staging-full              steps a–h, Stripe TEST mode only, against staging.
 *   @production-checkout-only  steps a–c, lands on checkout.stripe.com and STOPS.
 *                              Never enters a card, pays, refunds, or calls the
 *                              Stripe live API.
 *   Run one suite:  npx playwright test live-tracker-new-user-smoke --grep @staging-full
 *
 * Config via env (no secrets committed):
 *   SMOKE_NEW_USER=1            required, or both suites skip
 *   SMOKE_PASSWORD             required, password for the accounts created
 *   SMOKE_STAGING_FRONTEND     default staging frontend URL
 *   SMOKE_STAGING_BACKEND      default staging backend URL
 *   SMOKE_PROD_FRONTEND        default https://app.coachlenz.com
 *   SMOKE_EMAIL_CODE          optional 6-digit code from the real inbox; if absent,
 *                              staging email verification is recorded BLOCKED (staging
 *                              has no RESEND_API_KEY, so the code may never send).
 *   SMOKE_STRIPE_CARD          test card, default 4242 4242 4242 4242 (NOT a secret)
 */

const RUN = process.env.SMOKE_NEW_USER === '1'

const STAGING_FE = (process.env.SMOKE_STAGING_FRONTEND || 'https://coachlenz-frontend-staging-staging.up.railway.app').replace(/\/$/, '')
const STAGING_BE = (process.env.SMOKE_STAGING_BACKEND || 'https://coachlenz-backend-staging-staging.up.railway.app').replace(/\/$/, '')
const PROD_FE = (process.env.SMOKE_PROD_FRONTEND || 'https://app.coachlenz.com').replace(/\/$/, '')
const PASSWORD = process.env.SMOKE_PASSWORD || ''
const EMAIL_CODE = (process.env.SMOKE_EMAIL_CODE || '').trim()
const STRIPE_CARD = (process.env.SMOKE_STRIPE_CARD || '4242424242424242').replace(/\s/g, '')

const SHOT_DIR = path.join(__dirname, 'smoke', 'live-tracker-new-user')
fs.mkdirSync(SHOT_DIR, { recursive: true })

const ts = () => new Date().toISOString().replace(/[-:T]/g, '').slice(0, 14)

async function shot(page: Page, name: string) {
  await page.screenshot({ path: path.join(SHOT_DIR, `${name}.png`), fullPage: true })
}

// Fill a CoachLenz form field addressed by its visible <label> text (labels are not
// htmlFor-linked, so this walks label -> sibling input within the same wrapper div).
async function fillByLabel(page: Page, label: string, value: string) {
  await page.locator(`div:has(> label:text-is("${label}")) input`).first().fill(value)
}

// Read the live entitlement straight from the API using the browser's own token,
// exactly as the app would (localStorage access_token -> Bearer).
async function liveAccess(page: Page, backend: string) {
  const token = await page.evaluate(() => window.localStorage.getItem('access_token'))
  const res = await page.request.get(`${backend}/live/access`, {
    headers: token ? { Authorization: `Bearer ${token}` } : {},
  })
  const body = res.ok() ? await res.json() : null
  return { status: res.status(), body }
}

// Register a brand-new user through the real /onboarding UI. Returns at the email
// phase (email not yet verified). Token is persisted by the app at this point.
async function registerNewUser(page: Page, frontend: string, email: string, orgName: string) {
  expect(PASSWORD, 'SMOKE_PASSWORD must be set').not.toEqual('')
  await page.goto(`${frontend}/onboarding`, { waitUntil: 'domcontentloaded' })
  await fillByLabel(page, 'Your Name', 'QA Smoke')
  await fillByLabel(page, 'Email', email)
  await fillByLabel(page, 'Password', PASSWORD)
  await fillByLabel(page, 'School / Organization Name', orgName)
  await page.getByRole('checkbox').first().check() // Terms of Service (required)
  await page.getByRole('button', { name: 'Start Free Trial' }).click()
  // On success the onboarding UI advances to the email-verification phase.
  await expect(page.getByRole('button', { name: 'Verify Email' })).toBeVisible({ timeout: 20_000 })
}

async function signIn(page: Page, frontend: string, email: string) {
  await page.goto(`${frontend}/login`, { waitUntil: 'domcontentloaded' })
  await page.locator('input[type="email"]').first().fill(email)
  await page.locator('input[type="password"]').first().fill(PASSWORD)
  await page.getByRole('button', { name: /sign in|log in/i }).first().click()
  await page.waitForLoadState('networkidle')
}

// ───────────────────────────── Staging: full flow (Stripe TEST mode) ─────────────────────────────
const staging = RUN ? test.describe : test.describe.skip

staging('@staging-full live tracker new-user purchase', () => {
  test.describe.configure({ mode: 'serial' })
  test.use({ baseURL: STAGING_FE })

  let ctx: BrowserContext
  let page: Page
  const email = `qa+smoke-${ts()}@example.com`
  const org = `QA Smoke ${ts()}`
  let reportId = ''

  test.beforeAll(async ({ browser }) => {
    ctx = await browser.newContext()
    page = await ctx.newPage()
  })
  test.afterAll(async () => { await ctx?.close() })

  test('a. register a brand-new user via the onboarding UI', async () => {
    await registerNewUser(page, STAGING_FE, email, org)
    await shot(page, '01-staging-registered')
    console.log(`[staging] new user email: ${email}`)
  })

  test('b. email verification (staging may have no email delivery)', async () => {
    await page.getByRole('button', { name: 'Verify Email' }).isVisible().catch(() => {})
    if (!EMAIL_CODE) {
      // Staging has no RESEND_API_KEY: the 6-digit code may never arrive. Do NOT set
      // email_verified in the DB and do NOT use seed scripts — record BLOCKED, then
      // probe whether checkout works WITHOUT verification and report what happens.
      await page.goto(`${STAGING_FE}/live-tracker?start=1`, { waitUntil: 'domcontentloaded' })
      await page.waitForTimeout(3000)
      await shot(page, '02-staging-email-blocked-checkout-probe')
      const url = page.url()
      test.info().annotations.push({
        type: 'BLOCKED',
        description: `No SMOKE_EMAIL_CODE; staging email delivery unavailable. Checkout-without-verification probe landed at: ${url}`,
      })
      test.skip(true, 'BLOCKED: no email code available on staging (no RESEND_API_KEY)')
    }
    await page.locator('input[placeholder="000000"]').fill(EMAIL_CODE)
    await page.getByRole('button', { name: 'Verify Email' }).click()
    // Advances to the sport phase on success.
    await expect(page.getByRole('button', { name: 'Continue' })).toBeVisible({ timeout: 20_000 })
    // Sport (football) + student-data consent.
    await page.getByRole('button', { name: /football/i }).first().click()
    await page.getByRole('checkbox').first().check() // student-data consent
    await page.getByRole('button', { name: 'Continue' }).click()
    await page.waitForLoadState('networkidle')
    await shot(page, '02-staging-onboarded')
  })

  test('c. $7 offer shown and not yet entitled', async () => {
    await page.goto(`${STAGING_FE}/live-tracker`, { waitUntil: 'domcontentloaded' })
    const cta = page.getByTestId('live-tracker-cta')
    await expect(cta).toBeVisible()
    await expect(cta).toContainText('$7')
    const access = await liveAccess(page, STAGING_BE)
    expect(access.body?.has_access, `GET /live/access -> ${JSON.stringify(access.body)}`).toBe(false)
    await shot(page, '03-staging-paywall-7usd')
  })

  test('d. buy and pay on Stripe TEST checkout (4242)', async () => {
    await page.getByTestId('live-tracker-cta').click()
    await page.waitForURL(/checkout\.stripe\.com/, { timeout: 30_000 })
    await shot(page, '04-staging-stripe-checkout')
    // Stripe-hosted Checkout. Selectors are Stripe's; adjust if their DOM changes.
    const email2 = page.locator('#email')
    if (await email2.count()) await email2.fill(`${email}`)
    await page.locator('#cardNumber').fill(STRIPE_CARD)
    await page.locator('#cardExpiry').fill('12 / 34')
    await page.locator('#cardCvc').fill('123')
    const name = page.locator('#billingName')
    if (await name.count()) await name.fill('QA Smoke')
    // Decline any Link / save-info opt-in if present.
    const link = page.locator('input#enableStripePass, input[name="link_opt_in"]')
    if (await link.count()) await link.uncheck().catch(() => {})
    await page.locator('button[type="submit"], .SubmitButton').first().click()
    await page.waitForURL(/\/live-tracker|\/live\b/, { timeout: 60_000 })
    await shot(page, '05-staging-post-checkout-return')
  })

  test('e. webhook delivered (entitlement appears)', async () => {
    // We cannot read Railway logs or Stripe pending_webhooks from here; the entitlement
    // flipping to true is written ONLY by the webhook, so polling /live/access is the
    // observable proof the webhook was delivered and processed. (Confirm the 2xx in the
    // staging backend logs manually for the record.)
    let ok = false
    for (let i = 0; i < 20 && !ok; i++) {
      const a = await liveAccess(page, STAGING_BE)
      ok = a.body?.has_access === true
      if (!ok) await page.waitForTimeout(3000)
    }
    expect(ok, 'entitlement did not appear within 60s (webhook not processed?)').toBe(true)
  })

  test('f. entitlement + unlocked UI', async () => {
    const a = await liveAccess(page, STAGING_BE)
    expect(a.body?.has_access).toBe(true)
    expect(a.body?.reason).toBe('purchased')
    expect(a.body?.purchased_at, 'purchased_at should be set').toBeTruthy()
    await page.goto(`${STAGING_FE}/live-tracker`, { waitUntil: 'domcontentloaded' })
    await expect(page.getByRole('link', { name: /open the live tracker/i }).or(page.getByText(/already unlocked/i))).toBeVisible()
    await page.goto(`${STAGING_FE}/live`, { waitUntil: 'domcontentloaded' })
    await expect(page.getByTestId('live-paywall')).toHaveCount(0)
    await shot(page, '06-staging-unlocked')
  })

  test('g. log plays and render the halftime sheet', async () => {
    await page.goto(`${STAGING_FE}/live`, { waitUntil: 'domcontentloaded' })
    await page.getByPlaceholder(/opponent/i).first().fill(`Smoke Opp ${ts()}`).catch(() => {})
    await page.getByRole('button', { name: /start logging/i }).first().click()
    await page.waitForURL(/\/live\/[0-9a-f-]+/i, { timeout: 30_000 })
    for (let i = 0; i < 3; i++) {
      await page.getByRole('button', { name: /log play/i }).first().click()
      await page.waitForTimeout(500)
    }
    await shot(page, '07-staging-plays-logged')
    await page.getByTestId('halftime-sheet').click()
    await page.waitForURL(/\/reports\/[0-9a-f-]+/i, { timeout: 60_000 })
    reportId = page.url().split('/reports/')[1]?.split(/[/?#]/)[0] || ''
    // Report must finish rendering (not stuck queued). Do NOT deploy a worker if it hangs.
    await expect(page.getByText(/queued|processing|pending/i)).toHaveCount(0, { timeout: 120_000 })
    await expect(page.locator('body')).toContainText(/play|quarter|drive|down/i)
    await shot(page, '08-staging-halftime-report')
    console.log(`[staging] report id: ${reportId}`)
  })

  test('h. second visit: sign out and back in, still unlocked', async () => {
    await page.goto(`${STAGING_FE}/live`, { waitUntil: 'domcontentloaded' })
    await page.evaluate(() => { window.localStorage.removeItem('access_token'); window.localStorage.removeItem('refresh_token') })
    await signIn(page, STAGING_FE, email)
    await page.goto(`${STAGING_FE}/live-tracker`, { waitUntil: 'domcontentloaded' })
    await expect(page.getByTestId('live-tracker-cta')).toHaveCount(0)
    await page.goto(`${STAGING_FE}/live`, { waitUntil: 'domcontentloaded' })
    await expect(page.getByTestId('live-paywall')).toHaveCount(0)
    await shot(page, '09-staging-second-visit-unlocked')
  })
})

// ───────────────────────── Production: checkout only, NO payment ─────────────────────────
const production = RUN ? test.describe : test.describe.skip

production('@production-checkout-only live tracker checkout lands on Stripe', () => {
  test.describe.configure({ mode: 'serial' })
  test.use({ baseURL: PROD_FE })

  let ctx: BrowserContext
  let page: Page
  const email = `smoketest+${ts()}@coachlenz.com`

  test.beforeAll(async ({ browser }) => {
    ctx = await browser.newContext()
    page = await ctx.newPage()
  })
  test.afterAll(async () => { await ctx?.close() })

  test('a. register one fresh account via the UI', async () => {
    await registerNewUser(page, PROD_FE, email, `Smoke ${ts()}`)
    await shot(page, 'p01-prod-registered')
    console.log(`[production] test account email (delete later): ${email}`)
    // If email verification blocks the return to /live-tracker, the token is already
    // saved from register, so we can open /live-tracker directly in step b.
  })

  test('b. open /live-tracker and click buy', async () => {
    await page.goto(`${PROD_FE}/live-tracker`, { waitUntil: 'domcontentloaded' })
    const cta = page.getByTestId('live-tracker-cta')
    await expect(cta).toBeVisible()
    await expect(cta).toContainText('$7')
    await cta.click()
  })

  test('c. lands on checkout.stripe.com showing $7.00 — then STOP', async () => {
    await page.waitForURL(/checkout\.stripe\.com/, { timeout: 30_000 })
    await expect(page.locator('body')).toContainText('$7.00', { timeout: 20_000 })
    await shot(page, 'p02-prod-stripe-7usd')
    // HARD STOP: never enter a card, pay, refund, or make any live-mode Stripe API call.
  })
})
