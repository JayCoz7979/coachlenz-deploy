"""Stage-by-stage cost per game for the film pipeline.

Two jobs:

1. Regression. ``pr317_table()`` reproduces PR #317's code-derived table to the
   cent (backend/services/analysis_cogs.py at 5b14dc8). The constants below are
   frozen copies of worker_ai_detect.py values at that commit; a test re-reads
   them from the source file with ``ast`` (no import) so a drift is caught.

2. Reprice. ``game_cost(GameConfig(...))`` prices any per-stage choice of model,
   effort, thinking mode, frame size and tier, tokenizer factor, thinking
   output factor, live or batch, cache hit rate, and calls per stage.

Everything is ESTIMATE unless a stage is fed measured token counts
(``Stage.measured``), in which case that stage is MEASURED.

How the numbers are built (same method as analysis_cogs.py):
  * images: billed visual tokens per image from image_tier.billed_tokens
  * cached system prompt: first call writes the cache, the rest read it
    (``cache_hit_rate`` of the remaining calls), text estimated at len/4
  * detection output tokens per call: the residual that makes a 251-call,
    no-scoreboard Sonnet 4.6 run equal the one measured game ($12.68, Oct 4)
  * 4.7+ models: text tokens (prompt and output) x tokenizer factor, and
    output x thinking factor when adaptive thinking is on
  * batch: half price on detection, timeline and report; the jersey pass is
    not on the batch path today, so it stays live
"""
from __future__ import annotations

import argparse
import ast
import json
import math
from dataclasses import dataclass, field, replace
from typing import Optional

from . import pricing
from .image_tier import billed_tokens

# ── Frozen from backend/workers/worker_ai_detect.py at 5b14dc8 ──────────────
WORKER_CONSTANTS = {
    "FRAMES_PER_BATCH": 5,                 # line 44
    "DETECT_MODEL": "claude-sonnet-4-6",   # line 92
    "VERIFY_MODEL": "claude-opus-4-8",     # line 93
    "HAIKU_SCOREBOARD_MODEL": "claude-haiku-4-5",  # line 97
    "DETECT_MAX_TOKENS": 8192,
    "MAX_SEGMENTS_PER_RUN": 150,           # line 143
    "MAX_SEGMENTS_PER_RUN_BB_FAST": 250,   # line 149
    "MAX_JERSEY_PLAYS": 90,
    "JERSEY_FRAMES_PER_PLAY": 5,
    "JERSEY_HIRES_WIDTH": 2400,
    "MAX_GRADE_PLAYS": 60,
    "GRADE_FRAMES_PER_PLAY": 5,
}
# len(prompt) // 4, the same rough count analysis_cogs._prompt_tokens uses.
PROMPT_TOKENS_EST = {
    "DETECTION_PROMPT_BASKETBALL": 4818,   # 19,273 chars, line 510
    "DETECTION_PROMPT": 3082,              # 12,328 chars, line 260
    "SCORE_TIMELINE_PROMPT_BB": 318,       # 1,273 chars, line 654
    "SCORE_TIMELINE_PROMPT_FB": 304,       # 1,216 chars, line 674
    "VERIFY_PROMPT_BB": 364,               # line 465
    "VERIFY_PROMPT": 313,                  # line 454
    "JERSEY_PROMPT": 375,                  # line 203
}
# analysis_cogs.py lines 38 to 45.
MEASURED_BB_CALLS = 251
MEASURED_BB_USD = 12.68
TIMELINE_CALLS = 180
TIMELINE_FRAMES = 6
TIMELINE_OUTPUT_TOKENS = 400
JERSEY_OUTPUT_TOKENS = 300   # analysis_cogs._jersey_stage
# PR #317 R2-3 sample film: N windows, S static, default cap shrinks by the skipped fraction.
SAMPLE_N, SAMPLE_S = 432, 130

DEFAULT_THINKING_FACTOR = 1.3   # brief's projection; overridable by a measured value

