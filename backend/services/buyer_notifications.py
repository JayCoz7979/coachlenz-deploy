"""
$7 Live Tracker buyer delivery + buyer sequence kickoff (Resend).

Called by the Stripe webhook AFTER a paid $7 Live Tracker Checkout Session has
granted access, and ONLY when LIVE_TRACKER_BUYER_EMAIL_ENABLED is true. It runs
three Resend operations, each independently and each wrapped so a failure is
logged and swallowed. Nothing here can block, delay, or undo the purchase grant:
the webhook has already committed the grant and returned 200 before this runs
(FastAPI BackgroundTasks).

Three operations (in order, each best-effort):
  a. Send Email 1 of the buyer sequence ("Your Live Tracker is unlocked").
  b. Upsert the Resend contact, marking it a Live Tracker buyer.
  c. Emit the ``live_tracker.purchased`` event that starts the buyer sequence.

HONEST SCOPE NOTE: operation (a) with the built-in copy is a normal Resend
transactional send and works today. Operations (b) and (c), and the template
path of (a), target Resend features (custom contact properties, a published
transactional template, a custom-event endpoint) that depend on the Resend plan
and account setup. They are implemented to the agreed shape as short-timeout,
non-blocking best-effort calls; if Resend does not accept them they log one
warning and no-op. Verify them in Resend test mode before flipping the flag on.

Logging rule: on any failure, log ONE warning line identifying the Stripe
session id and a MASKED email. Never log the API key, a full email address, or a
full email body.
"""
import asyncio
import logging
from typing import Optional

import httpx
import resend

from backend.config import settings

logger = logging.getLogger(__name__)

# Per-call ceiling so a slow or hung Resend never holds the background task open.
_RESEND_TIMEOUT_S = 5.0
_RESEND_API_BASE = "https://api.resend.com"

# The event that starts the buyer sequence, and the CAN-SPAM postal footer.
LIVE_TRACKER_PURCHASED_EVENT = "live_tracker.purchased"
BUYER_EMAIL_SUBJECT = "Your Live Tracker is unlocked"
COMPANY_POSTAL = "Cosby AI Solutions LLC, 1036 Highway 72 East #1020, Athens, AL 35611"
# Resend substitutes this token with the recipient's one-click unsubscribe link
# for sends tied to a contact/template. Required in a promotional email footer.
RESEND_UNSUBSCRIBE_TOKEN = "{{{RESEND_UNSUBSCRIBE_URL}}}"


def _mask_email(email: Optional[str]) -> str:
    """Mask an address for logs: 'jay@gmail.com' -> 'j***@gmail.com'. Never log the
    full address. Falsy -> '(none)'."""
    addr = (email or "").strip()
    if "@" not in addr:
        return "(none)" if not addr else (addr[0] + "***")
    local, _, domain = addr.partition("@")
    head = local[0] if local else ""
    return f"{head}***@{domain}"


def _founder_from() -> str:
    """Same sending address as the founder welcome email: a real From on the verified
    domain so the buyer email delivers and a reply reaches Jay."""
    return f"Jay Cosby, CoachLenz <jay@{settings.RESEND_DOMAIN}>"


def live_tracker_url() -> str:
    base = (settings.LEAD_CONFIRM_BASE_URL or "https://app.coachlenz.com").rstrip("/")
    return f"{base}/live-tracker"


def _first_name(first_name: Optional[str]) -> str:
    return (first_name or "").strip().split(" ")[0] or "Coach"


# ── Pure payload builders (unit-tested directly; no network) ───────────────────
def _email1_builtin_html(first_name: str) -> str:
    """Placeholder built-in copy for Email 1. Jay supplies the final copy; the
    reference draft also lives in docs/emails/live-tracker-buyer-e1.html."""
    first = _first_name(first_name)
    url = live_tracker_url()
    return (
        f"<p>Hey {first},</p>"
        f"<p>Your CoachLenz Live Tracker is unlocked. Chart your next game live and get "
        f"the Halftime Sheet built for you at the break.</p>"
        f"<p><a href='{url}' style='display:inline-block;padding:12px 22px;background:#1a5c2a;"
        f"color:#fff;border-radius:8px;text-decoration:none;font-weight:600'>Open the Live Tracker</a></p>"
        f"<p>Reply to this email any time, it reaches me.</p>"
        f"<p>Jay Cosby<br/>Founder, CoachLenz</p>"
        f"<hr style='border:none;border-top:1px solid #ddd;margin:20px 0 10px'/>"
        f"<p style='color:#666;font-size:12px'>{COMPANY_POSTAL}</p>"
        f"<p style='color:#666;font-size:12px'><a href='{RESEND_UNSUBSCRIBE_TOKEN}'>Unsubscribe</a></p>"
        f"<p style='color:#666;font-size:12px'>Powered by "
        f"<a href='https://cosbyaisolutions.com'>Cosby AI Solutions</a></p>"
    )


