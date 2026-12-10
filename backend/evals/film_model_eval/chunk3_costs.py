"""Chunk 3 cost math: compact JSON savings, batch cache TTL, jersey arms, full table.

Every number here is ESTIMATE unless cost_sim marks it MEASURED. It reuses
cost_sim's stage builders and prices; it never changes cost_sim.WORKER_CONSTANTS
(the drift test keeps those equal to the worker).

Two corrections from the chunk 3 cache audit are applied to BOTH the today and
the flags-on rows, because they are facts about today's pipeline that cost_sim
leaves out:

1. Timeline prompt (318 tokens, cost_sim.PROMPT_TOKENS_EST) is under the
   minimum cacheable length (1,024 tokens on Sonnet 4.6, 512 on the 5.5
   models; platform.claude.com prompt caching docs, read 2026-12-04), so it is
   never cached. cost_sim prices it as cached.
2. Jersey prompt (375 tokens) is sent on every jersey call and is also under
   the minimum, so it is billed as plain input every call. cost_sim.jersey_stage
   leaves it out.

Pure stdlib plus cost_sim. No network.

    python -m backend.evals.film_model_eval.chunk3_costs          # all tables, markdown
    python -m backend.evals.film_model_eval.chunk3_costs --json
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import random
from typing import Optional

from backend.evals.film_model_eval import cost_sim, pricing
from backend.evals.film_model_eval.cost_sim import Arm
from backend.services import compact_detect as cd

VERBOSE_OUT_TOKENS = None          # filled lazily: cost_sim.detect_output_tokens() (about 1,707)
HIT_RATES = (0.30, 0.60, 0.98)     # Batch cache hits are best effort, 30% to 98% (batch docs, 2026-12-04)
TABLE_BATCH_HIT_RATE = 0.60        # ESTIMATE used in the full table for batch rows
MIN_CACHEABLE = {"claude-sonnet-4-6": 1024, "claude-sonnet-5-5": 512, "claude-haiku-5-5": 512,
                 "claude-opus-5-5": 512}

S46 = Arm("claude-sonnet-4-6", thinking="none")
# All flags on (chunks 1 to 3): detect_model_next and jersey on Sonnet 5.5 (low effort,
# between_tools), scoreboard_model_next timeline on Haiku 5.5, report_model_next Sonnet 5.5
# between_tools (the Dec 3 measured setting), compact JSON, 1h batch cache, computed stats.
FLAGS_ON = {
    "detect": Arm("claude-sonnet-5-5", effort="low", thinking="between_tools"),
    "timeline": Arm("claude-haiku-5-5", thinking="disabled"),
    "jersey": Arm("claude-sonnet-5-5", effort="low", thinking="between_tools"),
    "report": Arm("claude-sonnet-5-5", thinking="between_tools"),
}


def verbose_out_tokens() -> int:
    global VERBOSE_OUT_TOKENS
    if VERBOSE_OUT_TOKENS is None:
        VERBOSE_OUT_TOKENS = cost_sim.detect_output_tokens()
    return VERBOSE_OUT_TOKENS


# ── compact JSON ─────────────────────────────────────────────────────────────
_DESC = "Ball handler uses a high screen, drives left, and finishes at the rim over the help defender."


def _play(sport: str, fill: float, rng: random.Random) -> dict:
    """One verbose play as the prompt's template asks: every key written, nulls included."""
    template, short, enums = cd.tables(sport)
    p = {}
    for k, v in template.items():
        on = rng.random() < fill
        if k in ("side", "event_type", "frame", "confidence"):
            on = True                                 # always present in a real reply
        if k in enums:
            p[k] = rng.choice(enums[k]) if on else None
        elif isinstance(v, bool):
            p[k] = on and rng.random() < 0.5
        elif k == "players":
            p[k] = ([{"jersey": "24", "team": "offense", "role": "shooter", "confidence": 0.8}]
                    if on else [])
        elif k == "frame":
            p[k] = rng.randint(1, 5)
        elif k == "confidence":
            p[k] = round(0.5 + rng.random() / 2, 2)
        elif k.endswith("description"):
            p[k] = _DESC if on else None
        elif k in ("primary_player_jersey",):
            p[k] = "24" if on else None
        else:
            p[k] = rng.randint(1, 30) if on else None
    return p


