"""Read-only CoachLenz CRM view for the platform-admin back office.

The CRM lives in Lovable Cloud (the marketing site's database). This service pulls its
admin snapshot server to server with the shared CRM admin key and shapes it for the
back office page. Nothing here writes, sends, or edits anything in the CRM.

Secrets: the key is read from settings and sent as a Bearer header. It is never put in
a response, an exception message, or a log line.
"""
from __future__ import annotations

from typing import Any, Optional

import httpx

LEAD_MAGNET_PREFIX = "lead_magnet:"
_MAX_TAG_LEN = 80


class CrmUnavailable(Exception):
    """The CRM feed could not be read. `reason` is safe to show to the admin."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def is_configured(token: str, base_url: str) -> bool:
    return bool(token and len(token) >= 24 and base_url.startswith("https://"))


async def fetch_snapshot(base_url: str, token: str, client: Optional[httpx.AsyncClient] = None) -> dict:
    """GET {base_url}/api/crm/admin-snapshot with the Bearer key. Raises CrmUnavailable."""
    if not is_configured(token, base_url):
        raise CrmUnavailable("not_configured")
    url = base_url.rstrip("/") + "/api/crm/admin-snapshot"
    own = client is None
    c = client or httpx.AsyncClient(timeout=httpx.Timeout(10.0), follow_redirects=False)
    try:
        resp = await c.get(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    except httpx.HTTPError:
        raise CrmUnavailable("unreachable") from None
    finally:
        if own:
            await c.aclose()
    if resp.status_code == 404:
        # Wrong key, or the feed route is not deployed on the CRM site yet.
        raise CrmUnavailable("rejected_or_not_deployed")
    if resp.status_code != 200:
        raise CrmUnavailable("upstream_error")
    try:
        data = resp.json()
    except ValueError:
        raise CrmUnavailable("bad_response") from None
    if not isinstance(data, dict):
        raise CrmUnavailable("bad_response")
    return data


def welcome_status(row: dict) -> str:
    """sent, failed, or not_sent. A recorded error wins over an older send."""
    if row.get("last_email_error"):
        return "failed"
    if row.get("welcome_sent_at"):
        return "sent"
    return "not_sent"


def _lead_magnets(tags: list) -> list:
    return sorted({t[len(LEAD_MAGNET_PREFIX):] for t in tags if t.startswith(LEAD_MAGNET_PREFIX)})


def _contact(row: dict) -> dict:
    tags = [str(t) for t in (row.get("tags") or []) if isinstance(t, str)]
    name = " ".join(p for p in (row.get("first_name"), row.get("last_name")) if p)
    return {
        "name": name,
        "email": row.get("email") or "",
        "role": row.get("role"),
        "sports": list(row.get("sports") or []),
        "tags": tags,
        "joined_date": row.get("joined_date"),
        "source_lead_magnets": _lead_magnets(tags),
        "first_source": row.get("first_source"),
        "status": row.get("status"),
        "welcome_status": welcome_status(row),
        "welcome_sent_at": row.get("welcome_sent_at"),
        "last_email_error": row.get("last_email_error"),
        "is_buyer": bool(row.get("is_buyer")),
    }


BUYER_FIELDS = ("email", "first_name", "purchases", "total_cents", "products", "first_purchase_at", "attributed_code")
REFERRAL_FIELDS = ("email", "first_name", "code", "referrals", "qualified_referrals", "points")
INFLUENCER_FIELDS = ("display_name", "email", "primary_platform", "channel_url", "audience_size", "status", "signups", "buyers")


def _pick(rows, fields) -> list:
    """Only the columns the page shows, so a new CRM column never reaches the browser by accident."""
    return [{f: r.get(f) for f in fields} for r in (rows or []) if isinstance(r, dict)]


def _clean_filter(v: Optional[str]) -> Optional[str]:
    v = (v or "").strip().lower()
    return v[:_MAX_TAG_LEN] if v else None


def _counts(contacts: list, snapshot: dict) -> dict:
    by_tag: dict = {}
    by_magnet: dict = {}
    by_welcome = {"sent": 0, "failed": 0, "not_sent": 0}
    for c in contacts:
        for t in set(c["tags"]):
            by_tag[t] = by_tag.get(t, 0) + 1
        for m in c["source_lead_magnets"]:
            by_magnet[m] = by_magnet.get(m, 0) + 1
        by_welcome[c["welcome_status"]] += 1
    snap_counts = snapshot.get("counts") if isinstance(snapshot.get("counts"), dict) else {}
    return {
        "contacts_total": snap_counts.get("contacts", len(contacts)),
        "subscribed_total": snap_counts.get("subscribed", 0),
        "buyers": len(snapshot.get("buyers") or []),
        "referrers": len(snapshot.get("referrers") or []),
        "influencers": len(snapshot.get("influencers") or []),
        "by_tag": dict(sorted(by_tag.items())),
        "by_lead_magnet": dict(sorted(by_magnet.items())),
        "by_welcome_status": by_welcome,
    }


def build_view(snapshot: dict, tag: Optional[str] = None, lead_magnet: Optional[str] = None) -> dict:
    """Shape the CRM snapshot for the page. Counts are over the rows loaded (the feed
    sends the newest 500), the contact total is exact. Filters narrow the contact list
    only; the counts always describe everyone loaded so the filter menus stay usable."""
    contacts = [_contact(r) for r in (snapshot.get("contacts") or []) if isinstance(r, dict)]
    counts = _counts(contacts, snapshot)
    tag_f, magnet_f = _clean_filter(tag), _clean_filter(lead_magnet)
    shown = contacts
    if tag_f:
        shown = [c for c in shown if tag_f in {t.lower() for t in c["tags"]}]
    if magnet_f:
        shown = [c for c in shown if magnet_f in c["source_lead_magnets"]]
    return {
        "configured": True,
        "read_only": True,
        "counts": counts,
        "filters": {"tag": tag_f, "lead_magnet": magnet_f},
        "contacts": shown,
        "contacts_shown": len(shown),
        "buyers": _pick(snapshot.get("buyers"), BUYER_FIELDS),
        "referrals": _pick(snapshot.get("referrers"), REFERRAL_FIELDS),
        "influencers": _pick(snapshot.get("influencers"), INFLUENCER_FIELDS),
    }
