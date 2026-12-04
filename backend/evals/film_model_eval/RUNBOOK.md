# Film model eval runbook (Malcolm's team)

All commands run from the repo root with the pinned backend requirements
installed (Python 3.11 or 3.12, `pip install -r backend/requirements.txt`).
Nothing here needs a key except step (c). No key value is written in this file
or anywhere the harness writes.

Dollar figures below are ESTIMATE from `cost_sim.py` (prices from
https://platform.claude.com/docs/en/about-claude/pricing, read 2026-12-04).

## (a) Dry run in CI (zero network, zero dollars)

The unit job in `.github/workflows/ci.yml` already collects these tests:

```
pytest backend/tests/test_film_model_eval_pricing.py \
       backend/tests/test_film_model_eval_cost_sim.py \
       backend/tests/test_film_model_eval_metrics.py \
       backend/tests/test_film_model_eval_harness.py \
       backend/tests/test_film_eval_chunk3_costs.py \
       backend/tests/test_film_report_eval.py -p no:cacheprovider -ra
```

They need no network and no key (CI sets the dummy `test-anthropic-key`; the
tests use their own fake value and check it never reaches a file or stdout).

By hand, the same synthetic end to end run:

```
python -m backend.evals.film_model_eval.cost_sim --check-317     # PR #317 table, exit 0 when it matches
python -m backend.evals.film_model_eval.cost_sim                 # repriced table per candidate
python -m backend.evals.film_model_eval.harness --synth /tmp/cl_eval_fx --out /tmp/cl_eval_runs --films 3
```

The last command draws 30 synthetic 1280x720 frames, writes a gold file and a
recorded-response store, dry-runs three arms, and prints the run folder. The
expected scorecard: today-sonnet46 BASELINE, sonnet55-low-bt PASS, haiku55-low
FAIL (one truncated detection window, a missed free throw, a misread score).

## (b) $0 plumbing check on the 40 second smoke clips

Goal: prove the manifest, hashes, windowing, gold loader and run folder work on
real frames on the box, with no model call.

1. Point the harness at the frames (they never leave the box and are never
   committed):

   ```
   export CL_EVAL_FRAMES_DIR=/path/on/the/box/to/eval_frames
   ```

2. Build a manifest from frames the pipeline already extracted. Use the
   detection sampler's frames for `frames` and, if the clip has a score bug,
   the scoreboard sampler's frames for `timeline_frames`. `--t-step` is the
   seconds between frames; crops sit beside each frame and match the pattern.

   ```
   python -m backend.evals.film_model_eval.manifest --root "$CL_EVAL_FRAMES_DIR" \
       --frames "smoke1/detect/*.jpg" --t-step 2.0 --crops "{stem}_bug*.jpg" \
       --film-id smoke1 --sport basketball --duration-sec 40 --out smoke1.json
   python -m backend.evals.film_model_eval.manifest --root "$CL_EVAL_FRAMES_DIR" \
       --frames "smoke1/timeline/*.jpg" --t-step 5.0 --crops "{stem}_bug*.jpg" \
       --crops-hires "{stem}_bughr*.jpg" --key timeline_frames --out smoke1.json --append
   ```

   Adjust the globs and patterns to the folder layout on the box. Frames must
   be pre-fit to the standard tier (long edge 1568 px) exactly as the worker
   sends them today, or the cost comparison is off.

3. Label or copy gold for the clip (see GOLD_FORMAT.md) and check it:

   ```
   python -m backend.evals.film_model_eval.gold validate smoke1_gold/
   ```

4. Print calls and worst-case dollars per arm (reads no images, calls nothing):

   ```
   python -m backend.evals.film_model_eval.harness --plan --manifest smoke1.json \
       --gold smoke1_gold/ --config backend/evals/film_model_eval/configs/first_box_basketball.yaml
   ```

5. Dry-run with an empty store. Every call is marked missing (there are no
   recorded answers for real frames), so this proves hashing (the sha256 of
   every frame and crop is checked because CL_EVAL_FRAMES_DIR is set), the
   windowing, and that a run folder is written:

   ```
   : > /tmp/empty_store.jsonl
   python -m backend.evals.film_model_eval.harness --manifest smoke1.json --gold smoke1_gold/ \
       --config backend/evals/film_model_eval/configs/first_box_basketball.yaml \
       --store /tmp/empty_store.jsonl --out eval_runs
   ```

   Pass: the command prints a run folder holding raw/, calls.jsonl,
   metrics.json, cost.json and scorecard.md, and cost.json says DRY-RUN with
   spent_live_usd 0. A sha256 mismatch stops the run with the file name.

## (c) First live arm comparison: one sanctioned basketball game, cap $30

Run only after Jason approves the spend. Use the Message Batches API
(`--batch`, 50% off), which is what the $30 plan assumes: at standard prices
the same arms cost about twice as much and would not fit.

1. Build the manifest for the game as in (b): `frames` with the detection
   sampler's frames after dead-time skip (the default cap is 175 windows of 5,
   so about 875 frames) and `timeline_frames` with the scoreboard sampler's
   frames (up to 180 windows of 6). Gold must have `has_scoreboard: true` and
   the published final score.

