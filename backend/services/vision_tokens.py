"""Standard-tier image size for Sonnet 4.6 and Haiku 4.5.

Anthropic bills visual tokens as ceil(width / 28) * ceil(height / 28) after
fitting the image to the standard tier: neither padded edge exceeds 1568 px
and the image costs at most 1568 tokens. Anything larger is downscaled by the
API, so sending it only wastes bytes. The fit below is the reference
implementation from the vision docs, so a frame we pre-size is the frame the
model actually sees.

High-resolution models (Opus 4.7 and later, including the grade pass) are a
different tier and must not be forced through this fit.
"""
import math

# Standard tier (Sonnet 4.6, Haiku 4.5, and every model that is not high-res).
SONNET_MAX_LONG_EDGE = 1568
STANDARD_MAX_EDGE = 1568
STANDARD_MAX_TOKENS = 1568


def count_image_tokens(width: int, height: int) -> int:
    """Visual tokens for an image that already fits the tier: one 28x28 patch."""
    return math.ceil(width / 28) * math.ceil(height / 28)


def fitted_size(
    width: int,
    height: int,
    max_edge: int = STANDARD_MAX_EDGE,
    max_tokens: int = STANDARD_MAX_TOKENS,
) -> tuple[int, int]:
    """Largest aspect-preserving size within the standard tier.

    Images that already fit are returned unchanged, so a small frame is never
    upscaled. The result's long edge is at most ``max_edge``.
    """
    width = max(1, int(width))
    height = max(1, int(height))

    def fits(w: int, h: int) -> bool:
        return (
            math.ceil(w / 28) * 28 <= max_edge
            and math.ceil(h / 28) * 28 <= max_edge
            and count_image_tokens(w, h) <= max_tokens
        )

    if fits(width, height):
        return (width, height)
    if height > width:
        resized_h, resized_w = fitted_size(height, width, max_edge, max_tokens)
        return (resized_w, resized_h)

    aspect_ratio = width / height
    lo, hi = 1, width  # lo always fits; hi never fits
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if fits(mid, max(round(mid / aspect_ratio), 1)):
            lo = mid
        else:
            hi = mid
    return (lo, max(round(lo / aspect_ratio), 1))


def even_size(width: int, height: int) -> tuple[int, int]:
    """Floor both sides to an even pixel count, never growing the image."""
    return (max(2, int(width) - int(width) % 2), max(2, int(height) - int(height) % 2))


def vision_scale_filter(max_edge: int = SONNET_MAX_LONG_EDGE) -> str:
    """ffmpeg scale that fits a frame inside a ``max_edge`` square.

    ``force_original_aspect_ratio=decrease`` never upscales, and the long edge
    of a landscape, portrait, or square source cannot exceed ``max_edge``.
    The trailing scale floors to even dimensions for the JPEG encoder.
    """
    edge = int(max_edge)
    return (
        f"scale={edge}:{edge}:force_original_aspect_ratio=decrease,"
        f"scale=trunc(iw/2)*2:trunc(ih/2)*2"
    )


# ── Model to tier (film eval chunk 2) ────────────────────────────────────────
# High-resolution tier: padded long edge up to 2576 px and up to 4784 visual
# tokens per image. Models on it, per the vision and pricing pages (read
# 2026-12-04): Opus 4.8 and the 5.x line. Every other model is standard.
# backend/evals/film_model_eval/pricing.py holds the same map (image_tier);
# a test keeps the two equal.
HIGH_RES_MAX_EDGE = 2576
HIGH_RES_MAX_TOKENS = 4784
STANDARD_TIER = "standard"
HIGH_RES_TIER = "high_res"
HIGH_RES_MODELS = frozenset({
    "claude-opus-4-8",
    "claude-sonnet-5-5",
    "claude-opus-5-5",
    "claude-haiku-5-5",
    "claude-fable-5-2",
})


def model_tier(model: str) -> str:
    return HIGH_RES_TIER if model in HIGH_RES_MODELS else STANDARD_TIER


def tier_limits(tier: str) -> tuple[int, int]:
    """(max_edge, max_tokens) for a tier."""
    if tier == HIGH_RES_TIER:
        return HIGH_RES_MAX_EDGE, HIGH_RES_MAX_TOKENS
    return STANDARD_MAX_EDGE, STANDARD_MAX_TOKENS


def send_tier(model: str, *, hires_opt_in: bool) -> str:
    """Tier to fit an image to before sending it to ``model``.

    Standard unless the model is high-res AND the caller opted in. With the
    opt-in off, a high-res model gets the same pixels a standard model sees
    today, so turning a next-model flag on does not change image cost or detail.
    """
    if hires_opt_in and model_tier(model) == HIGH_RES_TIER:
        return HIGH_RES_TIER
    return STANDARD_TIER
