# Stripe billing: TEST-mode setup and test plan (issue #306)

TEST mode only. Never commit a key; paste `STRIPE_SECRET_KEY` (`sk_test_...`),
`STRIPE_PUBLISHABLE_KEY` (`pk_test_...`) and `STRIPE_WEBHOOK_SECRET` (`whsec_...`)
into the backend env (Railway) yourself. Price IDs are read from env only (see
`backend/.env.example` for the TEST-mode values).

## Endpoints (FastAPI backend)

| Purpose | Route | Notes |
|---|---|---|
| Plan checkout | `POST /billing/checkout` `{tier: coach\|athletic_dept, success_url, cancel_url}` | mode=subscription |
| Bundle checkout | `POST /credits/checkout` `{bundle: starter\|sideline\|season\|program\|department, success_url, cancel_url}` | mode=payment |
| Customer Portal | `POST /billing/portal` | returns to `/settings/billing` |
| Webhook | `POST /billing/webhook` | this app's equivalent of `/api/stripe/webhook` |

Every Checkout Session: `allow_promotion_codes=true` (a code can be typed at Stripe's
hosted page; nothing is auto-applied or shown in the UI), no `automatic_tax`, metadata
`product_line=coachlenz`, `plan=...` or `bundle=...`, `user_id`, plus `org_id`
(credits live in the org wallet).

## Dashboard setup (test mode)

1. **Webhook endpoint**: `https://<backend-host>/billing/webhook`
   (production backend: `https://coachlenz-backend-production.up.railway.app/billing/webhook`).
   Select exactly these events:
   - `checkout.session.completed`
   - `invoice.paid`
   - `invoice.payment_failed`
   - `customer.subscription.updated`
   - `customer.subscription.deleted`

   Copy its signing secret into `STRIPE_WEBHOOK_SECRET`. (The handler also accepts the
   older `invoice.payment_succeeded` as an alias; do not register both.)
2. **Customer Portal** (Settings → Billing → Customer portal): enable payment method
   update, invoice history, and subscription cancellation ("Cancel anytime"). Save.
3. **HASLER3FREE**: the coupon / promotion code must be restricted to the Coach product
   (Coupon → "Apply to specific products" = Coach). That restriction is what makes Stripe
   reject it on Athletic Dept; the app does not special-case the code.

## Credit rules (unchanged wallet, `backend/services/credits.py`)

- `included` = monthly plan credits; RESET (not added) to 9 (Coach) / 29 (AD) on
  checkout and on each `invoice.paid`. No rollover.
- `purchased` = bundle credits; only changed by purchases, spends, refunds. Never
  touched by renewals; kept on cancellation.
- Spend order: `included` first, then `purchased`.
- Live Game Logger never uses credits and never touches Stripe.

## Test plan (card 4242 4242 4242 4242, any future date, any CVC)

Check balances with `GET /credits` (`included`, `purchased`) and plan with
`GET /billing/status`.

1. **Coach checkout**: Settings → Billing → Coach. Pay. Expect `stripe_status=active`,
   `tier=coach`, `included=9`.
2. **Coach + HASLER3FREE**: fresh test account, Coach checkout, click "Add promotion
   code", enter `HASLER3FREE`. Total must show **$0.00**. Complete. Expect the same as (1).
3. **Athletic Dept + HASLER3FREE**: Athletic Dept checkout, enter `HASLER3FREE`. Stripe
   must reject it ("This code is invalid" / not applicable). No session completes.
4. **Starter bundle**: buy Starter. Expect `purchased` +30, `included` unchanged, a
   `purchase` row in the history.
5. **Renewal (`invoice.paid`)**: spend a few credits (or note balances), then on the
   subscription's test clock advance one month (Dashboard → Billing → Test clocks), or
   `stripe trigger invoice.paid` against a test-clock customer. Expect `included` back to
   9 (Coach) / 29 (AD); `purchased` unchanged.
6. **Failed payment**: attach card `4000 0000 0000 0341` (attaches, then fails on charge)
   as default via the Portal, advance the test clock to the next cycle. Expect
   `stripe_status=past_due`, no credit change.
7. **Cancel via Portal**: Settings → Billing → Manage billing → Cancel. With
   "cancel at period end", status stays `active` until the period ends (advance the test
   clock); with immediate cancel, `customer.subscription.deleted` fires. Expect
   `tier=trial`, `is_trial=false` (plan `free`, Live Game Logger only), `included=0`,
   `purchased` unchanged.

Redelivering any event from the Dashboard ("Resend") must not double-apply it
(idempotent by event id, `processed_stripe_events`).
