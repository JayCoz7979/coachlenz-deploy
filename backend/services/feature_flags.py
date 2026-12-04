"""Runtime feature-flag control plane.

A platform admin toggles features from the admin panel; the value is stored in the
feature_flags table and read at request time, so a change takes effect WITHOUT a
redeploy. Each flag has an env-var default (the value shipped in Railway); a DB row
overrides it. Absence of a row = use the env default.

Adding a new toggle is two steps: (1) add an entry to FLAGS here, naming the
settings bool that is its default; (2) at the check site, call
`await is_enabled(db, "<key>")` instead of reading settings directly.
"""
import time

from sqlalchemy import select

from backend.config import settings
from backend.models.feature_flag import FeatureFlag

# The togglable features. `env_default` is the Settings attribute used when there's
# no DB override. `category` groups them in the admin UI.
FLAGS: dict[str, dict] = {
    "rerun_confirmation": {
        "label": "Duplicate-run confirmation",
        "description": "Require the coach to confirm — and notify all team coaches — before a 2nd billable analysis on already-analyzed film.",
        "category": "Financial controls",
        "env_default": "RERUN_CONFIRMATION_ENABLED",
    },
    "recruiting_consent": {
        "label": "Recruiting disclosure consent",
        "description": "Require a per-player disclosure attestation before a public recruiting link can be minted.",
        "category": "Compliance",
        "env_default": "RECRUITING_CONSENT_ENABLED",
    },
    "detect_batch_api": {
        "label": "Film analysis Batch API",
        "description": "Queue fast-path detection and scoreboard reads on the Message Batches API (about half the token price). The run waits for the batch. Deep analysis stays synchronous. Off leaves every game on the live API.",
        "category": "Analysis cost",
        "env_default": "DETECT_USE_BATCH_API",
    },
    "detect_deadtime_skip": {
        "label": "Basketball dead-time skip",
        "description": "On basketball fast, drop static windows before the coverage cap. Full coverage always keeps those windows. The admin row wins over DETECT_DEADTIME_SKIP. With no row, that env default is used.",
        "category": "Analysis cost",
        "env_default": "DETECT_DEADTIME_SKIP",
    },
    "detect_deadtime_fill_cap": {
        "label": "Fill the cap with live windows",
        "description": "Off (the default) keeps a long basketball film cost-neutral with today's prod: after static windows are dropped, the coverage cap shrinks by the same fraction. On fills the original cap with live windows, which sends more calls. The admin row wins over DETECT_DEADTIME_FILL_CAP.",
        "category": "Analysis cost",
        "env_default": "DETECT_DEADTIME_FILL_CAP",
    },
    "scoreboard_haiku": {
        "label": "Haiku scoreboard reads",
        "description": "Read the score bug with Haiku instead of Sonnet. Off uses Sonnet. Turn on only after Haiku and Sonnet agree on 3 or more staging films with a score bug: at least 98% digit agreement and no change in scoring plays. A Haiku reply that is not valid JSON is retried on Sonnet.",
        "category": "Analysis cost",
        "env_default": "DETECT_SCOREBOARD_HAIKU",
    },
    # Next-model flags (film eval chunk 2). Turn on in this order, each only after
    # its check passes: scoreboard, detection, verify, report. Off is today.
    # docs/runbooks/feature-flags.md has the checks and how to turn each off.
    "scoreboard_model_next": {
        "label": "Next scoreboard model",
        "description": "Read the score bug (probe and timeline) with SCOREBOARD_MODEL_NEXT_ID, default Haiku 5.5. Wins over Haiku scoreboard reads. Invalid JSON, or a slice whose reads fail the score-delta check, is re-read once on the Sonnet scoreboard model. Turn on first, after the 3-film digit check passes. Off uses today's scoreboard model.",
        "category": "Analysis cost",
        "env_default": "SCOREBOARD_MODEL_NEXT_ENABLED",
    },
    "detect_model_next": {
        "label": "Next detection model",
        "description": "Run detection and the jersey pass on DETECT_MODEL_NEXT_ID, default Sonnet 5.5, with DETECT_EFFORT and DETECT_THINKING. Turn on after the basketball pass bars pass against Sonnet 4.6. Off uses Sonnet 4.6.",
        "category": "Analysis cost",
        "env_default": "DETECT_MODEL_NEXT_ENABLED",
    },
    "verify_model_next": {
        "label": "Next verify model",
        "description": "Run deep-mode verify and play grading on VERIFY_MODEL_NEXT_ID, default Opus 5.5, with VERIFY_EFFORT. Turn on after detection is on and stable. Off uses Opus 4.8.",
        "category": "Analysis cost",
        "env_default": "VERIFY_MODEL_NEXT_ENABLED",
    },
    "report_model_next": {
        "label": "Next report model",
        "description": "Write reports with REPORT_MODEL_NEXT_ID, default Sonnet 5.5, with REPORT_EFFORT and REPORT_THINKING. Turn on last. Off uses ANTHROPIC_MODEL.",
        "category": "Analysis cost",
        "env_default": "REPORT_MODEL_NEXT_ENABLED",
    },
    # Waste-cut and report flags (film eval chunk 3). Each keeps every coaching
    # field and every play. Off is today, byte for byte.
    "detect_compact_json": {
        "label": "Compact detection JSON",
        "description": "Ask detection for short keys and numbered enum codes, then decode the reply back to today's exact play dict before anything reads it. Cuts output tokens. The detection prompt text is unchanged; a format note is added after it. Off sends today's request.",
        "category": "Analysis cost",
        "env_default": "DETECT_COMPACT_JSON",
    },
    "detect_verify_shared_prefix": {
        "label": "Shared prefix for made/miss verify",
        "description": "Send the basketball fast made/miss verify with the same cached system text as detection, and move its own instructions, unchanged, into the user turn, so the frames hit the detection cache. Off sends today's verify request.",
        "category": "Analysis cost",
        "env_default": "DETECT_VERIFY_SHARED_PREFIX",
    },
    "report_computed_stats": {
        "label": "Computed report stats",
        "description": "Build the basketball report's shooting lines, free throws, score line and runs in code from the saved plays, and hand them to the report model to copy, not count. Off sends today's report prompt.",
        "category": "Analysis cost",
        "env_default": "REPORT_COMPUTED_STATS",
    },
}

