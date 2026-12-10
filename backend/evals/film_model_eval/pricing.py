"""Model prices for the film model eval. Single source of truth for this package.

Every number below was read from the official Anthropic pricing page on
DOCS_READ_DATE (America/Chicago). Re-check the page before relying on it:
prices change and a stale table silently skews every comparison.

Rules this module enforces:
  * An unknown model id raises UnknownModelError. It never falls back to
    Sonnet pricing, because a silent fallback hides a wrong price.
  * Haiku 5.5 is priced by prompt length. A request whose prompt (all input
    tokens, including cache reads and cache writes) is over 100,000 tokens pays
    the higher row. Each request is priced on its own.
  * The Batch API is 50% off input and output. The production meter
    (worker_ai_detect._cost_summary) and PR #317's cost model apply the same
    half rate to cache tokens on the batch path, so this module does too.
  * Cache writes have a 5 minute rate and a 1 hour rate.
  * Image tier: Claude 4.7 and later models (Opus 4.8 and every 5.x model) use
    the high-resolution tier. Sonnet 4.6 and Haiku 4.5 use the standard tier.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

# ── Sources (read 2026-12-04, America/Chicago) ──────────────────────────────
DOCS_READ_DATE = "2026-12-04"
DOCS_PRICING_URL = "https://platform.claude.com/docs/en/about-claude/pricing"
DOCS_MODELS_URL = "https://platform.claude.com/docs/en/models/overview"
DOCS_VISION_URL = "https://platform.claude.com/docs/en/build-with-claude/vision"
DOCS_EFFORT_URL = "https://platform.claude.com/docs/en/build-with-claude/effort"
DOCS_THINKING_URL = "https://platform.claude.com/docs/en/build-with-claude/thinking"
DOCS_BATCH_URL = "https://platform.claude.com/docs/en/build-with-claude/batch-processing"

BATCH_DISCOUNT = 0.5  # pricing page: "50 percent discount on both input and output tokens"

# Image tiers (vision page, "Resolution and token cost").
STANDARD = "standard"
HIGH_RES = "high_res"
TIER_LIMITS = {
    STANDARD: {"max_edge": 1568, "max_tokens": 1568},
    HIGH_RES: {"max_edge": 2576, "max_tokens": 4784},
}

# Tokenizer families. The pricing page says Claude 4.7 and later models use a
# newer tokenizer that "produces approximately 30% more tokens for the same
# text". The Dec 4 brief uses 1.35 (from the words-per-token note). The default
# below follows the brief and stays overridable by a measured value.
LEGACY_TOKENIZER = "legacy"
NEW_TOKENIZER = "new"
DEFAULT_NEW_TOKENIZER_FACTOR = 1.35
DOCS_TOKENIZER_FACTOR = 1.30

# Haiku 5.5 long-prompt boundary (pricing page).
HAIKU_55_LONG_PROMPT_THRESHOLD = 100_000


class UnknownModelError(KeyError):
    """Raised for a model id that is not in MODEL_PRICES."""


@dataclass(frozen=True)
class Rates:
    """USD per million tokens."""
    input: float
    output: float
    cache_write_5m: float
    cache_write_1h: float
    cache_read: float


@dataclass(frozen=True)
class ModelPrice:
    model: str
    name: str
    rates: Rates
    image_tier: str
    tokenizer: str
    # (threshold, rates above threshold) for models priced by prompt length.
    long_prompt: Optional[tuple[int, Rates]] = None
    notes: str = ""

    @property
    def cache_read_multiplier(self) -> float:
        return round(self.rates.cache_read / self.rates.input, 4)


# API default effort when a request sends no output_config.effort, from the effort
# page (DOCS_EFFORT_URL, read DOCS_READ_DATE): high, except Opus 5.5 and Haiku 5.5,
# which default to medium. Models before the 4.7 line take no effort field here.
DEFAULT_EFFORT: dict[str, str] = {
    "claude-fable-5-2": "high",
    "claude-opus-5-5": "medium",
    "claude-sonnet-5-5": "high",
    "claude-haiku-5-5": "medium",
}


MODEL_PRICES: dict[str, ModelPrice] = {
    "claude-fable-5-2": ModelPrice(
        "claude-fable-5-2", "Claude Fable 5.2",
        Rates(8.0, 40.0, 10.0, 16.0, 0.20), HIGH_RES, NEW_TOKENIZER,
        notes="Adaptive thinking, always on. Offline gold labeling only, never production.",
    ),
    "claude-opus-5-5": ModelPrice(
        "claude-opus-5-5", "Claude Opus 5.5",
        Rates(4.0, 20.0, 5.0, 8.0, 0.20), HIGH_RES, NEW_TOKENIZER,
        notes="Adaptive thinking, always on; default effort medium.",
    ),
    "claude-sonnet-5-5": ModelPrice(
        "claude-sonnet-5-5", "Claude Sonnet 5.5",
        Rates(2.0, 10.0, 2.50, 4.0, 0.10), HIGH_RES, NEW_TOKENIZER,
        notes=("Adaptive thinking; default effort high. thinking type disabled returns 400; "
               "between_tools turns off up-front thinking at effort high or below."),
    ),
    "claude-haiku-5-5": ModelPrice(
        "claude-haiku-5-5", "Claude Haiku 5.5",
        Rates(0.10, 0.50, 0.125, 0.20, 0.01), HIGH_RES, NEW_TOKENIZER,
        long_prompt=(HAIKU_55_LONG_PROMPT_THRESHOLD, Rates(0.50, 2.50, 0.625, 1.0, 0.05)),
        notes="Adaptive thinking; default effort medium; disabled accepted at effort high or below.",
    ),
    "claude-sonnet-4-6": ModelPrice(
        "claude-sonnet-4-6", "Claude Sonnet 4.6",
        Rates(3.0, 15.0, 3.75, 6.0, 0.30), STANDARD, LEGACY_TOKENIZER,
        notes="Today's detection, scoreboard and report model.",
    ),
    "claude-opus-4-8": ModelPrice(
        "claude-opus-4-8", "Claude Opus 4.8",
        Rates(5.0, 25.0, 6.25, 10.0, 0.50), HIGH_RES, NEW_TOKENIZER,
        notes="Today's verify and grade model. Claude 4.7+, so high-res tier and newer tokenizer.",
    ),
    "claude-haiku-4-5": ModelPrice(
        "claude-haiku-4-5", "Claude Haiku 4.5",
        Rates(1.0, 5.0, 1.25, 2.0, 0.10), STANDARD, LEGACY_TOKENIZER,
        notes="Today's scoreboard_haiku option (flag off).",
    ),
}


DOCS_CACHING_URL = "https://platform.claude.com/docs/en/build-with-claude/prompt-caching"

# Shortest prompt that can be cached (prompt caching docs, read 2026-12-04).
# Shorter prompts are "processed without caching, and no error is returned".
MIN_CACHEABLE_TOKENS = {
    "claude-fable-5-2": 512, "claude-opus-5-5": 512, "claude-sonnet-5-5": 512,
    "claude-haiku-5-5": 512, "claude-opus-4-8": 1024, "claude-sonnet-4-6": 1024,
    "claude-haiku-4-5": 4096,
}


def min_cacheable_tokens(model: str) -> int:
    get_price(model)  # raises for an unknown model
    return MIN_CACHEABLE_TOKENS[model]


def get_price(model: str) -> ModelPrice:
    try:
        return MODEL_PRICES[model]
    except KeyError:
        raise UnknownModelError(
            f"no price for model {model!r}; add it to pricing.MODEL_PRICES from {DOCS_PRICING_URL}"
        ) from None


def image_tier(model: str) -> str:
    return get_price(model).image_tier


def tokenizer_factor(model: str, override: Optional[float] = None) -> float:
    """Factor to turn a legacy-tokenizer text count into this model's count.

    1.0 for Sonnet 4.6 and Haiku 4.5. DEFAULT_NEW_TOKENIZER_FACTOR for 4.7+
    models unless ``override`` (a measured value) is given.
    """
    if get_price(model).tokenizer == LEGACY_TOKENIZER:
        return 1.0
    return float(override) if override is not None else DEFAULT_NEW_TOKENIZER_FACTOR


def rates_for(model: str, prompt_tokens: int = 0) -> Rates:
    """Rates for one request. ``prompt_tokens`` is every input token, including cache."""
    p = get_price(model)
    if p.long_prompt and prompt_tokens > p.long_prompt[0]:
        return p.long_prompt[1]
    return p.rates


def request_cost(
    model: str,
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_write_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_ttl: str = "5m",
    batch: bool = False,
) -> float:
    """USD for one request. ``input_tokens`` excludes cache tokens (API usage semantics)."""
    if cache_ttl not in ("5m", "1h"):
        raise ValueError("cache_ttl must be '5m' or '1h'")
    prompt = input_tokens + cache_write_tokens + cache_read_tokens
    r = rates_for(model, prompt)
    cw = r.cache_write_5m if cache_ttl == "5m" else r.cache_write_1h
    usd = (input_tokens * r.input + output_tokens * r.output
           + cache_write_tokens * cw + cache_read_tokens * r.cache_read) / 1_000_000
    return usd * (BATCH_DISCOUNT if batch else 1.0)


def bulk_cost(
    model: str,
    *,
    input_tokens: float = 0,
    output_tokens: float = 0,
    cache_write_tokens: float = 0,
    cache_read_tokens: float = 0,
    cache_ttl: str = "5m",
    batch: bool = False,
    prompt_tokens_per_request: int = 0,
) -> float:
    """USD for many requests' summed tokens, priced at the row for one request's prompt size."""
    r = rates_for(model, prompt_tokens_per_request)
    cw = r.cache_write_5m if cache_ttl == "5m" else r.cache_write_1h
    usd = (input_tokens * r.input + output_tokens * r.output
           + cache_write_tokens * cw + cache_read_tokens * r.cache_read) / 1_000_000
    return usd * (BATCH_DISCOUNT if batch else 1.0)


def price_row(model: str) -> dict:
    """Per-MTok prices for the ledger columns."""
    r = get_price(model).rates
    return {
        "usd_in_price_per_mtok": r.input,
        "usd_out_price_per_mtok": r.output,
        "usd_cache_write_per_mtok": r.cache_write_5m,
        "usd_cache_read_per_mtok": r.cache_read,
    }
