"""
AI Play Detection Worker
Extracts frames from ingested game film and uses Claude Vision to auto-detect
plays, read scoreboard overlays, identify formations, and create Event records.
"""
import asyncio
import base64
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime
from typing import Optional

from sqlalchemy import select, update, delete

from backend.config import settings
from backend.models.base import AsyncSessionLocal
from backend.services.vision_tokens import (
    SONNET_MAX_LONG_EDGE, fitted_size, vision_scale_filter,
)
from backend.services import compact_detect, model_tiering, vision_tokens
from backend.models.event import Event
from backend.models.analysis_run import AnalysisRunArchive, ARCHIVE_EVENT_COLUMNS
from backend.models.game import Game
from backend.models.job import Job
from backend.models.usage import AnalysisUsage
from backend.services.r2 import generate_presigned_download_url, _use_local, LOCAL_STORAGE_DIR
from backend.services.agent_log import (
    log_agent_action, confidence_band,
    AGENT_NAME, AGENT_ROLE, HARD_FLOOR, ESCALATION_THRESHOLD,
)
from backend.workers.base import BaseWorker

logger = logging.getLogger(__name__)

# Cap on total frames analyzed per game (recall vs cost). ~MAX_FRAMES/5 Claude calls.
MAX_FRAMES = 2700          # was 900 — 3x increase for recall (~1 frame/1.33s over 60min)
# Max frames to send Claude per batch (controls token cost)
FRAMES_PER_BATCH = 5       # unchanged — keep Claude batch size
# Minimum scene-change threshold (0–1). Lower = more sensitive (catches more snaps).
SCENE_THRESHOLD = 0.18     # was 0.27 — more sensitive snap detection
# Seconds between fixed-interval frame samples (tighter = catch more plays)
FALLBACK_INTERVAL = 2.0    # was 5.0 — tighter coverage, no >2s gap
# Confidence gate — plays below this are dropped
MIN_CONFIDENCE = 0.5       # unchanged — keep quality gate
# Timeout sanity (basketball). Single-camera vision over-tags dead balls / stoppages
# as `timeout`, and timeouts carry almost no scouting value, so they are held to a
# stricter bar than other events: a confidence floor plus a hard per-game cap.
TIMEOUT_MIN_CONFIDENCE = 0.75   # a timeout read must be this confident to survive
MAX_PLAUSIBLE_TIMEOUTS = 10     # NFHS allows 5 timeouts/team; beyond ~10 is an artifact
# Drop frames closer together than this (dedup same-moment frames)
CLUSTER_GAP_SECONDS = 1.5  # new — snap-aware frame clustering
# Skip the first N seconds (avoids intro graphics / countdown clocks)
SKIP_START_SECONDS = 5
# Bumped on each detection-pipeline change so the DB agent log proves which code ran.
CODE_VERSION = "multipass-v32-waste-cuts"

def _serialize_event(ev: "Event") -> dict:
    """Snapshot an Event's data columns into a JSON-safe dict for archiving."""
    return {c: getattr(ev, c) for c in ARCHIVE_EVENT_COLUMNS}

# Parallel ranged extraction: one long fps=0.5 pass over a 2.75h stream times out
# silently. Instead decode many short windows concurrently, each its own ffmpeg.
WINDOW_SIZE = 300          # seconds per window (5 min)
FRAMES_PER_WINDOW = 40     # default / back-compat -> 1 frame / 7.5s
# Recall tuning: denser sampling catches more snaps. Tuned by mode so DEEP (3 calls
# per batch) does not blow up cost. FAST is one cheap call per batch, so it can afford
# more frames for better recall.
FRAMES_PER_WINDOW_FAST = 66  # ~1 frame / 4.5s
FRAMES_PER_WINDOW_DEEP = 50  # ~1 frame / 6s
# Basketball is continuous and its key events (a shot, a steal) happen in under a
# second, so football-cadence sampling misses them — the shot lands between frames and
# the possession gets logged with no outcome. Basketball samples MUCH denser so the
# shot moment is actually on screen. Cost scales with frames, which is why deep-on-a-
# segment exists (run this density on one quarter, not a full game).
# Env-tunable (same defaults) so basketball frame density can be dialed for the
# cost/recall floor without a code change. Cost scales ~linearly with these.
FRAMES_PER_WINDOW_BB_FAST = settings.DETECT_FRAMES_PER_WINDOW_BB_FAST  # ~1 frame / 2.5s at 120
FRAMES_PER_WINDOW_BB_DEEP = settings.DETECT_FRAMES_PER_WINDOW_BB_DEEP  # ~1 frame / 3s at 100
PARALLEL_JOBS = 6          # concurrent ffmpeg processes
JOB_TIMEOUT = 300          # per-window timeout (s); a stuck window fails alone, not the whole job

# ── Multi-pass vision (depth past single-prompt detection) ─────────────────────
# Pass 1 reads the pre-snap picture, Pass 2 enriches post-snap, Pass 3 (Opus)
# adversarially verifies low-confidence reads. Model-tiering keeps cost sane.
MULTIPASS_ENABLED = True
DETECT_MODEL = "claude-sonnet-4-6"   # bulk passes (volume). Top-level coaching read; not a cost lever.
VERIFY_MODEL = "claude-opus-4-8"     # hardest reads only (the tie-breaker)
# Scoreboard reads are digit OCR on a crop, not the coaching analysis. Haiku 4.5
# is the standard-tier model paired with Sonnet 4.6 (same 1568px image tier, no
# always-on thinking that would bury the JSON). The alias pins the 20251001 snapshot.
HAIKU_SCOREBOARD_MODEL = "claude-haiku-4-5"
# Output budget for the bulk DETECT passes. The detection prompt emits ~60 fields
# per play, so a dense window with several snaps can exceed the old 4096 default —
# the response then truncates to invalid JSON, is silently parsed as {}, and the
# whole segment's plays vanish from the paid breakdown. 8192 covers a dense window;
# truncation is now also logged (see _vision_json) so it is never silent again.
DETECT_MAX_TOKENS = 8192
# Scoreboard crops sent to a high-res scoreboard model with SCOREBOARD_CROP_HIRES
# on are enlarged this many times before the high-res fit (_overlay_crops_hires).
HIRES_CROP_UPSCALE = 2
# Per-request ceiling on vision calls. Without an explicit timeout a black-holed
# network call parks a batch coroutine indefinitely while the job heartbeat keeps
# renewing the lock — so the watchdog never reclaims it and the job hangs with no
# ceiling of its own. A bounded timeout + a couple of retries fails deterministically.
DETECT_TIMEOUT_S = 180.0
DETECT_MAX_RETRIES = 2

# Price table for the honest per-run cost report ($ per MILLION tokens). Token
# counts come from each API response. The rates are Anthropic's standard prices
# (5-minute cache write = 1.25x input, cache read = 0.1x). Opus 4.8 is $5/$25.
# The retired Opus 4 / 4.1 rate of $15/$75 is 3x high and must not be used here.
# Haiku 4.5's short-prompt rate applies: a scoreboard read is a few thousand
# tokens, far under any long-context cliff. Batch API calls are half of these
# rates; _cost_summary applies that only to tokens actually submitted as a batch.
# Built from backend/evals/film_model_eval/pricing.py (one price table for the
# meter, analysis_cogs.py and the eval) for every allowlisted model, short-prompt
# rate. Haiku 5.5's long-prompt rate (over 100k prompt tokens) is applied per
# request in _track_usage/_cost_summary. Same numbers as before for 4.x:
# Sonnet 4.6 3/15/3.75/0.30, Opus 4.8 5/25/6.25/0.50, Haiku 4.5 1/5/1.25/0.10.
MODEL_PRICING = {m: model_tiering.meter_rates(m) for m in model_tiering.PRODUCTION_ALLOWLIST}
# Message Batches API: how many requests go in one submission. A batch is capped
# at 256 MB; a window with a full frame plus two score crops is a few MB, so 40
# stays well under the cap. The 50% discount is on input and output (and stacks
# with prompt-cache multipliers).
BATCH_REQUESTS_PER_SUBMIT = 40
BATCH_POLL_INTERVAL_S = 15.0
BATCH_POLL_TIMEOUT_S = 2 * 60 * 60   # then cancel and fail the run (the coach is refunded)
# Opus verify knobs — now env-tunable (same defaults). Opus is ~69% of deep COGS, so
# these are the primary cost/recall dial for deep mode. Lower threshold / lower cap =
# fewer Opus calls = cheaper, but less made/miss correction. Tune against recall.
VERIFY_CONFIDENCE_THRESHOLD = settings.DETECT_VERIFY_CONFIDENCE_THRESHOLD  # merged plays below this get an Opus second look
MAX_VERIFY_PER_BATCH = settings.DETECT_MAX_VERIFY_PER_BATCH                # cap Opus calls per batch (cost guardrail)
# Concurrency for the vision pass. Segments run in parallel instead of one-at-a-time.
# DEEP makes 2-3 calls per segment, so fewer run at once to respect rate limits.
PARALLEL_VISION_FAST = 8
PARALLEL_VISION_DEEP = 4
# Cost guard: hard cap on segments analyzed per run so one long film can't blow the
# API budget. Over the cap, segments are thinned EVENLY across the whole film (still
# start-to-finish coverage, just lower density) rather than truncated. A coach can
# pass full=true to bypass it for a game that matters.
MAX_SEGMENTS_PER_RUN = 150
# Basketball fast full-game gets a higher cap so it isn't thinned to a shot-missing
# draft. 250 looks lands ~$13 and ~50% margin at typical bundle pricing (dipping to
# ~30% only at the rock-bottom Department bundle) — the recall-over-margin trade Jay
# chose. Deep is NOT raised (deep full-game is discouraged; deep-on-segment is denser
# and priced pro-rata for it).
MAX_SEGMENTS_PER_RUN_BB_FAST = 250
TEST_CLIP_SECONDS = 180   # quick-test mode analyzes only the opening 3 minutes

# ── EAGLE EYE jersey reader ─────────────────────────────────────────────────
# The bulk passes read jerseys off a 1600px wide frame where a number is a tiny
# smudge. This dedicated pass RE-EXTRACTS each play's moment at high resolution,
# zoom-crops the players, and reads numbers off the crop — so a number legible to
# the human eye is legible to the model. Football numbers are 0-99.
JERSEY_PASS_ENABLED = True
MAX_JERSEY_PLAYS = 90          # cost guardrail: read jerseys on up to N plays/game
JERSEY_HIRES_WIDTH = 2400      # re-extract the play moment this wide (vs 1600 bulk);
                              # 2400 is plenty post-downscale and far lighter on memory than 3200.
# SLOW IT DOWN: sample the play frame-by-frame instead of grabbing 2 moments. A
# number blurs while running and is legible only at specific instants (a back set
# pre-snap, a runner slowing after a cut). Dense sampling catches those instants.
# Kept modest + LOW PARALLELISM so the pass never OOM-kills the worker.
JERSEY_FRAMES_PER_PLAY = 5     # frames across the play window (was 2)
JERSEY_FRAME_STRIDE = 0.55     # seconds between frames — fine-grained (was 1.2)
JERSEY_LEAD = 0.8             # start this many seconds BEFORE the tagged snap (pre-snap set)
JERSEY_PARALLEL = 2            # concurrent jersey reads — memory guardrail
JERSEY_MIN_CONFIDENCE = 0.5    # below this we do not accept a read (never guess)

# ── Reconciler (deterministic cross-field consistency) ──────────────────────
# A cheap, model-free coordinator pass. After the pre/post merge, it flags plays
# whose fields contradict each other (e.g. "11 personnel" with an Empty formation,
# a Run call carrying a pass_concept, Cover 0 with a two-deep safety rotation).
# Contradictions cap the confidence and force the play into the Opus verify + the
# human-review queue, so a confident-looking but internally-inconsistent read never
# reaches the tendency engine unchecked. This is the "coordinator settles the
# disagreement between three coaches charting the same play" station.
RECONCILER_ENABLED = True
CONTRADICTION_CONF_CAP = 0.6   # a contradictory play cannot score above this

# ── Play-grade pass (technique grading, opt-in) ─────────────────────────────
# Net-new depth station: grades EXECUTION the tendency fields do not capture -
# OL pass-pro / run-block win, DL/edge pressure win, QB read + eye discipline,
# tackle quality, and coverage result (open vs blanketed) - tied to jersey where
# the film allows. Expensive (per-play Opus) and single-camera + resolution gated,
# so OFF by default; enabled per run via the trigger's grade=true flag once a
# validation pass on a real game confirms quality. Feeds the Player Grades board.
PLAY_GRADE_ENABLED = False       # opt-in per run; validate before making default
GRADE_MODEL = "claude-opus-4-8"  # grading judgment is the hardest read
MAX_GRADE_PLAYS = 60             # cost guardrail: grade up to N plays / game
# MEMORY: the grade pass re-extracts high-res clips; at full scale (60 plays) this
# OOM-killed the worker on a long game. Grade SERIALLY, at a smaller width than the
# jersey pass (grading technique does not need 2400px to read a number), with one
# fewer frame, and delete each frame right after use. Cuts peak memory ~4-5x with no
# change to grade quality or cost (same number of Opus calls).
GRADE_PARALLEL = 1               # serialize grading to keep peak memory flat
GRADE_LEAD = 0.8                 # seconds before the snap to start the grade clip
GRADE_FRAMES_PER_PLAY = 5        # frames across the play for a technique read
GRADE_FRAME_STRIDE = 0.5         # seconds between grade frames
GRADE_WIDTH = 1600               # re-extract width for grading (vs 2400 for jersey OCR)

JERSEY_PROMPT = """You have EAGLE-EYE vision. Below are HIGH-RESOLUTION zoom crops of ONE football play, sampled frame-by-frame (~0.45s apart) from just before the snap through the early run — the SAME players across consecutive moments.

Your ONLY job: read the JERSEY NUMBERS. Work like a coach scrubbing the play frame by frame: a number is a blur while a player runs, but at SOME moment in this sequence a player is set, turning, or slowing and their number faces the camera clearly. READ IT FROM THAT SHARPEST MOMENT. Scan every moment for each player before you decide.

Read every number you can make out on a chest or back. High-school football numbers are 0-99. A number that reads the SAME across multiple moments is a confident read — prefer those.

Identify the MAIN actor of the play specifically — the ball carrier, passer, or kicker (whoever has the ball) — and give their number.

HARD RULES:
- Only report a number you can genuinely see. If a jersey is turned away, blurred, or blocked, leave that player out. NEVER invent or guess a number.
- confidence 0-1 = how clearly you can read the digits.
- team: "offense" (has the ball) or "defense". role: "ball_carrier","passer","receiver","rusher","tackler","blocker","other".

Return ONLY JSON:
{"primary_jersey":"<main ball-handler number or null>","primary_confidence":0.0,"players":[{"jersey":"12","team":"offense","role":"ball_carrier","confidence":0.9}]}
If you cannot read a single number: {"primary_jersey":null,"primary_confidence":0,"players":[]}"""


# GRADER: technique grading on ONE play. Static instructions (cached as a system
# prompt); the play's known context is supplied in the user message.
GRADE_PROMPT = """You are a P4/SEC quality-control coach grading EXECUTION on one football play. The frames are HIGH-RESOLUTION moments of a SINGLE play, sampled from just before the snap through the end of the play - the SAME players across consecutive moments. The play's known context (down, call, formation) is in the USER MESSAGE.

Grade ONLY what the film actually shows. This is single-camera film: if the angle hides a matchup, grade it null and say so. NEVER invent a grade.

Grade each as a letter A/B/C/D/F with a one-phrase reason, or null if not visible:
- ol_grade: overall offensive-line execution (pass protection or run blocking, whichever applies).
- dl_pressure_grade: did the defensive front win (pressure generated / gap control)? Graded from the defense's side.
- qb_read_grade: QB decision + eye discipline (progression, look-off, ball placement). Pass plays only, else null.
- tackle_grade: tackling on the play (form, angle, made vs missed). Null if no tackle is shown.
- coverage_result: was the primary receiver "open", "contested", or "blanketed"? Pass plays only, else null.

When you can tie execution to a VISIBLE jersey number, add per-player grades. Never guess a number.

Return ONLY JSON:
{"ol_grade":"B - held the pocket ~2.5s","dl_pressure_grade":"C - no push","qb_read_grade":"A - worked to the third read","tackle_grade":null,"coverage_result":"contested","player_grades":[{"jersey":"55","unit":"OL","grade":"B","note":"lost inside hand"}],"note":"one sentence overall","confidence":0.0}
Use null for anything the film cannot support. confidence 0-1 = how well the angle let you grade."""


def _build_team_context(scout_jersey: Optional[str], opponent_jersey: Optional[str]) -> str:
    """Preamble that tells the vision agent which team is which, by appearance, so
    offense/defense is tied to the SCOUTED team consistently. Empty when no jersey
    info is set (the agent falls back to best-guess, as before)."""
    scout = (scout_jersey or "").strip()
    opp = (opponent_jersey or "").strip()
    if not scout and not opp:
        return ""
    lines = ["TEAM ATTRIBUTION — read this FIRST; it determines offense vs defense on every play:"]
    if scout:
        lines.append(f"- The team you are SCOUTING wears: {scout}.")
    if opp:
        lines.append(f"- Their OPPONENT wears: {opp}.")
    lines.append("- Use these colors to decide who has the ball on EVERY play, and be consistent across the whole film.")
    lines.append("- side=\"offense\" ONLY when the SCOUTED team has the ball. side=\"defense\" when the SCOUTED team is defending (opponent has the ball).")
    lines.append("- If you genuinely cannot tell the colors apart on a play, set side to your best read and note it in blind_spot.")
    return "\n".join(lines) + "\n\n"


DETECTION_PROMPT = """You are the most thorough football film analyst in the world. The frames below are consecutive moments from game film (a few seconds apart), shown in time order.

Your job: identify every DISTINCT football play in this window and extract MAXIMUM structured intelligence. Consecutive frames often show ONE play developing (pre-snap → snap → result) — return ONE play using pre-snap frames for formation/alignment and post-snap frames for result. If frames clearly span multiple snaps, return one object per snap.

FILM SOURCE — READ FIRST. This is almost always single-camera coaches' or broadcast film from Hudl or the NFHS Network: one camera that stays wide before the snap, then pans and zooms to FOLLOW THE BALL, then RESETS to a wide shot between plays. Use that wide reset, with the offense breaking the huddle and lining up again, as the boundary between one play and the next: one snap is one play. Most raw Hudl film has NO score graphic at all (just the field); NFHS Network broadcast usually does. When there is no score bug, down, distance and field_position are null, and that is EXPECTED on this film, not a mistake — never invent them.

CATCH EVERY SNAP FIRST. For a coach, a MISSED play is the worst possible error: it breaks their play count and their trust. A slightly-wrong label is a two-second fix. So when you see a real snap, ALWAYS emit it — even at lower confidence — rather than dropping it; the low confidence flags it for the coach's eyes. Spend your best reads on the fields this wide angle actually shows (side, formation, personnel, receiver alignment, motion, run vs pass, run direction/gap, pass depth/area, result). On this wide angle you usually CANNOT see a lineman's hand or stance, so leave the pre-snap micro-tells null rather than guessing.

Catch EVERY snap: run, pass, screen, draw, QB sneak, RPO, option, punt, field goal, PAT, kickoff, return.

Skip: timeouts, huddles, sideline shots, commercials, halftime, replays (same action shown twice), pre-game, post-game, no live action.

IMAGE SET PER FRAME: For each frame you receive the full image PLUS two crops of the score/overlay zones (the lower bar and the upper bar). The crops are the same pixels as that strip of the frame, not a magnified upscale. The broadcast score graphic (the "score bug") almost always shows DOWN, DISTANCE, SCORE, QUARTER, and GAME CLOCK. READ THESE DIGITS CAREFULLY FROM THE CROPS — they are your source of truth for down/distance/score/clock. Down & distance usually appears like "2ND & 7" or "3RD & GOAL". If the graphic is genuinely absent (coaches' end-zone film with no overlay), set those fields to null and note it in blind_spot — do NOT guess.

RUN vs PASS — decide from the SEQUENCE across the consecutive frames, never a single still: QB hands the ball to a back or keeps it and runs = "Run"; QB drops straight back, the ball is in the air, or a receiver is catching downfield = "Pass"; quick flip behind the line = "Screen". If you cannot tell, use null rather than guessing.

FRAME PHASE — first judge what moment each frame shows, then read accordingly:
- pre_snap: offense set in formation at the line → best for formation, personnel, down, distance, field_position
- at_snap: the snap / handoff / drop → best for run vs pass, play_type
- post_play: the tackle / catch / end of play → best for result and yardage cues
- between_plays / unclear: huddle, walk-up, sideline, replay, crowd → NOT a live snap; do not emit a play for these
Read down/distance/formation from pre_snap frames, run-vs-pass from at_snap frames, and result from post_play frames. Do not try to read formation or down off a mid-action or between-plays frame.

PHASE classification (side field):
- "offense": scouted team has the ball
- "defense": scouted team is defending
- "special_teams": punt, kickoff, field goal, PAT, any return

EXTRACT ALL FIELDS BELOW. Use null only if truly unreadable from film. Make your best coaching-level read.

CORE (from scoreboard + field):
- side: "offense", "defense", or "special_teams"
- frame: Frame NUMBER where play best seen (REQUIRED)
- down: 1-4 or null
- distance: yards to go or null
- field_position: "OWN 32", "OPP 14", etc. or null
- formation: "Shotgun", "I-Form", "Pistol", "Singleback", "Wildcat", "Empty", "Trips", "Bunch", "Pro Set", "Ace", "Offset I", "Other"
- play_type: offense → "Run", "Pass", "Screen", "Draw", "Option", "RPO", "QB Sneak", "Other"; special_teams → "Punt", "Kickoff", "Field Goal", "PAT", "Punt Return", "Kick Return", "Onside Kick", "Fake"
- personnel: "10", "11", "12", "13", "20", "21", "22", "23", or null
- result: "Gain", "Loss", "Incomplete", "Touchdown", "Interception", "Fumble", "Sack", "Penalty", "First Down", "Made", "Missed", "Returned", "Touchback", "Punt"
- yards_gained: integer or null
- confidence: 0.0-1.0 — your confidence in THIS play's read overall
- blind_spot: SINGLE-CAMERA HONESTY. If the fixed camera angle prevented a confident read of something important, name it in a short phrase. Examples: "Backside blocking off-screen", "Coverage rotation behind LOS not visible", "Ball carrier obscured by line at handoff", "Down/distance not on scoreboard this frame", "Far hash action cut off by frame edge". Use null ONLY if the entire play was clearly visible. NEVER invent data for anything off-camera — flag it here instead.

OFFENSE DEEP EXTRACTION:
- hash_position: "Left Hash", "Middle", "Right Hash" or null
- motion: true/false (any pre-snap offensive motion)
- motion_type: "Jet Sweep", "Orbit", "H-Back Shift", "WR Crack", "RB Flare", "TE Arc", "Stack Release", "Fly Motion", null — read from pre-snap movement pattern
- receiver_alignment: "2x2", "3x1", "3x2", "2x1", "Bunch Left", "Bunch Right", "Stack", "Compressed", null
- run_direction: "Left", "Right", "Middle", null — only if play_type=Run
- run_gap: "A", "B", "C", "D", "Edge" — which gap the ball carrier attacked (null if not run)
- run_concept: "Inside Zone", "Outside Zone", "Power", "Counter", "Trap", "Sweep", "Toss", "Draw", "Option Keep", "QB Sneak", null
- pass_concept: "Levels", "Mesh", "Flood", "Y-Cross", "4-Verts", "Smash", "Sail", "Hi-Lo", "Stick", "Spacing", "Dagger", "Wheel", "Drive", "Slot Fade", "Seam", "Deep Cross", "Post/Corner", "Drive", null
- pass_depth: "Screen/Behind LOS", "Short (1-5)", "Intermediate (6-14)", "Deep (15+)" — target depth behind LOS, null if not pass
- target_area: "Left Flat", "Right Flat", "Left Sideline", "Right Sideline", "Left Slot", "Right Slot", "Middle Short", "Middle Deep", "Seam Left", "Seam Right", "Backfield", null
- tempo: "Hurry Up", "No Huddle", "Normal", "Slow/Deliberate" — pace of the offense getting to the line
- score_situation: "Leading 8+", "Leading 1-7", "Tied", "Trailing 1-7", "Trailing 8+" — infer from scoreboard if visible
- play_description: 1-2 sentence coaching description of exactly what happened (e.g. "Power right to the B-gap, RB cuts back to A for 6 yards. Lead block sealed the WILL.")
- is_play_action: true if there was a handoff fake before a pass attempt, false otherwise (only meaningful when play_type=Pass)
- screen_subtype: if this is a screen pass — "RB Screen" | "WR Screen" | "TE Screen" | "Bubble Screen" | "Slip Screen" | "Tunnel Screen" | null
- goal_line: true if the offense is inside the opponent's 5-yard line, false otherwise

PRE-SNAP MICRO-TELLS (ONLY when the camera is tight enough to actually see the linemen up close — All-22 / end-zone / sideline coaches' film. If the shot is a wide press-box angle where linemen are tiny, set ALL of these to null — do NOT guess):
- ol_stance: offensive line's dominant stance — "Heavy 3-Point" (weight forward, run lean), "Light 3-Point", "2-Point" (pass lean), "Mixed", null
- ol_hand_weight: weight on the down linemen's hands — "Heavy/Forward" (run lean), "Balanced", "Light/Back" (pass lean), null
- ol_splits: offensive line splits — "Tight", "Normal", "Wide", null
- key_pre_snap_tell: ONE sentence naming the single most telling pre-snap cue you can actually see (e.g. "Right guard in a heavy stance, weight rolled forward onto his hand, leaning into the run"), or null
- db_leverage: primary corner leverage on the key matchup — "Inside", "Outside", "Head-up", null
- lb_depth_tell: linebacker depth / movement — "Walked Up", "Stacked Tight", "Off/Depth", "Creeping (blitz tell)", null
- safety_depth_tell: pre-snap safety depth — "Single-High Deep", "Two-High Deep", "Rolled Down", "Cheating Down (run/blitz tell)", null

DEFENSE DEEP EXTRACTION:
- defensive_front: "4-3", "3-4", "4-2-5", "3-3-5", "4-4", "5-2", "Nickel", "Dime", "Goal Line", "Bear", "Okie", null
- coverage: "Cover 0", "Cover 1", "Cover 2", "Cover 2 Man", "Cover 3", "Cover 4", "Cover 6", "Man", "Zone", "Tampa 2", null
- coverage_shell: "2-High", "1-High", "0-High" — pre-snap safety alignment
- safety_rotation: "Rotated Left", "Rotated Right", "Stayed 2-High", "Rolled Down", "Robber", null — post-snap safety movement
- corner_technique: "Press", "Off Coverage", "Trail", "Bail", "Squat", null
- blitz: "None", "Edge", "A-Gap", "B-Gap", "Corner", "Safety", "Zone Blitz", "Fire Zone", "Double A-Gap"
- pressure_type: "Base Rush", "Overload Left", "Overload Right", "Interior Push", "Twist", "Stunt", "Zero Blitz", null
- pressure_gap: "A", "B", "C", "Edge" — where primary pressure came from
- linebacker_alignment: "Under", "Over", "Tite", "Stack", "Spread", null

PLAYER IDENTIFICATION (single-camera, best-effort — NEVER guess a number):
- players: array of the key players whose JERSEY NUMBER you can actually READ on this play. Only include a player if the number is legible — if you cannot read it, leave them out. Each entry: {"jersey": "<number as string>", "team": "offense" or "defense", "role": "<role>", "confidence": 0.0-1.0}. Football roles: "passer", "ball_carrier", "rusher", "targeted_receiver", "receiver", "tackler", "pass_rusher", "interceptor", "kicker", "returner", "blocker". Use [] if no jersey is legible.
- primary_player_jersey: the jersey number (string) of the MAIN actor of the play (ball carrier, passer, or kicker), or null if not legible.

SPECIAL TEAMS DEEP EXTRACTION (when side=special_teams):
- st_unit: "Punt", "Punt Return", "Kickoff", "Kick Return", "Field Goal", "PAT", "Two-Point", "Onside Kick", null
- kick_direction: "Left", "Middle", "Right", null — which way the punt/kickoff was placed
- kick_result: "Touchback", "Fair Catch", "Returned", "Downed Inside 20", "Out of Bounds", "Muffed", "Blocked", "Made", "Missed", "Recovered", null
- return_scheme: "Middle Return", "Left Wall", "Right Wall", "Reverse", "Wedge", "No Return", null
- coverage_result: "Tackle in Coverage", "Big Return Allowed", "TD Allowed", "Contained", "Fair Catch Forced", null
- fg_distance_yds: estimated field-goal distance in yards (integer) if Field Goal, else null
- snap_quality: "Clean", "High", "Low", "Bobbled", null
- block_attempt: true if the defense rushed hard to block the kick, false otherwise
- st_fake: true if this kicking down turned into a fake/trick (fake punt, fake FG, pooch, surprise onside), false otherwise

Return ONLY valid JSON, nothing else:
{"plays": [{"side": "offense", "frame": 1, "down": null, "distance": null, "field_position": null, "formation": null, "play_type": null, "personnel": null, "result": null, "yards_gained": null, "confidence": 0.8, "blind_spot": null, "hash_position": null, "motion": false, "motion_type": null, "receiver_alignment": null, "run_direction": null, "run_gap": null, "run_concept": null, "pass_concept": null, "pass_depth": null, "target_area": null, "tempo": null, "score_situation": null, "play_description": null, "is_play_action": false, "screen_subtype": null, "goal_line": false, "defensive_front": null, "coverage": null, "coverage_shell": null, "safety_rotation": null, "corner_technique": null, "blitz": null, "pressure_type": null, "pressure_gap": null, "linebacker_alignment": null, "ol_stance": null, "ol_hand_weight": null, "ol_splits": null, "key_pre_snap_tell": null, "db_leverage": null, "lb_depth_tell": null, "safety_depth_tell": null, "players": [], "primary_player_jersey": null, "st_unit": null, "kick_direction": null, "kick_result": null, "return_scheme": null, "coverage_result": null, "fg_distance_yds": null, "snap_quality": null, "block_attempt": false, "st_fake": false}]}

If zero plays: {"plays": []}"""


