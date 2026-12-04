"""Reference resize rule for both image tiers.

The standard-tier fit lives in backend/services/vision_tokens.py and is not
changed here. This module calls the same function with the high-resolution
limits, so both tiers share one implementation of the rule.

Vision docs, "Resolution and token cost" (read 2026-12-04):
  * cost = ceil(width / 28) * ceil(height / 28) visual tokens
  * standard tier (all models before Claude 4.7): long edge 1,568 px, 1,568 tokens
  * high-resolution tier (Claude 4.7 and later): long edge 2,576 px, 4,784 tokens
  * an image over either limit is downscaled to the largest aspect-preserving
    size that fits

backend.services.vision_tokens imports only ``math``, so this stays standalone.
"""
from __future__ import annotations

from typing import Optional

from backend.services.vision_tokens import count_image_tokens, fitted_size

from . import pricing


def tier_fit(width: int, height: int, tier: str) -> tuple[int, int]:
    """Size the API processes for an image on ``tier``. Never upscales."""
    limits = pricing.TIER_LIMITS[tier]
    return fitted_size(width, height, max_edge=limits["max_edge"], max_tokens=limits["max_tokens"])


def tier_tokens(width: int, height: int, tier: str) -> int:
    """Billed visual tokens for an image of this size sent unresized on ``tier``."""
    w, h = tier_fit(width, height, tier)
    return count_image_tokens(w, h)


def billed_tokens(width: int, height: int, model: str, prefit: Optional[str] = None) -> int:
    """Visual tokens a model bills for one image.

    ``prefit`` is the tier the pipeline resizes to before sending (``"standard"``
    is what detection does today). None sends the image as extracted, so a
    high-resolution model bills its own, larger tier.
    """
    w, h = int(width), int(height)
    if prefit:
        w, h = tier_fit(w, h, prefit)
    return tier_tokens(w, h, pricing.image_tier(model))


# The docs table, as (source size, standard size, standard tokens, high-res size, high-res tokens).
DOCS_TABLE = [
    ((200, 200), (200, 200), 64, (200, 200), 64),
    ((1000, 1000), (1000, 1000), 1296, (1000, 1000), 1296),
    ((1092, 1092), (1092, 1092), 1521, (1092, 1092), 1521),
    ((1920, 1080), (1456, 819), 1560, (1920, 1080), 2691),
    ((2000, 1500), (1269, 952), 1564, (2000, 1500), 3888),
    ((3840, 2160), (1456, 819), 1560, (2576, 1449), 4784),
]