# Effort is priced (review fix D3), not only recorded. The effort page
# (pricing.DOCS_EFFORT_URL, read 2026-12-04) says effort shapes every output
# token, thinking and text, and gives no per-level numbers: "low: Significant
# token savings with some capability reduction", "medium: Balanced approach with
# moderate token savings", high is the default for Sonnet 5.5. So these are
# ESTIMATES, output multipliers on the visible-output baseline, to be replaced
# by the first live run's measured output tokens:
#   adaptive thinking: low 1.3 (the brief's projection, unchanged from chunk 1),
#     high 2.0, so low saves 1 - 1.3/2.0 = 35% of output against high
#     ("significant"); medium 1.6 saves 1 - 1.6/2.0 = 20% ("moderate").
#   thinking off or between_tools with no tools (no up-front thinking): effort
#     only changes how much text comes back: low 1.0, medium 1.1, high 1.2.
# A 5.x request with no effort runs at the API default (pricing.DEFAULT_EFFORT).
# Models before 5.x take no effort and keep factor 1.0.
EFFORT_THINKING_FACTOR = {"low": DEFAULT_THINKING_FACTOR, "medium": 1.6, "high": 2.0}
EFFORT_TEXT_FACTOR = {"low": 1.0, "medium": 1.1, "high": 1.2}


def effective_effort(model: str, effort: Optional[str]) -> Optional[str]:
    """The effort a request runs at: the one sent, else the API default for 5.x."""
    if not model.endswith(("-5-5", "-5-2")):
        return None
    if effort is None:
        return pricing.DEFAULT_EFFORT.get(model)
    if effort not in EFFORT_THINKING_FACTOR:
        raise ValueError(f"effort {effort!r} is not priced; use one of {sorted(EFFORT_THINKING_FACTOR)}")
    return effort


def effort_factor(model: str, thinking: str, effort: Optional[str]) -> float:
    """Output multiplier for one model, thinking mode and effort (ESTIMATE, see above)."""
    eff = effective_effort(model, effort)
    if eff is None:
        return 1.0
    table = EFFORT_THINKING_FACTOR if thinking == "adaptive" else EFFORT_TEXT_FACTOR
    return table[eff]

ESTIMATE = "ESTIMATE"
MEASURED = "MEASURED"


def read_worker_constants(path: str) -> dict:
    """Module-level literals of worker_ai_detect.py, read with ast. Never imports it."""
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            try:
                out[node.targets[0].id] = ast.literal_eval(node.value)
            except Exception:
                pass
    return out


def default_cap_calls(n_windows: int = SAMPLE_N, static: int = SAMPLE_S, cap: int = 250) -> int:
    """PR #317 R2-3: cap = min(cap, ceil(cap * after_skip / N)) when over the cap and something skipped."""
    after = n_windows - static
    if n_windows <= cap or static <= 0:
        return min(cap, after)
    return min(cap, math.ceil(cap * after / n_windows))


# ── Geometry (analysis_cogs.frame_geometry, generalized by model and prefit) ─
def frame_images(width: int, *, scoreboard: bool, upscale_crops: bool = False) -> list[tuple[int, int]]:
    """Image sizes sent per sampled 16:9 frame: the full frame plus two score strips."""
    height = int(round(width * 9 / 16))
    imgs = [(width, height)]
    if scoreboard:
        scale = 2 if upscale_crops else 1
        lower_h = height - int(height * 0.74)
        upper_h = int(height * 0.16)
        imgs.append((width * scale, max(1, lower_h) * scale))
        imgs.append((width * scale, max(1, upper_h) * scale))
    return imgs


def crop_images(width: int, *, upscale_crops: bool = False) -> list[tuple[int, int]]:
    return frame_images(width, scoreboard=True, upscale_crops=upscale_crops)[1:]


def jersey_tile(width: int = 2400) -> tuple[int, int]:
    height = int(round(width * 9 / 16))
    band_h = int(height * 0.90) - int(height * 0.12)
    return (int(width * 0.60), band_h)


# ── Stage model ──────────────────────────────────────────────────────────────
@dataclass
class Stage:
    name: str
    model: str
    calls: int
    images_per_call: list = field(default_factory=list)   # [(w, h), ...] as extracted
    prefit: Optional[str] = "standard"                    # tier the pipeline resizes to, or None
    prompt_tokens: int = 0              # cached system prompt, legacy-tokenizer count
    extra_text_tokens: int = 0          # uncached text per call, legacy-tokenizer count
    output_tokens: float = 0            # visible output per call, legacy-tokenizer count
    cached: bool = True
    cache_hit_rate: float = 1.0         # share of calls after the first that read the cache
    cache_ttl: str = "5m"
    batch: bool = False
    effort: Optional[str] = None        # low | medium | high, priced through effort_factor (D3)
    thinking: str = "adaptive"          # adaptive | between_tools | disabled | none
    tokenizer_factor: Optional[float] = None
    thinking_factor: Optional[float] = None
    measured: Optional[dict] = None     # {"input_tokens","output_tokens","cache_write_tokens","cache_read_tokens"} totals

    def factors(self) -> tuple[float, float]:
        tf = pricing.tokenizer_factor(self.model, self.tokenizer_factor)
        p = pricing.get_price(self.model)
        if self.thinking_factor is not None:
            th = float(self.thinking_factor)
        elif p.tokenizer == pricing.NEW_TOKENIZER:
            th = effort_factor(self.model, self.thinking, self.effort)
        else:
            th = 1.0
        return tf, th


