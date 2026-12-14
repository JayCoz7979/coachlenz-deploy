import uuid
from datetime import datetime
from sqlalchemy import Column, DateTime, ForeignKey, Integer, Numeric
from sqlalchemy.dialects.postgresql import UUID, JSONB
from .base import Base


class HalftimeLoopRun(Base):
    """One computation of the Basketball Halftime Loop for a game: the plan-vs-first-half
    comparison sheet that ships WITH a paid film breakdown.

    This table is pure cost telemetry (migration 070). The loop phrases its
    deterministically-computed buckets with one cheap LLM call; the product guardrail is
    "under $1 per game" with a $2 tripwire, so model/tokens/calls/cost are metered here
    PER GAME from day one. It is NOT billing: nothing here charges a credit or gates a
    run, and it touches neither the free logger fields nor pricing config.

    ``sheet`` is the phase-2 persistence hook — the computed halftime sheet payload lands
    here so the post-game "plan vs reality" page (phase 2) can read it back. A regenerate
    appends another row rather than overwriting, so cost history stays append-only.
    """
    __tablename__ = "halftime_loop_runs"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id = Column(UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    game_id = Column(UUID(as_uuid=True), ForeignKey("games.id", ondelete="CASCADE"), nullable=False, index=True)
    # The opponent pregame tendency report used as Input A (the plan). NULL when the game
    # had no pregame plan, so the loop ran on first-half live data alone.
    plan_report_id = Column(UUID(as_uuid=True))
    # UsageMeter.summary(): {"models": {model: {in,out,cache_w,cache_r,calls,cost_usd}}, "total_usd": x}
    model_usage = Column(JSONB, nullable=False, default=dict)
    total_cost_usd = Column(Numeric(10, 4), nullable=False, default=0)
    call_count = Column(Integer, nullable=False, default=0)
    # Phase-2 hook: the computed halftime sheet payload, for the post-game plan-vs-reality page.
    sheet = Column(JSONB)
    created_at = Column(DateTime(timezone=True), nullable=False, default=datetime.utcnow)
