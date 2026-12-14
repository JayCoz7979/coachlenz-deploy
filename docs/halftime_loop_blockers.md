# Basketball Halftime Loop — data-model blockers & decisions

This is the "report back by name, no silent substitutions" record the build brief asked
for. It lists every requirement that the **existing data model could not support as
written**, what the logger actually captures, and the decision taken for v1. Nothing
here is faked; each gap is surfaced to the coach in the sheet's `data_gaps` (or an
explicit "not captured" field) rather than guessed.

Scope guardrails honored: the free **Live Game Logger** fields and film-analysis
behavior are unchanged (AGENTS.md); no pricing/billing config was touched; the loop is
read-only (no credit spend, no `AnalysisUsage` write, no `/auto-detect`).

## What the first-half Live Tracker actually captures (and the loop uses)
All in `events.extra_data` (JSONB), `event_type='play'`, first half via `half == 1`:
`defensive_set`, `pressure_applied`, `help_defense`, `opp_ball_handler`,
`opp_primary_action`, `opp_shooter`, `shot_zone_allowed`, `shot_zone`+`shot_x`/`shot_y`,
`shot_result`, `possession_result`, `turnover_type`, `offensive_rebound`,
`ball_entry` (incl. `BLOB`/`SLOB`/`ATO`), plus the defensive-result column
(`Gave Up 2/3`, `And-1 Allowed`, …) and the `late_game` flag.

## Named blockers

1. **Kept/dismissed suggestion state — does not exist.**
   No table, column, endpoint, or stable per-item id records whether a coach kept or
   dismissed a game-plan suggestion; suggestions are recomputed each engine run.
   *Decision (Jay, build approval):* v1 treats **"the plan" as all engine-generated
   suggestions** (`game_plan` + `game_plan_priorities` + `head_coach_priorities`).
   Surfaced as `plan_source = "all_engine_suggestions"`. Keep/dismiss persistence is a
   fast follow (new stable ids + table + scout-view toggles) — not the logger, so in
   scope later.

2. **Per-player foul attribution — not captured by the logger.**
   `fouled_by_jersey` is read by reports but **no logger UI writes it**, so player
   foul-trouble and team-bonus counts have no first-half source.
   *Decision:* ship an **honest partial** — opponent foul tempo *is* derivable (how
   often we drew a shooting foul: `And-1` / `Fouled No Shot` / `Foul Drawn`), reported as
   `fouls.opponent_fouls_drawn_on_us`. Player foul counts are reported only if present
   and otherwise flagged `our_player_fouls_captured = false` + a `data_gaps` line. Nothing
   is invented.

3. **Shot openness / contested — no field.**
   *Decision:* shot quality is graded on **zone + entry context** (transition/rim-run),
   never on makes/misses; openness is reported as a `data_gaps` line. A 0-for-5 stretch
   of good looks therefore never becomes a "stop calling" item.

4. **Inbound SIDE (left/right) — not captured.** Only `BLOB` (baseline) vs `SLOB`
   (sideline) vs `ATO` exist.
   *Decision:* special situations are bucketed **by area only**, split offense/defense;
   the "by side" dimension is noted as not captured. (A sideline inbounds never lands in
   the baseline count — covered by a test.)

5. **The coach's own set-name / system language — not stored.** `coach_scheme_tags` only
   captures set names tagged on whoever was charted (the *opponent*, in an opponent
   report). There is no team-playbook/terminology store for basketball.
   *Decision:* the loop does not claim to speak the coach's set names; it uses the
   opponent plan's own language and the logged action vocabulary.

6. **Opponent PPP depends on the defensive-result column.** If no defensive result
   carried a made value, opponent points are reported **unavailable** (`ppp_theirs = null`,
   `ppp_theirs_measurable = false`), never a false 0.

7. **Second-chance points / end-of-quarter — only partial signals.** Second chance is
   approximated from `offensive_rebound` (labelled approximate); end of quarter/half is
   inferred from `half` + the `late_game` flag (no explicit flag exists).

## Out of scope (phase 2, as the brief states)
- Quarter-break one-liner.
- Post-game plan-vs-reality page. **Persistence hook:** the computed sheet is stored in
  `halftime_loop_runs.sheet` (migration 070) so that page can read it back without
  recomputing.
- Football: untouched.

## Naming overlap to be aware of
The `$7` one-time unlock's copy calls the existing **free 9-section prose report** the
"Halftime Sheet". This feature is the **Halftime Loop** (structured plan-vs-reality
buckets), gated on a paid breakdown. They are different surfaces; the free prose report
is unchanged.
