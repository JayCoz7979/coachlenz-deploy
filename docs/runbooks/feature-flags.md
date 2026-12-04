# Runbook: Feature Flags

Toggle product features on/off at runtime, no redeploy. Shipped in PR #190.

## TL;DR
**Admin → Feature Toggles** (platform-admin only). Flip a switch; it takes effect
across all workers within **~20 seconds**. That's it.

## How it works
- Each flag has an **env-var default** (shipped in Railway) and an optional **DB
  override** (the `feature_flags` table). The override wins; with no override, the
  env default is used.
- Flags are read at request time via `services.feature_flags.is_enabled(db, key)`
  with a ~20s per-worker cache, so a toggle propagates to all `--workers` within
  the TTL.
- **Fail-safe:** any DB error (or the row missing) falls back to the env default.
  A storage problem can never flip behavior unexpectedly or block startup.

## Current flags
| Key | What it does | Env default | Default state |
|-----|--------------|-------------|---------------|
| `rerun_confirmation` | Require confirmation + notify all team coaches before a 2nd billable analysis on already-analyzed film | `RERUN_CONFIRMATION_ENABLED` | **On** |
| `recruiting_consent` | Require a per-player directory-disclosure attestation before minting a public recruiting link | `RECRUITING_CONSENT_ENABLED` | **Off** |
| `detect_batch_api` | Queue fast-path film analysis and scoreboard reads on the Message Batches API (about half the token price). Deep stays synchronous. | `DETECT_USE_BATCH_API` | **Off** |
| `detect_deadtime_skip` | Basketball fast: drop static windows before the coverage cap. Full coverage keeps them. The admin row wins over the env default. | `DETECT_DEADTIME_SKIP` | **On** |
| `detect_deadtime_fill_cap` | Off shrinks the cap after the skip so a long game stays cost-neutral with prod's old post-cap skip. On fills the original cap with live windows (more calls). The admin row wins. | `DETECT_DEADTIME_FILL_CAP` | **Off** |
| `scoreboard_haiku` | Read the score bug with Haiku instead of Sonnet. Off uses Sonnet. Do not turn it on until the 3-film eval below has passed. | `DETECT_SCOREBOARD_HAIKU` | **Off** |
| `scoreboard_model_next` | Read the score bug (probe and timeline) with `SCOREBOARD_MODEL_NEXT_ID`, default Haiku 5.5. Wins over `scoreboard_haiku`. A bad read is re-read once on Sonnet. | `SCOREBOARD_MODEL_NEXT_ENABLED` | **Off** |
| `detect_model_next` | Detection and the jersey pass on `DETECT_MODEL_NEXT_ID`, default Sonnet 5.5. | `DETECT_MODEL_NEXT_ENABLED` | **Off** |
| `verify_model_next` | The verify and grade passes on `VERIFY_MODEL_NEXT_ID`, default Opus 5.5. | `VERIFY_MODEL_NEXT_ENABLED` | **Off** |
| `report_model_next` | Report prose on `REPORT_MODEL_NEXT_ID`, default Sonnet 5.5. | `REPORT_MODEL_NEXT_ENABLED` | **Off** |
| `detect_compact_json` | Detection replies in short keys and numbered codes, decoded back to today's play dict before anything reads it. Fewer output tokens. | `DETECT_COMPACT_JSON` | **Off** |
| `detect_verify_shared_prefix` | The basketball fast made/miss verify reuses detection's cached system text, so its frames hit the detection cache. Only matters when `DETECT_FAST_RESULT_VERIFY` is on. | `DETECT_VERIFY_SHARED_PREFIX` | **Off** |
| `report_computed_stats` | Basketball reports get shooting lines, free throws, score line and runs counted in code, for the report model to copy. | `REPORT_COMPUTED_STATS` | **Off** |

> `recruiting_consent` is intentionally **off** until the attorney finalizes the
> attestation text in `services/legal.py` (`RECRUITING_DIRECTORY_VERSION`,
> currently `-draft`). Bump that version when the text is final, then turn the flag
> on.

> `scoreboard_haiku` stays **off** until Haiku and Sonnet have been compared on
> **3 or more staging films that have a score bug**, with **at least 98% digit
> agreement and no change in scoring plays**. The probe and the timeline stay on
> Sonnet until that eval passes. A parseable but wrong Haiku read does not fall
> back.

