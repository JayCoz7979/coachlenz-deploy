# Runbook — Feature Flags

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

> `recruiting_consent` is intentionally **off** until the attorney finalizes the
> attestation text in `services/legal.py` (`RECRUITING_DIRECTORY_VERSION`,
> currently `-draft`). Bump that version when the text is final, then turn the flag
> on.

> `scoreboard_haiku` stays **off** until Haiku and Sonnet have been compared on
> **3 or more staging films that have a score bug**, with **at least 98% digit
> agreement and no change in scoring plays**. The probe and the timeline stay on
> Sonnet until that eval passes. A parseable but wrong Haiku read does not fall
> back.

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
  a `feature_flags` row exists and the flag reads `source: override` — even if you
  set it back to the env-default value (functionally identical, just labeled
  override). To truly remove an override, delete the row directly:
  `DELETE FROM feature_flags WHERE key = '<key>';`
- **~20s lag** across workers after a toggle — the per-worker cache TTL. Not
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