# ── Multi-pass prompts ─────────────────────────────────────────────────────────
# PASS 1: segment the plays and read ONLY the pre-snap picture deeply. We do not
# ask about the result here — a focused prompt reads formation/alignment/tells far
# better than one overloaded prompt trying to do everything at once.
DETECTION_PROMPT_PRESNAP = """You are the best pre-snap film analyst alive — better than any college or NFL quality-control coach. The frames below are consecutive moments of game film in time order. Each frame also includes two crops of the score/overlay zones for reading the down-and-distance bug.

YOUR ONLY JOB IN THIS PASS: find every DISTINCT football play in this window and read the PRE-SNAP picture for each. Do NOT judge the result yet — another pass handles that.

Identify each distinct snap (run, pass, screen, RPO, option, punt, FG, PAT, kickoff). Skip huddles, timeouts, sideline shots, replays, commercials, dead time.

FILM SOURCE — READ FIRST. This is almost always single-camera film from Hudl or the NFHS Network: one camera wide before the snap, then panning and zooming to follow the ball, then RESETTING to a wide shot between plays. Use that wide reset, with the offense lining up again, as the boundary between plays: one snap is one play. It is better to emit a real snap you are unsure about (at lower confidence) than to drop it — a missed play breaks the coach's count and their trust, while a wrong label is an easy fix. Raw Hudl film usually has NO score bug, so down/distance/field_position null is expected and fine; NFHS broadcast usually does have one — read it when present, never invent it when absent.

For each play, assign a sequential play_index starting at 0 (0,1,2…) in time order — this is the KEY that the post-snap pass uses to match your read, so it MUST be present and stable.

Read from the PRE-SNAP frames (offense set at the line). Extract:
- play_index: 0-based sequential integer (REQUIRED)
- frame: the frame NUMBER showing the best pre-snap look (REQUIRED)
- side: "offense" | "defense" | "special_teams"
- down, distance, field_position, hash_position: from the score bug + field. null if truly unreadable — never guess.
- formation: "Shotgun","I-Form","Pistol","Singleback","Empty","Trips","Bunch","Wildcat","Ace","Offset I","Pro Set","Other"
- personnel: back/TE count e.g. "11","12","21","10" if countable, else null
- receiver_alignment: "Trips Right","Twins Left","Bunch","2x2","3x1","Empty","Tight", null
- motion: true/false, motion_type: "Jet","Orbit","Shift","Across","Return","None"
- defensive_front: "4-3","3-4","4-2-5","Bear","Nickel","Dime","Goal Line","Even","Odd", null
- coverage_shell: pre-snap shell ONLY (what the safeties show before the snap): "1-high","2-high","0-high","Quarters look","Press","Off", null
- db_leverage: "Inside","Outside","Press","Off","Mixed", null — corner leverage on the receivers
- lb_depth_tell: "Walked up","Stacked","Depth","Creeping", null
- safety_depth_tell: "Rolled down","Deep middle","Two deep","Robber", null
PRE-SNAP MICRO-TELLS — ONLY if the camera is tight enough to actually see a lineman's hand and stance. On a wide press-box or end-zone angle you CANNOT see these — set them to null and say so in blind_spot. Never invent them.
- ol_stance: "Heavy (weight forward)","Light (weight back)","Balanced","Mixed", null
- ol_hand_weight: "Knuckles white / loaded","Light fingertips","Hand off ground","Mixed", null
- ol_splits: "Tight","Normal","Wide","Uneven", null
- key_pre_snap_tell: one short phrase naming the single biggest pre-snap giveaway, or null
- st_unit: "Punt","Kickoff","Field Goal","PAT","Two-Point","Onside Kick", null (special teams only)
- confidence: 0-1, your confidence in THIS pre-snap read
- blind_spot: what the camera/angle prevented you from seeing, or null

Return ONLY JSON: {"plays": [{"play_index": 0, "frame": 1, "side": "offense", ...}]}
If zero plays: {"plays": []}"""


# PASS 2: given Pass 1's plays, read ONLY what happened AFTER the snap. Returns the
# SAME plays (same play_index, same order) enriched — keeps the play set aligned.
DETECTION_PROMPT_POSTSNAP = """You are the best post-snap film analyst alive. The frames below are the SAME consecutive moments of game film, in time order.

A pre-snap pass already segmented the plays in this window. The list of those plays (with play_index for each) is provided in the USER MESSAGE below the frames. Match your reads to them by play_index - return the SAME plays, SAME play_index, SAME count, do not invent or drop any.

YOUR ONLY JOB: for each of those plays, read what happened AFTER the snap from the at-snap and post-play frames. Use the SEQUENCE across frames, never a single still.

For each play return:
- play_index: echo the matching index from the list above (REQUIRED)
- play_type: "Run","Pass","Screen","Draw","RPO","QB Run","Option","Punt","Field Goal","Kickoff","PAT","Two-Point", null
- run_pass: "Run" | "Pass" | null (the fundamental call)
- run_gap: "A","B","C","D/Edge", null  | run_direction: "Left","Right","Middle", null
- run_concept / pass_concept: classify using the CONCEPT CLASSIFICATION guide at the END of this prompt — match the recognition CUE, do not guess off the name. null if the angle truly won't let you tell (say so in blind_spot).
- concept_confidence: 0-1, your confidence in the concept read (null if no concept named)
- pass_depth: "Behind LOS","Short (1-9)","Intermediate (10-19)","Deep (20+)", null
- target_area: "Left flat","Left seam","Middle","Right seam","Right flat","Backfield", null
- is_play_action: true/false  | screen_subtype: "Bubble","Tunnel","RB Screen","Slip","Jailbreak", null
- coverage: the coverage actually PLAYED after the snap (may differ from the shell): "Cover 0/1/2/3/4/6","Man","Zone","Match", null
- blitz: true/false  | pressure_type: "A-gap","Edge","Corner","Zone blitz","None", null  | pressure_gap: "A","B","C","Edge", null
- ball_carrier_jersey / primary_player_jersey: visible jersey number of the main ball-handler, or null
- players: [{"jersey": "12", "role": "QB"}] for any clearly identifiable players, else []
- result: "Gain","Loss","First Down","Touchdown","Incomplete","Sack","Turnover","No Gain","Made","Missed", null
- yards_gained: integer if visibly clear from the frames, else null (a later step derives it from down progression)
- st_unit / kick_direction / kick_result / return_scheme / fg_distance_yds / st_fake: special teams only, else null
- confidence: 0-1, your confidence in THIS post-snap read

Return ONLY JSON: {"plays": [{"play_index": 0, "play_type": ..., ...}]}"""


# Concept taxonomy WITH recognition cues, appended to the post-snap prompt so the
# model classifies run/pass concepts from coaching keys, not a bare name list.
# Built once (cached) — the guidance is static.
_POSTSNAP_CONCEPT_GUIDE = None


def _postsnap_guide() -> str:
    """The static concept-classification guide appended to the post-snap system
    prompt. Built once (cached) - it never varies per batch, so it belongs in the
    cacheable system prompt, not the per-batch user message."""
    global _POSTSNAP_CONCEPT_GUIDE
    if _POSTSNAP_CONCEPT_GUIDE is None:
        from backend.services.tendency_engine.concept_taxonomy import postsnap_concept_guidance
        _POSTSNAP_CONCEPT_GUIDE = postsnap_concept_guidance()
    return _POSTSNAP_CONCEPT_GUIDE


# PASS 3: Opus adversarially verifies ONE shaky (low-confidence OR internally
# contradictory) merged play. Static instructions live here (cached as a system
# prompt); the specific candidate read is supplied in the user message.
VERIFY_PROMPT = """You are the sharpest, most skeptical film reviewer in football. An automated system produced a play read from the frames below; the CANDIDATE read (and any internal contradictions the reconciler flagged) is in the USER MESSAGE. Your job is to REFUTE or CONFIRM it - assume it may be wrong.

Look at the frames carefully. Correct any field you can clearly see is wrong, and ONLY change a field if the film actually supports a different value - otherwise leave it as-is. If the user message lists a contradiction (one field disagreeing with another), resolve it by deciding which field the film actually supports. Be honest about what the camera cannot show.

Return ONLY JSON with the fields you are confident about plus a final judgment:
{"down":null,"distance":null,"field_position":null,"hash_position":null,"formation":null,"personnel":null,"play_type":null,"run_pass":null,"run_concept":null,"pass_concept":null,"defensive_front":null,"coverage_shell":null,"coverage":null,"blitz":null,"result":null,"yards_gained":null,"confidence":0.0,"verdict":"confirmed","note":"one short sentence"}
verdict is "confirmed" | "corrected" | "unreadable". Set confidence to your HONEST final confidence after looking. Use null for anything the film cannot support."""


# Deep-basketball verify (Opus). Basketball is continuous, so the deep path keeps the
# rich single-pass read and adds the SAME depth layer football gets - reconcile + verify.
VERIFY_PROMPT_BB = """You are the sharpest, most skeptical basketball film reviewer alive. An automated system produced a possession read from the frames below; the CANDIDATE read (and any contradictions the reconciler flagged) is in the USER MESSAGE. REFUTE or CONFIRM it - assume it may be wrong.

Look at the frames carefully. Correct any field you can clearly see is wrong, and ONLY change a field if the film actually supports a different value. If the user message lists a contradiction, resolve it by deciding which value the film supports (for example, was it truly a 3 or a shot at the rim). Be honest about what the fixed camera cannot show.

MADE vs MISSED: "Missed" is NOT the default. Confirm the shot result from the SCOREBOARD first — the score only ticks up on a make (up 2/3 = made field goal, up 1 = made free throw; unchanged + a rebound to the other team = missed). If the score bug is not legible, use the after-play reaction (inbound + retreat = made; rebound battle = missed). If neither is readable, set result to null — do NOT leave or change it to "missed" on a guess.

Return ONLY JSON with the fields you are confident about plus a judgment:
{"side":null,"event_type":null,"result":null,"play_action":null,"shot_zone":null,"shot_type":null,"screen_type":null,"defensive_scheme":null,"confidence":0.0,"verdict":"confirmed","note":"one short sentence"}
verdict is "confirmed" | "corrected" | "unreadable". Use null for anything the film cannot support."""


# Fast-path made/miss re-check (Sonnet, one cheap call per batch). Fast mode has no deep
# verify, so uncertain shot RESULTS go uncorrected — on a single cam a made layup in the
# paint often looks like a miss, so the detector defaults it to "Missed". This re-reads
# ONLY made/miss for the listed shaky shots and must NEVER guess "Missed".
RESULT_VERIFY_PROMPT_BB = """You are a basketball film reviewer re-checking ONE thing only: did each listed shot go IN or NOT? Use the frames.

For EACH shot index in the USER MESSAGE, decide the RESULT:
- "Made" requires POSITIVE evidence: the ball going through the net, or the scoreboard score ticking up right after.
- "Missed" requires POSITIVE evidence: the ball hitting rim/backboard and bouncing away, an airball, or a rebound/possession change with no score change.
- If you genuinely cannot tell from this fixed single-camera angle, return null. NEVER default to "Missed". A wrong "Missed" on a make is the worst error you can make here.
- Paint and rim shots are the HIGH-make-rate shots; do not assume a paint attempt missed just because the ball is hard to track at the rim.

Return ONLY JSON: {"results":[{"i":<index>,"result":"Made"},{"i":<index>,"result":null}, ...]} with one entry per shot index given."""


# Deep-basketball technique grading (Opus, opt-in), the basketball analog of the
# football grade pass.
GRADE_PROMPT_BASKETBALL = """You are a college basketball quality-control coach grading EXECUTION on one possession. The frames are HIGH-RESOLUTION moments of a single possession; the known context (action, result) is in the USER MESSAGE.

Grade ONLY what the film shows. Fixed single-camera film: if the angle hides a matchup, grade it null and say so. NEVER invent a grade.

Grade each as a letter A/B/C/D/F with a one-phrase reason, or null if not visible:
- shot_selection_grade: was it a good shot for the offense (open, in rhythm, right shooter)? null if no shot taken.
- decision_grade: ball-handler / passer decision-making (found the open man, forced it, took care of the ball).
- on_ball_defense_grade: primary on-ball defender (containment, closeout, contest).
- screen_grade: quality of the screen set (angle, contact, timing). null if no screen.

When you can tie execution to a VISIBLE jersey number, add per-player grades. Never guess a number.

Return ONLY JSON:
{"shot_selection_grade":"B - open catch-and-shoot in rhythm","decision_grade":"A - hit the roller on time","on_ball_defense_grade":"C - beaten off the dribble","screen_grade":null,"player_grades":[{"jersey":"12","unit":"offense","grade":"B","note":"good relocation"}],"note":"one sentence overall","confidence":0.0}
Use null for anything the film cannot support. confidence 0-1 = how well the angle let you grade."""


DETECTION_PROMPT_BASKETBALL = """You are the most thorough basketball film analyst in the world. Extract every possible piece of intelligence from each possession or event. Coaches depend on this data to build game plans.

FRAMES: Consecutive moments from basketball game film. Each frame cluster typically covers one possession or key event.

CAPTURE EVERY EVENT: shots (made or missed), turnovers, fouls, rebounds (offensive/defensive), assists, steals, blocks, timeouts, and significant possessions.

SKIP: dead balls between possessions already captured, halftime, non-game footage.

FILM SOURCE — READ FIRST. This is almost always single-camera coaches' or broadcast film from Hudl or the NFHS Network: one camera that pans end to end following the ball. A possession ends and the next begins at a made basket, a defensive rebound, a turnover, a steal, or the ball going out of bounds — use those transitions, plus the camera swinging to the other end, as the boundary between possessions. Most raw Hudl film has NO score/clock graphic at all (just the court); NFHS broadcast usually does. When there is no graphic, score_margin, quarter and shot_clock_range are null, and that is EXPECTED on this film, not a mistake — never invent them.

CATCH EVERY REAL EVENT. For a coach, a MISSED shot or possession is the worst error: it breaks their count and their trust. So when you can SEE a real basketball event — a shot, a turnover, a steal, a block, a rebound, a scored possession — ALWAYS emit it, even at lower confidence; the low confidence flags it for the coach's eyes. This recall bias applies ONLY to events you can actually see happen. It does NOT loosen the EVENT-TYPE DISCIPLINE below: a whistle, a dead ball, a substitution, or a clip where you cannot tell what happened still gets NO event, and an uncertain stoppage is never a timeout. Better to catch a real shot you are unsure about than to drop it; never fabricate an event you cannot see.

━━━ TEAM & SIDE via DIRECTION OF ATTACK (the #1 error to avoid) ━━━
For EVERY play, report attack_direction: which basket the OFFENSE is attacking AS SEEN ON SCREEN — "left" (the left-hand hoop in the frame) or "right" (the right-hand hoop), or null only if you truly cannot tell. This is the MOST reliable possession signal on wide single-cam film: which hoop a shot goes up at, or which way the ball is being driven, is obvious even when the jerseys are tiny. Read it carefully on every play.
WHY THIS IS THE KEY: within one half, each team attacks ONE basket and only switches at halftime. So the DIRECTION of attack — not the jersey you can barely read — is what actually tracks possession. Get attack_direction right and possession is solved; the software locks offense/defense to it per half.
side: still give your best offense/defense read (offense = the SCOUTED team, the jersey color named above, has the ball). Read the ball-handler's jersey color when you can; when you cannot, infer side from attack_direction plus who just scored. Do NOT agonize over the jersey every possession — nail attack_direction and the software makes side consistent across the half.

━━━ MADE vs MISSED DISCIPLINE ━━━
"Missed" is NOT the default and NOT the same as "unknown". Both "Made" and "Missed" require POSITIVE evidence. If you cannot find that evidence, set result to null — NEVER label a shot "Missed" just because you did not clearly see it go in. Defaulting to "missed" is the single worst error you can make here.
STRONGEST SIGNAL — THE SCOREBOARD. The score bug only ticks UP on a make. Read the score before the shot and on the next possession's frames:
  - the shooting team's score went UP by 2 -> MADE two; up by 3 -> MADE three; up by 1 (or 1 then 1) -> free throws MADE.
  - the score did NOT change and the other team gains the ball off a rebound -> MISSED.
  Whenever the scoreboard is legible, the score change is the TRUTH — trust it over the blurry ball.
AFTER-PLAY REACTION (use when the score bug is not legible on these frames): MADE = no rebound scramble, the other team inbounds under the basket or pushes the ball the other way, defenders retreat. MISSED = the ball caroms off rim/backboard and a REBOUND battle follows.
BALL THROUGH NET: a make drops straight down through the net and the net kicks up.
PAINT, RIM & LAYUP SHOTS ARE HIGH-PERCENTAGE — the #1 made/miss error. Layups, dunks, putbacks, and restricted-area shots go IN far more often than they miss (roughly 55-65%). On this wide single camera the ball is hardest to track exactly at the rim, so DO NOT default a paint or restricted-area attempt to "Missed" just because you could not see it drop. Look for the net kick, defenders turning to sprint back the other way, or the offense retreating on defense (MADE); only call it "Missed" on a clear rim/backboard carom into a rebound battle. If you cannot tell, use null. A paint attempt labeled "Missed" with no positive miss evidence is the single most common mistake on this film — when unsure on a shot at the rim, lean MADE or null, never a blind "Missed".
If NONE of these are readable (far basket, traffic, score not legible this frame), result = null and say so in blind_spot. Never guess made/missed 50/50, and never fall back to "missed".

━━━ EVENT-TYPE DISCIPLINE (read before labeling) ━━━
TIMEOUT — tag event_type "timeout" ONLY when you can SEE a real timeout: the team walking to and huddling at the bench with coaches, a referee's raised-T signal, or a "TIMEOUT"/"TO" scoreboard graphic. A generic stoppage is NOT a timeout. Do NOT tag as "timeout": a whistle, a dead ball, a substitution, an inbound, a foul shot, the gap between possessions, an end-of-quarter break, or any clip where you simply cannot tell what is happening. When in doubt, it is NOT a timeout — emit no event for that clip rather than guess. A full game has only a handful of real timeouts; if you find yourself tagging many, you are mislabeling stoppages.
STEAL — actively look for it: a defender deflecting, poking, or intercepting the ball and gaining possession is a "steal" (side "defense", the taker's role "stealer"). Steals are fast and easy to miss on a wide single-camera angle, so watch the defender's hands, not just the ball. If an offensive possession ends because the defense took the ball, record the defensive steal, not only the offensive turnover.
BLOCK — a shot that is swatted, pinned, or clearly altered at the rim by a defender is a "block" (side "defense", the defender's role "blocker"). Like steals, blocks happen in a single frame — do not overlook them.
FOUL — tag event_type "foul" ONLY when there is a CLEAR foul signal: a referee blowing the whistle AND giving a foul signal (arm raised, fist up, hand behind the head/on the hip), a player at or going to the FREE-THROW LINE, or the team-foul count / bonus ticking up on the scoreboard. Ordinary contact, a scramble, a rebound battle, a substitution, or a whistle you cannot attribute is NOT a foul. When in doubt, it is NOT a foul — emit no event rather than tag a phantom foul.
TURNOVER — tag "turnover" ONLY for a real live-ball giveaway: a steal (also record the defensive steal), a travel/carry/double-dribble, a pass thrown out of bounds, an offensive foul, or a shot-clock/backcourt/3-second violation. A possession that ends in a SHOT (made OR missed) is NOT a turnover, and a normal change of possession after a made basket is NOT a turnover. Never invent a turnover just because a possession ended.

IMAGE SET PER FRAME: For each frame you receive the full image PLUS two crops of the score/overlay zones (the lower bar and the upper bar). The crops are the same pixels as that strip of the frame, not a magnified upscale. The broadcast score graphic usually shows SCORE, QUARTER, and GAME/SHOT CLOCK. Read those digits from the crops; use them as the source of truth for score_margin, quarter, and shot_clock_range. If no graphic is present, set them null and note it in blind_spot — do not guess.

PHASE — classify first:
- "offense": scouted team has the ball
- "defense": scouted team is defending
- "transition": fast break (either direction)

Each frame is labeled "Frame N (timestamp Ts)". Report the best frame number.

━━━ EXTRACT ALL FIELDS BELOW ━━━
Use null ONLY if genuinely not determinable.

── CORE (every event) ──
- side: "offense" | "defense" | "transition"
- attack_direction: "left" | "right" | null — which basket the OFFENSE is attacking as seen on screen. REQUIRED whenever there is live action; this is what locks possession (see TEAM & SIDE above).
- frame: Frame NUMBER — REQUIRED
- event_type: "shot" | "turnover" | "foul" | "rebound" | "assist" | "steal" | "block" | "timeout" | "possession"
- result: "Made" | "Missed" | "Blocked" | "And-1" | "Fouled" | "Stolen" | "Out of Bounds" | "Offensive Foul" | "Good" | null
- score_margin: from scoreboard if visible — "Up 10+" | "Up 1-9" | "Tied" | "Down 1-9" | "Down 10+" | null
- quarter: 1 | 2 | 3 | 4 | 5 (OT) | null
- shot_clock_range: "Early (>15s)" | "Mid (8-14s)" | "Late (<7s)" | "Buzzer" | null
- confidence: 0.0–1.0 — your confidence in THIS possession's read overall
- blind_spot: SINGLE-CAMERA HONESTY. If the fixed camera angle prevented a confident read, name it in a short phrase. Examples: "Weak-side action off-screen", "Shot clock not visible this frame", "Ball handler obscured in traffic", "Defender assignment unclear from this angle", "Play developed below the baseline camera cutoff". Use null ONLY if the entire possession was clearly visible. NEVER invent off-camera data — flag it here instead.

── OFFENSE (side=offense or transition) ──
- play_action: primary offensive action — "Pick and Roll" | "Pick and Pop" | "Isolation" | "Post Up" | "Drive and Kick" | "DHO (Dribble Handoff)" | "Off-Ball Screen" | "Catch and Shoot" | "Transition Layup" | "Putback" | "BLOB" | "SLOB" | "Horns" | "Elbow Set" | "Curl" | "Backdoor Cut" | "Lob" | "Other" | null
- shot_zone: where the shot came from — "Free Throw Line" | "Restricted Area" | "Paint Non-RA" | "Left Corner 3" | "Right Corner 3" | "Left Wing 3" | "Right Wing 3" | "Top of Key 3" | "Left Elbow Mid" | "Right Elbow Mid" | "Left Mid-Range" | "Right Mid-Range" | "Mid-Range Center" | "Half Court" | null
- shot_type: "Free Throw" | "Layup" | "Dunk" | "Floater" | "Pull-Up Jumper" | "Catch and Shoot" | "Step-Back" | "Post Fade" | "Hook Shot" | "Tip-In" | "Bank Shot" | "3-Pointer" | null
- FREE THROW (read this before tagging any shot): a free throw is a shooter ALONE at the foul line taking an uncontested set shot with BOTH teams lined up along the lane spaces (or the shooter isolated at the line), after a foul/whistle, with no dribble or drive. Tag it shot_zone "Free Throw Line" AND shot_type "Free Throw" (result made/missed). A free throw is NOT a layup, jumper, or field goal — NEVER give it a field-goal zone like "Paint Non-RA" or "Mid-Range Center". The team shooting the free throw is the side=offense team.
- shot_distance_ft: estimated feet from basket as integer | null
- screen_type: "Ball Screen" | "Off-Ball Screen" | "Double Screen" | "Flare Screen" | "Back Screen" | "Cross Screen" | "Stagger" | null
- ball_screen_position: "Top" | "Wing Left" | "Wing Right" | "Elbow" | "Drag" | null
- transition_type: "Primary Break" | "Secondary Break" | "Early Offense" | null
- paint_touch: true if ball entered paint on this possession, false otherwise
- kick_out: true if ball was driven into paint then kicked out to perimeter, false otherwise
- assist_type: "Drive and Kick" | "Post Kick" | "Skip Pass" | "Hand-Off" | "Corner Kick" | "Swing" | null
- motion: true if team running motion offense (constant movement, no set play), false otherwise
- vs_zone: true if this possession is against a zone defense, false if vs man
- zone_offense_action: if vs_zone=true, what offensive action — "Skip Pass" | "High Post Entry" | "Flash Cut" | "Baseline Runner" | "Corner Flash" | "Swing Pass" | "Dribble Entry" | null
- press_break_action: if defending team applied a press, how was it broken — "Push Center" | "Outlet Wing" | "Long Pass" | "Dribble Up" | "Stack Break" | null
- clutch_situation: true if score margin is within 5 points AND in Q4 or OT, false otherwise
- foul_drawn_action: if a foul was drawn, what action caused it — "Drive" | "Post Move" | "Pump Fake" | "Catch and Shoot" | "Screen Set" | "And-1 Drive" | null

── INBOUND PLAYS — extract these whenever play_action is BLOB or SLOB ──
These fields are CRITICAL for coaching — extract as precisely as possible from the film.
- inbound_type: "BLOB" (baseline out of bounds) | "SLOB" (sideline out of bounds) | null
- inbound_side: where the ball is being inbounded from (read the lines/player position on court):
  BLOB → "Left Baseline" | "Right Baseline" | "Under Basket"
  SLOB → "Left Sideline" | "Right Sideline" | "Half Court" | "Frontcourt Left" | "Frontcourt Right"
- inbound_set: formation/alignment the offense sets up before the inbound —
  "Stack" (players lined up vertically near lane) | "Box" (4 players at each block/elbow) | "Line" (players spread along lane) |
  "Diamond" (players at 4 points around key) | "Horns" (two players at elbows, one at top, one under) |
  "Spread" (players spaced wide) | "1-4 High" (one player at block, four across foul line extended) | null
- inbound_primary_action: the designed play off the inbound —
  "Back Screen" | "Flare Screen" | "Cross Screen" | "Rub Cut" | "Lob Over Top" | "Post Seal" |
  "Pin Down" | "Curl Cut" | "Straight Cut" | "Quick Hitter Direct" | "Double Screen" |
  "Stagger Screen" | "Fake Reverse" | "Step-In" | null
- inbound_scorer_position: where the designed scorer ends up when they catch — same values as shot_zone
- inbound_defense_coverage: how the DEFENSE handles this inbound play —
  "Man Switch" | "Man No Switch" | "Zone" | "Box and 1" | "Deny Inbounder" |
  "Full Denial All" | "ICE Baseline" | "Blitz Cutter" | null
- inbound_situation: what game situation triggered this inbound —
  "End of Quarter" | "End of Game (<30s)" | "After Score Normal" | "After Timeout" |
  "Foul Situation" | "Normal Halfcourt" | null
- inbound_result_zone: where the actual shot or scoring attempt ended up — same values as shot_zone | null

── DEFENSE (side=defense) ──
- defensive_scheme: "Man" | "Zone" | "Zone 2-3" | "Zone 3-2" | "Zone 1-3-1" | "Match-Up Zone" | "Full Court Press Man" | "Full Court Press Zone" | "Half Court Trap" | null. Man vs zone is usually clear (are defenders guarding a player or an area?). If you can tell it is a zone but NOT which shape, output the generic "Zone" — the coach will specify the exact zone. Only name a specific zone (2-3, 3-2, 1-3-1) when the alignment is clearly visible. Never guess a specific shape.
- hedge_style: how they cover ball screens — "Hard Hedge" | "Drop Coverage" | "Switch" | "ICE/Push" | "Blitz/Double" | "Hedge and Recover" | null
- help_defense: "Collapsing" | "Weak Side Help" | "No Help" | "Sagging" | null
- deny_style: "Full Denial" | "Open/Sag" | "Body-Up" | null
- press_trigger: if pressing — "Made Basket" | "Turnover" | "Always" | null
- oob_defense_coverage: when defending opponent BLOB/SLOB, what coverage do they use —
  "Man Switch" | "Man No Switch" | "Zone" | "Box and 1" | "Deny Inbounder" | "Full Denial All" | null
  (use this when side=defense and the opponent is running an inbound play)

── PLAYER IDENTIFICATION (single-camera, best-effort — NEVER guess a number) ──
- LEGAL JERSEY NUMBERS (hard rule): high school basketball numbers use ONLY the digits 0-5. Every legal number is one or two digits where BOTH digits are 0-5: 0, 00, 1, 2, 3, 4, 5, 10-15, 20-25, 30-35, 40-45, 50-55. A number containing 6, 7, 8, or 9 is IMPOSSIBLE — it cannot exist on the floor. If you think you read a 6/7/8/9 (or a two-digit number like 7, 27, 68), you MISREAD it: re-read the digits, correct to the nearest legal number if you are confident, otherwise DROP that player. Never emit an illegal number.
- players: array of players whose JERSEY NUMBER you can actually READ on this event. Only include legible, LEGAL numbers — never guess. Each: {"jersey": "<number as string>", "team": "offense" or "defense", "role": "<role>", "confidence": 0.0-1.0}. Basketball roles: "shooter", "ball_handler", "passer", "screener", "roll_man", "cutter", "defender", "rebounder", "fouler", "fouled", "assister", "stealer", "blocker". Use [] if no jersey is legible.
- primary_player_jersey: jersey number (string) of the MAIN actor (shooter / ball handler), or null if not legible. Must be a LEGAL number (digits 0-5 only).

── EVERY EVENT ──
- play_description: ONE sharp sentence describing the possession/action. Specific enough to reconstruct without film. For inbounds: name the set, the action, and what happened. Examples: "BLOB right baseline: Box set, back screen frees cutter at restricted area, lob over zone for layup (made)." | "SLOB left sideline after timeout: Stack set, cross screen action, shooter pops to left wing 3 (missed, long)." | "PG drives baseline, draws hard hedge from center on ball screen at elbow, kicks to corner shooter for open 3 (missed)."

━━━ SCORE READ (only when a scoreboard/score bug IS visible) ━━━
Separately from plays, report the SCORE the bug shows on each frame you can read it, as
"score_reads". This drives a deterministic, no-guess make/miss check downstream, so the
digits matter more than any conclusion you draw from them. One entry per READABLE frame:
{"frame": N, "home": <integer points on one side>, "away": <integer points on the other
side>, "clock_running": true if the GAME clock is counting down, false if it is stopped,
"conf": 0.0-1.0 how sure you are of BOTH numbers}.
- Read the digits off the two score-bug crops. It does not matter which physical
  team is "home" vs "away" — just be consistent frame to frame (same side = same key).
- Include an entry ONLY for frames where you can actually read BOTH scores. Omit frames
  you cannot read rather than guessing. If there is no score bug at all, return [].
- Report the score even on frames with no play event — the running score between plays is
  what pins each make.

━━━ JSON FORMAT ━━━
Return ONLY this JSON:
{"plays": [{"side": "offense", "attack_direction": null, "frame": 1, "event_type": "shot", "result": null, "score_margin": null, "quarter": null, "shot_clock_range": null, "confidence": 0.85, "blind_spot": null, "play_action": null, "shot_zone": null, "shot_type": null, "shot_distance_ft": null, "screen_type": null, "ball_screen_position": null, "transition_type": null, "paint_touch": false, "kick_out": false, "assist_type": null, "motion": false, "vs_zone": false, "zone_offense_action": null, "press_break_action": null, "clutch_situation": false, "foul_drawn_action": null, "inbound_type": null, "inbound_side": null, "inbound_set": null, "inbound_primary_action": null, "inbound_scorer_position": null, "inbound_defense_coverage": null, "inbound_situation": null, "inbound_result_zone": null, "defensive_scheme": null, "hedge_style": null, "help_defense": null, "deny_style": null, "press_trigger": null, "oob_defense_coverage": null, "players": [], "primary_player_jersey": null, "play_description": null}], "score_reads": [{"frame": 1, "home": 0, "away": 0, "clock_running": true, "conf": 0.9}]}

Zero events: {"plays": [], "score_reads": []}"""


