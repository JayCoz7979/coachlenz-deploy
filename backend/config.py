from pydantic import model_validator
from pydantic_settings import BaseSettings
from typing import Optional


class Settings(BaseSettings):
    # Database
    DATABASE_URL: str
    # Connection-pool sizing (Postgres only). The API runs `uvicorn --workers 4`
    # and there are ~7 worker services, so ~11 processes share ONE Postgres
    # (max_connections=100). Each process's ceiling is pool_size + max_overflow;
    # keep (processes x ceiling) comfortably under max_connections. Default ceiling
    # 7 -> ~77 worst-case, leaving headroom for migrate/admin. Raise DB_POOL_SIZE on
    # a specific service via env if it needs more concurrency (mind the math).
    DB_POOL_SIZE: int = 3
    DB_MAX_OVERFLOW: int = 4
    DB_POOL_TIMEOUT: int = 30      # seconds a request waits for a free connection
    DB_POOL_RECYCLE: int = 1800    # recycle a connection after 30 min (avoid stale)

    # Auth
    SECRET_KEY: str
    # Grace-window key rotation: set this to the OLD SECRET_KEY when you rotate.
    # New tokens are signed with SECRET_KEY; decode_token still accepts tokens
    # signed with SECRET_KEY_PREVIOUS so no one is logged out mid-rotation. Drop it
    # after the refresh-token lifetime (30 days) has elapsed. See
    # CREDENTIAL_ROTATION_SCHEDULE.md.
    SECRET_KEY_PREVIOUS: str = ""
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30

    # Cloudflare R2
    R2_ACCOUNT_ID: str = ""
    R2_ACCESS_KEY_ID: str = ""
    R2_SECRET_ACCESS_KEY: str = ""
    R2_BUCKET_NAME: str = "coachlenz-film"
    R2_ENDPOINT_URL: str = ""
    # User-facing film download/playback links. Kept short since a leaked URL is
    # valid for its whole lifetime; the app refreshes presigned URLs as needed, so
    # a viewing session never needs a week. (Detection uses its own 1-2h expiries.)
    R2_PRESIGNED_EXPIRY_SECONDS: int = 86400  # 24 hours

    # Anthropic
    ANTHROPIC_API_KEY: str = ""
    # Matches the model the report writer + AI-detect actually run in prod.
    # Override via env (ANTHROPIC_MODEL) to change the report model in one place.
    ANTHROPIC_MODEL: str = "claude-sonnet-4-6"

    # Detection verify tuning (COGS vs recall knob, deep mode). A merged play below
    # the confidence threshold (or flagged contradictory by the reconciler) gets an
    # Opus second look, capped per batch. Opus is ~69% of deep COGS, so LOWERING the
    # threshold (fewer plays verified) cuts cost but weakens made/miss correction;
    # tune against recall, never blind. Defaults preserve current behavior.
    DETECT_VERIFY_CONFIDENCE_THRESHOLD: float = 0.65
    DETECT_MAX_VERIFY_PER_BATCH: int = 3

    # Basketball frames-per-window (COGS vs recall knob). Basketball samples densely
    # because shots/steals happen in under a second; cost scales ~linearly with frames.
    # Env-tunable so a 120/100/80 same-game comparison can find the floor that holds
    # recall. Defaults preserve current behavior.
    DETECT_FRAMES_PER_WINDOW_BB_FAST: int = 120
    DETECT_FRAMES_PER_WINDOW_BB_DEEP: int = 100

    # Fast-path made/miss verify (accuracy fix without Opus). Fast mode skips the deep
    # verify pass, so uncertain shot RESULTS (e.g. paint makes that look like misses on a
    # single cam) go uncorrected. When enabled, one cheap Sonnet re-check per batch
    # re-reads the SAME (cached) frames for only the shaky shots and fixes made/miss,
    # never defaulting to "Missed". OFF by default: validate the cost add + the paint
    # made/miss gain on a test run before enabling.
    DETECT_FAST_RESULT_VERIFY: bool = False
    DETECT_FAST_RESULT_VERIFY_CONF: float = 0.75   # a shot at/below this confidence is re-checked
    DETECT_FAST_RESULT_VERIFY_MAX: int = 8         # cap re-checked shots per batch (cost guard)

    # Dead-time skip (basketball fast). Basketball film is full of static stretches
    # (timeouts, huddles, dead balls, free-throw set-ups) that cost a full vision call
    # for no play. Each candidate window is scored locally by inter-frame motion (no
    # API cost) and clearly-static windows are dropped BEFORE the segment cap, so the
    # cap is spent on live action. ON by default. Fail-safe: a scoring error never
    # skips a window, and the skip never drops every window.
    DETECT_DEADTIME_SKIP: bool = True
    DETECT_DEADTIME_MOTION_MIN: float = 2.0   # mean abs 64x64 grayscale frame-diff below this = static
    # Admin toggle detect_deadtime_skip wins over DETECT_DEADTIME_SKIP. With no
    # admin row, the value above is used. Full coverage always leaves the skip off.
    #
    # detect_deadtime_fill_cap. Off (default) shrinks the cap after the skip so a
    # long game stays cost-neutral with prod's old post-cap skip. On fills the
    # original cap with live windows (more calls). The admin row wins over
    # DETECT_DEADTIME_FILL_CAP.
    DETECT_DEADTIME_FILL_CAP: bool = False

    # Scoreboard probe + timeline. Sonnet, same as the coaching read, unless the
    # scoreboard_haiku admin flag is on. Do not turn that flag on until Haiku and
    # Sonnet agree on 3 or more staging films that have a score bug (at least 98%
    # digit agreement, and the scoring plays do not change).
    DETECT_SCOREBOARD_MODEL: str = "claude-sonnet-4-6"
    DETECT_SCOREBOARD_HAIKU: bool = False

    # Per-stage models (film eval chunk 2). Defaults are today's ids, equal to the
    # worker_ai_detect.py module constants, so nothing changes until a flag or env
    # var says so. Every id must be on model_tiering.PRODUCTION_ALLOWLIST; an
    # unknown id stops the app at startup (validator at the end of this class).
    DETECT_MODEL_ID: str = "claude-sonnet-4-6"       # worker DETECT_MODEL
    VERIFY_MODEL_ID: str = "claude-opus-4-8"         # worker VERIFY_MODEL
    GRADE_MODEL_ID: str = "claude-opus-4-8"          # worker GRADE_MODEL
    JERSEY_MODEL_ID: str = "claude-sonnet-4-6"       # worker DETECT_MODEL (jersey pass)
    SCOREBOARD_FAST_MODEL_ID: str = "claude-haiku-4-5"  # only when scoreboard_haiku is on
    REPORT_MODEL_ID: str = ""                        # empty: falls back to ANTHROPIC_MODEL

    # Next-model admin flags (feature_flags.py, category "Analysis cost"). Env
    # defaults OFF; an admin row wins. Each swaps one stage group to the id below
    # and is read once per run. Turn-on order: docs/runbooks/feature-flags.md.
    DETECT_MODEL_NEXT_ENABLED: bool = False          # detection + jersey
    SCOREBOARD_MODEL_NEXT_ENABLED: bool = False      # scoreboard probe + timeline
    VERIFY_MODEL_NEXT_ENABLED: bool = False          # verify + grade
    REPORT_MODEL_NEXT_ENABLED: bool = False          # report writer
    DETECT_MODEL_NEXT_ID: str = "claude-sonnet-5-5"
    SCOREBOARD_MODEL_NEXT_ID: str = "claude-haiku-5-5"
    VERIFY_MODEL_NEXT_ID: str = "claude-opus-5-5"
    REPORT_MODEL_NEXT_ID: str = "claude-sonnet-5-5"

    # Effort and thinking per stage group, sent ONLY to 5.x models (4.x requests
    # stay exactly as today). Effort: low | medium | high. Thinking must be one
    # the model accepts (model_tiering.THINKING_OK); a bad pair fails at startup.
    # Defaults and why: model_tiering.DEFAULT_EFFORT / DEFAULT_THINKING.
    DETECT_EFFORT: str = "low"
    DETECT_THINKING: str = "adaptive"
    SCOREBOARD_EFFORT: str = "low"
    SCOREBOARD_THINKING: str = "disabled"
    VERIFY_EFFORT: str = "medium"
    VERIFY_THINKING: str = "adaptive"
    REPORT_EFFORT: str = "high"
    REPORT_THINKING: str = "between_tools"

    # Image tier opt-ins for high-res models (vision_tokens.model_tier). OFF: crops
    # and jersey tiles are fitted to the standard tier, so a high-res model sees
    # the same pixels Sonnet 4.6 does today. Detection frames are always standard.
    SCOREBOARD_CROP_HIRES: bool = False
    JERSEY_TILE_HIRES: bool = False

    # Film eval chunk 3 waste cuts. Each is also an admin flag (feature_flags.py);
    # these are the env defaults. All off / "5m" keep today's requests byte for byte.
    DETECT_COMPACT_JSON: bool = False          # detect_compact_json
    DETECT_VERIFY_SHARED_PREFIX: bool = False  # detect_verify_shared_prefix
    REPORT_COMPUTED_STATS: bool = False        # report_computed_stats
    # Cache lifetime on Message Batches requests: "5m" (today, no ttl key) or "1h".
    DETECT_BATCH_CACHE_TTL: str = "5m"

    # Message Batches API for the fast path and the scoreboard timeline (50% off
    # input and output). OFF by default: a game stays on the synchronous API, which
    # is what coaches get today. Deep mode ignores this flag because its passes
    # depend on each other inside a window. Set DETECT_USE_BATCH_API=true, or flip
    # the detect_batch_api admin toggle, to queue those calls instead.
    DETECT_USE_BATCH_API: bool = False

    # Scoreboard score-delta reconciliation (basketball accuracy fix without Opus). The
    # score bug is ground truth: the total only ticks up on a make, by the exact point
    # value (1 = free throw, 2/3 = field goal). When enabled, the model reports a raw
    # per-frame score read (score_reads) and a deterministic post-pass rewrites shot
    # make/miss and free-throw-vs-field-goal from the actual score change instead of a
    # per-frame guess. It only acts when a scoreboard is present and only on positive
    # evidence; an unreadable board leaves the shot untouched (never a guessed "Missed").
    # DB-overridable so it can be toggled live without a redeploy (see feature toggles).
    DETECT_SCORE_RECONCILE_ENABLED: bool = True

    # Dedicated scoreboard-timeline pass (basketball). The busy detection call, juggling
    # 200+ plays in one JSON, drops the per-frame score reads the reconciler needs. This
    # runs a SEPARATE cheap pass that reads ONLY the score bug off frames sampled across
    # the game (tiny JSON out, cached crops), builds the real score timeline, and feeds
    # the deterministic reconciler above. Proven: the bug reads at ~0.97 confidence when
    # asked on its own. Cadence = one read roughly every N seconds of film; capped calls
    # bound the extra spend. DB-overridable for live toggle.
    DETECT_SCORE_TIMELINE_ENABLED: bool = True
    DETECT_SCORE_TIMELINE_CADENCE_S: float = 5.0   # target one scoreboard read per this many seconds
    DETECT_SCORE_TIMELINE_MAX_CALLS: int = 180     # hard cap on scoreboard-only vision calls per run
    DETECT_SCORE_TIMELINE_BATCH: int = 6           # frames per scoreboard-only call
    # Dead-ball suppression: wide single-cam film can't support frame-accurate event
    # tagging (vision confabulates shots during stoppages), so the scoreboard is the
    # spine. A field goal can't be shot with the clock stopped (suppress it), and a
    # point that posts inside a PROLONGED frozen-clock window (timeout/dead ball) is
    # reported as "point scored, play unclear" instead of a fabricated made shot.
    DETECT_DEADBALL_SUPPRESS_ENABLED: bool = True
    DETECT_DEADBALL_FREEZE_S: float = 35.0         # clock frozen this long = prolonged dead ball
    # (set above a normal two-shot free-throw trip ~25-30s so real made FTs still lock;
    #  only clearly abnormal freezes — timeouts, extended stoppages — read as 'play unclear')
    # Synthesize scoreboard-confirmed makes: when the board ticks up but no detected shot
    # aligns (even after the relaxed mapping pass), the points are real, so log a
    # scoreboard-CONFIRMED make with the correct value (FT/FG/3) and the location + shooter
    # left blank and flagged for review, rather than drop a real point or invent a play.
    # This is what turns scattered "unclear points" into an accurate make/point count the
    # coach can trust. DB-overridable so it can be toggled live without a redeploy.
    DETECT_SCORE_SYNTHESIZE_ENABLED: bool = True

    # Football scoreboard attribution (the football analog of the basketball reconciler
    # above). When the film has a visible score bug (NFHS broadcast; most raw Hudl film has
    # none), the dedicated score-timeline pass reads the bug and the deterministic
    # reconciler locks scoring plays to the real score change: +6 touchdown, +3 field goal,
    # +1 PAT, +2 safety or two-point, +7/+8 the touchdown plus its try. It also marks a
    # field goal or extra point NO GOOD when the board did not move after the attempt, and
    # strips a phantom touchdown the board never credited, both only on positive evidence.
    # Shares the DETECT_SCORE_TIMELINE_* knobs. DB-overridable for a live toggle.
    DETECT_FOOTBALL_SCORE_RECONCILE_ENABLED: bool = True
    # When the board ticks up but no detected snap aligns, synthesize a scoreboard-confirmed
    # score of the right value with the scorer and detail left blank and flagged for review,
    # rather than drop a real score. Off = such points are counted as "unclear" only.
    DETECT_FOOTBALL_SCORE_SYNTHESIZE_ENABLED: bool = True

    # Stripe
    STRIPE_SECRET_KEY: str = ""
    STRIPE_WEBHOOK_SECRET: str = ""
    # Shared secret a monthly cron passes (?key=) to POST /admin/monthly-recap/run-due
    # so it can drive the recap sweep unattended. Empty = automation disabled (the
    # endpoint 403s), so the recap stays on-demand until Jay sets this.
    RECAP_CRON_SECRET: str = ""
    STRIPE_PRICE_COACH: str = ""
    STRIPE_PRICE_ATHLETIC_DEPT: str = ""
    STRIPE_PRICE_DISTRICT: str = ""
    # Annual (yearly-interval) Stripe price IDs. Leave empty and annual billing stays
    # dormant: the annual toggle never appears and /billing/checkout refuses annual with
    # a clear message. Set these to the yearly recurring price IDs and annual goes live
    # with NO code change. Annual grants the same tier + the same monthly included
    # allotment (reset monthly by the cron sweep, since a yearly invoice only fires once).
    STRIPE_PRICE_COACH_ANNUAL: str = ""
    STRIPE_PRICE_ATHLETIC_DEPT_ANNUAL: str = ""
    STRIPE_PRICE_DISTRICT_ANNUAL: str = ""
    # $7 USD one-time Live Tracker unlock (Live Game Logger + Halftime Sheet). The
    # Stripe Price ID (price_...) of a one-time price created in the Stripe dashboard.
    # Empty = checkout fails closed with a clear 503; nothing is inlined as price_data.
    STRIPE_PRICE_LIVE_TRACKER: str = ""

    # Resend
    RESEND_API_KEY: str = ""
    RESEND_DOMAIN: str = "cosbyaisolutions.com"
    EMAIL_FROM: str = "CoachLenz <noreply@cosbyaisolutions.com>"
    ADMIN_EMAIL: str = "info@cosbyaisolutions.com"
    # Comma-separated allowlist of platform super-admin emails. This is the ONLY
    # thing (besides an org's admin_level) that unlocks the /admin/* surface, which
    # can edit ANY org's plan/entitlements. Default empty = no email is admin until
    # set. e.g. ADMIN_EMAILS="aiwithjaycoz@gmail.com".
    ADMIN_EMAILS: str = ""
    # CoachLenz CRM (Lovable Cloud) feed for the admin back office. Read-only, server to
    # server. CRM_ADMIN_TOKEN is the same secret as the CRM's own admin key; it lives in
    # this service's environment only and is never returned by any endpoint or logged.
    CRM_ADMIN_URL: str = "https://coachlenz.com"
    CRM_ADMIN_TOKEN: str = ""
    # Where replies to the founder welcome email land. Empty -> jay@<RESEND_DOMAIN>.
    # Set this env to a monitored inbox (e.g. a Gmail) so "just reply" actually reaches Jay.
    FOUNDER_REPLY_TO: str = ""
    # Free Halftime Sheet PDF lead form (double opt-in, /live-tracker).
    # OUTBOUND SAFETY: lead emails (confirmation + PDF) go ONLY to addresses on
    # LEAD_EMAIL_ALLOWLIST (comma-separated emails and/or "@domain" entries) unless a
    # human sets LEAD_EMAIL_LIVE_SEND=true. Default off, so a staging deploy (even one
    # that forgot to set ENVIRONMENT) can never email a real coach. Production needs
    # LEAD_EMAIL_LIVE_SEND=true set deliberately.
    LEAD_EMAIL_LIVE_SEND: bool = False
    LEAD_EMAIL_ALLOWLIST: str = ""
    # Host of the frontend that serves /live-tracker/halftime-sheet/confirm. Staging
    # sets this to its own frontend URL so confirm links never point at production.
    LEAD_CONFIRM_BASE_URL: str = "https://app.coachlenz.com"
    # CAN-SPAM footer + RFC 8058 one-click unsubscribe for lead emails (Stage 2 QA M2).
    # Both FAIL CLOSED: if either is empty, no lead email is sent at all.
    # COMPANY_POSTAL_ADDRESS: the sender's physical postal address, printed in the footer.
    # PUBLIC_API_URL: this backend's public base URL; the List-Unsubscribe header points
    # one-click POSTs at {PUBLIC_API_URL}/leads/halftime-sheet/unsubscribe.
    COMPANY_POSTAL_ADDRESS: str = ""
    PUBLIC_API_URL: str = ""

    # Twilio
    TWILIO_ACCOUNT_SID: str = ""
    TWILIO_AUTH_TOKEN: str = ""
    TWILIO_VERIFY_SID: str = ""

    # Sentry
    SENTRY_DSN: Optional[str] = None

    # Which workers the API process runs in-process, alongside serving HTTP.
    #   "all"  (default) - every worker; matches historical behavior.
    #   "light"          - skip the OOM/CPU-heavy workers (ai_detect, ingest) so a
    #                      crash in a big detection job can't take the API down.
    #                      Set this once the dedicated worker service handles them.
    #   "none"           - API serves HTTP only; all jobs run on worker services.
    WORKERS_IN_API: str = "all"

    # App
    APP_URL: str = "https://coachlenz.com"
    ENVIRONMENT: str = "production"
    # Extra browser origins allowed for CORS AND for Stripe checkout return URLs,
    # beyond the built-in app origins. Comma-separated, each trimmed; blanks ignored.
    # Example: "https://staging.coachlenz.com,https://preview.coachlenz.com"
    CORS_EXTRA_ORIGINS: str = ""
    # Shared rate-limit storage. The API runs with multiple uvicorn workers, and
    # slowapi's default in-memory storage is PER-PROCESS, so each worker keeps its
    # own counter and the effective limit is ~Nx (N = worker count). Point this at
    # the Railway Redis (redis://...) so all workers share ONE counter and limits
    # are enforced correctly. Empty = in-memory (single-worker / local dev). A
    # Redis outage degrades to in-memory, never blocks requests (see ratelimit.py).
    REDIS_URL: str = ""
    MAX_UPLOAD_BYTES: int = 21474836480  # 20GB
    TRIAL_DAYS: int = 14
    TRIAL_GAME_LIMIT: int = 1

    # Encryption
    FERNET_KEY: str = ""
    # Grace-window key rotation: comma-separated OLD Fernet keys. Data is encrypted
    # with FERNET_KEY (the new primary) but decrypted against FERNET_KEY + these, so
    # rotating the key never orphans already-encrypted data. Drop an old key once all
    # data has been re-encrypted. See CREDENTIAL_ROTATION_SCHEDULE.md.
    FERNET_KEYS_PREVIOUS: str = ""

    # Admin
    ADMIN_PASSWORD: str = ""  # set a strong 12+ char value in prod; seed.py refuses empty/weak

    # Default monthly analysis cap for a coach with NO explicit CoachUsageLimit row
    # (the base coach plan). Before this, an absent row meant UNLIMITED deep-Opus
    # runs — a leaked token or an eager coach could run up unbounded API cost. This
    # is a generous backstop, not a normal-use limit; set high enough to never bite
    # a real coach. An explicit CoachUsageLimit row (AD/district) still overrides it,
    # and an explicit 0 there still means unlimited. 0 here disables the backstop.
    DEFAULT_MONTHLY_ANALYSIS_LIMIT: int = 300

    # Row Level Security backstop (see docs/security/rls-backstop-plan.md).
    # When true, each transaction stamps the request/worker org into the Postgres
    # session GUC `app.org_id` so RLS policies can scope every query. DEFAULT FALSE:
    # the plumbing stays dormant until policies are in place AND the DATABASE_URL is
    # cut over from the `postgres` superuser (which bypasses RLS) to the restricted
    # `app_rls` role. Flip to true only per the staged rollout, never casually.
    RLS_ENABLED: bool = False

    # Duplicate-run financial control (#4). When true, a SECOND billable analysis on
    # film that was already analyzed returns a needs_confirmation signal instead of
    # silently charging again; the frontend confirms, then the confirmed re-run also
    # notifies all team coaches (CLAUDE.md financial control). DEFAULT FALSE so the
    # backend and frontend can deploy first; flip on once both are live. The
    # failure-refund half of #4 is always active and needs no flag.
    RERUN_CONFIRMATION_ENABLED: bool = False

    # Recruiting directory disclosure consent (#17). When true, minting a public
    # recruiting link requires the coach to accept the directory-disclosure
    # attestation for that player first (collected in the enable dialog). DEFAULT
    # FALSE so it ships dormant until the frontend checkbox is live; existing links
    # keep working (the gate is at mint time, never at serve time).
    RECRUITING_CONSENT_ENABLED: bool = False

    @model_validator(mode="after")
    def _check_models(self):
        # Unknown model ids and thinking/effort pairs a model rejects are caught
        # here, at startup, not on the first paid call. They no longer stop every
        # service from booting: the problem is logged and kept, and the detect
        # worker and report writer refuse to run on it
        # (model_tiering.require_valid_settings). Film eval chunk 3, addendum 6.
        from backend.services import model_tiering
        model_tiering.record_startup_problem(self)
        return self

    class Config:
        env_file = ".env"
        case_sensitive = False


settings = Settings()