## Next-model flags (film eval chunk 2)

Four flags, category **Analysis cost**, all **off**. Off means today's models
and today's request shape exactly: Sonnet 4.6 for detection, jersey and the
scoreboard, Opus 4.8 for verify and grade, `ANTHROPIC_MODEL` for reports. Each
flag only changes which model its stages call. Credits, prices and the refund
path are not touched by any of them.

When each flag is read:
- `scoreboard_model_next`, `detect_model_next`, `verify_model_next`: once, at
  the start of a film analysis run. A run already going keeps the models it
  started with; the next run picks up a toggle.
- `report_model_next`: once per report, when the report worker starts it.

Turn them on in this order, one at a time, and only after each check passes:

1. **`scoreboard_model_next`** first, after the 3-film digit check: on 3 or
   more staging films with a score bug, the next scoreboard model agrees with
   Sonnet 4.6 on at least 98% of digits, with no change in scoring plays (the
   same bar as `scoreboard_haiku`). Watch the agent log for "re-reading on
   Sonnet": a high re-read rate means the fast model is not saving money.
2. **`detect_model_next`** second, after the basketball pass bars: the first
   live eval run (`backend/evals/film_model_eval/RUNBOOK.md`) runs the Sonnet
   4.6 baseline first; the Sonnet 5.5 arm must meet the pass bars the baseline
   sets. Use the effort and thinking that arm passed with
   (`DETECT_EFFORT`, `DETECT_THINKING`).
3. **`verify_model_next`** third, after detection has run clean in production.
4. **`report_model_next`** last.

Settings that go with them (env vars on `coachlenz-backend`; a bad value fails
startup with a clear error, it never reaches a model):
- Model ids: `DETECT_MODEL_NEXT_ID`, `SCOREBOARD_MODEL_NEXT_ID`,
  `VERIFY_MODEL_NEXT_ID`, `REPORT_MODEL_NEXT_ID`. Only ids on the production
  allowlist in `backend/services/model_tiering.py` start.
- Effort (`low`, `medium`, `high`) and thinking per stage group:
  `DETECT_*`, `SCOREBOARD_*`, `VERIFY_*`, `REPORT_*`. Defaults: detection low +
  adaptive, scoreboard low + disabled, verify medium + adaptive, report high +
  between_tools. These are sent only to 5.x models.
- `SCOREBOARD_CROP_HIRES` and `JERSEY_TILE_HIRES` (both off): with a next model
  on, crops and tiles stay at the standard image size (the pixels Sonnet 4.6
  sees today) unless these opt in to the larger high-res size, which costs up
  to about 3x the image tokens per crop.

**Turn one off:** Admin, Feature Toggles, switch it off (or
`PUT /admin/feature-flags/<key>` with `{"enabled": false}`). The next run or
report uses today's model, within the ~20 second cache. Nothing else needs
undoing: no data, prices or credits change with these flags. If the env var was
also set to true, set it back to false too, or the env default turns it on
again after the override row is deleted. Full rollback is all four flags off,
then revert the chunk 2 commits.

## Waste-cut flags (film eval chunk 3)

Three more flags, category **Analysis cost**, all **off**. Off sends today's
requests byte for byte (checked by `backend/tests/test_film_eval_chunk3_requests.py`).
None of them touches credits, prices, Stripe or the refund path.

When each flag is read:
- `detect_compact_json` and `detect_verify_shared_prefix`: once, at the start
  of a film analysis run, with the next-model flags. A run already going keeps
  what it started with.
- `report_computed_stats`: once per report, when the report worker starts it.
  Basketball scouting reports only; live game reports and football never use it.

Every film run logs all three in the cost line of the agent log
(`waste_cut_flags`), with `compact_repairs` (how many compact replies needed a
repair). Every report logs `report_computed_stats` and `computed_stats_check`
(numbers in the prose that do not match the computed stats). `CODE_VERSION` is
`multipass-v32-waste-cuts`.

Turn them on in this order, one at a time, and only after each check passes:

1. **`report_computed_stats`** first. It changes no film call, only the report
   prompt. Check on staging: `computed_stats_check.mismatch_count` is 0 on at
   least 9 of 10 basketball reports, and a coach reading the box score finds no
   number that disagrees with the plays. A report never fails because of this
   flag; a bad count only logs a warning.