def stage_cost(stage: Stage) -> dict:
    """Price one stage. Returns tokens, dollars and the factors used."""
    if stage.measured is not None:
        m = stage.measured
        usd = pricing.bulk_cost(
            stage.model,
            input_tokens=m.get("input_tokens", 0), output_tokens=m.get("output_tokens", 0),
            cache_write_tokens=m.get("cache_write_tokens", 0), cache_read_tokens=m.get("cache_read_tokens", 0),
            cache_ttl=stage.cache_ttl, batch=stage.batch,
        )
        return {"stage": stage.name, "model": stage.model, "calls": stage.calls, "batch": stage.batch,
                "usd": round(usd, 2), "usd_exact": usd, "label": MEASURED, **m}

    tf, th = stage.factors()
    calls = max(0, int(stage.calls))
    per_call_image = sum(billed_tokens(w, h, stage.model, stage.prefit) for (w, h) in stage.images_per_call)
    image = calls * per_call_image
    extra = calls * stage.extra_text_tokens * tf
    out = calls * stage.output_tokens * tf * th
    prompt = stage.prompt_tokens * tf
    if stage.cached and calls > 0 and prompt > 0:
        later = calls - 1
        hits = later * stage.cache_hit_rate
        misses = later - hits
        cache_w = prompt * (1 + misses)
        cache_r = prompt * hits
    else:
        cache_w = 0.0
        cache_r = 0.0
        extra += calls * prompt
    per_request_prompt = int(per_call_image + stage.extra_text_tokens * tf + prompt)
    usd = pricing.bulk_cost(
        stage.model,
        input_tokens=image + extra, output_tokens=out,
        cache_write_tokens=cache_w, cache_read_tokens=cache_r,
        cache_ttl=stage.cache_ttl, batch=stage.batch,
        prompt_tokens_per_request=per_request_prompt,
    )
    return {
        "stage": stage.name, "model": stage.model, "calls": calls, "batch": stage.batch,
        "effort": stage.effort, "thinking": stage.thinking, "prefit": stage.prefit,
        "image_tokens_per_call": per_call_image,
        "input_tokens": round(image + extra), "output_tokens": round(out),
        "cache_write_tokens": round(cache_w), "cache_read_tokens": round(cache_r),
        "tokenizer_factor": tf, "thinking_factor": th,
        "usd": round(usd, 2), "usd_exact": usd, "label": ESTIMATE,
    }


def detect_output_tokens() -> int:
    """Output tokens per detection call implied by the Oct 4 $12.68 run (analysis_cogs method)."""
    model = WORKER_CONSTANTS["DETECT_MODEL"]
    p = pricing.get_price(model).rates
    calls = MEASURED_BB_CALLS
    per_image = sum(billed_tokens(w, h, model, "standard") for w, h in frame_images(1600, scoreboard=False))
    image = calls * WORKER_CONSTANTS["FRAMES_PER_BATCH"] * per_image
    prompt = PROMPT_TOKENS_EST["DETECTION_PROMPT_BASKETBALL"]
    cache_usd = (prompt * p.cache_write_5m + prompt * (calls - 1) * p.cache_read) / 1_000_000
    residual = MEASURED_BB_USD - image * p.input / 1_000_000 - cache_usd
    return max(0, int(round(residual * 1_000_000 / (calls * p.output))))


# ── Stage builders ───────────────────────────────────────────────────────────
@dataclass
class Arm:
    """One model choice for one stage."""
    model: str
    effort: Optional[str] = None
    thinking: str = "adaptive"
    prefit: Optional[str] = "standard"
    tokenizer_factor: Optional[float] = None
    thinking_factor: Optional[float] = None
    crop_source_width: Optional[int] = None   # scoreboard: crop the extracted frame at this width, no prefit
    tile_prefit: Optional[str] = "standard"   # jersey tiles


