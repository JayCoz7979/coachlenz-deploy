# Ship bars for a model change

Every arm is compared with the baseline arm (today's models, `baseline: true` in
the run config) on the same frames and the same gold. The scorecard marks each
bar PASS, FAIL or PENDING. An arm ships only when every bar that applies to it
is PASS. A cheaper arm that fails any bar does not ship, no matter the savings.
PENDING means the evidence is not in yet (for example fewer than 3 scoreboard
films); it is not a pass.

"2 points" means 2 percentage points (0.02 on the 0 to 1 scale metrics.py
reports). The harness constant is `PASS_POINTS` in harness.py.

## Every arm

1. JSON validity rate is not below the baseline's (any drop fails).
2. No silent truncation: any call that stopped at `max_tokens` fails the arm.

## Basketball detection (arms that change the detect stage)

3. Made/miss accuracy on matched shots is not worse than baseline by more than
   2 points. A matched shot with no made or miss call counts as wrong.
4. Shot recall (plus or minus 2.0 s) is not worse than baseline by more than 2
   points.
5. Free throws found is not worse than baseline by more than 2 points.
6. Final score is exact on scoreboard film: both numbers equal the gold final.
   The score reads carry no team names, so the two numbers may come back in
   either order; a swapped pair still counts as exact and is flagged
   `final_score_swapped` in metrics.json for a person to check.
7. Scoring plays are unchanged versus the baseline arm (count of made shots
   that appear, disappear or change value, matched by time).

## Scoreboard model change (arms that change the timeline stage)

8. Digit agreement with gold is at least 98% across 3 or more films with a
   score bug. With fewer films the bar is PENDING (pass `--films N` to the
   harness with the number of films covered so far). Any single film under 98%
   fails at once.
9. Scoring plays from the score timeline are unchanged versus the baseline arm.
10. Final score from the last good score read is exact.

## Football detection

11. Play recall and down and distance accuracy are not worse than baseline by
    more than 2 points.
12. Jersey accuracy is not worse than baseline (read rate may go up).
13. Scoring plays are unchanged versus the baseline arm.
14. Play type, formation, personnel and penalties found are each not worse
    than baseline by more than 2 points (chunk 3). Penalties are graded on
    presence only: DETECTION_PROMPT has no penalty field, so a play whose
    result is "Penalty" is the only signal.

## Jersey pass (arms that change the jersey stage, football only)

15. Jersey pass accuracy (correct accepted reads over accepted reads matched
    to a gold play) is not worse than baseline.
16. Wrong accepted reads are not above baseline. A read is accepted the way
    the worker accepts it: a legal 0 to 99 number at confidence 0.5 or more.
    A wrong number is worse than no number, because it puts the wrong player
    in the personnel report.
17. Read rate is not worse than baseline by more than 2 points.

## Compact detection JSON (arms with `compact_json: true`, chunk 4)

18. Each compact arm is judged against the verbose arm on the same model and
    settings (det-sonnet46-compact against baseline-sonnet46,
    det-sonnet55-low-bt-compact against det-sonnet55-low-bt), not only against
    the baseline. It must pass bars 1 to 7 against that arm, scored with the
    worker's own JSON parse (`harness.worker_parse`, the same rules as
    `worker_ai_detect._loads_object`), so a reply only counts when production
    would have kept it. It must also have `compact_repairs` equal to 0 on at
    least 99% of calls, and `json_valid_lenient_only` on no call. A repair is
    a reply the decoder had to fix (a code out of range, a play that is not an
    object, both top keys), so a high count means the model is not following
    the format and the plays it sent are guesses.

## Where these tighten the brief, and why

* Truncation: the brief fails "silent truncation". In production a detection
  call that stops at `max_tokens` is only logged (worker_ai_detect.py line 2568
  at 5b14dc8) and the window's plays are lost, so every `max_tokens` stop is
  silent from the coach's side. The harness therefore fails an arm on any
  `stop_reason` of `max_tokens`. This matters more on 5.x models because
  thinking tokens count toward `max_tokens`
  (https://platform.claude.com/docs/en/build-with-claude/thinking, read
  2026-12-04), and the timeline stage runs at max_tokens 600.
* Scoreboard 98% is measured against gold, not only against the baseline arm:
  agreement with a baseline that misreads the bug would pass a model that
  misreads it the same way. Agreement with the baseline arm is still shown in
  the scoring-plays-changed count.
* Final score is checked per stage: a detect-only arm takes its final score
  from the detection's own `score_reads`, a timeline-only arm from its timeline
  reads, so each arm is judged on the score source it would change.

## What these bars do not cover

Report-writer quality (coach rubric), the Opus verify stage, the jersey stage
and the play-grade pass are priced in cost_sim.py but not run by this harness in
chunk 1. They need their own eval before a model change there ships.
