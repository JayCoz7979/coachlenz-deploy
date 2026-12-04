"""Per-stage model choice, request fields and meter rates for the film pipeline.

Pure: stdlib plus backend.evals.film_model_eval.pricing (itself stdlib only), so
config.py can validate model ids at startup and tests can run with no database,
no network and no SDK.

Three jobs:

1. Which model each stage uses for one run (``resolve_run_models``). Every flag
   off returns today's ids exactly (worker_ai_detect.py DETECT_MODEL,
   VERIFY_MODEL, GRADE_MODEL, HAIKU_SCOREBOARD_MODEL; config.ANTHROPIC_MODEL).
2. The extra request fields a model needs (``request_fields``). Models before
   the 5.x line get none, so a flags-off request has today's shape byte for
   byte. 5.x models get ``thinking`` and ``output_config.effort`` and more
   max_tokens headroom, since thinking tokens count toward max_tokens.
3. Meter rates (``meter_rates``): one table, pricing.py, for the worker's cost
   block and analysis_cogs.py. An unknown model logs an error and is priced at
   the most expensive allowlisted rate, never silently at Sonnet.

Sources, read 2026-12-04:
  thinking: https://platform.claude.com/docs/en/build-with-claude/thinking
  effort:   https://platform.claude.com/docs/en/build-with-claude/effort
  pricing:  https://platform.claude.com/docs/en/about-claude/pricing
"""
from __future__ import annotations

import logging
import math
from typing import Mapping, Optional

from backend.evals.film_model_eval import pricing

logger = logging.getLogger(__name__)

DOCS_THINKING_URL = pricing.DOCS_THINKING_URL
DOCS_EFFORT_URL = pricing.DOCS_EFFORT_URL
DOCS_READ_DATE = pricing.DOCS_READ_DATE

# Models production may call. Fable 5.2 is for offline gold labels only and is
# left out on purpose; an id not listed here fails at startup (config.py).
PRODUCTION_ALLOWLIST: tuple[str, ...] = (
    "claude-sonnet-4-6",
    "claude-opus-4-8",
    "claude-haiku-4-5",
    "claude-sonnet-5-5",
    "claude-opus-5-5",
    "claude-haiku-5-5",
)

# Today's ids, the settings defaults. Equal to the worker's module constants.
TODAY = {
    "detect": "claude-sonnet-4-6",
    "jersey": "claude-sonnet-4-6",
    "verify": "claude-opus-4-8",
    "grade": "claude-opus-4-8",
    "scoreboard_fast": "claude-haiku-4-5",
    "scoreboard_sonnet": "claude-sonnet-4-6",
}

# The four admin flags (feature_flags.py, category "Analysis cost").
FLAG_DETECT = "detect_model_next"
FLAG_SCOREBOARD = "scoreboard_model_next"
FLAG_VERIFY = "verify_model_next"
FLAG_REPORT = "report_model_next"
NEXT_FLAGS = (FLAG_SCOREBOARD, FLAG_DETECT, FLAG_VERIFY, FLAG_REPORT)   # turn-on order
# Each flag's env default (config.py), used when the admin table cannot be read.
FLAG_ENV = {FLAG_DETECT: "DETECT_MODEL_NEXT_ENABLED", FLAG_SCOREBOARD: "SCOREBOARD_MODEL_NEXT_ENABLED",
            FLAG_VERIFY: "VERIFY_MODEL_NEXT_ENABLED", FLAG_REPORT: "REPORT_MODEL_NEXT_ENABLED"}


def env_flags(settings) -> dict:
    return {k: bool(getattr(settings, FLAG_ENV[k], False)) for k in NEXT_FLAGS}

# Which settings group (effort, thinking) each stage reads.
STAGE_GROUP = {"detect": "DETECT", "jersey": "DETECT", "scoreboard": "SCOREBOARD",
               "verify": "VERIFY", "grade": "VERIFY", "report": "REPORT"}

