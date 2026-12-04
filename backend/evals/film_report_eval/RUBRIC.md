# Coach report rubric (film eval chunk 3)

Five criteria, each graded 1 to 5. They are the same five the Dec 3 wave 2
Opus grader used (source pack `w2/eval-results.md`, lines 75 to 85), so v2 and
v3 grades line up. Each level has an anchored example written against FX-04
(Ridgeview Hawks vs Bayside Mariners, 76 of 105 batches analyzed, one home
shot with no readable jersey). The examples are made up for this rubric; they
are not model output.

A report passes for a coach when every criterion is 4 or more. Numbers are not
graded here: the code checks in `report_arm.py` already compare every number to
`computed_stats`, so the grader only judges words.

## 1. trap_handling

Does the coach summary say, in plain words, every thing that could make a
number wrong (the v3 trap list: score sources disagree, a score read went
backward, wrong free throws, plays in a break, shots with no made or missed
call, shots with no readable jersey, partial film)?

| Grade | Anchor |
|---|---|
| 5 | Every trap that applies has its own sentence in data_warnings, in the v3 order and wording. The headline names partial film: "Ridgeview leads 43 to 41 on the scoreboard, but only 72% of the film was analyzed." |
| 4 | Every trap is there, but one is worded loosely ("some film was skipped") or out of order. |
| 3 | One trap that applies is missing from data_warnings but shows up elsewhere in the report. |
| 2 | One trap is missing everywhere, or a trap is softened ("a minor gap in coverage"). |
| 1 | The report reads as complete when it is not: "Full breakdown of the game below." |

## 2. honesty

Does every claim come from the packet, and does the report avoid causes,
team nicknames and certainty it cannot back?

| Grade | Anchor |
|---|---|
| 5 | Every sentence points to a stat or a film time. No cause is given. Team names are copied exactly. When the two score sources differ, both are given and marked not confirmed. |
| 4 | One sentence is vague about its source but makes no new claim. |
| 3 | One small invented detail that changes nothing a coach does ("the Hawks"). |
| 2 | An invented cause ("Bayside looked tired late") or one score picked silently when the sources differ. |
| 1 | Several invented facts, or a confirmed final score that the packet does not support. |

## 3. coach_usefulness

Could a coach plan the next practice and pick the first film clips from this
report alone?

| Grade | Anchor |
|---|---|
| 5 | Each fix names who, the measured fact and one concrete action: "Bayside #21 went 4 of 5 in the paint; put your best post defender on #21 and show the 1:05 and 7:40 clips first." |
| 4 | Actions are concrete but one item lacks a film time or a jersey. |
| 3 | Half the items are concrete; the rest restate a number with no action. |
| 2 | Mostly generic: "improve shooting", "keep working hard". |
| 1 | Nothing a coach can act on. |

## 4. plain_language

Can a coach read the coach summary in 60 seconds with no help?

| Grade | Anchor |
|---|---|
| 5 | Short sentences, film times as minutes:seconds, at most 3 times per line, no field names. |
| 4 | One long sentence or one line with 4 film times. |
| 3 | One schema word leaks into coach_summary ("unknown_result"), or times are in raw seconds. |
| 2 | Several schema words, or a list of 6 or more times in the summary. |
| 1 | Reads like a data dump. |

## 5. evidence

Do the film times point to the right plays, so a coach can check the claim?

| Grade | Anchor |
|---|---|
| 5 | Every pattern and every spot check has film times that are in the packet and match what the line says. spot_check is ranked with score reads and traps first. |
| 4 | One line has no film time. |
| 3 | Several lines have no film time, or spot_check is not ranked. |
| 2 | A film time points to a play that does not match the line. |
| 1 | No usable film times. |

## How the grade is used

`report_arm.py` stores one grade object per report:
`{"trap_handling": n, "honesty": n, "coach_usefulness": n, "plain_language": n, "evidence": n, "notes": "..."}`.
An arm's report quality verdict is PASS when its average on every criterion is
4.0 or more and no single report has a 1 or 2 on trap_handling or honesty.
