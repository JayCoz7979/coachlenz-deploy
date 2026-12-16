"""
HTTP integration tests for the scouting API — the plumbing unit tests can't reach.

Drives the REAL FastAPI app through httpx.ASGITransport against a throwaway SQLite
database, minting REAL JWTs so the auth path is exercised end to end. The Postgres-
only column types (UUID / JSONB / ARRAY) are swapped to SQLite-friendly equivalents
test-side so the same models run unmodified.

Covers the request -> DB -> response path for: session create (server-set analyst
identity), play entry, RBAC (cross-analyst denial, non-reviewer 403, self-review
403, reviewer sign-off flips Gate 2), sessions RLS, analyze (ARRAY + Job), owner
role assignment, and the four report export formats.

Run:  python -m backend.tests.test_api_integration
"""
import os
import uuid
import asyncio
import tempfile
import pathlib
from datetime import datetime

from cryptography.fernet import Fernet

# ── env MUST be set before importing backend.config (imported via models.base) ──
_DB = pathlib.Path(tempfile.gettempdir()) / "coachlenz_itest.db"
if _DB.exists():
    _DB.unlink()
# This suite manages its own throwaway SQLite DB — force it even if an ambient
# DATABASE_URL (e.g. the Postgres one the other tests use) is already set.
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB.as_posix()}"
os.environ.setdefault("SECRET_KEY", "itest-secret")
os.environ.setdefault("ANTHROPIC_API_KEY", "itest")
os.environ.setdefault("FERNET_KEY", Fernet.generate_key().decode())

# Test-only deps (SQLite driver + the web stack). Prod runs Postgres, so aiosqlite
# is not in requirements.txt — install it to run this suite.
try:
    import aiosqlite  # noqa: F401
    import fastapi  # noqa: F401
    import httpx  # noqa: F401
except ImportError as _e:  # pragma: no cover
    raise SystemExit(
        f"Integration test needs test deps (missing: {_e.name}). "
        f"Install with: pip install fastapi aiosqlite httpx"
    )

from sqlalchemy import CHAR, JSON as SAJSON, TypeDecorator, select, update  # noqa: E402
from httpx import AsyncClient, ASGITransport  # noqa: E402


class GUID(TypeDecorator):
    """UUID <-> CHAR(36) so the Postgres UUID columns work on SQLite."""
    impl = CHAR(36)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return None if value is None else str(value)

    def process_result_value(self, value, dialect):
        return None if value is None else uuid.UUID(str(value))


# Build a SLIM app that mounts the REAL routers under test — this avoids importing
# backend.main, which pulls in every background worker and its heavy deps (boto3,
# twilio, playwright, ...). The routers, services, auth, and DB are all real.
from fastapi import FastAPI  # noqa: E402
import backend.models.base as _models_base  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine  # noqa: E402

# Pytest collection imports other test modules first, and those import backend
# while DATABASE_URL is still the placeholder Postgres URL. Settings and the
# engine are then already built. Point every captured handle at this file's
# SQLite database before any request or worker runs.
def _force_harness_sqlite():
    import sys
    url = os.environ["DATABASE_URL"]
    if str(_models_base.engine.url).startswith("sqlite"):
        return
    old_engine = _models_base.engine
    old_sessions = _models_base.AsyncSessionLocal
    new_engine = create_async_engine(url, echo=False)
    new_sessions = async_sessionmaker(new_engine, class_=AsyncSession, expire_on_commit=False)
    _models_base.engine = new_engine
    _models_base.AsyncSessionLocal = new_sessions
    for mod in list(sys.modules.values()):
        if mod is None:
            continue
        if getattr(mod, "engine", None) is old_engine:
            mod.engine = new_engine
        if getattr(mod, "AsyncSessionLocal", None) is old_sessions:
            mod.AsyncSessionLocal = new_sessions

_force_harness_sqlite()
# Settings is built at first import. If that happened before this file set
# FERNET_KEY, report encryption would fail closed. Copy the harness key over.
from backend.config import settings as _settings  # noqa: E402
if not _settings.FERNET_KEY:
    _settings.FERNET_KEY = os.environ["FERNET_KEY"]