EFFORTS = ("low", "medium", "high")          # the levels production may pick
THINKING_MODES = ("adaptive", "between_tools", "disabled")

# Thinking modes each 5.x model accepts, from the thinking page (read 2026-12-04).
# Every listed model rejects thinking.type enabled with budget_tokens (400).
#   Opus 5.5: adaptive only; disabled and between_tools return 400.
#   Sonnet 5.5: adaptive; between_tools at effort high or below; disabled 400.
#   Haiku 5.5: adaptive; disabled at effort high or below; between_tools 400.
THINKING_OK: dict[str, tuple[str, ...]] = {
    "claude-opus-5-5": ("adaptive",),
    "claude-sonnet-5-5": ("adaptive", "between_tools"),
    "claude-haiku-5-5": ("adaptive", "disabled"),
}

# max_tokens for a 5.x request. Thinking counts toward max_tokens and the new
# tokenizer makes the same text about 30% more tokens (pricing.tokenizer_factor,
# 1.35 used throughout chunk 1), so today's limit is scaled by that factor and,
# when the model may think before answering (adaptive), gets THINKING_HEADROOM
# more. Capped below 21,333, the point past which the SDK wants streaming.
THINKING_HEADROOM = 8192
MAX_TOKENS_CAP = 21000


class ModelConfigError(ValueError):
    """A model id or a thinking and effort setting production must not send."""


def is_next_gen(model: str) -> bool:
    """True for the 5.x line, the models that take thinking and effort fields here."""
    return model.endswith(("-5-5", "-5-2"))


def validate_model_id(model: str, *, setting: str = "model") -> str:
    m = (model or "").strip()
    if m not in PRODUCTION_ALLOWLIST:
        raise ModelConfigError(f"{setting}={model!r} is not an allowed production model; "
                               f"allowed: {', '.join(PRODUCTION_ALLOWLIST)}")
    return m


def validate_thinking(model: str, thinking: str, effort: str, *, setting: str = "") -> None:
    if not is_next_gen(model):
        return
    if effort not in EFFORTS:
        raise ModelConfigError(f"{setting}effort {effort!r}: use one of {', '.join(EFFORTS)}")
    ok = THINKING_OK.get(model, ())
    if thinking not in ok:
        raise ModelConfigError(f"{setting}thinking {thinking!r} is not accepted by {model} "
                               f"(accepted: {', '.join(ok)}; {DOCS_THINKING_URL})")


def _get(settings, name, default=None):
    v = getattr(settings, name, default)
    return default if v is None else v


def stage_settings(settings, stage: str) -> tuple[str, str]:
    """(effort, thinking) for a stage from settings, with the shipped defaults."""
    g = STAGE_GROUP[stage]
    return (str(_get(settings, f"{g}_EFFORT", DEFAULT_EFFORT[g])).strip().lower(),
            str(_get(settings, f"{g}_THINKING", DEFAULT_THINKING[g])).strip().lower())


# Defaults for the per-stage effort and thinking settings (config.py), chosen
# from the chunk 1 analysis; each is only sent when that stage's flag puts a
# 5.x model on it:
#   DETECT low + adaptive: chunk 1's lead detection arm (det-sonnet55-low);
#     the first live run also measures low + between_tools and medium.
#   SCOREBOARD low + disabled: Haiku 5.5 reads digits; no thinking needed
#     (tl-haiku55-std arm).
#   VERIFY medium + adaptive: Opus 5.5 is adaptive only; medium is its API
#     default and verify is the hardest read.
#   REPORT high + between_tools: the Dec 3 measured report config (Sonnet 5.5,
#     between_tools, no effort sent, so the API default high).
DEFAULT_EFFORT = {"DETECT": "low", "SCOREBOARD": "low", "VERIFY": "medium", "REPORT": "high"}
DEFAULT_THINKING = {"DETECT": "adaptive", "SCOREBOARD": "disabled", "VERIFY": "adaptive",
                    "REPORT": "between_tools"}