def detect_stage(sport: str, calls: int, scoreboard: bool, arm: Arm, *, batch: bool = False,
                 cache_hit_rate: float = 1.0, frame_width: int = 1568, out_tokens: Optional[float] = None) -> Stage:
    bb = sport == "basketball"
    imgs = frame_images(frame_width, scoreboard=scoreboard) * WORKER_CONSTANTS["FRAMES_PER_BATCH"]
    return Stage(
        name="detect", model=arm.model, calls=calls, images_per_call=imgs, prefit=arm.prefit,
        prompt_tokens=PROMPT_TOKENS_EST["DETECTION_PROMPT_BASKETBALL" if bb else "DETECTION_PROMPT"],
        output_tokens=detect_output_tokens() if out_tokens is None else out_tokens,
        batch=batch, cache_hit_rate=cache_hit_rate, effort=arm.effort, thinking=arm.thinking,
        tokenizer_factor=arm.tokenizer_factor, thinking_factor=arm.thinking_factor,
    )


def timeline_stage(arm: Arm, *, batch: bool = False, calls: int = TIMELINE_CALLS,
                   cache_hit_rate: float = 1.0) -> Stage:
    if arm.crop_source_width:
        imgs = crop_images(arm.crop_source_width) * TIMELINE_FRAMES
        prefit = None
    else:
        # analysis_cogs: crops of a 1600px frame, upscaled 2x on the old path; both bill the fitted size.
        imgs = crop_images(1600, upscale_crops=True) * TIMELINE_FRAMES
        prefit = "standard"
    return Stage(
        name="timeline", model=arm.model, calls=calls, images_per_call=imgs, prefit=prefit,
        prompt_tokens=PROMPT_TOKENS_EST["SCORE_TIMELINE_PROMPT_BB"],
        output_tokens=TIMELINE_OUTPUT_TOKENS, batch=batch, cache_hit_rate=cache_hit_rate,
        effort=arm.effort, thinking=arm.thinking,
        tokenizer_factor=arm.tokenizer_factor, thinking_factor=arm.thinking_factor,
    )


def jersey_stage(arm: Arm, *, plays: int = None) -> Stage:
    plays = WORKER_CONSTANTS["MAX_JERSEY_PLAYS"] if plays is None else plays
    tile = jersey_tile(WORKER_CONSTANTS["JERSEY_HIRES_WIDTH"])
    imgs = [tile] * (WORKER_CONSTANTS["JERSEY_FRAMES_PER_PLAY"] * 2)
    return Stage(
        name="jersey", model=arm.model, calls=plays, images_per_call=imgs, prefit=arm.tile_prefit,
        prompt_tokens=0, output_tokens=JERSEY_OUTPUT_TOKENS, cached=False, batch=False,
        effort=arm.effort, thinking=arm.thinking,
        tokenizer_factor=arm.tokenizer_factor, thinking_factor=arm.thinking_factor,
    )


# Deep-mode verify. Inputs and output below are ESTIMATES (no measured verify call
# in the source pack): 5 pre-fit frames, ~300 tokens of candidate read, ~400 out.
VERIFY_EXTRA_TEXT_EST = 300
VERIFY_OUTPUT_EST = 400


def verify_stage(arm: Arm, calls: int, *, sport: str = "basketball") -> Stage:
    imgs = frame_images(1568, scoreboard=False) * WORKER_CONSTANTS["FRAMES_PER_BATCH"]
    return Stage(
        name="verify", model=arm.model, calls=calls, images_per_call=imgs, prefit=arm.prefit,
        prompt_tokens=PROMPT_TOKENS_EST["VERIFY_PROMPT_BB" if sport == "basketball" else "VERIFY_PROMPT"],
        extra_text_tokens=VERIFY_EXTRA_TEXT_EST, output_tokens=VERIFY_OUTPUT_EST,
        effort=arm.effort, thinking=arm.thinking,
        tokenizer_factor=arm.tokenizer_factor, thinking_factor=arm.thinking_factor,
    )


# Report writer, MEASURED on Sonnet 5.5 (thinking between_tools) and Haiku 5.5 (effort low)
# in the Dec 3 wave 2 eval (source pack 05, cost-per-game.md): average tokens per report,
# batch, cache off. These are new-tokenizer counts.
REPORT_MEASURED_DEC3 = {
    "claude-sonnet-5-5": {"halftime": (15675, 3104), "full": (20639, 6534)},
    "claude-haiku-5-5": {"halftime": (15676, 8296), "full": (20640, 14564)},
}