2. Put the key in an environment variable on the box yourselves. Pick any name;
   the harness only ever records the name. The example uses
   `CL_EVAL_ANTHROPIC_KEY`.

3. Check the plan, then run:

   ```
   python -m backend.evals.film_model_eval.harness --plan --manifest game1.json --gold game1_gold/ \
       --config backend/evals/film_model_eval/configs/first_box_basketball.yaml

   export CL_EVAL_ALLOW_SPEND=1
   python -m backend.evals.film_model_eval.harness --live --batch --max-usd 30 \
       --key-env CL_EVAL_ANTHROPIC_KEY \
       --manifest game1.json --gold game1_gold/ \
       --config backend/evals/film_model_eval/configs/first_box_basketball.yaml \
       --out eval_runs --ledger eval_runs/ledger.csv --films 1
   unset CL_EVAL_ALLOW_SPEND
   ```

   Live mode refuses to start (exit 2) unless CL_EVAL_ALLOW_SPEND is exactly
   `1`, `--max-usd` is given and the key variable is set. Before each batch
   chunk (50 requests by default, `--batch-chunk`) the harness adds up the
   worst case (every input token at the cache-write rate plus every
   max_tokens token at the output rate) and refuses the chunk if spend so far
   plus that worst case would pass the cap. A refused run exits 3 and keeps
   everything already paid for: each response is written to `raw/` and its
   ledger row appended the moment it arrives (live and batch), and an arm the
   cap cut short is still scored, marked `INCOMPLETE (spend cap)`, with its
   unrun windows counted as missing.

   The config says `batch: true`, so a live run of this config batches even
   without `--batch`; the command above passes `--batch` anyway. Only
   `--no-batch` turns it off, and the $30 plan does not fit without batch.

4. Arms, in run order. The baseline runs first, so the pass bars have
   something to compare against even if the cap or the Saturday 5 AM CT stop
   ends the run early; the rest run cheapest first, so a stop still leaves the
   most arms:

   | order | arm | stage | model and settings | expected (batch, ESTIMATE) |
   |---|---|---|---|---|
   | 1 | baseline-sonnet46 | detect and timeline | Sonnet 4.6 (today) | $7.44 ($5.53 detect, $1.91 timeline) |
   | 2 | tl-haiku55-std | timeline | Haiku 5.5, effort low, thinking disabled, standard crops | $0.07 |
   | 3 | tl-haiku55-hires | timeline | Haiku 5.5, effort low, thinking disabled, high-res crops | $0.14 |
   | 4 | tl-haiku45 | timeline | Haiku 4.5 | $0.64 |
   | 5 | det-sonnet55-low-bt | detect | Sonnet 5.5, effort low, thinking between_tools | $4.18 |
   | 6 | det-sonnet55-low | detect | Sonnet 5.5, effort low, adaptive thinking | $4.79 |
   | 7 | det-sonnet55-medium | detect | Sonnet 5.5, effort medium, adaptive thinking | $5.39 |
   | | total | | | $22.65 |

   Math: `python -m backend.evals.film_model_eval.cost_sim --json`, key
   `first_box_plan`, which prices 175 detect calls and 180 timeline calls with
   the brief's factors (text tokens x1.35, 1,707 detection output tokens per
   call) and prices effort (cost_sim.EFFORT_THINKING_FACTOR, ESTIMATE): with
   adaptive thinking, output x1.3 at low, x1.6 at medium, x2.0 at high; with
   no up-front thinking, x1.0, x1.1 and x1.2. The effort page gives no
   numbers per level, so the run measures them. Opus 5.5 low (about $9.57
   batch) is left out: it would take the total past $30.

   Spend guard check (ESTIMATE): with the per-chunk worst case above and actual
   spend at the expected figures, the tightest point is the last chunk of
   det-sonnet55-medium, which leaves about $6.30 of the $30 under the cap. The
   baseline runs first, when nothing has been spent, so it is never refused.
   Every chunk passes if real spend runs up to about 25% over the estimate; at
   30% over, only the tail of det-sonnet55-medium is refused, and its paid
   chunks are kept and scored as incomplete.

