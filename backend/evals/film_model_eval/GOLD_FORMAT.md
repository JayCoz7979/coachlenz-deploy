# Gold label format (coachlenz-film-gold/1)

Gold is the human truth for one film. Every model arm is scored against it, so
the eval is only as good as the gold. Label from the film itself, then check the
totals against the published box score or final score and the coach's notes.

A gold set is either:

* one JSON file, or
* a folder holding `meta.json` plus the CSVs in `templates/`
  (`basketball_events.csv` or `football_plays.csv`, and `scoreboard.csv`).

Check a gold set before a run (no network, no model):

```
python -m backend.evals.film_model_eval.gold validate path/to/gold_folder_or_file
python -m backend.evals.film_model_eval.gold templates path/to/new_folder
```

`validate` prints one line per problem (file, row, field) and exits 1, or prints
`OK ...` with the row counts and final score.

## Time

Every row has `t_sec`: seconds from the start of the film file (not the game
clock). The harness turns a model's `frame` number into the same scale
(`t_sec = window start + (frame - 1) x frame spacing`), and metrics.py matches a
predicted row to a gold row when they are within the tolerance (default plus or
minus 2.0 s). Rows must be in time order. The game clock as shown goes in
`clock` (text, for example `7:12`).

## meta.json

| field | required | meaning |
|---|---|---|
| format | yes | `coachlenz-film-gold/1` |
| sport | yes | `basketball`, `football` or `flag_football` |
| film_id | yes | the eval's name for the film (never a coach or school name) |
| duration_sec | no | length of the film file |
| has_scoreboard | no | true if a score bug is visible (enables the final score and scoreboard bars) |
| events_complete | no, default true | false if the film is partial; turns off the "made shots add up to the final score" check |
| final_score | yes | `{"home": n, "away": n}` from the published result |
| period_scores | no | list of `{"period", "home", "away"}`; must add up to final_score |

`templates/meta.example.json` is a filled-in shape.

## Basketball events (basketball_events.csv, or "events" in JSON)

| column | required | values |
|---|---|---|
| t_sec | yes | number |
| period | no | whole number 1 or more (overtime is 5, 6, ...) |
| clock | no | game clock as shown |
| event_type | yes | made_fg, missed_fg, made_ft, missed_ft, turnover, steal, block, off_rebound, def_rebound, foul, timeout |
| team | yes | home or away |
| shot_value | shots | 1 for a free throw, 2 or 3 for a field goal. When blank: a free throw gets 1; a field goal gets 3 from Left or Right Corner 3, Left or Right Wing 3, Top of Key 3 or Half Court, and 2 from any other zone |
| shooter_jersey | no | jersey number as text, 0 to 99, only if readable on film |
| court_zone | field goals | one of the `shot_zone` values DETECTION_PROMPT_BASKETBALL uses (worker_ai_detect.py line 571 at 5b14dc8): Free Throw Line, Restricted Area, Paint Non-RA, Left Corner 3, Right Corner 3, Left Wing 3, Right Wing 3, Top of Key 3, Left Elbow Mid, Right Elbow Mid, Left Mid-Range, Right Mid-Range, Mid-Range Center, Half Court |
| note | no | free text |

Checks: a free throw has shot_value 1, a field goal has 2 or 3, shot_value is
only for shots, and (when events_complete is true) made shots add up to
final_score.

Mapping from detection JSON (DETECTION_PROMPT_BASKETBALL, line 510): a `shot`
is a free throw when `shot_type` is Free Throw or `shot_zone` is Free Throw
Line; `result` Made, And-1 or Good becomes made_fg or made_ft, Missed or
Blocked becomes missed_fg or missed_ft, and a null result becomes an attempt
with no make or miss call (counted against made/miss accuracy as "no call");
`shot_type` 3-Pointer or a three-point zone gives shot_value 3; `shot_zone`
maps to court_zone; `primary_player_jersey` maps to shooter_jersey; `rebound` with side offense becomes off_rebound, otherwise
def_rebound; `turnover`, `steal`, `block`, `foul`, `timeout` keep their names.
The detection JSON has no team field, so predicted rows carry team None and
per-team points from events land in an "unattributed" bucket (see metrics.py).

