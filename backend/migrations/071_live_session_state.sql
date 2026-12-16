-- 071: server-authoritative possession state for the live Basketball Live Tracker (Phase 1).
--
-- The tracker is now a possession state machine instead of two scrollable lists the coach
-- switched by hand. The flip rules run in a pure client reducer
-- (frontend/components/live/possession.ts); this table is the STORE OF RECORD for the
-- resulting snapshot, so a reload, a dead zone, or (later) a second device resumes on the
-- exact same possession, arrow, period and team-foul counts instead of restarting cold.
--
-- One row per live session (game_id PK). `state` holds the full PossessionState snapshot
-- as JSONB so the state model can evolve across later phases without a schema change;
-- `format` and `period` are also first-class columns for the quarter/half reporting the
-- Phase 4 period structure reads.
--
-- Additive only: it touches neither the events table, the $7 Live Tracker gate, billing,
-- nor the film breakdown pipeline. The reverse lives in backend/migrations/down/ (the
-- runner never applies that folder).

CREATE TABLE IF NOT EXISTS live_session_state (
    game_id          uuid PRIMARY KEY REFERENCES games(id) ON DELETE CASCADE,
    organization_id  uuid NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    -- quarters_4 = NFHS high school (default); halves_2 = NCAA men. Drives the bonus table.
    format           text NOT NULL DEFAULT 'quarters_4',
    period           integer NOT NULL DEFAULT 1,
    possession       text,                                   -- 'us' | 'them' | NULL before the opening tip
    arrow            text,                                   -- alternate-possession arrow team
    state            jsonb NOT NULL DEFAULT '{}'::jsonb,      -- full PossessionState snapshot
    updated_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_live_session_state_org ON live_session_state (organization_id);