5. After the run, check the ledger total against the Console usage page for the
   same hour.

## (c2) Football dry run and jersey reader arms (chunk 3)

Football and flag football stay dry run and synthetic (Malcolm addendum 4):

```
python -m backend.evals.film_model_eval.harness --synth /tmp/cl_eval_fb --synth-sport football \
       --out /tmp/cl_eval_runs --films 3
python -m backend.evals.film_model_eval.harness --synth /tmp/cl_eval_flag --synth-sport flag_football \
       --out /tmp/cl_eval_runs --films 3
```

Each config may add a `jersey` stage. It sends the worker's jersey layout
("Moment N:", then the left and right zoom tiles) for every entry of the
manifest's `jersey_plays`, and scores reads with `metrics.jersey_metrics`
(PASS_BARS.md bars 15 to 17). Expected dry-run verdicts with `--films 3`:
haiku55-low FAIL (a missed penalty, a misread down, a wrong jersey), both
Sonnet 5.5 arms PASS. With fewer films the Sonnet 5.5 arms show PENDING,
because the scoreboard bar needs three films.

Jersey reader arms, dollars per football game (ESTIMATE, live; the jersey pass
never runs on Batch). From `python -m backend.evals.film_model_eval.chunk3_costs`:
90 plays (MAX_JERSEY_PLAYS) x 10 tiles (JERSEY_FRAMES_PER_PLAY 5, two zooms each)
on a 1440 x 1053 tile, plus the 375-token jersey prompt on every call (it is under
the minimum cacheable length, so it is never cached; cost_sim leaves it out).

| Arm | Image tokens per call | $ per game, cost_sim | $ per game with prompt |
|---|---|---|---|
| Sonnet 4.6, standard tiles (today) | 15,640 | 4.63 | 4.73 |
| Sonnet 5.5 standard, low adaptive | 15,640 | 3.29 | 3.38 |
| Sonnet 5.5 standard, low between_tools | 15,640 | 3.18 | 3.27 |
| Sonnet 5.5 high-res, low adaptive | 19,760 | 4.03 | 4.12 |
| Sonnet 5.5 high-res, low between_tools | 19,760 | 3.92 | 4.01 |

Sonnet 5.5 rows apply the new tokenizer factor 1.35 to text and output; the
adaptive rows also apply thinking factor 1.3 (cost_sim D3). A jersey arm ships
only if jersey accuracy is not worse, wrong reads are not above today's, and
the read rate is within 2 points (PASS_BARS.md 15 to 17).

## (c4) Compact JSON arms (chunk 4), cap $20

Run after (c) on the same manifest and gold, and only after Jason approves the
spend. Config: `configs/compact_basketball.yaml`. The compact arms send the
worker's compact format note after the unchanged detection prompt, decode each
reply the way the worker does and score it with the worker's own JSON parse.

```
python -m backend.evals.film_model_eval.harness --plan --manifest game1.json --gold game1_gold/ \
    --config backend/evals/film_model_eval/configs/compact_basketball.yaml

export CL_EVAL_ALLOW_SPEND=1
python -m backend.evals.film_model_eval.harness --live --batch --max-usd 20 \
    --key-env CL_EVAL_ANTHROPIC_KEY \
    --manifest game1.json --gold game1_gold/ \
    --config backend/evals/film_model_eval/configs/compact_basketball.yaml \
    --out eval_runs --ledger eval_runs/ledger.csv --films 1
unset CL_EVAL_ALLOW_SPEND
```