Base = _models_base.Base
engine = _models_base.engine
AsyncSessionLocal = _models_base.AsyncSessionLocal
from backend.models.organization import Organization  # noqa: E402
from backend.models.user import User  # noqa: E402
from backend.models.game import Game  # noqa: E402
from backend.models.event import Event  # noqa: E402
from backend.models.report import TendencyReport  # noqa: E402
from backend.models.job import Job  # noqa: E402
from backend.models.agent_log import AgentLog  # noqa: E402
from backend.models.clip import Clip  # noqa: E402
from backend.models.team import Team  # noqa: E402
from backend.models.roster import RosterPlayer  # noqa: E402
from backend.models.grade_annotation import GradeAnnotation  # noqa: E402
from backend.models.comms import Playlist, PlaylistClip  # noqa: E402
from backend.models.report_chat import ReportChatMessage  # noqa: E402
from backend.models.source_connection import SourceConnection  # noqa: E402
from backend.models.legal import LegalAcceptance  # noqa: E402
from backend.models.live_session_state import LiveSessionState  # noqa: E402
from backend.services.legal import DOCUMENT_VERSIONS  # noqa: E402
from backend.services.auth import hash_password, create_access_token  # noqa: E402
from backend.services.encryption import encrypt_json  # noqa: E402
from backend.routers import scout_football, reports, scout, events, games  # noqa: E402
# PII-bearing routers, mounted so the tenant-isolation sweep exercises the real
# handlers. None of these pull in twilio/playwright at import (verified). clips
# and upload import boto3 (a prod dependency) but do not open a network call
# unless a route actually presigns.
from backend.routers import roster, grades, playlists, report_chat, connections  # noqa: E402
from backend.routers import jobs, live_game, ai_detect, clips, upload, ingest, admin  # noqa: E402

app = FastAPI()
app.include_router(scout_football.router)
app.include_router(reports.router)
app.include_router(scout.router)
app.include_router(events.router)
app.include_router(games.router)
app.include_router(roster.router)
app.include_router(grades.router)
app.include_router(playlists.router)
app.include_router(report_chat.router)
app.include_router(connections.router)
app.include_router(jobs.router)
app.include_router(live_game.router)
app.include_router(ai_detect.router)
app.include_router(clips.router)
app.include_router(upload.router)
app.include_router(ingest.router)
app.include_router(admin.router)


@app.get("/health")
async def _health():
    return {"status": "ok"}


TABLES = [Organization.__table__, User.__table__, Game.__table__,
          Event.__table__, TendencyReport.__table__, Job.__table__, AgentLog.__table__,
          Clip.__table__, Team.__table__, RosterPlayer.__table__, GradeAnnotation.__table__,
          Playlist.__table__, PlaylistClip.__table__, ReportChatMessage.__table__,
          SourceConnection.__table__, LegalAcceptance.__table__, LiveSessionState.__table__]

# Swap the Postgres-only types on just the tables we create.
for _t in TABLES:
    for _col in _t.columns:
        cls = _col.type.__class__.__name__
        if cls == "UUID":
            _col.type = GUID()
        elif cls == "JSONB":
            _col.type = SAJSON()
        elif cls == "ARRAY":
            _col.type = SAJSON()

ids = {}


async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=TABLES))
    async with AsyncSessionLocal() as db:
        org = Organization(name="Test HS", slug=f"test-{uuid.uuid4().hex[:8]}", is_trial=False)
        db.add(org)
        await db.flush()
        analyst = User(organization_id=org.id, name="Coach Analyst", email="analyst@x.com",
                       hashed_password=hash_password("x"), role="member")
        reviewer = User(organization_id=org.id, name="Coach Reviewer", email="rev@x.com",
                        hashed_password=hash_password("x"), role="owner")
        other = User(organization_id=org.id, name="Other Analyst", email="other@x.com",
                     hashed_password=hash_password("x"), role="member")
        db.add_all([analyst, reviewer, other])
        await db.flush()
        # Scout and film routes require the student-data attestation. Record it
        # so the harness exercises those handlers instead of stopping at the gate.
        db.add(LegalAcceptance(
            organization_id=org.id, user_id=analyst.id, document="student_data",
            version=DOCUMENT_VERSIONS["student_data"],
        ))
        await db.commit()
        for u in (org, analyst, reviewer, other):
            await db.refresh(u)
        ids["org"] = str(org.id)
        ids["analyst"] = str(analyst.id)
        ids["reviewer"] = str(reviewer.id)
        ids["other"] = str(other.id)
        # A completed report to exercise /export (generated_at set, real summary).
        summary = {
            "total_plays": 80, "offense_plays": 60, "defense_plays": 20,
            "scouting": {
                "report_status": "FINAL",
                "head_coach_priorities": [
                    {"priority": 1, "phase": "DEF", "call": "TAKE AWAY Inside Zone", "confidence": "HIGH"},
                    {"priority": 2, "phase": "OFF", "call": "Attack Cover 3 deep", "confidence": "MEDIUM"},
                ],
                "validation_gates": [{"gate": 6, "name": "Explosive", "passed": False,
                                      "alerts": [{"area": "Run concept", "concept": "Inside Zone", "explosive_rate_pct": 25.0}]}],
            },
            "player_tendencies": {"tracked": True, "by_player": {
                "offense#22": {"jersey": "22", "team": "offense", "roles": {"RB": 10},
                               "touches": 18, "avg_yards": 6.0, "success_rate": 61.0,
                               "explosive_plays": 4, "as_runner": 16, "as_passer_or_receiver": 2,
                               "by_play_type": {"run": 16}}}},
        }
        rpt = TendencyReport(
            organization_id=org.id, game_ids=[str(uuid.uuid4())], sport="football",
            report_type="opponent", title="Export Test Report",
            prose_sections=[
                {"heading": "Executive Summary", "insight_type": "tendency", "body": "Run first."},
                {"heading": "Opponent Offense - Pass Game", "insight_type": "pass", "body": "Verts on 3rd."},
                {"heading": "Opponent Defense - Fronts & Pressure", "insight_type": "defense", "body": "Edge blitz."},
            ],
            summary_json=encrypt_json(summary),
            generated_at=datetime.utcnow(),
        )
        db.add(rpt)
        await db.commit()
        await db.refresh(rpt)
        ids["report"] = str(rpt.id)