_TTL_SECONDS = 20.0
_cache: dict[str, tuple[bool, float]] = {}  # key -> (value, expires_at monotonic)


def env_default(key: str) -> bool:
    """The shipped default for a flag (its env var), used when no DB override exists."""
    attr = FLAGS.get(key, {}).get("env_default")
    return bool(getattr(settings, attr, False)) if attr else False


async def is_enabled(db, key: str) -> bool:
    """True if the feature is on. DB override wins; otherwise the env default. Cached
    ~20s per worker so it isn't a DB hit on every request (a toggle propagates to all
    workers within the TTL). Never raises — a DB hiccup falls back to the env default."""
    now = time.monotonic()
    cached = _cache.get(key)
    if cached and cached[1] > now:
        return cached[0]
    value: bool | None = None
    try:
        res = await db.execute(select(FeatureFlag.enabled).where(FeatureFlag.key == key))
        value = res.scalar_one_or_none()
    except Exception:
        value = None
    if value is None:
        value = env_default(key)
    _cache[key] = (value, now + _TTL_SECONDS)
    return value


async def list_flags(db) -> list[dict]:
    """Every registered flag with its current effective state, for the admin panel."""
    res = await db.execute(select(FeatureFlag))
    overrides = {f.key: f for f in res.scalars().all()}
    out = []
    for key, meta in FLAGS.items():
        o = overrides.get(key)
        out.append({
            "key": key,
            "label": meta["label"],
            "description": meta["description"],
            "category": meta["category"],
            "enabled": bool(o.enabled) if o is not None else env_default(key),
            "source": "override" if o is not None else "default",
            "env_default": env_default(key),
        })
    return out


async def set_flag(db, key: str, enabled: bool, user_id) -> None:
    """Upsert an override for `key`. Invalidates this worker's cache immediately;
    other workers refresh within the TTL."""
    if key not in FLAGS:
        raise ValueError(f"unknown feature flag: {key}")
    existing = (await db.execute(select(FeatureFlag).where(FeatureFlag.key == key))).scalar_one_or_none()
    if existing is None:
        db.add(FeatureFlag(key=key, enabled=enabled, updated_by=user_id))
    else:
        existing.enabled = enabled
        existing.updated_by = user_id
    await db.commit()
    _cache.pop(key, None)


def _clear_cache() -> None:
    """Test hook: drop the per-worker cache."""
    _cache.clear()
