"""Synthetic fixtures: frames, manifest, gold and a recorded-response store.

No game film is used or needed. ``make_fixture(folder)`` draws a 60-second
basketball "film" as plain JPEG cards (a court color and a score bug drawn as
text), writes its manifest with a sha256 per frame, a gold file, an example
run config, and a recorded-response JSONL store with three arms:

  * ``today-sonnet46``   baseline, reads everything right
  * ``sonnet55-low-bt``  a cheaper arm that matches the baseline
  * ``haiku55-low``      a cheaper arm that should fail: one detection window
                         stops at max_tokens with no text (the Dec 3 Haiku 5.5
                         failure shape), it drops a missed free throw, gives no
                         make/miss call on one shot, and misreads one score digit

The store's usage numbers are synthetic, so dry-run dollars only prove the
plumbing; they are not a forecast.

Pillow is imported inside ``draw_frame`` only.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from typing import Optional

from . import pricing
from .image_tier import billed_tokens

FPS_DT = 2.0          # one frame every 2 s
DURATION = 60.0
FRAME_W, FRAME_H = 1280, 720
DETECT_FRAMES = 5     # FRAMES_PER_BATCH, worker_ai_detect.py
TIMELINE_FRAMES = 6

GOLD_EVENTS = [
    # t, type, team, value, jersey, zone
    (4.0, "made_fg", "home", 2, "12", "Restricted Area"),
    (12.0, "missed_fg", "away", 3, "5", "Left Wing 3"),
    (14.0, "def_rebound", "home", None, None, None),
    (20.0, "made_fg", "home", 3, "3", "Top of Key 3"),
    (26.0, "turnover", "away", None, None, None),
    (26.0, "steal", "home", None, None, None),
    (30.0, "foul", "away", None, None, None),
    (32.0, "made_ft", "home", 1, "12", "Free Throw Line"),
    (34.0, "missed_ft", "home", 1, "12", "Free Throw Line"),
    (36.0, "def_rebound", "away", None, None, None),
    (44.0, "made_fg", "away", 2, "5", "Left Elbow Mid"),
    (50.0, "missed_fg", "away", 2, "22", "Paint Non-RA"),
    (50.0, "block", "home", None, None, None),
    (56.0, "timeout", "away", None, None, None),
]

ARMS = {
    "today-sonnet46": {"detect": {"model": "claude-sonnet-4-6", "thinking": "none"},
                       "timeline": {"model": "claude-sonnet-4-6", "thinking": "none"}},
    "sonnet55-low-bt": {"detect": {"model": "claude-sonnet-5-5", "effort": "low", "thinking": "between_tools"},
                        "timeline": {"model": "claude-haiku-5-5", "effort": "medium", "thinking": "disabled"}},
    "haiku55-low": {"detect": {"model": "claude-haiku-5-5", "effort": "low", "thinking": "adaptive"},
                    "timeline": {"model": "claude-haiku-5-5", "effort": "low", "thinking": "disabled"}},
}


def score_at(t: float) -> tuple[int, int]:
    h = a = 0
    for (et, ev_type, team, val, _, _) in GOLD_EVENTS:
        if et <= t and ev_type in ("made_fg", "made_ft"):
            if team == "home":
                h += val
            else:
                a += val
    return h, a


def clock_at(t: float) -> str:
    left = int(8 * 60 - t)
    return f"{left // 60}:{left % 60:02d}"


def draw_frame(path: str, t: float) -> None:
    from PIL import Image, ImageDraw  # lazy

    img = Image.new("RGB", (FRAME_W, FRAME_H), (196, 150, 98))
    d = ImageDraw.Draw(img)
    d.rectangle([0, FRAME_H - 80, FRAME_W, FRAME_H], fill=(20, 20, 30))
    h, a = score_at(t)
    d.text((40, FRAME_H - 60), f"HOME {h}   AWAY {a}   Q1 {clock_at(t)}   SYNTHETIC t={t:.0f}s",
           fill=(255, 255, 255))
    img.save(path, "JPEG", quality=60)


def _sha(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def window_hash(shas: list[str]) -> str:
    return hashlib.sha256("|".join(shas).encode()).hexdigest()[:32]


def windows(frames: list[dict], size: int) -> list[list[dict]]:
    return [frames[i:i + size] for i in range(0, len(frames), size)]


def _frame_no(t: float, win: list[dict]) -> int:
    return min(range(len(win)), key=lambda k: abs(win[k]["t_sec"] - t)) + 1


def _bb_detection(win: list[dict], arm: str) -> dict:
    t0, t1 = win[0]["t_sec"], win[-1]["t_sec"] + FPS_DT
    plays = []
    for (t, et, team, val, jersey, zone) in GOLD_EVENTS:
        if not (t0 <= t < t1):
            continue
        if arm == "haiku55-low" and et == "missed_ft":
            continue
        base = {"side": "offense", "frame": _frame_no(t, win), "confidence": 0.85,
                "primary_player_jersey": jersey, "shot_zone": zone, "shot_type": None}
        if et.endswith(("_fg", "_ft")):
            res = "Made" if et.startswith("made") else "Missed"
            if arm == "haiku55-low" and t == 44.0:
                res = None
            st = "Free Throw" if et.endswith("_ft") else ("3-Pointer" if val == 3 else "Layup")
            plays.append({**base, "event_type": "shot", "result": res, "shot_type": st})
        elif et in ("def_rebound", "off_rebound"):
            plays.append({**base, "event_type": "rebound",
                          "side": "offense" if et == "off_rebound" else "defense"})
        else:
            plays.append({**base, "event_type": et, "result": None})
    reads = []
    for k, f in enumerate(win, start=1):
        h, a = score_at(f["t_sec"])
        reads.append({"frame": k, "home": h, "away": a, "clock_running": True, "conf": 0.9})
    return {"plays": plays, "score_reads": reads}


def _timeline(win: list[dict], arm: str) -> dict:
    reads = []
    for k, f in enumerate(win, start=1):
        h, a = score_at(f["t_sec"])
        if arm == "haiku55-low" and f["t_sec"] == 46.0:
            a = 7  # misread 2 as 7 on one frame
        reads.append({"frame": k, "home": h, "away": a, "clock": clock_at(f["t_sec"]),
                      "clock_running": True, "conf": 0.9})
    return {"reads": reads}


def _usage(model: str, thinking: str, text: str, images: int, prompt_tokens: int,
           first: bool, cache: bool) -> dict:
    tf = pricing.tokenizer_factor(model)
    visible = math.ceil(len(text) / 4 * tf)
    think = int(visible * 0.3) if thinking == "adaptive" else 0
    img = images * billed_tokens(FRAME_W, FRAME_H, model, "standard")
    pt = int(prompt_tokens * tf)
    return {"input_tokens": img + 20 * images,
            "cache_creation_input_tokens": pt if (cache and first) else 0,
            "cache_read_input_tokens": pt if (cache and not first) else 0,
            "output_tokens": visible + think}


def make_fixture(folder: str) -> dict:
    """Write frames, manifest, gold, config and store under ``folder``. Returns paths."""
    frames_dir = os.path.join(folder, "frames")
    os.makedirs(frames_dir, exist_ok=True)
    frames = []
    n = int(DURATION / FPS_DT)
    for i in range(n):
        t = i * FPS_DT
        name = f"f{i + 1:04d}.jpg"
        p = os.path.join(frames_dir, name)
        draw_frame(p, t)
        frames.append({"path": name, "t_sec": t, "sha256": _sha(p), "width": FRAME_W, "height": FRAME_H})
    manifest = {"film_id": "synth-bb-001", "sport": "basketball", "duration_sec": DURATION,
                "frames_dir_env": "CL_EVAL_FRAMES_DIR", "synthetic": True, "frames": frames}
    mpath = os.path.join(folder, "manifest.json")
    with open(mpath, "w") as fh:
        json.dump(manifest, fh, indent=1)

    h, a = score_at(DURATION)
    gold = {"format": "coachlenz-film-gold/1", "sport": "basketball", "film_id": "synth-bb-001",
            "duration_sec": DURATION, "has_scoreboard": True,
            "final_score": {"home": h, "away": a},
            "period_scores": [{"period": 1, "home": h, "away": a}],
            "events": [{"t_sec": t, "period": 1, "event_type": et, "team": team, "shot_value": val,
                        "shooter_jersey": j, "court_zone": z, "note": None}
                       for (t, et, team, val, j, z) in GOLD_EVENTS],
            "scoreboard": [{"t_sec": f["t_sec"], "period": 1, "home": score_at(f["t_sec"])[0],
                            "away": score_at(f["t_sec"])[1], "clock": clock_at(f["t_sec"]),
                            "clock_running": True} for f in frames]}
    gpath = os.path.join(folder, "gold.json")
    with open(gpath, "w") as fh:
        json.dump(gold, fh, indent=1)

    spath = os.path.join(folder, "recorded.jsonl")
    with open(spath, "w") as fh:
        for arm, stages in ARMS.items():
            for stage, size, prompt_tok in (("detect", DETECT_FRAMES, 4818), ("timeline", TIMELINE_FRAMES, 318)):
                cfg = stages[stage]
                for w_i, win in enumerate(windows(frames, size)):
                    body = _bb_detection(win, arm) if stage == "detect" else _timeline(win, arm)
                    text = json.dumps(body)
                    stop = "end_turn"
                    if arm == "haiku55-low" and stage == "detect" and w_i == 2:
                        text, stop = "", "max_tokens"
                    usage = _usage(cfg["model"], cfg.get("thinking", "none"), text, len(win),
                                   prompt_tok, w_i == 0, True)
                    if stop == "max_tokens":
                        usage["output_tokens"] = 8192
                    content = []
                    if cfg.get("thinking") == "adaptive":
                        content.append({"type": "thinking", "thinking": ""})
                    if text:
                        content.append({"type": "text", "text": text})
                    rec = {"stage": stage, "model": cfg["model"], "variant": variant_of(cfg),
                           "window_hash": window_hash([f["sha256"] for f in win]),
                           "latency_ms": 4000 + 700 * w_i + (2500 if stage == "detect" else 0),
                           "response": {"content": content, "stop_reason": stop, "usage": usage},
                           "synthetic": True}
                    fh.write(json.dumps(rec) + "\n")

    cpath = os.path.join(folder, "run_config.json")
    with open(cpath, "w") as fh:
        json.dump(example_config(), fh, indent=1)
    return {"folder": folder, "frames_dir": frames_dir, "manifest": mpath, "gold": gpath,
            "store": spath, "config": cpath}


def variant_of(stage_cfg: dict) -> str:
    return f"{stage_cfg.get('effort') or '-'}/{stage_cfg.get('thinking') or 'none'}"


def example_config(arms: Optional[list[str]] = None) -> dict:
    arms = arms or list(ARMS)
    out = {"run_name": "synthetic-dry-run", "sport": "basketball", "tolerance_sec": 2.0, "arms": []}
    for name in arms:
        st = ARMS[name]
        out["arms"].append({
            "name": name, "baseline": name == "today-sonnet46",
            "stages": {
                "detect": {**st["detect"], "max_tokens": 8192, "frames_per_call": DETECT_FRAMES,
                           "cache_ttl": "5m", "prompt": "DETECTION_PROMPT_BASKETBALL"},
                "timeline": {**st["timeline"], "max_tokens": 600, "frames_per_call": TIMELINE_FRAMES,
                             "cache_ttl": "5m", "prompt": "SCORE_TIMELINE_PROMPT_BB",
                             "images": "frame"},
            }})
    return out