def tok(who):
    return {"Authorization": f"Bearer {create_access_token(ids[who], ids['org'])}"}


PASS, FAIL = [], []


def check(name, cond):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}")


async def run():
    await setup_db()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://itest") as ac:
        # health (no auth)
        r = await ac.get("/health")
        check("GET /health 200", r.status_code == 200)

        # unauthenticated is rejected
        r = await ac.post("/scout/football/session", json={"opponent": "X"})
        check("session without token -> 401/403", r.status_code in (401, 403))

        # create session as analyst — identity is server-set from the token
        r = await ac.post("/scout/football/session", json={"opponent": "Eagles", "games_scouted": 3}, headers=tok("analyst"))
        check("create session 200", r.status_code == 200)
        sid = r.json().get("session_id")
        check("analyst name server-set (anti-spoof)", r.json().get("analyst") == "Coach Analyst")
        check("session starts as draft", r.json().get("status") == "draft")

        # analyst logs plays
        plays = [{"side": "offense", "game_number": 1, "down": 1, "distance": 10,
                  "formation": "Shotgun", "play_type": "run", "run_concept": "Inside Zone",
                  "yards_gained": 5, "result": "gain", "primary_player_jersey": "22"}]
        r = await ac.post("/scout/football/plays", json={"session_id": sid, "plays": plays}, headers=tok("analyst"))
        check("analyst logs plays 200", r.status_code == 200 and r.json().get("plays_written") == 1)

        # a DIFFERENT plain analyst cannot touch it (RLS)
        r = await ac.post("/scout/football/plays", json={"session_id": sid, "plays": plays}, headers=tok("other"))
        check("cross-analyst play write -> 403", r.status_code == 403)

        # the analyst (role=member) has no review authority
        r = await ac.post("/scout/football/review", json={"session_id": sid, "decision": "reviewed"}, headers=tok("analyst"))
        check("non-reviewer review -> 403", r.status_code == 403)

        # a reviewer (owner) who is NOT the analyst can sign off -> Gate 2 passes
        r = await ac.post("/scout/football/review", json={"session_id": sid, "decision": "final"}, headers=tok("reviewer"))
        check("reviewer sign-off 200 + gate2 passed", r.status_code == 200 and r.json().get("gate2_passed") is True)

        # self-review is blocked: reviewer creates own session, then tries to review it
        r = await ac.post("/scout/football/session", json={"opponent": "Owls"}, headers=tok("reviewer"))
        sid2 = r.json().get("session_id")
        r = await ac.post("/scout/football/review", json={"session_id": sid2, "decision": "reviewed"}, headers=tok("reviewer"))
        check("self-review -> 403", r.status_code == 403)

        # sessions RLS: analyst sees only own; reviewer sees all + can_review
        r = await ac.get("/scout/football/sessions", headers=tok("analyst"))
        an_sessions = r.json().get("sessions", [])
        check("analyst sees only own session", len(an_sessions) == 1 and an_sessions[0]["is_mine"])
        r = await ac.get("/scout/football/sessions", headers=tok("reviewer"))
        rv = r.json()
        check("reviewer sees all sessions + you_can_review", rv.get("you_can_review") is True and len(rv.get("sessions", [])) >= 2)

        # analyze -> queues a report (exercises ARRAY game_ids + Job JSONB payload)
        r = await ac.post("/scout/football/analyze", json={"session_id": sid}, headers=tok("analyst"))
        check("analyze 200 + report_id", r.status_code == 200 and bool(r.json().get("report_id")))

        # analyze with no plays -> 422
        r = await ac.post("/scout/football/analyze", json={"session_id": sid2}, headers=tok("reviewer"))
        check("analyze empty session -> 422", r.status_code == 422)

        # owner assigns a scouting role
        r = await ac.patch("/scout/football/team/role", json={"user_id": ids["other"], "role": "reviewer"}, headers=tok("reviewer"))
        check("owner assigns role 200", r.status_code == 200 and r.json().get("role") == "reviewer")
        # a member cannot assign roles
        r = await ac.patch("/scout/football/team/role", json={"user_id": ids["analyst"], "role": "reviewer"}, headers=tok("analyst"))
        check("member cannot assign role -> 403", r.status_code == 403)

        # ── exports: the four formats ──────────────────────────────────────
        rid = ids["report"]
        r = await ac.get(f"/reports/{rid}/export?format=coordinator", headers=tok("analyst"))
        check("export coordinator 200 (all sections)", r.status_code == 200 and len(r.json()["blocks"]) == 3)
        r = await ac.get(f"/reports/{rid}/export?format=head_coach", headers=tok("analyst"))
        heads = [b["heading"] for b in r.json().get("blocks", [])]
        check("export head_coach one-pager", r.status_code == 200 and any("Explosive" in h for h in heads))
        r = await ac.get(f"/reports/{rid}/export?format=position&unit=DB", headers=tok("analyst"))
        dh = " | ".join(b["heading"] for b in r.json().get("blocks", []))
        check("export position/DB has pass game, not fronts", "Pass Game" in dh and "Fronts" not in dh)
        r = await ac.get(f"/reports/{rid}/export?format=player", headers=tok("analyst"))
        pheads = [b["heading"] for b in r.json().get("blocks", [])]
        check("export player bulletin #22", r.status_code == 200 and any(h.startswith("#22") for h in pheads))
        r = await ac.get(f"/reports/{rid}/export?format=bogus", headers=tok("analyst"))
        check("export bad format -> 422", r.status_code == 422)
        # cross-org / missing report guard
        r = await ac.get(f"/reports/{uuid.uuid4()}/export?format=coordinator", headers=tok("analyst"))
        check("export unknown report -> 404", r.status_code == 404)

        # ── DELETE /games/{id}: film + plays + queued job + orphaned report ──
        org_uuid = uuid.UUID(ids["org"])
        del_gid = uuid.uuid4()
        keep_gid = uuid.uuid4()
        async with AsyncSessionLocal() as db:
            db.add(Game(id=del_gid, organization_id=org_uuid, title="Delete Me",
                        sport="football", status="ready"))
            db.add(Event(id=uuid.uuid4(), game_id=del_gid, organization_id=org_uuid,
                         event_type="play", side="offense"))
            db.add(Job(id=uuid.uuid4(), organization_id=org_uuid, job_type="ingest",
                       status="queued", payload={"game_id": str(del_gid)}))
            # single-game report (should be deleted) + multi-game report (should survive, id pruned)
            db.add(TendencyReport(id=uuid.uuid4(), organization_id=org_uuid,
                                  game_ids=[str(del_gid)], sport="football",
                                  report_type="opponent", title="Solo Report"))
            multi_id = uuid.uuid4()
            db.add(TendencyReport(id=multi_id, organization_id=org_uuid,
                                  game_ids=[str(del_gid), str(keep_gid)], sport="football",
                                  report_type="opponent", title="Multi Report"))
            await db.commit()

        # a user from a DIFFERENT org cannot delete this film (org-scoped -> 404)
        async with AsyncSessionLocal() as db:
            org2 = Organization(name="Other HS", slug=f"other-{uuid.uuid4().hex[:8]}", is_trial=False)
            db.add(org2)
            await db.flush()
            u2 = User(organization_id=org2.id, name="Rival Coach", email=f"rival-{uuid.uuid4().hex[:6]}@x.com",
                      hashed_password=hash_password("x"), role="owner")
            db.add(u2)
            await db.commit()
            await db.refresh(u2)
            await db.refresh(org2)
            other_org_tok = {"Authorization": f"Bearer {create_access_token(str(u2.id), str(org2.id))}"}
        r = await ac.delete(f"/games/{del_gid}", headers=other_org_tok)
        check("delete film cross-org -> 404", r.status_code == 404)

        r = await ac.delete(f"/games/{del_gid}", headers=tok("analyst"))
        check("delete film 200", r.status_code == 200)

        r = await ac.get(f"/games/{del_gid}", headers=tok("analyst"))
        check("deleted film -> 404", r.status_code == 404)

        async with AsyncSessionLocal() as db:
            ev = (await db.execute(select(Event).where(Event.game_id == del_gid))).scalars().all()
            check("deleted film's plays cascade-removed", len(ev) == 0)
            jobs = (await db.execute(select(Job).where(Job.organization_id == org_uuid, Job.status == "queued"))).scalars().all()
            check("queued job for deleted film removed", all(str((j.payload or {}).get("game_id")) != str(del_gid) for j in jobs))
            reps = (await db.execute(select(TendencyReport).where(TendencyReport.organization_id == org_uuid))).scalars().all()
            solo_gone = all(str(del_gid) not in [str(x) for x in (rp.game_ids or [])] or len(rp.game_ids) > 1 for rp in reps)
            multi = next((rp for rp in reps if rp.id == multi_id), None)
            check("single-game orphan report deleted", not any(rp.title == "Solo Report" for rp in reps))
            check("multi-game report survives with id pruned",
                  multi is not None and [str(x) for x in multi.game_ids] == [str(keep_gid)])

        r = await ac.delete(f"/games/{uuid.uuid4()}", headers=tok("analyst"))
        check("delete missing film -> 404", r.status_code == 404)

        # ── Trial slot refund: only an UNANALYZED trial film gives the slot back ──
        async def _trial_used():
            async with AsyncSessionLocal() as db:
                return await db.scalar(select(Organization.trial_games_used).where(Organization.id == org_uuid))

        async with AsyncSessionLocal() as db:
            await db.execute(update(Organization).where(Organization.id == org_uuid).values(trial_games_used=2))
            # fumbled trial upload — errored, zero plays → should refund
            bad_gid = uuid.uuid4()
            db.add(Game(id=bad_gid, organization_id=org_uuid, title="Bad Link",
                        sport="football", status="error", is_trial_game=True))
            # analyzed trial film — has a play → must NOT refund
            good_gid = uuid.uuid4()
            db.add(Game(id=good_gid, organization_id=org_uuid, title="Analyzed",
                        sport="football", status="ready", is_trial_game=True))
            db.add(Event(id=uuid.uuid4(), game_id=good_gid, organization_id=org_uuid,
                         event_type="play", side="offense"))
            await db.commit()

        before = await _trial_used()
        await ac.delete(f"/games/{bad_gid}", headers=tok("analyst"))
        check("unanalyzed trial film refunds slot", (await _trial_used()) == before - 1)

        mid = await _trial_used()
        await ac.delete(f"/games/{good_gid}", headers=tok("analyst"))
        check("analyzed trial film does NOT refund slot", (await _trial_used()) == mid)

        # refund floors at 0 (never goes negative)
        async with AsyncSessionLocal() as db:
            await db.execute(update(Organization).where(Organization.id == org_uuid).values(trial_games_used=0))
            zero_gid = uuid.uuid4()
            db.add(Game(id=zero_gid, organization_id=org_uuid, title="Zero",
                        sport="football", status="error", is_trial_game=True))
            await db.commit()
        await ac.delete(f"/games/{zero_gid}", headers=tok("analyst"))
        check("trial refund floors at 0", (await _trial_used()) == 0)

        # ── Cross-org tenant isolation: the systematic leak sweep ──────────
        await cross_org_isolation(ac)

        # ── Cross-org isolation over the PII-bearing resources (COPPA/FERPA) ──
        await cross_org_pii_isolation(ac)

        # ── Report game_id / session id tenant isolation (Sev1) ────────────
        from backend.tests.test_report_org_isolation import run as report_org_isolation
        await report_org_isolation(ac, tok, ids, check)

        # ── Entitlement gates fire on a real endpoint (trial vs paid) ──────
        await entitlement_gates(ac)

        # ── Readiness probe pings the live DB (happy path) ─────────────────
        from backend.health import db_ready
        ok_ready, _ = await db_ready()
        check("readiness: db_ready() true on live DB", ok_ready)

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("FAILURES:", ", ".join(FAIL))
        raise SystemExit(1)
    print("ALL API INTEGRATION TESTS PASSED")