def compact_ratio(sport: str = "basketball", fill: float = 0.6, *, plays: int = 6, seed: int = 7,
                  pretty_verbose: bool = False) -> dict:
    """ESTIMATE: compact / verbose output size on synthetic replies, chars / 4 for both.

    pretty_verbose=False compares against minified verbose JSON, the conservative
    bound (a model that pretty-prints saves more).
    """
    rng = random.Random(seed)
    verbose = {"plays": [_play(sport, fill, rng) for _ in range(plays)]}
    v_chars = len(json.dumps(verbose, indent=2 if pretty_verbose else None,
                             separators=None if pretty_verbose else (",", ":")))
    c_chars = len(json.dumps(cd.encode(verbose, sport), separators=(",", ":")))
    assert cd.decode(cd.encode(verbose, sport), sport)["plays"] == verbose["plays"]
    return {"sport": sport, "fill": fill, "verbose_tokens": v_chars // 4, "compact_tokens": c_chars // 4,
            "ratio": round(c_chars / v_chars, 3)}


def addendum_tokens(sport: str) -> int:
    """ESTIMATE: the compact addendum is cached with the prompt, chars / 4."""
    return len(cd.addendum(sport)) // 4


def compact_savings(sport: str = "basketball") -> dict:
    out_v = verbose_out_tokens()
    bounds = {name: compact_ratio(sport, fill) for name, fill in (("sparse", 0.3), ("typical", 0.6), ("dense", 1.0))}
    pretty = compact_ratio(sport, 0.6, pretty_verbose=True)
    rows = {}
    for name, b in bounds.items():
        rows[name] = {"fill": b["fill"], "ratio": b["ratio"],
                      "compact_out_tokens": round(out_v * b["ratio"]),
                      "saved_per_call": round(out_v * (1 - b["ratio"]))}
    return {"verbose_out_tokens_per_call": out_v, "bounds": rows,
            "typical_vs_pretty_printed_ratio": pretty["ratio"],
            "addendum_tokens": addendum_tokens(sport),
            "math": (f"saved per call = {out_v} x (1 - ratio); ratio = compact chars / verbose chars "
                     "on 6 synthetic plays, verbose minified (conservative)")}


def detect_with_compact(sport: str, calls: int, scoreboard: bool, arm: Arm, *, batch: bool,
                        cache_hit_rate: float, cache_ttl: str, ratio: Optional[float]) -> cost_sim.Stage:
    st = cost_sim.detect_stage(sport, calls, scoreboard, arm, batch=batch, cache_hit_rate=cache_hit_rate,
                               out_tokens=None if ratio is None else verbose_out_tokens() * ratio)
    extra = 0 if ratio is None else addendum_tokens(sport)
    return dataclasses.replace(st, prompt_tokens=st.prompt_tokens + extra, cache_ttl=cache_ttl)


def compact_usd_per_game(sport: str = "basketball", scoreboard: bool = False, *, arm: Arm = S46) -> list[dict]:
    calls = cost_sim.default_cap_calls() if sport == "basketball" else 150
    s = compact_savings(sport)
    rows = []
    for mode, batch, hit in (("live", False, 1.0), ("batch", True, TABLE_BATCH_HIT_RATE)):
        base = cost_sim.stage_cost(detect_with_compact(sport, calls, scoreboard, arm, batch=batch,
                                                       cache_hit_rate=hit, cache_ttl="5m", ratio=None))["usd_exact"]
        for name, b in s["bounds"].items():
            on = cost_sim.stage_cost(detect_with_compact(sport, calls, scoreboard, arm, batch=batch,
                                                         cache_hit_rate=hit, cache_ttl="5m",
                                                         ratio=b["ratio"]))["usd_exact"]
            rows.append({"sport": sport, "model": arm.model, "mode": mode, "bound": name,
                         "detect_usd_today": round(base, 2), "detect_usd_compact": round(on, 2),
                         "saved_usd": round(base - on, 2)})
    return rows


# ── batch cache TTL ──────────────────────────────────────────────────────────
COMPACT_BOX_CAP_USD = 20.0


def compact_box_plan() -> dict:
    """Arms in configs/compact_basketball.yaml, batch prices, ESTIMATE (chunk 4).

    Same pricing as cost_sim.first_box_plan (175 detect calls with the score
    bug crops, batch, cache hit rate 1.0 as detect_stage's default); the compact
    arms use compact_ratio() on the output and add the cached format note.
    """
    calls = cost_sim.default_cap_calls()
    ratio = compact_ratio()["ratio"]
    s55 = Arm("claude-sonnet-5-5", effort="low", thinking="between_tools")
    rows = []
    for name, arm, r in (("baseline-sonnet46", S46, None), ("det-sonnet46-compact", S46, ratio),
                         ("det-sonnet55-low-bt", s55, None), ("det-sonnet55-low-bt-compact", s55, ratio)):
        st = detect_with_compact("basketball", calls, True, arm, batch=True, cache_hit_rate=1.0,
                                 cache_ttl="5m", ratio=r)
        rows.append({"arm": name, "usd": round(cost_sim.stage_cost(st)["usd_exact"], 2), "label": cost_sim.ESTIMATE})
    total = round(sum(r["usd"] for r in rows), 2)
    return {"detect_calls": calls, "compact_ratio": ratio, "arms": rows, "total_usd": total,
            "cap_usd": COMPACT_BOX_CAP_USD, "under_cap": total < COMPACT_BOX_CAP_USD, "label": cost_sim.ESTIMATE}