# Set by config.Settings at startup when validate_settings fails (addendum 6).
# A bad model setting used to stop every service from booting (API, auth,
# billing). Now it is logged, the services boot, and only the paths that send a
# model call refuse to run, through require_valid_settings and require_ready below.
STARTUP_PROBLEM: Optional[str] = None

# Settings that already existed at 5b14dc8: config.ANTHROPIC_MODEL (the report
# and chat model) and config.DETECT_SCOREBOARD_MODEL. Production may hold an id
# outside PRODUCTION_ALLOWLIST in either one (.planning/PROJECT.md line 56 names
# claude-sonnet-4-5), and 5b14dc8 sent that id as is. Checking them strictly
# would stop every report and film run with all flags off, so a value outside
# the allowlist is logged as a warning and never sets STARTUP_PROBLEM.
# Chunk 4 hostile review, finding H3.
LEGACY_SETTINGS = ("ANTHROPIC_MODEL", "DETECT_SCOREBOARD_MODEL")
LEGACY_WARNINGS: list = []


def legacy_warning(model: str, setting: str) -> Optional[str]:
    """A warning for a pre-existing setting outside the allowlist, else None. Never raises."""
    m = (model or "").strip()
    if m in PRODUCTION_ALLOWLIST:
        return None
    msg = (f"{setting}={model!r} is not on the production allowlist; it is a setting from "
           f"before the film eval, so it is still sent as is (warning only)")
    logger.warning("[model_tiering] %s", msg)
    return msg


def record_startup_problem(settings) -> Optional[str]:
    """Run validate_settings; on failure log it, keep it in STARTUP_PROBLEM, and return it."""
    global STARTUP_PROBLEM
    try:
        LEGACY_WARNINGS[:] = validate_settings(settings)
        STARTUP_PROBLEM = None
    except ModelConfigError as e:
        STARTUP_PROBLEM = str(e)
        logger.error(
            "[model_tiering] model settings invalid; services start, but film analysis, reports, "
            "report chat and the operator agent refuse to run until this is fixed: %s", e)
    return STARTUP_PROBLEM


def require_valid_settings(settings) -> None:
    """Called at the start of a detect run and a report: raise the same error startup used to."""
    validate_settings(settings)


def require_ready(caller: str) -> None:
    """Refuse a model call while startup recorded a bad model setting.

    For the callers that do not read the new model settings themselves: live game
    report, report chat, the operator agent loop, the structured account summary
    and suggest_tags. Settings fine (STARTUP_PROBLEM None): does nothing, so the
    request is exactly what it was. Chunk 4, focus item 4.
    """
    if STARTUP_PROBLEM:
        raise ModelConfigError(f"{caller} refused: model settings are invalid: {STARTUP_PROBLEM}")


