import asyncio
import logging
from datetime import datetime, timedelta
from backend.workers.base import BaseWorker
from backend.models.base import AsyncSessionLocal
from backend.models.report import TendencyReport
from backend.models.event import Event
from backend.models.game import Game
from backend.models.organization import Organization
from backend.services import learning_loop
from backend.services.down_distance import infer_down_distance
from backend.services.tendency_engine import run_tendency_engine
from backend.services.report_writer import generate_prose_sections
from backend.services import feature_flags, model_tiering
from backend.services import computed_stats as computed_stats_mod
from backend.services.coach_notes import collect_flagged_plays
from backend.services.report_failures import failure_reason, is_quota_error, dead_letter_reason
from backend.services.encryption import encrypt_json
from backend.services.agent_log import log_agent_action, confidence_band
from backend.services.email_service import send_report_failure_alert
from backend.config import settings
from sqlalchemy import select, update, func, or_
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.exc import DataError, StatementError

logger = logging.getLogger(__name__)

# Stored on the report and on the job when a report references a game the org
# does not own. No jersey, note, film, or other-org detail: the caller already
# knows the ids they sent, and a miss must not confirm those ids exist elsewhere.
GAME_NOT_IN_ORG = "Report could not be generated because a referenced game was not found."


class ReportInputError(Exception):
    """One or more of the report's games are not in the report's org."""


async def _load_owned_events(db, org_id, game_ids):
    """Plays for this report, or raise before any other org's rows are read.

    Every referenced game (film or live session) must belong to org_id. The
    event query is also filtered by org_id, so a mismatched stamp cannot leak
    into the tendency engine or the report writer.
    """
    wanted = []
    seen = set()
    for raw in game_ids or []:
        key = str(raw)
        if key in seen:
            continue
        seen.add(key)
        wanted.append(raw)
    if not wanted:
        return []
    try:
        owned = (await db.execute(
            select(Game.id).where(
                Game.id.in_(wanted),
                Game.organization_id == org_id,
            )
        )).scalars().all()
    except (DataError, StatementError):
        await db.rollback()
        raise ReportInputError(GAME_NOT_IN_ORG)
    if {str(g) for g in owned} != seen:
        raise ReportInputError(GAME_NOT_IN_ORG)
    return (await db.execute(
        select(Event).where(
            Event.game_id.in_(wanted),
            Event.organization_id == org_id,
        )
    )).scalars().all()


def _apply_event_filter(events, flt):
    """Scope a report's events to a segment (Live Game scoped / adjustment report).

    ``flt`` is the optional ``params.event_filter`` dict, any of:
      • ``min_quarter`` / ``max_quarter``  bound plays by extra_data.quarter (football/flag)
      • ``min_half``    / ``max_half``      bound plays by extra_data.half    (basketball)
    A range gives "this quarter" (min==max) or "this half"; a bare max gives "halftime".
    Meta events and plays with no recorded period are always kept, so setup context and
    un-timed plays are never silently dropped. A falsy filter returns events unchanged,
    which is the path every scout/film report and every whole-game live report takes.
    """
    if not flt:
        return events
    min_q, max_q = flt.get("min_quarter"), flt.get("max_quarter")
    min_h, max_h = flt.get("min_half"), flt.get("max_half")
    if all(v is None for v in (min_q, max_q, min_h, max_h)):
        return events

    def _num(v):
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    def keep(e):
        extra = e.extra_data or {}
        q, h = _num(extra.get("quarter")), _num(extra.get("half"))
        if q is not None:
            if max_q is not None and q > max_q:
                return False
            if min_q is not None and q < min_q:
                return False
        if h is not None:
            if max_h is not None and h > max_h:
                return False
            if min_h is not None and h < min_h:
                return False
        return True  # no period recorded -> keep (don't lose data on a scope pass)

    return [e for e in events if keep(e)]