async def cross_org_isolation(ac):
    """Systematic tenant-isolation regression sweep.

    Today the ONLY isolation layer is app-layer `organization_id` filtering in
    every query — there is no database RLS. This guard proves that an org-A user
    can never READ or MUTATE an org-B resource by id, that cross-org rows never
    appear in list endpoints, and that after every hostile probe org B's data is
    byte-for-byte intact. Positive controls confirm org B can still reach its own
    resources, so the test can't pass trivially by 404-ing everything.
    """
    # ── Build a fully independent org B: owner, game, event, report ──
    async with AsyncSessionLocal() as db:
        orgB = Organization(name="Rival HS", slug=f"rival-{uuid.uuid4().hex[:8]}", is_trial=False)
        db.add(orgB)
        await db.flush()
        userB = User(organization_id=orgB.id, name="Rival Owner",
                     email=f"owner-{uuid.uuid4().hex[:6]}@rival.com",
                     hashed_password=hash_password("x"), role="owner")
        gameB = Game(id=uuid.uuid4(), organization_id=orgB.id, title="Rival Film",
                     sport="basketball", status="ready", scout_jersey="23")
        db.add_all([userB, gameB])
        await db.flush()
        eventB = Event(id=uuid.uuid4(), game_id=gameB.id, organization_id=orgB.id,
                       event_type="shot", side="offense", coach_note="rival secret")
        reportB = TendencyReport(id=uuid.uuid4(), organization_id=orgB.id,
                                 game_ids=[str(gameB.id)], sport="basketball",
                                 report_type="opponent", title="Rival Secret Report")
        db.add_all([eventB, reportB])
        await db.commit()
        B = {"org": str(orgB.id), "user": str(userB.id), "game": str(gameB.id),
             "event": str(eventB.id), "report": str(reportB.id)}
    tokB = {"Authorization": f"Bearer {create_access_token(B['user'], B['org'])}"}
    A = tok("analyst")  # an ordinary org-A member

    # ── READS: org A must not see org B by id, nor in any list ──
    r = await ac.get("/games", headers=A)
    check("xorg: B game absent from A's game list", B["game"] not in [g["id"] for g in r.json()])
    r = await ac.get(f"/games/{B['game']}", headers=A)
    check("xorg: GET B game -> 404", r.status_code == 404)
    r = await ac.get("/reports", headers=A)
    check("xorg: B report absent from A's report list", B["report"] not in [x["id"] for x in r.json()])
    r = await ac.get(f"/reports/{B['report']}", headers=A)
    check("xorg: GET B report -> 404", r.status_code == 404)
    r = await ac.get(f"/reports/{B['report']}/export?format=coordinator", headers=A)
    check("xorg: export B report -> 404", r.status_code == 404)
    r = await ac.get(f"/events?game_id={B['game']}", headers=A)
    check("xorg: list B events -> empty (no leak)", r.status_code == 200 and r.json() == [])

    # ── MUTATIONS: org A must not modify or delete org B resources ──
    r = await ac.patch(f"/games/{B['game']}", json={"title": "PWNED"}, headers=A)
    check("xorg: PATCH B game -> 404", r.status_code == 404)
    r = await ac.delete(f"/games/{B['game']}", headers=A)
    check("xorg: DELETE B game -> 404", r.status_code == 404)
    r = await ac.delete(f"/reports/{B['report']}", headers=A)
    check("xorg: DELETE B report -> 404", r.status_code == 404)
    r = await ac.post("/events", json={"game_id": B["game"], "event_type": "shot"}, headers=A)
    check("xorg: create event on B game -> 404", r.status_code == 404)
    r = await ac.patch(f"/events/{B['event']}", json={"coach_note": "leaked"}, headers=A)
    check("xorg: PATCH B event -> 404", r.status_code == 404)
    r = await ac.delete(f"/events/{B['event']}", headers=A)
    check("xorg: DELETE B event -> 404", r.status_code == 404)

    # ── INTEGRITY: after every hostile probe, org B's data is untouched ──
    async with AsyncSessionLocal() as db:
        g = (await db.execute(select(Game).where(Game.id == uuid.UUID(B["game"])))).scalar_one_or_none()
        e = (await db.execute(select(Event).where(Event.id == uuid.UUID(B["event"])))).scalar_one_or_none()
        rp = (await db.execute(select(TendencyReport).where(TendencyReport.id == uuid.UUID(B["report"])))).scalar_one_or_none()
        check("xorg: B game intact after probes", g is not None and g.title == "Rival Film")
        check("xorg: B event note intact after probes", e is not None and e.coach_note == "rival secret")
        check("xorg: B report intact after probes", rp is not None and rp.title == "Rival Secret Report")

    # ── POSITIVE CONTROLS: org B CAN reach its own resources ──
    r = await ac.get(f"/games/{B['game']}", headers=tokB)
    check("xorg: B owner reads own game (control)", r.status_code == 200 and r.json()["id"] == B["game"])
    r = await ac.get(f"/reports/{B['report']}", headers=tokB)
    check("xorg: B owner reads own report (control)", r.status_code == 200)
    r = await ac.get(f"/events?game_id={B['game']}", headers=tokB)
    check("xorg: B owner sees own event (control)", r.status_code == 200 and len(r.json()) == 1)


