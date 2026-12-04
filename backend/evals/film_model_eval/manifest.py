"""Build a frame manifest from frames already on disk (no video, no network).

    python -m backend.evals.film_model_eval.manifest \\
        --root "$CL_EVAL_FRAMES_DIR" --frames "game1/det/*.jpg" --t-step 2.0 \\
        --crops "{stem}_bug*.jpg" --film-id game1 --sport basketball --out game1.json

Run it once per frame list. ``--key timeline_frames`` adds a second list (the
scoreboard sampler's frames) to an existing manifest with ``--append``. Paths
are stored relative to the root, with a sha256 for every frame and crop, so a
run proves which frames it used. Width and height are read with Pillow when it
is installed (it is pinned in backend/requirements.txt); without it they are
left out and the spend guard prices those images at the largest high-res size.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
from typing import Optional


def _sha(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _size(path: str) -> tuple[Optional[int], Optional[int]]:
    try:
        from PIL import Image  # lazy
    except ImportError:
        return None, None
    with Image.open(path) as im:
        return im.size


def _item(root: str, path: str) -> dict:
    w, hgt = _size(path)
    out = {"path": os.path.relpath(path, root).replace(os.sep, "/"), "sha256": _sha(path)}
    if w:
        out["width"], out["height"] = w, hgt
    return out


def build(root: str, frames_glob: str, *, t_step: float, t0: float = 0.0,
          crop_patterns: Optional[dict] = None) -> list[dict]:
    """Frames sorted by name, ``t_sec = t0 + i * t_step``. ``crop_patterns`` maps a
    manifest key (``crops``, ``crops_hires``) to a pattern with ``{stem}``."""
    paths = sorted(glob.glob(os.path.join(root, frames_glob)))
    if not paths:
        raise SystemExit(f"no frames match {frames_glob!r} under the root")
    out = []
    for i, p in enumerate(paths):
        f = {**_item(root, p), "t_sec": round(t0 + i * t_step, 3)}
        stem = os.path.splitext(os.path.basename(p))[0]
        for key, pat in (crop_patterns or {}).items():
            f[key] = [_item(root, c) for c in sorted(glob.glob(os.path.join(os.path.dirname(p),
                                                                            pat.format(stem=stem))))]
        out.append(f)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m backend.evals.film_model_eval.manifest")
    ap.add_argument("--root", required=True, help="the folder CL_EVAL_FRAMES_DIR will point at")
    ap.add_argument("--frames", required=True, help="glob under --root, sorted by name")
    ap.add_argument("--t-step", type=float, required=True, help="seconds between frames")
    ap.add_argument("--t0", type=float, default=0.0)
    ap.add_argument("--crops", help="pattern for score-bug crops beside each frame, with {stem}")
    ap.add_argument("--crops-hires", help="pattern for a second, larger crop set, with {stem}")
    ap.add_argument("--key", default="frames", help="manifest list to write (frames or timeline_frames)")
    ap.add_argument("--film-id")
    ap.add_argument("--sport", choices=("basketball", "football"))
    ap.add_argument("--duration-sec", type=float)
    ap.add_argument("--out", required=True)
    ap.add_argument("--append", action="store_true", help="add this list to an existing manifest")
    args = ap.parse_args(argv)

    crops = {k: v for k, v in (("crops", args.crops), ("crops_hires", args.crops_hires)) if v}
    frames = build(args.root, args.frames, t_step=args.t_step, t0=args.t0, crop_patterns=crops)
    man = {}
    if args.append:
        with open(args.out, encoding="utf-8") as fh:
            man = json.load(fh)
    man.setdefault("frames_dir_env", "CL_EVAL_FRAMES_DIR")
    for k, v in (("film_id", args.film_id), ("sport", args.sport), ("duration_sec", args.duration_sec)):
        if v is not None:
            man[k] = v
    man[args.key] = frames
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(man, fh, indent=1)
    n_crops = sum(len(f.get(k) or []) for f in frames for k in crops)
    print(f"{args.out}: {args.key} = {len(frames)} frames, {n_crops} crops")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
