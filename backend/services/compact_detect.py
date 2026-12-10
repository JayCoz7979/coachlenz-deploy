"""Compact JSON output for the detect calls (flag detect_compact_json, off by default).

Why: every detect call returns one JSON object per play with every field the
prompt lists, mostly null or false. Output tokens are the priciest tokens in
the call. Compact mode asks the model for the same facts with short keys,
enum values as small integer codes, and null, false and empty fields left out.
``decode()`` turns that back into exactly the dict the verbose prompt returns
today, so nothing downstream changes and no coaching field or play is dropped.

How it is wired (worker_ai_detect.py): the flag adds ``addendum(sport)`` AFTER
the unchanged detect prompt in the system text (so the cached prefix is still
one block, read on every later call), and runs ``decode()`` on the parsed
reply before any other code sees it. With the flag off nothing here runs and
the request is byte for byte today's.

Rules the decoder keeps:
  * every key in the prompt's JSON template comes back; a left-out key gets
    null, false (a boolean field) or [] (players)
  * an enum code (an int, a whole float or a digit string) inside the table
    becomes its value; a label the model wrote out passes through unchanged,
    so an unexpected label is never lost; a number outside the table becomes
    null (chunk 4: a stray int must never reach code that expects text)
  * compact plays written under "plays" are decoded too (chunk 4)
  * a key the tables do not know passes through unchanged
  * a reply that is already verbose (long keys under "plays") is returned as is

Pure standard library. No model, DB or network imports.
"""
from __future__ import annotations

import json
from typing import Any, Optional

# Frozen from DETECTION_PROMPT_BASKETBALL (worker_ai_detect.py, chunk 2 tree). test_compact_detect.py
# re-reads the prompt with ast and fails if a key, default or enum value drifts.
BB_TEMPLATE = {'side': 'offense',
 'attack_direction': None,
 'frame': 1,
 'event_type': 'shot',
 'result': None,
 'score_margin': None,
 'quarter': None,
 'shot_clock_range': None,
 'confidence': 0.85,
 'blind_spot': None,
 'play_action': None,
 'shot_zone': None,
 'shot_type': None,
 'shot_distance_ft': None,
 'screen_type': None,
 'ball_screen_position': None,
 'transition_type': None,
 'paint_touch': False,
 'kick_out': False,
 'assist_type': None,
 'motion': False,
 'vs_zone': False,
 'zone_offense_action': None,
 'press_break_action': None,
 'clutch_situation': False,
 'foul_drawn_action': None,
 'inbound_type': None,
 'inbound_side': None,
 'inbound_set': None,
 'inbound_primary_action': None,
 'inbound_scorer_position': None,
 'inbound_defense_coverage': None,
 'inbound_situation': None,
 'inbound_result_zone': None,
 'defensive_scheme': None,
 'hedge_style': None,
 'help_defense': None,
 'deny_style': None,
 'press_trigger': None,
 'oob_defense_coverage': None,
 'players': [],
 'primary_player_jersey': None,
 'play_description': None}
BB_SHORT = {'side': 's',
 'attack_direction': 'ad',
 'frame': 'f',
 'event_type': 'et',
 'result': 'r',
 'score_margin': 'sm',
 'quarter': 'q',
 'shot_clock_range': 'scr',
 'confidence': 'c',
 'blind_spot': 'bs',
 'play_action': 'pa',
 'shot_zone': 'sz',
 'shot_type': 'st',
 'shot_distance_ft': 'sdf',
 'screen_type': 'sty',
 'ball_screen_position': 'bsp',
 'transition_type': 'tt',
 'paint_touch': 'pt',
 'kick_out': 'ko',
 'assist_type': 'at',
 'motion': 'm',
 'vs_zone': 'vz',
 'zone_offense_action': 'zoa',
 'press_break_action': 'pba',
 'clutch_situation': 'cs',
 'foul_drawn_action': 'fda',
 'inbound_type': 'it',
 'inbound_side': 'is',
 'inbound_set': 'ise',
 'inbound_primary_action': 'ipa',
 'inbound_scorer_position': 'isp',
 'inbound_defense_coverage': 'idc',
 'inbound_situation': 'isi',
 'inbound_result_zone': 'irz',
 'defensive_scheme': 'ds',
 'hedge_style': 'hs',
 'help_defense': 'hd',
 'deny_style': 'dst',
 'press_trigger': 'ptr',
 'oob_defense_coverage': 'odc',
 'players': 'pl',
 'primary_player_jersey': 'ppj',
 'play_description': 'pd'}
