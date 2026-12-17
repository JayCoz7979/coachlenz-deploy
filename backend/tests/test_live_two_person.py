"""
Two-person confirmation mode (Phase 2, PR B) — join code, join resolve, confirm/flag.

Direct-coroutine unit tests with stub DBs and monkeypatched loaders (the same slim
style as test_live_tracker.py's idempotency test): no real DB, no network, fast gate.
They pin the acceptance contract — join by code, wrong code rejected, bad role rejected,
and confirm/flag/unconfirm annotate extra_data without touching the play itself.
"""
import asyncio
from types import SimpleNamespace

import pytest

import backend.routers.live_two_person as tp

pytestmark = pytest.mark.unit

ORG = "00000000-0000-0000-0000-0000000000aa"
SID = "00000000-0000-0000-0000-0000000000bb"


class _StubDB:
    async def execute(self, *_a, **_k):
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))

    async def commit(self):
        pass

    async def refresh(self, *_a, **_k):
        pass


def _user():
    return SimpleNamespace(id="u1", organization_id=ORG, name="Coach", email="c@example.com")


def _org():
    return SimpleNamespace(id=ORG)


# ── join code ────────────────────────────────────────────────────────────────
def test_join_code_is_created_then_returned_idempotently(monkeypatch):
    game = SimpleNamespace(id=SID, organization_id=ORG)
    meta = SimpleNamespace(extra_data={})

    async def _load(db, sid, org_id):
        return game

    async def _meta(db, gid, org_id):
        return meta

    monkeypatch.setattr(tp, "_load_session", _load)
    monkeypatch.setattr(tp, "_meta_event", _meta)
    monkeypatch.setattr(tp, "flag_modified", lambda *a, **k: None)  # noop on plain stubs

    first = asyncio.run(tp.ensure_join_code(SID, user=_user(), _org=_org(), db=_StubDB()))
    code = first["join_code"]
    assert len(code) == tp.CODE_LEN
    assert all(c in tp._CODE_ALPHABET for c in code)          # unambiguous alphabet
    assert set(code).isdisjoint(set("01OIL"))                 # no look-alike chars
    assert meta.extra_data["join_code"] == code               # persisted on the meta event

    # a reload / second tap returns the SAME code (idempotent, no churn)
    second = asyncio.run(tp.ensure_join_code(SID, user=_user(), _org=_org(), db=_StubDB()))
    assert second["join_code"] == code


# ── join resolve ─────────────────────────────────────────────────────────────
def _join_db(games):
    class _DB(_StubDB):
        async def execute(self, *_a, **_k):
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: games))
    return _DB()


def test_join_resolves_code_case_insensitively_to_session_and_role(monkeypatch):
    game = SimpleNamespace(id=SID, organization_id=ORG, sport="basketball", opponent="Rival HS")
    meta = SimpleNamespace(extra_data={"join_code": "ABC234", "team_name": "Us"})

    async def _meta(db, gid, org_id):
        return meta

    monkeypatch.setattr(tp, "_meta_event", _meta)

    out = asyncio.run(tp.join_session(
        tp.JoinBody(code=" abc234 ", role="confirm"),
        user=_user(), _org=_org(), db=_join_db([game]),
    ))
    assert out["session_id"] == str(SID)
    assert out["role"] == "confirm"
    assert out["sport"] == "basketball"
    assert out["team_name"] == "Us"


def test_join_wrong_code_is_404(monkeypatch):
    game = SimpleNamespace(id=SID, organization_id=ORG, sport="basketball", opponent=None)
    meta = SimpleNamespace(extra_data={"join_code": "ABC234"})

    async def _meta(db, gid, org_id):
        return meta

    monkeypatch.setattr(tp, "_meta_event", _meta)

    with pytest.raises(tp.HTTPException) as ei:
        asyncio.run(tp.join_session(
            tp.JoinBody(code="ZZZ999", role="confirm"),
            user=_user(), _org=_org(), db=_join_db([game]),
        ))
    assert ei.value.status_code == 404


