"""Code-derived fast-path cost per game. This is not a measurement.

Image tokens use the standard-tier fit in ``vision_tokens`` (what Sonnet 4.6 and
Haiku 4.5 actually bill). A 2x score-crop upscale and a 1600px extract both land
on the same billed size as the fitted frame, so those two cuts do not change
the image bill. They stop us uploading pixels the model discards.

The one measured anchor is the 4 Oct 2026 fast-full basketball run: 251 Sonnet
calls, $12.68, no Opus (qa/QA_REPORT.md). The writeup does not say whether that
film had a scoreboard. The output-token count below is the residual that makes
a no-scoreboard reconstruction of that run equal $12.68 after image tokens and
the cached system prompt. Every other figure uses that same residual, so the
deltas are the pipeline changes, not a second measurement.

Dead-time skip is not given a dollar value here. The fraction of a game that is
static is not in the code. The figures are the cap-filling case (every window
is live action). A real game with static windows costs less than this, because
those windows are dropped before the cap.
"""
from __future__ import annotations

from backend.services.vision_tokens import count_image_tokens, fitted_size
# MODEL_PRICING is built from backend/evals/film_model_eval/pricing.py (via
# model_tiering.meter_rates), the one price table the worker meter, this file and
# the eval share. The 4.x numbers are unchanged, so every figure here is too.
from backend.workers.worker_ai_detect import (
    DETECT_MODEL,
    FRAMES_PER_BATCH,
    JERSEY_FRAMES_PER_PLAY,
    MAX_JERSEY_PLAYS,
    MAX_SEGMENTS_PER_RUN,
    MAX_SEGMENTS_PER_RUN_BB_FAST,
    MODEL_PRICING,
    HAIKU_SCOREBOARD_MODEL,
    DETECTION_PROMPT,
    DETECTION_PROMPT_BASKETBALL,
    SCORE_TIMELINE_PROMPT_BB,
)

# The only measured fast-full basketball total, and the call count reported with it.
MEASURED_BB_CALLS = 251
MEASURED_BB_USD = 12.68

# Scoreboard timeline knobs (config defaults). One read per 5s across a game that
# fills the 180-call cap. 6 frames per call, crops only.
TIMELINE_CALLS = 180
TIMELINE_FRAMES = 6
TIMELINE_OUTPUT_TOKENS = 400


def _tokens(width: int, height: int) -> int:
    fw, fh = fitted_size(width, height)
    return count_image_tokens(fw, fh)


