"""Synthetic football fixture: frames, jersey tiles, manifest, gold and a store.

No game film is used or needed. ``make_fixture(folder)`` draws a 120-second
football "film" as plain JPEG cards (a field color and a score bug drawn as
text), plus two player tiles per moment for each play's jersey pass (a
standard set and a high-res set), writes the manifest with a sha256 for every
image, a gold file with every football column (down and distance, formation,
personnel, play type, result yards, scoring, penalties, jersey), an example
run config, and a recorded-response JSONL store.

Arms (detect, timeline and jersey stages):

  * ``today-sonnet46``        baseline: detect, timeline and jersey on Sonnet 4.6,
                              jersey tiles at the standard tier
  * ``sonnet55-std``          detect, timeline and jersey on Sonnet 5.5, jersey
                              tiles fitted to the standard tier (today's pixels)
  * ``sonnet55-hires``        as sonnet55-std, but jersey tiles sent at the
                              high-res tier (JERSEY_TILE_HIRES)
  * ``haiku55-low``           a cheaper arm that should fail: it misses the
                              penalty, reads one down wrong, and accepts one
                              wrong jersey number at confidence 0.6

Every reply and usage number in the store is SYNTHETIC. A dry run proves the
plumbing and the scoring; it is not a forecast of any model's quality or cost.
With ``flag=True`` the fixture is flag football (sport "flag_football"): 7 on 7,
no special teams, a 70-yard field, and no tackles, as GOLD_FORMAT.md notes.

Pillow is imported inside the draw functions only.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from typing import Optional

from . import pricing
from .image_tier import billed_tokens

FPS_DT = 2.0
DURATION = 120.0
FRAME_W, FRAME_H = 1280, 720
TILE_W, TILE_H = 1440, 1248          # a 60% slice of a 2400-wide high-res frame band
TILE_HIRES_W, TILE_HIRES_H = 2400, 2080
DETECT_FRAMES = 5
TIMELINE_FRAMES = 6
JERSEY_MOMENTS = 5                   # worker_ai_detect.py JERSEY_FRAMES_PER_PLAY

# t, quarter, down, distance, field_position, formation, personnel, play_type,
# result, yards, scoring, penalty, jersey
GOLD_PLAYS = [
    (6.0, 1, 1, 10, "OWN 25", "Shotgun", "11", "Pass", "Gain", 8, None, None, "7"),
    (24.0, 1, 2, 2, "OWN 33", "Singleback", "12", "Run", "First Down", 4, None, None, "22"),
    (40.0, 1, 1, 10, "OWN 37", "Shotgun", "11", "Pass", "Incomplete", 0, None, None, "7"),
    (56.0, 1, 2, 10, "OWN 37", "Shotgun", "11", "Run", "Penalty", -10, None, "Holding, offense, 10", "22"),
    (72.0, 1, 2, 20, "OWN 27", "Shotgun", "10", "Pass", "Touchdown", 73, "TD", None, "11"),
    (90.0, 1, None, None, None, None, None, "PAT", "Made", None, "PAT", None, "3"),
]
FLAG_PLAYS = [
    # Flag: no special teams, no line, extra point by play from the 5 or 12.
    (6.0, 1, 1, 15, "OWN 5", "Spread", None, "Pass", "Gain", 9, None, None, "7"),
    (24.0, 1, 2, 6, "OWN 14", "Trips", None, "Run", "First Down", 7, None, None, "22"),
    (40.0, 1, 1, 15, "OWN 21", "Spread", None, "Pass", "Incomplete", 0, None, None, "7"),
    (56.0, 1, 2, 15, "OWN 21", "Spread", None, "Pass", "Penalty", 0, None, "Flag guarding, offense", "22"),
    (72.0, 1, 2, 15, "OWN 21", "Bunch", None, "Pass", "Touchdown", 49, "TD", None, "11"),
    (90.0, 1, None, None, None, "Spread", None, "Two-Point", "Gain", 5, "2PT", None, "3"),
]

ARMS = {
    "today-sonnet46": {"detect": {"model": "claude-sonnet-4-6", "thinking": "none"},
                       "timeline": {"model": "claude-sonnet-4-6", "thinking": "none"},
                       "jersey": {"model": "claude-sonnet-4-6", "thinking": "none", "tile_set": "tiles"}},
    "sonnet55-std": {"detect": {"model": "claude-sonnet-5-5", "effort": "low", "thinking": "between_tools"},
                     "timeline": {"model": "claude-sonnet-5-5", "effort": "low", "thinking": "between_tools"},
                     "jersey": {"model": "claude-sonnet-5-5", "effort": "low", "thinking": "between_tools",
                                "tile_set": "tiles", "prefit": "standard"}},
    "sonnet55-hires": {"detect": {"model": "claude-sonnet-5-5", "effort": "low", "thinking": "between_tools"},
                       "timeline": {"model": "claude-sonnet-5-5", "effort": "low", "thinking": "between_tools"},
                       "jersey": {"model": "claude-sonnet-5-5", "effort": "low", "thinking": "between_tools",
                                  "tile_set": "tiles_hires"}},
    "haiku55-low": {"detect": {"model": "claude-haiku-5-5", "effort": "low", "thinking": "disabled"},
                    "timeline": {"model": "claude-haiku-5-5", "effort": "low", "thinking": "disabled"},
                    "jersey": {"model": "claude-haiku-5-5", "effort": "low", "thinking": "disabled",
                               "tile_set": "tiles"}},
}


def plays_for(flag: bool) -> list[tuple]:
    return FLAG_PLAYS if flag else GOLD_PLAYS


def score_at(t: float, flag: bool = False) -> tuple[int, int]:
    pts = {"TD": 6, "PAT": 1, "2PT": 2 if not flag else 2, "FG": 3, "Safety": 2}
    h = 0
    for row in plays_for(flag):
        if row[0] <= t and row[10]:
            h += pts[row[10]]
    return h, 0


def clock_at(t: float) -> str:
    left = int(12 * 60 - t)
    return f"{left // 60}:{left % 60:02d}"


def _sha(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _draw(path: str, w: int, h: int, text: str, color=(40, 120, 50)) -> None:
    from PIL import Image, ImageDraw  # lazy

    img = Image.new("RGB", (w, h), color)
    d = ImageDraw.Draw(img)
    d.rectangle([0, h - 80, w, h], fill=(20, 20, 30))
    d.text((40, h - 60), text, fill=(255, 255, 255))
    img.save(path, "JPEG", quality=60)


def window_hash(shas: list[str]) -> str:
    return hashlib.sha256("|".join(shas).encode()).hexdigest()[:32]


def windows(frames: list[dict], size: int) -> list[list[dict]]:
    return [frames[i:i + size] for i in range(0, len(frames), size)]


def _frame_no(t: float, win: list[dict]) -> int:
    return min(range(len(win)), key=lambda k: abs(win[k]["t_sec"] - t)) + 1


def _detection(win: list[dict], arm: str, flag: bool) -> dict:
    t0, t1 = win[0]["t_sec"], win[-1]["t_sec"] + FPS_DT
    plays = []
    for (t, _q, down, dist, fp, form, pers, ptype, res, yds, _sc, _pen, jersey) in plays_for(flag):
        if not (t0 <= t < t1):
            continue
        if arm == "haiku55-low" and res == "Penalty":
            res, yds = "Gain", 3            # misses the flag
        if arm == "haiku55-low" and t == 40.0:
            down = 2                         # one down misread
        result = res
        if res == "Touchdown":
            result = "Touchdown"
        plays.append({"side": "offense", "frame": _frame_no(t, win), "confidence": 0.85,
                      "down": down, "distance": dist, "field_position": fp, "formation": form,
                      "personnel": pers, "play_type": ptype, "result": result, "yards_gained": yds,
                      "primary_player_jersey": None})   # the bulk read leaves jerseys to the jersey pass
    return {"plays": plays}


def _timeline(win: list[dict], flag: bool) -> dict:
    reads = []
    for k, f in enumerate(win, start=1):
        h, a = score_at(f["t_sec"], flag)
        reads.append({"frame": k, "home": h, "away": a, "clock": clock_at(f["t_sec"]),
                      "clock_running": True, "conf": 0.9})
    return {"reads": reads}


def _jersey(play: tuple, arm: str) -> dict:
    t, jersey = play[0], play[12]
    if arm == "haiku55-low" and t == 24.0:
        return {"primary_jersey": "23", "primary_confidence": 0.6,
                "players": [{"jersey": "23", "team": "offense", "role": "ball_carrier", "confidence": 0.6}]}
    if arm == "today-sonnet46" and t == 90.0:
        return {"primary_jersey": None, "primary_confidence": 0, "players": []}   # holder blocks the kicker
    return {"primary_jersey": jersey, "primary_confidence": 0.8,
            "players": [{"jersey": jersey, "team": "offense", "role": "ball_carrier", "confidence": 0.8}]}


def _usage(model: str, text: str, images: list[tuple[int, int]], prompt_tokens: int,
           first: bool, tier: Optional[str] = "standard") -> dict:
    tf = pricing.tokenizer_factor(model)
    img = sum(billed_tokens(w, h, model, tier) for w, h in images)
    pt = int(prompt_tokens * tf)
    return {"input_tokens": img + 20 * len(images),
            "cache_creation_input_tokens": pt if first else 0,
            "cache_read_input_tokens": 0 if first else pt,
            "output_tokens": math.ceil(len(text) / 4 * tf)}


def variant_of(stage_cfg: dict) -> str:
    return f"{stage_cfg.get('effort') or '-'}/{stage_cfg.get('thinking') or 'none'}"


def make_fixture(folder: str, *, flag: bool = False) -> dict:
    """Write frames, tiles, manifest, gold, config and store under ``folder``."""
    sport = "flag_football" if flag else "football"
    film_id = "synth-flag-001" if flag else "synth-fb-001"
    frames_dir = os.path.join(folder, "frames")
    os.makedirs(frames_dir, exist_ok=True)
    frames = []
    for i in range(int(DURATION / FPS_DT)):
        t = i * FPS_DT
        name = f"f{i + 1:04d}.jpg"
        p = os.path.join(frames_dir, name)
        h, a = score_at(t, flag)
        _draw(p, FRAME_W, FRAME_H, f"HOME {h}  AWAY {a}  Q1 {clock_at(t)}  SYNTHETIC {sport} t={t:.0f}s")
        frames.append({"path": name, "t_sec": t, "sha256": _sha(p), "width": FRAME_W, "height": FRAME_H})

    jersey_plays = []
    for k, play in enumerate(plays_for(flag)):
        entry = {"t_sec": play[0], "tiles": [], "tiles_hires": []}
        for m in range(1, JERSEY_MOMENTS + 1):
            for side in ("left", "right"):
                for key, (w, h_) in (("tiles", (TILE_W, TILE_H)), ("tiles_hires", (TILE_HIRES_W, TILE_HIRES_H))):
                    name = f"j{k + 1:02d}_m{m}_{side}_{key}.jpg"
                    p = os.path.join(frames_dir, name)
                    _draw(p, w, h_, f"SYNTHETIC player tile play {k + 1} moment {m} {side}",
                          color=(60, 60, 140))
                    entry[key].append({"path": name, "sha256": _sha(p), "width": w, "height": h_,
                                       "moment": m, "tile": side})
        jersey_plays.append(entry)

    manifest = {"film_id": film_id, "sport": sport, "duration_sec": DURATION,
                "frames_dir_env": "CL_EVAL_FRAMES_DIR", "synthetic": True, "frames": frames,
                "jersey_plays": jersey_plays}
    mpath = os.path.join(folder, "manifest.json")
    with open(mpath, "w") as fh:
        json.dump(manifest, fh, indent=1)

    h, a = score_at(DURATION, flag)
    gold = {"format": "coachlenz-film-gold/1", "sport": sport, "film_id": film_id,
            "duration_sec": DURATION, "has_scoreboard": True,
            "final_score": {"home": h, "away": a},
            "period_scores": [{"period": 1, "home": h, "away": a}],
            "plays": [{"t_sec": t, "quarter": q, "clock": clock_at(t), "offense_team": "home",
                       "down": down, "distance": dist, "field_position": fp, "formation": form,
                       "personnel": pers, "play_type": ptype, "result": res, "yards_gained": yds,
                       "scoring": sc, "penalty": pen, "primary_jersey": j, "note": None}
                      for (t, q, down, dist, fp, form, pers, ptype, res, yds, sc, pen, j) in plays_for(flag)],
            "scoreboard": [{"t_sec": f["t_sec"], "period": 1, "home": score_at(f["t_sec"], flag)[0],
                            "away": 0, "clock": clock_at(f["t_sec"]), "clock_running": True}
                           for f in frames]}
    gpath = os.path.join(folder, "gold.json")
    with open(gpath, "w") as fh:
        json.dump(gold, fh, indent=1)

    spath = os.path.join(folder, "recorded.jsonl")
    with open(spath, "w") as fh:
        def put(stage, cfg, shas, body, images, prompt_tok, first, tier="standard", ms=4000):
            text = json.dumps(body)
            rec = {"stage": stage, "model": cfg["model"], "variant": variant_of(cfg),
                   "window_hash": window_hash(shas), "latency_ms": ms,
                   "response": {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
                                "usage": _usage(cfg["model"], text, images, prompt_tok, first, tier)},
                   "synthetic": True}
            fh.write(json.dumps(rec) + "\n")

        for arm, stages in ARMS.items():
            for w_i, win in enumerate(windows(frames, DETECT_FRAMES)):
                put("detect", stages["detect"], [f["sha256"] for f in win], _detection(win, arm, flag),
                    [(FRAME_W, FRAME_H)] * len(win), 3082, w_i == 0, ms=6500)
            for w_i, win in enumerate(windows(frames, TIMELINE_FRAMES)):
                put("timeline", stages["timeline"], [f["sha256"] for f in win], _timeline(win, flag),
                    [(FRAME_W, FRAME_H)] * len(win), 304, w_i == 0)
            jcfg = stages["jersey"]
            key = jcfg.get("tile_set") or "tiles"
            tier = None if key == "tiles_hires" else "standard"     # None: the model's own tier
            for k, (play, jp) in enumerate(zip(plays_for(flag), jersey_plays)):
                tiles = jp[key]
                put("jersey", jcfg, [x["sha256"] for x in tiles], _jersey(play, arm),
                    [(x["width"], x["height"]) for x in tiles], 375, k == 0, tier=tier, ms=5000)

    cpath = os.path.join(folder, "run_config.json")
    with open(cpath, "w") as fh:
        json.dump(example_config(sport=sport), fh, indent=1)
    return {"folder": folder, "frames_dir": frames_dir, "manifest": mpath, "gold": gpath,
            "store": spath, "config": cpath}


def example_config(arms: Optional[list[str]] = None, sport: str = "football") -> dict:
    arms = arms or list(ARMS)
    out = {"run_name": f"synthetic-{sport}-dry-run", "sport": sport, "tolerance_sec": 2.0, "arms": []}
    for name in arms:
        st = ARMS[name]
        jersey = {k: v for k, v in st["jersey"].items()}
        out["arms"].append({
            "name": name, "baseline": name == "today-sonnet46",
            "stages": {
                "detect": {**st["detect"], "max_tokens": 8192, "frames_per_call": DETECT_FRAMES,
                           "cache_ttl": "5m", "prompt": "DETECTION_PROMPT"},
                "timeline": {**st["timeline"], "max_tokens": 600, "frames_per_call": TIMELINE_FRAMES,
                             "cache_ttl": "5m", "prompt": "SCORE_TIMELINE_PROMPT_FB", "images": "frame"},
                "jersey": {**jersey, "max_tokens": 1024, "cache_ttl": "5m", "prompt": "JERSEY_PROMPT"},
            }})
    return out