@pytest.mark.parametrize("role", ["", "coach", "split", "offense", "admin"])
def test_join_bad_role_is_422(role):
    with pytest.raises(tp.HTTPException) as ei:
        asyncio.run(tp.join_session(
            tp.JoinBody(code="ABC234", role=role),
            user=_user(), _org=_org(), db=_join_db([]),
        ))
    assert ei.value.status_code == 422


@pytest.mark.parametrize("role", ["confirm", "split_offense", "split_defense"])
def test_join_accepts_each_valid_role(monkeypatch, role):
    game = SimpleNamespace(id=SID, organization_id=ORG, sport="basketball", opponent=None)
    meta = SimpleNamespace(extra_data={"join_code": "ABC234"})
    monkeypatch.setattr(tp, "_meta_event", lambda *a, **k: _async(meta))
    out = asyncio.run(tp.join_session(
        tp.JoinBody(code="ABC234", role=role),
        user=_user(), _org=_org(), db=_join_db([game]),
    ))
    assert out["role"] == role


async def _async(v):
    return v


# ── confirm / flag / unconfirm ───────────────────────────────────────────────
def _confirm(monkeypatch, ev, body):
    async def _load(db, eid, org_id):
        return ev
    monkeypatch.setattr(tp, "_load_play", _load)
    monkeypatch.setattr(tp, "flag_modified", lambda *a, **k: None)  # noop on plain stubs
    # keep the assertions on extra_data; don't couple to real Event columns
    monkeypatch.setattr(tp, "_event_to_play", lambda e: {"confirm_status": (e.extra_data or {}).get("confirm_status")})
    return asyncio.run(tp.confirm_play("ev1", body, user=_user(), _org=_org(), db=_StubDB()))


def test_confirm_marks_confirmed_and_records_actor(monkeypatch):
    ev = SimpleNamespace(id="ev1", extra_data={"poss_event": {"kind": "shot"}})
    _confirm(monkeypatch, ev, tp.ConfirmBody(status="confirmed"))
    assert ev.extra_data["confirm_status"] == "confirmed"
    assert ev.extra_data["confirmed_by"] == "Coach"
    # the play's own payload is untouched (no points / possession change)
    assert ev.extra_data["poss_event"] == {"kind": "shot"}


def test_flag_stores_reason_both_devices_can_read(monkeypatch):
    ev = SimpleNamespace(id="ev1", extra_data={})
    _confirm(monkeypatch, ev, tp.ConfirmBody(status="flagged", note="wrong jersey?"))
    assert ev.extra_data["confirm_status"] == "flagged"
    assert ev.extra_data["confirm_note"] == "wrong jersey?"


def test_confirmed_clears_a_prior_flag_note(monkeypatch):
    ev = SimpleNamespace(id="ev1", extra_data={"confirm_status": "flagged", "confirm_note": "huh"})
    _confirm(monkeypatch, ev, tp.ConfirmBody(status="confirmed"))
    assert ev.extra_data["confirm_status"] == "confirmed"
    assert "confirm_note" not in ev.extra_data


def test_unconfirmed_clears_the_annotation(monkeypatch):
    ev = SimpleNamespace(id="ev1", extra_data={
        "confirm_status": "confirmed", "confirmed_by": "Coach", "shot_result": "made"})
    _confirm(monkeypatch, ev, tp.ConfirmBody(status="unconfirmed"))
    assert "confirm_status" not in ev.extra_data
    assert "confirmed_by" not in ev.extra_data
    assert ev.extra_data["shot_result"] == "made"   # play data preserved


def test_confirm_bad_status_is_422(monkeypatch):
    ev = SimpleNamespace(id="ev1", extra_data={})

    async def _load(db, eid, org_id):
        return ev
    monkeypatch.setattr(tp, "_load_play", _load)
    with pytest.raises(tp.HTTPException) as ei:
        asyncio.run(tp.confirm_play("ev1", tp.ConfirmBody(status="deleted"),
                                    user=_user(), _org=_org(), db=_StubDB()))
    assert ei.value.status_code == 422
