"""
Regression: the basketball report's headline "Total Plays" must equal its own
Offense + Defense split, and the number of possession plays on the log.

Knight Rider's live verification of a 12-play two-person game saw the headline read
"13 Total Plays / 7 Offense / 5 Defense" (7+5=12): a non-possession event (the opening
tip, which belongs to neither side) was counted in the headline total but in neither
split. The headline now sums the sides, like football does.
"""
import pytest

from backend.models.event import Event
from backend.services.tendency_engine.basketball import analyze_basketball

pytestmark = pytest.mark.unit


def _ev(side, event_type="play", **extra):
    # A transient (unpersisted) Event: every mapped column reads None until set, so the
    # engine's sub-analyzers see a real play shape without a DB.
    return Event(event_type=event_type, side=side, extra_data=extra or {})


def test_headline_total_equals_offense_plus_defense_and_log_count():
    # A 12-play log: 7 our-possession (offense) + 5 their-possession (defense) plays,
    # plus one non-possession event (the opening tip) that is in neither side.
    offense = [_ev("offense") for _ in range(7)]
    defense = [_ev("defense") for _ in range(5)]
    tip = _ev("neutral")  # opening tip: belongs to neither offense nor defense
    out = analyze_basketball([tip, *offense, *defense])

    assert out["offense_plays"] == 7
    assert out["defense_plays"] == 5
    # headline equals its own split sum (was len(events) == 13 before the fix) ...
    assert out["total_plays"] == out["offense_plays"] + out["defense_plays"]
    # ... and equals the number of possession plays on the log (N = 12).
    assert out["total_plays"] == 12


def test_headline_total_tracks_the_log_for_any_n():
    # For a log of N possession plays, the headline is exactly N and the split sums to N,
    # regardless of how many non-possession events (tips / jump balls) are present.
    for n_off, n_def, n_neutral in [(3, 2, 1), (10, 8, 2), (1, 0, 1), (0, 0, 1)]:
        events = (
            [_ev("offense") for _ in range(n_off)]
            + [_ev("defense") for _ in range(n_def)]
            + [_ev("neutral") for _ in range(n_neutral)]
        )
        out = analyze_basketball(events) if events else {"total_plays": 0, "offense_plays": 0, "defense_plays": 0}
        assert out["offense_plays"] == n_off
        assert out["defense_plays"] == n_def
        assert out["total_plays"] == n_off + n_def