def ttl_compare(sport: str = "basketball", arm: Arm = S46) -> dict:
    calls = cost_sim.default_cap_calls() if sport == "basketball" else 150
    rows = []
    for h in HIT_RATES:
        for ttl in ("5m", "1h"):
            st = detect_with_compact(sport, calls, False, arm, batch=True, cache_hit_rate=h,
                                     cache_ttl=ttl, ratio=None)
            c = cost_sim.stage_cost(st)
            rows.append({"hit_rate": h, "ttl": ttl, "detect_usd": round(c["usd_exact"], 3),
                         "cache_write_tokens": c["cache_write_tokens"], "cache_read_tokens": c["cache_read_tokens"]})
    p = pricing.get_price(arm.model).rates
    w5, w1, r = p.cache_write_5m / p.input, p.cache_write_1h / p.input, p.cache_read / p.input

    def breakeven(h5):
        # cost per later call ~ (1 - h) * write + h * read; solve for the 1h hit rate that matches 5m at h5
        return round((w1 - (1 - h5) * w5 - h5 * r) / (w1 - r), 3)
    return {"rows": rows, "write_multiplier_5m": round(w5, 2), "write_multiplier_1h": round(w1, 2),
            "read_multiplier": round(r, 2),
            "breakeven_1h_hit_rate": {str(h): breakeven(h) for h in HIT_RATES},
            "note": "1h costs more at the same hit rate. It pays off only when it lifts the hit rate above "
                    "the breakeven; the batch docs recommend it for that reason but give no number."}


# ── jersey arms ──────────────────────────────────────────────────────────────
JERSEY_ARMS = [
    ("Sonnet 4.6, standard tiles (today)", Arm("claude-sonnet-4-6", thinking="none")),
    ("Sonnet 5.5 standard, low adaptive", Arm("claude-sonnet-5-5", effort="low")),
    ("Sonnet 5.5 standard, low between_tools", Arm("claude-sonnet-5-5", effort="low", thinking="between_tools")),
    ("Sonnet 5.5 high-res, low adaptive", Arm("claude-sonnet-5-5", effort="low", tile_prefit=None)),
    ("Sonnet 5.5 high-res, low between_tools",
     Arm("claude-sonnet-5-5", effort="low", thinking="between_tools", tile_prefit=None)),
]


def jersey_stage_fixed(arm: Arm) -> cost_sim.Stage:
    """cost_sim.jersey_stage plus the 375-token jersey prompt, uncached, on every call."""
    st = cost_sim.jersey_stage(arm)
    return dataclasses.replace(st, extra_text_tokens=cost_sim.PROMPT_TOKENS_EST["JERSEY_PROMPT"])


def jersey_arm_rows() -> list[dict]:
    rows = []
    for label, arm in JERSEY_ARMS:
        a = cost_sim.stage_cost(cost_sim.jersey_stage(arm))
        b = cost_sim.stage_cost(jersey_stage_fixed(arm))
        rows.append({"arm": label, "model": arm.model, "image_tokens_per_call": a["image_tokens_per_call"],
                     "usd_cost_sim": round(a["usd_exact"], 2), "usd_with_prompt": round(b["usd_exact"], 2),
                     "label": cost_sim.ESTIMATE})
    return rows


# ── full table ───────────────────────────────────────────────────────────────
def _timeline(arm: Arm, batch: bool, hit: float, ttl: str) -> cost_sim.Stage:
    st = cost_sim.timeline_stage(arm, batch=batch, cache_hit_rate=hit)
    if st.prompt_tokens < MIN_CACHEABLE.get(arm.model, 1024):
        # never cached: the prompt is billed as plain input every call
        st = dataclasses.replace(st, cached=False)
    return dataclasses.replace(st, cache_ttl=ttl)