BB_ENUMS = {'side': ['offense', 'defense', 'transition'],
 'attack_direction': ['left', 'right'],
 'event_type': ['shot',
                'turnover',
                'foul',
                'rebound',
                'assist',
                'steal',
                'block',
                'timeout',
                'possession'],
 'result': ['Made',
            'Missed',
            'Blocked',
            'And-1',
            'Fouled',
            'Stolen',
            'Out of Bounds',
            'Offensive Foul',
            'Good'],
 'score_margin': ['Up 10+', 'Up 1-9', 'Tied', 'Down 1-9', 'Down 10+'],
 'shot_clock_range': ['Early (>15s)', 'Mid (8-14s)', 'Late (<7s)', 'Buzzer'],
 'play_action': ['Pick and Roll',
                 'Pick and Pop',
                 'Isolation',
                 'Post Up',
                 'Drive and Kick',
                 'DHO (Dribble Handoff)',
                 'Off-Ball Screen',
                 'Catch and Shoot',
                 'Transition Layup',
                 'Putback',
                 'BLOB',
                 'SLOB',
                 'Horns',
                 'Elbow Set',
                 'Curl',
                 'Backdoor Cut',
                 'Lob',
                 'Other'],
 'shot_zone': ['Free Throw Line',
               'Restricted Area',
               'Paint Non-RA',
               'Left Corner 3',
               'Right Corner 3',
               'Left Wing 3',
               'Right Wing 3',
               'Top of Key 3',
               'Left Elbow Mid',
               'Right Elbow Mid',
               'Left Mid-Range',
               'Right Mid-Range',
               'Mid-Range Center',
               'Half Court'],
 'shot_type': ['Free Throw',
               'Layup',
               'Dunk',
               'Floater',
               'Pull-Up Jumper',
               'Catch and Shoot',
               'Step-Back',
               'Post Fade',
               'Hook Shot',
               'Tip-In',
               'Bank Shot',
               '3-Pointer'],
 'screen_type': ['Ball Screen',
                 'Off-Ball Screen',
                 'Double Screen',
                 'Flare Screen',
                 'Back Screen',
                 'Cross Screen',
                 'Stagger'],
 'ball_screen_position': ['Top', 'Wing Left', 'Wing Right', 'Elbow', 'Drag'],
 'transition_type': ['Primary Break', 'Secondary Break', 'Early Offense'],
 'assist_type': ['Drive and Kick', 'Post Kick', 'Skip Pass', 'Hand-Off', 'Corner Kick', 'Swing'],
 'zone_offense_action': ['Skip Pass',
                         'High Post Entry',
                         'Flash Cut',
                         'Baseline Runner',
                         'Corner Flash',
                         'Swing Pass',
                         'Dribble Entry'],
 'press_break_action': ['Push Center', 'Outlet Wing', 'Long Pass', 'Dribble Up', 'Stack Break'],
 'foul_drawn_action': ['Drive',
                       'Post Move',
                       'Pump Fake',
                       'Catch and Shoot',
                       'Screen Set',
                       'And-1 Drive'],
 'inbound_type': ['BLOB', 'SLOB'],
 'inbound_side': ['Left Baseline',
                  'Right Baseline',
                  'Under Basket',
                  'Left Sideline',
                  'Right Sideline',
                  'Half Court',
                  'Frontcourt Left',
                  'Frontcourt Right'],
 'inbound_set': ['Stack', 'Box', 'Line', 'Diamond', 'Horns', 'Spread', '1-4 High'],
 'inbound_primary_action': ['Back Screen',
                            'Flare Screen',
                            'Cross Screen',
                            'Rub Cut',
                            'Lob Over Top',
                            'Post Seal',
                            'Pin Down',
                            'Curl Cut',
                            'Straight Cut',
                            'Quick Hitter Direct',
                            'Double Screen',
                            'Stagger Screen',
                            'Fake Reverse',
                            'Step-In'],
 'inbound_scorer_position': ['Free Throw Line',
                             'Restricted Area',
                             'Paint Non-RA',
                             'Left Corner 3',
                             'Right Corner 3',
                             'Left Wing 3',
                             'Right Wing 3',
                             'Top of Key 3',
                             'Left Elbow Mid',
                             'Right Elbow Mid',
                             'Left Mid-Range',
                             'Right Mid-Range',
                             'Mid-Range Center',
                             'Half Court'],
 'inbound_defense_coverage': ['Man Switch',
                              'Man No Switch',
                              'Zone',
                              'Box and 1',
                              'Deny Inbounder',
                              'Full Denial All',
                              'ICE Baseline',
                              'Blitz Cutter'],
 'inbound_situation': ['End of Quarter',
                       'End of Game (<30s)',
                       'After Score Normal',
                       'After Timeout',
                       'Foul Situation',
                       'Normal Halfcourt'],
 'inbound_result_zone': ['Free Throw Line',
                         'Restricted Area',
                         'Paint Non-RA',
                         'Left Corner 3',
                         'Right Corner 3',
                         'Left Wing 3',
                         'Right Wing 3',
                         'Top of Key 3',
                         'Left Elbow Mid',
                         'Right Elbow Mid',
                         'Left Mid-Range',
                         'Right Mid-Range',
                         'Mid-Range Center',
                         'Half Court'],
 'defensive_scheme': ['Man',
                      'Zone',
                      'Zone 2-3',
                      'Zone 3-2',
                      'Zone 1-3-1',
                      'Match-Up Zone',
                      'Full Court Press Man',
                      'Full Court Press Zone',
                      'Half Court Trap'],
 'hedge_style': ['Hard Hedge',
                 'Drop Coverage',
                 'Switch',
                 'ICE/Push',
                 'Blitz/Double',
                 'Hedge and Recover'],
 'help_defense': ['Collapsing', 'Weak Side Help', 'No Help', 'Sagging'],
 'deny_style': ['Full Denial', 'Open/Sag', 'Body-Up'],
 'press_trigger': ['Made Basket', 'Turnover', 'Always'],
 'oob_defense_coverage': ['Man Switch',
                          'Man No Switch',
                          'Zone',
                          'Box and 1',
                          'Deny Inbounder',
                          'Full Denial All']}