| order | arm | expected (batch, ESTIMATE) |
|---|---|---|
| 1 | baseline-sonnet46 | $5.53 |
| 2 | det-sonnet46-compact | $3.91 |
| 3 | det-sonnet55-low-bt | $4.18 |
| 4 | det-sonnet55-low-bt-compact | $2.72 |
| | total | $16.34 |

Math: 175 detect calls priced by `cost_sim.detect_stage` at batch prices; the
compact arms use the typical output ratio 0.265 from `chunk3_costs.py` and add
the cached format note to the input. Run all four arms in one harness call:
each compact arm names its verbose twin in `compare_to`, and its bars are
scored against that twin (bar 18), so the twin must be in the same run.

Read the result with PASS_BARS.md bar 18. The scorecard marks each compact
arm's bars "(vs <twin>)" and adds the two compact bars (repair rate and
replies only a lenient parse would keep). In `calls.jsonl`, `compact_repairs`
lists each repair per call and `json_valid_lenient_only` marks a reply that a
lenient parse would have kept but production would have dropped.

## (c3) Report writer arm (chunk 3)

```
python -m backend.evals.film_report_eval.report_arm            # dry run, synthetic recorded replies
```

Grades Sonnet 4.6, Sonnet 5.5, Opus 5.5 and Haiku 5.5 on the v3 prompts with
computed_stats. Code checks (numbers, schema words, traps, causes, both score
lines) run on every reply; the rubric grade (RUBRIC.md, grader_prompt.txt)
comes from the recorded file in dry run. The recorded replies are hand-written
with planted defects: the expected scorecard is sonnet55 and opus55 PASS,
sonnet46 and haiku55 FAIL. That checks the plumbing, not the models. Live
report runs are not part of chunk 3.

## (d) Reading the scorecard

`scorecard.md` in the run folder is one page:

* The header says DRY-RUN or MEASURED. Only MEASURED dollars are real spend.
* One row per arm: verdict (BASELINE, PASS, FAIL or PENDING), dollars per stage
  and total, and the headline metrics (shot recall, made/miss accuracy, free
  throws found, final score, scoreboard digit agreement, JSON validity,
  truncations, p50 and p95 latency).
* Under the table, every bar that failed or is pending, with the numbers.
  PASS_BARS.md says what each bar means.
* Batch latency is queue time, not model time; do not compare it with live
  latency.
* Thinking tokens: the API reports one output_tokens figure. The split between
  thinking and visible text is ESTIMATE (visible text length / 4 x tokenizer
  factor) unless every call reports it, in which case it says MEASURED.
* `metrics.json` has every metric per arm; `cost.json` has dollars per stage;
  `calls.jsonl` has one line per call; `raw/<arm>/` has each response.

A cheaper arm ships only when every bar that applies is PASS. The scoreboard
digit bar stays PENDING until three films with a score bug are in
(`--films 3` on the third run).

## What this harness does not run yet

* Opus verify and play-grade are priced in cost_sim.py only. The jersey
  stage runs in the harness (dry run); the report writer runs in
  film_report_eval/report_arm.py (dry run).
* Requests copy the worker's layout at 5b14dc8: the system prompt is the
  worker's own prompt text (read from worker_ai_detect.py without importing
  it), and the user content is "Frame N (timestamp Ts):", the frame, then
  "Frame N lower score/overlay crop:" and "Frame N upper score/overlay crop:"
  with each crop (line 2135); the timeline uses "Frame N (t=Ts):" then the
  crops (line 2744). The worker also puts a per-job team context in front of
  the detection prompt (line 3033, built by _build_team_context at line 241);
  the harness has no job, so it adds nothing unless a stage sets
  `system_prefix` to the same text in a copy of the config.
* The fast-path made/miss verify (flag DETECT_FAST_RESULT_VERIFY) and the
  basketball deep path are not run.