def report_stage(arm: Arm, *, batch: bool = False) -> Stage:
    """Halftime plus full-game report (2 calls). Tokens from the Dec 3 measurement.

    Sonnet 5.5 and Haiku 5.5 use their own measured averages (factors 1.0).
    Any other model starts from the Sonnet 5.5 measurement: legacy models
    divide text by the tokenizer factor, and always-thinking models multiply
    output by the thinking factor (both ESTIMATE).
    """
    base = REPORT_MEASURED_DEC3.get(arm.model, REPORT_MEASURED_DEC3["claude-sonnet-5-5"])
    inp = (base["halftime"][0] + base["full"][0]) / 2
    out = (base["halftime"][1] + base["full"][1]) / 2
    p = pricing.get_price(arm.model)
    if arm.model in REPORT_MEASURED_DEC3:
        tf_override, th = 1.0, 1.0
        legacy_in, legacy_out = inp, out
    else:
        tf_new = arm.tokenizer_factor or pricing.DEFAULT_NEW_TOKENIZER_FACTOR
        legacy_in, legacy_out = inp / tf_new, out / tf_new
        tf_override = arm.tokenizer_factor
        th = arm.thinking_factor if arm.thinking_factor is not None else (
            effort_factor(arm.model, arm.thinking, arm.effort) if p.tokenizer == pricing.NEW_TOKENIZER else 1.0)
    return Stage(
        name="report", model=arm.model, calls=2, images_per_call=[], prefit=None,
        prompt_tokens=0, extra_text_tokens=legacy_in, output_tokens=legacy_out, cached=False,
        batch=batch, effort=arm.effort, thinking=arm.thinking,
        tokenizer_factor=tf_override, thinking_factor=th,
    )


# ── Whole game ───────────────────────────────────────────────────────────────
@dataclass
class GameConfig:
    sport: str = "basketball"           # basketball | football | flag_football
    scoreboard: bool = False
    detect_calls: Optional[int] = None  # None: 175 default-cap sample for basketball, 150 otherwise
    detect: Arm = field(default_factory=lambda: Arm("claude-sonnet-4-6"))
    timeline: Optional[Arm] = None      # None: same model as detect today (Sonnet 4.6)
    jersey: Optional[Arm] = None        # football and flag only
    verify: Optional[Arm] = None
    verify_calls: int = 0
    report: Optional[Arm] = None        # None: report stage not included
    batch: bool = False
    cache_hit_rate: float = 1.0
    label: str = ""


def game_cost(cfg: GameConfig) -> dict:
    bb = cfg.sport == "basketball"
    calls = cfg.detect_calls if cfg.detect_calls is not None else (default_cap_calls() if bb else 150)
    stages = [detect_stage(cfg.sport, calls, cfg.scoreboard, cfg.detect, batch=cfg.batch,
                           cache_hit_rate=cfg.cache_hit_rate)]
    if cfg.scoreboard:
        stages.append(timeline_stage(cfg.timeline or Arm("claude-sonnet-4-6"), batch=cfg.batch,
                                     cache_hit_rate=cfg.cache_hit_rate))
    if not bb:
        stages.append(jersey_stage(cfg.jersey or Arm(cfg.detect.model)))
    if cfg.verify and cfg.verify_calls:
        stages.append(verify_stage(cfg.verify, cfg.verify_calls, sport=cfg.sport))
    if cfg.report:
        stages.append(report_stage(cfg.report, batch=cfg.batch))
    priced = [stage_cost(s) for s in stages]
    total = round(sum(p["usd"] for p in priced), 2)
    label = MEASURED if priced and all(p["label"] == MEASURED for p in priced) else ESTIMATE
    return {"label": label, "config": cfg.label, "sport": cfg.sport, "scoreboard": cfg.scoreboard,
            "batch": cfg.batch, "detect_calls": calls, "stages": priced, "total_usd": total}


# ── PR #317 regression ───────────────────────────────────────────────────────
def pr317_table() -> dict:
    """Reproduce PR #317's table. Every value is today's pipeline on Sonnet 4.6 (Haiku 4.5 variants)."""
    s46, h45 = Arm("claude-sonnet-4-6", thinking="none"), Arm("claude-haiku-4-5", thinking="none")
    out = {}
    for calls in (default_cap_calls(), 250):
        for sb in (False, True):
            out[f"basketball_{calls}_{'sb' if sb else 'nosb'}"] = game_cost(GameConfig(
                "basketball", sb, calls, detect=s46, timeline=s46))["total_usd"]
        out[f"basketball_{calls}_sb_haiku_timeline"] = game_cost(GameConfig(
            "basketball", True, calls, detect=s46, timeline=h45))["total_usd"]
    for sb in (False, True):
        out[f"football_150_{'sb' if sb else 'nosb'}"] = game_cost(GameConfig(
            "football", sb, 150, detect=s46, timeline=s46, jersey=s46))["total_usd"]
    out["timeline_sonnet"] = stage_cost(timeline_stage(s46))["usd"]
    return out


