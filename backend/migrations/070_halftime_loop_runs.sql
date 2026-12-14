-- 070: per-game cost telemetry for the Basketball Halftime Loop (the plan-vs-first-half
-- comparison sheet that is INCLUDED with a paid film breakdown).
--
-- The loop makes one cheap LLM call to phrase its deterministically-computed buckets.
-- The product guardrail is "under $1 per game" with a tripwire at $2; to honor that we
-- meter model/tokens/calls/cost PER GAME from day one. No per-game cost store existed
-- (detection cost is only dumped into one AgentLog.detail blob), so this is new,
-- additive telemetry. It is NOT billing: it never charges a credit and never gates a
-- run. It touches neither the free Live Game Logger fields nor pricing/billing config.
--
-- `sheet` is the phase-2 persistence hook: the computed halftime sheet payload lands
-- here so the post-game "plan vs reality" page (phase 2) can read it back without
-- recomputing. One row per loop computation (a regenerate appends another row).
-- The reverse lives in backend/migrations/down/ (the runner never applies that folder).

CREATE TABLE IF NOT EXISTS halftime_loop_runs (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    organization_id  uuid NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    game_id          uuid NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    -- The opponent pregame tendency report used as Input A (the plan). NULL when the
    -- game had no pregame plan, so the loop ran on first-half live data alone.
    plan_report_id   uuid,
    -- UsageMeter.summary(): {"models": {model: {in,out,cache_w,cache_r,calls,cost_usd}}, ...}
    model_usage      jsonb NOT NULL DEFAULT '{}'::jsonb,
    total_cost_usd   numeric(10,4) NOT NULL DEFAULT 0,
    call_count       integer NOT NULL DEFAULT 0,
    -- Phase-2 hook: the computed halftime sheet payload, for the post-game plan-vs-reality page.
    sheet            jsonb,
    created_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_halftime_loop_runs_game ON halftime_loop_runs (game_id, created_at);
CREATE INDEX IF NOT EXISTS ix_halftime_loop_runs_org ON halftime_loop_runs (organization_id, created_at);