class ReportsWorker(BaseWorker):
    job_type = "report"
    # Report generation is short (2-5 min) and idempotent (a re-run overwrites the
    # report), so an orphaned run can be reclaimed fast without risk of a harmful
    # double-execution. Recovers in ~4-5 min instead of the base ~10.
    stuck_threshold_minutes = 4

    async def on_dead_letter(self, payload: dict, reason: str) -> None:
        """A report job that was given up on must not leave the report spinning: mark
        it failed (unless a run already succeeded or handle() already recorded why)."""
        report_id = payload.get("report_id")
        if not report_id:
            return
        async with AsyncSessionLocal() as db:
            r = await db.get(TendencyReport, report_id)
            if r is None:
                return
            new = dead_letter_reason(r.error_reason, r.generated_at, reason)
            if new and new != r.error_reason:
                r.error_reason = new
                await db.commit()

    async def handle(self, payload: dict) -> dict:
        report_id = payload["report_id"]
        async with AsyncSessionLocal() as db:
            result = await db.execute(select(TendencyReport).where(TendencyReport.id == report_id))
            report = result.scalar_one_or_none()
            if not report:
                raise ValueError(f"Report {report_id} not found")
            org_id, title = report.organization_id, report.title
            sport, report_type, is_trial = report.sport, report.report_type, report.is_trial
            game_ids = list(report.game_ids or [])

            # Refuse before any play, session, or film row from another org is
            # loaded. A direct-inserted cross-org job fails the same way as one
            # the API would have rejected. Data never reaches the model.
            try:
                events = await _load_owned_events(db, org_id, game_ids)
            except ReportInputError as e:
                await self._mark_failed(report_id, org_id, title, e)
                raise

            # Live Game Play Logger (migration 037): an optional per-report filter
            # scopes a halftime report to first-half plays only. Absent/NULL for
            # every scout & film report, so this is a no-op for all existing reports.
            report_params = report.params or {}
            events = _apply_event_filter(events, report_params.get("event_filter"))

            # For a live-game report, pull the team's PRIOR live games (same org+sport)
            # so the writer can build the Season Trend Comparison (spec Section 9,
            # 3+ games). Scoped to this org only; empty for every other report type.
            season_events, prior_game_count = [], 0
            if report_type == "live_game":
                cur_ids = set(str(g) for g in (report.game_ids or []))
                prior_q = await db.execute(
                    select(Game.id).where(
                        Game.organization_id == org_id, Game.sport == sport,
                        Game.status == "live",
                    ).order_by(Game.created_at.desc()).limit(30)
                )
                prior_ids = [gid for gid in prior_q.scalars().all() if str(gid) not in cur_ids]
                prior_game_count = len(prior_ids)
                if prior_ids:
                    se = await db.execute(
                        select(Event).where(
                            Event.game_id.in_(prior_ids),
                            Event.organization_id == org_id,
                            Event.event_type == "play",
                        )
                    )
                    season_events = se.scalars().all()

            # §14 learning loop: unless the coach is in Manual Mode, apply this
            # account's ACTIVE learned relabels to the report's view of the film.
            # In-memory only — we never commit these events, so the stored plays are
            # untouched and rejecting an adjustment fully reverts the effect.
            manual = (await db.execute(
                select(Organization.learning_loop_manual).where(Organization.id == org_id)
            )).scalar_one_or_none()
            learn_adjustments = [] if manual else await learning_loop.active_adjustments_for(db, org_id, sport)
            # Read report_model_next once per report (DB override, else env default,
            # never raises). Off by default, which keeps today's report model.
            report_next = await feature_flags.is_enabled(db, model_tiering.FLAG_REPORT)
            # report_computed_stats (off by default): basketball reports get counts
            # computed by code from the saved plays instead of model counting.
            use_computed = (sport == "basketball" and report_type != "live_game"
                            and await feature_flags.is_enabled(db, computed_stats_mod.FLAG))

        relabeled = learning_loop.apply_adjustments(events, learn_adjustments) if learn_adjustments else 0

        # §12 Map 4 support: fill down/distance the scoreboard couldn't read, from
        # the deterministic down-and-distance chain, so the run/pass matrix and
        # down-based tendencies populate on films with only partial score-bug reads.
        # In-memory only (never committed); benefits existing games with no re-detect.
        dd_inferred = 0
        if sport in ("football", "flag_football"):
            offense = sorted(
                [e for e in events if (e.side or "offense") == "offense"],
                key=lambda e: (e.time_seconds if e.time_seconds is not None else 0),
            )
            dd_inferred = infer_down_distance(offense)

        cs_check = None      # computed_stats copy check, set only when the flag is on
        try:
            tendency_summary = await run_tendency_engine(sport, events)
            # Fold the coach's own starred plays + notes into the report context so their
            # first-hand reads surface in the generated report (not lost in aggregation).
            flagged = collect_flagged_plays(events)
            if flagged:
                tendency_summary["coach_flagged_plays"] = flagged
            if report_type == "live_game":
                # Bespoke 9-section halftime / full-game report from the logged plays.
                from backend.services.live_game_report import (
                    generate_live_game_sections, build_chart_summary,
                )
                prose_sections = await generate_live_game_sections(
                    sport=sport,
                    events=events,
                    params=report_params,
                    tendency_summary=tendency_summary,
                    is_trial=is_trial,
                    season_events=season_events,
                    prior_game_count=prior_game_count,
                )
                # Merge heat-map data (run gaps / shot zones / shot points) into the
                # summary so the report viewer's existing chart components render it.
                _meta_ev = next((e for e in events if getattr(e, "event_type", None) == "game_meta"), None)
                _cfg = (getattr(_meta_ev, "extra_data", None) or {}) if _meta_ev else {}
                for _k, _v in build_chart_summary(sport, events, _cfg).items():
                    if _k == "offense":
                        tendency_summary.setdefault("offense", {}).update(_v)
                    else:
                        tendency_summary[_k] = _v
            else:
                extra = {}
                if use_computed:
                    try:
                        extra["computed_stats"] = computed_stats_mod.from_saved_events(events)
                    except Exception as cs_err:   # never block a report on the new path
                        logger.warning("computed_stats failed for report %s: %s", report_id, cs_err)
                prose_sections = await generate_prose_sections(
                    sport=sport,
                    tendency_summary=tendency_summary,
                    report_type=report_type,
                    is_trial=is_trial,
                    report_next=report_next,
                    **extra,
                )
                if "computed_stats" in extra:
                    # Did the model copy the computed numbers? Flag only, never block.
                    try:
                        cs_check = computed_stats_mod.copy_check(prose_sections, extra["computed_stats"])
                        if cs_check["mismatch_count"]:
                            logger.warning("report %s: %d shooting line(s) not in computed_stats: %s",
                                           report_id, cs_check["mismatch_count"], cs_check["mismatches"])
                    except Exception as chk_err:
                        logger.warning("computed_stats copy check failed for report %s: %s", report_id, chk_err)
            encrypted = encrypt_json(tendency_summary)
        except Exception as e:
            # Record the failure on the report so the UI stops spinning and offers a
            # retry, and alert the founder on a usage/limit-class failure. A hard quota
            # limit is NOT retried (a retry won't lift it); other errors re-raise so the
            # base worker's attempt counter + circuit breaker still apply.
            await self._mark_failed(report_id, org_id, title, e)
            if is_quota_error(failure_reason(e)):
                return {"report_id": report_id, "status": "failed"}
            raise

        # UATP: log the scouting agent's action with its data-confidence band so
        # coaches can audit how strongly to trust this report (identity + reason +
        # confidence). Best-effort; never blocks report generation.
        conf = (tendency_summary.get("data_confidence") or {}).get("avg_confidence")
        scouting = tendency_summary.get("scouting") or {}
        # Basketball uses game_plan_priorities[].adjustment; football uses
        # head_coach_priorities[].call. Support both shapes for the audit line.
        bball_gp = scouting.get("game_plan_priorities") or []
        fball_gp = scouting.get("head_coach_priorities") or []
        if bball_gp:
            top_priority = bball_gp[0].get("adjustment", "n/a")
        elif fball_gp:
            top_priority = fball_gp[0].get("call", "n/a")
        else:
            top_priority = "n/a"
        await log_agent_action(
            action="generate_scouting_report",
            organization_id=str(report.organization_id),
            phase="scout",
            reason=(
                f"Generated {len(prose_sections)}-section {report.sport} scouting report from "
                f"{len(events)} events. Confidence band: {confidence_band(conf)}. "
                f"Top game-plan priority: {top_priority}"
            ),
            confidence=conf,
            level="success",
            detail={"report_id": str(report_id), "sections": len(prose_sections),
                    "events": len(events), "coach_flagged_plays": len(flagged),
                    "learning_relabeled": relabeled, "down_distance_inferred": dd_inferred,
                    "report_model_next": bool(report_next),
                    "report_computed_stats": bool(use_computed),
                    "computed_stats_check": cs_check},
        )

        async with AsyncSessionLocal() as db:
            await db.execute(update(TendencyReport).where(TendencyReport.id == report_id).values(
                summary_json=encrypted,
                prose_sections=prose_sections,
                generated_at=datetime.utcnow(),
                error_reason=None,   # clear any prior failure on a successful (re)generation
            ))
            await db.commit()

        return {"report_id": report_id, "sections": len(prose_sections)}

    async def _mark_failed(self, report_id, org_id, title, exc):
        """Write the real failure reason onto the report (founder/admin-facing) and,
        for a usage/limit-class failure, alert the founder once (deduped)."""
        reason = failure_reason(exc)
        already_quota = False
        async with AsyncSessionLocal() as db:
            r = await db.get(TendencyReport, report_id)
            if r is not None:
                already_quota = is_quota_error(r.error_reason or "")
                r.error_reason = reason
                await db.commit()
        logger.error(f"[report] {report_id} generation failed: {reason}")
        # Alert the founder only for the quota/limit class, and not again for a retry of
        # the same already-flagged report.
        if is_quota_error(reason) and not already_quota:
            await self._alert_founder(org_id, report_id, title, reason)

    async def _alert_founder(self, org_id, report_id, title, reason):
        to = (settings.ADMIN_EMAILS or "").split(",")[0].strip()
        if not to:
            return
        try:
            # Cross-report dedup: at most one alert per org per hour during an outage,
            # so a burst of coaches hitting the limit doesn't flood the founder inbox.
            async with AsyncSessionLocal() as db:
                cutoff = datetime.utcnow() - timedelta(hours=1)
                recent = (await db.execute(
                    select(func.count()).select_from(TendencyReport).where(
                        TendencyReport.organization_id == org_id,
                        TendencyReport.id != report_id,
                        TendencyReport.error_reason.isnot(None),
                        TendencyReport.updated_at >= cutoff,
                    ))).scalar() or 0
            if recent:
                return
            await send_report_failure_alert(to, title, reason)
        except Exception as e:
            logger.error(f"[report] founder failure-alert not sent: {e}")

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(ReportsWorker().run_forever())
