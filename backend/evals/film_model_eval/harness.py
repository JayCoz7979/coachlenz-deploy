"""Film model eval harness.

    python -m backend.evals.film_model_eval.harness \\
        --manifest M.json --gold G.json --config RUN.yaml [--dry-run | --live] [--batch]

Dry run (the default) answers every call from a recorded-response JSONL store
keyed by stage, model and frame-window hash (plus the effort/thinking variant
when present). It makes zero network calls and needs no key.

Live runs only when BOTH the env var CL_EVAL_ALLOW_SPEND is exactly "1" AND
``--max-usd`` is given. Before each call (or before submitting a batch) the
harness prices the worst case (every input token at the cache-write rate and
every max_tokens token at the output rate) and refuses the call if spend so
far plus that worst case would pass the cap. After each call it appends one
ledger row. The key is read from the env var named by ``--key-env``; only that
name is ever written (column key_name), never the value.

Output: a run folder with raw/ responses, calls.jsonl, metrics.json,
cost.json and a one-page scorecard.md that applies PASS_BARS.md.

Imports at module load: standard library and this package only. httpx (live)
and PyYAML (a .yaml config) are imported only when needed.
"""
from __future__ import annotations

import argparse
import ast
import csv
import datetime as dt
import hashlib
import json
import math
import os
import re
import sys
from typing import Optional

from . import gold as goldmod
from . import live_adapter, metrics, pricing
from .image_tier import billed_tokens
from backend.services import compact_detect   # pure stdlib, no DB or network

ALLOW_ENV = "CL_EVAL_ALLOW_SPEND"
FRAMES_ENV = "CL_EVAL_FRAMES_DIR"
DEFAULT_KEY_ENV = "ANTHROPIC_API_KEY"
WORKER_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "workers", "worker_ai_detect.py")

LEDGER_COLUMNS = (
    "when_ct", "source", "key_name", "org_id", "org_name", "api", "model", "tier", "custom_id",
    "input_tokens", "output_tokens", "cache_write_tokens", "cache_read_tokens",
    "usd_in_price_per_mtok", "usd_out_price_per_mtok", "usd_cache_write_per_mtok",
    "usd_cache_read_per_mtok", "usd_cost", "notes",
)
SOURCE = "coachlenz-film-model-eval"
PASS_POINTS = 0.02          # "no worse than baseline by more than 2 points"
SCOREBOARD_DIGIT_BAR = 0.98
SCOREBOARD_MIN_FILMS = 3


class HarnessError(RuntimeError):
    pass


class SpendRefused(HarnessError):
    pass


