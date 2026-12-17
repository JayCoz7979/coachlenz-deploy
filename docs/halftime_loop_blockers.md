# Basketball Halftime Loop — data-model blockers & decisions

This is the "report back by name, no silent substitutions" record the build brief asked
for. It lists every requirement that the **existing data model could not support as
written**, what the logger actually captures, and the decision taken for v1. Nothing
here is faked; each gap is surfaced to the coach in the sheet's `data_gaps` (or an
explicit "not captured" field) rather than guessed.

Scope guardrails honored: the free **Live Game Logger** fields and film-analysis
behavior are unchanged (AGENTS.md); no pricing/billing config was touched; the loop is
read-only (no credit spend, no `AnalysisUsage` write, no `/auto-detect`).

> **Phase 2 update (voice capture).** Three of the named blockers below —
> **#2 per-player fouls**, **#3 shot openness/contested**, **#4 inbound SIDE** — are now
> **CLOSED for any play logged by voice**: the voice parser captures the committing
> jersey, open/contested, shot spot, and left/right/baseline inbound side, those ride on
> the play row (`backend/routers/live_game.py::_EXTRA_KEYS`), and the sheet reads them
> (`shot_quality.openness` / `.by_spot`, `special_situations.inbound_side`,
> `fouls.our_player_fouls`). A gap's `data_gaps` line now appears **only while that
> dimension is still empty** (no voice play captured it yet), so the sheet never hides
> data it has nor claims data it doesn't. Each blocker notes its new status inline.
> **Phase 2 set tagging (the coaching layer).** Blocker **#5 (the coach's own set-name
> language)** is now **ADDRESSED for voice**: per possession the coach can speak the
> OFFENSIVE set and the DEFENSIVE set ("man to man, we ran Horns"; "they're in a 2-3").
> Defensive sets write the existing **`defensive_set`** the loop already reads, so a
> stretch with sets called is no longer forced into **results-based** labelling (the
> `< 50%` guard in `build_buckets`). Offensive sets come from a small **coach-editable,
> per-team set list** (seed: motion, Horns, flex, shuffle, 4-out, 5-out; the team's own
> added names join the grammar and persist per session) and land in `set_play_name`. A
> set tag attaches to the current possession, is **sticky** until the next call, and never
> blocks entry.
> **Still open:** #1 (kept/dismissed state), #6/#7 (opponent-PPP and second-chance/
> end-of-period signals) are unchanged by Phase 2.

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
   **Phase 2 — CLOSED for voice plays.** A voice foul carries the committing player
   (`voiceGrammar` → `action.player`), mapped to `fouled_by_jersey` on a foul charged to
   us; `fouls.our_player_fouls` then lists real counts and the gap line drops once any
   voice foul lands. Tap-logged fouls still have no per-player UI, so the gap line remains
   until a voice foul is logged.

3. **Shot openness / contested — no field.**
   *Decision:* shot quality is graded on **zone + entry context** (transition/rim-run),
   never on makes/misses; openness is reported as a `data_gaps` line. A 0-for-5 stretch
   of good looks therefore never becomes a "stop calling" item.
   **Phase 2 — CLOSED for voice plays.** Voice captures `shot_contested`
   (open/contested/heavily_contested) and `shot_spot`; they land on the play row and the
   sheet reports `shot_quality.openness`, `contested_rate_pct`, and `by_spot`. Grading
   stays independent of makes/misses (openness is *added*, it does not change the tier
   math). The gap line drops once any voice shot carries openness.

4. **Inbound SIDE (left/right) — not captured.** Only `BLOB` (baseline) vs `SLOB`
   (sideline) vs `ATO` exist.
   *Decision:* special situations are bucketed **by area only**, split offense/defense;
   the "by side" dimension is noted as not captured. (A sideline inbounds never lands in
   the baseline count — covered by a test.)
   **Phase 2 — CLOSED for voice plays.** Voice captures `inbound_side`
   (left/right/baseline) in an inbound context; the sheet reports
   `special_situations.inbound_side` and the gap line drops once any voice inbound lands.

5. **The coach's own set-name / system language — not stored.** `coach_scheme_tags` only
   captures set names tagged on whoever was charted (the *opponent*, in an opponent
   report). There is no team-playbook/terminology store for basketball.
   *Decision:* the loop does not claim to speak the coach's set names; it uses the
   opponent plan's own language and the logged action vocabulary.
   **Phase 2 — ADDRESSED for voice.** Per-possession voice set tagging now captures the
   coach's own set-name language: offensive sets from a coach-editable per-team list
   (seed + the team's added names, persisted) → `set_play_name`; defensive sets from the
   constrained label list → `defensive_set`. When sets are called, the defensive read is
   a real read, not results-based (covered by a test). The loop still does not *invent*
   set names; it only stores and reads back what the coach actually spoke.

6. **Opponent PPP depends on the defensive-result column.** If no defensive result
   carried a made value, opponent points are reported **unavailable** (`ppp_theirs = null`,
   `ppp_theirs_measurable = false`), never a false 0.

7. **Second-chance points / end-of-quarter — only partial signals.** Second chance is
   approximated from `offensive_rebound` (labelled approximate); end of quarter/half is
   inferred from `half` + the `late_game` flag (no explicit flag exists).

## Phase 2 — voice capture: what it adds, and its own remaining gaps
- **Parser:** `frontend/components/live/voiceGrammar.ts` (Tier 2, on-device, free). Maps a
  spoken utterance to the SAME Phase 1 `Action` + additive `VoiceExtra`, so voice feeds the
  one `logEvent` path — no parallel voice-only possession state. Online Tier-3 fallback:
  `POST /live/session/{id}/voice-parse` (`backend/services/voice_parse.py`), one metered
  call, only when the grammar is below its confidence bar AND the device is online; it
  never logs and never blocks a tap.
- **Set tagging:** `off_set` (coach-editable per-team list, seeds + added names) and
  `def_set` (constrained labels) ride on the utterance and attach to the possession
  (sticky until re-called), writing `set_play_name` / `defensive_set`. A set-only
  utterance ("ran Horns", "they're in a 2-3") logs no play — it just tags. The pregame
  screen recommends an **earbud / noise-canceling headset** for voice tracking (gyms are
  loud); voice is never gated on a headset.
- **Turnover by type** now includes a distinct **5-second** violation (inbound / closely
  guarded), separate from 3-in-the-key.
- **Cost guardrail (advisory, never a gate):** each voice play carries `voice_logged`,
  `voice_stt_seconds`, `voice_parse_tokens`, `voice_parse_usd`. `GET /live/{id}/voice-cost`
  sums them per game and flags a game over **$1** of voice cost, sitting next to the
  halftime loop's **$2/game** tripwire (`halftime_tripwire_usd`). Logging is never gated on
  cost.
- **Remaining voice gap (honest):** where the browser has no Web Speech API, the mic falls
  back to **record + queue** a clip locally (tap logging is never blocked), but there is no
  server-side audio-STT endpoint yet, so a queued clip is held, not transcribed. On-device
  transcription (Chrome/Edge/Android, Safari) covers the primary path; a server STT lane is
  a later slice.

## Out of scope (later phases)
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