def _email1_builtin_text(first_name: str) -> str:
    first = _first_name(first_name)
    url = live_tracker_url()
    return (
        f"Hey {first},\n\n"
        f"Your CoachLenz Live Tracker is unlocked. Chart your next game live and get the "
        f"Halftime Sheet built for you at the break.\n\n"
        f"Open the Live Tracker: {url}\n\n"
        f"Reply to this email any time, it reaches me.\n\n"
        f"Jay Cosby, Founder, CoachLenz\n\n"
        f"{COMPANY_POSTAL}\n"
        f"Unsubscribe: {RESEND_UNSUBSCRIBE_TOKEN}\n"
        f"Powered by Cosby AI Solutions (https://cosbyaisolutions.com)\n"
    )


def _email1_payload(email: str, first_name: str) -> dict:
    """The Resend Emails.send payload for Email 1. Template path when a published
    template id is configured; otherwise built-in HTML + text."""
    tid = (settings.RESEND_TEMPLATE_LIVE_TRACKER_BUYER_E1 or "").strip()
    base = {
        "from": _founder_from(),
        "to": email,
        "subject": BUYER_EMAIL_SUBJECT,
        "headers": {"List-Unsubscribe": f"<{RESEND_UNSUBSCRIBE_TOKEN}>"},
    }
    if tid:
        # Published template + merge variables. Resend renders the copy and the
        # unsubscribe link from the template.
        base["template"] = tid
        base["variables"] = {
            "USER_FIRST_NAME": _first_name(first_name),
            "LIVE_TRACKER_URL": live_tracker_url(),
        }
    else:
        base["html"] = _email1_builtin_html(first_name)
        base["text"] = _email1_builtin_text(first_name)
    return base


def _contact_payload(email: str, first_name: str, purchased_at: Optional[str]) -> dict:
    """Resend contact upsert payload. Marks the contact a Live Tracker buyer. We do
    NOT send first_name on update so an existing contact's name is never overwritten;
    it is included only as a create hint via `first_name_if_new`."""
    return {
        "email": email,
        "unsubscribed": False,
        "buyer_live_tracker": True,
        "purchased_at": purchased_at,
        "first_name_if_new": _first_name(first_name),
    }


def _event_payload(purchased_at: Optional[str]) -> dict:
    return {"purchased_at": purchased_at, "product": "live_tracker", "source": "stripe_webhook"}


# ── Resend operation seams (patched in tests; best-effort in prod) ─────────────
def _auth_headers() -> dict:
    return {"Authorization": f"Bearer {settings.RESEND_API_KEY}", "Content-Type": "application/json"}


async def _send_buyer_email_1(email: str, first_name: str) -> None:
    """Operation (a): exactly one Resend email send. resend.Emails.send is sync, so it
    runs in a worker thread under a hard 5s timeout."""
    payload = _email1_payload(email, first_name)
    await asyncio.wait_for(asyncio.to_thread(resend.Emails.send, payload), timeout=_RESEND_TIMEOUT_S)


async def _upsert_buyer_contact(email: str, first_name: str, purchased_at: Optional[str]) -> None:
    """Operation (b): mark the Resend contact a Live Tracker buyer. Best-effort HTTP
    POST; no segment/audience is created or changed."""
    payload = _contact_payload(email, first_name, purchased_at)
    async with httpx.AsyncClient(timeout=_RESEND_TIMEOUT_S) as client:
        resp = await client.post(
            f"{_RESEND_API_BASE}/contacts", headers=_auth_headers(), json=payload,
        )
        resp.raise_for_status()


async def _emit_purchased_event(email: str, purchased_at: Optional[str]) -> None:
    """Operation (c): fire the live_tracker.purchased event that starts the buyer
    sequence. Best-effort HTTP POST."""
    payload = {"event": LIVE_TRACKER_PURCHASED_EVENT, "email": email, "data": _event_payload(purchased_at)}
    async with httpx.AsyncClient(timeout=_RESEND_TIMEOUT_S) as client:
        resp = await client.post(
            f"{_RESEND_API_BASE}/events", headers=_auth_headers(), json=payload,
        )
        resp.raise_for_status()


async def notify_live_tracker_buyer(
    email: Optional[str],
    first_name: Optional[str],
    purchased_at: Optional[str],
    *,
    session_id: Optional[str] = None,
) -> None:
    """Run the three buyer operations, each in its own try/except. Never raises.

    session_id is used only to identify a failure in the warning line (it is not part
    of the agreed public signature email/first_name/purchased_at, hence keyword-only).
    """
    if not email:
        logger.warning("[buyer_notify] no buyer email for Stripe session %s; Resend skipped", session_id)
        return
    masked = _mask_email(email)

    try:
        await _send_buyer_email_1(email, first_name)
    except Exception:
        logger.warning("[buyer_notify] Email 1 failed for Stripe session %s (%s)", session_id, masked)

    try:
        await _upsert_buyer_contact(email, first_name, purchased_at)
    except Exception:
        logger.warning("[buyer_notify] contact upsert failed for Stripe session %s (%s)", session_id, masked)

    try:
        await _emit_purchased_event(email, purchased_at)
    except Exception:
        logger.warning("[buyer_notify] purchased event failed for Stripe session %s (%s)", session_id, masked)