PR317_EXPECTED = {
    "basketball_175_nosb": 8.85, "basketball_175_sb": 14.87,
    "basketball_250_nosb": 12.63, "basketball_250_sb": 19.60,
    "basketball_175_sb_haiku_timeline": 12.32, "basketball_250_sb_haiku_timeline": 17.05,
    "football_150_nosb": 12.13, "football_150_sb": 17.84,
    "timeline_sonnet": 3.82,
}


# ── Candidate configs from the Dec 4 picks table ─────────────────────────────
def candidate_configs() -> list[tuple[str, dict]]:
    """(label, GameConfig kwargs) for the report table. Every row is ESTIMATE."""
    S46 = Arm("claude-sonnet-4-6", thinking="none")
    O48 = Arm("claude-opus-4-8", thinking="none")
    return [
        ("today: Sonnet 4.6 all stages", dict(detect=S46, timeline=S46, jersey=S46, report=S46)),
        ("Sonnet 5.5 low, adaptive", dict(
            detect=Arm("claude-sonnet-5-5", effort="low"), timeline=Arm("claude-haiku-5-5", thinking="disabled"),
            jersey=Arm("claude-sonnet-5-5", effort="low"), report=Arm("claude-sonnet-5-5", thinking="between_tools"))),
        ("Sonnet 5.5 medium, adaptive", dict(
            detect=Arm("claude-sonnet-5-5", effort="medium"), timeline=Arm("claude-haiku-5-5", thinking="disabled"),
            jersey=Arm("claude-sonnet-5-5", effort="medium"), report=Arm("claude-sonnet-5-5", thinking="between_tools"))),
        ("Sonnet 5.5 low, between_tools (no up-front thinking)", dict(
            detect=Arm("claude-sonnet-5-5", effort="low", thinking="between_tools"),
            timeline=Arm("claude-haiku-5-5", thinking="disabled"),
            jersey=Arm("claude-sonnet-5-5", effort="low", thinking="between_tools"),
            report=Arm("claude-sonnet-5-5", thinking="between_tools"))),
        ("Opus 5.5 low (ceiling reference)", dict(
            detect=Arm("claude-opus-5-5", effort="low"), timeline=Arm("claude-haiku-5-5", thinking="disabled"),
            jersey=Arm("claude-opus-5-5", effort="low"), report=Arm("claude-opus-5-5"))),
    ]


def table_rows(sports=("basketball", "football"), batches=(False, True)) -> list[dict]:
    rows = []
    for label, kw in candidate_configs():
        for sport in sports:
            for sb in (False, True):
                for batch in batches:
                    r = game_cost(GameConfig(sport=sport, scoreboard=sb, batch=batch, label=label, **kw))
                    stage_usd = {s["stage"]: s["usd"] for s in r["stages"]}
                    rows.append({"config": label, "sport": sport, "scoreboard": sb,
                                 "mode": "batch" if batch else "live", **stage_usd,
                                 "total_usd": r["total_usd"], "label": r["label"]})
    return rows


def verify_comparison(calls: int = 100) -> list[dict]:
    rows = []
    for arm in (Arm("claude-opus-4-8", thinking="none"), Arm("claude-opus-4-8", thinking="none", thinking_factor=1.3),
                Arm("claude-opus-5-5", effort="medium"), Arm("claude-opus-5-5", effort="low")):
        c = stage_cost(verify_stage(arm, calls))
        rows.append({"model": arm.model, "effort": arm.effort, "thinking_factor": c["thinking_factor"],
                     "calls": calls, "usd": c["usd"], "label": c["label"]})
    return rows