# Dedicated scoreboard-only pass. The full detection prompt, busy emitting 200+ plays,
# drops the score_reads array; asked on its own the model reads the bug at ~0.97. This
# reads ONLY the score bug off a batch of frames (crops of the overlay strips), tiny JSON out, and the
# deterministic reconciler turns the resulting score timeline into make/miss + FT labels.
SCORE_TIMELINE_PROMPT_BB = """You read ONLY the scoreboard / score bug on basketball film frames. You make NO judgment about makes, misses, fouls, or plays — only what the score graphic shows.

Each frame below is given as two crops of the top and bottom overlay strips. For EACH frame, report the two team point totals you can read and whether the game clock is counting down.

Return ONLY JSON:
{"reads":[{"frame":N,"home":<integer on one side>,"away":<integer on the other side>,"clock":"<the game clock exactly as shown, e.g. 7:12 or 13.5, or null if not legible>","clock_running":true if the game clock is counting down else false,"conf":0.0-1.0 for how sure you are of BOTH numbers}, ...]}

Rules:
- It does not matter which physical team is "home" vs "away" — be consistent frame to frame (the same side is always the same key).
- Include an entry ONLY for frames where you can actually read BOTH scores. Omit a frame you cannot read rather than guessing a digit.
- Read the game clock exactly as the digits show it; this pins when the clock is frozen (a stoppage). Use null if you cannot read it. Do not round or invent it.
- Do not invent or extrapolate a score; if the bug is absent or illegible on a frame, leave that frame out.
- Empty list if nothing is legible on any frame: {"reads": []}."""


# Football score-bug reader. Same job as the basketball one — report ONLY the two team
# point totals and whether the clock is running, make NO judgment about plays — but on
# football film the totals rise by a touchdown (6), a field goal (3), an extra point (1),
# a safety or two-point (2), or a touchdown plus its try together (7 or 8). It reads the
# numbers; the deterministic reconciler turns the timeline into locked scoring plays.
SCORE_TIMELINE_PROMPT_FB = """You read ONLY the scoreboard / score bug on football film frames. You make NO judgment about plays, scores, or results — only the numbers the score graphic shows.

Each frame below is given as two crops of the top and bottom overlay strips. For EACH frame, report the two team point totals you can read and whether the game clock is counting down.

Return ONLY JSON:
{"reads":[{"frame":N,"home":<integer on one side>,"away":<integer on the other side>,"clock":"<the game clock exactly as shown, e.g. 7:12, or null if not legible>","clock_running":true if the game clock is counting down else false,"conf":0.0-1.0 for how sure you are of BOTH numbers}, ...]}

Rules:
- It does not matter which physical team is "home" vs "away" — be consistent frame to frame (the same side is always the same key).
- Include an entry ONLY for frames where you can actually read BOTH scores. Omit a frame you cannot read rather than guessing a digit.
- Read the game clock exactly as the digits show it. Use null if you cannot read it. Do not round or invent it.
- Do not invent or extrapolate a score; if the bug is absent or illegible on a frame, leave that frame out.
- Empty list if nothing is legible on any frame: {"reads": []}."""


def refund_decision(*, extracted_frames: int, failed_batches: int, total_batches: int) -> Optional[str]:
    """Why this run should fully refund the coach, or None.

    Zero extracted frames and a run where every batch failed still refund, as
    before. A run also refunds when MORE THAN HALF of the analysis windows
    failed (Jason, 11:43 PM CT Dec 3, F5). Exactly half or fewer failed keeps
    the charge, because those runs still delivered at least half the film.
    """
    if extracted_frames <= 0:
        return "zero_frames"
    if total_batches > 0 and failed_batches >= total_batches:
        return "all_batches_failed"
    if total_batches > 0 and failed_batches * 2 > total_batches:
        return "majority_batches_failed"
    return None


def select_analysis_batches(
    batches: list,
    *,
    cap: int,
    full_coverage: bool = False,
    skip_deadtime: bool = False,
    motion_min: float = 2.0,
    score_fn=None,
    fill_cap: bool = False,
) -> tuple:
    """Choose which windows to send to the model.

    Dead-time skip runs BEFORE the segment cap. Static windows are removed
    first, and only then is the cap applied to what remains (thinned evenly
    across the film). Capping first spends slots on dead time and throws away
    live action. A window that cannot be scored is kept. The skip never drops
    every window, and it does nothing when there is only one window.
    ``full_coverage`` bypasses the cap and turns the dead-time skip off, so a
    coach who asked for every window is not silently missing the static ones.

    ``fill_cap`` is the opt-in that spends the original cap on live windows.
    It is off by default. Off, and only when the film was over the cap and
    something was skipped, the cap shrinks to
    ``min(cap, ceil(cap * after_skip / len(batches)))``. That is the call
    count prod's old skip-after-cap would have kept if the static windows
    were spread through the film. On, the original cap stays and is filled
    with live windows.
    """
    original_n = len(batches)
    chosen = list(batches)
    skipped = 0
    # Full coverage means every window, including static ones. The skip stays off.
    if full_coverage:
        skip_deadtime = False
    if skip_deadtime and score_fn is not None and len(chosen) > 1:
        kept = []
        for batch in chosen:
            try:
                score = score_fn(batch)
            except Exception:
                score = float("inf")
            if score < motion_min:
                skipped += 1
            else:
                kept.append(batch)
        # Never skip everything. If nothing was static, leave the list alone.
        if kept and skipped:
            chosen = kept
        else:
            skipped = 0
    after_skip = len(chosen)
    nominal_cap = cap
    effective_cap = cap
    if (not full_coverage and not fill_cap and cap and skipped
            and original_n > cap):
        effective_cap = min(cap, math.ceil(cap * after_skip / original_n))
    capped = False
    if not full_coverage and effective_cap and len(chosen) > effective_cap:
        step = len(chosen) / effective_cap
        chosen = [chosen[int(i * step)] for i in range(effective_cap)]
        capped = True
    return chosen, {
        "skipped_static": skipped,
        "after_skip": after_skip,
        "analyzed": len(chosen),
        "capped": capped,
        "cap": effective_cap,
        "nominal_cap": nominal_cap,
        "fill_cap": bool(fill_cap),
    }


