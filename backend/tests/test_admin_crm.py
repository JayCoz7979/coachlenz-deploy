"""
Admin back office CRM view (GET /admin/crm): only the platform admin may read it.

The real `require_admin` gate stays in place; only the identity lookups are replaced.
Covers: a coach / school owner (per-org role "owner") is denied, a logged-out caller is
denied, an allowlisted admin and a platform-tier org are allowed, the CRM is never read
for a denied caller, the CRM key never appears in a response or an error, and the view
is read-only (no write verbs on the route).
"""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.config import settings
from backend.main import app
from backend.models.base import get_db
from backend.routers import admin as admin_router
from backend.services import crm_admin
from backend.services.auth import get_current_org, get_current_user

KEY = "crm-admin-key-" + "k" * 30  # placeholder, never a real credential

SNAPSHOT = {
    "contacts": [
        {"email": "coach@example.com", "first_name": "Sam", "last_name": "Lee", "role": "head_coach",
         "sports": ["basketball"], "tags": ["lead_magnet:game_tracker", "joined:2026-12-04"],
         "joined_date": "2026-12-04", "first_source": "game_tracker", "status": "subscribed",
         "welcome_sent_at": "2026-12-04T20:00:00Z", "last_email_error": None, "is_buyer": False},
        {"email": "ad@example.com", "first_name": "Pat", "last_name": None, "role": "athletic_director",
         "sports": ["football", "basketball"], "tags": ["lead_magnet:stat_kit"],
         "joined_date": "2026-12-03", "first_source": "stat_kit", "status": "subscribed",
         "welcome_sent_at": None, "last_email_error": "domain not verified", "is_buyer": False},
        {"email": "new@example.com", "first_name": "Jo", "role": None, "sports": [], "tags": [],
         "joined_date": "2026-12-04", "first_source": "direct", "status": "subscribed",
         "welcome_sent_at": None, "last_email_error": None, "is_buyer": True},
    ],
    "buyers": [{"email": "new@example.com", "purchases": 1, "total_cents": 700, "contact_id": "c-1", "any_live": False}],
    "referrers": [],
    "influencers": [{"display_name": "Coach K", "email": "k@example.com", "commission_value": 10, "revenue_cents": 0, "codes": ["K1"], "status": "applied"}],
    "rewardRules": [],
    "counts": {"contacts": 3, "subscribed": 3, "buyers": 1, "referrers": 0, "influencers": 0},
}


def _user(email="someone@example.com", role="owner", org_id="org-1"):
    return SimpleNamespace(id="u-" + email, email=email, role=role, organization_id=org_id, is_active=True)


def _org(admin_level=None, org_id="org-1"):
    return SimpleNamespace(id=org_id, admin_level=admin_level)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_EMAILS", "jason@example.com")
    monkeypatch.setattr(settings, "CRM_ADMIN_TOKEN", KEY)
    monkeypatch.setattr(settings, "CRM_ADMIN_URL", "https://crm.example.com")
    calls = []

    async def fake_fetch(base_url, token, client=None):
        calls.append((base_url, token))
        return SNAPSHOT

    monkeypatch.setattr(crm_admin, "fetch_snapshot", fake_fetch)
    app.dependency_overrides[get_db] = lambda: None
    c = TestClient(app, raise_server_exceptions=False)
    c.calls = calls
    yield c
    app.dependency_overrides.clear()


def _as(user, org):
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_current_org] = lambda: org


def test_logged_out_is_denied_and_crm_not_read(client):
    r = client.get("/admin/crm")
    assert r.status_code in (401, 403)
    assert client.calls == []


def test_coach_or_school_owner_is_denied_and_crm_not_read(client):
    # role "owner" is per-org: every customer owns their own org. It must not unlock /admin.
    _as(_user(role="owner"), _org(admin_level=None))
    r = client.get("/admin/crm")
    assert r.status_code == 404
    assert "coach@example.com" not in r.text
    assert client.calls == []