def stage_candidate_rows() -> list[dict]:
    """Per-stage candidates from the Dec 4 picks table, priced alone (ESTIMATE).

    Effort is priced through effort_factor (ESTIMATE until measured):
    adaptive low 1.3, medium 1.6, high 2.0; no up-front thinking low 1.0,
    medium 1.1, high 1.2.
    """
    rows = []

    def add(stage_name, label, st, note=""):
        for batch in ((False, True) if stage_name != "jersey" else (False,)):
            c = stage_cost(replace(st, batch=batch))
            rows.append({"stage": stage_name, "candidate": label, "mode": "batch" if batch else "live",
                         "calls": c["calls"], "image_tokens_per_call": c["image_tokens_per_call"],
                         "tokenizer_factor": c["tokenizer_factor"], "thinking_factor": c["thinking_factor"],
                         "usd": c["usd"], "label": c["label"], "note": note})

    bb_calls = default_cap_calls()
    for sb in (False, True):
        tag = "basketball, scoreboard" if sb else "basketball, no scoreboard"
        for label, arm in (("Sonnet 4.6 (baseline)", Arm("claude-sonnet-4-6", thinking="none")),
                           ("Sonnet 5.5 low", Arm("claude-sonnet-5-5", effort="low")),
                           ("Sonnet 5.5 medium", Arm("claude-sonnet-5-5", effort="medium")),
                           ("Sonnet 5.5 low, between_tools", Arm("claude-sonnet-5-5", effort="low",
                                                                 thinking="between_tools")),
                           ("Sonnet 5.5 low, high-res frames (no prefit)", Arm("claude-sonnet-5-5", effort="low",
                                                                              prefit=None)),
                           ("Opus 5.5 low (ceiling)", Arm("claude-opus-5-5", effort="low"))):
            fw = 1920 if arm.prefit is None else 1568
            add(f"detect ({tag})", label, detect_stage("basketball", bb_calls, sb, arm, frame_width=fw),
                f"{bb_calls} calls" + ("; 1920x1080 frames sent unresized" if arm.prefit is None else ""))
    for label, arm in (("Sonnet 4.6 (baseline)", Arm("claude-sonnet-4-6", thinking="none")),
                       ("Haiku 4.5", Arm("claude-haiku-4-5", thinking="none")),
                       ("Haiku 5.5 standard crops", Arm("claude-haiku-5-5", effort="low", thinking="disabled"))):
        add("timeline", label, timeline_stage(arm))
    hr = timeline_stage(Arm("claude-haiku-5-5", effort="low", thinking="disabled"))
    hr = replace(hr, prefit=None)
    add("timeline", "Haiku 5.5 high-res crops", hr, "2x crops of a 1600 px frame, fitted to the high-res tier")
    for label, arm in (("Sonnet 4.6 (baseline)", Arm("claude-sonnet-4-6", thinking="none")),
                       ("Sonnet 5.5 standard tiles", Arm("claude-sonnet-5-5", effort="low")),
                       ("Sonnet 5.5 high-res tiles", Arm("claude-sonnet-5-5", effort="low", tile_prefit=None))):
        add("jersey", label, jersey_stage(arm), "live only today (not on the batch path)")
    for label, arm in (("Sonnet 4.6 (baseline)", Arm("claude-sonnet-4-6", thinking="none")),
                       ("Sonnet 5.5, between_tools", Arm("claude-sonnet-5-5", thinking="between_tools")),
                       ("Opus 5.5", Arm("claude-opus-5-5")),
                       ("Haiku 5.5 low (floor)", Arm("claude-haiku-5-5", effort="low"))):
        add("report (halftime + full)", label, report_stage(arm),
            "MEASURED tokens for Sonnet 5.5 and Haiku 5.5 (Dec 3), others derived")
    return rows


FIRST_BOX_CAP_USD = 30.0


