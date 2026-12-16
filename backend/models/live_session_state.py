from datetime import datetime

from sqlalchemy import Column, String, Integer, DateTime, ForeignKey
from sqlalchemy.dialects.postgresql import UUID, JSONB

from .base import Base


class LiveSessionState(Base):
    """Server-authoritative possession snapshot for a live Basketball Live Tracker session
    (migration 071). One row per live session (game_id PK). The flip rules run in the pure
    client reducer (frontend/components/live/possession.ts); this is the store of record for
    the resulting snapshot so a reload / dead zone / (later) second device resumes on the
    exact possession, arrow, period and team-foul state. Additive only — it does not touch
    the events table, the $7 gate, billing, or the film breakdown pipeline."""

    __tablename__ = "live_session_state"

    game_id = Column(UUID(as_uuid=True), ForeignKey("games.id", ondelete="CASCADE"), primary_key=True)
    organization_id = Column(UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    format = Column(String, nullable=False, default="quarters_4")   # quarters_4 (NFHS) | halves_2 (NCAA men)
    period = Column(Integer, nullable=False, default=1)
    possession = Column(String)                                     # 'us' | 'them' | None before the opening tip
    arrow = Column(String)                                          # alternate-possession arrow team
    state = Column(JSONB, nullable=False, default=dict)             # full PossessionState snapshot
    updated_at = Column(DateTime(timezone=True), nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