# Frozen from DETECTION_PROMPT (worker_ai_detect.py, chunk 2 tree). test_compact_detect.py
# re-reads the prompt with ast and fails if a key, default or enum value drifts.
FB_TEMPLATE = {'side': 'offense',
 'frame': 1,
 'down': None,
 'distance': None,
 'field_position': None,
 'formation': None,
 'play_type': None,
 'personnel': None,
 'result': None,
 'yards_gained': None,
 'confidence': 0.8,
 'blind_spot': None,
 'hash_position': None,
 'motion': False,
 'motion_type': None,
 'receiver_alignment': None,
 'run_direction': None,
 'run_gap': None,
 'run_concept': None,
 'pass_concept': None,
 'pass_depth': None,
 'target_area': None,
 'tempo': None,
 'score_situation': None,
 'play_description': None,
 'is_play_action': False,
 'screen_subtype': None,
 'goal_line': False,
 'defensive_front': None,
 'coverage': None,
 'coverage_shell': None,
 'safety_rotation': None,
 'corner_technique': None,
 'blitz': None,
 'pressure_type': None,
 'pressure_gap': None,
 'linebacker_alignment': None,
 'ol_stance': None,
 'ol_hand_weight': None,
 'ol_splits': None,
 'key_pre_snap_tell': None,
 'db_leverage': None,
 'lb_depth_tell': None,
 'safety_depth_tell': None,
 'players': [],
 'primary_player_jersey': None,
 'st_unit': None,
 'kick_direction': None,
 'kick_result': None,
 'return_scheme': None,
 'coverage_result': None,
 'fg_distance_yds': None,
 'snap_quality': None,
 'block_attempt': False,
 'st_fake': False}