def validate_settings(settings) -> list:
    """Fail loudly at startup on any new model id or 5.x setting production cannot send.

    Returns the warnings for pre-existing settings (LEGACY_SETTINGS) that are outside
    the allowlist; those never raise.
    """
    warnings = []
    ids = {
        "DETECT_MODEL_ID": _get(settings, "DETECT_MODEL_ID", TODAY["detect"]),
        "VERIFY_MODEL_ID": _get(settings, "VERIFY_MODEL_ID", TODAY["verify"]),
        "GRADE_MODEL_ID": _get(settings, "GRADE_MODEL_ID", TODAY["grade"]),
        "JERSEY_MODEL_ID": _get(settings, "JERSEY_MODEL_ID", TODAY["jersey"]),
        "SCOREBOARD_FAST_MODEL_ID": _get(settings, "SCOREBOARD_FAST_MODEL_ID", TODAY["scoreboard_fast"]),
        "DETECT_MODEL_NEXT_ID": _get(settings, "DETECT_MODEL_NEXT_ID", "claude-sonnet-5-5"),
        "SCOREBOARD_MODEL_NEXT_ID": _get(settings, "SCOREBOARD_MODEL_NEXT_ID", "claude-haiku-5-5"),
        "VERIFY_MODEL_NEXT_ID": _get(settings, "VERIFY_MODEL_NEXT_ID", "claude-opus-5-5"),
        "REPORT_MODEL_NEXT_ID": _get(settings, "REPORT_MODEL_NEXT_ID", "claude-sonnet-5-5"),
    }
    report_id = (_get(settings, "REPORT_MODEL_ID", "") or "").strip()
    report_names = ["REPORT_MODEL_NEXT_ID"]
    if report_id:
        ids["REPORT_MODEL_ID"] = report_id
        report_names.insert(0, "REPORT_MODEL_ID")
    else:
        # ANTHROPIC_MODEL is sent exactly as at 5b14dc8 (report_writer sends no extra
        # fields when the model is MODEL), so neither its id nor thinking is checked.
        w = legacy_warning(_get(settings, "ANTHROPIC_MODEL", "claude-sonnet-4-6"), "ANTHROPIC_MODEL")
        if w:
            warnings.append(w)
    sb = (_get(settings, "DETECT_SCOREBOARD_MODEL", "") or "").strip()
    if sb:
        w = legacy_warning(sb, "DETECT_SCOREBOARD_MODEL")
        if w:
            warnings.append(w)
    for name, model in ids.items():
        validate_model_id(model, setting=name)
    # Every model a stage could get must accept that stage's thinking and effort.
    for stage, names in (("detect", ("DETECT_MODEL_ID", "JERSEY_MODEL_ID", "DETECT_MODEL_NEXT_ID")),
                         ("scoreboard", ("SCOREBOARD_FAST_MODEL_ID", "SCOREBOARD_MODEL_NEXT_ID")),
                         ("verify", ("VERIFY_MODEL_ID", "GRADE_MODEL_ID", "VERIFY_MODEL_NEXT_ID")),
                         ("report", tuple(report_names))):
        effort, thinking = stage_settings(settings, stage)
        for n in names:
            validate_thinking(ids[n], thinking, effort, setting=f"{STAGE_GROUP[stage]}_ for {n}: ")
    return warnings


def resolve_run_models(settings, flags: Mapping[str, bool]) -> dict:
    """Model id per stage for one run. ``flags`` holds the four next flags, read once.

    Flags off: today's ids. scoreboard_model_next wins over scoreboard_haiku.
    The Sonnet scoreboard fallback (invalid JSON, failed reconciliation) is
    always today's Sonnet scoreboard model, whatever the detection flag says.
    """
    def f(k):
        return bool(flags.get(k))

    legacy = set()       # ids from LEGACY_SETTINGS: warned, never refused (finding H3)
    sonnet_sb = (_get(settings, "DETECT_SCOREBOARD_MODEL", "") or "").strip()
    if sonnet_sb:
        legacy.add("scoreboard_sonnet")
    else:
        sonnet_sb = _get(settings, "DETECT_MODEL_ID", TODAY["detect"])
    if not f(FLAG_REPORT) and not (_get(settings, "REPORT_MODEL_ID", "") or "").strip():
        legacy.add("report")
    out = {
        "detect": _get(settings, "DETECT_MODEL_ID", TODAY["detect"]),
        "jersey": _get(settings, "JERSEY_MODEL_ID", TODAY["jersey"]),
        "verify": _get(settings, "VERIFY_MODEL_ID", TODAY["verify"]),
        "grade": _get(settings, "GRADE_MODEL_ID", TODAY["grade"]),
        "scoreboard_fast": _get(settings, "SCOREBOARD_FAST_MODEL_ID", TODAY["scoreboard_fast"]),
        "scoreboard_sonnet": sonnet_sb,
        "scoreboard_next": None,
        "report": report_model(settings, report_next=f(FLAG_REPORT)),
    }
    if f(FLAG_DETECT):
        nxt = _get(settings, "DETECT_MODEL_NEXT_ID", "claude-sonnet-5-5")
        out["detect"] = out["jersey"] = nxt
    if f(FLAG_SCOREBOARD):
        out["scoreboard_next"] = _get(settings, "SCOREBOARD_MODEL_NEXT_ID", "claude-haiku-5-5")
    if f(FLAG_VERIFY):
        nxt = _get(settings, "VERIFY_MODEL_NEXT_ID", "claude-opus-5-5")
        out["verify"] = out["grade"] = nxt
    for k, v in out.items():
        if v is None:
            continue
        if k in legacy:
            legacy_warning(v, "ANTHROPIC_MODEL" if k == "report" else "DETECT_SCOREBOARD_MODEL")
        else:
            validate_model_id(v, setting=k)
    out["flags"] = {k: f(k) for k in NEXT_FLAGS}
    return out