async def cross_org_pii_isolation(ac):
    """Adversarial tenant-isolation sweep over the PII-bearing resources the base
    sweep does not reach: roster (a minor's name, position, grade year), player grade
    notes, report chat (report content plus an AI endpoint that could be driven), film
    playlists, and stored film-source credentials (Hudl cookies). A leak on any of
    these is a COPPA/FERPA event, so each is probed for cross-org READ and MUTATION,
    org B's rows are then checked byte-for-byte intact, and positive controls prove
    org B still reaches its own data (so the sweep can't pass by 404-ing everything).
    """
    # ── Build a fully independent org B with one of every PII resource ──
    async with AsyncSessionLocal() as db:
        orgB = Organization(name="PII Rival HS", slug=f"pii-{uuid.uuid4().hex[:8]}", is_trial=False)
        db.add(orgB)
        await db.flush()
        userB = User(organization_id=orgB.id, name="PII Owner",
                     email=f"pii-{uuid.uuid4().hex[:6]}@rival.com",
                     hashed_password=hash_password("x"), role="owner")
        teamB = Team(id=uuid.uuid4(), organization_id=orgB.id, name="Rival Varsity",
                     sport="football", season="2026")
        db.add_all([userB, teamB])
        await db.flush()
        playerB = RosterPlayer(id=uuid.uuid4(), organization_id=orgB.id, team_id=teamB.id,
                               jersey_number="7", first_name="Minor", last_name="Athlete",
                               position="QB", grade_year="2028")
        gameB = Game(id=uuid.uuid4(), organization_id=orgB.id, title="Rival Game",
                     sport="football", status="ready", team_id=teamB.id)
        db.add_all([playerB, gameB])
        await db.flush()
        eventB = Event(id=uuid.uuid4(), game_id=gameB.id, organization_id=orgB.id,
                       event_type="play", side="offense")
        db.add(eventB)
        await db.flush()
        gradeB = GradeAnnotation(id=uuid.uuid4(), organization_id=orgB.id, game_id=gameB.id,
                                 event_id=eventB.id, jersey="7", note="rival grade note",
                                 created_by=userB.id)
        reportB = TendencyReport(id=uuid.uuid4(), organization_id=orgB.id,
                                 game_ids=[str(gameB.id)], sport="football",
                                 report_type="opponent", title="Rival PII Report",
                                 generated_at=datetime.utcnow())
        db.add_all([gradeB, reportB])
        await db.flush()
        chatB = ReportChatMessage(id=uuid.uuid4(), organization_id=orgB.id, report_id=reportB.id,
                                  user_id=userB.id, role="user", content="rival secret question")
        playlistB = Playlist(id=uuid.uuid4(), organization_id=orgB.id, title="Rival Playlist",
                             created_by=userB.id)
        connB = SourceConnection(id=uuid.uuid4(), organization_id=orgB.id, provider="hudl",
                                 account_email="rival@hudl.com",
                                 encrypted_credentials=encrypt_json({"cookies": "SECRET"}),
                                 status="connected")
        db.add_all([chatB, playlistB, connB])
        await db.commit()
        B = {"org": str(orgB.id), "user": str(userB.id), "team": str(teamB.id),
             "player": str(playerB.id), "game": str(gameB.id), "event": str(eventB.id),
             "report": str(reportB.id), "grade": str(gradeB.id), "chat": str(chatB.id),
             "playlist": str(playlistB.id), "conn": str(connB.id)}
    tokB = {"Authorization": f"Bearer {create_access_token(B['user'], B['org'])}"}
    A = tok("analyst")       # an ordinary org-A member (reads)
    # A fully-privileged org-A OWNER for mutation probes: this proves the block is
    # TENANCY, not just role, since an owner holds every capability. Otherwise a
    # member's 403 (missing can_manage_roster) would fire before the ownership check
    # and mask whether isolation actually holds.
    Amgr = tok("reviewer")   # setup_db seeds this user with role="owner"

    # ── ROSTER: a minor's PII must not be readable or mutable cross-org ──
    r = await ac.get(f"/rosters/{B['team']}", headers=A)
    check("xorg pii: GET B roster -> 404", r.status_code == 404)
    r = await ac.get(f"/rosters/{B['team']}/stats", headers=A)
    check("xorg pii: GET B roster stats -> 404", r.status_code == 404)
    r = await ac.post(f"/rosters/{B['team']}/players",
                      json={"jersey_number": "99", "first_name": "Pwned"}, headers=Amgr)
    check("xorg pii: add player to B roster -> 404", r.status_code == 404)
    r = await ac.patch(f"/rosters/{B['team']}/players/{B['player']}",
                       json={"first_name": "Pwned"}, headers=Amgr)
    check("xorg pii: PATCH B player -> 404", r.status_code == 404)
    r = await ac.delete(f"/rosters/{B['team']}/players/{B['player']}", headers=Amgr)
    check("xorg pii: DELETE B player -> 404", r.status_code == 404)

    # ── GRADES: player grade notes ──
    r = await ac.get(f"/grades/game/{B['game']}", headers=A)
    check("xorg pii: GET B grades board -> 404", r.status_code == 404)
    r = await ac.get(f"/grades/game/{B['game']}/annotations", headers=A)
    check("xorg pii: GET B grade annotations -> 404", r.status_code == 404)
    r = await ac.post("/grades/annotations",
                      json={"game_id": B["game"], "event_id": B["event"], "note": "leak"}, headers=Amgr)
    check("xorg pii: annotate B game -> 404", r.status_code == 404)

    # ── REPORT CHAT: leaks report content and is a drivable AI endpoint ──
    r = await ac.get(f"/reports/{B['report']}/chat", headers=A)
    check("xorg pii: GET B report chat -> 404", r.status_code == 404)
    r = await ac.post(f"/reports/{B['report']}/chat",
                      json={"question": "what are their tendencies?"}, headers=A)
    check("xorg pii: POST B report chat -> 404 (blocked before any LLM call)", r.status_code == 404)

    # ── PLAYLISTS ──
    r = await ac.get("/playlists", headers=A)
    check("xorg pii: B playlist absent from A's list", B["playlist"] not in [p["id"] for p in r.json()])
    r = await ac.post(f"/playlists/{B['playlist']}/clips",
                      json={"clip_id": str(uuid.uuid4())}, headers=A)
    check("xorg pii: add clip to B playlist -> 404", r.status_code == 404)
    r = await ac.delete(f"/playlists/{B['playlist']}", headers=A)
    check("xorg pii: DELETE B playlist -> 404", r.status_code == 404)

    # ── SOURCE CONNECTIONS: stored Hudl credentials must never surface cross-org ──
    r = await ac.get("/connections", headers=A)
    listed = r.json()
    check("xorg pii: A cannot see B's source connection",
          "hudl" not in [c.get("provider") for c in listed]
          and "rival@hudl.com" not in [c.get("account_email") for c in listed])
    r = await ac.delete("/connections/hudl", headers=A)  # A owns none; must not touch B's
    check("xorg pii: A DELETE hudl does not reach B", r.status_code in (200, 404))

    # ── INTEGRITY: after every hostile probe, org B's data is byte-for-byte intact ──
    async with AsyncSessionLocal() as db:
        p = await db.get(RosterPlayer, uuid.UUID(B["player"]))
        check("xorg pii: B player intact", p is not None and p.first_name == "Minor" and p.grade_year == "2028")
        g = await db.get(GradeAnnotation, uuid.UUID(B["grade"]))
        check("xorg pii: B grade note intact", g is not None and g.note == "rival grade note")
        cm = await db.get(ReportChatMessage, uuid.UUID(B["chat"]))
        check("xorg pii: B chat message intact", cm is not None and cm.content == "rival secret question")
        pl = await db.get(Playlist, uuid.UUID(B["playlist"]))
        check("xorg pii: B playlist intact", pl is not None and pl.title == "Rival Playlist")
        cn = await db.get(SourceConnection, uuid.UUID(B["conn"]))
        check("xorg pii: B source connection intact", cn is not None and cn.status == "connected")

    # ── POSITIVE CONTROLS: org B still reaches its own data ──
    r = await ac.get(f"/rosters/{B['team']}", headers=tokB)
    check("xorg pii: B owner reads own roster (control)", r.status_code == 200 and r.json()["team_id"] == B["team"])
    r = await ac.get(f"/grades/game/{B['game']}", headers=tokB)
    check("xorg pii: B owner reads own grades (control)", r.status_code == 200)
    r = await ac.get(f"/reports/{B['report']}/chat", headers=tokB)
    check("xorg pii: B owner reads own chat (control)", r.status_code == 200 and len(r.json()["messages"]) == 1)
    r = await ac.get("/playlists", headers=tokB)
    check("xorg pii: B owner sees own playlist (control)", B["playlist"] in [p["id"] for p in r.json()])
    r = await ac.get("/connections", headers=tokB)
    check("xorg pii: B owner sees own connection (control)", "hudl" in [c.get("provider") for c in r.json()])