FB_SHORT = {'side': 's',
 'frame': 'f',
 'down': 'd',
 'distance': 'di',
 'field_position': 'fp',
 'formation': 'fo',
 'play_type': 'pt',
 'personnel': 'pe',
 'result': 'r',
 'yards_gained': 'yg',
 'confidence': 'c',
 'blind_spot': 'bs',
 'hash_position': 'hp',
 'motion': 'm',
 'motion_type': 'mt',
 'receiver_alignment': 'ra',
 'run_direction': 'rd',
 'run_gap': 'rg',
 'run_concept': 'rc',
 'pass_concept': 'pc',
 'pass_depth': 'pd',
 'target_area': 'ta',
 'tempo': 't',
 'score_situation': 'ss',
 'play_description': 'pde',
 'is_play_action': 'ipa',
 'screen_subtype': 'ssu',
 'goal_line': 'gl',
 'defensive_front': 'df',
 'coverage': 'co',
 'coverage_shell': 'cs',
 'safety_rotation': 'sro',
 'corner_technique': 'ct',
 'blitz': 'b',
 'pressure_type': 'pty',
 'pressure_gap': 'pg',
 'linebacker_alignment': 'la',
 'ol_stance': 'os',
 'ol_hand_weight': 'ohw',
 'ol_splits': 'osp',
 'key_pre_snap_tell': 'kpst',
 'db_leverage': 'dl',
 'lb_depth_tell': 'ldt',
 'safety_depth_tell': 'sdt',
 'players': 'pl',
 'primary_player_jersey': 'ppj',
 'st_unit': 'su',
 'kick_direction': 'kd',
 'kick_result': 'kr',
 'return_scheme': 'rs',
 'coverage_result': 'cr',
 'fg_distance_yds': 'fdy',
 'snap_quality': 'sq',
 'block_attempt': 'ba',
 'st_fake': 'sf'}