def _prompt_tokens(text: str) -> int:
    """Rough token count for a cached instruction prompt. Labeled as an estimate."""
    return max(1, len(text) // 4)


def frame_geometry(*, width: int, scoreboard: bool, upscale_crops: bool) -> dict:
    """Billed visual tokens for one 16:9 frame and its score strips.

    ``width`` is the extracted frame width (1600 on the old path, the fitted
    width on the new one). Crops are the lower 26% and upper 16% of the frame.
    ``upscale_crops`` doubles those strips before the tier fit, which is what
    the old path did and what the API then undoes.
    """
    height = int(round(width * 9 / 16))
    full = _tokens(width, height)
    lower_h = height - int(height * 0.74)
    upper_h = int(height * 0.16)
    scale = 2 if upscale_crops else 1
    lower = _tokens(width * scale, max(1, lower_h) * scale)
    upper = _tokens(width * scale, max(1, upper_h) * scale)
    crops = (lower + upper) if scoreboard else 0
    return {"full": full, "crops": crops, "total": full + crops}


def _usd(pricing: dict, *, image: int, out: int, cache_w: int, cache_r: int, batch: bool) -> float:
    mult = 0.5 if batch else 1.0
    return (image * pricing["in"] + out * pricing["out"]
            + cache_w * pricing["cache_w"] + cache_r * pricing["cache_r"]) / 1_000_000 * mult


def _cached_prompt_cost(calls: int, prompt_tokens: int, pricing: dict, *, batch: bool) -> tuple[int, int, float]:
    """First call writes the prompt cache; the rest read it."""
    if calls <= 0:
        return 0, 0, 0.0
    cache_w = prompt_tokens
    cache_r = prompt_tokens * (calls - 1)
    return cache_w, cache_r, _usd(pricing, image=0, out=0, cache_w=cache_w, cache_r=cache_r, batch=batch)


def detect_output_tokens() -> int:
    """Output tokens per detection call implied by the Oct 4 $12.68 measurement.

    Solved so a 251-call, no-scoreboard, Sonnet-only run with one fitted 16:9
    frame per sample (the old 1600px extract, which bills the same as 1568)
    plus the cached basketball prompt equals that measured total.
    """
    geo = frame_geometry(width=1600, scoreboard=False, upscale_crops=False)
    pricing = MODEL_PRICING[DETECT_MODEL]
    calls = MEASURED_BB_CALLS
    image = calls * FRAMES_PER_BATCH * geo["total"]
    prompt = _prompt_tokens(DETECTION_PROMPT_BASKETBALL)
    cache_w, cache_r, cache_usd = _cached_prompt_cost(calls, prompt, pricing, batch=False)
    image_usd = image * pricing["in"] / 1_000_000
    residual = MEASURED_BB_USD - image_usd - cache_usd
    per_call = residual * 1_000_000 / (calls * pricing["out"])
    return max(0, int(round(per_call)))


def _detect_stage(calls: int, geo: dict, prompt: str, *, batch: bool) -> dict:
    pricing = MODEL_PRICING[DETECT_MODEL]
    out_each = detect_output_tokens()
    image = calls * FRAMES_PER_BATCH * geo["total"]
    out = calls * out_each
    prompt_tokens = _prompt_tokens(prompt)
    cache_w, cache_r, _ = _cached_prompt_cost(calls, prompt_tokens, pricing, batch=batch)
    usd = _usd(pricing, image=image, out=out, cache_w=cache_w, cache_r=cache_r, batch=batch)
    return {
        "calls": calls,
        "image_tokens": image,
        "output_tokens": out,
        "usd": round(usd, 2),
        "model": DETECT_MODEL,
        "batch": batch,
    }


def _timeline_stage(*, batch: bool, model: str) -> dict:
    # Crops only. Geometry is identical with or without the 2x upscale.
    geo = frame_geometry(width=1600, scoreboard=True, upscale_crops=True)
    per_frame = geo["crops"]
    pricing = MODEL_PRICING[model]
    calls = TIMELINE_CALLS
    image = calls * TIMELINE_FRAMES * per_frame
    out = calls * TIMELINE_OUTPUT_TOKENS
    prompt_tokens = _prompt_tokens(SCORE_TIMELINE_PROMPT_BB)
    cache_w, cache_r, _ = _cached_prompt_cost(calls, prompt_tokens, pricing, batch=batch)
    usd = _usd(pricing, image=image, out=out, cache_w=cache_w, cache_r=cache_r, batch=batch)
    return {
        "calls": calls,
        "image_tokens": image,
        "output_tokens": out,
        "usd": round(usd, 2),
        "model": model,
        "batch": batch,
    }


def _jersey_stage() -> dict:
    """EAGLE EYE at its cap. Football and flag only. Not on the batch path.

    Tiles come off a 2400px-wide frame, the player band, split 60/40. Each tile
    is fit to the standard tier, which is what Sonnet bills. The pass already
    did not 2x-upscale.
    """
    width, height = 2400, 1350
    band_h = int(height * 0.90) - int(height * 0.12)
    tile_w = int(width * 0.60)
    tokens = _tokens(tile_w, band_h)
    images = MAX_JERSEY_PLAYS * JERSEY_FRAMES_PER_PLAY * 2
    pricing = MODEL_PRICING[DETECT_MODEL]
    image = images * tokens
    # A jersey read is a short JSON list, not a full play breakdown.
    out = MAX_JERSEY_PLAYS * 300
    usd = _usd(pricing, image=image, out=out, cache_w=0, cache_r=0, batch=False)
    return {
        "calls": MAX_JERSEY_PLAYS,
        "image_tokens": image,
        "output_tokens": out,
        "usd": round(usd, 2),
        "model": DETECT_MODEL,
        "batch": False,
    }


def game_cost(*, sport: str, scoreboard: bool, batch: bool = False, legacy_images: bool = False,
              haiku_scoreboard: bool = False) -> dict:
    """Cap-filling fast-path cost for one sport.

    ``legacy_images`` uses the pre-change extract (1600px, 2x crops). Those
    bill the same standard-tier tokens as the fitted frame. The scoreboard
    timeline is Sonnet unless ``haiku_scoreboard`` is set, which is the
    non-default flag. ``batch`` applies the 50% Batch API rate to detection
    and the timeline. The jersey pass stays at the live rate.
    """
    bb = sport == "basketball"
    calls = MAX_SEGMENTS_PER_RUN_BB_FAST if bb else MAX_SEGMENTS_PER_RUN
    prompt = DETECTION_PROMPT_BASKETBALL if bb else DETECTION_PROMPT
    width = 1600 if legacy_images else 1568
    geo = frame_geometry(width=width, scoreboard=scoreboard, upscale_crops=legacy_images and scoreboard)
    detect = _detect_stage(calls, geo, prompt, batch=batch)
    timeline = None
    if scoreboard:
        timeline = _timeline_stage(
            batch=batch,
            model=HAIKU_SCOREBOARD_MODEL if haiku_scoreboard else DETECT_MODEL,
        )
    jersey = None if bb else _jersey_stage()
    total = detect["usd"] + (timeline["usd"] if timeline else 0) + (jersey["usd"] if jersey else 0)
    return {
        "sport": sport,
        "scoreboard": scoreboard,
        "batch": batch,
        "legacy_images": legacy_images,
        "detect": detect,
        "timeline": timeline,
        "jersey": jersey,
        "total_usd": round(total, 2),
        "note": "cap-filling fast path; dead-time fraction not applied; code-derived, not measured",
    }