# ── config, manifest, prompts ────────────────────────────────────────────────
def load_config(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        raw = fh.read()
    if path.endswith(".json"):
        cfg = json.loads(raw)
    else:
        try:
            import yaml  # lazy; PyYAML arrives with uvicorn[standard]
        except ImportError as e:  # pragma: no cover
            raise HarnessError("PyYAML is not installed; pass the run config as .json instead") from e
        cfg = yaml.safe_load(raw)
    if not cfg.get("arms"):
        raise HarnessError("run config needs at least one arm")
    if not isinstance(cfg.get("batch", False), bool):
        raise HarnessError("batch: must be true or false")
    names = [a["name"] for a in cfg["arms"]]
    if len(set(names)) != len(names):
        raise HarnessError("arm names must be unique")
    if sum(1 for a in cfg["arms"] if a.get("baseline")) > 1:
        raise HarnessError("only one arm can be baseline: true")
    for a in cfg["arms"]:
        if not re.match(r"^[a-zA-Z0-9_-]{1,40}$", a["name"]):
            raise HarnessError(f"arm name {a['name']!r}: letters, digits, - and _ only, 40 max")
        if "compare_to" in a:
            # PASS_BARS.md bar 18: a compact arm is judged against the verbose arm on
            # the same model, not only against the baseline.
            if a["compare_to"] not in names or a["compare_to"] == a["name"]:
                raise HarnessError(f"arm {a['name']!r}: compare_to must name another arm in this config")
        for sname, st in a["stages"].items():
            if sname not in STAGES:
                raise HarnessError(f"stage {sname!r}: this harness runs {', '.join(STAGES)}")
            if sname == "jersey" and cfg.get("sport", "football") == "basketball":
                raise HarnessError("stage 'jersey': the worker runs the jersey pass on football only")
            if "compact_json" in st:
                if not isinstance(st["compact_json"], bool):
                    raise HarnessError("compact_json: must be true or false")
                if st["compact_json"] and sname != "detect":
                    raise HarnessError("compact_json: only the detect stage has a compact format")
            pricing.get_price(st["model"])                       # unknown model raises
            live_adapter.thinking_param(st["model"], st.get("thinking", "none"), st.get("effort"))
    return cfg


def load_manifest(path: str, *, verify: bool) -> dict:
    with open(path, encoding="utf-8") as fh:
        man = json.load(fh)
    if not man.get("frames"):
        raise HarnessError("manifest has no frames")
    root = os.environ.get(man.get("frames_dir_env") or FRAMES_ENV)
    if verify and not root:
        raise HarnessError(f"set {FRAMES_ENV} to the folder that holds the manifest's frames")
    # "frames" is required; other lists whose key ends in "frames" (for example
    # "timeline_frames", the scoreboard sampler's own frames) are checked the same way.
    lists = [k for k, v in man.items() if k.endswith("frames") and isinstance(v, list)]
    frames = [f for k in lists for f in man[k]]
    for f in frames:
        if os.path.isabs(f["path"]) or ".." in f["path"].replace("\\", "/").split("/"):
            raise HarnessError(f"frame path must be relative to {FRAMES_ENV}: {f['path']!r}")
        if not re.match(r"^[0-9a-f]{64}$", f.get("sha256", "")):
            raise HarnessError(f"frame {f['path']}: sha256 missing or malformed")
        crops = [c for k, v in f.items() if k.startswith("crops") for c in (v or [])]
        for c in crops:
            if not re.match(r"^[0-9a-f]{64}$", c.get("sha256", "")):
                raise HarnessError(f"crop {c.get('path')}: sha256 missing or malformed")
            if os.path.isabs(c["path"]) or ".." in c["path"].replace("\\", "/").split("/"):
                raise HarnessError(f"crop path must be relative to {FRAMES_ENV}: {c['path']!r}")
        if verify:
            for item in [f] + crops:
                p = os.path.join(root, item["path"])
                with open(p, "rb") as fh:
                    got = hashlib.sha256(fh.read()).hexdigest()
                if got != item["sha256"]:
                    raise HarnessError(f"sha256 mismatch for {item['path']}")
    # Jersey tiles (jersey_plays[].tiles and any tiles_* set) get the same checks.
    for jp in man.get("jersey_plays") or []:
        for k, v in jp.items():
            if not (k.startswith("tiles") and isinstance(v, list)):
                continue
            for tl in v:
                if not re.match(r"^[0-9a-f]{64}$", tl.get("sha256", "")):
                    raise HarnessError(f"tile {tl.get('path')}: sha256 missing or malformed")
                if os.path.isabs(tl["path"]) or ".." in tl["path"].replace("\\", "/").split("/"):
                    raise HarnessError(f"tile path must be relative to {FRAMES_ENV}: {tl['path']!r}")
                if verify:
                    with open(os.path.join(root, tl["path"]), "rb") as fh:
                        if hashlib.sha256(fh.read()).hexdigest() != tl["sha256"]:
                            raise HarnessError(f"sha256 mismatch for {tl['path']}")
    man["_root"] = root
    return man


def worker_prompt(name: str, path: str = WORKER_PATH) -> str:
    """Read a prompt string from worker_ai_detect.py with ast (no import, no DB)."""
    with open(path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id == name):
            return ast.literal_eval(node.value)
    raise HarnessError(f"prompt {name} not found in {path}")


IMAGE_SETS = ("frame+crops", "crops", "frame", "tiles")
STAGES = ("detect", "timeline", "jersey")


def default_prompt(stage: str, sport: str) -> str:
    """The worker prompt a stage sends when the config names none."""
    if stage == "jersey":
        return "JERSEY_PROMPT"
    if stage == "detect":
        return "DETECTION_PROMPT_BASKETBALL" if sport == "basketball" else "DETECTION_PROMPT"
    return "SCORE_TIMELINE_PROMPT_BB" if sport == "basketball" else "SCORE_TIMELINE_PROMPT_FB"


def _default_images(stage: str) -> str:
    return {"detect": "frame+crops", "jersey": "tiles"}.get(stage, "crops")


def stage_windows(man: dict, st: dict, stage: str) -> list[list[dict]]:
    """The windows (one call each) a stage sends.

    detect and timeline: the frame list cut into ``frames_per_call``.
    jersey: one call per play in ``jersey_plays`` (or ``frames_key``), each the
    play's player tiles in the worker's order (moment by moment, left then right
    zoom, worker_ai_detect.py _read_jerseys_for_play). Every tile carries the
    play's t_sec so the read is matched to the gold play by time.
    ``tile_set`` names the tile list to send, so a standard and a high-res tile
    set (for example ``tiles_hires``) can sit in the same manifest.
    """
    if stage != "jersey":
        return _windows(_stage_frames(man, st), int(st.get("frames_per_call") or 5))
    key = st.get("frames_key") or "jersey_plays"
    plays = man.get(key)
    if not plays:
        raise HarnessError(f"manifest has no {key!r} list")
    tset = st.get("tile_set") or "tiles"
    out = []
    for p in plays:
        tiles = p.get(tset) or []
        if not tiles:
            raise HarnessError(f"jersey play at {p.get('t_sec')}s has no {tset!r}")
        out.append([{**t, "t_sec": p["t_sec"]} for t in tiles])
    return out


def _sent(win: list[dict], st: dict, stage: str) -> list[dict]:
    """The image items a stage sends for a window, in order.

    detect sends each frame then its crops (the worker's layout); timeline sends
    crops only. ``crop_set`` names the manifest key to take crops from, so a
    second crop size (for example ``crops_hires``) can sit in the same manifest.
    """
    mode = st.get("images") or _default_images(stage)
    if mode not in IMAGE_SETS:
        raise HarnessError(f"images must be one of {IMAGE_SETS}")
    if mode == "tiles":
        return list(win)
    key = st.get("crop_set") or "crops"
    out = []
    for f in win:
        if mode in ("frame+crops", "frame"):
            out.append(f)
        if mode in ("frame+crops", "crops"):
            out.extend(f.get(key) or [])
    return out


def _window_hash(items: list[dict]) -> str:
    return hashlib.sha256("|".join(i["sha256"] for i in items).encode()).hexdigest()[:32]


def _windows(frames: list[dict], size: int) -> list[list[dict]]:
    return [frames[i:i + size] for i in range(0, len(frames), size)]


def _variant(st: dict) -> str:
    v = f"{st.get('effort') or '-'}/{st.get('thinking') or 'none'}"
    # A compact arm and a verbose arm on the same model must not share recorded replies.
    return v + "/compact" if st.get("compact_json") else v


def _images_of(items: list[dict]) -> list[tuple[int, int]]:
    # a missing size is priced as the largest image the high-res tier bills
    return [(int(i.get("width") or 2576), int(i.get("height") or 1856)) for i in items]


def _stage_frames(man: dict, st: dict) -> list[dict]:
    """The frame list a stage windows over: ``frames_key`` (default "frames")."""
    key = st.get("frames_key") or "frames"
    fr = man.get(key)
    if not fr:
        raise HarnessError(f"manifest has no {key!r} list")
    return fr


def _frame_dt(man: dict, st: Optional[dict] = None) -> float:
    fr = _stage_frames(man, st or {})
    return (fr[1]["t_sec"] - fr[0]["t_sec"]) if len(fr) > 1 else 1.0


# ── recorded store ───────────────────────────────────────────────────────────
class RecordedStore:
    def __init__(self, path: Optional[str]):
        self.exact, self.loose = {}, {}
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    r = json.loads(line)
                    self.exact[(r["stage"], r["model"], r.get("variant"), r["window_hash"])] = r
                    self.loose.setdefault((r["stage"], r["model"], r["window_hash"]), r)

    def get(self, stage, model, variant, whash) -> Optional[dict]:
        return self.exact.get((stage, model, variant, whash)) or self.loose.get((stage, model, whash))


# ── spend guard and ledger ───────────────────────────────────────────────────
def worst_case_usd(model: str, images: list[tuple[int, int]], prompt_chars: int, max_tokens: int,
                   *, batch: bool = False, cache_ttl: str = "5m", prefit: Optional[str] = None) -> float:
    """Upper bound for one call: all input at the cache-write rate, all of max_tokens as output.

    Text is counted at 1 token per 3 characters times the tokenizer factor (the
    pipeline's own estimate is 1 per 4), plus 20 tokens per image for labels.
    Thinking counts toward max_tokens (thinking docs), so output cannot pass it.
    """
    tf = pricing.tokenizer_factor(model)
    img = sum(billed_tokens(w, h, model, prefit) for (w, h) in images)
    text = math.ceil(prompt_chars / 3 * tf) + 20 * len(images)
    prompt = img + text
    r = pricing.rates_for(model, prompt)
    cw = max(r.input, r.cache_write_5m if cache_ttl == "5m" else r.cache_write_1h)
    usd = (prompt * cw + max_tokens * r.output) / 1_000_000
    return usd * (pricing.BATCH_DISCOUNT if batch else 1.0)


class SpendGuard:
    def __init__(self, max_usd: float):
        if max_usd is None or max_usd <= 0:
            raise HarnessError("--max-usd must be a positive number for --live")
        self.max_usd = float(max_usd)
        self.spent = 0.0
        self.refused = 0

    def check(self, worst: float, what: str) -> None:
        if self.spent + worst > self.max_usd + 1e-12:
            self.refused += 1
            raise SpendRefused(f"refused {what}: spent ${self.spent:.4f} + worst case ${worst:.4f} "
                               f"would pass the ${self.max_usd:.2f} cap")

    def add(self, usd: float) -> None:
        self.spent += usd


def when_ct() -> str:
    now = dt.datetime.now(dt.timezone.utc)
    try:
        from zoneinfo import ZoneInfo
        return now.astimezone(ZoneInfo("America/Chicago")).strftime("%Y-%m-%d %H:%M:%S %Z")
    except Exception:  # no tz database: fixed offset, labeled
        return now.astimezone(dt.timezone(dt.timedelta(hours=-6))).strftime("%Y-%m-%d %H:%M:%S UTC-06")


def usage_cost(model: str, usage: dict, *, batch: bool, cache_ttl: str = "5m") -> float:
    cc = usage.get("cache_creation") or {}
    w1h = int(cc.get("ephemeral_1h_input_tokens") or 0)
    w_all = int(usage.get("cache_creation_input_tokens") or 0)
    w5 = w_all - w1h
    base = dict(input_tokens=int(usage.get("input_tokens") or 0),
                output_tokens=int(usage.get("output_tokens") or 0),
                cache_read_tokens=int(usage.get("cache_read_input_tokens") or 0), batch=batch)
    usd = pricing.request_cost(model, cache_write_tokens=w5, cache_ttl="5m", **base)
    if w1h:
        usd += pricing.request_cost(model, cache_write_tokens=w1h, cache_ttl="1h", batch=batch)
    return usd


def ledger_row(*, key_env: str, org_id: str, org_name: str, api: str, model: str, batch: bool,
               custom_id: str, usage: dict, usd: float, notes: str, cache_ttl: str = "5m") -> dict:
    prompt = (int(usage.get("input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0)
              + int(usage.get("cache_read_input_tokens") or 0))
    r = pricing.rates_for(model, prompt)
    k = pricing.BATCH_DISCOUNT if batch else 1.0
    return {
        "when_ct": when_ct(), "source": SOURCE, "key_name": key_env, "org_id": org_id or "",
        "org_name": org_name or "", "api": api, "model": model, "tier": "batch" if batch else "standard",
        "custom_id": custom_id,
        "input_tokens": int(usage.get("input_tokens") or 0),
        "output_tokens": int(usage.get("output_tokens") or 0),
        "cache_write_tokens": int(usage.get("cache_creation_input_tokens") or 0),
        "cache_read_tokens": int(usage.get("cache_read_input_tokens") or 0),
        "usd_in_price_per_mtok": round(r.input * k, 6),
        "usd_out_price_per_mtok": round(r.output * k, 6),
        "usd_cache_write_per_mtok": round((r.cache_write_5m if cache_ttl == "5m" else r.cache_write_1h) * k, 6),
        "usd_cache_read_per_mtok": round(r.cache_read * k, 6),
        "usd_cost": round(usd, 6), "notes": notes,
    }


def append_ledger(path: str, row: dict) -> None:
    new = not os.path.exists(path)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=LEDGER_COLUMNS)
        if new:
            w.writeheader()
        w.writerow({k: row.get(k, "") for k in LEDGER_COLUMNS})


# ── parsing ──────────────────────────────────────────────────────────────────
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.S)


def parse_json_text(text: str) -> Optional[dict]:
    t = _FENCE.sub("", (text or "").strip())
    if not t:
        return None
    try:
        v = json.loads(t)
    except ValueError:
        s, e = t.find("{"), t.rfind("}")
        if s < 0 or e <= s:
            return None
        try:
            v = json.loads(t[s:e + 1])
        except ValueError:
            return None
    return v if isinstance(v, dict) else None


def worker_parse(text: str) -> Optional[dict]:
    """The worker's own parse, AiDetectWorker._loads_object (worker_ai_detect.py):
    the part inside the first ``` fence (a leading "json" dropped), else the whole
    text; json.loads; an object only. No hunting for braces, so a reply with a
    sentence before the JSON is invalid here exactly as it is in production
    (chunk 4 hostile review: parse_json_text is kinder than production and so
    scored replies valid that production would have dropped)."""
    raw = (text or "").strip()
    if "```" in raw:
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    raw = raw.strip()
    try:
        v = json.loads(raw)
    except Exception:
        return None
    return v if isinstance(v, dict) else None


def _custom_id(*parts) -> str:
    cid = re.sub(r"[^a-zA-Z0-9_-]", "-", "-".join(str(p) for p in parts))
    return cid[:64]


# ── one arm ──────────────────────────────────────────────────────────────────
def _image(item: dict, root: str) -> dict:
    with open(os.path.join(root, item["path"]), "rb") as fh:
        data = fh.read()
    media = "image/png" if item["path"].lower().endswith(".png") else "image/jpeg"
    return live_adapter.image_block(data, media)


_CROP_LABELS = ("lower", "upper")   # worker_ai_detect.py _overlay_crops order


def _labeled_content(win: list[dict], st: dict, stage: str, root: str) -> list[dict]:
    """User content in the worker's layout (worker_ai_detect.py at 5b14dc8).

    detect (_frame_content, line 2135): "Frame N (timestamp Ts):", the frame,
    then for each crop "Frame N lower|upper score/overlay crop:" and the crop.
    timeline (line 2744): "Frame N (t=Ts):" then the labeled crops.
    A crop's label comes from its "label" field, else lower then upper by order.
    """
    mode = st.get("images") or _default_images(stage)
    if mode == "tiles":
        # worker_ai_detect.py _read_jerseys_for_play + _player_crop_blocks:
        # "Moment N:", then "Moment N - left zoom:" + tile, "Moment N - right zoom:" + tile.
        out, seen = [], set()
        for k, tl in enumerate(win):
            m = int(tl.get("moment") or (k // 2 + 1))
            if m not in seen:
                seen.add(m)
                out.append({"type": "text", "text": f"Moment {m}:"})
            side = tl.get("tile") or ("left" if k % 2 == 0 else "right")
            out.append({"type": "text", "text": f"Moment {m} - {side} zoom:"})
            out.append(_image(tl, root))
        return out
    key = st.get("crop_set") or "crops"
    out = []
    for i, f in enumerate(win):
        t = int(f["t_sec"])
        out.append({"type": "text", "text": f"Frame {i + 1} (timestamp {t}s):" if stage == "detect"
                    else f"Frame {i + 1} (t={t}s):"})
        if mode in ("frame+crops", "frame"):
            out.append(_image(f, root))
        if mode in ("frame+crops", "crops"):
            for k, c in enumerate(f.get(key) or []):
                label = c.get("label") or (_CROP_LABELS[k] if k < len(_CROP_LABELS) else f"crop {k + 1}")
                out.append({"type": "text", "text": f"Frame {i + 1} {label} score/overlay crop:"})
                out.append(_image(c, root))
    return out


def _normalize(stage: str, sport: str, parsed: Optional[dict], win: list[dict], dt_: float) -> tuple[list, list]:
    if parsed is None:
        return [], []
    t0 = win[0]["t_sec"]
    if stage == "jersey":
        jr = goldmod.jersey_from_reply(parsed, t_sec=t0)
        return ([jr] if jr else []), []
    if stage == "timeline":
        return [], goldmod.scoreboard_from_timeline(parsed, t0=t0, frame_dt=dt_)
    rows = (goldmod.basketball_from_detection if sport == "basketball"
            else goldmod.football_from_detection)(parsed, t0=t0, frame_dt=dt_)
    reads = goldmod.scoreboard_from_timeline({"reads": parsed.get("score_reads") or []}, t0=t0, frame_dt=dt_)
    return rows, reads


BATCH_NO_ANSWER = ("missing", "errored", "expired", "canceled")


def is_missing_reply(msg: Optional[dict]) -> bool:
    """True when a window got no model answer at all (see _call_row)."""
    if msg is None:
        return True
    return (not (msg.get("content") or [])) and msg.get("stop_reason") in BATCH_NO_ANSWER


def _call_row(arm: dict, stage: str, i: int, win: list[dict], st: dict, msg: Optional[dict], ms,
              *, batch: bool, man: dict, sport: Optional[str] = None) -> tuple[dict, str, Optional[dict]]:
    """The calls.jsonl row for one window, plus its text and parsed JSON.

    A window with no answer is ``missing``, not invalid JSON (Malcolm addendum 5):
    no recorded reply, or a batch placeholder with no content whose stop_reason is
    a batch result type other than succeeded (errored, expired, canceled) or the
    harness's own "missing" for an id the batch never returned.
    """
    dt_ = _frame_dt(man, st)
    text = live_adapter.text_of(msg) if msg else ""
    # Scored with the worker's own parse, so validity and every count match what
    # production would keep. The kinder parse is kept as a diagnostic only.
    parsed = worker_parse(text)
    lenient_ok = parse_json_text(text) is not None
    repairs = {}
    if parsed is not None and stage == "detect" and st.get("compact_json"):
        parsed, repairs = compact_detect.decode_with_report(parsed, sport or man.get("sport") or "basketball")
    missing = is_missing_reply(msg)
    usage = (msg or {}).get("usage") or {}
    usd = usage_cost(st["model"], usage, batch=batch) if msg else 0.0
    tf = pricing.tokenizer_factor(st["model"])
    call = {"arm": arm["name"], "stage": stage, "window": i, "model": st["model"],
            "variant": _variant(st), "missing": missing,
            "json_valid": (parsed is not None) and not missing, "stop_reason": (msg or {}).get("stop_reason"),
            "json_valid_lenient_only": lenient_ok and parsed is None and not missing,
            "compact_repairs": repairs,
            "latency_ms": ms, "output_tokens": int(usage.get("output_tokens") or 0),
            "visible_text_tokens": math.ceil(len(text) / 4 * tf),
            "thinking_tokens": None, "usd": usd,
            "window_start": win[0]["t_sec"], "window_end": win[-1]["t_sec"] + dt_}
    return call, text, parsed


def _write_raw(raw_dir: str, stage: str, i: int, call: dict, msg: Optional[dict]) -> None:
    path = os.path.join(raw_dir, f"{stage}-{i:04d}.json")
    tmp = path + ".part"
    with open(tmp, "w") as fh:
        json.dump({"call": call, "response": msg}, fh, indent=1)
    os.replace(tmp, path)       # a stop mid-write never leaves a half file under the real name


def run_arm(arm: dict, man: dict, *, sport: str, mode: str, store: Optional[RecordedStore],
            raw_dir: str, guard: Optional[SpendGuard] = None, api_key: Optional[str] = None,
            key_env: str = DEFAULT_KEY_ENV, ledger: Optional[str] = None, batch: bool = False,
            org_id: str = "", org_name: str = "", sender=None, batch_chunk: int = 50) -> dict:
    """Run every stage of one arm. ``sender`` overrides live_adapter.send_message (tests).

    Live mode keeps every paid response (review fix D1). Each response is written
    to raw/ and its ledger row appended the moment it arrives, on the live path
    and on the batch path, so a crash or a manual stop loses nothing already paid
    for. When the spend guard refuses the next call or chunk, the arm stops
    there and returns what it has, with ``stopped_by_cap`` set; the windows it
    never ran are scored as missing. It does not raise SpendRefused.
    """
    sender = sender or live_adapter.send_message
    calls, rows, det_reads, tl_reads, jersey_reads = [], [], [], [], []
    os.makedirs(raw_dir, exist_ok=True)

    plan = []   # (stage, i, win, st, prompt, sent)
    for stage, st in arm["stages"].items():
        prompt = None
        if mode == "live":
            prompt = (st.get("system_prefix") or "") + worker_prompt(st.get("prompt") or default_prompt(stage, sport))
            if st.get("compact_json"):
                # The worker's layout with detect_compact_json on: the unchanged
                # prompt, then the format addendum (worker _detect_system).
                prompt += compact_detect.addendum(sport)
        for i, win in enumerate(stage_windows(man, st, stage)):
            plan.append((stage, i, win, st, prompt, _sent(win, st, stage)))

    responses, written = {}, {}
    stopped = None

    def arrived(stage, i, win, st, msg, ms, *, api, is_batch):
        """Record one paid response at once: guard, ledger row, raw file."""
        call, _, _ = _call_row(arm, stage, i, win, st, msg, ms, batch=is_batch, man=man, sport=sport)
        if guard is not None:
            guard.add(call["usd"])
        if ledger:
            append_ledger(ledger, ledger_row(
                key_env=key_env, org_id=org_id, org_name=org_name, api=api, model=st["model"],
                batch=is_batch, custom_id=_custom_id(arm["name"], stage, f"{i:04d}"),
                usage=(msg or {}).get("usage") or {}, usd=call["usd"],
                notes=f"arm={arm['name']} stage={stage} stop={(msg or {}).get('stop_reason')}"))
        _write_raw(raw_dir, stage, i, call, msg)
        responses[(stage, i)] = (msg, ms)
        written[(stage, i)] = True

    if mode == "dry-run":
        for stage, i, win, st, _, sent in plan:
            rec = store.get(stage, st["model"], _variant(st), _window_hash(sent)) if store else None
            responses[(stage, i)] = (rec["response"], rec.get("latency_ms")) if rec else (None, None)
    elif batch:
        # Submit in chunks so the cap is checked often and a stop still leaves data.
        size = max(1, int(batch_chunk))
        for c0 in range(0, len(plan), size):
            chunk = plan[c0:c0 + size]
            reqs, worst = [], 0.0
            for stage, i, win, st, prompt, sent in chunk:
                worst += worst_case_usd(st["model"], _images_of(sent), len(prompt), int(st["max_tokens"]),
                                        batch=True, cache_ttl=st.get("cache_ttl") or "5m",
                                        prefit=st.get("prefit"))
                reqs.append({"custom_id": _custom_id(arm["name"], stage, f"{i:04d}"),
                             "params": live_adapter.build_params(
                                 model=st["model"], system_prompt=prompt,
                                 images=[], content=_labeled_content(win, st, stage, man["_root"]),
                                 max_tokens=int(st["max_tokens"]), effort=st.get("effort"),
                                 thinking=st.get("thinking", "none"), cache_ttl=st.get("cache_ttl", "5m"))})
            try:
                guard.check(worst, f"batch of {len(reqs)} requests for arm {arm['name']}")
            except SpendRefused as e:
                stopped = str(e)
                break
            b = live_adapter.submit_batch(reqs, api_key)
            b = live_adapter.wait_batch(b["id"], api_key)
            want = {_custom_id(arm["name"], stage, f"{i:04d}"): (stage, i, win, st)
                    for stage, i, win, st, _, _ in chunk}
            # Results stream in; each one is written as it is read, not after the chunk.
            for r in live_adapter.batch_results(b["results_url"], api_key):
                key = want.pop(r.get("custom_id"), None)
                if key is None:
                    continue
                stage, i, win, st = key
                res = r.get("result") or {}
                msg = (res.get("message") if res.get("type") == "succeeded"
                       else {"content": [], "stop_reason": res.get("type", "missing"), "usage": {}})
                arrived(stage, i, win, st, msg, None, api="message_batches", is_batch=True)
            for stage, i, win, st in want.values():      # ids the batch never returned
                arrived(stage, i, win, st, {"content": [], "stop_reason": "missing", "usage": {}}, None,
                        api="message_batches", is_batch=True)
    else:
        for stage, i, win, st, prompt, sent in plan:
            worst = worst_case_usd(st["model"], _images_of(sent), len(prompt), int(st["max_tokens"]),
                                   cache_ttl=st.get("cache_ttl") or "5m", prefit=st.get("prefit"))
            try:
                guard.check(worst, f"{arm['name']} {stage} window {i}")   # refuses before any network
            except SpendRefused as e:
                stopped = str(e)
                break
            params = live_adapter.build_params(
                model=st["model"], system_prompt=prompt, images=[], content=_labeled_content(win, st, stage, man["_root"]),
                max_tokens=int(st["max_tokens"]), effort=st.get("effort"),
                thinking=st.get("thinking", "none"), cache_ttl=st.get("cache_ttl", "5m"))
            msg, ms = sender(params, api_key)
            arrived(stage, i, win, st, msg, ms, api="messages", is_batch=False)

    for stage, i, win, st, _, _sent_items in plan:
        dt_ = _frame_dt(man, st)
        msg, ms = responses.get((stage, i), (None, None))
        call, _, parsed = _call_row(arm, stage, i, win, st, msg, ms, batch=batch and mode == "live", man=man,
                                    sport=sport)
        if stopped and (stage, i) not in written:
            call["not_run"] = "spend cap"
        calls.append(call)
        if (stage, i) not in written:            # dry run, or a window the cap stopped
            _write_raw(raw_dir, stage, i, call, msg)
        r_rows, r_reads = _normalize(stage, sport, parsed, win, dt_)
        if stage == "jersey":
            jersey_reads.extend(r_rows)
            continue
        rows.extend(r_rows)
        (tl_reads if stage == "timeline" else det_reads).extend(r_reads)
    rows.sort(key=lambda r: r["t_sec"])
    return {"stages": list(arm["stages"]), "calls": calls, "rows": rows, "timeline_reads": sorted(tl_reads, key=lambda r: r["t_sec"]),
            "detect_reads": sorted(det_reads, key=lambda r: r["t_sec"]),
            "jersey_reads": sorted(jersey_reads, key=lambda r: r["t_sec"]),
            "stopped_by_cap": stopped, "windows_run": len(written), "windows_planned": len(plan)}


# ── scoring and pass bars ────────────────────────────────────────────────────
def _final_from_reads(reads: list[dict]) -> Optional[dict]:
    good = [r for r in reads if r.get("home") is not None]
    if not good:
        return None
    return {"home": max(r["home"] for r in good), "away": max(r["away"] for r in good)}


def score_arm(result: dict, gold: dict, man: dict, tol: float) -> dict:
    sport = gold["sport"]
    reads = result["timeline_reads"] or result["detect_reads"]
    out = {"stages": result["stages"],
           "ops": metrics.ops_metrics(result["calls"], result["rows"], duration_sec=man.get("duration_sec")),
           "missing_recorded": sum(1 for c in result["calls"] if c["missing"])}
    if "detect" not in result["stages"]:
        pass
    elif sport == "basketball":
        out["basketball"] = metrics.basketball_metrics(
            gold["events"], result["rows"], tol=tol, gold_final=gold["final_score"],
            pred_final=_final_from_reads(reads))
    else:
        out["football"] = metrics.football_metrics(gold["plays"], result["rows"], tol=tol)
    if "jersey" in result["stages"] and sport != "basketball":
        out["jersey"] = metrics.jersey_metrics(gold.get("plays") or [], result.get("jersey_reads") or [], tol=tol)
    if sport == "basketball" and "detect" not in result["stages"]:
        out["final_score"] = metrics.final_score_check(gold["final_score"], _final_from_reads(reads))
    if gold.get("scoreboard") and reads:
        out["scoreboard"] = metrics.scoreboard_metrics(gold["scoreboard"], reads, tol=tol)
    by_stage = {}
    for c in result["calls"]:
        by_stage.setdefault(c["stage"], 0.0)
        by_stage[c["stage"]] += c["usd"]
    out["usd_by_stage"] = {k: round(v, 6) for k, v in by_stage.items()}
    out["usd_total"] = round(sum(by_stage.values()), 6)
    return out


def _bar(name, ok, detail):
    return {"bar": name, "status": "PASS" if ok is True else "FAIL" if ok is False else "PENDING",
            "detail": detail}


def _not_worse(arm_v, base_v, pts=PASS_POINTS):
    if arm_v is None or base_v is None:
        return None
    return arm_v >= base_v - pts - 1e-9


def pass_bars(arm: dict, base: dict, sport: str, *, scoring_changed: Optional[int],
              sb_scoring_changed: Optional[int], films: int = 1) -> list[dict]:
    """Apply PASS_BARS.md. ``arm`` and ``base`` are score_arm() outputs."""
    bars = []
    ao, bo = arm["ops"], base["ops"]
    bars.append(_bar("JSON validity not below baseline",
                     _not_worse(ao["json_validity_rate"], bo["json_validity_rate"], 0.0),
                     f"{ao['json_validity_rate']} vs {bo['json_validity_rate']}"))
    bars.append(_bar("No truncation (stop_reason max_tokens)", ao["silent_truncations"] == 0,
                     f"{ao['silent_truncations']} truncated call(s)"))
    has_det = "detect" in arm["stages"] and "detect" in base["stages"]
    has_tl = "timeline" in arm["stages"]
    if sport == "basketball" and has_det:
        a, b = arm["basketball"], base["basketball"]
        for key, label in (("made_miss_accuracy", "Made/miss accuracy"), ("shot_recall", "Shot recall"),
                           ("ft_found_rate", "Free throws found")):
            bars.append(_bar(f"{label} within 2 points of baseline", _not_worse(a[key], b[key]),
                             f"{a[key]} vs {b[key]}"))
        if has_tl or "timeline" not in base["stages"]:
            bars.append(_bar("Final score exact", a["final_score_exact"],
                             f"abs error {a['final_score_abs_error']}"))
        bars.append(_bar("Scoring plays unchanged vs baseline",
                         None if scoring_changed is None else scoring_changed == 0,
                         f"{scoring_changed} changed"))
    elif sport == "basketball" and has_tl:
        fs = arm.get("final_score") or {}
        bars.append(_bar("Final score exact", fs.get("final_score_exact"),
                         f"abs error {fs.get('final_score_abs_error')}"))
    elif sport != "basketball" and has_det:
        a, b = arm["football"], base["football"]
        for key, label in (("play_recall", "Play recall"), ("down_distance_agreement", "Down and distance"),
                           ("play_type_agreement", "Play type"), ("formation_agreement", "Formation"),
                           ("personnel_agreement", "Personnel"), ("penalty_recall", "Penalties found")):
            if key == "personnel_agreement" and sport == "flag_football":
                continue        # flag football has no personnel groupings (GOLD_FORMAT.md)
            bars.append(_bar(f"{label} within 2 points of baseline", _not_worse(a[key], b[key]),
                             f"{a[key]} vs {b[key]}"))
        if not (a["jersey_accuracy"] is None and b["jersey_accuracy"] is None and "jersey" in arm):
            # With a jersey stage, the bulk detect read leaves jerseys to the jersey
            # pass, so a None-vs-None bulk bar says nothing; the jersey pass bars decide.
            bars.append(_bar("Jersey accuracy not worse", _not_worse(a["jersey_accuracy"], b["jersey_accuracy"], 0.0),
                             f"{a['jersey_accuracy']} vs {b['jersey_accuracy']}"))
        bars.append(_bar("Scoring plays unchanged vs baseline",
                         None if scoring_changed is None else scoring_changed == 0,
                         f"{scoring_changed} changed"))
    if "scoreboard" in arm and (has_tl or "timeline" not in base["stages"]):
        da = arm["scoreboard"]["digit_agreement"]
        ok = None if da is None else (da >= SCOREBOARD_DIGIT_BAR and (None if films < SCOREBOARD_MIN_FILMS else True))
        if da is not None and da < SCOREBOARD_DIGIT_BAR:
            ok = False
        bars.append(_bar(f"Scoreboard digits at least 98% across {SCOREBOARD_MIN_FILMS}+ films", ok,
                         f"{da} on {films} film(s)"))
        bars.append(_bar("Scoreboard scoring plays unchanged vs baseline",
                         None if sb_scoring_changed is None else sb_scoring_changed == 0,
                         f"{sb_scoring_changed} changed"))
    if "jersey" in arm and "jersey" in base:
        a, b = arm["jersey"], base["jersey"]
        bars.append(_bar("Jersey pass accuracy not worse", _not_worse(a["jersey_accuracy"], b["jersey_accuracy"], 0.0),
                         f"{a['jersey_accuracy']} vs {b['jersey_accuracy']}"))
        bars.append(_bar("Jersey pass wrong reads not above baseline",
                         a["jersey_wrong_reads"] <= b["jersey_wrong_reads"],
                         f"{a['jersey_wrong_reads']} vs {b['jersey_wrong_reads']}"))
        bars.append(_bar("Jersey pass read rate within 2 points of baseline",
                         _not_worse(a["jersey_read_rate"], b["jersey_read_rate"]),
                         f"{a['jersey_read_rate']} vs {b['jersey_read_rate']}"))
    return bars


def plan_report(cfg: dict, man: dict, sport: str) -> list[dict]:
    """Calls and worst-case dollars per arm and stage. Reads no images, calls nothing."""
    rows = []
    for arm in cfg["arms"]:
        for stage, st in arm["stages"].items():
            name = st.get("prompt") or default_prompt(stage, sport)
            chars = len(st.get("system_prefix") or "") + len(worker_prompt(name))
            if st.get("compact_json"):
                chars += len(compact_detect.addendum(sport))
            wins = stage_windows(man, st, stage)
            live = sum(worst_case_usd(st["model"], _images_of(_sent(w, st, stage)), chars, int(st["max_tokens"]),
                                      cache_ttl=st.get("cache_ttl") or "5m", prefit=st.get("prefit")) for w in wins)
            images = sum(len(_sent(w, st, stage)) for w in wins)
            rows.append({"arm": arm["name"], "stage": stage, "model": st["model"], "variant": _variant(st),
                         "calls": len(wins), "images": images, "worst_case_live_usd": round(live, 2),
                         "worst_case_batch_usd": round(live * pricing.BATCH_DISCOUNT, 2)})
    return rows


def _football_scoring_changed(base_rows, arm_rows, tol):
    b = [r for r in base_rows if r.get("scoring")]
    a = [r for r in arm_rows if r.get("scoring")]
    pairs = metrics.match_by_time(b, a, tol, same=lambda x, y: x["scoring"] == y["scoring"])
    return (len(b) - len(pairs)) + (len(a) - len(pairs))


COMPACT_CLEAN_RATE = 0.99     # PASS_BARS.md bar 18: no repair on at least 99% of calls


def compact_bars(calls: list[dict]) -> list[dict]:
    """Bar 18 extras for an arm with compact detection: repair rate and lenient-only replies."""
    rows = [c for c in calls if c.get("stage") == "detect" and not c.get("missing")]
    if not rows:
        return [_bar("Compact: repair count 0 on 99% of calls", None, "no detect calls")]
    clean = sum(1 for c in rows if not c.get("compact_repairs"))
    lenient = sum(1 for c in rows if c.get("json_valid_lenient_only"))
    return [
        _bar("Compact: repair count 0 on 99% of calls", clean / len(rows) >= COMPACT_CLEAN_RATE - 1e-9,
             f"{clean} of {len(rows)} calls needed no repair"),
        _bar("Compact: no reply kept only by a lenient parse", lenient == 0,
             f"{lenient} calls production would have dropped"),
    ]


def verdict(bars: list[dict]) -> str:
    if any(b["status"] == "FAIL" for b in bars):
        return "FAIL"
    if any(b["status"] == "PENDING" for b in bars):
        return "PENDING"
    return "PASS"


def scorecard_md(run: dict) -> str:
    L = [f"# Scorecard: {run['run_name']}", "",
         f"Mode: {run['mode']}{' (batch)' if run['batch'] else ''}. Film: {run['film_id']} ({run['sport']}). "
         f"Tolerance {run['tolerance_sec']} s. Costs: {run['cost_label']}.", ""]
    sport = run["sport"]
    hdr = ["arm", "verdict", "usd"]
    if sport == "basketball":
        hdr += ["shot recall", "made/miss", "2/3/FT", "FTs found", "final exact"]
    else:
        hdr += ["play recall", "down+dist", "play type", "jersey acc"]
    hdr += ["sb digits", "json valid", "truncated", "p50 ms", "think tok"]
    L.append("| " + " | ".join(hdr) + " |")
    L.append("|" + "---|" * len(hdr))
    for name, a in run["arms"].items():
        m = a["metrics"]
        row = [name + (" (baseline)" if name == run["baseline"] else ""), a["verdict"], f"{m['usd_total']:.4f}"]
        if sport == "basketball":
            b = m.get("basketball") or {}
            fe = b.get("final_score_exact", (m.get("final_score") or {}).get("final_score_exact"))
            row += [b.get("shot_recall", "n/a"), b.get("made_miss_accuracy", "n/a"),
                    b.get("value_accuracy", "n/a"), b.get("ft_found_rate", "n/a"), fe]
        else:
            f = m.get("football") or {}
            row += [f.get("play_recall", "n/a"), f.get("down_distance_agreement", "n/a"),
                    f.get("play_type_agreement", "n/a"),
                    # the jersey pass's accuracy when the arm ran it, else the bulk read's
                    (m.get("jersey") or {}).get("jersey_accuracy", f.get("jersey_accuracy", "n/a"))]
        sb = m.get("scoreboard") or {}
        o = m["ops"]
        row += [sb.get("digit_agreement"), o["json_validity_rate"], o["silent_truncations"],
                o["latency_p50_ms"], f"{o['thinking_tokens']} ({o['thinking_split']})"]
        L.append("| " + " | ".join(str(x) for x in row) + " |")
    L.append("")
    for name, a in run["arms"].items():
        if name == run["baseline"]:
            continue
        fails = [b for b in a["bars"] if b["status"] != "PASS"]
        if fails:
            L.append(f"{name}: " + "; ".join(f"{b['status']} {b['bar']} ({b['detail']})" for b in fails) + ".")
        else:
            L.append(f"{name}: every bar passed.")
    L += ["", "A cheaper arm that fails any bar does not ship (PASS_BARS.md). PENDING means the run "
          "cannot decide that bar yet, for example fewer than 3 scoreboard films.",
          "Thinking tokens are ESTIMATE unless marked MEASURED: the API reports output_tokens "
          "with thinking included and no separate thinking count."]
    if run.get("refused"):
        L.append(f"Spend guard refused {run['refused']} call(s); the run stopped there. Every response "
                 "already paid for is in raw/ and the ledger.")
    for n in run.get("partial") or []:
        a = run["arms"][n]
        L.append(f"{n} ran {a['windows_run']} of {a['windows_planned']} windows before the cap; "
                 "its unrun windows count as missing, so read its numbers as incomplete.")
    if run.get("not_run"):
        L.append("Not run: " + ", ".join(run["not_run"]) + ".")
    return "\n".join(L) + "\n"


# ── CLI ──────────────────────────────────────────────────────────────────────
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m backend.evals.film_model_eval.harness",
                                 description="CoachLenz film model eval. Dry run by default.")
    ap.add_argument("--manifest")
    ap.add_argument("--gold")
    ap.add_argument("--config")
    ap.add_argument("--store", help="recorded-response JSONL (dry run)")
    ap.add_argument("--out", default="eval_runs", help="parent folder for run folders")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", default=True)
    g.add_argument("--live", action="store_true")
    bg = ap.add_mutually_exclusive_group()
    bg.add_argument("--batch", action="store_true", default=None,
                    help="live only: submit through Message Batches (the matrix config already turns this on)")
    bg.add_argument("--no-batch", dest="batch", action="store_false",
                    help="live only: send one call at a time even if the config says batch: true")
    ap.add_argument("--max-usd", type=float, help="live only: hard cap for this run")
    ap.add_argument("--batch-chunk", type=int, default=50,
                    help="live --batch: requests per submitted batch (the cap is checked per chunk)")
    ap.add_argument("--key-env", default=DEFAULT_KEY_ENV, help="name of the env var that holds the key")
    ap.add_argument("--ledger", help="ledger CSV to append to (default: <out>/ledger.csv)")
    ap.add_argument("--org-id", default="")
    ap.add_argument("--org-name", default="")
    ap.add_argument("--films", type=int, default=1, help="scoreboard films covered so far (for the 3-film bar)")
    ap.add_argument("--plan", action="store_true",
                    help="print calls and worst-case dollars per arm and exit (no network)")
    ap.add_argument("--synth", metavar="DIR", help="write synthetic fixtures to DIR and dry-run them")
    ap.add_argument("--synth-sport", choices=("basketball", "football", "flag_football"), default="basketball",
                    help="which synthetic fixture --synth writes (football adds the jersey stage)")
    args = ap.parse_args(argv)

    if args.synth:
        if args.synth_sport == "basketball":
            from .synth import make_fixture
            fx = make_fixture(args.synth)
        else:
            from .synth_fb import make_fixture as make_fb
            fx = make_fb(args.synth, flag=args.synth_sport == "flag_football")
        os.environ.setdefault(FRAMES_ENV, fx["frames_dir"])
        args.manifest, args.gold, args.config, args.store = fx["manifest"], fx["gold"], fx["config"], fx["store"]
        args.live = False
    if not (args.manifest and args.gold and args.config):
        ap.error("--manifest, --gold and --config are required (or --synth DIR)")

    mode = "live" if args.live else "dry-run"
    if args.batch is not None and mode != "live":
        ap.error("--batch and --no-batch are live options")
    guard = api_key = None
    if mode == "live":
        if os.environ.get(ALLOW_ENV) != "1":
            print(f"refused: live mode needs {ALLOW_ENV}=1", file=sys.stderr)
            return 2
        if args.max_usd is None:
            print("refused: live mode needs --max-usd", file=sys.stderr)
            return 2
        guard = SpendGuard(args.max_usd)
        api_key = os.environ.get(args.key_env)
        if not api_key:
            print(f"refused: env var {args.key_env} is empty", file=sys.stderr)
            return 2

    cfg = load_config(args.config)
    # The matrix config says batch: true, so a live matrix run batches unless
    # --no-batch is given (review note: keep --batch the default, never drop it).
    batch = mode == "live" and (args.batch if args.batch is not None else bool(cfg.get("batch")))
    man = load_manifest(args.manifest, verify=(mode == "live") or bool(os.environ.get(FRAMES_ENV)))
    gold = goldmod.load_gold(args.gold)
    if args.plan:
        rows = plan_report(cfg, man, gold["sport"])
        for r in rows:
            print(json.dumps(r))
        print(json.dumps({"worst_case_live_usd": round(sum(r["worst_case_live_usd"] for r in rows), 2),
                          "worst_case_batch_usd": round(sum(r["worst_case_batch_usd"] for r in rows), 2)}))
        return 0
    if gold["sport"] != cfg.get("sport", gold["sport"]):
        raise HarnessError("config sport and gold sport differ")
    tol = float(cfg.get("tolerance_sec", metrics.DEFAULT_TOL_SEC))
    store = RecordedStore(args.store) if mode == "dry-run" else None
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = os.path.join(args.out, f"{cfg.get('run_name', 'run')}-{stamp}")
    os.makedirs(run_dir, exist_ok=True)
    ledger = args.ledger or os.path.join(args.out, "ledger.csv")

    results, refused, partial = {}, 0, []
    for arm in cfg["arms"]:
        res = run_arm(
            arm, man, sport=gold["sport"], mode=mode, store=store,
            raw_dir=os.path.join(run_dir, "raw", arm["name"]), guard=guard, api_key=api_key,
            key_env=args.key_env, ledger=ledger if mode == "live" else None, batch=batch,
            org_id=args.org_id, org_name=args.org_name, batch_chunk=args.batch_chunk)
        if res["windows_run"] or not res["stopped_by_cap"] or mode != "live":
            results[arm["name"]] = res          # a part-run arm is kept and scored (D1)
        if res["stopped_by_cap"]:
            print(res["stopped_by_cap"], file=sys.stderr)
            refused = guard.refused if guard else 1
            if res["windows_run"]:
                partial.append(arm["name"])
            break

    base_name = next((a["name"] for a in cfg["arms"] if a.get("baseline")), cfg["arms"][0]["name"])
    scored = {n: score_arm(r, gold, man, tol) for n, r in results.items()}
    run = {"run_name": cfg.get("run_name", "run"), "mode": mode, "batch": batch,
           "film_id": gold["film_id"], "sport": gold["sport"], "tolerance_sec": tol,
           "baseline": base_name, "refused": refused, "partial": partial,
           "not_run": [a["name"] for a in cfg["arms"] if a["name"] not in results],
           "cost_label": "MEASURED (live usage)" if mode == "live" else "DRY-RUN (recorded usage, not a forecast)",
           "arms": {}}
    arm_cfg = {a["name"]: a for a in cfg["arms"]}
    for n, m in scored.items():
        ref = arm_cfg[n].get("compare_to") or base_name     # bar 18: same-model verbose arm
        if ref in scored:
            br, ar = results[ref], results[n]
            if "detect" not in ar["stages"] or "detect" not in br["stages"]:
                sc = None
            elif gold["sport"] == "basketball":
                sc = metrics.event_scoring_changed(br["rows"], ar["rows"], tol=tol)
            else:
                sc = _football_scoring_changed(br["rows"], ar["rows"], tol)
            b_reads = br["timeline_reads"] or br["detect_reads"]
            a_reads = ar["timeline_reads"] or ar["detect_reads"]
            sbc = metrics.scoring_plays_changed(b_reads, a_reads, tol=tol) if (b_reads and a_reads) else None
            bars = pass_bars(m, scored[ref], gold["sport"], scoring_changed=sc,
                             sb_scoring_changed=sbc, films=args.films)
            if ref != base_name:
                for b in bars:
                    b["bar"] += f" (vs {ref})"
        else:
            bars = []
        if any(st.get("compact_json") for st in arm_cfg[n]["stages"].values()):
            bars += compact_bars(results[n]["calls"])
        v = "BASELINE" if n == base_name else verdict(bars)
        if n in partial:
            v += " INCOMPLETE (spend cap)"
        run["arms"][n] = {"metrics": m, "bars": bars, "verdict": v,
                          "windows_run": results[n].get("windows_run"),
                          "windows_planned": results[n].get("windows_planned")}

    with open(os.path.join(run_dir, "calls.jsonl"), "w") as fh:
        for r in results.values():
            for c in r["calls"]:
                fh.write(json.dumps(c) + "\n")
    with open(os.path.join(run_dir, "metrics.json"), "w") as fh:
        json.dump({n: {k: v for k, v in a.items()} for n, a in run["arms"].items()}, fh, indent=1)
    with open(os.path.join(run_dir, "cost.json"), "w") as fh:
        json.dump({"label": run["cost_label"],
                   "arms": {n: {"usd_total": a["metrics"]["usd_total"], "usd_by_stage": a["metrics"]["usd_by_stage"]}
                            for n, a in run["arms"].items()},
                   "spent_live_usd": round(guard.spent, 6) if guard else 0.0,
                   "max_usd": guard.max_usd if guard else None,
                   "prices_from": pricing.DOCS_PRICING_URL, "prices_read": pricing.DOCS_READ_DATE}, fh, indent=1)
    with open(os.path.join(run_dir, "scorecard.md"), "w") as fh:
        fh.write(scorecard_md(run))
    print(run_dir)
    return 0 if not refused else 3


if __name__ == "__main__":
    raise SystemExit(main())