FB_ENUMS = {'side': ['offense', 'defense', 'special_teams'],
 'formation': ['Shotgun',
               'I-Form',
               'Pistol',
               'Singleback',
               'Wildcat',
               'Empty',
               'Trips',
               'Bunch',
               'Pro Set',
               'Ace',
               'Offset I',
               'Other'],
 'play_type': ['Run',
               'Pass',
               'Screen',
               'Draw',
               'Option',
               'RPO',
               'QB Sneak',
               'Other',
               'Punt',
               'Kickoff',
               'Field Goal',
               'PAT',
               'Punt Return',
               'Kick Return',
               'Onside Kick',
               'Fake'],
 'result': ['Gain',
            'Loss',
            'Incomplete',
            'Touchdown',
            'Interception',
            'Fumble',
            'Sack',
            'Penalty',
            'First Down',
            'Made',
            'Missed',
            'Returned',
            'Touchback',
            'Punt'],
 'hash_position': ['Left Hash', 'Middle', 'Right Hash'],
 'motion_type': ['Jet Sweep',
                 'Orbit',
                 'H-Back Shift',
                 'WR Crack',
                 'RB Flare',
                 'TE Arc',
                 'Stack Release',
                 'Fly Motion'],
 'receiver_alignment': ['2x2',
                        '3x1',
                        '3x2',
                        '2x1',
                        'Bunch Left',
                        'Bunch Right',
                        'Stack',
                        'Compressed'],
 'run_direction': ['Left', 'Right', 'Middle'],
 'run_gap': ['A', 'B', 'C', 'D', 'Edge'],
 'run_concept': ['Inside Zone',
                 'Outside Zone',
                 'Power',
                 'Counter',
                 'Trap',
                 'Sweep',
                 'Toss',
                 'Draw',
                 'Option Keep',
                 'QB Sneak'],
 'pass_concept': ['Levels',
                  'Mesh',
                  'Flood',
                  'Y-Cross',
                  '4-Verts',
                  'Smash',
                  'Sail',
                  'Hi-Lo',
                  'Stick',
                  'Spacing',
                  'Dagger',
                  'Wheel',
                  'Drive',
                  'Slot Fade',
                  'Seam',
                  'Deep Cross',
                  'Post/Corner'],
 'pass_depth': ['Screen/Behind LOS', 'Short (1-5)', 'Intermediate (6-14)', 'Deep (15+)'],
 'target_area': ['Left Flat',
                 'Right Flat',
                 'Left Sideline',
                 'Right Sideline',
                 'Left Slot',
                 'Right Slot',
                 'Middle Short',
                 'Middle Deep',
                 'Seam Left',
                 'Seam Right',
                 'Backfield'],
 'tempo': ['Hurry Up', 'No Huddle', 'Normal', 'Slow/Deliberate'],
 'score_situation': ['Leading 8+', 'Leading 1-7', 'Tied', 'Trailing 1-7', 'Trailing 8+'],
 'screen_subtype': ['RB Screen',
                    'WR Screen',
                    'TE Screen',
                    'Bubble Screen',
                    'Slip Screen',
                    'Tunnel Screen'],
 'ol_stance': ['Heavy 3-Point', 'Light 3-Point', '2-Point', 'Mixed'],
 'ol_hand_weight': ['Heavy/Forward', 'Balanced', 'Light/Back'],
 'ol_splits': ['Tight', 'Normal', 'Wide'],
 'db_leverage': ['Inside', 'Outside', 'Head-up'],
 'lb_depth_tell': ['Walked Up', 'Stacked Tight', 'Off/Depth', 'Creeping (blitz tell)'],
 'safety_depth_tell': ['Single-High Deep',
                       'Two-High Deep',
                       'Rolled Down',
                       'Cheating Down (run/blitz tell)'],
 'defensive_front': ['4-3',
                     '3-4',
                     '4-2-5',
                     '3-3-5',
                     '4-4',
                     '5-2',
                     'Nickel',
                     'Dime',
                     'Goal Line',
                     'Bear',
                     'Okie'],
 'coverage': ['Cover 0',
              'Cover 1',
              'Cover 2',
              'Cover 2 Man',
              'Cover 3',
              'Cover 4',
              'Cover 6',
              'Man',
              'Zone',
              'Tampa 2'],
 'coverage_shell': ['2-High', '1-High', '0-High'],
 'safety_rotation': ['Rotated Left', 'Rotated Right', 'Stayed 2-High', 'Rolled Down', 'Robber'],
 'corner_technique': ['Press', 'Off Coverage', 'Trail', 'Bail', 'Squat'],
 'blitz': ['None',
           'Edge',
           'A-Gap',
           'B-Gap',
           'Corner',
           'Safety',
           'Zone Blitz',
           'Fire Zone',
           'Double A-Gap'],
 'pressure_type': ['Base Rush',
                   'Overload Left',
                   'Overload Right',
                   'Interior Push',
                   'Twist',
                   'Stunt',
                   'Zero Blitz'],
 'pressure_gap': ['A', 'B', 'C', 'Edge'],
 'linebacker_alignment': ['Under', 'Over', 'Tite', 'Stack', 'Spread'],
 'st_unit': ['Punt',
             'Punt Return',
             'Kickoff',
             'Kick Return',
             'Field Goal',
             'PAT',
             'Two-Point',
             'Onside Kick'],
 'kick_direction': ['Left', 'Middle', 'Right'],
 'kick_result': ['Touchback',
                 'Fair Catch',
                 'Returned',
                 'Downed Inside 20',
                 'Out of Bounds',
                 'Muffed',
                 'Blocked',
                 'Made',
                 'Missed',
                 'Recovered'],
 'return_scheme': ['Middle Return', 'Left Wall', 'Right Wall', 'Reverse', 'Wedge', 'No Return'],
 'coverage_result': ['Tackle in Coverage',
                     'Big Return Allowed',
                     'TD Allowed',
                     'Contained',
                     'Fair Catch Forced'],
 'snap_quality': ['Clean', 'High', 'Low', 'Bobbled']}

# Players inside a play, and score reads (basketball). Same idea, short keys.
PLAYER_SHORT = {"jersey": "j", "team": "t", "role": "r", "confidence": "c"}
PLAYER_ENUMS = {"team": ["offense", "defense"]}
SCORE_READ_SHORT = {"frame": "f", "home": "h", "away": "a", "clock_running": "cr", "conf": "c"}
TOP_SHORT = {"plays": "p", "score_reads": "sr"}

_SPORT = {
    "basketball": (BB_TEMPLATE, BB_SHORT, BB_ENUMS),
}


def tables(sport: str) -> tuple[dict, dict, dict]:
    """(template, short keys, enums) for a sport. Football and flag use DETECTION_PROMPT."""
    return _SPORT.get(sport, (FB_TEMPLATE, FB_SHORT, FB_ENUMS))


def always_written(sport: str) -> list:
    """Keys whose template value is a real value, not null/false/[] (side, frame,
    event_type, confidence). The model always writes these, even when null, so a
    missing one keeps today's meaning (code that does p.get(k, default))."""
    template, _, _ = tables(sport)
    return [k for k, v in template.items() if not (v is None or isinstance(v, (bool, list)))]


def _default(template_value: Any) -> Any:
    if isinstance(template_value, bool):
        return False
    if isinstance(template_value, list):
        return []
    return None


