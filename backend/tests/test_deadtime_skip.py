"""Dead-time skip: the local motion scorer distinguishes static windows from action,
and FAILS SAFE (+inf = keep) so a scoring error never drops a real basketball window."""
import os
import tempfile

from backend.config import settings
from backend.workers.worker_ai_detect import AiDetectWorker


def _jpg(dir_, name, color):
    from PIL import Image
    p = os.path.join(dir_, name)
    Image.new("RGB", (80, 80), color).save(p, "JPEG")
    return (p, 0.0)


def test_static_window_scores_low_action_scores_high():
    with tempfile.TemporaryDirectory() as d:
        static = [_jpg(d, f"s{i}.jpg", (120, 120, 120)) for i in range(4)]        # identical frames
        action = [_jpg(d, "a0.jpg", (0, 0, 0)), _jpg(d, "a1.jpg", (255, 255, 255)),
                  _jpg(d, "a2.jpg", (0, 0, 0)), _jpg(d, "a3.jpg", (255, 255, 255))]  # flipping
        s_static = AiDetectWorker._batch_motion_score(static)
        s_action = AiDetectWorker._batch_motion_score(action)
        assert s_static < 1.0          # near-zero motion
        assert s_action > 100.0        # big frame-to-frame change
        assert s_static < s_action


def test_unscorable_batch_fails_safe_to_inf():
    # Missing file / too few frames -> +inf so the window is KEPT, never skipped.
    assert AiDetectWorker._batch_motion_score([("/no/such/frame.jpg", 0.0)]) == float("inf")
    assert AiDetectWorker._batch_motion_score([]) == float("inf")


def test_flag_defaults_on():
    assert settings.DETECT_DEADTIME_SKIP is True
    assert settings.DETECT_DEADTIME_MOTION_MIN == 2.0
    # Off keeps the call count cost-neutral with prod. On is the opt-in.
    assert settings.DETECT_DEADTIME_FILL_CAP is False


def test_sample_film_is_175_calls_cost_neutral_and_250_when_filling():
    """N=432 windows, S=130 static, cap 250.

    Cost-neutral: ceil(250 * 302 / 432) = 175.
    Fill the cap: 250 live windows.
    """
    from backend.workers.worker_ai_detect import select_analysis_batches

    batches = list(range(432))

    def score(batch):
        return 0.0 if batch < 130 else 10.0

    neutral, nstats = select_analysis_batches(
        batches, cap=250, skip_deadtime=True, motion_min=2.0, score_fn=score,
        fill_cap=False)
    filled, fstats = select_analysis_batches(
        batches, cap=250, skip_deadtime=True, motion_min=2.0, score_fn=score,
        fill_cap=True)
    assert nstats["skipped_static"] == 130
    assert nstats["after_skip"] == 302
    assert len(neutral) == 175
    assert nstats["cap"] == 175
    assert all(batch >= 130 for batch in neutral)
    assert len(filled) == 250
    assert fstats["cap"] == 250
    assert all(batch >= 130 for batch in filled)


def test_deadtime_skip_runs_before_the_cap():
    """20 static windows then 240 action windows, cap 250.

    The default (cost-neutral) shrinks the cap after the skip because the
    original list was over the cap. Filling the cap keeps every action window.
    """
    from backend.workers.worker_ai_detect import select_analysis_batches

    batches = list(range(260))

    def score(batch):
        return 0.0 if batch < 20 else 10.0

    kept, stats = select_analysis_batches(
        batches, cap=250, skip_deadtime=True, motion_min=2.0, score_fn=score)
    assert stats["skipped_static"] == 20
    assert stats["after_skip"] == 240
    assert len(kept) == 231
    assert all(batch >= 20 for batch in kept)
    assert stats["capped"] is True
    assert stats["fill_cap"] is False

    filled, filled_stats = select_analysis_batches(
        batches, cap=250, skip_deadtime=True, motion_min=2.0, score_fn=score,
        fill_cap=True)
    assert filled == list(range(20, 260))
    assert filled_stats["capped"] is False
    assert filled_stats["fill_cap"] is True


def test_cap_thins_only_the_windows_deadtime_kept():
    """100 static + 300 action, cap 250.

    Default shrinks to ceil(250 * 300 / 400) = 188, all of them action.
    fill_cap keeps 250 action windows.
    """
    from backend.workers.worker_ai_detect import select_analysis_batches

    batches = list(range(400))

    def score(batch):
        return 0.0 if batch < 100 else 50.0

    kept, stats = select_analysis_batches(
        batches, cap=250, skip_deadtime=True, motion_min=2.0, score_fn=score)
    assert stats["skipped_static"] == 100
    assert stats["after_skip"] == 300
    assert len(kept) == 188
    assert all(batch >= 100 for batch in kept)
    assert stats["capped"] is True

    filled, _stats = select_analysis_batches(
        batches, cap=250, skip_deadtime=True, motion_min=2.0, score_fn=score,
        fill_cap=True)
    assert len(filled) == 250
    assert all(batch >= 100 for batch in filled)


def test_full_coverage_does_not_skip_dead_time():
    from backend.workers.worker_ai_detect import select_analysis_batches

    batches = list(range(30))

    def score(batch):
        return 0.0 if batch < 10 else 10.0

    kept, stats = select_analysis_batches(
        batches, cap=5, full_coverage=True, skip_deadtime=True, motion_min=2.0, score_fn=score)
    assert kept == batches
    assert stats["skipped_static"] == 0
    assert stats["capped"] is False


def test_deadtime_skip_never_drops_every_window():
    from backend.workers.worker_ai_detect import select_analysis_batches

    def always_static(_batch):
        return 0.0

    kept, stats = select_analysis_batches(
        [1, 2, 3], cap=250, skip_deadtime=True, motion_min=2.0, score_fn=always_static)
    assert kept == [1, 2, 3]
    assert stats["skipped_static"] == 0
