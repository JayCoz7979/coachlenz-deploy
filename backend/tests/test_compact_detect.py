"""compact_detect: frozen tables match the prompts, and decode(encode(x)) == x."""
import ast
import json
import os
import random

from backend.services import compact_detect as cd

WORKER = os.path.join(os.path.dirname(__file__), "..", "workers", "worker_ai_detect.py")


def _prompt(name):
    tree = ast.parse(open(WORKER, encoding="utf-8").read())
    for n in tree.body:
        if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name) and n.targets[0].id == name:
            return ast.literal_eval(n.value)
    raise AssertionError(name)


def _template(name):
    text = _prompt(name)
    line = [l for l in text.splitlines() if l.startswith('{"plays": [{')][0]
    return json.loads(line), text


def test_tables_match_prompt_templates():
    for name, sport in (("DETECTION_PROMPT_BASKETBALL", "basketball"), ("DETECTION_PROMPT", "football")):
        tmpl, text = _template(name)
        template, short, enums = cd.tables(sport)
        assert list(template) == list(tmpl["plays"][0]), name
        assert template == tmpl["plays"][0], name
        assert list(short) == list(template)
        assert len(set(short.values())) == len(short), "short keys must be unique"
        assert not set(short.values()) & {"p", "sr"}
        for field, vals in enums.items():
            assert field in template
            for v in vals:
                assert f'"{v}"' in text, f"{name} {field} {v!r} not in prompt"


def test_flag_football_uses_football_tables():
    assert cd.tables("flag_football") == cd.tables("football")


def _random_play(sport, rng):
    template, short, enums = cd.tables(sport)
    p = {}
    for k, v in template.items():
        roll = rng.random()
        if k in enums:
            p[k] = rng.choice(enums[k]) if roll < 0.6 else None
        elif isinstance(v, bool):
            p[k] = roll < 0.4
        elif k == "players":
            p[k] = [{"jersey": str(rng.choice([3, 12, 24, 5])), "team": rng.choice(["offense", "defense"]),
                     "role": "shooter", "confidence": 0.7}] if roll < 0.5 else []
        elif k == "frame":
            p[k] = rng.randint(1, 5)
        elif k == "confidence":
            p[k] = round(rng.random(), 2)
        elif k in ("down", "distance", "yards_gained", "quarter", "fg_distance_yds", "shot_distance_ft"):
            p[k] = rng.randint(0, 20) if roll < 0.6 else None
        else:
            p[k] = "Shot from the left wing off a screen." if roll < 0.6 else None
    return p


def test_decode_equals_verbose_field_for_field():
    rng = random.Random(7)
    for sport in ("basketball", "football"):
        for _ in range(300):
            verbose = {"plays": [_random_play(sport, rng) for _ in range(rng.randint(0, 4))]}
            if sport == "basketball":
                verbose["score_reads"] = [{"frame": 1, "home": 10, "away": 8, "clock_running": True, "conf": 0.9}]
            compact = cd.encode(verbose, sport)
            back = cd.decode(json.loads(json.dumps(compact)), sport)
            assert back == verbose
            for a, b in zip(back["plays"], verbose["plays"]):
                for k in b:
                    assert a[k] == b[k], (sport, k)


def test_unknown_values_and_keys_pass_through():
    reply = {"p": [{"sz": "Logo 3", "r": 99, "zz": 5, "f": 2}]}
    d = cd.decode(reply, "basketball")["plays"][0]
    assert d["shot_zone"] == "Logo 3"       # text the table does not hold
    assert d["result"] is None              # out-of-range code is not guessed; chunk 4: never a stray int
    assert d["zz"] == 5                     # unknown key kept
    assert d["paint_touch"] is False and d["players"] == []


def test_verbose_reply_is_untouched():
    v = {"plays": [{"side": "offense"}]}
    assert cd.decode(v, "basketball") is v
    assert cd.decode(None, "basketball") is None
    assert cd.decode({"p": "garbage"}, "basketball") == {"plays": []}   # chunk 4: never a non-list


def test_addendum_lists_every_short_key_and_code():
    for sport in ("basketball", "football"):
        text = cd.addendum(sport)
        _, short, enums = cd.tables(sport)
        for k, s in short.items():
            assert f"{k}={s}" in text
        for k, vals in enums.items():
            assert f"{len(vals) - 1}={vals[-1]}" in text
        assert chr(0x2014) not in text


def test_compact_is_smaller_on_a_typical_play():
    rng = random.Random(3)
    for sport in ("basketball", "football"):
        verbose = {"plays": [_random_play(sport, rng) for _ in range(3)]}
        assert cd.estimate_tokens(cd.encode(verbose, sport)) < len(json.dumps(verbose)) // 4