@pytest.mark.parametrize("level", ["", "school", "athletic_dept", "admin", "PLATFORM-ish"])
def test_non_platform_admin_levels_are_denied(client, level):
    _as(_user(), _org(admin_level=level))
    assert client.get("/admin/crm").status_code == 404
    assert client.calls == []


def test_filters_do_not_bypass_the_gate(client):
    _as(_user(), _org())
    r = client.get("/admin/crm?tag=lead_magnet:game_tracker&lead_magnet=game_tracker")
    assert r.status_code == 404
    assert client.calls == []


def test_allowlisted_admin_email_is_allowed(client):
    _as(_user(email="Jason@Example.com"), _org())
    r = client.get("/admin/crm")
    assert r.status_code == 200
    body = r.json()
    assert r.headers.get("cache-control") == "no-store"
    assert body["read_only"] is True and body["configured"] is True
    assert body["counts"]["contacts_total"] == 3
    assert [c["email"] for c in body["contacts"]] == ["coach@example.com", "ad@example.com", "new@example.com"]
    assert client.calls == [("https://crm.example.com", KEY)]


@pytest.mark.parametrize("level", ["platform", "super", " Super "])
def test_platform_tier_org_is_allowed(client, level):
    _as(_user(), _org(admin_level=level))
    assert client.get("/admin/crm").status_code == 200


def test_response_never_contains_the_crm_key(client):
    _as(_user(email="jason@example.com"), _org())
    assert KEY not in client.get("/admin/crm").text


def test_filter_by_tag_and_lead_magnet(client):
    _as(_user(email="jason@example.com"), _org())
    by_tag = client.get("/admin/crm?tag=lead_magnet:stat_kit").json()
    assert [c["email"] for c in by_tag["contacts"]] == ["ad@example.com"]
    by_magnet = client.get("/admin/crm?lead_magnet=game_tracker").json()
    assert [c["email"] for c in by_magnet["contacts"]] == ["coach@example.com"]
    both = client.get("/admin/crm?tag=joined:2026-12-04&lead_magnet=stat_kit").json()
    assert both["contacts"] == []
    # counts always describe everyone loaded, so the filter menus keep working
    assert by_tag["counts"]["by_lead_magnet"] == {"game_tracker": 1, "stat_kit": 1}


def test_route_is_read_only():
    methods = set()
    for route in app.routes:
        if getattr(route, "path", "") == "/admin/crm":
            methods |= set(route.methods)
    assert methods == {"GET"}


def test_not_configured_shows_an_empty_state_without_calling_out(monkeypatch, client):
    monkeypatch.setattr(settings, "CRM_ADMIN_TOKEN", "")
    _as(_user(email="jason@example.com"), _org())
    r = client.get("/admin/crm")
    assert r.status_code == 200
    assert r.json() == {"configured": False, "read_only": True, "reason": "not_configured"}
    assert client.calls == []


def test_upstream_failure_is_reported_without_the_key(monkeypatch, client):
    async def boom(base_url, token, client=None):
        raise crm_admin.CrmUnavailable("rejected_or_not_deployed")

    monkeypatch.setattr(crm_admin, "fetch_snapshot", boom)
    _as(_user(email="jason@example.com"), _org())
    r = client.get("/admin/crm")
    assert r.status_code == 200
    assert r.json()["unavailable"] is True and r.json()["reason"] == "rejected_or_not_deployed"
    assert KEY not in r.text


# ── service ───────────────────────────────────────────────────────────────────

def test_welcome_status():
    assert crm_admin.welcome_status({"welcome_sent_at": "x"}) == "sent"
    assert crm_admin.welcome_status({"welcome_sent_at": "x", "last_email_error": "bad"}) == "failed"
    assert crm_admin.welcome_status({}) == "not_sent"