def _code(v: Any) -> Optional[int]:
    """A whole-number enum code written as an int, a whole float (2.0) or a digit
    string ("2"). None when ``v`` is not a code."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, str) and v.strip().lstrip("-").isdigit():
        return int(v.strip())
    return None


def _decode_enum(table: Optional[list], v: Any, problems: Optional[dict] = None) -> Any:
    """Enum code -> its label. A label the model wrote out (in the table or not) is
    kept as is. A number that is not a valid code (out of range) becomes None, so a
    stray int never reaches code that expects a label, and the problem is counted."""
    if table is None:
        return v
    if isinstance(v, str) and v in table:
        return v
    c = _code(v)
    if c is None:
        if v is None or isinstance(v, str):
            return v
        _count(problems, "enum_bad_value")      # true/false, NaN, a list: not a label
        return None
    if 0 <= c < len(table):
        return table[c]
    _count(problems, "enum_out_of_range")
    return None


def _to_bool(v: Any) -> Any:
    """1/0, "1"/"0", "true"/"false" -> bool. Anything else is left as is."""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)) and v in (0, 1):
        return bool(v)
    if isinstance(v, str) and v.strip().lower() in ("1", "0", "true", "false"):
        return v.strip().lower() in ("1", "true")
    return v


def _count(problems: Optional[dict], name: str, n: int = 1) -> None:
    if problems is not None:
        problems[name] = problems.get(name, 0) + n


def _encode_enum(table: Optional[list], v: Any) -> Any:
    if table is not None and isinstance(v, str) and v in table:
        return table.index(v)
    return v


def _decode_obj(obj: dict, short: dict, enums: dict, template: Optional[dict],
                problems: Optional[dict] = None, bools=()) -> dict:
    long_of = {s: k for k, s in short.items()}
    raw = {long_of.get(k, k): v for k, v in obj.items()}
    out = {}
    keys = list(template) if template is not None else list(short)
    for k in keys:
        if k in raw:
            out[k] = raw.pop(k)
        elif template is not None and (template[k] is None or isinstance(template[k], (bool, list))):
            out[k] = _default(template[k])
        else:
            continue            # an always-written key the model left out stays absent
        out[k] = _decode_enum(enums.get(k), out[k], problems)
        if (template is not None and isinstance(template.get(k), bool)) or k in bools:
            out[k] = _to_bool(out[k])
    out.update(raw)          # keys the tables do not know pass through
    return out


def _encode_obj(obj: dict, short: dict, enums: dict, *, omit_empty: bool, keep=()) -> dict:
    out = {}
    for k, v in obj.items():
        if omit_empty and k not in keep and (v is None or v is False or v == []):
            continue
        v = _encode_enum(enums.get(k), v)
        if v is True:
            v = 1
        out[short.get(k, k)] = v
    return out


def _looks_compact(play: Any, short: dict) -> bool:
    """True when a play dict uses more short keys than long keys (a compact play
    written under the long top-level key "plays")."""
    if not isinstance(play, dict):
        return False
    shorts = set(short.values()) - set(short)
    n_short = sum(1 for k in play if k in shorts)
    n_long = sum(1 for k in play if k in short)
    return n_short > n_long


def decode_with_report(reply: Any, sport: str) -> tuple[Any, dict]:
    """Like ``decode`` and also returns a count of every repair it made, so the
    worker can log a messy reply (chunk 4 hostile review). Repairs:

    * plays under "plays" that use the short keys are decoded too, and a reply
      with both "p" and "plays" uses "p" (counted as both_top_keys);
    * "p" that is not a list gives no plays (plays_not_list), and an entry
      that is not an object is dropped (play_not_object), the same as the
      verbose path, where such a window gives no play;
    * an enum code written as 2.0 or "2" is decoded; a number outside the
      table becomes None (enum_out_of_range), and so does any other value
      that is not text, such as true or NaN (enum_bad_value);
    * a yes/no field written as 1, 0, "1", "0", "true" or "false" becomes a bool.

    A fully verbose reply comes back as the very same object, with no repairs.
    """
    problems: dict = {}
    if not isinstance(reply, dict):
        return reply, problems
    template, short, enums = tables(sport)
    has_p, has_plays = "p" in reply, "plays" in reply
    compact_under_plays = (has_plays and isinstance(reply.get("plays"), list)
                           and any(_looks_compact(x, short) for x in reply["plays"]))
    if not has_p and not compact_under_plays:
        return reply, problems
    if has_p and has_plays:
        _count(problems, "both_top_keys")
    src = reply.get("p") if has_p else reply.get("plays")
    if not isinstance(src, list):
        _count(problems, "plays_not_list")
        src = []
    plays = []
    for p in src:
        if not isinstance(p, dict):
            _count(problems, "play_not_object")
            continue
        d = _decode_obj(p, short, enums, template, problems)
        if isinstance(d.get("players"), list):
            d["players"] = [_decode_obj(x, PLAYER_SHORT, PLAYER_ENUMS, None, problems)
                            if isinstance(x, dict) else x for x in d["players"]]
        plays.append(d)
    out = {"plays": plays}
    for k, v in reply.items():
        if k in ("p", "plays"):
            continue
        long_k = {"sr": "score_reads"}.get(k, k)
        if long_k == "score_reads" and isinstance(v, list):
            out["score_reads"] = [_decode_obj(r, SCORE_READ_SHORT, {}, None, problems, bools=("clock_running",))
                                  if isinstance(r, dict) else r for r in v]
        else:
            out[long_k] = v
    return out, problems


def decode(reply: Any, sport: str) -> Any:
    """Compact reply -> the verbose dict today's code expects. Never raises on shape."""
    return decode_with_report(reply, sport)[0]