2. **`detect_compact_json`** second, after the compact arms pass bar 18 in
   `backend/evals/film_model_eval/PASS_BARS.md` (RUNBOOK section (c4)). Watch
   `compact_repairs` in the cost line: anything above 1 in 100 calls means turn
   it off and look at the logged replies.
3. **`detect_verify_shared_prefix`** last, and only if
   `DETECT_FAST_RESULT_VERIFY` is on in that environment. The eval harness has
   no verify stage, so this one is proven by an A/B on staging films: made/miss
   corrections and cache reads with the flag off, then on, on the same films.

**Turn one off:** Admin, Feature Toggles, switch it off. The next run or report
is back to today's request within the ~20 second cache. No data changes with
any of them, so nothing else needs undoing.

**Full rollback, in this order:**
1. `detect_verify_shared_prefix` off.
2. `detect_compact_json` off.
3. `report_computed_stats` off.
4. The four next-model flags off (`report_model_next`, `verify_model_next`,
   `detect_model_next`, `scoreboard_model_next`).
5. If any env var for these flags was set to true, set it back to false.
6. Only then revert the film eval commits on the branch, newest first. PR #317
   is not part of this work and is not touched.

**Model settings at startup:** a bad new model id (any `*_MODEL_ID` or
`*_MODEL_NEXT_ID`) or a thinking mode a model rejects no longer stops the
services from booting. It is logged at startup, and every model caller refuses
until it is fixed: film analysis, report prose, live game reports, report chat
(answers 502), the operator agent and suggest_tags. `ANTHROPIC_MODEL` and
`DETECT_SCOREBOARD_MODEL` existed before this work, so a value there outside the
allowlist is only a startup warning and is sent as before.

## Required before deploy (migration 070)

Migration `070_credit_refund_ref_unique.sql` adds a partial unique index on
refund refs. It raises if duplicates already exist, instead of dying on the
index build. This read-only check is required before that migration runs.
It must return zero rows:

```sql
SELECT ref FROM credit_ledger
WHERE kind = 'refund' AND ref IS NOT NULL
GROUP BY ref HAVING count(*) > 1;
```

If it returns any ref, resolve those rows, then deploy. Do not apply 070 while
this query returns rows.

## Toggle a flag (two ways)

**UI (preferred):** Admin → Feature Toggles → click the switch. The badge shows
`ON`/`OFF`, and `override` when it differs from the shipped default.

**API (scripting / no UI):**
```
GET  /admin/feature-flags            → { flags: [ { key, enabled, source, env_default, ... } ] }
PUT  /admin/feature-flags/{key}      body: { "enabled": true|false }
```
Both require a platform-admin bearer token.

## Change the shipped default (env var)
The DB override wins over the env var, so for a permanent baseline change also set
the env var on `coachlenz-backend` (this triggers a redeploy):
```
railway variables --set 'RERUN_CONFIRMATION_ENABLED=true'
```
If a DB override exists for that key, it will still win until you clear/flip it in
the panel.

## Gotchas
- **No "reset to default" / delete-override endpoint yet.** Once you toggle a flag,
  a `feature_flags` row exists and the flag reads `source: override`, even if you
  set it back to the env-default value (functionally identical, just labeled
  override). To truly remove an override, delete the row directly:
  `DELETE FROM feature_flags WHERE key = '<key>';`
- **~20s lag** across workers after a toggle: the per-worker cache TTL. Not
  instant; wait ~20s before concluding a toggle "didn't work."
- **Env change requires redeploy**; a UI/API toggle does not.

## Add a new flag
1. Add an entry to `FLAGS` in `backend/services/feature_flags.py`, naming its
   `env_default` settings attribute (add that bool to `config.py` too).
2. At the check site, call `await feature_flags.is_enabled(db, "<key>")` instead of
   reading `settings.<X>` directly.

It then appears in the Admin panel automatically, grouped by its `category`.

## Rollback
Turn the flag **off** in the panel (or `PUT ... {enabled:false}`). Effect within
~20s, no deploy. For the two current flags, "off" restores prior behavior exactly
(no rerun gate / no recruiting-consent gate).
For the four next-model flags, "off" restores today's models and request shape
for the next run or report. For the three waste-cut flags, "off" restores
today's requests and report prompt; see "Full rollback, in this order" above.