## Football plays (football_plays.csv, or "plays" in JSON)

| column | required | values |
|---|---|---|
| t_sec | yes | snap time, number |
| quarter | no | whole number 1 or more |
| clock | no | game clock as shown |
| offense_team | no | home or away |
| down | no | 1 to 4 |
| distance | no | yards to go |
| field_position | no | `OWN 32` or `OPP 14` (the yard line, from the offense's view) |
| formation | no | text, as DETECTION_PROMPT names it (line 260) |
| personnel | no | two digits, for example `11` |
| play_type | yes | Run, Pass, Screen, Draw, Option, RPO, QB Sneak, Other, Punt, Field Goal, PAT, Kickoff, Kick Return, Punt Return, Two-Point |
| result | no | text result (for example Complete, Incomplete, Touchdown) |
| yards_gained | no | whole number, negative allowed |
| scoring | no | TD, FG, PAT, 2PT, Safety, or blank |
| penalty | no | text, blank if none |
| primary_jersey | no | ball carrier or target jersey as text, only if readable |
| note | no | free text |

How the harness grades each column (chunk 3):

* down and distance: both must match on a matched play.
* formation, personnel, play_type: exact text match on a matched play.
* yards_gained: mean absolute error over plays where both have a number.
* scoring: TD from a result that says touchdown; FG or PAT from a result of
  `Made` on a Field Goal or PAT play (DETECTION_PROMPT's kick result is `Made`).
  DETECTION_PROMPT has no 2PT or Safety value, so the model cannot score those
  today; label them anyway so the gap shows.
* penalty: presence only. DETECTION_PROMPT has no penalty field, so a play whose
  result is `Penalty` is the model's only signal. A flag on a play that also
  gained yards cannot be told apart from a clean gain. Write the foul, side and
  yards in the text for the record.
* primary_jersey: graded twice. The bulk detect read (`primary_player_jersey`)
  and, when the arm has a `jersey` stage, the jersey pass (JERSEY_PROMPT). The
  jersey pass accepts a read the way the worker does: a legal 0 to 99 number at
  confidence 0.5 or more. A wrong accepted read is counted on its own.

The jersey stage needs `jersey_plays` in the manifest: one entry per play with
`t_sec` and `tiles` (the player tiles in the worker's order, moment by moment,
left then right, each with `path`, `sha256`, `width`, `height`, `moment`,
`tile`). A second set such as `tiles_hires` sits beside it and an arm picks it
with `tile_set`. `python -m backend.evals.film_model_eval.harness --synth DIR
--synth-sport football` writes a synthetic example.

### Flag football

Use `sport: flag_football` and the same columns. The worker runs flag football
through the same DETECTION_PROMPT and jersey pass as tackle football
(worker_ai_detect.py, sport checks for "football" and "flag_football"), so the
gaps are in the prompt, not the harness:

* Fewer players (often 5 on 5 or 7 on 7), no offensive line, no tackles (a flag
  pull ends the play), no kicking in most leagues. Leave personnel blank: the
  personnel bar is skipped for flag football.
* The field is shorter (often 70 yards with a midfield line to gain), so
  distance is often to the line to gain, not 10 yards.
* Extra points are run or thrown from the 5 or the 12 for 1 or 2 points. Label
  them as Two-Point or PAT with scoring 2PT or PAT; DETECTION_PROMPT cannot say
  2PT today.
* Penalties differ (flag guarding, no-run zones, illegal contact). Same
  presence-only grading.

## Scoreboard timeline (scoreboard.csv, or "scoreboard" in JSON)

One row per sampled frame you can read, the score and clock exactly as the
score bug shows them.

| column | required | values |
|---|---|---|
| t_sec | yes | number |
| period | no | whole number |
| home | yes | whole number |
| away | yes | whole number |
| clock | no | as shown, for example `4:58` |
| clock_running | no | true or false |

Checks: rows in time order, and neither score ever goes down.

## Labeling tips

* Label the score bug at the same sampled frames the harness manifest lists, so
  every read has a gold row.
* When a play or event is not visible on film, leave it out and set
  events_complete false rather than guessing.
* A second labeler (Fable 5.2 or Opus 5.5 at high effort, batch) is for
  disagreements only, per the brief; it is not part of this package.