def encode(verbose: dict, sport: str, *, omit_empty: bool = True) -> dict:
    """Verbose dict -> the compact form the addendum asks for. Used by tests and the
    token estimate; the worker never encodes."""
    template, short, enums = tables(sport)
    out = {}
    plays = []
    for p in verbose.get("plays") or []:
        e = dict(p)
        if isinstance(e.get("players"), list):
            e["players"] = [_encode_obj(x, PLAYER_SHORT, PLAYER_ENUMS, omit_empty=False) for x in e["players"]]
        plays.append(_encode_obj(e, short, enums, omit_empty=omit_empty, keep=always_written(sport)))
    out["p"] = plays
    if "score_reads" in verbose:
        out["sr"] = [_encode_obj(r, SCORE_READ_SHORT, {}, omit_empty=False) for r in verbose["score_reads"]]
    return out


def addendum(sport: str) -> str:
    """Text appended after the unchanged detect prompt when detect_compact_json is on.

    It changes only the output FORMAT. Every instruction above it (what to look
    for, when to use null, legal jersey numbers) still applies.
    """
    template, short, enums = tables(sport)
    lines = [
        "",
        "",
        "OUTPUT FORMAT OVERRIDE (compact JSON). Follow every instruction above for WHAT to report. "
        "Only the way you write the JSON changes:",
        '1. Top level: {"p": [plays], "sr": [score reads]} instead of "plays" and "score_reads".'
        if sport == "basketball" else '1. Top level: {"p": [plays]} instead of "plays".',
        "2. Use these short keys (long name = short key): "
        + ", ".join(f"{k}={s}" for k, s in short.items()) + ".",
        "3. Leave a key OUT when its value would be null, false, or an empty list, EXCEPT "
        + ", ".join(short[k] for k in always_written(sport))
        + ": always write those (null if unknown). Write true as 1. Never leave out a value you did read.",
        "4. For these fields write the NUMBER of the value instead of the text "
        "(field: 0=first value, 1=second, ...). If the right value is not in the list, write the text.",
    ]
    for k, vals in enums.items():
        lines.append(f"   {short[k]}: " + ", ".join(f"{i}={v}" for i, v in enumerate(vals)))
    lines.append('5. Each player: {"j": jersey string, "t": 0=offense 1=defense, "r": role, "c": confidence}.')
    if sport == "basketball":
        lines.append('6. Each score read: {"f": frame, "h": home, "a": away, "cr": 1 or 0 for clock_running, "c": conf}.')
    lines.append('No events: {"p": []' + (', "sr": []}' if sport == "basketball" else "}") + ". Output ONLY the JSON object.")
    return "\n".join(lines)


def estimate_tokens(obj: Any) -> int:
    """ESTIMATE: compact JSON characters / 4, the pipeline's own rough count."""
    return max(1, len(json.dumps(obj, separators=(",", ":"))) // 4)