def report_model(settings, *, report_next: bool) -> str:
    if report_next:
        return validate_model_id(_get(settings, "REPORT_MODEL_NEXT_ID", "claude-sonnet-5-5"),
                                 setting="REPORT_MODEL_NEXT_ID")
    return (_get(settings, "REPORT_MODEL_ID", "") or "").strip() or _get(settings, "ANTHROPIC_MODEL",
                                                                         "claude-sonnet-4-6")


def max_tokens_for(model: str, base: int, thinking: str) -> int:
    """Today's limit for 4.x; scaled for the new tokenizer and thinking on 5.x."""
    if not is_next_gen(model):
        return int(base)
    tf = pricing.tokenizer_factor(model)
    n = math.ceil(int(base) * tf) + (THINKING_HEADROOM if thinking == "adaptive" else 0)
    return min(MAX_TOKENS_CAP, n)


def request_fields(model: str, stage: Optional[str], settings, base_max_tokens: int) -> tuple[dict, int]:
    """(extra body fields, max_tokens) for one request.

    4.x and earlier: ({}, base_max_tokens), so the request is exactly today's.
    5.x: {"thinking": {"type": mode}, "output_config": {"effort": level}} and a
    larger max_tokens. No budget_tokens anywhere: 5.x rejects it.
    """
    if not is_next_gen(model):
        return {}, int(base_max_tokens)
    effort, thinking = stage_settings(settings, stage or "detect")
    validate_thinking(model, thinking, effort, setting=f"{stage}: ")
    fields = {"thinking": {"type": thinking}, "output_config": {"effort": effort}}
    return fields, max_tokens_for(model, base_max_tokens, thinking)


# ── meter ────────────────────────────────────────────────────────────────────
def _most_expensive() -> pricing.ModelPrice:
    return max((pricing.get_price(m) for m in PRODUCTION_ALLOWLIST),
               key=lambda p: (p.rates.output, p.rates.input))


def meter_rates(model: str, *, prompt_tokens: int = 0) -> dict:
    """Per-million rates for the worker meter, in its {"in","out","cache_w","cache_r"} shape.

    cache_w is the 5-minute write rate (the worker only writes ephemeral 5m
    cache). Haiku 5.5 over 100,000 prompt tokens uses its long-prompt rates.
    An unknown model is an error in the log and is priced at the most expensive
    allowlisted rate, so the meter can over-count but never under-count.
    """
    try:
        r = pricing.rates_for(model, prompt_tokens)
    except pricing.UnknownModelError:
        worst = _most_expensive()
        logger.error("[meter] unknown model %r; pricing it at %s rates", model, worst.model)
        r = worst.rates
    return {"in": r.input, "out": r.output, "cache_w": r.cache_write_5m, "cache_r": r.cache_read}


def has_long_prompt_tier(model: str) -> bool:
    try:
        return pricing.get_price(model).long_prompt is not None
    except pricing.UnknownModelError:
        return False


def long_prompt_threshold(model: str) -> Optional[int]:
    try:
        lp = pricing.get_price(model).long_prompt
    except pricing.UnknownModelError:
        return None
    return lp[0] if lp else None