def game(sport: str, scoreboard: bool, batch: bool, *, flags_on: bool,
         ratio: Optional[float] = None) -> dict:
    bb = sport == "basketball"
    calls = cost_sim.default_cap_calls() if bb else 150
    hit = TABLE_BATCH_HIT_RATE if batch else 1.0
    ttl = "1h" if (flags_on and batch) else "5m"
    det = FLAGS_ON["detect"] if flags_on else S46
    stages = [detect_with_compact(sport, calls, scoreboard, det, batch=batch, cache_hit_rate=hit,
                                  cache_ttl=ttl, ratio=ratio if flags_on else None)]
    if scoreboard:
        stages.append(_timeline(FLAGS_ON["timeline"] if flags_on else S46, batch, hit, ttl))
    if not bb:
        stages.append(jersey_stage_fixed(FLAGS_ON["jersey"] if flags_on else S46))
    stages.append(cost_sim.report_stage(FLAGS_ON["report"] if flags_on else S46, batch=batch))
    priced = [cost_sim.stage_cost(s) for s in stages]
    out = {s["stage"]: round(s["usd_exact"], 2) for s in priced}
    out["total_usd"] = round(sum(s["usd_exact"] for s in priced), 2)
    return out


def full_table() -> list[dict]:
    rows = []
    for sport in ("basketball", "football"):
        typ = compact_savings(sport)["bounds"]["typical"]["ratio"]
        for sb in (False, True):
            for batch in (False, True):
                t = game(sport, sb, batch, flags_on=False)
                f = game(sport, sb, batch, flags_on=True, ratio=typ)
                rows.append({"sport": sport, "scoreboard": sb, "mode": "batch" if batch else "live",
                             "today_usd": t["total_usd"], "flags_on_usd": f["total_usd"],
                             "saved_usd": round(t["total_usd"] - f["total_usd"], 2),
                             "today_stages": t, "flags_on_stages": f, "label": cost_sim.ESTIMATE})
    return rows


def everything() -> dict:
    return {
        "compact_savings": {s: compact_savings(s) for s in ("basketball", "football")},
        "compact_usd": compact_usd_per_game("basketball") + compact_usd_per_game("football"),
        "ttl": ttl_compare(),
        "jersey_arms": jersey_arm_rows(),
        "full_table": full_table(),
        "table_batch_hit_rate": TABLE_BATCH_HIT_RATE,
    }


def _md(res: dict) -> str:
    L = ["All values ESTIMATE (cost_sim stage builders and prices).", ""]
    for sport, s in res["compact_savings"].items():
        L.append(f"Compact JSON, {sport}: verbose {s['verbose_out_tokens_per_call']} output tokens per call, "
                 f"addendum {s['addendum_tokens']} cached tokens")
        for name, b in s["bounds"].items():
            L.append(f"  {name}: ratio {b['ratio']}, {b['compact_out_tokens']} out, saves {b['saved_per_call']} per call")
    L += ["", "| sport | model | mode | bound | detect today | detect compact | saved |", "|---|---|---|---|---|---|---|"]
    for r in res["compact_usd"]:
        L.append(f"| {r['sport']} | {r['model']} | {r['mode']} | {r['bound']} | {r['detect_usd_today']:.2f} | "
                 f"{r['detect_usd_compact']:.2f} | {r['saved_usd']:.2f} |")
    L += ["", "Batch cache TTL (basketball detect, Sonnet 4.6):", "| hit rate | TTL | detect $ |", "|---|---|---|"]
    for r in res["ttl"]["rows"]:
        L.append(f"| {r['hit_rate']:.0%} | {r['ttl']} | {r['detect_usd']:.3f} |")
    L.append(f"breakeven 1h hit rate: {res['ttl']['breakeven_1h_hit_rate']}")
    L += ["", "| jersey arm | image tokens per call | $ cost_sim | $ with prompt |", "|---|---|---|---|"]
    for r in res["jersey_arms"]:
        L.append(f"| {r['arm']} | {r['image_tokens_per_call']} | {r['usd_cost_sim']:.2f} | {r['usd_with_prompt']:.2f} |")
    L += ["", f"Full table (batch rows at {res['table_batch_hit_rate']:.0%} cache hits):",
          "| sport | scoreboard | mode | today $ | all flags on $ | saved $ |", "|---|---|---|---|---|---|"]
    for r in res["full_table"]:
        L.append(f"| {r['sport']} | {'on' if r['scoreboard'] else 'off'} | {r['mode']} | {r['today_usd']:.2f} | "
                 f"{r['flags_on_usd']:.2f} | {r['saved_usd']:.2f} |")
    return "\n".join(L)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Chunk 3 cost tables (ESTIMATE, offline)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    res = everything()
    print(json.dumps(res, indent=1) if args.json else _md(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