def test_view_fields_and_empty_snapshot():
    v = crm_admin.build_view(SNAPSHOT)
    first = v["contacts"][0]
    assert first["name"] == "Sam Lee" and first["role"] == "head_coach"
    assert first["sports"] == ["basketball"] and first["joined_date"] == "2026-12-04"
    assert first["source_lead_magnets"] == ["game_tracker"] and first["welcome_status"] == "sent"
    assert v["contacts"][1]["welcome_status"] == "failed"
    assert v["contacts"][1]["last_email_error"] == "domain not verified"
    assert v["counts"]["by_welcome_status"] == {"sent": 1, "failed": 1, "not_sent": 1}
    empty = crm_admin.build_view({})
    assert empty["contacts"] == [] and empty["buyers"] == [] and empty["referrals"] == []
    assert empty["influencers"] == [] and empty["counts"]["contacts_total"] == 0


def _mock_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_fetch_sends_bearer_and_reads_snapshot():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        seen["url"] = str(request.url)
        seen["method"] = request.method
        return httpx.Response(200, json=SNAPSHOT)

    out = asyncio.run(crm_admin.fetch_snapshot("https://crm.example.com/", KEY, client=_mock_client(handler)))
    assert out["counts"]["contacts"] == 3
    assert seen == {"auth": f"Bearer {KEY}", "url": "https://crm.example.com/api/crm/admin-snapshot", "method": "GET"}


@pytest.mark.parametrize("status,reason", [(404, "rejected_or_not_deployed"), (500, "upstream_error"), (302, "upstream_error")])
def test_fetch_errors_never_carry_the_key(status, reason):
    with pytest.raises(crm_admin.CrmUnavailable) as e:
        asyncio.run(crm_admin.fetch_snapshot("https://crm.example.com", KEY, client=_mock_client(lambda r: httpx.Response(status))))
    assert e.value.reason == reason and KEY not in str(e.value)


def test_fetch_refuses_unconfigured_or_plain_http():
    for base, key in [("https://crm.example.com", ""), ("https://crm.example.com", "short"), ("http://crm.example.com", KEY)]:
        with pytest.raises(crm_admin.CrmUnavailable) as e:
            asyncio.run(crm_admin.fetch_snapshot(base, key))
        assert e.value.reason == "not_configured"


def test_fetch_unreachable_and_garbage():
    def down(request):
        raise httpx.ConnectError("boom")

    with pytest.raises(crm_admin.CrmUnavailable) as e:
        asyncio.run(crm_admin.fetch_snapshot("https://crm.example.com", KEY, client=_mock_client(down)))
    assert e.value.reason == "unreachable"
    with pytest.raises(crm_admin.CrmUnavailable) as e:
        asyncio.run(crm_admin.fetch_snapshot("https://crm.example.com", KEY, client=_mock_client(lambda r: httpx.Response(200, content=b"<html>"))))
    assert e.value.reason == "bad_response"


def test_list_tabs_only_carry_whitelisted_columns():
    v = crm_admin.build_view(SNAPSHOT)
    assert set(v["buyers"][0]) == set(crm_admin.BUYER_FIELDS)
    assert "contact_id" not in v["buyers"][0] and "any_live" not in v["buyers"][0]
    assert set(v["influencers"][0]) == set(crm_admin.INFLUENCER_FIELDS)
    for hidden in ("commission_value", "revenue_cents", "codes"):
        assert hidden not in v["influencers"][0]


def test_me_reports_platform_admin_with_the_same_rule(monkeypatch):
    from backend.routers import me as me_router
    from backend.routers.me import get_me
    monkeypatch.setattr(settings, "ADMIN_EMAILS", "jason@example.com")
    for helper in ("is_trial_active", "get_trial_days_remaining", "plan_for"):
        monkeypatch.setattr(me_router, helper, lambda org: None)
    def me(user, org):
        u = SimpleNamespace(name="x", phone=None, phone_verified=False, email_verified=True,
                            marketing_opt_in=False, avatar_url=None, **vars(user))
        o = SimpleNamespace(name="o", slug="o", subscription_tier="coach", is_trial=False,
                            has_coach_tenure_access=False, trial_ends_at=None, **vars(org))
        return asyncio.run(get_me(user=u, org=o))["is_platform_admin"]
    assert me(_user(email="jason@example.com"), _org()) is True
    assert me(_user(), _org(admin_level="super")) is True
    assert me(_user(), _org(admin_level="school")) is False
    assert me(_user(), _org(admin_level=None)) is False