def first_box_plan(detect_calls: Optional[int] = None, timeline_calls: int = TIMELINE_CALLS) -> dict:
    """Arms for the first live comparison on one basketball game with a score bug.

    Baseline first (review fix D2), so the pass bars have something to compare
    against even if the cap or the Saturday 5 AM CT stop ends the run early;
    the rest cheapest first, so a stop still leaves the most arms. Batch
    prices (the harness's --batch, the matrix default), ESTIMATE. Opus 5.5 is
    left out: it would take the total past the $30 cap (see ``left_out``).
    """
    calls = default_cap_calls() if detect_calls is None else detect_calls
    s46 = Arm("claude-sonnet-4-6", thinking="none")
    hk = Arm("claude-haiku-5-5", effort="low", thinking="disabled")
    arms = []

    def tl(name, arm, hires=False):
        st = timeline_stage(arm, batch=True, calls=timeline_calls)
        if hires:
            st = replace(st, prefit=None)
        arms.append((name, ["timeline"], [stage_cost(st)]))

    def det(name, arm):
        arms.append((name, ["detect"], [stage_cost(detect_stage("basketball", calls, True, arm, batch=True))]))

    tl("tl-haiku55-std", hk)
    tl("tl-haiku55-hires", hk, hires=True)
    tl("tl-haiku45", Arm("claude-haiku-4-5", thinking="none"))
    det("det-sonnet55-low-bt", Arm("claude-sonnet-5-5", effort="low", thinking="between_tools"))
    det("det-sonnet55-low", Arm("claude-sonnet-5-5", effort="low"))
    det("det-sonnet55-medium", Arm("claude-sonnet-5-5", effort="medium"))
    arms.append(("baseline-sonnet46", ["detect", "timeline"],
                 [stage_cost(detect_stage("basketball", calls, True, s46, batch=True)),
                  stage_cost(timeline_stage(s46, batch=True, calls=timeline_calls))]))
    rows = [{"arm": n, "stages": st, "usd": round(sum(c["usd_exact"] for c in cs), 2),
             "label": ESTIMATE} for n, st, cs in arms]
    rows.sort(key=lambda r: (not r["arm"].startswith("baseline"), r["usd"]))
    total = round(sum(r["usd"] for r in rows), 2)
    opus = stage_cost(detect_stage("basketball", calls, True, Arm("claude-opus-5-5", effort="low"), batch=True))
    return {"detect_calls": calls, "timeline_calls": timeline_calls, "mode": "batch", "arms": rows,
            "total_usd": total, "cap_usd": FIRST_BOX_CAP_USD, "under_cap": total < FIRST_BOX_CAP_USD,
            "left_out": {"det-opus55-low": opus["usd"]}, "label": ESTIMATE}


def malcolm_projection() -> dict:
    """Malcolm's cost_model_reprice.py projection, re-derived here as a cross-check.

    His factors: text x1.35 on prompt and output; detection output x1.3; Haiku 5.5
    timeline and Sonnet 5.5 jersey without a thinking factor.
    """
    det = Arm("claude-sonnet-5-5", thinking_factor=1.3)
    tl = Arm("claude-haiku-5-5", thinking_factor=1.0)
    js = Arm("claude-sonnet-5-5", thinking_factor=1.0)
    out = {}
    for name, sport, sb, calls in (("bb_nosb", "basketball", False, None), ("bb_sb", "basketball", True, None),
                                   ("bb_fill_sb", "basketball", True, 250),
                                   ("fb_nosb", "football", False, 150), ("fb_sb", "football", True, 150)):
        for batch in (False, True):
            r = game_cost(GameConfig(sport, sb, calls, detect=det, timeline=tl, jersey=js, batch=batch))
            out[f"{name}_{'batch' if batch else 'live'}"] = r["total_usd"]
    return out


def _fmt_table(rows: list[dict]) -> str:
    cols = ["config", "sport", "scoreboard", "mode", "detect", "timeline", "jersey", "report", "total_usd", "label"]
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for r in rows:
        lines.append("| " + " | ".join(str(r.get(c, "")) for c in cols) + " |")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m backend.evals.film_model_eval.cost_sim",
                                 description="Film pipeline cost per game (ESTIMATE). No network.")
    ap.add_argument("--json", action="store_true", help="print JSON instead of Markdown")
    ap.add_argument("--check-317", action="store_true", help="print the PR #317 reproduction and exit")
    args = ap.parse_args(argv)
    if args.check_317:
        got = pr317_table()
        print(json.dumps({"got": got, "expected": PR317_EXPECTED, "match": got == PR317_EXPECTED}, indent=1))
        return 0 if got == PR317_EXPECTED else 1
    data = {"detect_output_tokens_per_call": detect_output_tokens(), "pr317": pr317_table(),
            "candidates": table_rows(), "stage_candidates": stage_candidate_rows(),
            "first_box_plan": first_box_plan(),
            "verify_per_100_calls": verify_comparison(),
            "malcolm_projection_recheck": malcolm_projection(),
            "sources": {"pricing": pricing.DOCS_PRICING_URL, "vision": pricing.DOCS_VISION_URL,
                        "read": pricing.DOCS_READ_DATE}}
    if args.json:
        print(json.dumps(data, indent=1))
    else:
        print(f"Detection output tokens per call (Oct 4 residual): {data['detect_output_tokens_per_call']}\n")
        print(_fmt_table(data["candidates"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