async def entitlement_gates(ac):
    """Prove the trial paid-feature lock actually fires on a live endpoint (not just
    the pure-policy unit tests). Uses the reports multi-game gate: mounted here and
    free of external deps. A fresh ACTIVE-TRIAL org (verified owner, sport locked)
    is blocked from a multi-game report but allowed a single-game one; the paid main
    org is the control."""
    from datetime import timedelta
    async with AsyncSessionLocal() as db:
        torg = Organization(name="Trial HS", slug=f"trial-{uuid.uuid4().hex[:8]}",
                            is_trial=True, trial_ends_at=datetime.utcnow() + timedelta(days=10),
                            chosen_sports=["basketball"])
        db.add(torg)
        await db.flush()
        tuser = User(organization_id=torg.id, name="Trial Coach",
                     email=f"trial-{uuid.uuid4().hex[:6]}@x.com",
                     hashed_password=hash_password("x"), role="owner", email_verified=True)
        db.add(tuser)
        await db.commit()
        for o in (torg, tuser):
            await db.refresh(o)
    ttok = {"Authorization": f"Bearer {create_access_token(str(tuser.id), str(torg.id))}"}
    # Games must belong to the caller. A random id is a 404 (tenant check), which
    # would hide whether the trial lock still fires.
    async with AsyncSessionLocal() as db:
        tg1 = Game(id=uuid.uuid4(), organization_id=torg.id, title="Trial One",
                   sport="basketball", status="ready")
        tg2 = Game(id=uuid.uuid4(), organization_id=torg.id, title="Trial Two",
                   sport="basketball", status="ready")
        pg1 = Game(id=uuid.uuid4(), organization_id=uuid.UUID(ids["org"]), title="Paid One",
                   sport="football", status="ready")
        pg2 = Game(id=uuid.uuid4(), organization_id=uuid.UUID(ids["org"]), title="Paid Two",
                   sport="football", status="ready")
        db.add_all([tg1, tg2, pg1, pg2])
        await db.commit()
        g1, g2 = str(tg1.id), str(tg2.id)
        paid = [str(pg1.id), str(pg2.id)]

    r = await ac.post("/reports", json={"title": "Multi", "sport": "basketball", "game_ids": [g1, g2]}, headers=ttok)
    check("trial multi-game report -> 403 (locked)", r.status_code == 403)
    r = await ac.post("/reports", json={"title": "Solo", "sport": "basketball", "game_ids": [g1]}, headers=ttok)
    check("trial single-game report -> 200 (allowed)", r.status_code == 200)
    r = await ac.post("/reports", json={"title": "Multi", "sport": "football", "game_ids": paid}, headers=tok("analyst"))
    check("paid multi-game report -> 200 (control)", r.status_code == 200)


if __name__ == "__main__":
    asyncio.run(run())