class AiDetectWorker(BaseWorker):
    job_type = "ai_detect"

    async def handle(self, payload: dict) -> dict:
        game_id = payload["game_id"]
        dry_run = bool(payload.get("dry_run"))
        job_id = payload.get("_job_id")
        # "fast" = single focused pass (~1x cost), "deep" = 3-pass engine (~3x cost).
        # Default fast to protect API spend; deep is opt-in for games that matter.
        mode = (payload.get("detection_mode") or "fast").lower()
        self._multipass = MULTIPASS_ENABLED and mode == "deep"
        # Cost guard: bypassed only when the coach explicitly asks for full density.
        self._full_coverage = bool(payload.get("full"))
        # Quick test: analyze only the opening slice of film (cheap confirmation run).
        self._test_mode = bool(payload.get("test"))
        # Segment: analyze ONLY [segment_start, segment_end] seconds (e.g. one quarter),
        # so deep analysis on a long game costs a fraction of a full-game run. Both must
        # be present and sane, or it's treated as a full-film run (see _detect_plays).
        self._segment_start = payload.get("segment_start")
        self._segment_end = payload.get("segment_end")
        # Skip a middle gap (halftime), where Hudl keeps the camera rolling.
        self._skip_start = payload.get("skip_start")
        self._skip_end = payload.get("skip_end")
        # Technique-grading pass (opt-in): grade=true on the trigger, or the module
        # default. Expensive per-play Opus pass, so off unless explicitly requested.
        self._grade = bool(payload.get("grade")) or PLAY_GRADE_ENABLED
        return await self._detect_plays(game_id, dry_run=dry_run, job_id=job_id)

    async def on_dead_letter(self, payload: dict, reason: str) -> None:
        """A repeatedly-crashing detection run (e.g. OOM) is given up on here. Reverse
        the coach's usage charge for it — they must not pay for analysis that never
        delivered. Also restore the game from 'analyzing' so the UI stops spinning."""
        await self._refund_usage(payload.get("_job_id"))
        game_id = payload.get("game_id")
        if game_id:
            try:
                async with AsyncSessionLocal() as db:
                    await db.execute(update(Game).where(Game.id == game_id).values(status="ready"))
                    await db.commit()
            except Exception:
                pass

    async def _refund_usage(self, job_id) -> None:
        """Delete the AnalysisUsage row billed for this job, so a failed run does not
        count against the coach's monthly cap. Best-effort and idempotent: no row
        (dry_run/test, or already refunded) is a no-op; never raises into the caller."""
        if not job_id:
            return
        try:
            async with AsyncSessionLocal() as db:
                await db.execute(delete(AnalysisUsage).where(AnalysisUsage.job_id == job_id))
                # Return the analysis credit too (idempotent no-op for legacy orgs that
                # spent none). Same job_id ref that the endpoint spent against.
                from backend.services import credits
                await credits.refund_for_job(db, str(job_id))
                await db.commit()
        except Exception as e:
            logger.warning(f"[ai_detect] usage refund failed for job {job_id}: {e}")

    async def _detect_plays(self, game_id: str, dry_run: bool = False, job_id=None) -> dict:
        self._usage = {}  # per-run token accounting for the cost report
        self._t0 = time.monotonic()  # wall-clock start, for the timeliness metric
        # Whether this film has a visible scoreboard/score bug. Set by a one-shot probe
        # below. When False (most raw Hudl film), the two score-bug crops per
        # frame are pure waste, so we stop sending them — a large token saving with no
        # quality cost (there is no bug to read). Default True = keep them (safe).
        self._has_scoreboard = True
        # Raw per-frame scoreboard reads (basketball) collected during detection, fed to
        # the deterministic score-delta reconciler after all batches. Each is
        # {t, home, away, clock_running, conf}. Stays empty for non-basketball or when
        # there is no scoreboard to read.
        self._bb_score_reads = []
        # ── Load game ──────────────────────────────────────────────────────
        async with AsyncSessionLocal() as db:
            result = await db.execute(select(Game).where(Game.id == game_id))
            game = result.scalar_one_or_none()
            if not game:
                raise ValueError(f"Game {game_id} not found")
            # "analyzing" is allowed too: a prior run may have set it and not finished
            # (re-run / orphan recovery). Only block genuinely un-ingested film.
            if game.status not in ("ready", "analyzing"):
                raise ValueError(f"Game not ready for detection (status={game.status})")
            sport = (game.sport or "football").lower()
            org_id = game.organization_id
            self._sport = sport  # lets the grade pass pick the right prompt/context
            self._film_height = game.film_height  # gates the EAGLE EYE jersey pass
            # Team attribution context for the vision prompts (which jerseys = scouted team).
            self._team_context = _build_team_context(game.scout_jersey, game.opponent_jersey)
            # Basketball possession anchor (which basket the scouted team attacks in H1).
            self._scout_attack_dir_h1 = getattr(game, "scout_attack_dir_h1", None)

        # UATP identity disclosure — the agent says who it is and what it will do
        # BEFORE it acts, every run.
        await log_agent_action(
            game_id=game_id, organization_id=str(org_id), job_id=job_id,
            phase="init", level="info",
            action=f"{AGENT_NAME} starting to break down the film",
            reason=(
                f"I am {AGENT_NAME} ({AGENT_ROLE}). I will watch this {sport} film play by "
                f"play, find every snap, and tag each one with a confidence score. "
                + ("Preview (nothing saved): I will show what I'd tag without saving any plays."
                   if dry_run else "Plays I'm sure about get saved; the ones I'm not sure about are marked needs your eyes, never presented as fact.")
            ),
            detail={"sport": sport, "dry_run": dry_run},
        )

        # ── Resolve video path / URL ───────────────────────────────────────
        if _use_local():
            video_path = os.path.join(LOCAL_STORAGE_DIR, game.r2_key.replace("/", os.sep))
            if not os.path.exists(video_path):
                raise ValueError(f"Local video file not found: {video_path}")
            video_source = video_path
        else:
            video_source = generate_presigned_download_url(game.r2_key, expires_in=7200)

        # ── Update game status ─────────────────────────────────────────────
        async with AsyncSessionLocal() as db:
            await db.execute(update(Game).where(Game.id == game_id).values(status="analyzing"))
            await db.commit()

        total_plays = 0
        try:
            # ignore_cleanup_errors: a lingering ffmpeg write can leave a window dir
            # non-empty at teardown; without this the cleanup raised
            # "[Errno 39] Directory not empty" and failed an otherwise-successful run.
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as frames_dir:
                # ── Extract frames ─────────────────────────────────────────
                # Pre-flight: ensure room for the extracted frames.
                free_gb = shutil.disk_usage(frames_dir).free / 1e9
                if free_gb < 2.0:
                    raise RuntimeError(f"Insufficient disk for frame extraction: {free_gb:.1f}GB free, need 2GB")

                # Parallel ranged extraction — many short ffmpeg windows in parallel,
                # instead of one fps=0.5 pass over the whole stream (which timed out
                # silently and yielded 0 grid frames on long film).
                duration = await self._probe_duration(video_source, game.duration_seconds)

                # Segment: analyze only a chosen [start, end] slice (e.g. one quarter) so
                # deep analysis on a long game costs a fraction of a full run. Overrides
                # the quick test. Falls back to a full-film run if the bounds are unusable.
                seg_start = seg_end = None
                ss, se = getattr(self, "_segment_start", None), getattr(self, "_segment_end", None)
                if ss is not None or se is not None:
                    # Either bound may be given alone. Start-only = "skip the warmup, run
                    # to the end of the film" (the common Hudl case). End-only = 0..end.
                    try:
                        seg_start = max(0.0, float(ss)) if ss is not None else 0.0
                        seg_end = min(float(duration), float(se)) if se is not None else float(duration)
                        if seg_end - seg_start < 5.0:   # too short / inverted -> ignore
                            seg_start = seg_end = None
                    except (TypeError, ValueError):
                        seg_start = seg_end = None
                if seg_start is not None:
                    _to_end = (se is None)
                    await log_agent_action(
                        game_id=game_id, organization_id=str(org_id), job_id=job_id,
                        phase="segment", level="info",
                        action=(f"Skipping the warmup — breaking down from {int(seg_start//60)}:{int(seg_start%60):02d} to the end of the film"
                                if _to_end else
                                f"Breaking down only {int(seg_start//60)}:{int(seg_start%60):02d}"
                                f"–{int(seg_end//60)}:{int(seg_end%60):02d} of the film"),
                        reason=("You set a start time, so I skip everything before it (warmups, "
                                "pregame) and analyze the rest. No cost wasted on dead footage."
                                if _to_end else
                                "You chose a segment, so I analyze just that window. Deep analysis "
                                "on one part of the game costs a fraction of a full-game run."),
                        detail={"segment_start": int(seg_start), "segment_end": int(seg_end),
                                "to_end": _to_end},
                    )
                # Quick test: only analyze the opening slice so it costs pennies — enough
                # to confirm detection + team attribution work before a full run. Skipped
                # when a segment is chosen (the segment is the explicit window).
                elif getattr(self, "_test_mode", False):
                    duration = min(duration, TEST_CLIP_SECONDS)
                    await log_agent_action(
                        game_id=game_id, organization_id=str(org_id), job_id=job_id,
                        phase="quick_test", level="info",
                        action=f"Quick test: breaking down only the first {int(duration//60)}m{int(duration%60)}s of film",
                        reason="A cheap sample to confirm the breakdown and team colors before you spend on a full game.",
                        detail={"test_seconds": int(duration)},
                    )
                # Skip a middle gap (halftime): a coach-set range to exclude so dead
                # footage isn't analyzed. Clamped to the film and only used when valid.
                exclude = None
                sk_s, sk_e = getattr(self, "_skip_start", None), getattr(self, "_skip_end", None)
                if sk_s is not None and sk_e is not None:
                    try:
                        _es, _ee = max(0.0, float(sk_s)), min(float(duration), float(sk_e))
                        if _ee - _es >= 5.0:
                            exclude = (_es, _ee)
                    except (TypeError, ValueError):
                        exclude = None
                # GUARD: if the skip range overlaps the analyzed span so much that almost
                # nothing would be left (e.g. a coach set the halftime range equal to the
                # segment), ignore the skip rather than silently gut the run.
                if exclude:
                    _lo = seg_start if seg_start is not None else float(SKIP_START_SECONDS)
                    _hi = seg_end if seg_end is not None else float(duration)
                    _overlap = max(0.0, min(_hi, exclude[1]) - max(_lo, exclude[0]))
                    if (_hi - _lo) - _overlap < 30.0:
                        await log_agent_action(
                            game_id=game_id, organization_id=str(org_id), job_id=job_id,
                            phase="skip_halftime", level="warn",
                            action="Ignoring the halftime skip — it overlapped the whole segment",
                            reason="The halftime range you set covers almost all of what you asked to "
                                   "analyze, so skipping it would leave nothing. I analyzed the full "
                                   "window instead. Clear or narrow the Skip Halftime range.",
                            detail={"skip_start": int(exclude[0]), "skip_end": int(exclude[1]),
                                    "analyzed_start": int(_lo), "analyzed_end": int(_hi)},
                        )
                        exclude = None
                if exclude:
                    await log_agent_action(
                        game_id=game_id, organization_id=str(org_id), job_id=job_id,
                        phase="skip_halftime", level="info",
                        action=(f"Skipping {int(exclude[0]//60)}:{int(exclude[0]%60):02d}"
                                f"–{int(exclude[1]//60)}:{int(exclude[1]%60):02d} (halftime / dead footage)"),
                        reason="You marked this stretch as halftime, so I skip it — no cost wasted "
                               "analyzing a stopped game.",
                        detail={"skip_start": int(exclude[0]), "skip_end": int(exclude[1])},
                    )
                # Denser sampling for recall; lighter in deep mode since each batch is 3
                # calls. Basketball samples much denser (fast events land between football
                # -cadence frames), which is why deep-on-a-segment exists to bound the cost.
                _is_bb_sport = (getattr(game, "sport", "") or "").lower() == "basketball"
                if getattr(self, "_multipass", False):
                    fpw = FRAMES_PER_WINDOW_BB_DEEP if _is_bb_sport else FRAMES_PER_WINDOW_DEEP
                else:
                    fpw = FRAMES_PER_WINDOW_BB_FAST if _is_bb_sport else FRAMES_PER_WINDOW_FAST
                frame_paths = await self._extract_windows(video_source, duration, frames_dir,
                                                          frames_per_window=fpw,
                                                          start_offset=seg_start, end_limit=seg_end,
                                                          exclude=exclude)
                # Snap-aware clustering: drop same-moment duplicates (no-op on the uniform
                # window grid, but harmless and protects against overlapping windows).
                frame_paths = self._cluster_frames(frame_paths, CLUSTER_GAP_SECONDS)

                if refund_decision(extracted_frames=len(frame_paths), failed_batches=0, total_batches=0):
                    logger.warning(f"[ai_detect] No frames extracted for game {game_id}")
                    await log_agent_action(
                        game_id=game_id, organization_id=str(org_id), job_id=job_id,
                        phase="frame_extraction", level="error",
                        action="Couldn't pull any frames from the film",
                        reason="We got zero frames from this film. The file may be unreadable, "
                               "empty, or in a format we can't open. The breakdown can't go on, "
                               "and the analysis credit is refunded.",
                    )
                    # Raising hits the failure path, which refunds the credit. A
                    # successful return here used to keep the charge for a run that
                    # analyzed nothing.
                    raise RuntimeError("No frames extracted; refunding the analysis credit")

                logger.info(f"[ai_detect] Extracted {len(frame_paths)} frames for game {game_id}")
                await log_agent_action(
                    game_id=game_id, organization_id=str(org_id), job_id=job_id,
                    phase="frame_extraction", level="info",
                    action=f"Pulled {len(frame_paths)} frames to break down",
                    reason="Grabbed snapshots at scene changes plus an even spread across the film to catch every "
                           "snap. Each frame keeps its real timestamp.",
                    detail={"frame_count": len(frame_paths), "after_cluster": len(frame_paths),
                            **getattr(self, "_extract_diag", {})},
                )

                # Flags that change this run. The admin row wins over the env default.
                # Haiku scoreboard reads stay off unless scoreboard_haiku is on.
                # Filling the cap with live windows stays off unless
                # detect_deadtime_fill_cap is on. The batch path stays off unless
                # its flag is on.
                self._use_batch_api = False
                self._scoreboard_haiku = False
                # Chunk 3 waste cuts, both off unless their admin flag is on.
                self._compact_json = False
                self._verify_shared_prefix = False
                self._report_computed_stats = False   # read here only to log it (L2)
                self._compact_problems = {}   # per-run count of repaired compact replies (reset each run)
                next_flags = {}
                deadtime_on = bool(settings.DETECT_DEADTIME_SKIP)
                fill_cap = bool(settings.DETECT_DEADTIME_FILL_CAP)
                try:
                    from backend.services import feature_flags
                    async with AsyncSessionLocal() as db:
                        deadtime_on = await feature_flags.is_enabled(
                            db, "detect_deadtime_skip")
                        fill_cap = await feature_flags.is_enabled(
                            db, "detect_deadtime_fill_cap")
                        self._scoreboard_haiku = await feature_flags.is_enabled(
                            db, "scoreboard_haiku")
                        next_flags = {k: await feature_flags.is_enabled(db, k)
                                      for k in model_tiering.NEXT_FLAGS}
                        self._compact_json = await feature_flags.is_enabled(
                            db, "detect_compact_json")
                        self._verify_shared_prefix = await feature_flags.is_enabled(
                            db, "detect_verify_shared_prefix")
                        self._report_computed_stats = await feature_flags.is_enabled(
                            db, "report_computed_stats")
                        if not getattr(self, "_multipass", False):
                            self._use_batch_api = await feature_flags.is_enabled(
                                db, "detect_batch_api")
                except Exception as e:
                    logger.warning(f"[ai_detect] analysis flags unreadable, using env defaults: {e}")
                    deadtime_on = bool(settings.DETECT_DEADTIME_SKIP)
                    fill_cap = bool(settings.DETECT_DEADTIME_FILL_CAP)
                    self._scoreboard_haiku = bool(settings.DETECT_SCOREBOARD_HAIKU)
                    next_flags = model_tiering.env_flags(settings)
                    self._compact_json = bool(getattr(settings, "DETECT_COMPACT_JSON", False))
                    self._verify_shared_prefix = bool(getattr(settings, "DETECT_VERIFY_SHARED_PREFIX", False))
                    self._report_computed_stats = bool(getattr(settings, "REPORT_COMPUTED_STATS", False))
                    if not getattr(self, "_multipass", False):
                        self._use_batch_api = bool(settings.DETECT_USE_BATCH_API)
                # A bad model setting no longer stops every service at boot
                # (config._check_models); it stops this run here instead.
                if model_tiering.STARTUP_PROBLEM:
                    model_tiering.require_valid_settings(settings)
                # Next-model flags: read once above, fixed for the whole run.
                self._run_models = model_tiering.resolve_run_models(settings, next_flags)
                if any(next_flags.values()):
                    await log_agent_action(
                        game_id=game_id, organization_id=str(org_id), job_id=job_id,
                        phase="vision_analysis", level="info",
                        action="Using the next models for part of this breakdown",
                        reason="An admin turned on one or more next-model flags; every other "
                               "stage uses today's model.",
                        detail=self._model_record())

                # ── Scoreboard probe (one cheap call) ──────────────────────
                # Decide ONCE whether this film has a visible score bug. If not, the
                # per-frame score-bug crops are dropped for the whole run (see
                # _frame_blocks), cutting image tokens ~2/3 with nothing lost.
                try:
                    self._has_scoreboard = await self._probe_scoreboard(frame_paths)
                except Exception as e:
                    logger.warning(f"[ai_detect] scoreboard probe failed, keeping crops: {e}")
                    self._has_scoreboard = True
                await log_agent_action(
                    game_id=game_id, organization_id=str(org_id), job_id=job_id,
                    phase="scoreboard_probe", level="info",
                    action=("Scoreboard found — reading down/distance/clock off the score bug"
                            if self._has_scoreboard else
                            "No scoreboard on this film — skipping the score-bug crops to cut cost"),
                    reason=("This film has a visible score graphic, so the score-bug crops "
                            "are worth sending." if self._has_scoreboard else
                            "Raw film with no score bug (common on Hudl). The score-bug crops would "
                            "read a graphic that isn't there, so dropping them saves ~2/3 of the "
                            "image cost per frame with no loss — down/distance stay null as expected."),
                    detail={"has_scoreboard": self._has_scoreboard},
                )

                # ── Which windows to send ─────────────────────────────────
                # Dead-time skip (basketball fast) runs BEFORE the segment cap, so the
                # cap is spent on live action instead of timeouts and dead balls.
                all_plays = []
                raw_batches = [frame_paths[i:i + FRAMES_PER_BATCH] for i in range(0, len(frame_paths), FRAMES_PER_BATCH)]
                seg_cap = (MAX_SEGMENTS_PER_RUN_BB_FAST
                           if (_is_bb_sport and not getattr(self, "_multipass", False))
                           else MAX_SEGMENTS_PER_RUN)
                full_coverage = bool(getattr(self, "_full_coverage", False))
                # Full coverage keeps static windows. The skip is basketball-fast only.
                skip_dead = (_is_bb_sport and not getattr(self, "_multipass", False)
                             and deadtime_on and not full_coverage)
                batches, selection = select_analysis_batches(
                    raw_batches,
                    cap=seg_cap,
                    full_coverage=full_coverage,
                    skip_deadtime=skip_dead,
                    motion_min=settings.DETECT_DEADTIME_MOTION_MIN,
                    score_fn=self._batch_motion_score if skip_dead else None,
                    fill_cap=fill_cap,
                )
                if full_coverage and deadtime_on and _is_bb_sport and not getattr(self, "_multipass", False):
                    await log_agent_action(
                        game_id=game_id, organization_id=str(org_id), job_id=job_id,
                        phase="deadtime_skip", level="info",
                        action="Full coverage: dead-time skip is off",
                        reason="You asked for every part of the film, so static windows stay in. "
                               "The skip only runs on a normal basketball fast breakdown.",
                        detail={"full_coverage": True, "deadtime_enabled": True, "skipped": 0},
                    )
                elif selection["skipped_static"]:
                    shrunk = (selection["cap"] is not None
                              and selection["nominal_cap"]
                              and selection["cap"] < selection["nominal_cap"])
                    if shrunk:
                        skip_reason = (
                            "Those windows were static (timeout, huddle, or dead ball) and were "
                            f"removed before the cap. The cap then dropped from {selection['nominal_cap']} "
                            f"to {selection['cap']} so this run does not spend more calls than the old "
                            "post-cap skip. detect_deadtime_fill_cap fills the original cap with live windows."
                        )
                    elif selection["fill_cap"]:
                        skip_reason = (
                            "Those windows were static (timeout, huddle, or dead ball) and were "
                            "removed before the cap. detect_deadtime_fill_cap is on, so the original "
                            "cap is filled with live windows."
                        )
                    else:
                        skip_reason = (
                            "Those windows were static (timeout, huddle, or dead ball). "
                            "They were removed before the coverage cap. Full coverage does not do this."
                        )
                    await log_agent_action(
                        game_id=game_id, organization_id=str(org_id), job_id=job_id,
                        phase="deadtime_skip", level="info",
                        action=(f"Dead-time skip: dropped {selection['skipped_static']} static "
                                f"window(s) before the coverage cap; {selection['analyzed']} left"),
                        reason=skip_reason,
                        detail={"skipped": selection["skipped_static"],
                                "after_skip": selection["after_skip"],
                                "analyzed": selection["analyzed"],
                                "capped": selection["capped"],
                                "cap": selection["cap"],
                                "nominal_cap": selection["nominal_cap"],
                                "fill_cap": selection["fill_cap"],
                                "full_coverage": False,
                                "motion_min": settings.DETECT_DEADTIME_MOTION_MIN},
                    )
                if selection["capped"]:
                    calls_per_seg = 3 if getattr(self, "_multipass", False) else 1
                    await log_agent_action(
                        game_id=game_id, organization_id=str(org_id), job_id=job_id,
                        phase="cost_guard", level="info",
                        action=(f"Cost guard: breaking down {len(batches)} of {selection['after_skip']} "
                                f"parts of the film (evenly spread across the whole game)"),
                        reason=f"To stay within budget I covered the whole game at lower density "
                               f"(~{len(batches) * calls_per_seg} AI looks). Re-run with Full coverage to break down every part.",
                        detail={"segments_analyzed": len(batches),
                                "segments_total": selection["after_skip"],
                                "segments_before_skip": len(raw_batches),
                                "estimated_calls": len(batches) * calls_per_seg},
                    )

                # Log a heartbeat roughly every 10% of batches so the live panel
                # shows steady progress without flooding the log.
                log_every = max(1, len(batches) // 10)
                failed_batches = 0
                completed = 0
                # Process segments concurrently (was one-at-a-time). Bounded by a
                # semaphore so we stay within API rate limits; deep mode runs fewer at
                # once because each segment makes 2-3 calls.
                concurrency = PARALLEL_VISION_DEEP if getattr(self, "_multipass", False) else PARALLEL_VISION_FAST
                sem = asyncio.Semaphore(concurrency)

                async def process_batch(batch_idx, batch):
                    nonlocal failed_batches, completed
                    async with sem:
                        try:
                            plays = await self._analyze_batch(batch, batch_idx, len(batches), sport)
                        except Exception as e:
                            failed_batches += 1
                            logger.warning(f"[ai_detect] Batch {batch_idx+1} failed: {e}")
                            await log_agent_action(
                                game_id=game_id, organization_id=str(org_id), job_id=job_id,
                                phase="vision_analysis", level="warn",
                                action=f"Part {batch_idx+1} of the film could not be read",
                                reason=f"This clip failed and was skipped so the rest of the film still gets "
                                       f"broken down. Cause: {str(e)[:200]}",
                                detail={"batch": batch_idx + 1},
                            )
                            return
                        all_plays.extend(plays)  # safe: no await between read and append (single-threaded loop)
                        completed += 1
                        logger.info(f"[ai_detect] Batch {batch_idx+1}/{len(batches)}: {len(plays)} plays")
                        if plays and (completed % log_every == 0 or completed == len(batches)):
                            confs = [p.get("confidence", 0) for p in plays]
                            avg_c = round(sum(confs) / len(confs), 2) if confs else None
                            await log_agent_action(
                                game_id=game_id, organization_id=str(org_id), job_id=job_id,
                                phase="vision_analysis", level="info",
                                action=f"Broke down {completed} of {len(batches)} parts of the film — {len(plays)} play(s) in the latest",
                                reason=f"Watching each play unfold across back-to-back frames. "
                                       f"Confidence on this clip: {confidence_band(avg_c)}.",
                                confidence=avg_c,
                                detail={"completed": completed, "total_batches": len(batches),
                                        "plays_in_batch": len(plays)},
                            )

                if self._use_batch_api and not getattr(self, "_multipass", False):
                    got, failed_batches = await self._analyze_fast_via_batch_api(
                        batches, sport, game_id, org_id, job_id)
                    all_plays.extend(got)
                else:
                    await asyncio.gather(*[process_batch(i, b) for i, b in enumerate(batches)])

                # More than half the windows failed (or every window failed):
                # raise so the failure path refunds the credit instead of
                # saving a thin "success". Half or fewer failed keeps the charge.
                _refund_why = refund_decision(extracted_frames=len(frame_paths),
                                   failed_batches=failed_batches, total_batches=len(batches))
                if _refund_why:
                    if _refund_why == "all_batches_failed":
                        raise RuntimeError(
                            f"All {len(batches)} analysis batches failed; refunding the analysis credit")
                    raise RuntimeError(
                        f"{failed_batches} of {len(batches)} analysis batches failed; "
                        f"refunding the analysis credit")

                # ── Deduplicate by time (within 5s = same play) ───────────
                deduped = self._deduplicate_plays(all_plays)
                # Derive yards/result from the down-and-distance progression — far more
                # reliable than reading yardage off a still frame.
                if sport in ("football", "flag_football"):
                    deduped = self._derive_from_sequence(deduped)
                    deduped = self._derive_field_position(deduped)

                    # ── Scoreboard score-delta reconciliation (football) ──────────
                    # Deterministic, no play-judging model call: lock scoring plays to the
                    # real score change the bug shows (+6 touchdown, +3 field goal, +1 PAT,
                    # +2 safety/two-point, +7/+8 the touchdown plus its try), mark a kick
                    # NO GOOD when the board stayed flat after it, and strip a phantom
                    # touchdown the board never credited. Only when a scoreboard is present
                    # (most raw Hudl film has none); plays with no readable score around them
                    # stay exactly as the model left them.
                    if (getattr(settings, "DETECT_FOOTBALL_SCORE_RECONCILE_ENABLED", True)
                            and self._has_scoreboard):
                        from backend.services import football_score_reconcile
                        # Read the score bug on its own off the frames already on disk (no
                        # re-extraction), cap-bounded. Fills self._bb_score_reads.
                        if (getattr(settings, "DETECT_SCORE_TIMELINE_ENABLED", True)
                                and not dry_run and frame_paths):
                            try:
                                await self._build_score_timeline(
                                    frame_paths, game_id, org_id, job_id,
                                    prompt=SCORE_TIMELINE_PROMPT_FB)
                            except Exception as e:
                                logger.warning(f"[ai_detect] football score-timeline pass failed: {e}")
                        deduped, frec = football_score_reconcile.reconcile(
                            deduped, getattr(self, "_bb_score_reads", []),
                            has_scoreboard=self._has_scoreboard, enabled=True,
                            synthesize=getattr(settings, "DETECT_FOOTBALL_SCORE_SYNTHESIZE_ENABLED", True))
                        if any(frec[k] for k in ("deltas_accepted", "touchdowns_set",
                                                 "field_goals_set", "pats_set", "two_point_set",
                                                 "safeties_set", "missed_kicks_set",
                                                 "phantom_td_fixed", "relaxed_mapped",
                                                 "synthesized", "unclear_points")):
                            _scores = (frec["touchdowns_set"] + frec["field_goals_set"]
                                       + frec["pats_set"] + frec["two_point_set"]
                                       + frec["safeties_set"])
                            await log_agent_action(
                                game_id=game_id, organization_id=str(org_id), job_id=job_id,
                                phase="score_reconcile", level="info",
                                action=(f"Locked {_scores} scoring play(s) to the scoreboard "
                                        f"({frec['touchdowns_set']} TD, {frec['field_goals_set']} FG, "
                                        f"{frec['pats_set']} PAT, {frec['two_point_set']} two-point, "
                                        f"{frec['safeties_set']} safety; {frec['relaxed_mapped']} on the "
                                        f"widened window); marked {frec['missed_kicks_set']} kick(s) no "
                                        f"good; corrected {frec['phantom_td_fixed']} phantom touchdown(s); "
                                        f"logged {frec['synthesized']} scoreboard-confirmed score(s) with "
                                        f"no detected play"),
                                reason=("Read the score bug across the whole game and set scoring "
                                        "outcomes from the real score change instead of a per-frame "
                                        "guess: up 6 is a touchdown, up 3 a field goal, up 1 an extra "
                                        "point, up 2 a safety or two-point try, up 7 or 8 the touchdown "
                                        "plus its try. Each score is attributed to a detected play on a "
                                        "strict then a widened window; a score with no detected play is "
                                        "logged as a scoreboard-confirmed score of the right value with "
                                        "the scorer left blank for you to confirm. A field goal or extra "
                                        "point the board did not credit is marked no good, and a play "
                                        "tagged a touchdown the board never credited is logged as a gain, "
                                        "both only when the board was read right after and stayed flat. "
                                        "Plays with no readable score stay exactly as detected."),
                                detail=frec,
                            )
                logger.info(f"[ai_detect] {len(all_plays)} raw → {len(deduped)} after dedup")

                # Basketball detection-artifact scrub: single-cam over-tags stoppages
                # as `timeout`. Hold timeouts to a confidence floor + a plausible cap
                # so a handful of real timeouts survive and the dead-ball noise doesn't.
                if sport == "basketball" and deduped:
                    deduped, dropped_to = self._sanitize_bb_events(deduped)
                    if dropped_to:
                        logger.info(
                            f"[ai_detect] basketball sanity: dropped {dropped_to} "
                            f"implausible timeout event(s)"
                        )
                    # POSSESSION ANCHOR: make offense/defense consistent with the
                    # direction of attack, per half — the reliable way to track
                    # possession on wide single-cam film. Deterministic when the coach
                    # set the scouted team's first-half attacking basket; else auto.
                    from backend.services.possession_anchor import anchor_sides
                    deduped, side_fixed = anchor_sides(
                        deduped, getattr(self, "_scout_attack_dir_h1", None))
                    if side_fixed:
                        _anchored = getattr(self, "_scout_attack_dir_h1", None)
                        await log_agent_action(
                            game_id=game_id, organization_id=str(org_id), job_id=job_id,
                            phase="possession_anchor", level="info",
                            action=f"Locked possession by direction of attack — corrected {side_fixed} play(s)",
                            reason=("Using the first-half attacking basket you set, offense/defense "
                                    "is derived from which basket the ball attacks (flipping at the "
                                    "half), so possession can't drift."
                                    if _anchored else
                                    "No attacking direction set, so I anchored each half to the "
                                    "direction that matched most reads and made the rest consistent. "
                                    "Set the scouted team's first-half basket for a locked result."),
                            detail={"corrected": side_fixed, "coach_direction": _anchored},
                        )

                    # ── Scoreboard score-delta reconciliation (make/miss + FT type) ──
                    # Deterministic, no model call: rewrite shot outcomes from the actual
                    # score change the bug shows (up 1 = free throw, 2/3 = field goal, no
                    # change = miss). Only when a scoreboard is present; shots with no
                    # readable score stay exactly as the model left them (often null).
                    if (getattr(settings, "DETECT_SCORE_RECONCILE_ENABLED", True)
                            and self._has_scoreboard):
                        from backend.services import score_reconcile
                        # Dedicated scoreboard-timeline pass: the busy detection call drops
                        # the per-frame score reads, so read the score bug on its own off the
                        # frames already on disk (no re-extraction), cap-bounded. Fills
                        # self._bb_score_reads that the reconciler below consumes.
                        if (getattr(settings, "DETECT_SCORE_TIMELINE_ENABLED", True)
                                and not dry_run and frame_paths):
                            try:
                                await self._build_score_timeline(frame_paths, game_id, org_id, job_id)
                            except Exception as e:
                                logger.warning(f"[ai_detect] score-timeline pass failed: {e}")
                        deduped, rec = score_reconcile.reconcile(
                            deduped, getattr(self, "_bb_score_reads", []),
                            has_scoreboard=self._has_scoreboard, enabled=True,
                            suppress_deadball=getattr(settings, "DETECT_DEADBALL_SUPPRESS_ENABLED", True),
                            freeze_s=getattr(settings, "DETECT_DEADBALL_FREEZE_S", 25.0),
                            synthesize=getattr(settings, "DETECT_SCORE_SYNTHESIZE_ENABLED", True))
                        # Drop dead-ball phantom field goals (inbounds / warmup shooting the
                        # detector confabulated during a stopped clock) so they are never saved
                        # as plays. The scoreboard, not a per-frame guess, is the spine.
                        if rec.get("suppressed"):
                            deduped = [p for p in deduped if not p.get("suppressed")]
                        if any(rec[k] for k in ("deltas_accepted", "made_set", "missed_set",
                                                "ft_type_fixed", "suppressed", "unclear_points",
                                                "relaxed_mapped", "synthesized_made")):
                            await log_agent_action(
                                game_id=game_id, organization_id=str(org_id), job_id=job_id,
                                phase="score_reconcile", level="info",
                                action=(f"Locked {rec['made_set']} make(s) and {rec['missed_set']} "
                                        f"miss(es) to the scoreboard ({rec['relaxed_mapped']} mapped on "
                                        f"the widened window); fixed {rec['ft_type_fixed']} "
                                        f"free-throw label(s); logged {rec['synthesized_made']} "
                                        f"scoreboard-confirmed make(s) with no detected shot; dropped "
                                        f"{rec['suppressed']} dead-ball phantom(s); flagged "
                                        f"{rec['unclear_points']} point(s) as play-unclear"),
                                reason=("Read the score bug across the whole game and set shot "
                                        "outcomes from the real score change instead of a per-frame "
                                        "guess: up 1 is a made free throw, up 2 or 3 a made field "
                                        "goal, no change plus a possession flip a miss. Each point is "
                                        "attributed to a detected shot on a strict then a widened time "
                                        "window; a point with no detected shot is logged as a "
                                        "scoreboard-confirmed make of the right value with the location "
                                        "and shooter left blank for you to confirm, so the make count is "
                                        "accurate without inventing a play. A field goal tagged while "
                                        "the clock was stopped can't be a live shot, so it's dropped; a "
                                        "point that posts during a long dead ball is kept as 'play "
                                        "unclear' rather than a made shot invented on a stopped-clock "
                                        "frame. Shots with no readable score stay flagged for your eyes, "
                                        "never guessed."),
                                detail=rec,
                            )

                # EAGLE EYE jersey pass (football): re-read jersey numbers off high-res
                # player crops so personnel is actually usable. Skipped on dry runs.
                # Mutates deduped in place before persist; failures never sink the run.
                if JERSEY_PASS_ENABLED and sport in ("football", "flag_football") and not dry_run and deduped:
                    try:
                        await self._read_jerseys(video_source, deduped, game_id, org_id, job_id)
                    except Exception as e:
                        logger.warning(f"[ai_detect] EAGLE EYE jersey pass failed: {e}")

                # GRADER (opt-in): technique grading on the highest-value plays. Like
                # EAGLE EYE it re-extracts each play at high res, then an Opus pass
                # grades execution (OL/DL win, QB read, tackle, coverage result) tied
                # to jersey. Mutates deduped in place; failures never sink the run.
                if getattr(self, "_grade", False) and sport in ("football", "flag_football", "basketball") and not dry_run and deduped:
                    try:
                        await self._grade_plays(video_source, deduped, game_id, org_id, job_id)
                    except Exception as e:
                        logger.warning(f"[ai_detect] play-grade pass failed: {e}")

                # ── Confidence + escalation accounting (UATP) ──────────────
                all_confs = [p.get("confidence", 0.8) for p in deduped]
                avg_conf = round(sum(all_confs) / len(all_confs), 2) if all_confs else None
                # Gray-band plays (kept but below the confident threshold) are flagged
                # for human review — the agent never presents them as fact.
                needs_review_count = sum(
                    1 for p in deduped
                    if (p["needs_review"] if p.get("needs_review") is not None
                        else p.get("confidence", 0.8) < ESCALATION_THRESHOLD)
                )

                # ── DRY RUN: simulate, never write (UATP staging mode) ─────
                if dry_run:
                    await log_agent_action(
                        game_id=game_id, organization_id=str(org_id), job_id=job_id,
                        phase="dry_run", level="success",
                        action=f"Preview complete (nothing saved) — would have saved {len(deduped)} play(s)",
                        reason=f"Preview only. No plays were saved. {needs_review_count} would be "
                               f"marked needs your eyes. Overall confidence: {confidence_band(avg_conf)}.",
                        confidence=avg_conf,
                        detail={"would_persist": len(deduped), "would_flag_for_review": needs_review_count,
                                "failed_batches": failed_batches},
                    )
                    return {"game_id": game_id, "plays_detected": 0, "dry_run": True,
                            "would_persist": len(deduped)}

                # ── Persist events ─────────────────────────────────────────
                if deduped:
                    async with AsyncSessionLocal() as db:
                        # Load organization_id. Guard: the game can be deleted mid-run
                        # (e.g. a coach deletes a test game while it analyzes); don't
                        # crash the whole run with "No row was found" — just stop, there
                        # is nothing to save to.
                        result = await db.execute(select(Game).where(Game.id == game_id))
                        g = result.scalar_one_or_none()
                        if g is None:
                            logger.warning(f"[ai_detect] game {game_id} vanished before persist; skipping save")
                            return {"game_id": game_id, "plays_detected": 0, "skipped": "game_deleted"}
                        org_id = g.organization_id

                        # PRESERVE PRIOR RUNS. A coach pays for every run and may want
                        # several takes (a Quick Test, then a Deep pass), so a re-run must
                        # NEVER silently lose the last run's plays. Snapshot the prior
                        # auto-detected plays into an AnalysisRunArchive, THEN clear them so
                        # the active game shows only this run (reports never double-count).
                        # The archived take stays restorable until the coach deletes it.
                        # Manually-tagged plays are never touched.
                        from sqlalchemy import delete as sa_delete
                        prior = (await db.execute(
                            select(Event).where(
                                Event.game_id == game_id,
                                Event.extra_data["auto_detected"].as_boolean() == True,
                            )
                        )).scalars().all()
                        if prior:
                            snap = [_serialize_event(e) for e in prior]
                            when = datetime.utcnow().strftime("%b %d, %I:%M %p").replace(" 0", " ")
                            db.add(AnalysisRunArchive(
                                game_id=game_id,
                                organization_id=org_id,
                                label=f"{len(prior)} plays · saved {when}",
                                play_count=len(prior),
                                plays=snap,
                            ))
                            await db.flush()
                            await db.execute(
                                sa_delete(Event).where(
                                    Event.game_id == game_id,
                                    Event.extra_data["auto_detected"].as_boolean() == True,
                                )
                            )
                            logger.info(f"[ai_detect] game {game_id}: archived prior run "
                                        f"({len(prior)} plays) before writing new run")

                        def _side(p):
                            s = (p.get("side") or "offense").lower().replace(" ", "_")
                            valid = ("offense", "defense", "special_teams", "transition")
                            return s if s in valid else "offense"

                        def _blitz(p):
                            # Event.blitz is VARCHAR, but the deep engine's post-snap
                            # pass returns a BOOLEAN. asyncpg rejects a bool for a
                            # varchar column, so normalize: no-blitz -> None, blitz ->
                            # the pressure-type label. Keeps the tendency engine's
                            # blitz math (which lowercases the string) working, and a
                            # plain string from the single-pass path passes through.
                            b = p.get("blitz")
                            if isinstance(b, bool):
                                return (p.get("pressure_type") or "Blitz") if b else None
                            return b

                        def _int(v):
                            # Integer columns: the model sometimes returns "3" or 3.0.
                            try:
                                s = str(v).strip()
                                return int(float(s)) if s not in ("", "None", "null") else None
                            except (ValueError, TypeError):
                                return None

                        def _s(v):
                            # VARCHAR columns: a stray bool/number would break asyncpg.
                            if v is None or isinstance(v, bool):
                                return None
                            return str(v)

                        def _b(v):
                            # BOOLEAN column: accept a bool or a "true"/"false" string.
                            if isinstance(v, str):
                                return v.strip().lower() in ("true", "yes", "1")
                            return bool(v)

                        def _f(v):
                            # FLOAT column (time_seconds): coerce or None; never a bool
                            # or garbage string that asyncpg would reject.
                            if v is None or isinstance(v, bool):
                                return None
                            try:
                                return float(v)
                            except (TypeError, ValueError):
                                return None

                        DEEP_FIELDS = (
                            # Football round 1
                            "run_direction", "run_concept", "pass_concept", "pass_depth",
                            "coverage_shell", "pressure_type", "play_description",
                            # Concept detection provenance (v2): how the concept was
                            # determined — model read vs recovered from description/signals.
                            "concept_confidence", "concept_source",
                            # Football round 2
                            "run_gap", "target_area", "motion_type", "receiver_alignment",
                            "corner_technique", "safety_rotation", "pressure_gap",
                            "linebacker_alignment", "tempo", "score_situation",
                            # Basketball
                            "attack_direction", "side_source",
                            "play_action", "shot_zone", "shot_type", "shot_distance_ft",
                            "screen_type", "ball_screen_position", "transition_type",
                            "paint_touch", "kick_out", "assist_type",
                            "defensive_scheme", "hedge_style", "help_defense", "deny_style", "press_trigger",
                            "score_margin", "quarter", "shot_clock_range",
                            # Scoreboard score-delta reconciliation provenance: how the
                            # make/miss was determined and the point value it locked.
                            "result_source", "result_verified", "points", "and_one",
                            # A point the board confirmed during a dead ball (play_unclear)
                            # or with no detected shot (synthesized). Persisted so the UI can
                            # badge them and the coach can confirm the detail.
                            "play_unclear", "synthesized",
                            # Football scoreboard attribution: the kind of score the board
                            # locked (scoring_type), that it is a confirmed scoring play, and
                            # a touchdown the board contradicted (logged as a gain).
                            "scoring_play", "scoring_type", "scoreboard_contradicted",
                            # Basketball inbound plays
                            "inbound_type", "inbound_side", "inbound_set", "inbound_primary_action",
                            "inbound_scorer_position", "inbound_defense_coverage",
                            "inbound_situation", "inbound_result_zone",
                            "oob_defense_coverage",
                            # Basketball zone/press/clutch/foul
                            "vs_zone", "zone_offense_action", "press_break_action",
                            "clutch_situation", "foul_drawn_action",
                            # Football moat fields
                            "is_play_action", "screen_subtype", "goal_line",
                            # Pre-snap micro-tells (tight/All-22 film)
                            "ol_stance", "ol_hand_weight", "ol_splits", "key_pre_snap_tell",
                            "db_leverage", "lb_depth_tell", "safety_depth_tell",
                            # Single-camera transparency (all sports)
                            "blind_spot",
                            # Player-level tracking (all sports)
                            "players", "primary_player_jersey",
                            # EAGLE EYE jersey provenance (high-res re-read)
                            "jersey_source", "jersey_confidence",
                            # Derivation provenance
                            "yards_source", "field_position_derived",
                            # Special teams deep extraction
                            "st_unit", "kick_direction", "kick_result", "return_scheme",
                            "coverage_result", "fg_distance_yds", "snap_quality",
                            "block_attempt", "st_fake",
                            # Multi-pass engine (pre/post-snap split + Opus verify)
                            "run_pass", "ball_carrier_jersey",
                            "confidence_presnap", "confidence_postsnap",
                            "verified", "verdict", "verify_note",
                            # Reconciler (v9): cross-field contradiction audit
                            "contradictions", "consistency_flag",
                            # Play-grade pass (opt-in technique grading)
                            "ol_grade", "dl_pressure_grade", "qb_read_grade",
                            "tackle_grade", "coverage_result", "unit_grades",
                            "player_grades", "grade_note", "grade_source",
                            # Basketball technique grades
                            "shot_selection_grade", "decision_grade",
                            "on_ball_defense_grade", "screen_grade",
                        )

                        # LEGAL JERSEY GUARD (basketball): HS numbers use only the
                        # digits 0-5 (0/00, 1-5, 10-15, 20-25, 30-35, 40-45, 50-55).
                        # A detected 6/7/8/9 is a misread — scrub it so an illegal
                        # number never reaches the play log or the scout engine.
                        if sport == "basketball":
                            def _legal_bb(n):
                                s = str(n or "").strip().lstrip("#")
                                return s.isdigit() and 1 <= len(s) <= 2 and all(c in "012345" for c in s)
                            for _p in deduped:
                                for _k in ("primary_player_jersey", "ball_carrier_jersey"):
                                    if _p.get(_k) is not None and not _legal_bb(_p[_k]):
                                        _p[_k] = None
                                _pl = _p.get("players")
                                if isinstance(_pl, list):
                                    _p["players"] = [pp for pp in _pl if _legal_bb(pp.get("jersey"))]

                        # CONCEPT RECOVERY (football): a null run/pass concept
                        # silently drops a tendency. Fill it from the play
                        # description the model already wrote, then structural
                        # signals — recording concept_source/confidence. A
                        # confident model read is preserved, never overwritten.
                        if sport in ("football", "flag_football"):
                            from backend.services.tendency_engine.concept_taxonomy import fill_concepts
                            for _p in deduped:
                                if (_p.get("side") or "offense").strip().lower() == "offense":
                                    fill_concepts(_p)

                        events = [
                            Event(
                                game_id=game_id,
                                organization_id=org_id,
                                # event_type is a NOT NULL string column. Coerce the
                                # basketball model read (a stray bool/number crashed the
                                # WHOLE run with asyncpg "invalid input ... expected str").
                                event_type=(_s(p.get("event_type")) or "shot") if sport == "basketball" else "play",
                                side=_side(p),
                                time_seconds=_f(p.get("time_seconds")),
                                down=_int(p.get("down")),
                                distance=_int(p.get("distance")),
                                field_position=_s(p.get("field_position")),
                                # First-class column that was being dropped pre-v9:
                                # the model reads the hash but it never persisted, so
                                # the tendency engine's hash_play_matrix was starving.
                                hash_position=_s(p.get("hash_position")),
                                formation=_s(p.get("formation")),
                                play_type=_s(p.get("play_type")),
                                defensive_front=_s(p.get("defensive_front")),
                                coverage=_s(p.get("coverage")),
                                blitz=_blitz(p),
                                result=_s(p.get("result")),
                                yards_gained=_int(p.get("yards_gained")),
                                personnel=_s(p.get("personnel")),
                                motion=_b(p.get("motion")),
                                # First-class player column (migration 013), still
                                # mirrored in extra_data for backward compatibility.
                                player=_s(p.get("primary_player_jersey") or p.get("ball_carrier_jersey")),
                                extra_data={
                                    "auto_detected": True,
                                    "confidence": p.get("confidence", 0.8),
                                    # UATP human-escalation: low-confidence reads are
                                    # surfaced for verification, not asserted as fact. A play
                                    # can also ask for review explicitly even at high
                                    # confidence (a scoreboard-confirmed make whose shooter
                                    # and location still need the coach's eyes).
                                    "needs_review": (p["needs_review"] if p.get("needs_review") is not None
                                                     else p.get("confidence", 0.8) < ESCALATION_THRESHOLD),
                                    **{k: p[k] for k in DEEP_FIELDS if p.get(k) is not None},
                                },
                            )
                            for p in deduped
                        ]
                        # RELIABILITY (QA-07): one malformed play row must not throw
                        # away a whole paid run. Insert each play in its own savepoint
                        # so a rejected row is dropped (and logged) instead of failing
                        # the entire commit and losing every good play with it. This
                        # stays INSIDE the outer transaction that already archived and
                        # cleared the prior run, so the prior run is never lost and
                        # reports never double-count.
                        saved = 0
                        dropped = 0
                        for ev in events:
                            try:
                                async with db.begin_nested():
                                    db.add(ev)
                                    await db.flush()
                                saved += 1
                            except Exception as row_err:
                                dropped += 1
                                try:
                                    db.expunge(ev)
                                except Exception:
                                    pass
                                logger.warning(f"[ai_detect] game {game_id}: dropped 1 "
                                               f"unsaveable play ({row_err})")
                        if saved == 0 and events:
                            # Nothing from the new run could be saved. Leave the game
                            # exactly as it was: roll back so the archive + prior-clear
                            # are undone and the prior run stays ACTIVE. No data moved.
                            await db.rollback()
                            logger.error(f"[ai_detect] game {game_id}: 0/{len(events)} "
                                         f"plays saveable; rolled back, prior run left intact")
                            total_plays = 0
                        else:
                            await db.commit()
                            total_plays = saved
                            if dropped:
                                logger.warning(f"[ai_detect] game {game_id}: committed "
                                               f"{saved} plays, dropped {dropped} unsaveable "
                                               f"(prior run preserved in archive)")

                # ── Human escalation trigger (UATP) ────────────────────────
                if needs_review_count > 0:
                    await log_agent_action(
                        game_id=game_id, organization_id=str(org_id), job_id=job_id,
                        phase="escalation", level="escalation",
                        action=f"{needs_review_count} play(s) need your eyes",
                        reason="I wasn't sure enough about these. I won't present them "
                               "as fact. Give them a quick check in the Play Log before you game-plan around them.",
                        confidence=avg_conf,
                        detail={"needs_review": needs_review_count, "total_plays": total_plays,
                                "threshold": ESCALATION_THRESHOLD},
                    )

                # ── Completion (UATP success + confidence flag) ────────────
                await log_agent_action(
                    game_id=game_id, organization_id=str(org_id), job_id=job_id,
                    phase="complete", level="success",
                    action=f"Breakdown complete — {total_plays} play(s) found",
                    reason=f"Overall confidence: {confidence_band(avg_conf)}. "
                           f"{total_plays - needs_review_count} I'm sure about, {needs_review_count} need your eyes."
                           + (f" {failed_batches} part(s) of the film were skipped." if failed_batches else ""),
                    confidence=avg_conf,
                    detail={"total_plays": total_plays, "needs_review": needs_review_count,
                            "failed_batches": failed_batches},
                )

                # ── Cost report (measured token usage -> $) ────────────────
                cost = self._cost_summary()
                per_play = round(cost["total_usd"] / total_plays, 4) if total_plays else None
                # P1a observability: how much of this run went to the Opus verify pass
                # (the dominant deep-mode cost). Lets Instinct tune the verify threshold
                # against recall with a real number instead of guessing.
                _opus = (cost.get("models", {}).get(self._model("verify"), {}) or {})
                opus_cost_share = (round((_opus.get("cost_usd") or 0) / cost["total_usd"], 3)
                                   if cost.get("total_usd") else 0.0)
                elapsed = round(time.monotonic() - getattr(self, "_t0", time.monotonic()), 1)
                film_secs = getattr(game, "duration_seconds", None)
                await log_agent_action(
                    game_id=game_id, organization_id=str(org_id), job_id=job_id,
                    phase="cost", level="info",
                    action=f"Run cost: ${cost['total_usd']} ({total_plays} plays"
                           + (f", ${per_play}/play" if per_play is not None else "")
                           + f", {elapsed}s)",
                    reason=(f"Measured API token usage for this {getattr(self, '_multipass', False) and 'deep' or 'fast'} run"
                            + (" with grading" if getattr(self, '_grade', False) else "")
                            + f". CODE_VERSION={CODE_VERSION}."),
                    detail={**cost, "per_play_usd": per_play,
                            "opus_cost_share": opus_cost_share,
                            "opus_calls": (_opus.get("calls") or 0),
                            "verify_threshold": VERIFY_CONFIDENCE_THRESHOLD,
                            "verify_cap_per_batch": MAX_VERIFY_PER_BATCH,
                            "grade": getattr(self, "_grade", False),
                            "mode": "deep" if getattr(self, "_multipass", False) else "fast",
                            # timeliness + film-quality context for the detection-quality gate
                            "elapsed_seconds": elapsed, "film_seconds": film_secs,
                            "analyzed_seconds": (int(seg_end - seg_start) if seg_start is not None
                                                 else int(duration)),
                            "segment": ([int(seg_start), int(seg_end)] if seg_start is not None else None),
                            "film_height": getattr(game, "film_height", None),
                            "film_width": getattr(game, "film_width", None),
                            "has_scoreboard": getattr(self, "_has_scoreboard", True),
                            **self._model_record()},
                )

        except Exception as e:
            # UATP failure transparency — say WHY, never fail silently.
            logger.error(f"[ai_detect] game {game_id} failed: {e}")
            await log_agent_action(
                game_id=game_id, organization_id=str(org_id), job_id=job_id,
                phase="error", level="error",
                action="Film breakdown stopped before finishing",
                reason=f"I hit an error and stopped rather than guess: {str(e)[:300]}",
            )
            # Reverse the coach's charge — a run that errored out delivered nothing,
            # so it must not count against their monthly cap.
            await self._refund_usage(job_id)
            raise
        finally:
            # Always restore game to ready
            async with AsyncSessionLocal() as db:
                await db.execute(update(Game).where(Game.id == game_id).values(status="ready"))
                await db.commit()

        logger.info(f"[ai_detect] game {game_id}: {total_plays} plays auto-detected")
        return {"game_id": game_id, "plays_detected": total_plays,
                "needs_review": needs_review_count, "avg_confidence": avg_conf,
                "cost": self._cost_summary()}

    async def _probe_duration(self, url: str, fallback: Optional[int] = None) -> float:
        """True duration via ffprobe (falls back to the DB value).

        Reads duration from format OR the stream/tags (some containers only carry it
        there), retries once for a transient read on a presigned URL, and, when it
        truly can't be determined, raises a DIAGNOSABLE error (ffprobe host + stderr)
        instead of the old opaque message. `-v error` (not quiet) so the reason is
        captured."""
        from backend.utils.media import duration_from_probe
        last_err = ""
        for attempt in (1, 2):
            try:
                proc = await asyncio.create_subprocess_exec(
                    # -rw_timeout bounds a stuck R2 read (microseconds) so a hung probe
                    # fails fast into the retry/fallback instead of blocking to the 90s wait.
                    "ffprobe", "-v", "error", "-rw_timeout", "30000000", "-print_format", "json",
                    "-show_format", "-show_streams", url,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                out, err = await asyncio.wait_for(proc.communicate(), timeout=90)
                last_err = (err.decode(errors="ignore") or "").strip()[-300:]
                dur = duration_from_probe(json.loads(out.decode() or "{}"))
                if dur > 0:
                    return dur
            except Exception as e:
                last_err = str(e)[:300]
                logger.warning(f"[ai_detect] ffprobe duration attempt {attempt} failed: {e}")
        if fallback:
            logger.warning(f"[ai_detect] ffprobe found no duration; using stored fallback {fallback}s")
            return float(fallback)
        try:
            from urllib.parse import urlparse
            host = urlparse(url).netloc or "?"
        except Exception:
            host = "?"
        raise RuntimeError(
            f"Could not determine video duration (ffprobe host={host}): "
            f"{last_err or 'no duration in format or streams'}")

    async def _extract_window(self, url: str, start: float, dur: float, win_dir: str, idx: int,
                              frames_per_window: int = FRAMES_PER_WINDOW):
        """Decode ONE short window into frames_per_window evenly-spaced frames.

        Returns (returncode, err_tail, pts_times) where pts_times are the REAL container
        timestamps of the emitted frames (from -copyts + showinfo). Those are the times
        the browser player seeks by, so using them keeps a click on a play landing on the
        right moment even on variable-frame-rate (Hudl) film. Falls back to the assumed
        even spacing upstream when the real times can't be trusted."""
        rate = frames_per_window / WINDOW_SIZE  # fps that spreads the frames across the whole window
        pattern = os.path.join(win_dir, f"w{idx:04d}_%06d.jpg")
        cmd = [
            "ffmpeg", "-y", "-ss", str(start), "-t", str(dur), "-i", url, "-copyts",
            # showinfo logs each emitted frame's real pts_time; -copyts keeps it absolute
            # (container time), so it matches the player's timeline on VFR film.
            # Long edge <= 1568. Sonnet 4.6's standard tier downscales anything
            # larger, so a 1600px frame was bytes the model never saw. Never upscales.
            "-vf", f"fps={rate:.5f},showinfo,{vision_scale_filter(SONNET_MAX_LONG_EDGE)}",
            "-q:v", "3", "-frames:v", str(frames_per_window), pattern,
        ]
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            _, err = await asyncio.wait_for(proc.communicate(), timeout=JOB_TIMEOUT)
            err_s = err.decode() if err else ""
            pts = [float(x) for x in re.findall(r"pts_time:([0-9.]+)", err_s)]
            return proc.returncode, err_s[-300:], pts
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            return -1, f"TIMEOUT window {idx} start={start}", []

    async def _extract_windows(self, url: str, total_duration: float, out_base: str,
                               frames_per_window: int = FRAMES_PER_WINDOW,
                               start_offset: Optional[float] = None,
                               end_limit: Optional[float] = None,
                               exclude: Optional[tuple] = None):
        """Parallel ranged extraction. Returns (path, time_seconds) tuples and stamps
        self._extract_diag so the DB proves coverage. Replaces the single fps=0.5 pass
        that timed out silently on long streams.

        start_offset/end_limit bound the analyzed span to a chosen segment (e.g. one
        quarter). `exclude`=(start,end) drops a middle gap (e.g. halftime, where the
        Hudl camera keeps rolling) so a coach never pays to analyze dead footage. Frame
        timestamps stay absolute, so downstream reads are unaffected."""
        windows = []
        segment = start_offset is not None or end_limit is not None
        lo = float(start_offset) if start_offset is not None else float(SKIP_START_SECONDS)
        hi = float(end_limit) if end_limit is not None else float(total_duration)
        # Full film skips the trailing sub-10s dead tail; a chosen segment is covered
        # to its exact end so the last plays in it are not dropped.
        tail = 0.5 if segment else 10.0
        # Split [lo, hi] around an excluded middle gap (halftime) into kept ranges.
        ranges = [(lo, hi)]
        if exclude:
            es, ee = float(exclude[0]), float(exclude[1])
            kept = []
            for a, b in ranges:
                if ee <= a or es >= b:          # gap doesn't overlap this range
                    kept.append((a, b))
                    continue
                if a < es:                       # keep the part before the gap
                    kept.append((a, min(es, b)))
                if ee < b:                       # keep the part after the gap
                    kept.append((max(ee, a), b))
            ranges = kept
        for a, b in ranges:
            start = a
            while start < b - tail:
                windows.append((start, min(WINDOW_SIZE, b - start)))
                start += WINDOW_SIZE

        # Safety cap: keep total frames under MAX_FRAMES by thinning density on long film.
        if windows and frames_per_window * len(windows) > MAX_FRAMES:
            frames_per_window = max(10, MAX_FRAMES // len(windows))
        self._frames_per_window = frames_per_window

        sem = asyncio.Semaphore(PARALLEL_JOBS)

        async def run(idx, s, d):
            async with sem:
                win_dir = os.path.join(out_base, f"window_{idx:04d}")
                os.makedirs(win_dir, exist_ok=True)
                rc, err, pts = await self._extract_window(url, s, d, win_dir, idx, frames_per_window)
                files = sorted(f for f in os.listdir(win_dir) if f.endswith(".jpg"))
                if rc != 0 or not files:
                    logger.error(f"[ai_detect] window {idx} FAILED rc={rc} frames={len(files)} start={s} err={err}")
                else:
                    logger.info(f"[ai_detect] window {idx} ok: {len(files)} frames @ {s}s")
                return (win_dir, s, rc, files, err, pts)

        results = await asyncio.gather(*[run(i, s, d) for i, (s, d) in enumerate(windows)], return_exceptions=True)

        frames, ok, failed, first_err, real_pts_windows = [], 0, 0, None, 0
        gap = WINDOW_SIZE / frames_per_window
        for r in results:
            if isinstance(r, Exception):
                failed += 1
                first_err = first_err or str(r)[:200]
                continue
            win_dir, wstart, rc, files, err, pts = r
            if rc != 0 or not files:
                failed += 1
                first_err = first_err or err
                continue
            ok += 1
            # Use the REAL container timestamps when they line up with the emitted frames
            # and are absolute (near this window's start) — this is what the player seeks
            # by, so it keeps clicks landing on the right moment on VFR film. Guarded so a
            # misbehaving -copyts silently falls back to the assumed even spacing.
            use_real = (len(pts) == len(files) and files and abs(pts[0] - wstart) <= 60.0)
            if use_real:
                real_pts_windows += 1
            for i, fn in enumerate(files):
                t = pts[i] if use_real else (wstart + i * gap)
                frames.append((os.path.join(win_dir, fn), t))

        frames.sort(key=lambda ft: ft[1])
        if len(frames) > MAX_FRAMES:
            step = len(frames) // MAX_FRAMES
            frames = frames[::step][:MAX_FRAMES]

        self._extract_diag = {
            "code_version": CODE_VERSION, "method": "parallel_windows",
            "windows_total": len(windows), "windows_ok": ok, "windows_failed": failed,
            "total_frames": len(frames), "ffmpeg_err": first_err,
            "real_pts_windows": real_pts_windows,  # windows timed by true container PTS
        }
        logger.info(f"[ai_detect] parallel extraction: {ok}/{len(windows)} windows ok, {len(frames)} frames")
        return frames

    def _extract_frames(self, video_source: str, output_dir: str, duration_seconds: Optional[int]):
        """
        Extract frames at scene changes, capturing each frame's REAL timestamp
        (parsed from ffmpeg showinfo). Returns a list of (path, time_seconds)
        sorted by time. Falls back to fixed-interval frames if scenes are sparse.
        """
        scene_frames_dir = os.path.join(output_dir, "scene")
        os.makedirs(scene_frames_dir, exist_ok=True)

        cmd = [
            "ffmpeg", "-y",
            "-ss", str(SKIP_START_SECONDS),
            "-i", video_source,
            "-vf", f"select='gt(scene,{SCENE_THRESHOLD})',showinfo",
            "-vsync", "vfr",
            "-q:v", "3",
            "-f", "image2",
            os.path.join(scene_frames_dir, "frame_%06d.jpg"),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        # showinfo logs one "pts_time:N" per emitted frame, in output order.
        pts_times = [float(x) for x in re.findall(r"pts_time:([0-9.]+)", result.stderr or "")]
        scene_files = sorted(
            os.path.join(scene_frames_dir, f) for f in os.listdir(scene_frames_dir) if f.endswith(".jpg")
        )
        frames = []
        for i, f in enumerate(scene_files):
            # -ss before -i resets PTS to ~0, so add the skip offset back.
            t = (pts_times[i] if i < len(pts_times) else i * FALLBACK_INTERVAL) + SKIP_START_SECONDS
            frames.append((f, t))

        # ALWAYS lay down a uniform interval grid and merge it with scene frames.
        # Scene-cut frames alone cluster on broadcast cuts/replays and miss most
        # snaps (a sparse 1-frame-per-11s on long film). The grid guarantees no
        # coverage gap larger than FALLBACK_INTERVAL so every snap window is sampled.
        scene_count = len(frames)
        interval_dir = os.path.join(output_dir, "interval")
        os.makedirs(interval_dir, exist_ok=True)
        # ffmpeg's fps filter needs a clean rate. "1/2.0" is REJECTED by ffmpeg;
        # pass an explicit decimal (e.g. 0.5 fps = one frame every 2s).
        rate = 1.0 / FALLBACK_INTERVAL
        logger.info(f"[ai_detect] {scene_count} scene frames — adding uniform grid at {rate:.4f} fps (every {FALLBACK_INTERVAL}s)")
        proc = subprocess.run([
            "ffmpeg", "-y", "-ss", str(SKIP_START_SECONDS), "-i", video_source,
            "-vf", f"fps={rate:.5f}", "-q:v", "3",
            os.path.join(interval_dir, "frame_%06d.jpg"),
        ], capture_output=True, text=True, timeout=1800)
        ifiles = sorted(
            os.path.join(interval_dir, f) for f in os.listdir(interval_dir) if f.endswith(".jpg")
        )
        logger.info(f"[ai_detect] uniform grid produced {len(ifiles)} interval frames")
        for i, f in enumerate(ifiles):
            frames.append((f, SKIP_START_SECONDS + i * FALLBACK_INTERVAL))

        frames.sort(key=lambda x: x[1])
        merged = len(frames)

        # Cap total frames to control cost; sample evenly across the game.
        if len(frames) > MAX_FRAMES:
            step = len(frames) // MAX_FRAMES
            frames = frames[::step][:MAX_FRAMES]

        # Persistent diagnostics (survive in the DB agent log; worker logs roll off).
        self._extract_diag = {
            "code_version": CODE_VERSION,
            "scene_frames": scene_count,
            "interval_frames": len(ifiles),
            "interval_rc": proc.returncode,
            "merged_pre_cap": merged,
            "final_frames": len(frames),
            "ffmpeg_err": ((proc.stderr or "")[-300:] if not ifiles else None),
        }
        return frames

    def _cluster_frames(self, frames: list, min_gap_seconds: float = CLUSTER_GAP_SECONDS) -> list:
        """Drop frames closer together than min_gap_seconds (same-moment duplicates)
        while preserving distinct play opportunities across the game.

        NOTE: frames here are (path, time_seconds) tuples — the real timestamp comes
        from ffmpeg showinfo, not the filename, so we cluster on the actual time.
        """
        if not frames:
            return frames
        ordered = sorted(frames, key=lambda ft: ft[1])
        kept = [ordered[0]]
        for ft in ordered[1:]:
            if ft[1] - kept[-1][1] >= min_gap_seconds:
                kept.append(ft)
        return kept

    def _encode_image_b64(self, img, *, original_path: Optional[str] = None, quality: int = 90) -> str:
        """JPEG bytes for a standard-tier image.

        When the frame already fits (long edge and visual-token budget), the
        original file bytes are sent. Re-encoding at quality 90 would throw
        away detail the model can still see. A crop has no original file, so
        it is encoded after the fit.
        """
        tw, th = fitted_size(img.size[0], img.size[1], SONNET_MAX_LONG_EDGE)
        if original_path and (tw, th) == (img.size[0], img.size[1]):
            with open(original_path, "rb") as f:
                return base64.standard_b64encode(f.read()).decode()
        import io
        from PIL import Image
        fitted = img if (tw, th) == img.size else img.resize((tw, th), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        fitted.save(buf, format="JPEG", quality=quality)
        return base64.standard_b64encode(buf.getvalue()).decode()

    def _overlay_crops(self, img, frame_no: int) -> list:
        """Lower and upper score-bug crops at native resolution, then fit to the
        standard tier. No 2x upscale: the model downscales anything over 1568 px,
        so enlarging the crop added no pixels it could see."""
        blocks: list = []
        w, h = img.size
        regions = [("lower", (0, int(h * 0.74), w, h)), ("upper", (0, 0, w, int(h * 0.16)))]
        for label, box in regions:
            crop = img.crop(box)
            data = self._encode_image_b64(crop)
            blocks.append({"type": "text", "text": f"Frame {frame_no} {label} score/overlay crop:"})
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}})
        return blocks

    def _overlay_crops_hires(self, img, frame_no: int) -> list:
        """Score-bug crops for a high-res scoreboard model, only with
        SCOREBOARD_CROP_HIRES on: the same lower and upper regions, enlarged
        HIRES_CROP_UPSCALE times, then fitted to the high-res tier (long edge
        2576 px, 4784 visual tokens). The frames are extracted at 1568 px, so
        the enlargement adds no detail the source lacks; it only lets the model
        look at the digits at a larger size. Real extra detail needs a
        higher-resolution source frame. Same labels and layout as _overlay_crops."""
        import io
        from PIL import Image
        edge, toks = vision_tokens.tier_limits(vision_tokens.HIGH_RES_TIER)
        blocks: list = []
        w, h = img.size
        regions = [("lower", (0, int(h * 0.74), w, h)), ("upper", (0, 0, w, int(h * 0.16)))]
        for label, box in regions:
            crop = img.crop(box)
            big = (crop.size[0] * HIRES_CROP_UPSCALE, crop.size[1] * HIRES_CROP_UPSCALE)
            tw, th = fitted_size(big[0], big[1], edge, toks)
            out = crop.resize((tw, th), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            out.save(buf, format="JPEG", quality=90)
            data = base64.standard_b64encode(buf.getvalue()).decode()
            blocks.append({"type": "text", "text": f"Frame {frame_no} {label} score/overlay crop:"})
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}})
        return blocks

    def _overlay_crop_blocks(self, path: str, frame_no: int) -> list:
        """The two score-bug crops (upper + lower) for one frame. These exist only
        to read a broadcast score graphic, so they are skipped entirely on film
        with no scoreboard (see _frame_blocks)."""
        try:
            from PIL import Image
            img = Image.open(path).convert("RGB")
            try:
                tier = vision_tokens.send_tier(
                    self._scoreboard_model(),
                    hires_opt_in=bool(getattr(settings, "SCOREBOARD_CROP_HIRES", False)))
                if tier == vision_tokens.HIGH_RES_TIER:
                    return self._overlay_crops_hires(img, frame_no)
                return self._overlay_crops(img, frame_no)
            finally:
                img.close()
        except Exception as e:
            logger.warning(f"[ai_detect] overlay crop failed for {path}: {e}")
            return []

    def _frame_blocks(self, path: str, frame_no: int) -> list:
        """Content blocks for one frame sent to Sonnet: the full image at a long
        edge of 1568 px or less, plus the two score-bug crops WHEN this film has a
        scoreboard. On scoreboard-less film the crops are dropped.
        """
        from PIL import Image
        blocks = []
        img = Image.open(path).convert("RGB")
        try:
            blocks.append({"type": "image", "source": {
                "type": "base64", "media_type": "image/jpeg",
                "data": self._encode_image_b64(img, original_path=path)}})
            if getattr(self, "_has_scoreboard", True):
                try:
                    blocks.extend(self._overlay_crops(img, frame_no))
                except Exception as e:
                    logger.warning(f"[ai_detect] overlay crop failed for {path}: {e}")
        finally:
            img.close()
        return blocks

    def _frame_content(self, batch) -> list:
        """Shared Claude content blocks for a batch (full frame + score-overlay
        crops). Built once and reused across multi-pass calls — same images.

        One unreadable frame is skipped. The rest of the window is still sent,
        and frame numbers stay aligned with the original batch so a timestamp
        lookup does not shift.
        """
        content = []
        for i, (path, t) in enumerate(batch):
            try:
                blocks = self._frame_blocks(path, i + 1)
            except Exception as e:
                logger.warning(f"[ai_detect] skipping unreadable frame {path}: {e}")
                continue
            if not blocks:
                continue
            content.append({"type": "text", "text": f"Frame {i + 1} (timestamp {int(t)}s):"})
            content.extend(blocks)
        return content

    async def _probe_scoreboard(self, frame_paths: list) -> bool:
        """One cheap call to decide whether this film has a visible scoreboard/score
        bug. Samples a few frames from the MIDDLE of the film (skips pregame), sends
        only the score-bug crops, and asks yes/no. Returns True on any doubt or
        error (keep the crops — the safe default). A True->drop-crops mistake would only
        cost tokens; a False->drop-crops mistake would lose down/distance, so we bias to
        True."""
        if not frame_paths:
            return True
        n = len(frame_paths)
        idxs = sorted({min(n - 1, int(n * f)) for f in (0.25, 0.5, 0.75)})
        content: list = [{"type": "text", "text":
            "Below are crops of the top and bottom overlay strips of a few frames "
            "from ONE game film. Question: does this film have a visible on-screen "
            "SCOREBOARD / score bug showing numbers (team score, game or shot clock, or "
            "down and distance)? A plain gym or field with no graphic overlay is NO. "
            "Answer ONLY JSON: {\"scoreboard\": true} or {\"scoreboard\": false}."}]
        for i in idxs:
            content.extend(self._overlay_crop_blocks(frame_paths[i][0], i + 1))
        import anthropic
        async with anthropic.AsyncAnthropic(api_key=settings.ANTHROPIC_API_KEY,
                                            timeout=DETECT_TIMEOUT_S, max_retries=1) as client:
            parsed = await self._scoreboard_call(
                client, content, max_tokens=50,
                system=self._cached_system(
                    "You decide only whether game film has a visible scoreboard graphic. "
                    "Reply with the JSON asked for and nothing else."))
        val = parsed.get("scoreboard")
        # Only an explicit False turns off the crops; anything else keeps them.
        return not (val is False)

    # ── EAGLE EYE jersey reader ──────────────────────────────────────────────
    async def _extract_hires_frame(self, url: str, ts: float, out_path: str,
                                   width: int = JERSEY_HIRES_WIDTH) -> bool:
        """Grab ONE frame at `ts`, scaled to `width` wide (far higher than the 1600px
        bulk pass) so a jersey number survives the crop and Vision's downscale."""
        cmd = ["ffmpeg", "-y", "-ss", str(max(0.0, ts)), "-i", url, "-frames:v", "1",
               "-vf", f"scale={width}:-2", "-q:v", "2", out_path]
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            await asyncio.wait_for(proc.communicate(), timeout=60)
            return os.path.exists(out_path) and os.path.getsize(out_path) > 0
        except asyncio.TimeoutError:
            proc.kill(); await proc.communicate(); return False

    def _player_crop_blocks(self, path: str, label: str, fit_for: Optional[str] = None) -> list:
        """From a high-res frame, drop the sky + near foreground and split the player
        band into two overlapping left/right tiles (the center is covered by both).
        The high-res extraction carries the detail; tiling puts the jersey on more pixels.

        ``fit_for`` (the jersey pass) names the model the tiles go to. A standard-tier
        model, or no model (the grade pass), gets the tiles unresized, exactly as
        before. A high-res model gets them fitted to the standard tier, the pixels
        Sonnet 4.6 sees today, unless JERSEY_TILE_HIRES opts in to the high-res tier."""
        blocks = []
        try:
            import io
            from PIL import Image
            img = Image.open(path).convert("RGB")
            w, h = img.size
            band = img.crop((0, int(h * 0.12), w, int(h * 0.90)))  # players live mid-frame
            bw, bh = band.size
            # Two overlapping tiles (center covered by both) at 2x — we lean on dense
            # temporal sampling (many frames) rather than more tiles for the read.
            for tlabel, box in (("left", (0, 0, int(bw * 0.60), bh)),
                                ("right", (int(bw * 0.40), 0, bw, bh))):
                crop = band.crop(box)
                # NO upscale: the model downsamples to ~1568px anyway, so upscaling
                # only burns memory (this OOM-killed the worker) for zero added detail.
                # The tile already zooms the jersey; the high-res extraction carries the detail.
                if fit_for and vision_tokens.model_tier(fit_for) == vision_tokens.HIGH_RES_TIER:
                    edge, toks = vision_tokens.tier_limits(vision_tokens.send_tier(
                        fit_for, hires_opt_in=bool(getattr(settings, "JERSEY_TILE_HIRES", False))))
                    tw, th = fitted_size(crop.size[0], crop.size[1], edge, toks)
                    if (tw, th) != crop.size:
                        resized = crop.resize((tw, th), Image.Resampling.LANCZOS)
                        crop.close()
                        crop = resized
                buf = io.BytesIO()
                crop.save(buf, format="JPEG", quality=90)
                crop.close()
                data = base64.standard_b64encode(buf.getvalue()).decode()
                blocks.append({"type": "text", "text": f"{label} - {tlabel} zoom:"})
                blocks.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}})
            band.close()
            img.close()
        except Exception as e:
            logger.warning(f"[ai_detect] jersey crop failed for {path}: {e}")
        return blocks

    @staticmethod
    def _legal_football_jersey(n) -> bool:
        s = str(n or "").strip().lstrip("#")
        return s.isdigit() and 1 <= len(s) <= 2 and 0 <= int(s) <= 99

    def _apply_jersey_reads(self, play: dict, resp: dict) -> bool:
        """Merge a high-res jersey read into a play. Upgrades the low-confidence bulk
        read; only accepts numbers at/above the confidence floor (never a guess).
        Returns True if the play's primary jersey was set/updated."""
        if not resp:
            return False
        good = [p for p in (resp.get("players") or [])
                if self._legal_football_jersey(p.get("jersey"))
                and (p.get("confidence") or 0) >= JERSEY_MIN_CONFIDENCE]
        if good:
            play["players"] = [{"jersey": str(p["jersey"]).strip().lstrip("#"),
                                "team": p.get("team"), "role": p.get("role"),
                                "confidence": p.get("confidence")} for p in good]
        pj = resp.get("primary_jersey")
        if self._legal_football_jersey(pj) and (resp.get("primary_confidence") or 0) >= JERSEY_MIN_CONFIDENCE:
            num = str(pj).strip().lstrip("#")
            play["primary_player_jersey"] = num
            play["ball_carrier_jersey"] = num
            play["jersey_source"] = "eagle_eye"
            play["jersey_confidence"] = resp.get("primary_confidence")
            return True
        return False

    # ── GRADER (opt-in technique grading) ──────────────────────────────────
    async def _grade_one_play(self, client, video_source: str, play: dict, tmpdir: str, idx: int):
        """Grade ONE play's execution off high-res player crops. Returns
        (vision_response_dict, frames_extracted_count)."""
        ts = play.get("time_seconds")
        if ts is None:
            return {}, 0
        content, got = [], 0
        for fi in range(GRADE_FRAMES_PER_PLAY):
            fp = os.path.join(tmpdir, f"grade_{idx}_{fi}.jpg")
            when = float(ts) - GRADE_LEAD + fi * GRADE_FRAME_STRIDE
            if await self._extract_hires_frame(video_source, when, fp, width=GRADE_WIDTH):
                content.append({"type": "text", "text": f"Moment {fi + 1}:"})
                content.extend(self._player_crop_blocks(fp, f"Moment {fi + 1}"))
                got += 1
                try:
                    os.remove(fp)  # free the high-res frame from disk right after cropping
                except OSError:
                    pass
        if not got:
            return {}, 0
        if getattr(self, "_sport", "") == "basketball":
            ctx = {k: play.get(k) for k in ("play_action", "result", "shot_zone", "shot_type", "defensive_scheme")}
            gprompt = GRADE_PROMPT_BASKETBALL
        else:
            ctx = {k: play.get(k) for k in ("down", "distance", "play_type", "run_pass",
                                            "formation", "personnel", "coverage")}
            gprompt = GRADE_PROMPT
        content.append({"type": "text", "text": "PLAY CONTEXT:\n" + json.dumps(ctx, default=str)})
        return await self._vision_json(client, self._model("grade"), content, max_tokens=1024,
                                       system=self._cached_system(gprompt), stage="grade"), got

    @staticmethod
    def _apply_grade(play: dict, resp: dict) -> bool:
        """Write technique grades onto the play (never overwrites with null). Handles
        both football (ol/dl/qb/tackle/coverage) and basketball (shot-selection/decision/
        on-ball-defense/screen) grade keys. Returns True if anything was applied."""
        if not resp:
            return False
        applied = False
        for k in ("ol_grade", "dl_pressure_grade", "qb_read_grade", "tackle_grade", "coverage_result",
                  "shot_selection_grade", "decision_grade", "on_ball_defense_grade", "screen_grade"):
            v = resp.get(k)
            if v:
                play[k] = v
                applied = True
        pg = resp.get("player_grades")
        if isinstance(pg, list) and pg:
            play["player_grades"] = pg
            applied = True
        if applied:
            if resp.get("note"):
                play["grade_note"] = resp["note"]
            play["grade_source"] = "grader_v1"
            units = (("OL", "ol_grade"), ("DL", "dl_pressure_grade"), ("QB", "qb_read_grade"),
                     ("SHOT", "shot_selection_grade"), ("DEC", "decision_grade"), ("DEF", "on_ball_defense_grade"))
            play["unit_grades"] = {u: play.get(g) for u, g in units if play.get(g)}
        return applied

    async def _grade_plays(self, video_source: str, plays: list, game_id, org_id, job_id) -> int:
        """Technique-grading pass. Re-extracts the highest-value plays at high res and
        an Opus pass grades execution tied to jersey. Mutates plays in place; failures
        never sink the run. Resolution-gated like EAGLE EYE."""
        import tempfile
        import anthropic
        fh = getattr(self, "_film_height", None)
        if fh and fh < 720:
            logger.info(f"[ai_detect] GRADER skipped: film is {fh}p (<720p) — technique is not gradable.")
            return 0
        # Grade the plays that matter most first (scoring / explosive / 3rd-4th down).
        def _priority(p):
            res = (p.get("result") or "").lower()
            s = 0
            # Football: scoring / explosive / 3rd-4th down.
            if res in ("touchdown", "turnover", "sack"):
                s += 3
            if p.get("down") in (3, 4):
                s += 2
            y = p.get("yards_gained")
            if isinstance(y, (int, float)) and abs(y) >= 15:
                s += 2
            # Basketball: shots, turnovers, steals, blocks, late-clock possessions.
            if (p.get("event_type") or "").lower() in ("shot", "turnover", "steal", "block"):
                s += 2
            if "late" in (p.get("shot_clock_range") or "").lower():
                s += 1
            return s
        candidates = sorted([p for p in plays if p.get("time_seconds") is not None],
                            key=_priority, reverse=True)[:MAX_GRADE_PLAYS]
        if not candidates:
            return 0
        await log_agent_action(
            game_id=game_id, organization_id=str(org_id), job_id=job_id,
            phase="play_grade", level="info",
            action=f"Technique grading pass on {len(candidates)} plays",
            reason="Grading execution (OL/DL win, QB read, tackle, coverage result) on the highest-value plays, tied to jersey where the film allows.",
        )
        stats = {"graded": 0}
        # `async with` closes the client's connection pool when the grading pass
        # ends, instead of leaking it for the life of the worker.
        async with anthropic.AsyncAnthropic(api_key=settings.ANTHROPIC_API_KEY,
                                            timeout=DETECT_TIMEOUT_S, max_retries=DETECT_MAX_RETRIES) as client:
            sem = asyncio.Semaphore(GRADE_PARALLEL)
            with tempfile.TemporaryDirectory() as tmp:
                async def run(i, p):
                    async with sem:
                        try:
                            resp, got = await self._grade_one_play(client, video_source, p, tmp, i)
                            if got and self._apply_grade(p, resp):
                                stats["graded"] += 1
                        except Exception as e:
                            logger.warning(f"[ai_detect] grade failed play {i}: {e}")
                await asyncio.gather(*[run(i, p) for i, p in enumerate(candidates)], return_exceptions=True)
        await log_agent_action(
            game_id=game_id, organization_id=str(org_id), job_id=job_id,
            phase="play_grade", level="success" if stats["graded"] else "warning",
            action=f"Graded {stats['graded']} of {len(candidates)} plays",
            reason=("Per-play technique grades written to the play log."
                    if stats["graded"] else "No plays could be graded from this film/angle."),
            detail=stats,
        )
        return stats["graded"]

    async def _read_jerseys_for_play(self, client, video_source: str, play: dict, tmpdir: str, idx: int):
        """Returns (vision_response_dict, frames_extracted_count)."""
        ts = play.get("time_seconds")
        if ts is None:
            return {}, 0
        content, got = [], 0
        # Sample a window from just before the snap through the early run so we catch
        # the instant a number faces the camera and isn't motion-blurred.
        for fi in range(JERSEY_FRAMES_PER_PLAY):
            fp = os.path.join(tmpdir, f"jrsy_{idx}_{fi}.jpg")
            when = float(ts) - JERSEY_LEAD + fi * JERSEY_FRAME_STRIDE
            if await self._extract_hires_frame(video_source, when, fp):
                content.append({"type": "text", "text": f"Moment {fi + 1}:"})
                content.extend(self._player_crop_blocks(fp, f"Moment {fi + 1}",
                                                        fit_for=self._model("jersey")))
                got += 1
        if not got:
            return {}, 0
        return await self._vision_json(client, self._model("jersey"), content, max_tokens=1024,
                                       system=self._cached_system(JERSEY_PROMPT), stage="jersey"), got

    async def _read_jerseys(self, video_source: str, plays: list, game_id, org_id, job_id) -> int:
        """EAGLE EYE pass: re-read jerseys off high-res player crops for up to
        MAX_JERSEY_PLAYS plays. Mutates plays in place. Reports a real breakdown into
        the Film Assistant log (worker stdout is unreliable). Returns primary reads."""
        import tempfile
        import anthropic  # imported locally elsewhere; needs its own import in this method
        # Low-res guard: EAGLE EYE re-extracts at high width, but you cannot upscale
        # detail out of sub-HD film — a 360p jersey number is ~15px of blur. Skip the
        # (expensive) pass and tell the coach to re-ingest in HD instead of burning
        # API calls reading numbers that physically aren't there.
        fh = getattr(self, "_film_height", None)
        if fh and fh < 720:
            logger.info(f"[ai_detect] EAGLE EYE skipped: film is {fh}p (<720p). Jersey numbers "
                        f"are unreadable at this resolution — re-ingest in HD.")
            try:
                await log_agent_action(
                    action="eagle_eye_skipped_lowres", game_id=str(game_id),
                    organization_id=str(org_id), job_id=job_id, phase="detect",
                    reason=(f"Film is {fh}p. Jersey numbers render too small to read; skipping the "
                            f"high-res pass. Re-ingest this game in 720p+ for player-level tracking."),
                    level="warning", detail={"film_height": fh},
                )
            except Exception:
                pass
            return 0
        candidates = [p for p in plays if p.get("time_seconds") is not None][:MAX_JERSEY_PLAYS]
        if not candidates:
            return 0
        logger.info(f"[ai_detect] EAGLE EYE jersey pass starting on {len(candidates)} plays")
        await log_agent_action(
            game_id=game_id, organization_id=str(org_id), job_id=job_id,
            phase="jersey_read", level="info",
            action=f"EAGLE EYE jersey pass: high-res re-read on {len(candidates)} plays",
            reason="Re-extracting each play at high resolution and zooming on the players to read numbers the wide bulk frame is too small to catch.",
        )
        stats = {"extracted": 0, "model_saw": 0, "accepted": 0}
        # `async with` closes the client's connection pool when the pass ends,
        # instead of leaking it for the life of the worker.
        async with anthropic.AsyncAnthropic(api_key=settings.ANTHROPIC_API_KEY,
                                            timeout=DETECT_TIMEOUT_S, max_retries=DETECT_MAX_RETRIES) as client:
            sem = asyncio.Semaphore(JERSEY_PARALLEL)
            with tempfile.TemporaryDirectory() as tmp:
                async def run(i, p):
                    async with sem:
                        try:
                            resp, got = await self._read_jerseys_for_play(client, video_source, p, tmp, i)
                            if got:
                                stats["extracted"] += 1
                            seen = [pp.get("jersey") for pp in (resp.get("players") or [])]
                            seen.append(resp.get("primary_jersey"))
                            if any(str(n or "").strip() for n in seen):
                                stats["model_saw"] += 1
                            if self._apply_jersey_reads(p, resp):
                                stats["accepted"] += 1
                        except Exception as e:
                            logger.warning(f"[ai_detect] jersey read failed play {i}: {e}")
                await asyncio.gather(*[run(i, p) for i, p in enumerate(candidates)], return_exceptions=True)
        n = len(candidates)
        # Honest, IN-APP diagnosis of exactly where the pass succeeds or fails, so we
        # never have to guess from the (unreliable) worker logs again.
        if stats["accepted"]:
            diag = f"Read a jersey number on {stats['accepted']} of {n} plays."
        elif stats["extracted"] == 0:
            diag = "Could not extract high-res frames for these plays (a video/format issue), so no jerseys were read."
        elif stats["model_saw"] == 0:
            diag = ("High-res crops were extracted, but not a single number was legible even zoomed in. That is a "
                    "film-resolution limit, a wide press-box/sideline angle simply doesn't carry enough pixels on the "
                    "jersey. A tighter end-zone or sideline angle is what unlocks jersey reading.")
        else:
            diag = (f"The model made out a number on {stats['model_saw']} plays, but none cleared the confidence bar, "
                    "so nothing was accepted rather than guessed at.")
        await log_agent_action(
            game_id=game_id, organization_id=str(org_id), job_id=job_id,
            phase="jersey_read", level=("success" if stats["accepted"] else "info"),
            action=f"EAGLE EYE jersey read: {stats['accepted']}/{n} plays got a number",
            reason=diag, detail=stats,
        )
        logger.info(f"[ai_detect] EAGLE EYE {stats}")
        return stats["accepted"]

    @staticmethod
    def _loads_object(raw: str):
        """(object, parsed). parsed is False when the text is not a JSON object."""
        raw = (raw or "").strip()
        if "```" in raw:
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]
        raw = raw.strip()
        try:
            val = json.loads(raw)
        except Exception:
            return {}, False
        if not isinstance(val, dict):
            return {}, False
        return val, True

    @staticmethod
    def _parse_json(raw: str) -> dict:
        val, _ok = AiDetectWorker._loads_object(raw)
        return val

    def _scoreboard_model(self) -> str:
        """Sonnet unless a flag says otherwise for this run. scoreboard_model_next
        (the next scoreboard model) wins over scoreboard_haiku."""
        nxt = self._run_model_map().get("scoreboard_next")
        if nxt:
            return nxt
        if getattr(self, "_scoreboard_haiku", False):
            return HAIKU_SCOREBOARD_MODEL
        name = (getattr(settings, "DETECT_SCOREBOARD_MODEL", "") or "").strip()
        return name or DETECT_MODEL

    def _scoreboard_fallback_model(self) -> str:
        """The one model a scoreboard read is retried on (Malcolm addendum 5).

        A fast scoreboard read (Haiku, or SCOREBOARD_MODEL_NEXT_ID) is re-read once
        on this model when its reply is not valid JSON, or, with
        scoreboard_model_next on, when the slice fails the score-delta check.
        It is DETECT_SCOREBOARD_MODEL when that setting is set, otherwise the
        module constant DETECT_MODEL (claude-sonnet-4-6). It never follows
        detect_model_next, so turning on the next detection model does not move
        the retry. model_tiering.resolve_run_models()["scoreboard_sonnet"]
        resolves the same value from settings, and the run's model record logs
        it as scoreboard_fallback_model. When the read model is already this
        model, there is no retry.
        """
        name = (getattr(settings, "DETECT_SCOREBOARD_MODEL", "") or "").strip()
        return name or DETECT_MODEL

    # ── per-stage models (film eval chunk 2) ────────────────────────────────
    def _run_model_map(self) -> dict:
        m = getattr(self, "_run_models", None)
        if m is None:
            m = model_tiering.resolve_run_models(settings, {})   # flags off: today's ids
        return m

    def _model(self, stage: str) -> str:
        """Model id for a stage this run. Flags off: today's module constants."""
        return self._run_model_map()[stage]

    def _model_record(self) -> dict:
        """What the agent log and cost block record about this run's models."""
        m = self._run_model_map()
        return {"model_flags": dict(m.get("flags") or {}),
                "stage_models": {k: m[k] for k in ("detect", "jersey", "verify", "grade")},
                "scoreboard_model": self._scoreboard_model(),
                "scoreboard_fallback_model": self._scoreboard_fallback_model(),
                # Chunk 3 waste-cut flags as this run read them (review fix L2), and
                # how many messy compact replies were repaired (chunk 4).
                "waste_cut_flags": {
                    "detect_compact_json": bool(getattr(self, "_compact_json", False)),
                    "detect_verify_shared_prefix": bool(getattr(self, "_verify_shared_prefix", False)),
                    "report_computed_stats": bool(getattr(self, "_report_computed_stats", False)),
                },
                "compact_repairs": dict(getattr(self, "_compact_problems", None) or {})}

    def _request_kwargs(self, model: str, max_tokens: int, content: list,
                        system: Optional[list], stage: Optional[str]) -> dict:
        """messages.create kwargs. For 4.x models: exactly today's
        model / max_tokens / messages / system. For 5.x: thinking and effort go in
        extra_body (the pinned SDK 0.40 has no named argument for them) and
        max_tokens gets thinking headroom (model_tiering.request_fields)."""
        extra, mt = model_tiering.request_fields(model, stage, settings, max_tokens)
        kwargs = dict(model=model, max_tokens=mt,
                      messages=[{"role": "user", "content": content}])
        if system:
            kwargs["system"] = system
        if extra:
            kwargs["extra_body"] = extra
        return kwargs

    def _batch_params(self, model: str, max_tokens: int, content: list, system, stage: str) -> dict:
        """Message Batches params. 4.x: today's dict. 5.x: thinking and effort inline."""
        extra, mt = model_tiering.request_fields(model, stage, settings, max_tokens)
        ttl = (getattr(settings, "DETECT_BATCH_CACHE_TTL", "5m") or "5m").strip()
        if ttl == "1h":
            # Batches run longer than 5 minutes, so a 5-minute cache entry often
            # expires before the next request of the same batch (or the verify
            # batch) reads it. Default "5m" sends no ttl key: today's bytes.
            system = self._ttl_blocks(system, ttl)
            content = self._ttl_blocks(content, ttl)
        params = {"model": model, "max_tokens": mt, "system": system,
                  "messages": [{"role": "user", "content": content}]}
        params.update(extra)
        return params

    @staticmethod
    def _ttl_blocks(blocks, ttl: str):
        """Copy of ``blocks`` with ``ttl`` added to every cache_control (DETECT_BATCH_CACHE_TTL)."""
        if not isinstance(blocks, list):
            return blocks
        return [{**b, "cache_control": {**b["cache_control"], "ttl": ttl}}
                if isinstance(b, dict) and isinstance(b.get("cache_control"), dict) else b
                for b in blocks]

    def _record_vision_checked(self, model: str, response, *, batch: bool = False):
        self._track_usage(model, getattr(response, "usage", None), batch=batch)
        if getattr(response, "stop_reason", None) == "max_tokens":
            logger.warning("[ai_detect] vision response hit max_tokens — output truncated; "
                           "some plays in this window may be lost.")
        return self._loads_object(self._first_text(response))

    async def _vision_json_checked(self, client, model: str, content: list, max_tokens: int = 4096,
                                   system: Optional[list] = None, stage: Optional[str] = None):
        kwargs = self._request_kwargs(model, max_tokens, content, system, stage)
        response = await client.messages.create(**kwargs)
        return self._record_vision_checked(model, response)

    async def _scoreboard_call(self, client, content: list, max_tokens: int, system,
                               batch: Optional[list] = None) -> dict:
        """Scoreboard read. Default model is Sonnet. A fast-model reply that is not
        valid JSON is retried once on Sonnet. With scoreboard_model_next on and a
        timeline ``batch`` given, a slice whose reads fail the score-delta check is
        also re-read once on Sonnet (_needs_reconcile_reread)."""
        model = self._scoreboard_model()
        fallback = self._scoreboard_fallback_model()
        parsed, ok = await self._vision_json_checked(
            client, model, content, max_tokens=max_tokens, system=system, stage="scoreboard")
        if model == fallback:
            return parsed
        if not ok:
            logger.warning(f"[ai_detect] fast scoreboard read was not valid JSON; retrying on {fallback}")
        elif batch is not None and self._needs_reconcile_reread(batch, parsed):
            logger.warning(f"[ai_detect] scoreboard slice failed the score-delta check; re-reading on {fallback}")
        else:
            return parsed
        parsed, _ok = await self._vision_json_checked(
            client, fallback, content, max_tokens=max_tokens, system=system, stage="scoreboard")
        return parsed

    def _needs_reconcile_reread(self, batch, parsed: dict) -> bool:
        """True when the next scoreboard model is on and this slice's reads break
        the score-delta rules (score_reconcile.slice_fails_reconciliation). Only the
        scoreboard_model_next path re-reads, so today's Sonnet and Haiku runs
        behave exactly as before."""
        if not self._run_model_map().get("scoreboard_next"):
            return False
        from backend.services import score_reconcile
        return score_reconcile.slice_fails_reconciliation(self._timeline_local(batch, parsed))

    def _detect_system(self, prompt: str, sport: str) -> str:
        """System text for a detect call: team colors + the detect prompt, plus the
        compact-output addendum when detect_compact_json is on. Off: today's text."""
        text = getattr(self, "_team_context", "") + prompt
        if getattr(self, "_compact_json", False):
            text += compact_detect.addendum(sport)
        return text

    def _decode_detect(self, parsed, sport: str):
        """Compact reply back to today's verbose dict (detect_compact_json). Off: unchanged."""
        if getattr(self, "_compact_json", False):
            out, problems = compact_detect.decode_with_report(parsed, sport)
            if problems:
                # A messy compact reply was repaired. Count it for the run's cost log
                # and say so, so a format problem on real film is visible (chunk 4).
                book = getattr(self, "_compact_problems", None)
                if book is None:
                    book = self._compact_problems = {}
                for k, n in problems.items():
                    book[k] = book.get(k, 0) + n
                logger.warning(f"[ai_detect] compact JSON reply repaired: {problems}")
            return out
        return parsed

    @staticmethod
    def _cached_system(text: str) -> list:
        """Build a cacheable system prompt block (ephemeral cache_control). The
        instruction text is static per pass + game, so after the first batch it is
        a prompt-cache HIT on every remaining batch of the film - a large input-token
        saving that funds the extra passes. Required by the CGE prompt-caching
        standard. Frames stay in the (uncached) user message."""
        return [{"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}]

    @staticmethod
    def _with_cache(blocks: list) -> list:
        """Copy content blocks, marking the LAST one with cache_control so the whole
        prefix (system + these frames) becomes a cache breakpoint. Repeated calls with
        the identical prefix (e.g. several verify calls on one batch's frames) then bill
        the frames at ~10% instead of full price. No effect on model output."""
        if not blocks:
            return blocks
        out = list(blocks)
        out[-1] = {**out[-1], "cache_control": {"type": "ephemeral"}}
        return out

    def _record_vision_response(self, model: str, response, *, batch: bool = False) -> dict:
        """Account for one vision response and parse its JSON. A max_tokens truncation
        makes the JSON invalid; _parse_json then returns {} and the segment silently
        drops all its plays. Surface it so a truncated window is visible."""
        self._track_usage(model, getattr(response, "usage", None), batch=batch)
        if getattr(response, "stop_reason", None) == "max_tokens":
            logger.warning("[ai_detect] vision response hit max_tokens — output truncated; "
                           "some plays in this window may be lost.")
        return self._parse_json(self._first_text(response))

    async def _vision_json(self, client, model: str, content: list, max_tokens: int = 4096,
                           system: Optional[list] = None, stage: Optional[str] = None) -> dict:
        """One vision call -> parsed JSON dict ({} on parse failure). Static prompt
        text goes in `system` (cached); the frames + any per-play dynamic text go in
        `content` (the user message). ``stage`` picks the effort and thinking a
        5.x model gets; 4.x requests are unchanged."""
        kwargs = self._request_kwargs(model, max_tokens, content, system, stage)
        response = await client.messages.create(**kwargs)
        # stop_reason == max_tokens is logged in _record_vision_response, not swallowed.
        return self._record_vision_response(model, response)

    @staticmethod
    def _first_text(message) -> str:
        """Safely pull the first text block out of a response. An empty content list
        (a max_tokens truncation that produced no block, or a refusal/non-text
        block) makes `response.content[0].text` raise IndexError/AttributeError,
        which propagated up and discarded the whole segment. Degrade to '' instead
        so the window becomes 'no plays', not a thrown-away batch."""
        blocks = list(getattr(message, "content", None) or [])
        for block in blocks:
            if getattr(block, "type", None) == "text":
                return getattr(block, "text", "") or ""
        # A response with no typed text block (older SDK objects) still has .text.
        # Skip thinking blocks so a reasoning preamble is never parsed as the JSON.
        for block in blocks:
            if getattr(block, "type", None) == "thinking":
                continue
            if hasattr(block, "text"):
                return getattr(block, "text", "") or ""
        return ""

    def _track_usage(self, model: str, usage, *, batch: bool = False) -> None:
        """Accumulate this call's token usage so the run can report a real cost.

        ``batch=True`` marks tokens that went through the Message Batches API, which
        bills them at half the table rate. Live calls are not discounted.
        """
        if usage is None:
            return
        book = getattr(self, "_usage", None)
        if book is None:
            book = self._usage = {}
        d = book.setdefault(model, {
            "in": 0, "out": 0, "cache_w": 0, "cache_r": 0, "calls": 0,
            "batch_in": 0, "batch_out": 0, "batch_cache_w": 0, "batch_cache_r": 0,
        })
        for key in ("batch_in", "batch_out", "batch_cache_w", "batch_cache_r"):
            d.setdefault(key, 0)
        d["calls"] += 1
        n_in = getattr(usage, "input_tokens", 0) or 0
        n_out = getattr(usage, "output_tokens", 0) or 0
        n_cw = getattr(usage, "cache_creation_input_tokens", 0) or 0
        n_cr = getattr(usage, "cache_read_input_tokens", 0) or 0
        d["in"] += n_in
        d["out"] += n_out
        d["cache_w"] += n_cw
        d["cache_r"] += n_cr
        if batch:
            d["batch_in"] += n_in
            d["batch_out"] += n_out
            d["batch_cache_w"] += n_cw
            d["batch_cache_r"] += n_cr
        # Haiku 5.5 bills a request over 100k prompt tokens at its long-prompt rate.
        # Only models with that tier get these counters, so 4.x books keep their shape.
        thr = model_tiering.long_prompt_threshold(model)
        if thr is not None and (n_in + n_cw + n_cr) > thr:
            for key, n in (("in", n_in), ("out", n_out), ("cache_w", n_cw), ("cache_r", n_cr)):
                d[f"long_{key}"] = d.get(f"long_{key}", 0) + n
                if batch:
                    d[f"long_batch_{key}"] = d.get(f"long_batch_{key}", 0) + n

    def _cost_summary(self) -> dict:
        """Turn accumulated usage into a $ breakdown per model + total. Token counts
        are measured; the $ rates come from MODEL_PRICING. Batch-API tokens are
        charged at half price, which is how that API bills."""
        book = getattr(self, "_usage", None) or {}
        models, total = {}, 0.0
        for model, d in book.items():
            # One price table (pricing.py via model_tiering). An unknown model is
            # logged as an error and priced at the most expensive allowlisted rate.
            # Haiku 5.5 long prompts (over 100k tokens in one request) are counted in
            # long_* by _track_usage and priced at the long-prompt rate.
            p = model_tiering.meter_rates(model)

            def _line(total_n, batch_n, rate):
                batch_n = min(batch_n, total_n)
                return (total_n - batch_n) * rate + batch_n * rate * 0.5

            cost = (_line(d["in"], d.get("batch_in", 0), p["in"])
                    + _line(d["out"], d.get("batch_out", 0), p["out"])
                    + _line(d["cache_w"], d.get("batch_cache_w", 0), p["cache_w"])
                    + _line(d["cache_r"], d.get("batch_cache_r", 0), p["cache_r"])) / 1_000_000
            if d.get("long_in") or d.get("long_out") or d.get("long_cache_w") or d.get("long_cache_r"):
                lp = model_tiering.meter_rates(
                    model, prompt_tokens=(model_tiering.long_prompt_threshold(model) or 0) + 1)
                for key, rate in (("in", "in"), ("out", "out"), ("cache_w", "cache_w"), ("cache_r", "cache_r")):
                    n_long, n_long_b = d.get(f"long_{key}", 0), d.get(f"long_batch_{key}", 0)
                    cost += (_line(n_long, n_long_b, lp[rate]) - _line(n_long, n_long_b, p[rate])) / 1_000_000
            total += cost
            models[model] = {**d, "cost_usd": round(cost, 4)}
        return {"models": models, "total_usd": round(total, 4)}

    @staticmethod
    def _batch_motion_score(batch) -> float:
        """Mean absolute 64x64 grayscale difference between consecutive frames in a
        window. Low = static (timeout / huddle / dead ball); high = live action. Used by
        the dead-time skip to drop static windows before they cost a vision call.

        FAIL-SAFE: any problem (missing lib, unreadable frame, <2 frames) returns +inf so
        the window is KEPT — a scoring error must never silently drop real basketball."""
        try:
            from PIL import Image
        except Exception:
            return float("inf")
        grays = []
        for item in (batch or []):
            path = item[0] if isinstance(item, (tuple, list)) else item
            try:
                im = Image.open(path).convert("L").resize((64, 64))
                grays.append(im.getdata())
            except Exception:
                continue
        if len(grays) < 2:
            return float("inf")
        diffs = []
        for a, b in zip(grays, grays[1:]):
            n = len(a)
            if not n:
                continue
            diffs.append(sum(abs(x - y) for x, y in zip(a, b)) / n)
        return (sum(diffs) / len(diffs)) if diffs else float("inf")

    def _collect_score_reads(self, reads, batch) -> None:
        """Stamp the model's raw per-frame scoreboard reads with the REAL timestamp of the
        frame (same frame->time mapping as the plays), and append to the run buffer the
        deterministic score-delta reconciler consumes after all batches. Frames without a
        legible score are simply omitted upstream."""
        buf = getattr(self, "_bb_score_reads", None)
        if buf is None or not isinstance(reads, list):
            return
        local = []
        for r in reads:
            if not isinstance(r, dict):
                continue
            fr = r.get("frame")
            if not (isinstance(fr, (int, float)) and 1 <= int(fr) <= len(batch)):
                continue
            local.append({
                "t": float(round(batch[int(fr) - 1][1])),
                "home": r.get("home"), "away": r.get("away"),
                "clock_running": r.get("clock_running"),
                "conf": r.get("conf", 1.0),
            })
        buf.extend(local)  # single extend, no await: safe under the concurrent gather

    async def _build_score_timeline(self, frame_paths: list, game_id, org_id, job_id,
                                    prompt: str = SCORE_TIMELINE_PROMPT_BB) -> dict:
        """Dedicated scoreboard-only pass. Reads ONLY the score bug off the frames already
        extracted for detection — no re-extraction, no make/miss judgment — and appends the
        raw reads to self._bb_score_reads for the deterministic reconciler. `prompt` selects
        the sport wording (basketball by default, SCORE_TIMELINE_PROMPT_FB for football); the
        read itself (two team totals + clock) is identical across sports.

        Why this exists: the full detection call, emitting 200+ plays in one JSON, silently
        drops the score_reads array, so the reconciler had no fuel. Asked on its own the
        model reads the bug reliably (~0.97). Frames are sampled to roughly one read per
        CADENCE_S seconds, batched, and the number of vision calls is hard-capped so the
        extra spend is bounded and predictable. Failures never sink the run."""
        import anthropic
        cadence = max(1.0, float(getattr(settings, "DETECT_SCORE_TIMELINE_CADENCE_S", 5.0)))
        max_calls = max(1, int(getattr(settings, "DETECT_SCORE_TIMELINE_MAX_CALLS", 180)))
        bsz = max(1, int(getattr(settings, "DETECT_SCORE_TIMELINE_BATCH", 6)))

        from backend.services import score_reconcile
        batches, picked_n = score_reconcile.plan_timeline_batches(frame_paths, cadence, bsz, max_calls)
        if not batches:
            return {"reads": 0, "calls": 0}

        before = len(self._bb_score_reads)
        sem = asyncio.Semaphore(PARALLEL_VISION_FAST)

        async def _one(batch):
            async with anthropic.AsyncAnthropic(api_key=settings.ANTHROPIC_API_KEY,
                                                timeout=DETECT_TIMEOUT_S,
                                                max_retries=DETECT_MAX_RETRIES) as client:
                content = []
                for i, (path, t) in enumerate(batch):
                    content.append({"type": "text", "text": f"Frame {i + 1} (t={int(t)}s):"})
                    content.extend(self._overlay_crop_blocks(path, i + 1))
                try:
                    v = await self._scoreboard_call(
                        client, content, max_tokens=600,
                        system=self._cached_system(prompt), batch=batch)
                except Exception as e:
                    logger.warning(f"[ai_detect] score-timeline batch failed: {e}")
                    return
                local = self._timeline_local(batch, v)
                # Single extend, no await between build and extend: safe under the gather.
                self._bb_score_reads.extend(local)

        async def _guarded(b):
            async with sem:
                await _one(b)

        if getattr(self, "_use_batch_api", False):
            await self._score_timeline_via_batch_api(batches, prompt)
        else:
            await asyncio.gather(*(_guarded(b) for b in batches))
        added = len(self._bb_score_reads) - before

        await log_agent_action(
            game_id=game_id, organization_id=str(org_id), job_id=job_id,
            phase="score_timeline", level="info",
            action=f"Read the scoreboard on its own across {len(batches)} slice(s) — {added} legible score read(s)",
            reason=("The main breakdown doesn't reliably report the score while it's tracking every "
                    "play, so I read ONLY the score bug off the frames already pulled (no extra film "
                    "work) to build the real score timeline the make/miss check runs on."),
            detail={"reads_added": added, "calls": len(batches),
                    "sampled_frames": picked_n, "cadence_s": cadence,
                    "model": self._scoreboard_model(),
                    "batch_api": bool(getattr(self, "_use_batch_api", False))},
        )
        return {"reads": added, "calls": len(batches)}

    async def _collect_message_batch(self, client, requests: list) -> dict:
        """Submit Message Batches API requests and return custom_id -> result item.

        The pinned SDK (anthropic 0.40) exposes that API as
        ``client.beta.messages.batches`` with the ``message-batches-2024-09-24``
        header. It is the half-price Batch API. Chunks stay under the 256 MB
        submission cap. A chunk that does not finish in time is canceled, and
        the error fails the run so the coach is refunded rather than left on a
        queue that might still bill.
        """
        if not requests:
            return {}
        api = client.beta.messages.batches
        out = {}
        step = max(1, BATCH_REQUESTS_PER_SUBMIT)
        for start in range(0, len(requests), step):
            chunk = requests[start:start + step]
            created = await api.create(requests=chunk)
            deadline = time.monotonic() + BATCH_POLL_TIMEOUT_S
            current = created
            while getattr(current, "processing_status", None) != "ended":
                if time.monotonic() >= deadline:
                    try:
                        await api.cancel(created.id)
                    except Exception as cancel_err:
                        logger.warning(f"[ai_detect] batch cancel failed: {cancel_err}")
                    raise TimeoutError(
                        f"Analysis batch {getattr(created, 'id', '?')} did not finish "
                        f"within {int(BATCH_POLL_TIMEOUT_S)}s")
                await asyncio.sleep(BATCH_POLL_INTERVAL_S)
                current = await api.retrieve(created.id)
            decoder = await api.results(created.id)
            async for item in decoder:
                out[item.custom_id] = item
        return out

    def _fast_detect_request(self, batch, sport: str, custom_id: str) -> dict:
        """One fast-path detection request. Same prompt and frames as the live call."""
        prompt = DETECTION_PROMPT_BASKETBALL if sport == "basketball" else DETECTION_PROMPT
        content = self._frame_content(batch)
        if sport == "basketball" and settings.DETECT_FAST_RESULT_VERIFY:
            content = self._with_cache(content)
        return {
            "custom_id": custom_id,
            "params": self._batch_params(
                self._model("detect"), DETECT_MAX_TOKENS, content,
                self._cached_system(self._detect_system(prompt, sport)), "detect"),
        }

    async def _analyze_fast_via_batch_api(self, batches, sport, game_id, org_id, job_id):
        """Fast-path windows as one or more Message Batches. Returns (plays, failed_count).

        Deep mode does not call this. When the made/miss re-check flag is on, a
        second batch re-reads the same frames for the shaky shots, so that check
        is not dropped just because the first pass was queued.
        """
        import anthropic
        requests = [self._fast_detect_request(b, sport, f"detect-{i:04d}") for i, b in enumerate(batches)]
        await log_agent_action(
            game_id=game_id, organization_id=str(org_id), job_id=job_id,
            phase="vision_analysis", level="info",
            action=f"Queued {len(requests)} parts of the film on the half-price batch",
            reason="The Batch API bills these reads at half the live rate. I wait for the "
                   "batch to finish, then save the plays the same way as a live run.",
            detail={"requests": len(requests), "model": self._model("detect")},
        )
        async with anthropic.AsyncAnthropic(api_key=settings.ANTHROPIC_API_KEY,
                                            timeout=DETECT_TIMEOUT_S, max_retries=0) as client:
            results = await self._collect_message_batch(client, requests)
            parsed_plays = [None] * len(batches)
            failed = 0
            for i, batch in enumerate(batches):
                item = results.get(f"detect-{i:04d}")
                ok = item is not None and getattr(getattr(item, "result", None), "type", None) == "succeeded"
                if not ok:
                    failed += 1
                    await log_agent_action(
                        game_id=game_id, organization_id=str(org_id), job_id=job_id,
                        phase="vision_analysis", level="warn",
                        action=f"Part {i + 1} of the film could not be read",
                        reason="This queued clip failed and was skipped so the rest of the film still gets broken down.",
                        detail={"batch": i + 1},
                    )
                    continue
                parsed = self._record_vision_response(self._model("detect"), item.result.message, batch=True)
                parsed = self._decode_detect(parsed, sport)
                plays = parsed.get("plays", []) or []
                if sport == "basketball":
                    self._collect_score_reads(parsed.get("score_reads"), batch)
                parsed_plays[i] = plays
            if sport == "basketball" and settings.DETECT_FAST_RESULT_VERIFY:
                await self._batch_fast_verify(client, batches, parsed_plays)
        all_plays = []
        for i, batch in enumerate(batches):
            if parsed_plays[i]:
                all_plays.extend(self._assign_times(parsed_plays[i], batch))
        return all_plays, failed

    async def _batch_fast_verify(self, client, batches, parsed_plays) -> None:
        """Second batch: made/miss re-check for shaky basketball shots. Same rule as
        the live path — only a positive Made or Missed overwrites the first read."""
        requests = []
        jobs = []
        for i, plays in enumerate(parsed_plays):
            if not plays:
                continue
            shots = self._uncertain_bb_shots(
                plays, settings.DETECT_FAST_RESULT_VERIFY_CONF, settings.DETECT_FAST_RESULT_VERIFY_MAX)
            if not shots:
                continue
            listing = [{"i": si, "shot_zone": p.get("shot_zone"), "current_result": p.get("result")}
                       for si, p in shots]
            user = "Re-check made/miss for these shots (index = i):\n" + json.dumps(listing, default=str)
            frames = self._with_cache(self._frame_content(batches[i]))
            if getattr(self, "_verify_shared_prefix", False):
                # Same prefix as the detect request (see _fast_bb_result_verify).
                system = self._cached_system(self._detect_system(DETECTION_PROMPT_BASKETBALL, "basketball"))
                tail = [{"type": "text", "text": RESULT_VERIFY_PROMPT_BB + "\n\n" + user}]
            else:
                system = self._cached_system(RESULT_VERIFY_PROMPT_BB)
                tail = [{"type": "text", "text": user}]
            requests.append({
                "custom_id": f"verify-{i:04d}",
                "params": self._batch_params(self._model("detect"), 512, frames + tail, system, "detect"),
            })
            jobs.append((i, shots))
        if not requests:
            return
        results = await self._collect_message_batch(client, requests)
        for i, shots in jobs:
            item = results.get(f"verify-{i:04d}")
            if item is None or getattr(getattr(item, "result", None), "type", None) != "succeeded":
                continue
            v = self._record_vision_response(self._model("detect"), item.result.message, batch=True)
            by_i = {}
            for r in (v.get("results") or []):
                if isinstance(r, dict) and "i" in r:
                    try:
                        by_i[int(r["i"])] = r.get("result")
                    except (TypeError, ValueError):
                        pass
            for si, play in shots:
                result = by_i.get(si)
                if result in ("Made", "Missed"):
                    play["result"] = result
                    play["result_verified"] = True

    def _append_timeline_reads(self, batch, parsed: dict) -> None:
        self._bb_score_reads.extend(self._timeline_local(batch, parsed))

    @staticmethod
    def _timeline_local(batch, parsed: dict) -> list:
        """Timeline reads stamped with the real frame times (same mapping as before)."""
        local = []
        for r in ((parsed or {}).get("reads") or []):
            if not isinstance(r, dict):
                continue
            fr = r.get("frame")
            if not (isinstance(fr, (int, float)) and 1 <= int(fr) <= len(batch)):
                continue
            local.append({
                "t": float(round(batch[int(fr) - 1][1])),
                "home": r.get("home"), "away": r.get("away"),
                "clock": r.get("clock"),
                "clock_running": r.get("clock_running"),
                "conf": r.get("conf", 1.0),
            })
        return local

    async def _score_timeline_via_batch_api(self, batches, prompt: str) -> None:
        """Scoreboard reads for every timeline slice, queued as a batch. Same crops
        and the same JSON as the live scoreboard pass. The model is Sonnet unless
        the Haiku flag is on. An unparseable Haiku slice is retried on Sonnet."""
        import anthropic
        system = self._cached_system(prompt)
        model = self._scoreboard_model()
        requests = []
        contents = []
        for i, batch in enumerate(batches):
            content = []
            for fi, (path, t) in enumerate(batch):
                content.append({"type": "text", "text": f"Frame {fi + 1} (t={int(t)}s):"})
                content.extend(self._overlay_crop_blocks(path, fi + 1))
            contents.append(content)
            requests.append({
                "custom_id": f"score-{i:04d}",
                "params": self._batch_params(model, 600, content, system, "scoreboard"),
            })
        async with anthropic.AsyncAnthropic(api_key=settings.ANTHROPIC_API_KEY,
                                            timeout=DETECT_TIMEOUT_S, max_retries=0) as client:
            results = await self._collect_message_batch(client, requests)
            for i, batch in enumerate(batches):
                item = results.get(f"score-{i:04d}")
                if item is None or getattr(getattr(item, "result", None), "type", None) != "succeeded":
                    logger.warning(f"[ai_detect] score-timeline batch slice {i + 1} failed")
                    continue
                parsed, ok = self._record_vision_checked(model, item.result.message, batch=True)
                fallback = self._scoreboard_fallback_model()
                if model != fallback and (not ok or self._needs_reconcile_reread(batch, parsed)):
                    logger.warning("[ai_detect] fast scoreboard batch slice was not valid JSON or failed "
                                   "the score-delta check; re-reading on Sonnet")
                    parsed, _ok = await self._vision_json_checked(
                        client, fallback, contents[i], max_tokens=600, system=system, stage="scoreboard")
                self._append_timeline_reads(batch, parsed)

    def _assign_times(self, plays: list, batch) -> list:
        """Confidence-gate plays and stamp each with the REAL timestamp of the frame
        the model picked — never an AI-estimated time."""
        out = []
        for p in plays:
            if p.get("confidence", 0) < MIN_CONFIDENCE:
                continue
            fr = p.get("frame")
            if isinstance(fr, (int, float)) and 1 <= int(fr) <= len(batch):
                p["time_seconds"] = round(batch[int(fr) - 1][1])
            else:
                p["time_seconds"] = round(batch[len(batch) // 2][1])
            out.append(p)
        return out

    async def _analyze_batch(self, batch, batch_idx: int, total_batches: int, sport: str = "football") -> list[dict]:
        """Route a batch of frames to Claude Vision. Football uses the multi-pass
        engine (detect+pre-snap -> post-snap enrich -> Opus verify); other sports
        use the single focused prompt."""
        if not settings.ANTHROPIC_API_KEY:
            raise ValueError("ANTHROPIC_API_KEY not set")
        import anthropic
        # `async with` guarantees the client's httpx connection pool is closed when
        # the batch finishes. This method runs once per batch (up to
        # MAX_SEGMENTS_PER_RUN per game); the old un-closed client leaked keep-alive
        # sockets/FDs and memory across every batch in the always-on worker.
        async with anthropic.AsyncAnthropic(api_key=settings.ANTHROPIC_API_KEY,
                                            timeout=DETECT_TIMEOUT_S, max_retries=DETECT_MAX_RETRIES) as client:
            # Per-run flag set from the job's detection_mode (falls back to the global).
            deep = getattr(self, "_multipass", MULTIPASS_ENABLED)
            if deep and sport in ("football", "flag_football"):
                return await self._analyze_batch_multipass(client, batch, batch_idx)
            if deep and sport == "basketball":
                return await self._analyze_batch_basketball_deep(client, batch, batch_idx)

            prompt = DETECTION_PROMPT_BASKETBALL if sport == "basketball" else DETECTION_PROMPT
            sys_text = self._detect_system(prompt, sport)
            content = self._frame_content(batch)
            # Fast-path made/miss verify (flag): cache the frames so the optional
            # re-check re-reads them cheaply (cache_r ~10% of fresh input), not a second
            # full image send.
            fast_verify = (sport == "basketball" and settings.DETECT_FAST_RESULT_VERIFY)
            if fast_verify:
                content = self._with_cache(content)
            parsed = await self._vision_json(client, self._model("detect"), content,
                                             max_tokens=DETECT_MAX_TOKENS,
                                             system=self._cached_system(sys_text), stage="detect")
            parsed = self._decode_detect(parsed, sport)
            plays = parsed.get("plays", [])
            if sport == "basketball":
                # Stamp the raw scoreboard reads with real frame timestamps for the
                # global score-delta reconciler. Sync + no await before the extend, so
                # the shared buffer is safe under the concurrent batch gather.
                self._collect_score_reads(parsed.get("score_reads"), batch)
            if fast_verify and plays:
                await self._fast_bb_result_verify(client, content, plays, detect_system=sys_text)
            return self._assign_times(plays, batch)

    @staticmethod
    def _uncertain_bb_shots(plays: list, conf: float, max_n: int) -> list:
        """Pick the shots whose made/miss is shaky enough to re-check: result is null, or
        confidence at/below `conf`. Paint / restricted-area / rim shots (the ones a single
        cam most often misreads as misses) go first, then lowest confidence; capped at
        `max_n`. Returns (index_in_plays, play) pairs."""
        cand = []
        for i, p in enumerate(plays):
            if (p.get("event_type") or "") != "shot":
                continue
            c = float(p.get("confidence") or 0)
            if p.get("result") is None or c <= conf:
                zone = (p.get("shot_zone") or "").lower()
                paint = ("paint" in zone or "restricted" in zone or "rim" in zone)
                cand.append((not paint, c, i, p))  # paint first, then lowest confidence
        cand.sort(key=lambda t: (t[0], t[1]))
        return [(i, p) for _paint, _c, i, p in cand[:max_n]]

    async def _fast_bb_result_verify(self, client, frames, plays: list, detect_system: str = None) -> None:
        """One cheap Sonnet re-check of made/miss for the shaky shots in this batch,
        re-reading the cached `frames`. Only overwrites a result with a POSITIVE-evidence
        Made/Missed; a null (honest 'unknown') is ignored, so a correct call is never
        downgraded and a guessed miss is only ever replaced by a confident call."""
        shots = self._uncertain_bb_shots(
            plays, settings.DETECT_FAST_RESULT_VERIFY_CONF, settings.DETECT_FAST_RESULT_VERIFY_MAX)
        if not shots:
            return
        listing = [{"i": i, "shot_zone": p.get("shot_zone"), "current_result": p.get("result")}
                   for i, p in shots]
        user = "Re-check made/miss for these shots (index = i):\n" + json.dumps(listing, default=str)
        # detect_verify_shared_prefix (off by default): send the detect call's own
        # system text, so system + frames is the SAME cached prefix the detect call
        # just wrote and the frames are billed at the cache-read rate. The verify
        # instructions (RESULT_VERIFY_PROMPT_BB, unchanged) move to the user turn
        # after the frames. Off: today's request, its own system prompt, which is a
        # different prefix and so a cache miss on the frames.
        if getattr(self, "_verify_shared_prefix", False) and detect_system:
            system = self._cached_system(detect_system)
            tail = [{"type": "text", "text": RESULT_VERIFY_PROMPT_BB + "\n\n" + user}]
        else:
            system = self._cached_system(RESULT_VERIFY_PROMPT_BB)
            tail = [{"type": "text", "text": user}]
        try:
            v = await self._vision_json(
                client, self._model("detect"), frames + tail,
                max_tokens=512, system=system, stage="detect")
        except Exception as e:
            logger.warning(f"[ai_detect] fast bb result-verify failed: {e}")
            return
        by_i = {}
        for r in (v.get("results") or []):
            if isinstance(r, dict) and "i" in r:
                try:
                    by_i[int(r["i"])] = r.get("result")
                except (TypeError, ValueError):
                    pass
        for i, p in shots:
            r = by_i.get(i)
            if r in ("Made", "Missed"):   # overwrite only with a positive-evidence call
                p["result"] = r
                p["result_verified"] = True

    # Pre-snap fields handed to the post-snap pass as alignment context.
    _PRESNAP_CTX_KEYS = (
        "play_index", "frame", "side", "down", "distance", "field_position",
        "formation", "personnel", "receiver_alignment", "st_unit",
    )
    # Fields the verify pass / post-snap pass may overwrite on a play. Broadened in
    # v9 so Opus can also correct concept + defensive reads, not just the basics.
    _VERIFY_KEYS = ("down", "distance", "field_position", "hash_position",
                    "formation", "personnel", "play_type", "run_pass",
                    "run_concept", "pass_concept", "defensive_front",
                    "coverage_shell", "coverage", "blitz", "result", "yards_gained")
    # Basketball fields the deep verify pass may correct.
    _VERIFY_KEYS_BB = ("side", "event_type", "result", "play_action", "shot_zone",
                       "shot_type", "screen_type", "defensive_scheme")

    async def _analyze_batch_multipass(self, client, batch, batch_idx: int) -> list[dict]:
        """Three-pass football detection. Pass 1 (pre-snap) segments + reads the
        pre-snap picture; Pass 2 (post-snap) enriches the SAME plays by play_index;
        Pass 3 (Opus) adversarially verifies only the low-confidence merges."""
        frames = self._frame_content(batch)

        # Pass 1 — detect + pre-snap (static prompt cached in the system slot)
        p1 = await self._vision_json(
            client, self._model("detect"), frames, max_tokens=DETECT_MAX_TOKENS,
            system=self._cached_system(getattr(self, "_team_context", "") + DETECTION_PROMPT_PRESNAP),
            stage="detect")
        pre = p1.get("plays", [])
        if not pre:
            return []
        for i, pl in enumerate(pre):
            pl.setdefault("play_index", i)

        # Pass 2 — post-snap enrich, anchored to pass-1 plays
        ctx = json.dumps([{k: pl.get(k) for k in self._PRESNAP_CTX_KEYS} for pl in pre], default=str)
        post_sys = getattr(self, "_team_context", "") + DETECTION_PROMPT_POSTSNAP + "\n\n" + _postsnap_guide()
        p2 = {}
        try:
            post_resp = await self._vision_json(
                client, self._model("detect"),
                frames + [{"type": "text", "text": "PRE-SNAP PLAYS (match your reads to these by play_index):\n" + ctx}],
                max_tokens=DETECT_MAX_TOKENS,
                system=self._cached_system(post_sys), stage="detect")
            p2 = {pl.get("play_index"): pl for pl in post_resp.get("plays", []) if pl.get("play_index") is not None}
        except Exception as e:
            logger.warning(f"[ai_detect] post-snap pass failed batch {batch_idx}: {e}")

        # Merge: post-snap fields layer onto the pre-snap play; confidence = mean.
        merged = []
        for pl in pre:
            post = p2.get(pl.get("play_index"), {})
            m = dict(pl)
            for k, v in post.items():
                if v is not None and k != "play_index":
                    m[k] = v
            c_pre = float(pl.get("confidence") or 0.7)
            c_post = post.get("confidence")
            m["confidence_presnap"] = c_pre
            m["confidence_postsnap"] = c_post
            m["confidence"] = round((c_pre + float(c_post)) / 2, 2) if c_post is not None else c_pre
            merged.append(m)

        # Reconciler — model-free cross-field contradiction check. Caps a
        # contradictory play's confidence and forces it into the verify + human
        # review queue even if the model "sounded" sure.
        if RECONCILER_ENABLED:
            for m in merged:
                notes = self._reconcile(m)
                if notes:
                    m["contradictions"] = notes
                    m["consistency_flag"] = True
                    if float(m.get("confidence") or 1.0) > CONTRADICTION_CONF_CAP:
                        m["confidence"] = CONTRADICTION_CONF_CAP

        # Pass 3 — Opus verifies the shakiest reads: low confidence OR contradictory.
        # Contradictory plays are prioritized ahead of merely low-confidence ones.
        weak = sorted(
            (m for m in merged
             if m["confidence"] < VERIFY_CONFIDENCE_THRESHOLD or m.get("consistency_flag")),
            key=lambda m: (not m.get("consistency_flag"), m["confidence"]),
        )[:MAX_VERIFY_PER_BATCH]
        # Frame caching (biggest zero-quality-loss cost cut): when a batch has >=2
        # verify calls, they share the SAME frames under the SAME verify system prompt,
        # so mark the frames as a cached prefix. The first verify writes the cache; the
        # rest read it at ~10% cost. Verify is ~85% of a game's spend, and it re-sends
        # these frames per play - this collapses that duplication. A lone verify is left
        # uncached (a single cache-write with no read would be pure overhead).
        verify_frames = self._with_cache(frames) if len(weak) >= 2 else frames
        for m in weak:
            cand = {k: m.get(k) for k in self._VERIFY_KEYS}
            user_txt = "CANDIDATE READ:\n" + json.dumps(cand, default=str)
            if m.get("contradictions"):
                user_txt += "\n\nRECONCILER CONTRADICTIONS (resolve these):\n- " + "\n- ".join(m["contradictions"])
            try:
                v = await self._vision_json(
                    client, self._model("verify"),
                    verify_frames + [{"type": "text", "text": user_txt}],
                    max_tokens=1024, system=self._cached_system(VERIFY_PROMPT), stage="verify")
            except Exception as e:
                logger.warning(f"[ai_detect] verify pass failed batch {batch_idx}: {e}")
                continue
            if not v:
                continue
            for k in self._VERIFY_KEYS:
                if v.get(k) is not None:
                    m[k] = v[k]
            if v.get("confidence") is not None:
                m["confidence"] = round(float(v["confidence"]), 2)
            m["verified"] = True
            m["verdict"] = v.get("verdict")
            m["verify_note"] = v.get("note")
            # Re-check consistency after Opus corrections; clear the flag if resolved.
            if RECONCILER_ENABLED:
                notes2 = self._reconcile(m)
                m["contradictions"] = notes2 or None
                m["consistency_flag"] = bool(notes2)

        return self._assign_times(merged, batch)

    async def _analyze_batch_basketball_deep(self, client, batch, batch_idx: int) -> list[dict]:
        """Deep basketball. Basketball is continuous, so instead of a risky pre/post
        re-split it keeps the rich single-pass possession read and adds the SAME depth
        layer football gets: a model-free reconciler plus an Opus adversarial verify on
        the shaky possessions. Reuses the verify loop, frame cache, and confidence math."""
        frames = self._frame_content(batch)
        parsed = await self._vision_json(
            client, self._model("detect"), frames, max_tokens=DETECT_MAX_TOKENS,
            system=self._cached_system(self._detect_system(DETECTION_PROMPT_BASKETBALL, "basketball")),
            stage="detect")
        parsed = self._decode_detect(parsed, "basketball")
        plays = parsed.get("plays", [])
        if not plays:
            return []
        for pl in plays:
            pl.setdefault("confidence", 0.7)

        # Reconciler: cap contradictory possessions and force them into the verify queue.
        if RECONCILER_ENABLED:
            for m in plays:
                notes = self._reconcile_basketball(m)
                if notes:
                    m["contradictions"] = notes
                    m["consistency_flag"] = True
                    if float(m.get("confidence") or 1.0) > CONTRADICTION_CONF_CAP:
                        m["confidence"] = CONTRADICTION_CONF_CAP

        # Opus verifies the shakiest reads (low confidence OR contradictory), capped.
        weak = sorted(
            (m for m in plays
             if float(m.get("confidence") or 0) < VERIFY_CONFIDENCE_THRESHOLD or m.get("consistency_flag")),
            key=lambda m: (not m.get("consistency_flag"), float(m.get("confidence") or 0)),
        )[:MAX_VERIFY_PER_BATCH]
        verify_frames = self._with_cache(frames) if len(weak) >= 2 else frames
        for m in weak:
            cand = {k: m.get(k) for k in self._VERIFY_KEYS_BB}
            user_txt = "CANDIDATE READ:\n" + json.dumps(cand, default=str)
            if m.get("contradictions"):
                user_txt += "\n\nRECONCILER CONTRADICTIONS (resolve these):\n- " + "\n- ".join(m["contradictions"])
            try:
                v = await self._vision_json(
                    client, self._model("verify"),
                    verify_frames + [{"type": "text", "text": user_txt}],
                    max_tokens=1024, system=self._cached_system(VERIFY_PROMPT_BB), stage="verify")
            except Exception as e:
                logger.warning(f"[ai_detect] bball verify failed batch {batch_idx}: {e}")
                continue
            if not v:
                continue
            for k in self._VERIFY_KEYS_BB:
                if v.get(k) is not None:
                    m[k] = v[k]
            if v.get("confidence") is not None:
                m["confidence"] = round(float(v["confidence"]), 2)
            m["verified"] = True
            m["verdict"] = v.get("verdict")
            m["verify_note"] = v.get("note")
            if RECONCILER_ENABLED:
                notes2 = self._reconcile_basketball(m)
                m["contradictions"] = notes2 or None
                m["consistency_flag"] = bool(notes2)

        return self._assign_times(plays, batch)

    @staticmethod
    def _reconcile_basketball(m: dict) -> list:
        """Model-free consistency check on ONE basketball possession. Only fires when
        both conflicting values are genuinely present."""
        c = []
        zone = (m.get("shot_zone") or "")
        stype = (m.get("shot_type") or "").lower()
        is_three = ("3" in zone) or ("3-point" in stype)
        rim = ("Restricted" in zone) or ("Paint" in zone) or ("layup" in stype) \
            or ("dunk" in stype) or ("tip-in" in stype)
        if is_three and rim:
            c.append("shot reads as a 3 but the zone/type is at the rim")
        if ("layup" in stype or "dunk" in stype) and "3" in zone:
            c.append("shot_type is a layup/dunk but shot_zone is a 3")
        return c

    @staticmethod
    def _reconcile(m: dict) -> list:
        """Model-free cross-field consistency check on ONE merged play. Returns a
        list of human-readable contradiction notes (empty list = consistent). Only
        fires when both conflicting values are genuinely present - never on nulls,
        so it cannot manufacture a contradiction from missing data."""
        c = []
        rp = (m.get("run_pass") or "").lower()
        ptype = (m.get("play_type") or "").lower()
        form = (m.get("formation") or "")
        pers = str(m.get("personnel") or "").strip()
        run_concept = m.get("run_concept")
        pass_concept = m.get("pass_concept")
        cov = (m.get("coverage") or m.get("coverage_shell") or "").lower()
        saf = (m.get("safety_rotation") or m.get("safety_depth_tell") or "").lower()
        # run/pass call vs the concept it carries
        if rp == "run" and pass_concept and not run_concept:
            c.append(f"run_pass=Run but a pass_concept ({pass_concept}) is set")
        if rp == "pass" and run_concept and not pass_concept:
            c.append(f"run_pass=Pass but a run_concept ({run_concept}) is set")
        # run/pass call vs play_type
        if rp == "run" and ptype in ("pass", "screen"):
            c.append(f"run_pass=Run but play_type={m.get('play_type')}")
        if rp == "pass" and ptype in ("run", "draw", "qb run", "option"):
            c.append(f"run_pass=Pass but play_type={m.get('play_type')}")
        # Empty formation implies zero backs; personnel tens-digit is the back count
        if form.lower() == "empty" and pers[:1].isdigit() and pers[0] != "0":
            c.append(f"formation=Empty but personnel={pers} implies a back in the backfield")
        # single-high / Cover 0 vs a two-deep safety look
        if ("cover 0" in cov or "cover 1" in cov) and ("two deep" in saf or "2 deep" in saf or "two-high" in saf):
            c.append("single-high coverage but the safety look is two-deep")
        # a scoring result cannot have lost yardage
        res = (m.get("result") or "").lower()
        yds = m.get("yards_gained")
        if res == "touchdown" and isinstance(yds, (int, float)) and yds < 0:
            c.append("result=Touchdown but yards_gained is negative")
        return c

    def _derive_from_sequence(self, plays: list[dict]) -> list[dict]:
        """Fill yards_gained / result from the down-and-distance progression.

        When two consecutive offensive plays show the down incrementing within the
        same series (e.g. 1st & 10 then 2nd & 7), the yardage is EXACT (10-7 = 3).
        This is far more reliable than asking the model to read yardage off a still.
        Only fills values that are missing; never overwrites a real read.
        """
        plays = sorted(plays, key=lambda p: p.get("time_seconds") or 0)
        n = len(plays)

        def is_off(p):
            return (p.get("side") or "offense") == "offense"

        def _int(v):
            try:
                return int(v)
            except (TypeError, ValueError):
                return None

        for i, p in enumerate(plays):
            if not is_off(p) or p.get("down") is None or p.get("distance") is None:
                continue
            # Coerce: the model can return "GOAL" for distance or "2ND" for down.
            # A non-numeric value can't be chained arithmetically — skip it. Without
            # this, `dist_i - dist_j` below raised TypeError and discarded the WHOLE
            # game's detected plays at the final derivation step.
            d_i, dist_i = _int(p["down"]), _int(p["distance"])
            if d_i is None or dist_i is None:
                continue
            # next offensive play in the same possession
            q = None
            for j in range(i + 1, n):
                nj = plays[j]
                if ((nj.get("time_seconds") or 0) - (p.get("time_seconds") or 0)) > 180:
                    break
                if (nj.get("side") or "offense") == "defense":
                    break  # possession changed — can't chain
                if is_off(nj) and nj.get("down") is not None:
                    q = nj
                    break
            if not q:
                continue
            d_j, dist_j = _int(q.get("down")), _int(q.get("distance"))
            if d_j is not None and d_j == d_i + 1 and dist_j is not None:
                gained = dist_i - dist_j  # exact: distance-to-go dropped by the gain
                if -30 <= gained <= 40:
                    if p.get("yards_gained") is None:
                        p["yards_gained"] = gained
                        p["yards_source"] = "derived"
                    if not p.get("result"):
                        p["result"] = "Loss" if gained < 0 else "Gain"
            elif d_j == 1 and (dist_j in (10, None)) and not p.get("result"):
                p["result"] = "First Down"  # series reset = they converted
        return plays

    def _derive_field_position(self, plays: list[dict]) -> list[dict]:
        """Derive field_position by chaining from any readable anchor + yards gained.

        field_position is a STRING here ("OWN 32" / "OPP 14" / "MID 50"), so we map it
        to an absolute 0-100 yardline (own goal = 0, midfield = 50, opp goal = 100),
        advance by yards_gained down a drive, and map back. We only chain within an
        offensive series and reset on possession change or unknown yardage, so we never
        invent a position we can't justify. Derived spots are flagged.
        """
        def to_abs(fp):
            if not fp:
                return None
            s = str(fp).upper().strip()
            m = re.match(r"(OWN|OPP)\s*(\d{1,2})", s)
            if m:
                n = int(m.group(2))
                return n if m.group(1) == "OWN" else 100 - n
            if s.startswith("MID") or s == "50":
                return 50
            return None

        def to_str(a):
            a = max(1, min(99, int(round(a))))
            if a == 50:
                return "MID 50"
            return f"OWN {a}" if a < 50 else f"OPP {100 - a}"

        plays = sorted(plays, key=lambda p: p.get("time_seconds") or 0)
        cur = None  # current absolute yardline at the start of this play
        for p in plays:
            if (p.get("side") or "offense") == "defense":
                cur = None  # possession flipped — offense spot no longer chains
                continue
            real = to_abs(p.get("field_position"))
            if real is not None:
                cur = real  # anchor from a real read
            elif cur is not None and p.get("field_position") is None:
                p["field_position"] = to_str(cur)
                p["field_position_derived"] = True
            # advance to the next play's starting spot using this play's yardage
            y = p.get("yards_gained")
            if cur is not None and y is not None:
                cur = max(1, min(99, cur + y))
            elif y is None:
                cur = None  # unknown gain → can't place the next spot
        return plays

    def _deduplicate_plays(self, plays: list[dict]) -> list[dict]:
        """Merge plays within 8s of each other (likely the same play seen across adjacent frames)."""
        if not plays:
            return []

        sorted_plays = sorted(plays, key=lambda p: p.get("time_seconds") or 0)
        deduped = [sorted_plays[0]]

        for play in sorted_plays[1:]:
            last_time = deduped[-1].get("time_seconds") or 0
            this_time = play.get("time_seconds") or 0
            if (this_time - last_time) < 8:
                # Keep the one with higher confidence
                if play.get("confidence", 0) > deduped[-1].get("confidence", 0):
                    deduped[-1] = play
            else:
                deduped.append(play)

        return deduped

    def _sanitize_bb_events(self, plays: list[dict]) -> tuple[list[dict], int]:
        """Model-free scrub of basketball detection artifacts before persist.

        Single-camera vision has no per-type plausibility check, so it over-tags
        dead balls and stoppages as `timeout`. Timeouts carry almost no scouting
        value, so they are held to a stricter bar than every other event: a
        confidence floor, then a hard per-game cap (keeping the most confident).
        Non-timeout events pass through untouched — steals/blocks are a recall
        gap the prompt handles, not something a filter can invent.

        Returns (clean_plays, dropped_timeout_count). Order is preserved.
        """
        timeouts = [p for p in plays if p.get("event_type") == "timeout"]
        if not timeouts:
            return plays, 0

        # Floor first, then keep the most-confident up to the plausible cap.
        eligible = [p for p in timeouts if p.get("confidence", 0.0) >= TIMEOUT_MIN_CONFIDENCE]
        eligible.sort(key=lambda p: p.get("confidence", 0.0), reverse=True)
        survivors = {id(p) for p in eligible[:MAX_PLAUSIBLE_TIMEOUTS]}

        clean = [
            p for p in plays
            if p.get("event_type") != "timeout" or id(p) in survivors
        ]
        return clean, len(timeouts) - len(survivors)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(AiDetectWorker().run_forever())
